"""Memory review for the Toolkit tab: highlights, move-out and promote suggestions, and archiving.

A review is one `claude -p` run that reads every memory of the review
workspace's memory directory and writes a JSON file with:

    highlights   5-8 points that say what the memory holds, each a few bullets
                 and the files it draws on
    move_out     memories worth taking out of memory, each with a reason:
                 done       the work it tracks has ended (merged, closed, dropped)
                 course     a course's progress, which the course files record
                 duplicate  the same rule is in a CLAUDE.md or a skill
                 stale      not updated for a month and unrelated to current work
    promote      memories whose lasting content should become agent config,
                 each with a target, the destination, and the change to make:
                 hook       a check a tool call can detect, so the harness enforces it
                 rule       a preference that holds in every session (AGENTS.md)
                 skill      a step of one kind of task, loaded with that task

A memory is in at most one of move_out and promote.

The run writes draft-<stamp>.json; `run` validates it and renames it to
review-<stamp>.json, so a review file exists only when it is valid, and the
page keeps showing the last one while a new run works.

Promoting a rule or a skill runs in the background: `promote` runs one
`claude -p` per memory in a detached git worktree of the agent config, where
it may only edit AGENTS.md and existing files under skills/, and reports an
outcome. Python, not Claude, owns git: it commits the worktree's changes in
one commit, cherry-picks that commit onto the agent config checkout, and
archives the memory. The checkout is touched only by that cherry-pick, so
nobody else's uncommitted work or a concurrent session's edits can be swept
in or reverted; when the cherry-pick would overwrite uncommitted changes, git
refuses it and the memory is kept. Every other failure just drops the
worktree. A memory whose
change needs the user's decision (a conflict, or a suggestion that no longer
fits) is kept with a question.
Promoting a hook, or settling such a question, runs in an interactive Claude
session that Work Hub opens with `promote_prompt`; the prompt tags each memory
with `[memory-promote:<file>]` so Work Hub can find the session. Either way
the memory is archived only after its change lands, so the memory and its
promoted copy never both stay.

Archiving moves the chosen memory files to the archive root, under a folder
named by date, and removes their lines from MEMORY.md. It checks every file
first and moves either all of them or none.

CLI:
    python3 memory_review.py run <draft path>   run claude, validate, publish
    python3 memory_review.py latest              print the latest review
    python3 memory_review.py archive <file>...   archive memories, all or none
    python3 memory_review.py promote <result path> <file>...
                                                 promote rule and skill memories in the background
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

import settings
import toolkit

REVIEW_DIR = Path(__file__).resolve().parent / "data" / "memory_review"
ARCHIVE_ROOT = Path(os.environ.get("MEMORY_ARCHIVE_ROOT", settings.NOTES_ROOT / "memory-archive")).expanduser()
TOOL = Path(__file__).resolve()
MODEL = os.environ.get("MEMORY_REVIEW_MODEL", "claude-opus-5-5")
TIMEOUT_S = 1200
REASONS = ("done", "course", "duplicate", "stale")
TARGETS = ("hook", "rule", "skill")
# Targets a background run may promote; a hook is code the user reads before it is written.
BACKGROUND_TARGETS = ("rule", "skill")
OUTCOMES = ("promoted", "needs_decision", "failed")  # a report may also end "committed": the archive failed
PROMOTE_NAME = re.compile(r"promote-(\d{8}T\d{6}Z)\.json$")
PROMOTE_TIMEOUT_S = 900          # one memory's claude run
PROMOTE_MAX_FILES = 12
PROMOTE_JOB_TIMEOUT_S = PROMOTE_TIMEOUT_S * PROMOTE_MAX_FILES + 120
REVIEW_NAME = re.compile(r"review-(\d{8}T\d{6}Z)\.json$")
# A PR or issue number (`#` and digits) or a commit hash; the page text must not need them.
REFERENCE_NUMBER = re.compile(r"#\d+|\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b")


# One archive at a time: it reads MEMORY.md, moves files, then replaces it.
# The server and a promote session's `archive` CLI are separate processes, so
# the thread lock alone is not enough; the file lock covers both.
_archive_lock = threading.Lock()
ARCHIVE_LOCK_FILE = REVIEW_DIR / "archive.lock"


class MemoryReviewError(Exception):
    pass


# ---------------------------------------------------------------- review

def new_draft_path(now: datetime | None = None) -> Path:
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    REVIEW_DIR.mkdir(parents=True, exist_ok=True)
    return REVIEW_DIR / f"draft-{stamp}.json"


def published_path(draft: Path) -> Path:
    return draft.with_name(draft.name.replace("draft-", "review-", 1))


def _origin_repo() -> str:
    """owner/name of the review workspace's origin, or "" when git cannot say."""
    try:
        url = subprocess.run(["git", "-C", str(toolkit.retro.WORKSPACE), "remote", "get-url", "origin"],
                             capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""
    match = re.search(r"[:/]([^/:]+/[^/]+?)(?:\.git)?$", url)
    return match.group(1) if match else ""


def _prompt(draft: Path) -> str:
    memory = toolkit.MEMORY_DIR
    repo = _origin_repo() or "<the repository a memory names>"
    return f"""Review the user's Claude Code memory and write one JSON file. This is a
non-interactive run started from the Work Hub Toolkit tab: nobody will answer
questions, and you must not change any file except the one you write.

Read {memory}/MEMORY.md and every memory file it lists. To judge them, also read
the global rules (~/.claude/CLAUDE.md), the project rules
({toolkit.PROJECT_RULES}), the skills under {toolkit.CONFIG_ROOT}/skills, and
the course folders a learning memory names. Check the state of a PR or issue
a memory tracks with `gh pr view <n> --repo <repo> --json state` or
`gh issue view`, run alone and not chained after `cd` or another command; the
repository is {repo}.

Write {draft} with this shape, and nothing else in it:

{{
  "highlights": [
    {{"title": "<short English heading>",
      "bullets": ["<2 to 4 short bullets in Chinese, technical terms in English, each under 40 characters>"],
      "files": ["<memory file name>", ...]}}
  ],
  "move_out": [
    {{"file": "<memory file name>", "reason": "done|course|duplicate|stale",
      "why": "<one sentence in Chinese: what makes it removable>",
      "evidence": "<the PR state, the rule's file and heading, the course file, or the date you checked>",
      "keep_elsewhere": "<where its lasting content lives or should go, or empty>"}}
  ],
  "promote": [
    {{"file": "<memory file name>", "target": "hook|rule|skill",
      "destination": "<the file to create or change, relative to {toolkit.CONFIG_ROOT}, with the heading for a rule; e.g. hooks/<name>.py (new), AGENTS.md#Language, skills/<name>/SKILL.md>",
      "change": "<one sentence in Chinese: what to add there>",
      "why": "<one sentence in Chinese: why this target fits better than memory>",
      "evidence": "<the memory text or rule heading the suggestion rests on>"}}
  ]
}}

Highlights: 5 to 8 points that tell the user what their memory says about how
they want the agent to work and what they are working on now. Group related
memories into one point; do not list memories one by one.

Titles, bullets, and "why" must read on their own: name the work by what it
does, never by a PR, issue, or commit number or hash. Put numbers only in
"evidence".

Move-out reasons, and only when the evidence holds:
- done: the work the memory tracks has ended: every PR it names is merged or
  closed, or the plan was dropped. Check each PR's state; a memory with any open
  item it still guides is not done.
- course: a learning course's progress, which the course's own files record.
- duplicate: a CLAUDE.md rule or a skill already states the same behavior.
  Name the file and heading in evidence.
- stale: not modified for more than 30 days and unrelated to the open work in
  the other memories.
Do not suggest a feedback or user memory unless it is a duplicate.

Promote a memory when its lasting content is a rule for how the agent works,
not a fact about the project or its state, and the config does not already
state it (that is a duplicate). Pick the target by how the rule is triggered:
- hook: a tool call shows when it applies (a command, a file path, an edited
  pattern), and forgetting it does damage. The hook warns or asks; it does not
  decide for the user.
- rule: it holds in every session regardless of the task. The destination is
  the user's own AGENTS.md. Never name a project's rules ({toolkit.PROJECT_RULES}
  or any other checked-in CLAUDE.md, AGENTS.md, or rules file): they are
  team-owned. A rule that belongs only there stays in memory.
- skill: it is a step of one kind of task that an existing skill runs; name
  that skill. Suggest a new skill only when no existing skill covers the task.
Every destination is a path inside {toolkit.CONFIG_ROOT}: AGENTS.md, a file
under skills/, or a file under hooks/ (with claude/settings-hooks.json).
Domain facts, decisions, and work status stay in memory. A file appears in at
most one of move_out and promote.

File names are the memory file names with the .md suffix, exactly as MEMORY.md
links them.

End with the path you wrote, or with what stopped you."""


def review_command(draft: Path) -> list[str]:
    memory = toolkit.MEMORY_DIR
    # File permission checks match only Edit(path) rules; an Edit rule covers Write too.
    allowed = ["Read", "Glob", "Grep", f"Edit(/{REVIEW_DIR}/**)",
               "Bash(gh pr view:*)", "Bash(gh issue view:*)", "Bash(ls:*)"]
    return ["claude", "-p", _prompt(draft), "--model", MODEL, "--permission-mode", "dontAsk",
            "--allowedTools", ",".join(allowed),
            "--add-dir", str(memory), "--add-dir", str(toolkit.CONFIG_ROOT),
            "--add-dir", str(toolkit.PROJECT_RULES.parent.parent), "--add-dir", str(settings.NOTES_ROOT),
            "--add-dir", str(REVIEW_DIR), "--output-format", "text"]


def validate(review) -> None:
    if not isinstance(review, dict):
        raise MemoryReviewError("the review is not a JSON object")
    highlights, move_out = review.get("highlights"), review.get("move_out")
    promote = review.get("promote", [])
    if not isinstance(highlights, list) or not isinstance(move_out, list) or not isinstance(promote, list):
        raise MemoryReviewError("highlights, move_out, and promote must be lists")
    for point in highlights:
        bullets = point.get("bullets") if isinstance(point, dict) else None
        if (not isinstance(point, dict) or not point.get("title") or not isinstance(point.get("files", []), list)
                or not isinstance(bullets, list) or not bullets or not all(isinstance(b, str) and b for b in bullets)):
            raise MemoryReviewError(f"bad highlight: {point!r}")
        for text in [point["title"], *bullets]:
            if REFERENCE_NUMBER.search(text):
                raise MemoryReviewError(f"highlight names a PR, issue, or commit: {text!r}")
    seen = set()
    for item in move_out:
        if not isinstance(item, dict) or item.get("reason") not in REASONS or not item.get("file") or not item.get("why"):
            raise MemoryReviewError(f"bad move_out entry: {item!r}")
        if not (toolkit.MEMORY_DIR / item["file"]).is_file():
            raise MemoryReviewError(f"move_out names a file that is not in memory: {item['file']}")
        if REFERENCE_NUMBER.search(item["why"]):
            raise MemoryReviewError(f"why names a PR, issue, or commit: {item['why']!r}")
        if item["file"] in seen:
            raise MemoryReviewError(f"move_out names {item['file']} twice")
        seen.add(item["file"])
    for item in promote:
        if (not isinstance(item, dict) or item.get("target") not in TARGETS or not item.get("file")
                or not item.get("destination") or not item.get("change") or not item.get("why")):
            raise MemoryReviewError(f"bad promote entry: {item!r}")
        if not own_config_destination(item["destination"]):
            raise MemoryReviewError(f"promote destination is not in the user's agent config: {item['destination']!r}")
        if not (toolkit.MEMORY_DIR / item["file"]).is_file():
            raise MemoryReviewError(f"promote names a file that is not in memory: {item['file']}")
        for text in (item["why"], item["change"]):
            if REFERENCE_NUMBER.search(text):
                raise MemoryReviewError(f"promote text names a PR, issue, or commit: {text!r}")
        if item["file"] in seen:
            raise MemoryReviewError(f"{item['file']} appears twice across move_out and promote")
        seen.add(item["file"])


def _destination_path(destination: str) -> str:
    """The file part of a destination such as `AGENTS.md#Language` or `hooks/x.py (new)`."""
    return destination.strip().split("#", 1)[0].split(" ", 1)[0]


def own_config_destination(destination: str) -> bool:
    """A file in the user's own agent config repository, never a team-owned project file."""
    path = _destination_path(destination)
    return (path == "AGENTS.md" or path == "claude/settings-hooks.json"
            or (path.startswith(("skills/", "hooks/")) and ".." not in path.split("/")))


def _drop_archived(review: dict) -> dict:
    """The review without entries whose memory the user archived after it was written,
    and without promote entries aimed outside the user's agent config."""
    for key in ("move_out", "promote"):
        if isinstance(review.get(key), list):
            review[key] = [i for i in review[key] if not _archived_during_run(i)
                           and not (key == "promote" and isinstance(i, dict) and isinstance(i.get("destination"), str)
                                    and not own_config_destination(i["destination"]))]
    return review


def run(draft: Path) -> int:
    """Run claude to write the draft, then validate and publish it."""
    env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
    proc = subprocess.run(review_command(draft), cwd=REVIEW_DIR, env=env, text=True, timeout=TIMEOUT_S)
    if proc.returncode != 0:
        return proc.returncode
    try:
        review = json.loads(draft.read_text(encoding="utf-8"))
        if isinstance(review, dict):
            review = _drop_archived(review)
        validate(review)
    except (OSError, json.JSONDecodeError, MemoryReviewError) as exc:
        print(f"{draft.name} is invalid: {exc}", flush=True)
        return 1
    review["generated_at"] = datetime.now(timezone.utc).isoformat()
    published = published_path(draft)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=REVIEW_DIR, prefix=".publishing-", suffix=".json", delete=False) as tmp:
        json.dump(review, tmp, ensure_ascii=False, indent=1)
    os.replace(tmp.name, published)
    draft.unlink()
    return 0


