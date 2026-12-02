"""Fetch the PRs to review, compute priority signals, and rank them.

The viewer's own PRs that reviewers assigned back come along unranked, with
their approval state and unresolved review threads.

The ranking runs `claude -p` over each PR's description and signals. When
Claude is unavailable, a fixed signal formula ranks the PRs instead.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import state_files

TOOL_DIR = Path(__file__).resolve().parent
DATA_DIR = TOOL_DIR / "data"
RESULT_PATH = DATA_DIR / "latest.json"
HIDDEN_PATH = DATA_DIR / "hidden.json"
PROFILE_PATH = TOOL_DIR / "profile.md"
# Used when profile.md is missing; profile.example.md shows the expected form.
NO_PROFILE = "No reviewer profile is set. Rate domain fit medium for every PR."

BODY_LIMIT = 4000
QUICK_WIN_LINES = 200
CLAUDE_TIMEOUT_S = 600

PR_FIELDS = """
  number title url state isDraft createdAt updatedAt additions deletions changedFiles
  baseRefName headRefName headRefOid
  author { login }
  repository { nameWithOwner defaultBranchRef { name } }
  body
  commits(last: 1) { nodes { commit { committedDate statusCheckRollup { state } } } }
  timelineItems(last: 50, itemTypes: [ASSIGNED_EVENT, REVIEW_REQUESTED_EVENT, HEAD_REF_FORCE_PUSHED_EVENT]) {
    nodes { __typename
      ... on AssignedEvent { createdAt assignee { ... on User { login } } }
      ... on ReviewRequestedEvent { createdAt requestedReviewer { ... on User { login } } }
      ... on HeadRefForcePushedEvent { createdAt }
    }
  }
  reviews(last: 50) {
    nodes { author { login } state submittedAt body commit { oid } comments(first: 1) { nodes { body } } }
  }
  comments(last: 30) { nodes { author { login } createdAt body } }
  files(first: 100) { nodes { path } }
"""

SEARCH_QUERY = """
query($q: String!) {
  viewer { login }
  search(query: $q, type: ISSUE, first: 50) {
    nodes { ... on PullRequest { %s } }
  }
}
""" % PR_FIELDS

OPEN_PRS_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: 100, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes { number title headRefName baseRefName }
    }
  }
}
"""

# The viewer's own open PRs. `fetch_my_prs` keeps the drafts and the ones
# assigned back to the viewer, which happens once someone reviews them.
MY_PRS_SEARCH = "is:pr is:open archived:false author:@me"

MY_PRS_QUERY = """
query($q: String!) {
  viewer { login }
  search(query: $q, type: ISSUE, first: 50) {
    nodes { ... on PullRequest {
      number title url isDraft additions deletions changedFiles
      baseRefName headRefName headRefOid reviewDecision
      assignees(first: 10) { nodes { login } }
      repository { nameWithOwner defaultBranchRef { name } }
      commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }
      latestOpinionatedReviews(first: 20) { nodes { author { login } state } }
      reviewThreads(first: 100) { nodes { isResolved comments(last: 1) { nodes { author { login } } } } }
    } }
  }
}
"""

# Search filters per PR source. "assigned" is always on; the others are opt-in.
SOURCES = {
    "assigned": "is:pr is:open archived:false assignee:@me -author:@me",
    "reviewed": "is:pr is:open archived:false reviewed-by:@me -author:@me",
}

# Author replies are looked for on every open PR the viewer reviewed, whether or
# not it is still assigned, and on the ones closed this far back, so a reply
# posted just before the merge still shows up.
CLOSED_REPLY_DAYS = 7
REPLY_SEARCHES = (
    "is:pr is:open archived:false reviewed-by:@me -author:@me",
    "is:pr is:closed archived:false reviewed-by:@me -author:@me closed:>={since}",
)
REPLY_SNIPPET_LIMIT = 300

RANKING_SCHEMA = {
    "type": "object",
    "properties": {
        "ranking": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "number": {"type": "integer"},
                    "summary": {"type": "string"},
                    "area": {"type": "string"},
                    "domain_fit": {"type": "string", "enum": ["high", "medium", "low"]},
                    "reason": {"type": "string"},
                },
                "required": ["number", "summary", "area", "domain_fit", "reason"],
            },
        }
    },
    "required": ["ranking"],
}


class TriageError(RuntimeError):
    pass


