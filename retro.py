"""Weekly retro of the development and agent workflow: collect facts, draft, decide, close.

One retro is one directory under the retros root, named by ISO week
(`2026-W48`). Its files say where it stands, so the page derives the state
from them and nothing else:

    facts.json      what happened in the period; written by `collect`, no LLM
    draft.json      frictions and experiment candidates; written by a
                    `claude -p` run of the weekly-retro skill
    decisions.json  the user's choices; written only through `decide`
    retro.md        the closed record; written by `close`

A period starts where the last closed retro ended (or 7 days back when there
is none) and ends when facts are collected. The experiments to check this
week are the ones the last closed retro chose, plus the ones it adjusted.

The retro also prunes the user's global rules (AGENTS.md in the agent config).
`collect` lists each top-level bullet as a rule with an id hashed from its
section and text, so a rule edited since is a new rule. A rule is eligible
for retirement once it has not changed for RULE_PROTECTION and the user has
not kept it in an earlier retro. The draft proposes at most MAX_RETIRE
eligible rules; `run` checks that against facts.json once and copies each
proposed rule's section and text into the draft, so a later `collect` or edit
of AGENTS.md cannot invalidate the draft. The user marks each retire or keep;
`retire` deletes the retired ones, one commit each, and marks them applied.

CLI:
    python3 retro.py collect [week]   write facts.json and print its metrics
    python3 retro.py run [week]       collect, then draft with claude -p
    python3 retro.py state [week]     print the state the page shows
    python3 retro.py close <week>     write retro.md and close the week
    python3 retro.py mark-applied <week> <id>
                                      record that the apply session committed an experiment
    python3 retro.py retire <week>    delete the rules marked retire from AGENTS.md, one commit each
"""

from __future__ import annotations

import json
import os
import re
import statistics
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import hashlib

import projects
import settings
import state_files

RETROS_ROOT = Path(os.environ.get("RETROS_ROOT", settings.NOTES_ROOT / "retros")).expanduser()
WORKSPACE = projects.WORKSPACE
SKILLS_ROOT = Path(os.environ.get("RETRO_SKILLS_ROOT", settings.AGENT_CONFIG_ROOT)).expanduser()
CLAUDE_PROJECTS = Path("~/.claude/projects").expanduser()
CODEX_SESSIONS = Path("~/.codex/sessions").expanduser()
TOOL = Path(__file__).resolve()
AGENTS_RULES = Path(os.environ.get("RETRO_AGENTS_RULES", SKILLS_ROOT / "AGENTS.md")).expanduser()

DEFAULT_PERIOD = timedelta(days=7)
DRAFT_MODEL = os.environ.get("RETRO_DRAFT_MODEL", "claude-opus-5-5")
DRAFT_TIMEOUT_S = 1200
WEEK_NAME = re.compile(r"\d{4}-W\d{2}")

MAX_CHOSEN = 2
LANDINGS = ("skill", "claude-md", "memory", "hook", "project", "habit")
PREVIOUS_VERDICTS = ("keep", "adjust", "drop")
FRICTION_VERDICTS = ("problem", "not", "known")
MAX_RETIRE = 3
RULE_PROTECTION = timedelta(weeks=4)
RETIRE_CATEGORIES = ("subsumed", "model-default", "obsolete", "too-specific")
RETIRE_VERDICTS = ("retire", "keep")
# A commit that retires a rule names the rule's id in this trailer.
RULE_ID_TRAILER = "Rule-Id"

# A typed prompt that starts with one of these is a harness message, not the user's words.
HARNESS_PREFIXES = ("<task-notification", "<local-command", "<bash-", "<system-reminder", "Caveat:",
                    "[Request interrupted", "<user-prompt-submit-hook")
# Context the IDE or harness adds around what the user typed.
INJECTED_CONTEXT = re.compile(r"<(ide_[a-z_]+|system-reminder)>.*?</\1>", re.S)
COMMAND_NAME = re.compile(r"<command-name>/?([^<\s]+)</command-name>")
TIMESTAMP = re.compile(rb'"timestamp":"([^"]+)"')
# Two entries further apart than this belong to separate stretches of work.
ACTIVE_GAP = timedelta(minutes=15)
WAITING_REVIEW_DAYS = 2
MANY_REVIEWS = 3

_lock = threading.Lock()


class RetroError(Exception):
    pass


# ---------------------------------------------------------------- files


def week_of(moment: datetime) -> str:
    iso = moment.astimezone().isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def week_dir(week: str) -> Path:
    if not WEEK_NAME.fullmatch(week):
        raise RetroError(f"bad week {week!r}; expected e.g. 2026-W48")
    return RETROS_ROOT / week


def _read(path: Path, default=None):
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return default


def _write(path: Path, data) -> None:
    state_files.write_json(path, data, ensure_ascii=False, indent=1)


def weeks() -> list[str]:
    if not RETROS_ROOT.exists():
        return []
    return sorted(p.name for p in RETROS_ROOT.iterdir() if p.is_dir() and WEEK_NAME.fullmatch(p.name))


def closed_at(week: str) -> datetime | None:
    value = (_read(week_dir(week) / "decisions.json", {}) or {}).get("closed_at")
    return datetime.fromisoformat(value) if value else None


def current_week(now: datetime | None = None) -> str:
    """The open retro if one exists, else this calendar week."""
    open_weeks = [w for w in weeks() if closed_at(w) is None]
    return open_weeks[-1] if open_weeks else week_of(now or datetime.now(timezone.utc))


def _last_closed_before(week: str) -> str | None:
    closed = [w for w in weeks() if w < week and closed_at(w) is not None]
    return closed[-1] if closed else None


