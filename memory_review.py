"""Memory review for the Toolkit tab: highlights, move-out suggestions, and archiving.

A review is one `claude -p` run that reads every memory of the review
workspace's memory directory and writes a JSON file with:

    highlights   5-8 points that say what the memory holds, each a few bullets
                 and the files it draws on
    move_out     memories worth taking out of memory, each with a reason:
                 done       the work it tracks has ended (merged, closed, dropped)
                 course     a course's progress, which the course files record
                 duplicate  the same rule is in a CLAUDE.md or a skill
                 stale      not updated for a month and unrelated to current work

The run writes draft-<stamp>.json; `run` validates it and renames it to
review-<stamp>.json, so a review file exists only when it is valid, and the
page keeps showing the last one while a new run works.

Archiving moves the chosen memory files to the archive root, under a folder
named by date, and removes their lines from MEMORY.md. It checks every file
first and moves either all of them or none.

CLI:
    python3 memory_review.py run <draft path>   run claude, validate, publish
    python3 memory_review.py latest              print the latest review
"""

from __future__ import annotations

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
REVIEW_NAME = re.compile(r"review-(\d{8}T\d{6}Z)\.json$")
# A PR or issue number (`#` and digits) or a commit hash; the page text must not need them.
REFERENCE_NUMBER = re.compile(r"#\d+|\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b")


# One archive at a time: it reads MEMORY.md, moves files, then replaces it.
_archive_lock = threading.Lock()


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
Do not suggest a feedback or user memory unless it is a duplicate. File names
are the memory file names with the .md suffix, exactly as MEMORY.md links them.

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
    if not isinstance(highlights, list) or not isinstance(move_out, list):
        raise MemoryReviewError("highlights and move_out must be lists")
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


def run(draft: Path) -> int:
    """Run claude to write the draft, then validate and publish it."""
    env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
    proc = subprocess.run(review_command(draft), cwd=REVIEW_DIR, env=env, text=True, timeout=TIMEOUT_S)
    if proc.returncode != 0:
        return proc.returncode
    try:
        review = json.loads(draft.read_text(encoding="utf-8"))
        if isinstance(review, dict) and isinstance(review.get("move_out"), list):
            review["move_out"] = [i for i in review["move_out"] if not _archived_during_run(i)]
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
    """A move-out entry whose memory the user archived while the review ran."""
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
            validate({**review, "move_out": [i for i in review.get("move_out", []) if not _archived_during_run(i)]})
        except (OSError, json.JSONDecodeError, AttributeError, MemoryReviewError) as exc:
            first_error = first_error or MemoryReviewError(f"{path.name}: {exc}")
            continue
        review["move_out"] = [i for i in review["move_out"] if (toolkit.MEMORY_DIR / i["file"]).is_file()]
        review["path"] = str(path)
        return review
    if first_error:
        raise first_error
    return None


# ---------------------------------------------------------------- archive

def archive(files: list[str], now: datetime | None = None) -> dict:
    """Move memory files to the archive and drop their MEMORY.md lines, all or none."""
    with _archive_lock:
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
    if argv == ["latest"]:
        json.dump(latest(), sys.stdout, ensure_ascii=False, indent=1)
        print()
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