def _run(cmd: list[str], *, stdin: str | None = None, timeout: int = 120) -> str:
    # `claude -p` refuses to start when it inherits CLAUDECODE from an enclosing
    # Claude Code session; the ranking call is a separate tool-less session.
    env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
    proc = subprocess.run(
        cmd, input=stdin, capture_output=True, text=True, timeout=timeout, cwd=TOOL_DIR, env=env
    )
    if proc.returncode != 0:
        raise TriageError(f"{cmd[0]} failed ({proc.returncode}): {proc.stderr.strip()[:500]}")
    return proc.stdout


def _graphql(query: str, **variables: str) -> dict:
    cmd = ["gh", "api", "graphql", "-f", f"query={query}"]
    for key, value in variables.items():
        if value is not None:
            cmd += ["-F", f"{key}={value}"]
    data = json.loads(_run(cmd))
    if data.get("errors"):
        raise TriageError(f"GitHub GraphQL error: {data['errors'][0].get('message')}")
    return data["data"]


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _iso(value: datetime | None) -> str | None:
    return value.isoformat().replace("+00:00", "Z") if value else None


def fetch_prs(sources: list[str]) -> tuple[str, list[dict]]:
    """Return the viewer login and the deduplicated PRs from the given sources."""
    viewer = None
    prs: dict[str, dict] = {}
    for source in sources:
        data = _graphql(SEARCH_QUERY, q=SOURCES[source])
        viewer = data["viewer"]["login"]
        for node in data["search"]["nodes"]:
            if not node:
                continue
            key = node["url"]
            if key not in prs:
                node["sources"] = []
                prs[key] = node
            prs[key]["sources"].append(source)
    if viewer is None:
        raise TriageError("No PR source selected.")
    return viewer, list(prs.values())


def fetch_reviewed_prs_for_replies() -> list[dict]:
    """Return the open and recently closed PRs of other authors that the viewer reviewed."""
    since = (datetime.now(timezone.utc) - timedelta(days=CLOSED_REPLY_DAYS)).date().isoformat()
    result = []
    for query in REPLY_SEARCHES:
        data = _graphql(SEARCH_QUERY, q=query.format(since=since))
        result += [node for node in data["search"]["nodes"] if node]
    return result


def author_reply(pr: dict, viewer: str) -> dict | None:
    """Describe what the PR author wrote after the viewer's last review or comment.

    Replies inside review threads arrive as the author's own reviews, so both the
    author's reviews and the author's PR comments count. A PR the viewer never
    reviewed or commented on has no reply to report.
    """
    author = (pr.get("author") or {}).get("login")
    reviews = [r for r in pr["reviews"]["nodes"] if r["submittedAt"]]
    comments = pr["comments"]["nodes"]

    def by(login: str) -> list[tuple[datetime, str]]:
        entries = [
            (_parse_time(r["submittedAt"]), r.get("body") or ((r["comments"]["nodes"] or [{}])[0].get("body") or ""))
            for r in reviews
            if (r.get("author") or {}).get("login") == login
        ]
        entries += [
            (_parse_time(c["createdAt"]), c.get("body") or "")
            for c in comments
            if (c.get("author") or {}).get("login") == login
        ]
        return entries

    mine = by(viewer)
    if not mine or not author or author == viewer:
        return None
    my_last_at = max(t for t, _ in mine)
    replies = sorted((e for e in by(author) if e[0] > my_last_at), key=lambda e: e[0])
    if not replies:
        return None
    latest_at, latest_body = replies[-1]
    return {
        "number": pr["number"],
        "repo": pr["repository"]["nameWithOwner"],
        "url": pr["url"],
        "title": pr["title"],
        "author": author,
        "state": pr["state"],
        "reply_count": len(replies),
        "reply_at": _iso(latest_at),
        "my_last_at": _iso(my_last_at),
        "snippet": " ".join(latest_body.split())[:REPLY_SNIPPET_LIMIT],
    }


def fetch_open_prs(repo: str) -> list[dict]:
    owner, name = repo.split("/", 1)
    result: list[dict] = []
    cursor = None
    while True:
        data = _graphql(OPEN_PRS_QUERY, owner=owner, name=name, cursor=cursor)
        page = data["repository"]["pullRequests"]
        result += page["nodes"]
        if not page["pageInfo"]["hasNextPage"]:
            return result
        cursor = page["pageInfo"]["endCursor"]


