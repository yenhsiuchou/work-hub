"""Drive the viewer's own PRs to a merge with GitHub auto-merge.

GitHub's auto-merge waits forever when `main` requires an up-to-date branch and
`main` moves. A watcher closes that gap: for each PR the viewer asked to
auto-merge, it

- enables auto-merge once the PR's base is the default branch (a PR stacked on
  another branch waits for its parent to merge and GitHub to retarget it);
- updates the branch from its base as soon as the default branch has commits
  the PR lacks and nothing but CI keeps the PR from merging, even while CI on
  the stale head still runs (GitHub then reports BLOCKED, not BEHIND);
- moves one of the viewer's PRs at a time: while one is up to date and waiting
  on CI, the others wait, so they do not keep restarting each other's CI. The
  next PR is the earliest requested; a PR stacked on others counts as requested
  as early as the earliest request in the stack above it, so a parent goes
  before an unrelated PR its child was requested ahead of;
- when a retargeted stacked PR conflicts with the default branch, replays its
  own commits onto the default branch in a dedicated worktree and force-pushes
  them, then does the same for the viewer's PRs stacked above it;
- sends a macOS notification when a PR merges or needs the viewer.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import review_sessions
import settings
import triage

STATE_PATH = triage.DATA_DIR / "auto_merge.json"
REPO_DIR = review_sessions.REVIEW_WORKSPACE
WORKTREE_DIR = Path(os.environ.get("PR_TRIAGE_REBASE_WORKTREE", settings.WORKTREES_DIR / "pr-queue-rebase")).expanduser()
INTERVAL_S = 180
# The default branch's head is polled this often through `git ls-remote`, which
# costs no API quota; a new head wakes the watcher at once.
MAIN_POLL_S = 15
# GitHub reports UNKNOWN merge state while it recomputes after a push; re-check
# this soon, at most UNKNOWN_RETRIES times in a row.
UNKNOWN_RETRY_S = 15
UNKNOWN_RETRIES = 8
MERGED_KEEP_S = 86400
# Added to each push; a rebase push only moves commits that CI already checked,
# so the workspace's own pre-push checks can be told to skip slow steps.
PUSH_ENV = settings.PUSH_ENV

PR_QUERY = """
query($url: URI!, $default: String!) {
  resource(url: $url) { ... on PullRequest {
    id number title url state isDraft isCrossRepository mergeStateStatus reviewDecision
    baseRefName headRefName headRefOid
    headRef { compare(headRef: $default) { aheadBy } }
    author { login }
    repository { nameWithOwner defaultBranchRef { name } }
    autoMergeRequest { enabledAt }
    commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }
    reviewThreads(first: 100) { nodes { isResolved } }
    timelineItems(last: 1, itemTypes: [AUTOMATIC_BASE_CHANGE_SUCCEEDED_EVENT]) {
      nodes { ... on AutomaticBaseChangeSucceededEvent { oldBase } }
    }
  } }
}
"""

MERGED_PARENT_QUERY = """
query($owner: String!, $name: String!, $head: String!) {
  repository(owner: $owner, name: $name) {
    pullRequests(headRefName: $head, states: MERGED, last: 1) { nodes { number headRefOid } }
  }
}
"""

STACKED_ABOVE_QUERY = """
query($owner: String!, $name: String!, $base: String!) {
  viewer { login }
  repository(owner: $owner, name: $name) {
    pullRequests(baseRefName: $base, states: OPEN, first: 20) {
      nodes { number url headRefName headRefOid author { login } }
    }
  }
}
"""

ENABLE_MUTATION = """
mutation($id: ID!) {
  enablePullRequestAutoMerge(input: {pullRequestId: $id, mergeMethod: SQUASH}) { clientMutationId }
}
"""

_lock = threading.Lock()


class RebaseError(RuntimeError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def load_state() -> dict:
    with _lock:
        return json.loads(STATE_PATH.read_text()) if STATE_PATH.exists() else {}


def _save(state: dict) -> None:
    triage.DATA_DIR.mkdir(exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=1))


def request(url: str, number: int, title: str) -> dict:
    """Record that the viewer wants this PR auto-merged."""
    with _lock:
        state = json.loads(STATE_PATH.read_text()) if STATE_PATH.exists() else {}
        state.setdefault(url, {"number": number, "title": title, "requested_at": _now(), "status": "pending"})
        _save(state)
        return state


def cancel(url: str) -> dict:
    """Forget the request and disable auto-merge on GitHub if it is on."""
    with _lock:
        state = json.loads(STATE_PATH.read_text()) if STATE_PATH.exists() else {}
        record = state.pop(url, None)
        _save(state)
    if record and record.get("status") != "merged":
        subprocess.run(["gh", "pr", "merge", url, "--disable-auto"], capture_output=True, text=True, check=False)
    return state


def notify(title: str, message: str) -> None:
    subprocess.run(
        [
            "osascript",
            "-e", "on run argv",
            "-e", "display notification (item 2 of argv) with title (item 1 of argv)",
            "-e", "end run",
            title,
            message,
        ],
        capture_output=True,
        check=False,
    )


def _git(*args: str, cwd: Path = WORKTREE_DIR, env: dict | None = None, check: bool = True) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, env={**os.environ, **(env or {})}
    )
    if check and proc.returncode != 0:
        raise RebaseError(f"git {' '.join(args[:3])} failed: {(proc.stderr or proc.stdout).strip()[:400]}")
    return proc.stdout.strip()


def _prepare_worktree() -> None:
    if not WORKTREE_DIR.exists():
        WORKTREE_DIR.parent.mkdir(parents=True, exist_ok=True)
        _git("worktree", "add", "--detach", str(WORKTREE_DIR), "origin/main", cwd=REPO_DIR)
    _git("cherry-pick", "--abort", check=False)


def _replay(head: str, excluded: list[str], new_base: str) -> str:
    """Cherry-pick the non-merge commits of `head` that no `excluded` commit reaches onto `new_base`.

    Those are the PR's own commits: the parent's commits and the default-branch
    commits it merged in are reachable from the excluded heads. A commit whose
    change `new_base` already has is dropped. Returns the new head.
    """
    commits = _git("rev-list", "--reverse", "--no-merges", head, *[f"^{c}" for c in excluded]).split()
    if not commits:
        raise RebaseError("found no commits of the PR's own to replay")
    _git("checkout", "--detach", "--force", new_base)
    proc = subprocess.run(
        ["git", "cherry-pick", "--empty=drop", *commits], cwd=WORKTREE_DIR, capture_output=True, text=True
    )
    if proc.returncode != 0:
        _git("cherry-pick", "--abort", check=False)
        raise RebaseError("rebase conflicts")
    new_head = _git("rev-parse", "HEAD")
    if new_head == new_base:
        raise RebaseError("every commit of the PR is already in its new base")
    return new_head


def _push(branch: str, old_head: str, new_head: str) -> None:
    _git(
        "push",
        f"--force-with-lease=refs/heads/{branch}:{old_head}",
        "origin",
        f"{new_head}:refs/heads/{branch}",
        env=PUSH_ENV,
    )


def rebase_stack(pr: dict, *, push: bool = True, log=print) -> list[int]:
    """Rebase a retargeted stacked PR onto the default branch, then the viewer's PRs above it.

    The PR's own commits are the ones that neither the merged parent's last
    head nor the default branch reaches. Returns the PR numbers rebased.
    """
    owner, name = pr["repository"]["nameWithOwner"].split("/", 1)
    events = pr["timelineItems"]["nodes"]
    old_base = events[-1]["oldBase"] if events else None
    if not old_base:
        raise RebaseError("the PR was not retargeted from a parent branch")
    parents = triage._graphql(MERGED_PARENT_QUERY, owner=owner, name=name, head=old_base)
    parent = (parents["repository"]["pullRequests"]["nodes"] or [None])[-1]
    if not parent:
        raise RebaseError(f"no merged PR has head {old_base}")

    _prepare_worktree()
    default = pr["repository"]["defaultBranchRef"]["name"]
    _git("fetch", "origin", default, f"refs/pull/{parent['number']}/head", f"refs/pull/{pr['number']}/head")
    base_head = _git("rev-parse", f"origin/{default}")
    new_head = _replay(pr["headRefOid"], [parent["headRefOid"], base_head], base_head)
    log(f"#{pr['number']}: rebased {pr['headRefOid'][:10]} -> {new_head[:10]} onto {default}")
    if push:
        _push(pr["headRefName"], pr["headRefOid"], new_head)
    done = [pr["number"]]

    # The viewer's PRs stacked above still sit on the old commits; move them too.
    pending = [(pr["headRefName"], pr["headRefOid"], new_head)]
    while pending:
        branch, old_head, rebased_head = pending.pop()
        above = triage._graphql(STACKED_ABOVE_QUERY, owner=owner, name=name, base=branch)
        viewer = above["viewer"]["login"]
        for child in above["repository"]["pullRequests"]["nodes"]:
            if (child.get("author") or {}).get("login") != viewer:
                continue
            _git("fetch", "origin", f"refs/pull/{child['number']}/head")
            child_new = _replay(child["headRefOid"], [old_head, base_head], rebased_head)
            log(f"#{child['number']}: rebased {child['headRefOid'][:10]} -> {child_new[:10]} onto #{pr['number']}")
            if push:
                _push(child["headRefName"], child["headRefOid"], child_new)
            done.append(child["number"])
            pending.append((child["headRefName"], child["headRefOid"], child_new))
    return done


_default_branches: dict[str, str] = {}


def _default_branch(url: str) -> str:
    """Return the default branch of the repository a PR URL points into."""
    parts = url.split("github.com/", 1)[-1].split("/")
    if "github.com/" not in url or len(parts) < 2:
        raise triage.TriageError(f"not a GitHub PR URL: {url}")
    repo = f"{parts[0]}/{parts[1]}"
    if repo not in _default_branches:
        _default_branches[repo] = triage._run(["gh", "api", f"repos/{repo}", "-q", ".default_branch"]).strip()
    return _default_branches[repo]


def _fetch_pr(url: str) -> dict | None:
    return triage._graphql(PR_QUERY, url=url, default=_default_branch(url)).get("resource")


def _behind_by(pr: dict) -> int | None:
    """Commits on the default branch that the PR head lacks, or None when unknown.

    `compare` resolves the branch name in the head's repository, so a fork PR
    would be compared with the fork's default branch; it gets None instead.
    """
    head_ref = pr.get("headRef")
    if pr.get("isCrossRepository") or not head_ref or not head_ref.get("compare"):
        return None
    return head_ref["compare"]["aheadBy"]


def _update_branch(pr: dict) -> str | None:
    """Ask GitHub to merge the base into the PR branch; return 'conflict' on a merge conflict."""
    try:
        triage._run(
            [
                "gh", "api", "-X", "PUT",
                f"repos/{pr['repository']['nameWithOwner']}/pulls/{pr['number']}/update-branch",
                "-f", f"expected_head_sha={pr['headRefOid']}",
            ]
        )
    except triage.TriageError as exc:
        text = str(exc).lower()
        if "conflict" in text:
            return "conflict"
        if "no new commits" in text:  # already up to date; the compare was stale
            return None
        raise
    return None


def _enable(pr: dict) -> str:
    try:
        triage._graphql(ENABLE_MUTATION, id=pr["id"])
        return "enabled"
    except triage.TriageError as exc:
        if "clean status" not in str(exc).lower():
            raise
    # Already mergeable: auto-merge refuses, so merge now, pinned to the head checked above.
    triage._run(["gh", "pr", "merge", pr["url"], "--squash", "--match-head-commit", pr["headRefOid"]])
    return "merging"


def _block_reason(pr: dict) -> str | None:
    """Return why the PR cannot merge for a reason other than CI or an out-of-date branch."""
    if pr["isDraft"] or pr["mergeStateStatus"] == "DRAFT":
        return "draft"
    unresolved = sum(1 for t in pr["reviewThreads"]["nodes"] if not t["isResolved"])
    if unresolved:
        return f"{unresolved} unresolved thread{'s' if unresolved > 1 else ''}"
    if pr["reviewDecision"] == "CHANGES_REQUESTED":
        return "changes requested"
    if pr["reviewDecision"] == "REVIEW_REQUIRED":
        return "needs approval"
    return None


def _ci_state(pr: dict) -> str | None:
    commit = (pr["commits"]["nodes"] or [{}])[0].get("commit") or {}
    return (commit.get("statusCheckRollup") or {}).get("state")


def decide(pr: dict) -> tuple[str, str, str | None]:
    """Return (status, detail, action) for a PR; action is what the watcher does next.

    An "update" or "rebase" action moves the PR's head and restarts its CI, so
    `tick` runs it only for the PR whose turn it is.
    """
    if pr["state"] == "MERGED":
        return "merged", "", None
    if pr["state"] == "CLOSED":
        return "closed", "", None
    if pr["baseRefName"] != pr["repository"]["defaultBranchRef"]["name"]:
        return "waiting_for_parent", pr["baseRefName"], None
    merge_state = pr["mergeStateStatus"]
    ci = _ci_state(pr)
    if merge_state == "DIRTY":
        return "conflict", "", "rebase" if pr["timelineItems"]["nodes"] else None
    if pr["autoMergeRequest"] is None and merge_state != "UNKNOWN":
        return "enabling", "", "enable"
    if ci in ("FAILURE", "ERROR"):
        return "ci_failed", "", None
    reason = _block_reason(pr)
    if reason:
        return "blocked", reason, None
    behind = _behind_by(pr)
    if behind or (behind is None and merge_state == "BEHIND"):
        return "updating", "", "update"
    if merge_state == "UNKNOWN":
        return "unknown", merge_state, None
    if ci in ("PENDING", "EXPECTED", None):
        return "ci_running", "", None
    if merge_state in ("CLEAN", "HAS_HOOKS"):
        return "merging", "", None
    if merge_state in ("BLOCKED", "UNSTABLE"):
        return "blocked", f"GitHub reports {merge_state}", None
    return "unknown", merge_state, None


# Decisions of an up-to-date PR that only waits on CI or on GitHub's merge;
# UNKNOWN is the merge state GitHub reports for a while after a push.
IN_FLIGHT = {("ci_running", ""), ("merging", ""), ("unknown", "UNKNOWN")}


def is_in_flight(pr: dict) -> bool:
    """True when the PR is up to date and nothing but CI or GitHub's merge is left."""
    return _behind_by(pr) == 0 and decide(pr)[:2] in IN_FLIGHT


