"""The Issues tab: the viewer's open GitHub issues, grouped by area, with the projects that mention them.

    fetch      two GitHub searches, the open issues the viewer opened and the
               ones assigned to the viewer, merged by URL
    classify   one tool-less `claude -p` run gives each issue that has no area
               yet an area and a one-line summary in English (`summary`, shown
               on the page) and in Chinese (`summary_zh`, shown on hover);
               an entry kept from before the English summary has only a
               Chinese `summary` and is classified again. It reuses the
               existing areas and adds one only when none fits. An issue keeps
               its area until the user presses Reclassify all, which sends
               every open issue and replaces all areas. An issue whose title
               changed is classified again.
    mentions   each number in a project's `issues` list, and each `#<number>`
               in a project file or a project brief, matched to an issue of
               the project's repository; the item or decision whose entry
               holds a `#<number>` is named. The server reads the mentions
               again on each load, so a new project shows on its issues at
               once.

`refresh` does all three and writes data/issues.json (the issues with their
area, summary, and mentions) and data/issue_areas.json (the classification
kept across refreshes). Both writes hold one file lock, since the server and
the CLI are separate processes. When classification fails, the issues are
still written, the unclassified ones under no area, and the error is kept.

CLI:
    python3 issues.py refresh [--reclassify]   fetch, classify, write
    python3 issues.py show                     print data/issues.json
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import projects
import state_files
import triage

ISSUES_PATH = triage.DATA_DIR / "issues.json"
AREAS_PATH = triage.DATA_DIR / "issue_areas.json"
LOCK_PATH = triage.DATA_DIR / "issues.json"
MODEL = os.environ.get("ISSUES_MODEL", "claude-opus-5-5")
CLASSIFY_TIMEOUT_S = 600
BODY_LIMIT = 1500
SUMMARY_MAX_CHARS = 80
AREA_NAME_MAX_CHARS = 40
SEARCHES = ("is:issue is:open archived:false author:@me", "is:issue is:open archived:false assignee:@me")

ISSUES_QUERY = """
query($q: String!) {
  viewer { login }
  search(query: $q, type: ISSUE, first: 100) {
    nodes { ... on Issue {
      number title url body createdAt updatedAt
      author { login }
      repository { nameWithOwner }
      labels(first: 10) { nodes { name } }
      assignees(first: 10) { nodes { login } }
      comments { totalCount }
    } }
  }
}
"""

CLASSIFY_SCHEMA = {
    "type": "object",
    "properties": {
        "areas": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "description": {"type": "string"}},
                "required": ["name", "description"],
            },
        },
        "issues": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"url": {"type": "string"}, "area": {"type": "string"},
                               "summary": {"type": "string"}, "summary_zh": {"type": "string"}},
                "required": ["url", "area", "summary", "summary_zh"],
            },
        },
    },
    "required": ["areas", "issues"],
}

MENTION = re.compile(r"(?<![\w/])#(\d+)\b")
ENTRY_ID = re.compile(r"^\s*-\s+id:\s*[\"']?([^\"'#]+?)[\"']?\s*(?:#.*)?$")
TOP_KEY = re.compile(r"^([A-Za-z_]+):")
REPO_LINE = re.compile(r"^repo:\s*[\"']?([^\"'\s#]+)")
PARENT_LINE = re.compile(r"^parent:\s*[\"']?([^\"'\s#]+)")
LINKED = "issues list"
ENTRY_KINDS = {"items": "item", "decisions": "decision"}


class IssuesError(RuntimeError):
    pass


# ---------------------------------------------------------------- fetch


def fetch() -> tuple[str, list[dict]]:
    """The viewer's login and the open issues the viewer opened or is assigned, newest first."""
    viewer, found = "", {}
    for query in SEARCHES:
        data = triage._graphql(ISSUES_QUERY, q=query)
        viewer = data["viewer"]["login"]
        for node in data["search"]["nodes"]:
            if not node:
                continue
            issue = found.setdefault(node["url"], {
                "number": node["number"], "title": node["title"], "url": node["url"],
                "repo": node["repository"]["nameWithOwner"],
                "body": (node.get("body") or "")[:BODY_LIMIT],
                "created_at": node["createdAt"], "updated_at": node["updatedAt"],
                "author": (node.get("author") or {}).get("login"),
                "labels": [n["name"] for n in node["labels"]["nodes"]],
                "assignees": [n["login"] for n in node["assignees"]["nodes"]],
                "comments": node["comments"]["totalCount"],
                "roles": [],
            })
            role = "author" if "author:" in query else "assignee"
            if role not in issue["roles"]:
                issue["roles"].append(role)
    issues = sorted(found.values(), key=lambda i: i["created_at"], reverse=True)
    return viewer, issues