def _archived_during_run(item) -> bool:
    """A move-out or promote entry whose memory the user archived after the review read it."""
    name = item.get("file") if isinstance(item, dict) else None
    return (isinstance(name, str) and "/" not in name and not (toolkit.MEMORY_DIR / name).exists()
            and any(ARCHIVE_ROOT.glob(f"*/{name}")))


def latest() -> dict | None:
    """The newest review that still validates, with entries for files no longer in memory dropped.

    A review written under an older format fails validation and is skipped;
    when none validates, the newest one's error is raised.
    """
    reviews = sorted(p for p in REVIEW_DIR.glob("review-*.json") if REVIEW_NAME.search(p.name)) if REVIEW_DIR.is_dir() else []
    first_error = None
    for path in reversed(reviews):
        try:
            review = json.loads(path.read_text(encoding="utf-8"))
            review = _drop_archived(review)
            validate(review)
        except (OSError, json.JSONDecodeError, AttributeError, MemoryReviewError) as exc:
            first_error = first_error or MemoryReviewError(f"{path.name}: {exc}")
            continue
        for key in ("move_out", "promote"):
            review[key] = [i for i in review.get(key, []) if (toolkit.MEMORY_DIR / i["file"]).is_file()]
        review["path"] = str(path)
        return review
    if first_error:
        raise first_error
    return None