def carried_experiments(week: str) -> list[dict]:
    """The experiments this week checks: the last closed retro's new choices and the ones it adjusted."""
    last = _last_closed_before(week)
    if last is None:
        return []
    decisions = _read(week_dir(last) / "decisions.json", {}) or {}
    facts = _read(week_dir(last) / "facts.json", {}) or {}
    # A carried id names its week, so ids chosen in different weeks never collide.
    carried = [dict(e, id=f"{last}/{e['id']}", since=last) for e in decisions.get("chosen", [])]
    verdicts = decisions.get("previous", {})
    carried += [e for e in facts.get("previous_experiments", []) if verdicts.get(e["id"]) == "adjust"]
    return carried


def rejected_candidates(week: str) -> list[dict]:
    """The candidates the user turned down in every closed retro before this week, newest first."""
    out = []
    for w in sorted((w for w in weeks() if w < week and closed_at(w) is not None), reverse=True):
        rejected = (_read(week_dir(w) / "decisions.json", {}) or {}).get("rejected", [])
        draft = _read(week_dir(w) / "draft.json", {}) or {}
        out += [{"week": w, "change": c["change"], "addresses": c.get("addresses", [])}
                for c in draft.get("candidates", []) if c["id"] in rejected]
    return out


def kept_rules(week: str) -> dict[str, str]:
    """Rule ids the user kept in a closed retro before this week, each with the latest such week."""
    out: dict[str, str] = {}
    for w in (w for w in weeks() if w < week and closed_at(w) is not None):
        verdicts = (_read(week_dir(w) / "decisions.json", {}) or {}).get("retire", {})
        out.update({rule_id: w for rule_id, v in verdicts.items() if v == "keep"})
    return out


# ---------------------------------------------------------------- global rules


def rule_id(section: str, text: str) -> str:
    return "r" + hashlib.sha1(f"{section}\n{' '.join(text.split())}".encode()).hexdigest()[:8]


def parse_rules(text: str) -> list[dict]:
    """Each top-level bullet under a `##` or `###` heading, with its 1-based inclusive line range.

    A bullet runs from its `- ` line through the indented lines after it; a
    blank line, a heading, or unindented text (an unindented fence too) ends
    it. A fenced block belongs to the bullet it starts inside.
    """
    rules: list[dict] = []
    section = None
    current = None
    fence = False
    for number, line in enumerate(text.split("\n"), 1):
        is_fence = line.lstrip().startswith("```")
        if is_fence and not fence and not line[:1].isspace():
            current = None
        if fence or is_fence:
            if is_fence:
                fence = not fence
            if current is not None:
                current["end"] = number
                current["lines"].append(line)
            continue
        heading = re.match(r"^#{2,3}\s+(.+?)\s*$", line)
        if heading:
            section, current = heading.group(1), None
        elif line.startswith("- ") and section is not None:
            current = {"section": section, "start": number, "end": number, "lines": [line[2:]]}
            rules.append(current)
        elif current is not None and line.strip() and line[0] in " \t":
            current["end"] = number
            current["lines"].append(line.strip())
        else:
            current = None
    for r in rules:
        r["text"] = " ".join(" ".join(r.pop("lines")).split())
        r["id"] = rule_id(r["section"], r["text"])
    return rules


def _blame(path: Path) -> dict[int, tuple[datetime, str]]:
    """Each line's last change: its author time and its commit subject. Uncommitted lines get the current time."""
    out = _run(["git", "blame", "--line-porcelain", "--", path.name], cwd=path.parent)
    lines: dict[int, tuple[datetime, str]] = {}
    number, moment, subject = 0, None, ""
    for line in out.splitlines():
        if line.startswith("\t"):
            lines[number] = (moment, subject)
        elif re.match(r"^[0-9a-f]{40} \d+ \d+", line):
            number = int(line.split()[2])
        elif line.startswith("author-time "):
            moment = datetime.fromtimestamp(int(line.split()[1]), timezone.utc)
        elif line.startswith("summary "):
            subject = line[len("summary "):]
    return lines


def collect_rules(week: str, now: datetime) -> dict:
    """The global rules, each with its last change and whether a draft may propose retiring it."""
    blame = _blame(AGENTS_RULES)
    kept = kept_rules(week)
    entries = []
    for r in parse_rules(AGENTS_RULES.read_text()):
        changes = [blame[n] for n in range(r["start"], r["end"] + 1) if n in blame]
        moment, subject = max(changes, key=lambda c: c[0]) if changes else (now, "")
        entries.append({"id": r["id"], "section": r["section"], "text": r["text"],
                        "changed": moment.isoformat(), "changed_by": subject, "kept_in": kept.get(r["id"]),
                        "eligible": moment <= now - RULE_PROTECTION and r["id"] not in kept})
    return {"file": str(AGENTS_RULES), "protection_days": RULE_PROTECTION.days, "entries": entries}


# ---------------------------------------------------------------- collecting facts


def _run(cmd: list[str], cwd: Path | None = None, timeout: int = 120) -> str:
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RetroError(f"{' '.join(cmd[:3])}: {proc.stderr.strip()[:300]}")
    return proc.stdout


def _ts(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def _in(moment: datetime | None, start: datetime, end: datetime) -> bool:
    return moment is not None and start <= moment < end


def _hours(delta: timedelta) -> float:
    return round(delta.total_seconds() / 3600, 1)


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 1) if values else None