# ---------------------------------------------------------------- mentions


def _scan_project_file(path: Path) -> tuple[str | None, str | None, list[tuple[int, str]]]:
    """The file's own repo and parent, and each mentioned number with the item or decision whose entry holds it."""
    repo, parent, section, entry, found = None, None, None, None, []
    for line in path.read_text(encoding="utf-8").splitlines():
        top = TOP_KEY.match(line)
        if top:
            section, entry = top.group(1), None
            match = REPO_LINE.match(line)
            if match:
                repo = match.group(1)
            match = PARENT_LINE.match(line)
            if match and match.group(1) != "null":
                parent = match.group(1)
        elif section in ENTRY_KINDS:
            match = ENTRY_ID.match(line)
            if match and line[: len(line) - len(line.lstrip())] == "  ":
                entry = f"{ENTRY_KINDS[section]} {match.group(1).strip()}"
        for number in MENTION.findall(line):
            found.append((int(number), entry or "project"))
    # The `issues` list is read by the project loader's own parser, so every form it accepts counts.
    try:
        linked = projects.parse_yaml_subset(path.read_text(encoding="utf-8"), path).get("issues")
        found.extend((n, LINKED) for n in projects._issue_numbers(linked, str(path)))
    except projects.ProjectError:
        pass
    return repo, parent, found


def mentions(root: Path = projects.PROJECTS_ROOT) -> dict[tuple[str, int], list[dict]]:
    """Map (repo, issue number) to the places that mention it: project id, suggested or not, and where.

    Project files are `<root>/*.project.yaml` and `<root>/suggested/*.project.yaml`;
    a brief is any Markdown file under `<root>/briefs/<project id>/`, and takes
    that project's repository. A project without `repo` takes its nearest
    ancestor's, as the project tree does. A number names a PR as often as an issue; the
    caller keeps only the numbers of the issues it fetched.
    """
    places: dict[tuple[str, int], list[dict]] = {}
    scanned: dict[str, tuple[str | None, str | None, list[tuple[int, str]], bool]] = {}

    def repo_of(project_id: str | None) -> str | None:
        seen = set()
        while project_id and project_id in scanned and project_id not in seen:
            seen.add(project_id)
            repo, parent, _, _ = scanned[project_id]
            if repo:
                return repo
            project_id = parent
        return None

    def add(repo, number, project_id, where, suggested):
        if not repo:
            return
        entries = places.setdefault((repo, number), [])
        entry = {"project": project_id, "where": where, "suggested": suggested}
        if entry not in entries:
            entries.append(entry)

    for suggested, folder in ((False, root), (True, root / "suggested")):
        for path in sorted(folder.glob(f"*{projects.PROJECT_SUFFIX}")):
            project_id = path.name[: -len(projects.PROJECT_SUFFIX)]
            try:
                repo, parent, found = _scan_project_file(path)
            except (OSError, UnicodeDecodeError):
                continue
            scanned.setdefault(project_id, (repo, parent, found, suggested))
    for project_id, (_, _, found, suggested) in scanned.items():
        for number, where in found:
            add(repo_of(project_id), number, project_id, where, suggested)
    briefs = root / "briefs"
    for path in sorted(briefs.glob("*/**/*.md")) if briefs.is_dir() else []:
        project_id = path.relative_to(briefs).parts[0]
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        for number in {int(n) for n in MENTION.findall(text)}:
            add(repo_of(project_id), number, project_id, f"brief {path.relative_to(briefs / project_id)}", False)
    return places


# ---------------------------------------------------------------- classify


def _title_key(issue: dict) -> str:
    return hashlib.sha1(issue["title"].encode()).hexdigest()[:12]


def load_areas() -> dict:
    data = state_files.read_json(AREAS_PATH, {})
    if not isinstance(data, dict):
        data = {}
    areas = data.get("areas") if isinstance(data.get("areas"), dict) else {}
    issues = data.get("issues") if isinstance(data.get("issues"), dict) else {}
    return {"areas": areas, "issues": issues, "classified_at": data.get("classified_at")}


