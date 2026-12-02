"""Find the Claude Code sessions that ran a PR skill on each PR, or work on a project.

The skills are `cross-agent-review` on others' PRs and `verify-reviewer-comments`
on the viewer's own PRs. A session counts as a PR's session for a skill when
one of its typed user messages names the skill together with exactly one PR
(`#N`, `pull/N`, or `cross-agent-review N` for PR number N); a message naming several
PRs is discussion, not a request. Transcripts are append-only JSONL, so the index
keeps a byte offset per file and reads only what was appended since.

A project session carries a tag in a typed message: `[project:<id> manager]`,
`[project:<id> design]`, or `[project:<id> item:<item-id>]`. The Projects page
puts the tag in the prompt it pre-fills. A retro session carries
`[retro:<week> apply]` or `[retro:<week> discuss]`, from the Retro tab. A
memory promote session carries `[memory-promote:<memory file>]` once per
memory, from the Toolkit tab.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path

import settings
import triage

REVIEW_WORKSPACE = settings.WORKSPACE
PROJECTS_DIR = Path("~/.claude/projects").expanduser()
INDEX_PATH = triage.DATA_DIR / "review_sessions.json"
MARKERS = ("cross-agent-review", "verify-reviewer-comments")
PR_REF = re.compile(r"(?:#|/pull/|(?:cross-agent-review|verify-reviewer-comments)\s+)(\d{2,6})\b")
PROJECT_MARKER = "[project:"
PROJECT_REF = re.compile(r"\[project:([A-Za-z0-9._-]+)\s+(manager|design|item:([A-Za-z0-9._-]+))\]")
RETRO_MARKER = "[retro:"
RETRO_REF = re.compile(r"\[retro:(\d{4}-W\d{2})\s+(apply|discuss)\]")
MEMORY_MARKER = "[memory-promote:"
MEMORY_REF = re.compile(r"\[memory-promote:([A-Za-z0-9._-]+\.md)\]")
# Bumped when the index layout changes; a mismatched index is rebuilt from scratch.
INDEX_VERSION = 5
IDE_CONTEXT = re.compile(r"<(ide_[a-z_]+)>.*?</\1>", re.S)

_lock = threading.Lock()

# Written by the record-session-process hook: session id -> the Claude Code process running it.
SESSION_PROCESSES_PATH = Path("~/.claude/session-processes.json").expanduser()
RESUME_ARG = re.compile(r"--resume[= ]([0-9a-f-]{36})")
# A session with no known process counts as alive while its transcript changed this recently.
UNKNOWN_ALIVE_S = 30 * 60
SESSION_STATES = ("running", "waiting", "interrupted", "closed")


def transcript_dir() -> Path:
    """Claude Code keeps a workspace's sessions under its path with each non-alphanumeric as '-'."""
    return PROJECTS_DIR / re.sub(r"[^A-Za-z0-9]", "-", str(REVIEW_WORKSPACE))


def _typed_text(entry: dict) -> str:
    """Return the text a person typed, without IDE context, or '' for any other entry."""
    if entry.get("type") != "user" or any(
        entry.get(flag) for flag in ("isSidechain", "isMeta", "isCompactSummary", "isVisibleInTranscriptOnly")
    ):
        return ""
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, list):
        content = " ".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return IDE_CONTEXT.sub("", content) if isinstance(content, str) else ""


def _scan_new_bytes(path: Path, record: dict) -> None:
    size = path.stat().st_size
    record.setdefault("projects", [])
    record.setdefault("retros", [])
    record.setdefault("memories", [])
    if size < record["offset"]:
        record.update(offset=0, prs={}, projects=[], retros=[], memories=[])
    if size == record["offset"]:
        return
    with path.open("rb") as fh:
        fh.seek(record["offset"])
        chunk = fh.read(size - record["offset"])
    end = chunk.rfind(b"\n") + 1
    prs = {marker: set(record["prs"].get(marker, [])) for marker in MARKERS}
    projects = {tuple(tag) for tag in record["projects"]}
    retros = {tuple(tag) for tag in record["retros"]}
    memories = set(record["memories"])
    for line in chunk[:end].splitlines():
        if not any(marker.encode() in line for marker in MARKERS + (PROJECT_MARKER, RETRO_MARKER, MEMORY_MARKER)):
            continue
        try:
            text = _typed_text(json.loads(line))
        except json.JSONDecodeError:
            continue
        for match in PROJECT_REF.finditer(text):
            project_id, role, item_id = match.groups()
            projects.add((project_id, f"item:{item_id}" if item_id else role))
        retros.update(RETRO_REF.findall(text))
        memories.update(MEMORY_REF.findall(text))
        refs = set(PR_REF.findall(text))
        if len(refs) != 1:
            continue
        number = int(refs.pop())
        for marker in MARKERS:
            if marker in text:
                prs[marker].add(number)
    record["offset"] += end
    record["prs"] = {marker: sorted(numbers) for marker, numbers in prs.items() if numbers}
    record["projects"] = sorted([list(tag) for tag in projects])
    record["retros"] = sorted([list(tag) for tag in retros])
    record["memories"] = sorted(memories)


