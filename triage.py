"""Fetch the PRs to review, compute priority signals, and rank them.

The viewer's own PRs that reviewers assigned back come along unranked, with
their approval state and unresolved review threads.

A signal formula ranks the PRs. `claude -p` writes each PR's summary, area,
and domain fit from its description, once per description: the results are
cached, so only new or changed PRs reach Claude.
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
# Claude's summary, area, and domain fit per PR, keyed by what the annotation read.
ANNOTATIONS_PATH = DATA_DIR / "pr_annotations.json"
ANNOTATION_KEEP_DAYS = 30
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

ANNOTATION_SCHEMA = {
    "type": "object",
    "properties": {
        "annotations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "number": {"type": "integer"},
                    "summary": {"type": "string"},
                    "area": {"type": "string"},
                    "domain_fit": {"type": "string", "enum": ["high", "medium", "low"]},
                },
                "required": ["number", "summary", "area", "domain_fit"],
            },
        }
    },
    "required": ["annotations"],
}


class TriageError(RuntimeError):
    pass


def _run(cmd: list[str], *, stdin: str | None = None, timeout: int = 120) -> str:
    # `claude -p` refuses to start when it inherits CLAUDECODE from an enclosing
    # Claude Code session; the annotation call is a separate tool-less session.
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


TURN_WEIGHT = {"not_reviewed": 20, "updated_since_review": 25, "waiting_on_author": 0}
FIT_WEIGHT = {"high": 20, "medium": 5, "low": -10}


def priority_score(pr: dict) -> float:
    """Score one PR from its signals and its domain fit; higher is reviewed earlier."""
    score = TURN_WEIGHT[pr["turn"]] + FIT_WEIGHT.get(pr.get("domain_fit"), 0)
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


def order_prs(prs: list[dict]) -> list[dict]:
    """Order PRs for review: waiting-on-author PRs last, the rest by score.

    A PR takes the best score among itself and the listed PRs stacked above it,
    and among equal scores the lower PR of a stack goes first, so the bottom of
    a stack never comes after a PR that depends on it.
    """
    # `blocks` and `stacked_on` hold numbers within the PR's own repo.
    listed = {(pr["repo"], pr["number"]): pr for pr in prs}
    own = {key: priority_score(pr) for key, pr in listed.items()}

    def effective(pr: dict) -> float:
        above = [
            (pr["repo"], n)
            for n in pr["blocks"]
            if (pr["repo"], n) in listed and listed[(pr["repo"], n)]["turn"] != "waiting_on_author"
        ]
        return max([own[(pr["repo"], pr["number"])]] + [own[key] for key in above])

    def depth(pr: dict) -> int:
        count, parent, seen = 0, (pr["repo"], pr["stacked_on"]), {(pr["repo"], pr["number"])}
        while parent in listed and parent not in seen:
            seen.add(parent)
            count += 1
            parent = (pr["repo"], listed[parent]["stacked_on"])
        return count

    return sorted(
        prs,
        key=lambda pr: (
            pr["turn"] == "waiting_on_author",
            -effective(pr),
            depth(pr),
            -own[(pr["repo"], pr["number"])],
            pr["repo"],
            pr["number"],
        ),
    )


TURN_REASON = {"not_reviewed": "還沒 review", "updated_since_review": "上次 review 後有更新", "waiting_on_author": "等 author"}


def order_reason(pr: dict, listed: set[tuple[str, int]]) -> str:
    """One line naming the signals that put the PR at its position; `listed` holds (repo, number)."""
    parts = [TURN_REASON[pr["turn"]]]
    if (pr["repo"], pr["stacked_on"]) in listed:
        parts.append(f"疊在 #{pr['stacked_on']} 上")
    if pr["blocks"]:
        parts.append(f"擋住 {len(pr['blocks'])} 個 PR")
    if pr["turn"] != "waiting_on_author" and pr["waiting_days"] >= 1:
        parts.append(f"等了 {pr['waiting_days']:.0f} 天")
    if pr["additions"] + pr["deletions"] <= QUICK_WIN_LINES:
        parts.append("小 diff")
    if pr["ci"] == "FAILURE":
        parts.append("CI 失敗")
    if pr["is_draft"]:
        parts.append("draft")
    if pr.get("domain_fit"):
        parts.append(f"fit {pr['domain_fit']}")
    return "、".join(parts)


def first_paragraph(body: str) -> str:
    for block in re.split(r"\n\s*\n", body):
        text = re.sub(r"^#+\s.*$", "", block, flags=re.M).strip()
        if text:
            return text[:300]
    return ""


def _annotation_input(pr: dict) -> dict:
    """The PR fields the annotation reads; its cache key covers exactly these."""
    return {k: pr[k] for k in ("repo", "number", "title", "body", "top_dirs")}


# Part of the cache key, so editing these instructions summarizes every PR again.
ANNOTATION_INSTRUCTIONS = """For each PR write:
- summary: 2-3 bullet lines in plain English, one per line, each starting with "- ".
  Say which area it changes and in which direction (what it adds, removes, or changes).
  Keep technical terms, pass names and identifiers as written. Base it on the
  description; do not invent details.