# Statuses that need the viewer, with the notification text.
NOTIFY = {
    "merged": "merged",
    "closed": "was closed",
    "conflict": "conflicts with main; resolve it by hand",
    "ci_failed": "CI failed",
    "blocked": "is blocked: {detail}",
    "rebase_failed": "needs a manual rebase: {detail}",
}


def _queue_order(prs: dict[str, dict], snapshot: dict) -> list[str]:
    """Order the fetched PRs by the turn they get to move their head.

    A PR's key is the earliest `requested_at` among itself and the requested
    PRs stacked above it, so a parent never waits behind a PR that its child
    was requested ahead of. Ties go to the lower number.
    """
    by_head = {pr["headRefName"]: url for url, pr in prs.items() if pr["state"] == "OPEN"}
    key = {url: snapshot.get(url, {}).get("requested_at") or "" for url in prs}
    for url, pr in prs.items():
        seen = {url}
        parent = by_head.get(pr["baseRefName"])
        while parent and parent not in seen:
            seen.add(parent)
            if key[url] and (not key[parent] or key[url] < key[parent]):
                key[parent] = key[url]
            parent = by_head.get(prs[parent]["baseRefName"])
    return sorted(prs, key=lambda url: (key[url] or "~", prs[url]["number"]))


def _moves_head(action: str | None, pr: dict, record: dict) -> bool:
    """True when the action pushes to the PR branch; a rebase that already failed at this head is not retried."""
    if action == "rebase":
        return record.get("rebase_tried_head") != pr["headRefOid"]
    return action == "update"