def _classify_prompt(areas: dict, members: dict[str, list[str]], issues: list[dict]) -> str:
    existing = [{"name": name, "description": desc, "issues": members.get(name, [])} for name, desc in areas.items()]
    todo = [{"url": i["url"], "repo": i["repo"], "number": i["number"], "title": i["title"],
             "labels": i["labels"], "body": i["body"]} for i in issues]
    return f"""Classify the user's open GitHub issues into areas for a dashboard. The issues
come from a compiler project (MLIR passes, NoC communication, distribution,
task merging, tooling, and so on).

An area is the part of the system whose behavior must change to close the
issue: a pass, a group of passes, an analysis, or a tool. Group by what owns
the fix, not by the feature that first exposed the problem. For example, two
issues that a new communication template exposed, one in an index-folding
pass and one in a task-merging pass, belong to those two passes' areas, not
to a communication area.

Existing areas, with the titles of the issues already in each:
{json.dumps(existing, ensure_ascii=False, indent=1)}

Issues to classify:
{json.dumps(todo, ensure_ascii=False, indent=1)}

Rules:
- Put each issue in exactly one area. Reuse an existing area when it fits;
  add a new one only when none does. Aim for 4 to 8 areas in total, each with
  at least two issues when the issues allow it.
- An area name is English, at most 4 words and {AREA_NAME_MAX_CHARS} characters,
  and names the component, for example "NoC lowering" or "Task merging".
- An area description is one sentence in Chinese, technical terms in English:
  what the area covers.
- A summary is one line in simple English, at most {SUMMARY_MAX_CHARS}
  characters: what is wrong or missing. Do not repeat the title word for
  word, and do not name issue or PR numbers.
- summary_zh is the same summary in Chinese, technical terms in English, at
  most {SUMMARY_MAX_CHARS} characters.
- Return in "areas" every area that you assign an issue to (existing ones
  with their current description), and in "issues" every issue above,
  each once, by its exact url."""


def _run_claude(prompt: str) -> dict:
    cmd = ["claude", "-p", "--output-format", "json", "--json-schema", json.dumps(CLASSIFY_SCHEMA),
           "--tools", "", "--no-session-persistence", "--model", MODEL]
    raw = json.loads(triage._run(cmd, stdin=prompt, timeout=CLASSIFY_TIMEOUT_S))
    if raw.get("is_error"):
        raise IssuesError(f"claude -p returned an error: {str(raw.get('result'))[:300]}")
    result = raw.get("structured_output")
    if result is None:
        match = re.search(r"\{.*\}", raw.get("result") or "", flags=re.S)
        if not match:
            raise IssuesError("claude -p returned no JSON classification")
        result = json.loads(match.group(0))
    return result


def _validate(result, todo: list[dict], areas: dict) -> tuple[dict, dict]:
    """The areas to add or keep and each classified issue, or IssuesError when the result is unusable."""
    if not isinstance(result, dict) or not isinstance(result.get("areas"), list) or not isinstance(result.get("issues"), list):
        raise IssuesError("the classification needs an areas list and an issues list")
    named = dict(areas)
    for area in result["areas"]:
        name = str(area.get("name", "")).strip() if isinstance(area, dict) else ""
        desc = str(area.get("description", "")).strip() if isinstance(area, dict) else ""
        if not name or len(name) > AREA_NAME_MAX_CHARS or not desc:
            raise IssuesError(f"bad area: {area!r}"[:300])
        named[name] = desc
    wanted = {i["url"] for i in todo}
    got: dict[str, dict] = {}
    for entry in result["issues"]:
        if not isinstance(entry, dict) or entry.get("url") not in wanted or entry["url"] in got:
            raise IssuesError(f"unexpected or repeated issue in the classification: {entry!r}"[:300])
        if entry.get("area") not in named:
            raise IssuesError(f"issue {entry['url']} is put in an area that is not listed: {entry.get('area')!r}")
        summaries = {}
        for key in ("summary", "summary_zh"):
            text = str(entry.get(key, "")).strip()
            if not text or len(text) > SUMMARY_MAX_CHARS * 2:
                raise IssuesError(f"bad {key} for {entry['url']}: {text!r}"[:300])
            summaries[key] = text
        got[entry["url"]] = {"area": entry["area"], **summaries}
    missing = wanted - set(got)
    if missing:
        raise IssuesError(f"the classification left out {len(missing)} issues")
    return named, got


def _entry_current(entry, issue: dict) -> bool:
    """Whether a kept classification entry still covers the issue: same title, and both summaries."""
    return isinstance(entry, dict) and entry.get("title_key") == _title_key(issue) and "summary_zh" in entry


def _entry_summaries(entry: dict) -> tuple[str | None, str | None]:
    """The English and Chinese summary of a kept entry; one from before the English summary has only Chinese."""
    if "summary_zh" in entry:
        return entry.get("summary"), entry.get("summary_zh")
    return None, entry.get("summary")