# ---------------------------------------------------------------- promote

def promote_entries(files: list[str]) -> list[dict]:
    """The latest review's promote entries for the chosen files, in the given order."""
    review = latest()
    entries = {i["file"]: i for i in (review or {}).get("promote", [])}
    if not files or len(set(files)) != len(files):
        raise MemoryReviewError("choose each memory once")
    missing = [f for f in files if f not in entries]
    if missing:
        raise MemoryReviewError(f"not in the latest review's promote list: {', '.join(missing)}")
    return [entries[f] for f in files]


def _items(entries: list[dict], notes: dict[str, str] | None = None) -> str:
    lines = []
    for e in entries:
        lines.append(f"- {toolkit.MEMORY_DIR / e['file']}\n  target: {e['target']}; destination: {e['destination']}\n"
                     f"  change: {e['change']}\n  why: {e['why']}")
        if notes and notes.get(e["file"]):
            lines.append(f"  open question from the background run: {notes[e['file']]}")
    return "\n".join(lines)


def _config_sources() -> str:
    return f"""The agent config repository {toolkit.CONFIG_ROOT} is the source of truth: global
rules in AGENTS.md, skills in skills/, hooks in hooks/ with their settings entry
in claude/settings-hooks.json, installed by install.sh. Project rules in
{toolkit.PROJECT_RULES} and other checked-in rules are team-owned: never change them."""