def collect_prs(start: datetime, end: datetime, planned: set[int]) -> dict:
    """My PRs touched in the period, and the reviews I gave on others' PRs."""
    repo = _run(["gh", "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"], cwd=WORKSPACE).strip()
    me = _run(["gh", "api", "user", "-q", ".login"]).strip()
    since = (start - timedelta(days=1)).date().isoformat()
    fields = "number,title,state,isDraft,createdAt,mergedAt,additions,deletions,url,reviews,headRefName"
    mine = json.loads(_run(["gh", "pr", "list", "-R", repo, "--author", "@me", "--state", "all", "--limit", "300",
                            "--search", f"updated:>={since}", "--json", fields]))
    authored = []
    for pr in mine:
        others = sorted((r for r in pr.get("reviews") or [] if (r.get("author") or {}).get("login") != me),
                        key=lambda r: r.get("submittedAt") or "")
        created, merged = _ts(pr["createdAt"]), _ts(pr.get("mergedAt"))
        first = _ts(others[0]["submittedAt"]) if others else None
        authored.append({
            "number": pr["number"], "title": pr["title"], "url": pr["url"], "branch": pr["headRefName"],
            "state": "DRAFT" if pr["isDraft"] and pr["state"] == "OPEN" else pr["state"],
            "created": pr["createdAt"], "merged": pr.get("mergedAt"),
            "lines": pr["additions"] + pr["deletions"],
            "reviews_by_others": len(others),
            "reviewers": sorted({(r.get("author") or {}).get("login", "?") for r in others}),
            "first_review_hours": _hours(first - created) if first else None,
            "cycle_days": round((merged - created).total_seconds() / 86400, 1) if merged else None,
            "open_days": round((end - created).total_seconds() / 86400, 1) if not merged else None,
            "opened_in_period": _in(created, start, end),
            "merged_in_period": _in(merged, start, end),
            "planned": pr["number"] in planned,
        })
    reviewed = json.loads(_run(["gh", "pr", "list", "-R", repo, "--state", "all", "--limit", "300",
                                "--search", f"reviewed-by:@me -author:@me updated:>={since}",
                                "--json", "number,title,url,author,reviews"]))
    given = []
    for pr in reviewed:
        mine_in_period = [r for r in pr.get("reviews") or []
                          if (r.get("author") or {}).get("login") == me and _in(_ts(r.get("submittedAt")), start, end)]
        if mine_in_period:
            given.append({"number": pr["number"], "title": pr["title"], "url": pr["url"],
                          "author": (pr.get("author") or {}).get("login"), "reviews": len(mine_in_period)})
    return {"authored": authored, "reviews_given": given}


def collect_git(start: datetime, end: datetime) -> dict:
    email = _run(["git", "config", "user.email"], cwd=WORKSPACE).strip()
    log = _run(["git", "log", "--all", f"--author={email}", f"--since={start.isoformat()}",
                f"--until={end.isoformat()}", "--format=%H%x09%cI%x09%s"], cwd=WORKSPACE)
    commits = [line.split("\t", 2) for line in log.splitlines() if line]
    refs = _run(["git", "for-each-ref", "refs/heads", "--format=%(refname:short)%09%(committerdate:iso-strict)"],
                cwd=WORKSPACE)
    branches = sorted(name for name, date in (line.split("\t") for line in refs.splitlines() if "\t" in line)
                      if _in(_ts(date), start, end))
    return {"commits": len({c[0] for c in commits}), "active_branches": branches}


def _typed_prompt(entry: dict) -> str | None:
    if entry.get("type") != "user" or entry.get("isSidechain") or entry.get("isMeta"):
        return None
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, list):
        content = " ".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    if not isinstance(content, str):
        return None
    content = INJECTED_CONTEXT.sub("", content).strip()
    return content or None


def skill_uses(entry: dict) -> list[tuple[str, str]]:
    """The skills one transcript entry starts, as (name, how).

    how is "typed" for a slash command the user typed and "auto" for a Skill
    tool call the agent made on its own.
    """
    if entry.get("isSidechain"):
        return []
    if entry.get("type") == "user":
        text = _typed_prompt(entry)
        return [(name, "typed") for name in COMMAND_NAME.findall(text)] if text else []
    if entry.get("type") == "assistant":
        content = (entry.get("message") or {}).get("content")
        return [(block["input"]["skill"], "auto") for block in content or []
                if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") == "Skill"
                and isinstance(block.get("input"), dict) and isinstance(block["input"].get("skill"), str)]
    return []


def iter_skill_uses(path: Path, start: datetime, end: datetime):
    """Yield (moment, name, how) for each skill one Claude Code transcript starts inside the period."""
    with path.open("rb") as fh:
        for line in fh:
            if b'"type":"user"' not in line and b'"name":"Skill"' not in line:
                continue
            match = TIMESTAMP.search(line)
            moment = _ts(match.group(1).decode()) if match else None
            if not _in(moment, start, end):
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            for name, how in skill_uses(entry):
                yield moment, name, how


def _session_summary(path: Path, start: datetime, end: datetime) -> dict | None:
    """One Claude Code session's activity inside the period, or None when it had none."""
    stamps: list[datetime] = []
    prompts: list[str] = []
    skills: set[str] = set()
    with path.open("rb") as fh:
        for line in fh:
            match = TIMESTAMP.search(line)
            moment = _ts(match.group(1).decode()) if match else None
            if not _in(moment, start, end):
                continue
            stamps.append(moment)
            if b'"type":"user"' not in line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            text = _typed_prompt(entry)
            if text is None:
                continue
            skills.update(name for name, how in skill_uses(entry) if how == "typed")
            if not text.lstrip().startswith(HARNESS_PREFIXES):
                prompts.append(text)
    if not stamps:
        return None
    stamps.sort()
    active = sum((b - a for a, b in zip(stamps, stamps[1:]) if b - a <= ACTIVE_GAP), timedelta())
    first = next((p for p in prompts if not p.lstrip().startswith("<command-")), prompts[0] if prompts else "")
    first = re.sub(r"<[^>]+>", " ", first)
    return {
        "id": path.stem, "workspace": path.parent.name,
        "start": stamps[0].isoformat(), "end": stamps[-1].isoformat(),
        "active_hours": _hours(active), "prompts": len(prompts),
        "skills": sorted(skills), "first_prompt": " ".join(first.split())[:240],
    }