def stack_relations(pr: dict, open_prs: list[dict]) -> dict:
    """Find the open PR this one is stacked on and the open PRs stacked above it."""
    by_head = {p["headRefName"]: p for p in open_prs}
    children: dict[str, list[dict]] = {}
    for p in open_prs:
        children.setdefault(p["baseRefName"], []).append(p)

    parent = None
    if pr["baseRefName"] != pr["repository"]["defaultBranchRef"]["name"]:
        parent = by_head.get(pr["baseRefName"])

    above: list[int] = []
    seen = {pr["number"]}
    pending = [pr["headRefName"]]
    while pending:
        for child in children.get(pending.pop(), []):
            if child["number"] not in seen:
                seen.add(child["number"])
                above.append(child["number"])
                pending.append(child["headRefName"])

    return {
        "stacked_on": parent["number"] if parent else None,
        "stacked_on_title": parent["title"] if parent else None,
        "blocks": sorted(above),
    }


def review_state(pr: dict, viewer: str) -> dict:
    """Derive whose turn it is and how long the PR has waited on the viewer."""
    events = pr["timelineItems"]["nodes"]
    requested_at = max(
        (
            _parse_time(e["createdAt"])
            for e in events
            if (e["__typename"] == "AssignedEvent" and (e.get("assignee") or {}).get("login") == viewer)
            or (
                e["__typename"] == "ReviewRequestedEvent"
                and (e.get("requestedReviewer") or {}).get("login") == viewer
            )
        ),
        default=None,
    )
    my_reviews = [
        r for r in pr["reviews"]["nodes"] if (r.get("author") or {}).get("login") == viewer and r["submittedAt"]
    ]
    last_review = max(my_reviews, key=lambda r: r["submittedAt"], default=None)
    last_review_at = _parse_time(last_review["submittedAt"]) if last_review else None

    commit = (pr["commits"]["nodes"] or [{}])[0].get("commit") or {}
    pushed_at = max(
        [_parse_time(commit.get("committedDate"))]
        + [_parse_time(e["createdAt"]) for e in events if e["__typename"] == "HeadRefForcePushedEvent"],
        key=lambda t: t or datetime.min.replace(tzinfo=timezone.utc),
    )
    mention = f"@{viewer}".lower()
    mentioned_at = max(
        (
            _parse_time(c["createdAt"])
            for c in pr["comments"]["nodes"]
            if mention in (c.get("body") or "").lower() and (c.get("author") or {}).get("login") != viewer
        ),
        default=None,
    )

    if last_review is None:
        turn = "not_reviewed"
        waiting_since = requested_at or _parse_time(pr["createdAt"])
    else:
        new_activity = [
            t
            for t in (
                pushed_at if (last_review.get("commit") or {}).get("oid") != pr["headRefOid"] else None,
                requested_at,
                mentioned_at,
            )
            if t and t > last_review_at
        ]
        if new_activity:
            turn = "updated_since_review"
            waiting_since = min(new_activity)
        else:
            turn = "waiting_on_author"
            waiting_since = None

    now = datetime.now(timezone.utc)
    return {
        "turn": turn,
        "my_last_review": last_review["state"] if last_review else None,
        "my_last_review_at": _iso(last_review_at),
        "requested_at": _iso(requested_at),
        "waiting_since": _iso(waiting_since),
        "waiting_days": round((now - waiting_since).total_seconds() / 86400, 1) if waiting_since else 0,
    }


def summarize_pr(pr: dict, viewer: str, open_prs: list[dict]) -> dict:
    commit = (pr["commits"]["nodes"] or [{}])[0].get("commit") or {}
    rollup = commit.get("statusCheckRollup") or {}
    files = [f["path"] for f in pr["files"]["nodes"]]
    top_dirs = sorted({"/".join(p.split("/")[:3]) for p in files})
    return {
        "number": pr["number"],
        "repo": pr["repository"]["nameWithOwner"],
        "url": pr["url"],
        "title": pr["title"],
        "author": (pr.get("author") or {}).get("login"),
        "is_draft": pr["isDraft"],
        "created_at": pr["createdAt"],
        "head_oid": pr["headRefOid"],
        "additions": pr["additions"],
        "deletions": pr["deletions"],
        "changed_files": pr["changedFiles"],
        "top_dirs": top_dirs[:8],
        "ci": rollup.get("state"),
        "sources": pr["sources"],
        "body": (pr.get("body") or "")[:BODY_LIMIT],
        **review_state(pr, viewer),
        **stack_relations(pr, open_prs),
    }