# The VS Code extension fills a new Claude tab only with a prompt up to this many characters.
SESSION_PROMPT_MAX = 1000


def promote_prompt(files: list[str], now: datetime | None = None) -> str:
    """The short prompt of the interactive session that promotes hooks, or settles a background run's question.

    The instructions go to a file in the review directory; the prompt names it
    and carries one `[memory-promote:<file>]` tag per memory, which is how Work
    Hub finds the session.
    """
    entries = promote_entries(files)
    tags = " ".join(f"[memory-promote:{e['file']}]" for e in entries)
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%S%fZ")
    REVIEW_DIR.mkdir(parents=True, exist_ok=True)
    instructions = REVIEW_DIR / f"promote-session-{stamp}.md"
    prompt = f"Follow the instructions in {instructions} to promote these memories. {tags}"
    if len(prompt) > SESSION_PROMPT_MAX:
        raise MemoryReviewError(f"too many memories for one session; choose fewer than {len(entries)}")
    instructions.write_text(promote_instructions(entries), encoding="utf-8")
    return prompt


def promote_instructions(entries: list[dict]) -> str:
    notes = {f: r.get("note", "") for f, r in promote_outcomes().items() if r.get("outcome") != "promoted"}
    return f"""Promote these memories into the agent config, then archive them.

{_items(entries, notes)}

{_config_sources()} If a memory's change belongs only in a team-owned
file, tell me, change nothing for it, and keep it in memory.

For each memory:
1. Read the memory and the destination. If the destination already states the
   rule, or the suggestion no longer fits, tell me and skip it. When an open
   question is listed, settle it with me first.
2. For a hook, change nothing yet. First explain what the hook would do: which
   commands or events trigger it, what it blocks or warns about, how often it
   fires in normal work, what it costs (such as a network call or a delay),
   and whether a rule alone would be enough. Then discuss it with me. Only
   after I decide to make the hook, show me the script and the settings entry
   and wait for my OK before you write them. For a rule or a skill, write the
   change.
3. Keep only the lasting rule. Leave out the dates, the history, and the
   project state the memory also holds; if any of that is still worth keeping,
   tell me before you archive.

Then run agent-config-review in changed mode on the changed files. Archive only
the memories whose change landed, in one command:
`python3 {TOOL} archive <memory file name>...`
End with what changed where, and which memories you archived or kept."""