def collect_sessions(start: datetime, end: datetime) -> dict:
    claude = []
    for path in CLAUDE_PROJECTS.glob("*/*.jsonl"):
        if datetime.fromtimestamp(path.stat().st_mtime, timezone.utc) < start:
            continue
        summary = _session_summary(path, start, end)
        if summary:
            claude.append(summary)
    claude.sort(key=lambda s: s["start"])
    codex_days: dict[str, int] = {}
    day = start.astimezone().date()
    while day <= end.astimezone().date():
        folder = CODEX_SESSIONS / f"{day:%Y}" / f"{day:%m}" / f"{day:%d}"
        if folder.exists():
            codex_days[day.isoformat()] = len(list(folder.glob("*.jsonl")))
        day += timedelta(days=1)
    return {"claude": claude, "codex_per_day": codex_days}


def collect_projects() -> dict:
    """Each project's items by status; next week's retro diffs against this snapshot."""
    tree = projects.load_with_status()
    snapshot = {}
    for project in tree.projects.values():
        snapshot[project.id] = {
            "title": project.title,
            "items": {item.id: {"label": item.label, "status": item.status, "prs": item.prs} for item in project.items},
        }
    planned = sorted({n for p in tree.projects.values() for i in p.items for n in i.prs})
    return {"snapshot": snapshot, "planned_prs": planned}


def _project_progress(week: str, snapshot: dict) -> list[dict] | None:
    """Items whose status changed since the last closed retro; None when there is no snapshot to compare."""
    last = _last_closed_before(week)
    before = ((_read(week_dir(last) / "facts.json", {}) or {}).get("projects") or {}).get("snapshot") if last else None
    if before is None:
        return None
    moves = []
    for project_id, project in snapshot.items():
        for item_id, item in project["items"].items():
            old = ((before.get(project_id) or {}).get("items") or {}).get(item_id, {}).get("status")
            if old != item["status"]:
                moves.append({"project": project_id, "item": item_id, "label": item["label"],
                              "from": old, "to": item["status"]})
    return moves


def collect_memory(start: datetime) -> list[dict]:
    """Memory files written in the period: what the agent was told to remember."""
    out = []
    for path in CLAUDE_PROJECTS.glob("*/memory/*.md"):
        if path.name == "MEMORY.md" or datetime.fromtimestamp(path.stat().st_mtime, timezone.utc) < start:
            continue
        head = path.read_text(errors="replace")[:600]
        desc = re.search(r"^description:\s*(.+)$", head, re.M)
        out.append({"file": str(path), "description": desc.group(1).strip() if desc else ""})
    return out


def _signals(prs: list[dict], sessions: list[dict]) -> list[dict]:
    """Facts that often mean friction; the draft decides which ones are."""
    out = []
    for pr in prs:
        if pr["state"] == "OPEN" and not pr["reviews_by_others"] and (pr["open_days"] or 0) >= WAITING_REVIEW_DAYS:
            out.append({"kind": "waiting_first_review", "pr": pr["number"], "days": pr["open_days"]})
        if pr["reviews_by_others"] >= MANY_REVIEWS:
            out.append({"kind": "many_review_rounds", "pr": pr["number"], "reviews": pr["reviews_by_others"]})
    by_ref: dict[str, list[str]] = {}
    for s in sessions:
        for ref in set(re.findall(r"#(\d{3,6})\b", s["first_prompt"])) | set(re.findall(r"\[project:[^\]]+\]", s["first_prompt"])):
            by_ref.setdefault(ref, []).append(s["id"])
    for ref, ids in sorted(by_ref.items()):
        if len(ids) >= 3:
            out.append({"kind": "repeated_sessions", "ref": ref, "sessions": ids})
    return out


def _metrics(facts: dict) -> dict:
    authored = (facts.get("prs") or {}).get("authored")
    sessions = (facts.get("sessions") or {}).get("claude")
    git = facts.get("git")
    m: dict = {}
    if authored is not None:
        merged = [p for p in authored if p["merged_in_period"]]
        reviewed = [p["first_review_hours"] for p in authored if p["first_review_hours"] is not None and p["opened_in_period"]]
        m.update({
            "prs_opened": sum(p["opened_in_period"] for p in authored),
            "prs_merged": len(merged),
            "cycle_days_median": _median([p["cycle_days"] for p in merged]),
            "reviews_per_merged_pr": round(statistics.mean(p["reviews_by_others"] for p in merged), 1) if merged else None,
            "first_review_hours_median": _median(reviewed),
            "merged_lines_median": _median([p["lines"] for p in merged]),
            "planned_share": round(sum(p["planned"] for p in merged) / len(merged), 2) if merged else None,
            "reviews_given": sum(r["reviews"] for r in facts["prs"]["reviews_given"]),
        })
    if git is not None:
        m["active_branches"] = len(git["active_branches"])
    if sessions is not None:
        m["claude_sessions"] = len(sessions)
        m["claude_active_hours"] = round(sum(s["active_hours"] for s in sessions), 1)
        m["codex_sessions"] = sum(facts["sessions"]["codex_per_day"].values())
    return m


# Metric key -> (label, which direction is better: -1 lower, 1 higher, 0 neither).
METRICS = {
    "prs_merged": ("PRs merged", 1),
    "cycle_days_median": ("Cycle days (median)", -1),
    "reviews_per_merged_pr": ("Reviews per merged PR", -1),
    "first_review_hours_median": ("Hours to first review (median)", -1),
    "merged_lines_median": ("Lines per merged PR (median)", 0),
    "planned_share": ("Merged PRs in a project", 0),
    "reviews_given": ("Reviews given", 0),
    "active_branches": ("Active branches", 0),
    "claude_sessions": ("Claude sessions", 0),
    "claude_active_hours": ("Claude active hours", 0),
    "codex_sessions": ("Codex sessions", 0),
}