- area: a 1-4 word English area tag, e.g. "Comm library", "NoC lowering", "Alias placement".
- domain_fit: high, medium, or low: how close the change is to the reviewer's areas in the profile."""


def _annotation_key(pr: dict, profile: str) -> str:
    material = json.dumps(
        [_annotation_input(pr), profile, ANNOTATION_INSTRUCTIONS], ensure_ascii=False, sort_keys=True
    )
    return hashlib.sha1(material.encode()).hexdigest()


def _annotation_prompt(prs: list[dict], profile: str) -> str:
    payload = [_annotation_input(pr) for pr in prs]
    return f"""You describe pull requests for one reviewer's review queue.

Reviewer profile:
{profile}

{ANNOTATION_INSTRUCTIONS}

Return every PR exactly once, as JSON matching the schema.

PRs:
{json.dumps(payload, ensure_ascii=False, indent=1)}
"""


# Annotation reads short PR descriptions, so it runs on a fast model.
ANNOTATION_MODEL = "claude-sonnet-5-5"


def annotate_with_claude(prs: list[dict], profile: str) -> dict[int, dict]:
    """Return {number: {summary, area, domain_fit}} for the given PRs of one repo."""
    cmd = [
        "claude",
        "-p",
        "--output-format",
        "json",
        "--json-schema",
        json.dumps(ANNOTATION_SCHEMA),
        "--tools",
        "",
        "--no-session-persistence",
    ]
    cmd += ["--model", os.environ.get("PR_TRIAGE_MODEL", ANNOTATION_MODEL)]
    raw = json.loads(_run(cmd, stdin=_annotation_prompt(prs, profile), timeout=CLAUDE_TIMEOUT_S))
    if raw.get("is_error"):
        raise TriageError(f"claude -p returned an error: {str(raw.get('result'))[:300]}")
    result = raw.get("structured_output")
    if result is None:
        text = raw.get("result") or ""
        match = re.search(r"\{.*\}", text, flags=re.S)
        if not match:
            raise TriageError("claude -p returned no JSON annotations.")
        result = json.loads(match.group(0))
    annotations = result["annotations"]
    known = sorted(pr["number"] for pr in prs)
    returned = sorted(a["number"] for a in annotations)
    if returned != known:
        raise TriageError(f"claude -p annotated {returned}, expected {known}.")
    return {a["number"]: {k: a[k] for k in ("summary", "area", "domain_fit")} for a in annotations}


def annotate(prs: list[dict], *, force: bool, failed: dict | None = None, log=print) -> tuple[str | None, dict | None]:
    """Set summary, area, and domain_fit on each PR; return Claude's error and the failure record.

    Annotations are cached by the PR fields and the profile they read, so only
    new or changed PRs go to Claude; `force` sends every PR. A PR Claude could
    not annotate gets its description's first paragraph and no domain fit, and
    is retried on the next refresh. When `failed` (the record a failed run
    returned) names exactly the PRs still missing, Claude is not asked again
    and its error is returned again.
    """
    profile = PROFILE_PATH.read_text() if PROFILE_PATH.exists() else NO_PROFILE
    cache = state_files.read_json(ANNOTATIONS_PATH, {})
    fresh: dict[str, dict] = {}
    keys = {(pr["repo"], pr["number"]): _annotation_key(pr, profile) for pr in prs}
    missing = [pr for pr in prs if force or keys[(pr["repo"], pr["number"])] not in cache]
    missing_keys = sorted(keys[(pr["repo"], pr["number"])] for pr in missing)
    error = None
    failure = None
    if missing and not force and failed and failed.get("keys") == missing_keys:
        error, failure = failed.get("error"), failed
        log("Not asking Claude again for the PRs whose summaries failed last time; press Refresh to retry.")
    elif missing:
        log(f"Summarizing {len(missing)} new or changed PRs with claude -p ...")
        try:
            # Numbers are unique only within a repo; one call per repo keeps the reply unambiguous.
            for repo in sorted({pr["repo"] for pr in missing}):
                batch = [pr for pr in missing if pr["repo"] == repo]
                for number, annotation in annotate_with_claude(batch, profile).items():
                    fresh[keys[(repo, number)]] = annotation
        except (TriageError, subprocess.TimeoutExpired, json.JSONDecodeError, KeyError) as exc:
            error = str(exc)
            failure = {"keys": [k for k in missing_keys if k not in fresh], "error": error}
            log(f"Claude summaries failed; showing description excerpts. {error}")
    else:
        log("No new or changed PR descriptions; reusing the summaries.")

    now = _iso(datetime.now(timezone.utc))
    cutoff = _iso(datetime.now(timezone.utc) - timedelta(days=ANNOTATION_KEEP_DAYS))
    # The Claude calls run unlocked; a CLI run may have written the file meanwhile.
    with state_files.file_lock(ANNOTATIONS_PATH):
        cache = {**state_files.read_json(ANNOTATIONS_PATH, {}), **fresh}
        for pr in prs:
            annotation = cache.get(keys[(pr["repo"], pr["number"])])
            if annotation:
                annotation["used_at"] = now
                pr.update({k: annotation[k] for k in ("summary", "area", "domain_fit")})
            else:
                pr.update(summary=first_paragraph(pr["body"]), area="", domain_fit=None)
        cache = {k: v for k, v in cache.items() if (v.get("used_at") or now) >= cutoff}
        state_files.write_json(ANNOTATIONS_PATH, cache, ensure_ascii=False, indent=1)
    return error, failure