def classify(issues: list[dict], kept: dict, reclassify: bool) -> dict:
    """The classification after this refresh: kept entries of open issues, plus new ones from Claude.

    `kept` is what load_areas returned. Raises IssuesError when Claude fails;
    the caller then keeps `kept` for the issues it already covers.
    """
    areas = {} if reclassify else dict(kept["areas"])
    old = {} if reclassify else kept["issues"]
    current = {i["url"]: i for i in issues}
    entries = {url: e for url, e in old.items()
               if url in current and _entry_current(e, current[url]) and e.get("area") in areas}
    todo = [i for i in issues if i["url"] not in entries]
    if todo:
        members: dict[str, list[str]] = {}
        for url, e in entries.items():
            members.setdefault(e["area"], []).append(current[url]["title"])
        areas, got = _validate(_run_claude(_classify_prompt(areas, members, todo)), todo, areas)
        for issue in todo:
            entries[issue["url"]] = {**got[issue["url"]], "title_key": _title_key(issue)}
    used = {e["area"] for e in entries.values()}
    return {"areas": {name: desc for name, desc in areas.items() if name in used}, "issues": entries,
            "classified_at": datetime.now(timezone.utc).isoformat() if todo else kept.get("classified_at")}


# ---------------------------------------------------------------- refresh


def _unclassified(issues: list[dict], kept: dict) -> list[str]:
    return sorted(i["url"] for i in issues if not _entry_current(kept["issues"].get(i["url"]), i))


def refresh(reclassify: bool = False, retry_failed: bool = True, log=print) -> dict:
    """Fetch, classify the issues that need it, find the mentions, and write both files.

    With `retry_failed` false (the server's poller), Claude is not asked again
    for the same unclassified issues whose last classification failed; the
    error stays until the set changes or the user presses a button.
    """
    error = None
    # The fetch is inside the lock, so a slower concurrent refresh cannot write an older issue list over a newer one.
    with state_files.file_lock(LOCK_PATH):
        log("Fetching issues from GitHub…")
        viewer, issues = fetch()
        kept = load_areas()
        failed = state_files.read_json(AREAS_PATH, {}) or {}
        failed = failed.get("failed") if isinstance(failed, dict) else None
        todo = _unclassified(issues, kept)
        if not reclassify and not retry_failed and todo and failed and failed.get("urls") == todo:
            error = failed.get("error")
            classification = kept
        else:
            if reclassify or todo:
                log(f"Classifying with {MODEL}…")
            try:
                classification = classify(issues, kept, reclassify)
                state_files.write_json(AREAS_PATH, classification, ensure_ascii=False, indent=1)
            except (IssuesError, triage.TriageError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
                error = f"Classification failed: {exc}"
                log(error)
                classification = kept
                state_files.write_json(AREAS_PATH, {**kept, "failed": {"urls": todo, "error": error}},
                                       ensure_ascii=False, indent=1)
        places = mentions()
        for issue in issues:
            entry = classification["issues"].get(issue["url"])
            fresh = isinstance(entry, dict) and entry.get("title_key") == _title_key(issue)
            issue["area"] = entry["area"] if fresh and entry.get("area") in classification["areas"] else None
            # A failed classification keeps an old entry, so its Chinese summary still shows on hover.
            issue["summary"], issue["summary_zh"] = _entry_summaries(entry) if fresh else (None, None)
            issue["mentions"] = places.get((issue["repo"], issue["number"]), [])
            issue.pop("body", None)
        result = {"viewer": viewer, "fetched_at": datetime.now(timezone.utc).isoformat(),
                  "classified_at": classification.get("classified_at"), "model": MODEL,
                  "areas": classification["areas"], "issues": issues, "error": error}
        state_files.write_json(ISSUES_PATH, result, ensure_ascii=False, indent=1)
    log(f"{len(issues)} open issues" + (f"; {error}" if error else ""))
    return result


def load() -> dict | None:
    data = state_files.read_json(ISSUES_PATH)
    return data if isinstance(data, dict) else None


def with_mentions(data: dict) -> dict:
    """`data` with each issue's mentions read again from the project files and briefs."""
    places = mentions()
    return {**data, "issues": [{**issue, "mentions": places.get((issue.get("repo"), issue.get("number")), [])}
                               for issue in data.get("issues") or [] if isinstance(issue, dict)]}


def main(argv: list[str]) -> int:
    try:
        if argv and argv[0] == "refresh" and set(argv[1:]) <= {"--reclassify"}:
            result = refresh(reclassify="--reclassify" in argv[1:], log=lambda line: print(line, file=sys.stderr))
            return 1 if result["error"] else 0
        if argv == ["show"]:
            json.dump(load(), sys.stdout, ensure_ascii=False, indent=1)
            print()
            return 0
    except (IssuesError, triage.TriageError, OSError, subprocess.TimeoutExpired) as exc:
        print(exc, file=sys.stderr)
        return 1
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