def collect(week: str, now: datetime | None = None, log=print) -> dict:
    """Write facts.json for the week. A source that fails is listed under `missing`; the rest still count."""
    end = now or datetime.now(timezone.utc)
    last = _last_closed_before(week)
    start = closed_at(last) if last else end - DEFAULT_PERIOD
    facts: dict = {"week": week, "start": start.isoformat(), "end": end.isoformat(), "missing": {},
                   "previous_experiments": carried_experiments(week),
                   "rejected_candidates": rejected_candidates(week)}
    steps = [
        ("projects", collect_projects),
        ("prs", lambda: collect_prs(start, end, set((facts.get("projects") or {}).get("planned_prs", [])))),
        ("git", lambda: collect_git(start, end)),
        ("sessions", lambda: collect_sessions(start, end)),
        ("memory", lambda: collect_memory(start)),
        ("rules", lambda: collect_rules(week, end)),
    ]
    for name, step in steps:
        log(f"collect {name}…")
        try:
            facts[name] = step()
        except Exception as exc:  # one source failing must not drop the others
            facts["missing"][name] = str(exc)[:400]
            log(f"collect {name} failed: {exc}")
    if "projects" in facts:
        facts["projects"]["progress"] = _project_progress(week, facts["projects"]["snapshot"])
    facts["signals"] = _signals((facts.get("prs") or {}).get("authored", []), (facts.get("sessions") or {}).get("claude", []))
    facts["metrics"] = _metrics(facts)
    _write(week_dir(week) / "facts.json", facts)
    return facts


# ---------------------------------------------------------------- drafting


def draft_command(week: str) -> tuple[list[str], Path]:
    """The non-interactive `claude -p` run that reads facts.json and writes draft.json.

    It may read anything and write only inside the week's directory.
    """
    folder = week_dir(week)
    draft = folder / "draft.json"
    prompt = "\n".join([
        f"/weekly-retro draft {folder}",
        "",
        "This is a non-interactive run started from the Work Hub Retro tab: nobody will answer questions.",
        f"Write {draft}. End with that path, or with what stopped you.",
    ])
    allowed = ["Read", "Glob", "Grep",
               f"Write(/{folder}/**)", f"Edit(/{folder}/**)",
               "Bash(gh pr view:*)", "Bash(git log:*)", "Bash(ls:*)"]
    cmd = ["claude", "-p", prompt, "--model", DRAFT_MODEL, "--permission-mode", "dontAsk",
           "--allowedTools", ",".join(allowed),
           "--add-dir", str(RETROS_ROOT), "--add-dir", str(SKILLS_ROOT), "--add-dir", str(CLAUDE_PROJECTS),
           "--output-format", "text"]
    return cmd, draft


def start_week(week: str, redraft: bool = False) -> Path:
    """Prepare the week's directory for a run; returns draft.json's path.

    A redraft drops the old draft and every choice made on it except the note,
    since friction and candidate ids belong to one draft.
    """
    folder = week_dir(week)
    if closed_at(week) is not None:
        raise RetroError(f"{week} is closed")
    folder.mkdir(parents=True, exist_ok=True)
    draft = folder / "draft.json"
    if draft.exists() and not redraft:
        raise RetroError(f"{week} already has a draft; use redraft")
    with _lock:
        if redraft and _rules_marked_retire(_read(folder / "decisions.json", {}) or {}):
            raise RetroError(f"{week} has rules marked retire; their record lives in this draft. "
                             "Unmark them before a re-draft")
        if redraft:
            draft.unlink(missing_ok=True)
            note = (_read(folder / "decisions.json", {}) or {}).get("note", "")
            _write(folder / "decisions.json", {"note": note} if note else {})
    return draft


def _rules_marked_retire(decisions: dict) -> list[str]:
    """Rules marked retire. A rule may be deleted and committed before it is marked applied,
    so a re-draft, which would drop the record, waits for every retire mark to be undone."""
    return [i for i, v in decisions.get("retire", {}).items() if v == "retire"]


def run(week: str) -> int:
    """Collect, then draft; used by the server's job and by the CLI."""
    collect(week, log=lambda line: print(line, flush=True))
    cmd, draft = draft_command(week)
    env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
    proc = subprocess.run(cmd, cwd=RETROS_ROOT, env=env, text=True, timeout=DRAFT_TIMEOUT_S)
    if proc.returncode != 0:
        return proc.returncode
    try:
        attach_retire_rules(draft, _read(draft.parent / "facts.json", {}) or {})
        validate_draft(_read(draft))
    except RetroError as exc:
        # A draft that failed the eligibility check must not reach the page, where it would look valid.
        if draft.exists():
            draft.replace(draft.with_name("draft-rejected.json"))
        print(f"draft.json is invalid and moved to draft-rejected.json: {exc}", flush=True)
        return 1
    return 0


def attach_retire_rules(path: Path, facts: dict) -> None:
    """Check that each rule the draft proposes to retire is eligible in facts, and copy the rule into the draft."""
    draft = _read(path)
    if not isinstance(draft, dict) or not draft.get("retire"):
        return
    entries = {e["id"]: e for e in ((facts.get("rules") or {}).get("entries") or []) if e.get("eligible")}
    bad = [r.get("id") for r in draft["retire"] if r.get("id") not in entries]
    if bad:
        raise RetroError(f"draft.json proposes rules that facts.json does not list as eligible: {', '.join(map(str, bad))}")
    for r in draft["retire"]:
        e = entries[r["id"]]
        r["rule"] = {k: e[k] for k in ("section", "text", "changed", "changed_by")}
    _write(path, draft)