def _process(url: str, pr: dict, record: dict, *, act: bool, turn: int | None, log) -> dict:
    """Apply the decided action to one PR.

    `turn` is None when this PR may move its head now, or the number of the PR
    it waits for; a PR that waits reports "queued" instead of updating.
    """
    status, detail, action = decide(pr)
    if action == "rebase" and not _moves_head(action, pr, record):
        action = None  # the last rebase of this head failed; the viewer resolves it
    if _moves_head(action, pr, record) and turn is not None:
        status, detail, action = "queued", f"after #{turn}", None
    if act and action == "enable":
        status = _enable(pr)
    elif act and action == "update":
        if _update_branch(pr) == "conflict":
            status, action = "conflict", "rebase" if pr["timelineItems"]["nodes"] else None
    if act and action == "rebase" and status == "conflict" and _moves_head(action, pr, record):
        record = {**record, "rebase_tried_head": pr["headRefOid"]}
        try:
            numbers = rebase_stack(pr, log=log)
            status, detail = "updating", "rebased " + ", ".join(f"#{n}" for n in numbers)
        except (RebaseError, triage.TriageError) as exc:
            status, detail = "rebase_failed", str(exc)
    elif not act and action:
        detail = f"{detail} (would {action})".strip()
    return {
        **record,
        "number": pr["number"],
        "title": pr["title"],
        "status": status,
        "detail": detail,
        "head_oid": pr["headRefOid"],
        "updated_at": _now(),
    }