def background_prompt(entry: dict, draft: Path, worktree: Path) -> str:
    return (f"""Promote this memory into the agent config. This is a non-interactive run
started from the Work Hub Toolkit tab: nobody will answer questions. Do not
run git and do not edit any memory; Work Hub commits your edit and archives
the memory.

{_items([entry])}

{_config_sources()}

You work in a scratch copy of that repository: {{worktree}}. Read the rules
there, and edit only {{worktree}}/AGENTS.md and existing files under
{{worktree}}/skills/; never create a file, and never change project rules or
hooks.

1. Read the memory, the destination, AGENTS.md, and the skills that handle the
   same situation (search for its words and the tools it names).
2. Decide whether the change fits. It does not fit when the destination or
   another rule already states it, when another rule asks for different
   behavior in the same situation, when the memory's rule no longer matches
   the current state, or when the destination file does not exist yet. Then
   make no change; the outcome is needs_decision, with a one-sentence question
   in Chinese for the user that names the other rule's file and heading.
3. Otherwise make the change in the scratch copy: keep only the lasting rule,
   in the destination's own style, without the memory's dates, history, or
   project state. Keep a skill's frontmatter intact. If you cannot finish the
   change, the outcome is failed.

Write {draft} with this shape, and nothing else in it:

{{"outcome": "promoted|needs_decision|failed",
  "note": "<one sentence in Chinese: what changed where, the question, or why it failed>",
  "subject": "<a commit subject in English that says what rule was added where, only when promoted>"}}

End with the path you wrote.""").replace("{worktree}", str(worktree))