def fetch_my_prs() -> list[dict]:
    """Return the viewer's own open PRs that are drafts or assigned to the viewer."""
    data = _graphql(MY_PRS_QUERY, q=MY_PRS_SEARCH)
    viewer = data["viewer"]["login"]
    return [
        node
        for node in data["search"]["nodes"]
        if node and (node["isDraft"] or viewer in {a["login"] for a in node["assignees"]["nodes"]})
    ]


def approval_state(pr: dict, viewer: str | None = None) -> tuple[str, list[str], list[str]]:
    """Return (approval, approved_by, changes_requested_by) of a PR.

    `pr` needs `reviewDecision` and `latestOpinionatedReviews`. GitHub leaves
    `reviewDecision` empty when the base branch's rules do not require reviews,
    so without it each reviewer's latest approving or change-requesting review
    decides: any change request wins, then any approval. Reviews by `viewer`
    are ignored.
    """
    opinions = [
        r for r in pr["latestOpinionatedReviews"]["nodes"] if (r.get("author") or {}).get("login") != viewer
    ]
    approved_by = sorted(r["author"]["login"] for r in opinions if r["state"] == "APPROVED")
    changes_requested_by = sorted(r["author"]["login"] for r in opinions if r["state"] == "CHANGES_REQUESTED")
    decision = pr.get("reviewDecision")
    if decision:
        approval = decision.lower()
    elif changes_requested_by:
        approval = "changes_requested"
    elif approved_by:
        approval = "approved"
    else:
        approval = "no_decision"
    return approval, approved_by, changes_requested_by


def my_pr_status(pr: dict, viewer: str) -> dict:
    """Derive the approval state of the viewer's own PR and what it waits on."""
    approval, approved_by, changes_requested_by = approval_state(pr, viewer)

    unresolved = [t for t in pr["reviewThreads"]["nodes"] if not t["isResolved"]]
    unanswered = [
        t
        for t in unresolved
        if ((t["comments"]["nodes"] or [{}])[-1].get("author") or {}).get("login") != viewer
    ]

    if approval == "changes_requested" or unanswered:
        my_turn = "needs_response"
    elif approval == "approved":
        my_turn = "approved"
    else:
        my_turn = "waiting_on_reviewers"

    return {
        "approval": approval,
        "approved_by": approved_by,
        "changes_requested_by": changes_requested_by,
        "unresolved_threads": len(unresolved),
        "unanswered_threads": len(unanswered),
        "my_turn": my_turn,
    }


def summarize_my_pr(pr: dict, viewer: str, open_prs: list[dict]) -> dict:
    commit = (pr["commits"]["nodes"] or [{}])[0].get("commit") or {}
    return {
        "number": pr["number"],
        "repo": pr["repository"]["nameWithOwner"],
        "url": pr["url"],
        "title": pr["title"],
        "is_draft": pr["isDraft"],
        "head_oid": pr["headRefOid"],
        "additions": pr["additions"],
        "deletions": pr["deletions"],
        "changed_files": pr["changedFiles"],
        "ci": (commit.get("statusCheckRollup") or {}).get("state"),
        **my_pr_status(pr, viewer),
        **stack_relations(pr, open_prs),
    }


def fallback_score(pr: dict) -> float:
    """Score from signals alone; used when Claude does not rank."""
    turn_weight = {"not_reviewed": 20, "updated_since_review": 25, "waiting_on_author": -40}
    score = turn_weight[pr["turn"]]
    if pr["blocks"]:
        score += 15 + 3 * min(len(pr["blocks"]) - 1, 5)
    score += 3 * min(pr["waiting_days"], 14)
    if pr["additions"] + pr["deletions"] <= QUICK_WIN_LINES:
        score += 10
    if pr["ci"] == "FAILURE":
        score -= 10
    if pr["is_draft"]:
        score -= 30
    return score


def first_paragraph(body: str) -> str:
    for block in re.split(r"\n\s*\n", body):
        text = re.sub(r"^#+\s.*$", "", block, flags=re.M).strip()
        if text:
            return text[:300]
    return ""