def _scan_index() -> dict[str, dict]:
    """Update the index from the transcripts and return {file name: record}."""
    with _lock:
        index = json.loads(INDEX_PATH.read_text()) if INDEX_PATH.exists() else {}
        valid = index.get("dir") == str(transcript_dir()) and index.get("version") == INDEX_VERSION
        files = index.get("files", {}) if valid else {}
        present = {}
        for path in transcript_dir().glob("*.jsonl"):
            record = files.get(path.name, {"offset": 0, "prs": {}})
            _scan_new_bytes(path, record)
            record["mtime"] = path.stat().st_mtime
            present[path.name] = record
        triage.DATA_DIR.mkdir(exist_ok=True)
        INDEX_PATH.write_text(
            json.dumps({"version": INDEX_VERSION, "dir": str(transcript_dir()), "files": present})
        )
    return present


def _live_processes() -> dict[int, tuple[str, str]]:
    """Every live Claude Code process: pid -> (start time, command line)."""
    out = subprocess.run(["ps", "-axo", "pid=,lstart=,command="], capture_output=True, text=True).stdout
    procs = {}
    for line in out.splitlines():
        parts = line.split(None, 6)
        if len(parts) == 7 and parts[0].isdigit() and "claude" in os.path.basename(parts[6].split(" ", 1)[0]):
            procs[int(parts[0])] = (" ".join(parts[1:6]), parts[6])
    return procs


def _alive_sessions() -> tuple[set[str], set[str], bool]:
    """Sessions whose process is alive, sessions with a known process that is gone,
    and whether some live Claude Code process maps to no session.

    A process is known from the hook's record (pid plus start time, so a reused
    pid does not count) or from a `--resume=<id>` argument. When one process
    ran several sessions, only its newest record counts. When every live
    process maps to a session, every other session is gone.
    """
    procs = _live_processes()
    mapped: set[int] = set()
    alive = set()
    for pid, (_, cmd) in procs.items():
        match = RESUME_ARG.search(cmd)
        if match:
            alive.add(match.group(1))
            mapped.add(pid)
    try:
        records = json.loads(SESSION_PROCESSES_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        records = {}
    newest_by_pid: dict[int, tuple[float, str]] = {}
    for sid, rec in records.items():
        pid = rec.get("pid")
        if pid not in newest_by_pid or rec.get("updated", 0) > newest_by_pid[pid][0]:
            newest_by_pid[pid] = (rec.get("updated", 0), sid)
    dead = set()
    for sid, rec in records.items():
        pid = rec.get("pid")
        live = pid in procs and procs[pid][0] == rec.get("started") and newest_by_pid[pid][1] == sid
        (alive if live else dead).add(sid)
        if live:
            mapped.add(pid)
    return alive, dead - alive, bool(set(procs) - mapped)


def _turn_ended(path: Path) -> bool | None:
    """Whether the session's last turn ended (answered, or stopped by the user).

    The turn is still open when the last entry is a typed prompt, a tool call,
    or a tool result: the model owes an answer. Entries the CLI writes for a
    command it runs itself (`/compact` and its summary, `/model`, `!` shell
    commands) open no turn, so they are skipped. A local command is a
    `<command-name>` entry followed by its `<local-command-stdout>`; a
    `<command-name>` entry without that output is a skill command the model
    answers, so it still opens a turn. A finished manual `/compact` means the
    turn ended: the CLI runs it only at an idle prompt, and the files it
    re-attaches can push the entries before it out of the tail read here.
    None means the file is unreadable or the tail holds no deciding entry.
    """
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - 256 * 1024))
            lines = handle.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return None
    after_local_output = False
    for line in reversed(lines):
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if entry.get("type") not in ("user", "assistant") or any(
            entry.get(flag) for flag in ("isSidechain", "isMeta", "isCompactSummary", "isVisibleInTranscriptOnly")
        ):
            continue
        message = entry.get("message") or {}
        content = message.get("content")
        if entry["type"] == "assistant":
            return message.get("stop_reason") in ("end_turn", "stop_sequence", "max_tokens", "refusal")
        text = content if isinstance(content, str) else " ".join(
            b.get("text", "") for b in content or [] if isinstance(b, dict) and b.get("type") == "text")
        if text.startswith(("<local-command-", "<bash-")):
            after_local_output = text.startswith("<local-command-")
            continue
        if after_local_output and text.startswith("<command-name>"):
            if text.startswith("<command-name>/compact</command-name>"):
                return True
            after_local_output = False
            continue
        return text.startswith("[Request interrupted by user")
    return None