def validate_draft(draft) -> None:
    """Check draft.json's shape. `retire` is optional, so drafts written before it existed stay valid."""
    if not isinstance(draft, dict):
        raise RetroError("draft.json is missing or not an object")
    for key in ("summary", "previous_experiments", "frictions", "candidates"):
        if key not in draft:
            raise RetroError(f"draft.json has no {key!r}")
    draft.setdefault("retire", [])
    for section in ("previous_experiments", "frictions", "candidates", "retire"):
        ids = [x.get("id") for x in draft[section]]
        if None in ids or len(set(ids)) != len(ids):
            raise RetroError(f"draft.json {section} needs a unique id on each entry")
    for c in draft["candidates"]:
        if c.get("landing") not in LANDINGS:
            raise RetroError(f"candidate {c.get('id')} landing must be one of {', '.join(LANDINGS)}")
    if len(draft["retire"]) > MAX_RETIRE:
        raise RetroError(f"draft.json proposes more than {MAX_RETIRE} rules to retire")
    for r in draft["retire"]:
        if r.get("category") not in RETIRE_CATEGORIES:
            raise RetroError(f"retire {r['id']} category must be one of {', '.join(RETIRE_CATEGORIES)}")
        if not isinstance(r.get("rule"), dict) or not r["rule"].get("text"):
            raise RetroError(f"retire {r['id']} has no rule copied from facts.json")


# ---------------------------------------------------------------- deciding


def decide(week: str, kind: str, item_id: str = "", value=None) -> dict:
    """Record one choice in decisions.json and return the decisions.

    kind is previous (keep/adjust/drop), friction (problem/not/known), note
    (text), chosen (a candidate dict with edited text, or None to unselect),
    rejected (true/false for a candidate id), retire (retire/keep for a
    proposed rule), or applied (true/false for a chosen id or a rule marked
    retire). A candidate is either chosen or rejected, never both.
    """
    folder = week_dir(week)
    with _lock:
        if closed_at(week) is not None:
            raise RetroError(f"{week} is closed")
        draft = _read(folder / "draft.json")
        validate_draft(draft)
        decisions = _read(folder / "decisions.json", {}) or {}
        if kind == "previous":
            if item_id not in {e["id"] for e in draft["previous_experiments"]} or value not in PREVIOUS_VERDICTS + (None,):
                raise RetroError("bad previous-experiment choice")
            _set(decisions.setdefault("previous", {}), item_id, value)
        elif kind == "friction":
            if item_id not in {f["id"] for f in draft["frictions"]} or value not in FRICTION_VERDICTS + (None,):
                raise RetroError("bad friction choice")
            _set(decisions.setdefault("frictions", {}), item_id, value)
        elif kind == "note":
            decisions["note"] = str(value or "")[:4000]
        elif kind == "chosen":
            candidates = {c["id"]: c for c in draft["candidates"]}
            if item_id not in candidates:
                raise RetroError(f"unknown candidate {item_id}")
            chosen = [c for c in decisions.get("chosen", []) if c["id"] != item_id]
            if value is not None:
                if len(chosen) >= MAX_CHOSEN:
                    raise RetroError(f"choose at most {MAX_CHOSEN} experiments")
                base = candidates[item_id]
                edited = value if isinstance(value, dict) else {}
                chosen.append({
                    "id": item_id, "landing": base["landing"], "target": base.get("target", ""),
                    "change": str(edited.get("change") or base["change"])[:1000],
                    "measure": str(edited.get("measure") or base.get("measure", ""))[:1000],
                })
            decisions["chosen"] = chosen
            if value is not None:
                _drop_id(decisions, "rejected", item_id)
        elif kind == "rejected":
            if item_id not in {c["id"] for c in draft["candidates"]}:
                raise RetroError(f"unknown candidate {item_id}")
            _drop_id(decisions, "rejected", item_id)
            if value:
                decisions["chosen"] = [c for c in decisions.get("chosen", []) if c["id"] != item_id]
                decisions.setdefault("applied", {}).pop(item_id, None)
                decisions["rejected"] = decisions.get("rejected", []) + [item_id]
        elif kind == "retire":
            if item_id not in {r["id"] for r in draft["retire"]} or value not in RETIRE_VERDICTS + (None,):
                raise RetroError("bad retire choice")
            if (decisions.get("applied") or {}).get(item_id):
                raise RetroError(f"{item_id} is already retired")
            _set(decisions.setdefault("retire", {}), item_id, value)
        elif kind == "applied":
            retiring = {i for i, v in decisions.get("retire", {}).items() if v == "retire"}
            if item_id not in {c["id"] for c in decisions.get("chosen", [])} | retiring:
                raise RetroError(f"{item_id} is neither chosen nor marked retire")
            _set(decisions.setdefault("applied", {}), item_id, True if value else None)
        else:
            raise RetroError(f"unknown decision kind {kind}")
        _write(folder / "decisions.json", decisions)
        return decisions


def _drop_id(decisions: dict, key: str, item_id: str) -> None:
    ids = [i for i in decisions.get(key, []) if i != item_id]
    if ids:
        decisions[key] = ids
    else:
        decisions.pop(key, None)


def _set(mapping: dict, key: str, value) -> None:
    if value is None:
        mapping.pop(key, None)
    else:
        mapping[key] = value


def pending(draft: dict, decisions: dict) -> dict:
    """What still needs the user before the week can close."""
    return {
        "previous": [e["id"] for e in draft["previous_experiments"] if e["id"] not in decisions.get("previous", {})],
        "frictions": [f["id"] for f in draft["frictions"] if f["id"] not in decisions.get("frictions", {})],
        "retire": [r["id"] for r in draft["retire"] if r["id"] not in decisions.get("retire", {})],
        "chosen": not decisions.get("chosen") and not decisions.get("none_chosen"),
    }