def background_command(entry: dict, draft: Path, worktree: Path) -> list[str]:
    allowed = ["Read", "Glob", "Grep", f"Edit(/{worktree}/AGENTS.md)", f"Edit(/{worktree}/skills/**)",
               f"Edit(/{draft})", "Bash(ls:*)"]
    return ["claude", "-p", background_prompt(entry, draft, worktree), "--model", MODEL, "--permission-mode", "dontAsk",
            "--allowedTools", ",".join(allowed),
            "--add-dir", str(toolkit.MEMORY_DIR), "--add-dir", str(worktree), "--add-dir", str(REVIEW_DIR),
            "--output-format", "text"]


def new_promote_path(now: datetime | None = None) -> Path:
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    REVIEW_DIR.mkdir(parents=True, exist_ok=True)
    return REVIEW_DIR / f"promote-{stamp}.json"


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=120)


WORKTREE_DIR = REVIEW_DIR.parent / "promote_worktrees"


def _changed_paths(worktree: Path) -> list[str]:
    """Every file the run changed or created in the worktree."""
    out = _git(worktree, "status", "--porcelain", "-z", "--untracked-files=all")
    if out.returncode != 0:
        raise MemoryReviewError(f"git status failed: {out.stderr.strip()}")
    paths, fields, i = [], out.stdout.split("\0"), 0
    while i < len(fields):
        field = fields[i]
        i += 1
        if len(field) < 4:
            continue
        if "R" in field[:2] or "C" in field[:2]:
            i += 1  # the rename source follows as its own field
        paths.append(field[3:])
    return sorted(paths)


def _allowed_path(path: str) -> bool:
    return path == "AGENTS.md" or path.startswith("skills/")


def _frontmatter_problem(worktree: Path, paths: list[str]) -> str:
    """A changed skill whose frontmatter lost its name or description, or ""."""
    for path in paths:
        if path.startswith("skills/") and path.endswith("/SKILL.md"):
            text = (worktree / path).read_text(encoding="utf-8")
            head = text.split("---", 2)[1] if text.startswith("---") and text.count("---") >= 2 else ""
            if not re.search(r"^name:\s*\S", head, re.M) or not re.search(r"^description:", head, re.M):
                return path
    return ""