def _ranking_prompt(prs: list[dict]) -> str:
    profile = PROFILE_PATH.read_text() if PROFILE_PATH.exists() else NO_PROFILE
    payload = []
    for pr in prs:
        entry = {k: pr[k] for k in pr if k not in ("url", "head_oid", "sources", "created_at", "blocks")}
        entry["blocks_count"] = len(pr["blocks"])
        entry["blocks_first"] = pr["blocks"][:3]
        payload.append(entry)
    return f"""You rank pull requests for one reviewer's daily review queue.

Reviewer profile:
{profile}

Order the PRs by how much reviewing each one today helps, using these signals together:
1. Domain fit: how close the change is to the reviewer's areas in the profile. The reviewer is
   most useful on high-fit PRs.
2. Blocking others: a PR with open PRs stacked above it ("blocks_count") unblocks them; the
   first PR of a long stack matters more than a lone PR, but not in proportion to stack length. Within one stack,
   put the bottom PR first unless it is already waiting on its author.
3. Waiting time: "waiting_days" is how long the PR has waited on the reviewer.
4. Quick wins: small diffs (additions + deletions) with passing CI are cheap to clear.
"turn" says whose move it is: "waiting_on_author" PRs go last. Drafts and failing CI go lower.

For each PR write:
- summary: 2-3 short lines in Traditional Chinese, keeping technical terms, pass names and
  identifiers in English. Say which area it changes and in which direction (what it adds,
  removes, or changes). Base it on the description; do not invent details.
- area: a 1-4 word English area tag, e.g. "Comm library", "NoC lowering", "Alias placement".
- domain_fit: high, medium, or low against the profile.
- reason: one short line in Traditional Chinese saying why the PR sits at this position.

Return every PR exactly once, in the review order, as JSON matching the schema.

PRs:
{json.dumps(payload, ensure_ascii=False, indent=1)}
"""


# Ranking reads short PR summaries, so it runs on a fast model.
RANKING_MODEL = "claude-sonnet-5-5"


def rank_with_claude(prs: list[dict]) -> list[dict]:
    cmd = [
        "claude",
        "-p",
        "--output-format",
        "json",
        "--json-schema",
        json.dumps(RANKING_SCHEMA),
        "--tools",
        "",
        "--no-session-persistence",
    ]
    cmd += ["--model", os.environ.get("PR_TRIAGE_MODEL", RANKING_MODEL)]
    raw = json.loads(_run(cmd, stdin=_ranking_prompt(prs), timeout=CLAUDE_TIMEOUT_S))
    if raw.get("is_error"):
        raise TriageError(f"claude -p returned an error: {str(raw.get('result'))[:300]}")
    result = raw.get("structured_output")
    if result is None:
        text = raw.get("result") or ""
        match = re.search(r"\{.*\}", text, flags=re.S)
        if not match:
            raise TriageError("claude -p returned no JSON ranking.")
        result = json.loads(match.group(0))
    ranking = result["ranking"]
    known = {pr["number"] for pr in prs}
    returned = [r["number"] for r in ranking]
    if sorted(returned) != sorted(known):
        raise TriageError(f"claude -p ranked {sorted(returned)}, expected {sorted(known)}.")
    return ranking


def _ranking_key(prs: list[dict]) -> str:
    material = sorted(
        (pr["number"], pr["head_oid"], hashlib.sha1(pr["body"].encode()).hexdigest(), pr["turn"])
        for pr in prs
    )
    return hashlib.sha1(json.dumps(material).encode()).hexdigest()


def load_hidden() -> dict:
    """PR URLs the reviewer chose never to see, with the title shown when hiding."""
    return json.loads(HIDDEN_PATH.read_text()) if HIDDEN_PATH.exists() else {}


def load_result() -> dict | None:
    if RESULT_PATH.exists():
        return json.loads(RESULT_PATH.read_text())
    return None