def tick(*, act: bool = True, urls: list[str] | None = None, log=print) -> dict:
    """Process every requested PR once and return the new state.

    At most one PR moves its head per tick, and none while another requested
    PR is in flight (up to date and waiting only on CI or GitHub's merge).
    """
    snapshot = load_state()
    targets = urls or list(snapshot)
    results = {}
    prs: dict[str, dict] = {}
    # Every requested PR takes part in the queue, even when only some are processed.
    for url in dict.fromkeys([*snapshot, *targets]):
        if snapshot.get(url, {}).get("status") == "merged":
            continue
        try:
            pr = _fetch_pr(url)
        except (triage.TriageError, subprocess.SubprocessError) as exc:
            log(f"auto-merge: {url}: {exc}")
            continue
        if pr:
            prs[url] = pr
        elif url in targets:
            results[url] = {**snapshot.get(url, {}), "status": "unknown", "detail": "PR not found"}

    order = _queue_order(prs, snapshot)
    turn = next((prs[u]["number"] for u in order if is_in_flight(prs[u])), None)
    for url in order:
        if url not in targets:
            continue
        if act and url not in load_state():  # cancelled while this tick ran
            continue
        record = snapshot.get(url, {"number": None, "title": ""})
        moves = _moves_head(decide(prs[url])[2], prs[url], record)
        mover_turn = turn if moves else None
        if moves and turn is None:
            # Taken before the attempt: a failed update may still have moved the head.
            turn = prs[url]["number"]
        try:
            results[url] = _process(url, prs[url], record, act=act, turn=mover_turn, log=log)
        except (triage.TriageError, subprocess.SubprocessError, KeyError) as exc:
            log(f"auto-merge: {url}: {exc}")
            continue
        new = results[url]
        log(f"auto-merge: #{new.get('number') or url}: {new['status']} {new.get('detail') or ''}".rstrip())
    if not act:
        return results

    with _lock:
        state = json.loads(STATE_PATH.read_text()) if STATE_PATH.exists() else {}
        now = time.time()
        for url, new in results.items():
            if url not in state:  # cancelled while this tick ran
                continue
            key = f"{new['status']}|{new.get('head_oid')}|{new.get('detail')}"
            if new["status"] in NOTIFY and new.get("notified_key") != key:
                text = NOTIFY[new["status"]].format(detail=new.get("detail") or "")
                notify("PR Queue", f"#{new.get('number')} {text}")
                new["notified_key"] = key
            if new["status"] == "merged":
                new.setdefault("merged_seen_at", now)
            state[url] = new
        for url in [u for u, r in state.items() if r.get("status") == "closed" or now - r.get("merged_seen_at", now) > MERGED_KEEP_S]:
            state.pop(url)
        _save(state)
        return state