def _promote_one(entry: dict, root: Path, result_path: Path) -> dict:
    """Run claude for one memory in a scratch worktree, then cherry-pick its commit and archive the memory.

    The agent config checkout changes only through the cherry-pick; every
    other outcome leaves it as it was and keeps the memory.
    """
    file = entry["file"]
    stamp = result_path.stem[len("promote-"):]
    draft = REVIEW_DIR / f"promote-draft-{stamp}-{file}.json"
    WORKTREE_DIR.mkdir(parents=True, exist_ok=True)
    worktree = WORKTREE_DIR / f"{stamp}-{file[:-3]}"
    row = {"file": file, "outcome": "failed", "note": ""}
    added = _git(root, "worktree", "add", "--detach", str(worktree), "HEAD")
    if added.returncode != 0:
        row["note"] = f"Kept: could not create a scratch worktree: {added.stderr.strip()}"
        return row
    try:
        env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
        try:
            proc = subprocess.run(background_command(entry, draft, worktree), cwd=REVIEW_DIR, env=env, text=True,
                                  capture_output=True, timeout=PROMOTE_TIMEOUT_S, start_new_session=True)
            if proc.returncode != 0:
                raise MemoryReviewError(f"claude exited with {proc.returncode}")
            report = json.loads(draft.read_text(encoding="utf-8"))
            if not isinstance(report, dict) or report.get("outcome") not in OUTCOMES or not report.get("note"):
                raise MemoryReviewError(f"bad report: {report!r}")
        except subprocess.TimeoutExpired:
            report = {"outcome": "failed", "note": "The run timed out."}
        except (OSError, ValueError, MemoryReviewError) as exc:
            report = {"outcome": "failed", "note": f"The run did not finish cleanly: {exc}"}
        row.update(outcome=report["outcome"], note=report["note"])
        if report["outcome"] != "promoted":
            return row
        paths = _changed_paths(worktree)
        outside = [p for p in paths if not _allowed_path(p)]
        bad_skill = _frontmatter_problem(worktree, paths)
        if not paths or outside or bad_skill or not report.get("subject"):
            row.update(outcome="failed", note=(
                f"Kept: the run changed files outside AGENTS.md and skills/: {', '.join(outside)}." if outside
                else f"Kept: the change broke the frontmatter of {bad_skill}." if bad_skill
                else f"Kept: the run reported a change but left no changed file or no commit subject. {report['note']}"))
            return row
        message = f"{report['subject']}\n\nPromoted from the memory {file} by Work Hub.\n\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
        for args in (("add", "--", *paths), ("commit", "-q", "-m", message)):
            done = _git(worktree, *args)
            if done.returncode != 0:
                row.update(outcome="failed", note=f"Kept: the commit was rejected: {(done.stderr or done.stdout).strip()[-300:]}")
                return row
        sha = _git(worktree, "rev-parse", "HEAD").stdout.strip()
        picked = _git(root, "cherry-pick", sha)
        if picked.returncode != 0:
            _git(root, "cherry-pick", "--abort")
            detail = (picked.stderr or picked.stdout).strip()[-300:]
            dirty = "would be overwritten" in detail or "local changes" in detail
            row.update(outcome="needs_decision" if dirty else "failed",
                       note=f"Kept: {'the destination has uncommitted changes in the agent config; commit or stash them, then promote again' if dirty else 'the cherry-pick failed'}: {detail}")
            return row
        row.update(commit=report["subject"], paths=paths)
        try:
            archive([file])
            row["archived"] = True
        except Exception as exc:  # the commit landed; report the archive failure instead of losing the row
            row.update(outcome="committed", note=f"Committed, but archiving the memory failed: {exc}. Archive it by hand.")
        return row
    finally:
        draft.unlink(missing_ok=True)
        _git(root, "worktree", "remove", "--force", str(worktree))


def run_promote(result_path: Path, files: list[str]) -> int:
    """Promote rule and skill memories one at a time; write each memory's outcome as it finishes.

    The result file is rewritten after every memory, so the page shows
    progress, and a run that stops early still leaves the finished outcomes.
    """
    started = datetime.now(timezone.utc).isoformat()
    root = toolkit.CONFIG_ROOT
    rows: list[dict] = []

    def publish(error: str = "", done: bool = False) -> None:
        result = {"started": started, "finished": datetime.now(timezone.utc).isoformat() if done else None,
                  "files": files, "results": rows, "error": error}
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=REVIEW_DIR, prefix=".publishing-", suffix=".json", delete=False) as tmp:
            json.dump(result, tmp, ensure_ascii=False, indent=1)
        os.replace(tmp.name, result_path)

    try:
        if len(files) > PROMOTE_MAX_FILES:
            raise MemoryReviewError(f"promote at most {PROMOTE_MAX_FILES} memories at a time")
        entries = promote_entries(files)
        bad = [e["file"] for e in entries if not runs_in_background(e)]
        if bad:
            raise MemoryReviewError(f"not a rule or skill change to AGENTS.md or skills/: {', '.join(bad)}")
    except (OSError, json.JSONDecodeError, MemoryReviewError) as exc:
        rows.extend({"file": f, "outcome": "failed", "note": str(exc)} for f in files)
        publish(str(exc), done=True)
        print(exc, flush=True)
        return 1
    publish()
    for entry in entries:
        try:
            rows.append(_promote_one(entry, root, result_path))
        except Exception as exc:  # one memory's failure must not stop the others or leave the result unfinished
            rows.append({"file": entry["file"], "outcome": "failed", "note": f"Kept: {exc}"})
        publish()
    publish(done=True)
    print(f"promoted {sum(r.get('archived', False) for r in rows)} of {len(files)}", flush=True)
    return 0