def running_sessions() -> list[str]:
    """Sessions in any workspace whose process is alive and whose turn is still open.

    Only sessions with a known process count: one recorded by the hook or
    started with `--resume`.
    """
    alive, _, _ = _alive_sessions()
    try:
        records = json.loads(SESSION_PROCESSES_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        records = {}
    running = []
    for sid in sorted(alive):
        transcript = (records.get(sid) or {}).get("transcript")
        path = Path(transcript) if transcript else next(PROJECTS_DIR.glob(f"*/{sid}.jsonl"), transcript_dir() / f"{sid}.jsonl")
        if _turn_ended(path) is False:
            running.append(sid)
    return running


def session_state(session_id: str, alive: set[str], dead: set[str], unmapped: bool) -> str:
    """running | waiting | interrupted | closed.

    interrupted means the process is gone while the model still owed an answer:
    the session stopped mid-turn, for example when its VS Code window reloaded.
    """
    path = transcript_dir() / f"{session_id}.jsonl"
    ended = _turn_ended(path)
    if session_id in alive:
        is_alive = True
    elif session_id in dead or not unmapped:
        is_alive = False
    else:
        try:
            is_alive = time.time() - path.stat().st_mtime < UNKNOWN_ALIVE_S
        except OSError:
            is_alive = False
    if is_alive:
        return "waiting" if ended else "running"
    return "closed" if ended in (True, None) else "interrupted"


def find_project_sessions() -> dict[str, dict]:
    """Map each project to {"manager": s, "design": s, "items": {item id: s}}, newest session per slot."""
    found: dict[str, dict] = {}
    for name, record in _scan_index().items():
        for project_id, role in record.get("projects", []):
            slots = found.setdefault(project_id, {"items": {}})
            container, key = (slots["items"], role[len("item:") :]) if role.startswith("item:") else (slots, role)
            best = container.get(key)
            if best is None or record["mtime"] > best["mtime"]:
                container[key] = {"session_id": name[: -len(".jsonl")], "mtime": record["mtime"]}
    alive, dead, unmapped = _alive_sessions()
    for slots in found.values():
        for slot in [*slots["items"].values(), *(v for k, v in slots.items() if k != "items")]:
            slot["state"] = session_state(slot["session_id"], alive, dead, unmapped)
    return found


def find_retro_sessions() -> dict[str, dict]:
    """Map each retro week to {"apply": s, "discuss": s}, newest session per role."""
    found: dict[str, dict] = {}
    for name, record in _scan_index().items():
        for week, role in record.get("retros", []):
            best = found.setdefault(week, {}).get(role)
            if best is None or record["mtime"] > best["mtime"]:
                found[week][role] = {"session_id": name[: -len(".jsonl")], "mtime": record["mtime"]}
    alive, dead, unmapped = _alive_sessions()
    for roles in found.values():
        for slot in roles.values():
            slot["state"] = session_state(slot["session_id"], alive, dead, unmapped)
    return found


def find_memory_sessions() -> dict[str, dict]:
    """Map each memory file to the newest session that promotes it."""
    found: dict[str, dict] = {}
    for name, record in _scan_index().items():
        for memory in record.get("memories", []):
            best = found.get(memory)
            if best is None or record["mtime"] > best["mtime"]:
                found[memory] = {"session_id": name[: -len(".jsonl")], "mtime": record["mtime"]}
    alive, dead, unmapped = _alive_sessions()
    for slot in found.values():
        slot["state"] = session_state(slot["session_id"], alive, dead, unmapped)
    return found


def find_review_sessions() -> dict[str, dict[str, dict]]:
    """Map each skill, then each PR number, to its most recently active session."""
    present = _scan_index()

    sessions: dict[str, dict[str, dict]] = {marker: {} for marker in MARKERS}
    for name, record in present.items():
        for marker, numbers in record["prs"].items():
            for number in numbers:
                best = sessions[marker].get(str(number))
                if best is None or record["mtime"] > best["mtime"]:
                    sessions[marker][str(number)] = {"session_id": name[: -len(".jsonl")], "mtime": record["mtime"]}
    return sessions


if __name__ == "__main__":
    import time

    start = time.time()
    found = find_review_sessions()
    print(f"Scanned in {time.time() - start:.1f}s")
    for marker, by_pr in found.items():
        print(f"{marker}: {len(by_pr)} PRs")
        for number, info in sorted(by_pr.items(), key=lambda kv: -kv[1]["mtime"])[:10]:
            print(f"  #{number}: {info['session_id']}")
    for project_id, slots in find_project_sessions().items():
        print(f"project {project_id}:")
        for role in ("manager", "design"):
            if role in slots:
                print(f"  {role}: {slots[role]['session_id']}")
        for item_id, info in slots["items"].items():
            print(f"  item {item_id}: {info['session_id']}")