def refresh(sources: list[str], *, force_rerank: bool = False, log=print) -> dict:
    log(f"Fetching PRs from {', '.join(sources)} ...")
    viewer, raw_prs = fetch_prs(sources)
    hidden = load_hidden()
    raw_prs = [p for p in raw_prs if p["url"] not in hidden]
    log("Fetching my PRs assigned back to me ...")
    my_items_at = _iso(datetime.now(timezone.utc))
    raw_my_prs = [p for p in fetch_my_prs() if p["url"] not in hidden]
    open_prs_by_repo = {}
    for repo in sorted({p["repository"]["nameWithOwner"] for p in raw_prs + raw_my_prs}):
        log(f"Fetching open PRs of {repo} for stack detection ...")
        open_prs_by_repo[repo] = fetch_open_prs(repo)
    prs = [summarize_pr(p, viewer, open_prs_by_repo[p["repository"]["nameWithOwner"]]) for p in raw_prs]
    log(f"Fetching PRs I reviewed, open or closed in the last {CLOSED_REPLY_DAYS} days, for author replies ...")
    reply_prs = {p["url"]: p for p in raw_prs + fetch_reviewed_prs_for_replies() if p["url"] not in hidden}
    replies = [r for r in (author_reply(p, viewer) for p in reply_prs.values()) if r]
    # The page orders these; it knows the auto-merge state and the analysis sessions.
    my_items = [summarize_my_pr(p, viewer, open_prs_by_repo[p["repository"]["nameWithOwner"]]) for p in raw_my_prs]

    key = _ranking_key(prs)
    previous = load_result()
    ranking = None
    ranked_by = "claude"
    error = None
    if previous and previous.get("ranking_key") == key and not force_rerank and previous["ranked_by"] == "claude":
        log("PRs unchanged since the last ranking; reusing it.")
        ranking = previous["ranking"]
    elif prs:
        log(f"Ranking {len(prs)} PRs with claude -p ...")
        try:
            ranking = rank_with_claude(prs)
        except (TriageError, subprocess.TimeoutExpired, json.JSONDecodeError, KeyError) as exc:
            error = str(exc)
            log(f"Claude ranking failed; using the signal formula. {error}")

    if ranking is None:
        ranked_by = "signals"
        ordered = sorted(prs, key=fallback_score, reverse=True)
        ranking = [
            {
                "number": pr["number"],
                "summary": first_paragraph(pr["body"]),
                "area": "",
                "domain_fit": None,
                "reason": f"signal score {fallback_score(pr):.0f}",
            }
            for pr in ordered
        ]

    by_number = {pr["number"]: pr for pr in prs}
    items = []
    for position, entry in enumerate(ranking, start=1):
        pr = dict(by_number[entry["number"]])
        pr.pop("body")
        items.append({**pr, **entry, "rank": position})

    result = {
        "generated_at": _iso(datetime.now(timezone.utc)),
        "viewer": viewer,
        "sources": sources,
        "ranked_by": ranked_by,
        "ranking_error": error,
        "ranking_key": key,
        "ranking": ranking,
        "items": items,
        "my_items": my_items,
        "my_items_at": my_items_at,
        "replies": replies,
    }
    # A full refresh and the server's My PRs poll both write RESULT_PATH.
    with state_files.file_lock(RESULT_PATH):
        # Ranking takes minutes; a My PRs poll that wrote during it holds newer my_items.
        current = load_result()
        if current and (current.get("my_items_at") or "") > my_items_at:
            result["my_items"], result["my_items_at"] = current["my_items"], current["my_items_at"]
        state_files.write_json(RESULT_PATH, result, ensure_ascii=False, indent=1)
    log(f"Done: {len(items)} PRs ranked by {ranked_by}; {len(my_items)} of my PRs; {len(replies)} with author replies.")
    return result


def refresh_my_prs() -> bool:
    """Refetch only the My PRs part of the last result, without ranking; return whether it was written.

    Nothing is written before the first full refresh, which sets the viewer
    and the sources the page shows.
    """
    if not load_result():
        return False
    my_items_at = _iso(datetime.now(timezone.utc))
    hidden = load_hidden()
    raw_my_prs = [p for p in fetch_my_prs() if p["url"] not in hidden]
    open_prs_by_repo = {repo: fetch_open_prs(repo) for repo in sorted({p["repository"]["nameWithOwner"] for p in raw_my_prs})}
    with state_files.file_lock(RESULT_PATH):
        result = load_result()
        if not result or (result.get("my_items_at") or "") > my_items_at:
            return False
        viewer = result["viewer"]
        result["my_items"] = [
            summarize_my_pr(p, viewer, open_prs_by_repo[p["repository"]["nameWithOwner"]]) for p in raw_my_prs
        ]
        result["my_items_at"] = my_items_at
        state_files.write_json(RESULT_PATH, result, ensure_ascii=False, indent=1)
    return True


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--include-reviewed", action="store_true")
    parser.add_argument("--force-rerank", action="store_true")
    args = parser.parse_args()
    chosen = ["assigned"] + (["reviewed"] if args.include_reviewed else [])
    out = refresh(chosen, force_rerank=args.force_rerank)
    print("My PRs:")
    for item in out["my_items"]:
        approvers = ", ".join(item["approved_by"]) or "-"
        print(
            f"  #{item['number']} {item['my_turn']:<20} {item['approval']:<17} by {approvers}; "
            f"{item['unresolved_threads']} unresolved, {item['unanswered_threads']} need reply  {item['title']}"
        )
    print("To review:")
    for item in out["items"]:
        print(f"{item['rank']:2d}. #{item['number']} [{item.get('area') or '-'}] {item['title']}")
        print(f"    {item['reason']}")