def _has_active(state: dict) -> bool:
    return any(r.get("status") not in ("merged", "closed") for r in state.values())


def _default_head() -> str | None:
    """The head of the review workspace's remote default branch, read without the GitHub API."""
    try:
        proc = subprocess.run(
            ["git", "ls-remote", "origin", "HEAD"], cwd=REPO_DIR, capture_output=True, text=True, timeout=30
        )
    except subprocess.SubprocessError:
        return None
    return proc.stdout.split()[0] if proc.returncode == 0 and proc.stdout.strip() else None


class Watcher:
    """Runs `tick` every INTERVAL_S seconds, or sooner when woken.

    It also wakes when the default branch of the review workspace's remote
    moves, and re-checks soon while GitHub still reports UNKNOWN merge state.
    """

    def __init__(self, log=print) -> None:
        self._wake = threading.Event()
        self._log = log

    def start(self) -> None:
        threading.Thread(target=self._loop, daemon=True).start()
        threading.Thread(target=self._poll_default_branch, daemon=True).start()

    def wake(self) -> None:
        self._wake.set()

    def _loop(self) -> None:
        unknown_retries = 0
        while True:
            delay = INTERVAL_S
            try:
                if load_state():  # merged records are pruned inside tick
                    state = tick(log=self._log)
                    if any(r.get("status") == "unknown" and r.get("detail") == "UNKNOWN" for r in state.values()):
                        if unknown_retries < UNKNOWN_RETRIES:
                            unknown_retries += 1
                            delay = UNKNOWN_RETRY_S
                    else:
                        unknown_retries = 0
            except Exception as exc:  # keep watching after any failure
                self._log(f"auto-merge tick failed: {exc}")
            self._wake.wait(delay)
            self._wake.clear()

    def _poll_default_branch(self) -> None:
        last = None
        while True:
            try:
                if _has_active(load_state()):
                    head = _default_head()
                    if head and last and head != last:
                        self._log(f"auto-merge: default branch moved to {head[:10]}")
                        self.wake()
                    last = head or last
                else:
                    last = None
            except Exception as exc:  # keep polling after any failure
                self._log(f"auto-merge: default branch poll failed: {exc}")
            time.sleep(MAIN_POLL_S)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("urls", nargs="*", help="PR URLs; default: every requested PR")
    parser.add_argument("--dry-run", action="store_true", help="print what each PR would do; change nothing")
    parser.add_argument("--dry-run-rebase", action="store_true", help="rebase the given PRs in the worktree; do not push")
    args = parser.parse_args()
    if args.dry_run_rebase:
        for url in args.urls:
            try:
                print("rebased (not pushed):", rebase_stack(_fetch_pr(url), push=False))
            except (RebaseError, triage.TriageError) as exc:
                print(f"{url}: {exc}", file=sys.stderr)
    else:
        out = tick(act=not args.dry_run, urls=args.urls or None)
        for url, record in out.items():
            print(f"#{record.get('number')} {record['status']} {record.get('detail') or ''}  {url}")