def close(week: str, none_chosen: bool = False) -> Path:
    folder = week_dir(week)
    with _lock:
        draft = _read(folder / "draft.json")
        facts = _read(folder / "facts.json", {}) or {}
        validate_draft(draft)
        decisions = _read(folder / "decisions.json", {}) or {}
        if none_chosen and not decisions.get("chosen"):
            decisions["none_chosen"] = True
        left = pending(draft, decisions)
        if left["previous"] or left["frictions"] or left["retire"] or left["chosen"]:
            raise RetroError("decide every experiment, friction, and rule, and choose experiments (or none), first")
        decisions["closed_at"] = datetime.now(timezone.utc).isoformat()
        out = folder / "retro.md"
        state_files.write_text(out, render_markdown(facts, draft, decisions))
        _write(folder / "decisions.json", decisions)
        return out


def render_markdown(facts: dict, draft: dict, decisions: dict) -> str:
    def local(iso: str) -> str:
        return datetime.fromisoformat(iso).astimezone().strftime("%Y-%m-%d %H:%M")

    lines = [f"# Retro {facts.get('week', '')}", "",
             f"Period: {local(facts['start'])} → {local(facts['end'])}" if facts.get("start") else "", "",
             "\n".join(f"- {line}" for line in draft["summary"]) if isinstance(draft.get("summary"), list) else draft.get("summary", ""),
             "", "## Metrics", "", "| Metric | Value |", "| --- | --- |"]
    for key, (label, _) in METRICS.items():
        if key in facts.get("metrics", {}):
            lines.append(f"| {label} | {facts['metrics'][key]} |")
    if facts.get("missing"):
        lines += ["", "Missing sources: " + ", ".join(f"{k} ({v})" for k, v in facts["missing"].items())]
    verdicts = decisions.get("previous", {})
    if draft["previous_experiments"]:
        lines += ["", "## Last week's experiments", ""]
        for e in draft["previous_experiments"]:
            lines.append(f"- **{verdicts.get(e['id'], '?')}** — {e.get('change', '')}  \n  {e.get('evidence', '')}")
    marks = decisions.get("frictions", {})
    lines += ["", "## Frictions", ""]
    for f in draft["frictions"]:
        lines.append(f"- [{marks.get(f['id'], '?')}] {f.get('title', '')} — {f.get('evidence', '')}")
    if decisions.get("note"):
        lines += ["", "## Note", "", decisions["note"]]
    lines += ["", "## Experiments for next week", ""]
    applied = decisions.get("applied", {})
    for c in decisions.get("chosen", []):
        state = "habit" if c["landing"] == "habit" else ("applied" if applied.get(c["id"]) else "not applied")
        lines.append(f"- {c['change']} ({c['landing']}{': ' + c['target'] if c.get('target') else ''}; {state})  \n  Measure: {c['measure']}")
    if not decisions.get("chosen"):
        lines.append("- None.")
    rejected = [c for c in draft["candidates"] if c["id"] in decisions.get("rejected", [])]
    if rejected:
        lines += ["", "## Turned down", ""] + [f"- {c['change']}" for c in rejected]
    if draft.get("retire"):
        retire = decisions.get("retire", {})
        lines += ["", "## Global rules reviewed", ""]
        for r in draft["retire"]:
            rule = r.get("rule", {})
            verdict = retire.get(r["id"], "?")
            state = f"; {'retired' if applied.get(r['id']) else 'not retired yet'}" if verdict == "retire" else ""
            lines.append(f"- **{verdict}**{state} — {rule.get('section', '?')}: {rule.get('text', r['id'])}  \n"
                         f"  {r['category']}: {r.get('reason', '')}")
    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------- retiring rules


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=AGENTS_RULES.parent, capture_output=True, text=True, timeout=120)


def _retired_in_history(trailer: str) -> bool:
    log = _git("log", "--format=%H", "--fixed-strings", f"--grep={RULE_ID_TRAILER}: {trailer}", "--", AGENTS_RULES.name)
    return log.returncode == 0 and bool(log.stdout.strip())