def runs_in_background(entry: dict) -> bool:
    """A rule or skill change to AGENTS.md or a skill; anything else needs the user in a session."""
    return entry["target"] in BACKGROUND_TARGETS and _allowed_path(_destination_path(entry["destination"]))


def promote_outcomes() -> dict[str, dict]:
    """Each memory's outcome from the newest background run that handled it, with that run's finish time."""
    outcomes: dict[str, dict] = {}
    paths = sorted(p for p in REVIEW_DIR.glob("promote-*.json") if PROMOTE_NAME.search(p.name)) if REVIEW_DIR.is_dir() else []
    for path in paths:
        try:
            run = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        at = run.get("finished") or run.get("started")
        for row in run.get("results", []) if isinstance(run, dict) else []:
            if isinstance(row, dict) and isinstance(row.get("file"), str):
                outcomes[row["file"]] = {**row, "at": at}
    return outcomes


def latest_promote() -> dict | None:
    """The newest background promote result."""
    paths = sorted(p for p in REVIEW_DIR.glob("promote-*.json") if PROMOTE_NAME.search(p.name)) if REVIEW_DIR.is_dir() else []
    for path in reversed(paths):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
    return None


# ---------------------------------------------------------------- archive

def archive(files: list[str], now: datetime | None = None) -> dict:
    """Move memory files to the archive and drop their MEMORY.md lines, all or none."""
    REVIEW_DIR.mkdir(parents=True, exist_ok=True)
    with _archive_lock, open(ARCHIVE_LOCK_FILE, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _archive(files, now)


def _archive(files: list[str], now: datetime | None) -> dict:
    memory = toolkit.MEMORY_DIR
    index_path = memory / "MEMORY.md"
    if not files or len(set(files)) != len(files):
        raise MemoryReviewError("choose each file once")
    index = index_path.read_text(encoding="utf-8").splitlines(keepends=True)
    keep, dropped = [], set()
    for line in index:
        match = toolkit.MEMORY_INDEX_LINE.match(line.strip())
        if match and match.group("file") in files:
            dropped.add(match.group("file"))
        else:
            keep.append(line)
    for name in files:
        if "/" in name or not name.endswith(".md") or name == "MEMORY.md" or not (memory / name).is_file():
            raise MemoryReviewError(f"not a memory file: {name}")
        if name not in dropped:
            raise MemoryReviewError(f"MEMORY.md has no line for {name}")
    target = ARCHIVE_ROOT / (now or datetime.now(timezone.utc)).astimezone().strftime("%Y-%m-%d")
    target.mkdir(parents=True, exist_ok=True)
    clashes = [name for name in files if (target / name).exists()]
    if clashes:
        raise MemoryReviewError(f"already archived today: {', '.join(clashes)}")
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=memory, prefix=".MEMORY-", suffix=".archiving", delete=False) as tmp:
        tmp.write("".join(keep))
    staged = Path(tmp.name)
    moved: list[str] = []
    try:
        for name in files:
            shutil.move(str(memory / name), str(target / name))
            moved.append(name)
        os.replace(staged, index_path)
    except OSError:
        for name in moved:
            shutil.move(str(target / name), str(memory / name))
        staged.unlink(missing_ok=True)
        raise
    return {"archived": files, "to": str(target)}


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "run":
        return run(Path(argv[1]))
    if len(argv) >= 2 and argv[0] == "archive":
        try:
            result = archive(argv[1:])
        except (MemoryReviewError, OSError) as exc:
            print(exc, file=sys.stderr)
            return 1
        print(f"archived {', '.join(result['archived'])} to {result['to']}")
        return 0
    if len(argv) >= 3 and argv[0] == "promote":
        return run_promote(Path(argv[1]), argv[2:])
    if argv == ["latest"]:
        json.dump(latest(), sys.stdout, ensure_ascii=False, indent=1)
        print()
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