def load_result() -> dict | None:
    if RESULT_PATH.exists():
        return json.loads(RESULT_PATH.read_text())
    return None


def refresh(sources: list[str], *, force_annotate: bool = False, retry_failed: bool = True, log=print) -> dict:
    """Fetch, summarize, and rank the PRs, and write the result.

    With `retry_failed` false (the server's poller), Claude is not asked again
    for the same PRs whose summaries failed in the last result.
    """
    last = load_result() or {}
    failed = None if retry_failed else last.get("annotation_failed")
    log(f"Fetching PRs from {', '.join(sources)} ...")
    viewer, raw_prs = fetch_prs(sources)
    log("Fetching my PRs assigned back to me ...")
    my_items_at = _iso(datetime.now(timezone.utc))
    raw_my_prs = fetch_my_prs()
    open_prs_by_repo = {}
    for repo in sorted({p["repository"]["nameWithOwner"] for p in raw_prs + raw_my_prs}):
        log(f"Fetching open PRs of {repo} for stack detection ...")
        open_prs_by_repo[repo] = fetch_open_prs(repo)
    prs = [summarize_pr(p, viewer, open_prs_by_repo[p["repository"]["nameWithOwner"]]) for p in raw_prs]
    log(f"Fetching PRs I reviewed, open or closed in the last {CLOSED_REPLY_DAYS} days, for author replies ...")
    reply_prs = {p["url"]: p for p in raw_prs + fetch_reviewed_prs_for_replies()}
    replies = [r for r in (author_reply(p, viewer) for p in reply_prs.values()) if r]
    # The page orders these; it knows the auto-merge state and the analysis sessions.
    my_items = [summarize_my_pr(p, viewer, open_prs_by_repo[p["repository"]["nameWithOwner"]]) for p in raw_my_prs]

    error, failure = annotate(prs, force=force_annotate, failed=failed, log=log)
    listed = {(pr["repo"], pr["number"]) for pr in prs}
    items = []
    for position, pr in enumerate(order_prs(prs), start=1):
        item = {k: v for k, v in pr.items() if k != "body"}
        items.append({**item, "reason": order_reason(pr, listed), "rank": position})

    result = {
        "generated_at": _iso(datetime.now(timezone.utc)),
        "viewer": viewer,
        "sources": sources,
        "annotation_error": error,
        "annotation_failed": failure,
        "items": items,
        "my_items": my_items,
        "my_items_at": my_items_at,
        "replies": replies,
    }
    # The server and a command-line run can both write RESULT_PATH.
    with state_files.file_lock(RESULT_PATH):
        # Summarizing takes minutes; a run that wrote during it holds newer my_items.
        current = load_result()
        if current and (current.get("my_items_at") or "") > my_items_at:
            result["my_items"], result["my_items_at"] = current["my_items"], current["my_items_at"]
        state_files.write_json(RESULT_PATH, result, ensure_ascii=False, indent=1)
    log(f"Done: {len(items)} PRs ranked; {len(my_items)} of my PRs; {len(replies)} with author replies.")
    return result


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--include-reviewed", action="store_true")
    parser.add_argument("--force-annotate", action="store_true", help="summarize every PR again")
    args = parser.parse_args()
    chosen = ["assigned"] + (["reviewed"] if args.include_reviewed else [])
    out = refresh(chosen, force_annotate=args.force_annotate)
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