def retire_rules(week: str, log=print) -> int:
    """Delete each rule marked retire and not yet applied from AGENTS.md: one commit each, then mark it applied.

    A rule is found by its id, so a rule edited since the facts were collected
    is skipped and stays unapplied. A rule already gone with a commit whose
    trailer names this week and its id was retired by an earlier run that
    stopped before marking it. Eligibility is checked again against AGENTS.md
    as it is now, since only the draft vouches for it. Each rule's verdict is read again right before
    its edit, so a verdict changed on the page meanwhile is honored.
    Returns the number of rules not retired.
    """
    folder = week_dir(week)
    if closed_at(week) is not None:
        raise RetroError(f"{week} is closed")
    draft = {r["id"]: r for r in (_read(folder / "draft.json", {}) or {}).get("retire", [])}
    todo = [i for i, v in (_read(folder / "decisions.json", {}) or {}).get("retire", {}).items() if v == "retire"]
    eligible = {e["id"] for e in collect_rules(week, datetime.now(timezone.utc))["entries"] if e["eligible"]}
    left = 0
    for item_id in todo:
        decisions = _read(folder / "decisions.json", {}) or {}
        if decisions.get("closed_at") or decisions.get("retire", {}).get(item_id) != "retire" \
                or decisions.get("applied", {}).get(item_id):
            continue
        trailer = f"{week}/{item_id}"
        dirty = _git("status", "--porcelain", "--", AGENTS_RULES.name)
        if dirty.returncode != 0 or dirty.stdout.strip():
            log(f"{item_id}: skipped; {AGENTS_RULES.name} has uncommitted changes or git failed")
            left += 1
            continue
        original = AGENTS_RULES.read_text()
        matches = [r for r in parse_rules(original) if r["id"] == item_id]
        if not matches:
            if _retired_in_history(trailer):
                left += _mark_retired(week, item_id, "already retired by an earlier run; marked applied", log)
            else:
                log(f"{item_id}: skipped; the rule changed or is gone since the facts were collected")
                left += 1
            continue
        if len(matches) > 1:
            log(f"{item_id}: skipped; the same rule appears {len(matches)} times")
            left += 1
            continue
        if item_id not in eligible:
            log(f"{item_id}: skipped; the rule changed in the last {RULE_PROTECTION.days} days or an earlier retro kept it")
            left += 1
            continue
        rule = matches[0]
        lines = original.split("\n")
        state_files.write_text(AGENTS_RULES, "\n".join(lines[:rule["start"] - 1] + lines[rule["end"]:]))
        category = (draft.get(item_id) or {}).get("category", "")
        message = (f"Retire a rule from AGENTS.md {rule['section']}\n\n"
                   f"Weekly retro {week} marked it {category}; the retro record holds the rule and the reason.\n\n"
                   f"{RULE_ID_TRAILER}: {trailer}")
        add = _git("add", "--", AGENTS_RULES.name)
        commit = _git("commit", "-q", "-m", message, "--", AGENTS_RULES.name) if add.returncode == 0 else add
        if commit.returncode != 0:
            state_files.write_text(AGENTS_RULES, original)
            _git("reset", "-q", "--", AGENTS_RULES.name)
            log(f"{item_id}: skipped; git commit failed: {(commit.stderr or commit.stdout).strip()[:300]}")
            left += 1
            continue
        left += _mark_retired(week, item_id, f"retired from {rule['section']}", log)
    return left


def _mark_retired(week: str, item_id: str, done: str, log) -> int:
    """Mark a committed retirement applied; 1 when the mark fails, so a rerun can mark it from the trailer."""
    try:
        decide(week, "applied", item_id, True)
    except RetroError as exc:
        log(f"{item_id}: committed, but not marked applied: {exc}")
        return 1
    log(f"{item_id}: {done}")
    return 0


# ---------------------------------------------------------------- state for the page


def week_state(week: str, job: dict | None = None) -> dict:
    """Everything the Retro tab shows for one week.

    stage: not_started | running | failed | needs_you | applying | closed.
    A job is the server's background run of `retro.py run`.
    """
    folder = week_dir(week)
    facts = _read(folder / "facts.json")
    draft = _read(folder / "draft.json")
    decisions = _read(folder / "decisions.json", {}) or {}
    draft_error = None
    if draft is not None:
        try:
            validate_draft(draft)
        except RetroError as exc:
            draft_error, draft = str(exc), None
    left = pending(draft, decisions) if draft else None
    to_apply = [c["id"] for c in decisions.get("chosen", [])
                if c["landing"] != "habit" and not decisions.get("applied", {}).get(c["id"])]
    to_apply += [i for i, v in decisions.get("previous", {}).items() if v in ("adjust", "drop")]
    to_apply += [i for i, v in decisions.get("retire", {}).items()
                 if v == "retire" and not decisions.get("applied", {}).get(i)]
    if decisions.get("closed_at"):
        stage = "closed"
    elif job and job.get("status") == "running":
        stage = "running"
    elif draft is None:
        stage = "failed" if (job and job.get("status") == "failed") or draft_error else "not_started"
    elif left["previous"] or left["frictions"] or left["retire"] or left["chosen"]:
        stage = "needs_you"
    else:
        stage = "applying"
    return {
        "week": week, "dir": str(folder), "stage": stage, "job": job, "draft_error": draft_error,
        "facts": facts, "draft": draft, "decisions": decisions, "pending": left,
        "to_apply": to_apply, "retro_md": str(folder / "retro.md") if decisions.get("closed_at") else None,
    }


def history() -> list[dict]:
    """Each week with facts, oldest first: its metrics and whether it closed."""
    out = []
    for w in weeks():
        facts = _read(week_dir(w) / "facts.json")
        if facts:
            out.append({"week": w, "closed": closed_at(w) is not None, "metrics": facts.get("metrics", {})})
    return out


def overview(job_for=lambda week: None) -> dict:
    """The current week's state, the history, and the reminder for Needs you."""
    week = current_week()
    state = week_state(week, job_for(week))
    today = datetime.now().astimezone()
    # From Friday on, a week without a started retro is a reminder.
    remind = state["stage"] == "not_started" and today.weekday() >= 4
    return {"current": state, "history": history(), "remind": remind,
            "metric_labels": {k: list(v) for k, v in METRICS.items()}}


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("collect", "run", "state", "close", "mark-applied", "retire"):
        print(__doc__)
        return 2
    week = argv[1] if len(argv) > 1 else current_week()
    if argv[0] == "collect":
        facts = collect(week)
        print(json.dumps({"metrics": facts["metrics"], "missing": facts["missing"], "signals": facts["signals"]},
                         ensure_ascii=False, indent=1))
        return 0
    if argv[0] == "run":
        return run(week)
    if argv[0] == "mark-applied":
        if len(argv) != 3:
            print("usage: retro.py mark-applied <week> <id>")
            return 2
        decide(week, "applied", argv[2], True)
        return 0
    if argv[0] == "retire":
        if len(argv) != 2:
            print("usage: retro.py retire <week>")
            return 2
        try:
            return 1 if retire_rules(week) else 0
        except RetroError as exc:
            print(exc)
            return 1
    if argv[0] == "state":
        state = week_state(week)
        print(json.dumps({k: state[k] for k in ("week", "stage", "pending", "to_apply", "draft_error")}, indent=1))
        return 0
    print(close(week))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
