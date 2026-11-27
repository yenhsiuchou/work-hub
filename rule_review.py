"""Rule review for the Toolkit tab: propose global rules to retire, then retire or keep the chosen ones.

The global rules are the top-level bullets of the agent config's AGENTS.md.
Promotions and experiments add rules; this review is where they shrink. It
runs only when the user presses Review rules.

    run       one `claude -p` run reads a snapshot of every rule
              (rules-<stamp>.json) and writes draft-<stamp>.json with at most
              MAX_PROPOSALS rules to retire; `run` checks that each one is
              eligible, copies the rule's text into the entry, and renames
              the draft to review-<stamp>.json, so a review file exists only
              when it is valid
    retire    deletes each chosen rule from AGENTS.md, one commit each, then
              appends its text and the reason to the rule archive
    keep      records the chosen rules as kept

A rule's id hashes its section and text, so a rule edited since is a new
rule. A rule is eligible once its lines have not changed for PROTECTION
(`git blame`) and it is not kept; editing a kept rule makes it eligible again
once the protection ends. The page shows the latest review without the
entries that are no longer in AGENTS.md or that the user kept.

The rule archive lives beside the memory archive: one Markdown file per day
with each retired rule's section, text, category, and reason, so the user can
add a rule back by hand. kept.json in the same folder holds the kept ids.

Retire and keep hold one file lock, since the server and the CLI are separate
processes. Retire runs git on the request thread: it is a documented slow
call of a few seconds.

CLI:
    python3 rule_review.py run <draft path>   run claude, validate, publish
    python3 rule_review.py latest              print the latest review
    python3 rule_review.py retire <id>...      retire rules of the latest review
    python3 rule_review.py keep <id>...        keep rules of the latest review
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import settings
import state_files

RULES_FILE = Path(os.environ.get("RULE_REVIEW_RULES", settings.AGENT_CONFIG_ROOT / "AGENTS.md")).expanduser()
REVIEW_DIR = Path(__file__).resolve().parent / "data" / "rule_review"
ARCHIVE_ROOT = Path(os.environ.get("RULE_ARCHIVE_ROOT", settings.NOTES_ROOT / "rule-archive")).expanduser()
KEPT_FILE = ARCHIVE_ROOT / "kept.json"
LOCK_FILE = REVIEW_DIR / "rules.lock"
TOOL = Path(__file__).resolve()
MODEL = os.environ.get("RULE_REVIEW_MODEL", "claude-opus-5-5")
TIMEOUT_S = 1200
PROTECTION = timedelta(weeks=2)
MAX_PROPOSALS = 3
CATEGORIES = ("subsumed", "model-default", "obsolete", "too-specific")
REVIEW_NAME = re.compile(r"review-(\d{8}T\d{6}Z)\.json$")
# A PR or issue number, or a commit hash; the page text must not need them.
REFERENCE_NUMBER = re.compile(r"#\d+|\b(?=[0-9a-f]*\d)(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}\b")


class RuleReviewError(Exception):
    pass


# ---------------------------------------------------------------- rules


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


def _git(*args: str, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=RULES_FILE.parent, capture_output=True, text=True, timeout=timeout)


def _blame() -> dict[int, tuple[datetime, str]]:
    """Each line's last change: its author time and its commit subject. Uncommitted lines get the current time."""
    proc = _git("blame", "--line-porcelain", "--", RULES_FILE.name)
    if proc.returncode != 0:
        raise RuleReviewError(f"git blame {RULES_FILE.name}: {proc.stderr.strip()[:300]}")
    lines: dict[int, tuple[datetime, str]] = {}
    number, moment, subject = 0, None, ""
    for line in proc.stdout.splitlines():
        if line.startswith("\t"):
            lines[number] = (moment, subject)
        elif re.match(r"^[0-9a-f]{40} \d+ \d+", line):
            number = int(line.split()[2])
        elif line.startswith("author-time "):
            moment = datetime.fromtimestamp(int(line.split()[1]), timezone.utc)
        elif line.startswith("summary "):
            subject = line[len("summary "):]
    return lines


def kept() -> dict[str, dict]:
    data = state_files.read_json(KEPT_FILE, {})
    return data if isinstance(data, dict) else {}


def collect_rules(now: datetime | None = None) -> list[dict]:
    """Every rule with its last change and whether a review may propose retiring it."""
    now = now or datetime.now(timezone.utc)
    blame = _blame()
    kept_ids = kept()
    out = []
    for r in parse_rules(RULES_FILE.read_text(encoding="utf-8")):
        changes = [blame[n] for n in range(r["start"], r["end"] + 1) if n in blame]
        moment, subject = max(changes, key=lambda c: c[0]) if changes else (now, "")
        out.append({"id": r["id"], "section": r["section"], "text": r["text"],
                    "changed": moment.isoformat(), "changed_by": subject, "kept": r["id"] in kept_ids,
                    "eligible": moment <= now - PROTECTION and r["id"] not in kept_ids})
    return out


# ---------------------------------------------------------------- review


def new_draft_path(now: datetime | None = None) -> Path:
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    REVIEW_DIR.mkdir(parents=True, exist_ok=True)
    return REVIEW_DIR / f"draft-{stamp}.json"


def published_path(draft: Path) -> Path:
    return draft.with_name(draft.name.replace("draft-", "review-", 1))


def _snapshot_path(draft: Path) -> Path:
    return draft.with_name(draft.name.replace("draft-", "rules-", 1))


def _prompt(draft: Path, snapshot: Path) -> str:
    return f"""Review the user's global agent rules and propose the ones to retire. This is
a non-interactive run started from the Work Hub Toolkit tab: nobody will answer
questions, and you must not change any file except the one you write.

{snapshot} lists every rule of {RULES_FILE}: its id, section, text, last
change, and whether it is eligible. Read every entry, eligible or not, since
one rule can make another unneeded. Also read the skills under
{settings.AGENT_CONFIG_ROOT}/skills (each SKILL.md's description is loaded in
every session), the hooks under {settings.AGENT_CONFIG_ROOT}/hooks, and recent
Claude Code transcripts under ~/.claude/projects when a claim needs evidence.

Write {draft} with this shape, and nothing else in it:

{{
  "retire": [
    {{"id": "<the exact id of an eligible rule>",
      "category": "subsumed|model-default|obsolete|too-specific",
      "reason": "<one or two sentences in Chinese, technical terms in English: what makes the rule unneeded>",
      "evidence": "<the skill, hook, or rule that covers it, or what the transcripts show>"}}
  ]
}}

Propose 0 to {MAX_PROPOSALS} rules, each with "eligible": true, and only when
one category holds:
- subsumed: another rule, a skill's description, or a hook already gives the
  same behavior. Name it in evidence.
- model-default: the agent does this without being told. Name what in the
  transcripts shows it.
- obsolete: the tool, file, skill, or workflow it names no longer exists or
  is no longer used.
- too-specific: it fits one past incident and gives no guidance for other
  situations.
A rule that a recent session needed, or that the user stated again, stays.
Do not propose a rule that guards against an irreversible or outward-facing
mistake (a push, a post, a deleted file) unless something that enforces it
subsumes it. An empty "retire" is a normal outcome.

"reason" must read on its own: never name a PR, issue, or commit number or
hash. Put those only in "evidence".

End with the path you wrote, or with what stopped you."""


def review_command(draft: Path, snapshot: Path) -> list[str]:
    # File permission checks match only Edit(path) rules; an Edit rule covers Write too.
    allowed = ["Read", "Glob", "Grep", f"Edit(/{REVIEW_DIR}/**)", "Bash(ls:*)"]
    return ["claude", "-p", _prompt(draft, snapshot), "--model", MODEL, "--permission-mode", "dontAsk",
            "--allowedTools", ",".join(allowed),
            "--add-dir", str(settings.AGENT_CONFIG_ROOT), "--add-dir", str(Path("~/.claude/projects").expanduser()),
            "--add-dir", str(REVIEW_DIR), "--output-format", "text"]


def validate(review) -> None:
    if not isinstance(review, dict) or not isinstance(review.get("retire"), list):
        raise RuleReviewError("the review needs a retire list")
    if len(review["retire"]) > MAX_PROPOSALS:
        raise RuleReviewError(f"the review proposes more than {MAX_PROPOSALS} rules")
    seen = set()
    for item in review["retire"]:
        if (not isinstance(item, dict) or not isinstance(item.get("id"), str) or item.get("category") not in CATEGORIES
                or not item.get("reason") or not isinstance(item.get("rule"), dict) or not item["rule"].get("text")):
            raise RuleReviewError(f"bad retire entry: {item!r}")
        if REFERENCE_NUMBER.search(item["reason"]):
            raise RuleReviewError(f"reason names a PR, issue, or commit: {item['reason']!r}")
        if item["id"] in seen:
            raise RuleReviewError(f"the review names {item['id']} twice")
        seen.add(item["id"])


def _attach_rules(review, rules: list[dict]) -> None:
    """Check that each proposal names an eligible rule, and copy the rule into it."""
    if not isinstance(review, dict) or not isinstance(review.get("retire"), list):
        return
    eligible = {r["id"]: r for r in rules if r["eligible"]}
    bad = [i.get("id") if isinstance(i, dict) else i for i in review["retire"]
           if not isinstance(i, dict) or i.get("id") not in eligible]
    if bad:
        raise RuleReviewError(f"the review proposes rules that are not eligible: {', '.join(map(str, bad))}")
    for item in review["retire"]:
        r = eligible[item["id"]]
        item["rule"] = {k: r[k] for k in ("section", "text", "changed", "changed_by")}


def run(draft: Path) -> int:
    """Snapshot the rules, run claude to write the draft, then validate and publish it."""
    snapshot = _snapshot_path(draft)
    try:
        rules = collect_rules()
    except (OSError, RuleReviewError) as exc:
        print(f"cannot read the rules: {exc}", flush=True)
        return 1
    state_files.write_json(snapshot, {"file": str(RULES_FILE), "protection_days": PROTECTION.days, "rules": rules},
                           ensure_ascii=False, indent=1)
    try:
        env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
        proc = subprocess.run(review_command(draft, snapshot), cwd=REVIEW_DIR, env=env, text=True, timeout=TIMEOUT_S)
        if proc.returncode != 0:
            return proc.returncode
        try:
            review = json.loads(draft.read_text(encoding="utf-8"))
            _attach_rules(review, rules)
            validate(review)
        except (OSError, json.JSONDecodeError, RuleReviewError) as exc:
            print(f"{draft.name} is invalid: {exc}", flush=True)
            return 1
        review["generated_at"] = datetime.now(timezone.utc).isoformat()
        state_files.write_json(published_path(draft), review, ensure_ascii=False, indent=1)
        draft.unlink()
        return 0
    finally:
        snapshot.unlink(missing_ok=True)


def latest() -> dict | None:
    """The newest valid review, without the entries no longer in AGENTS.md or kept since.

    When none validates, the newest one's error is raised.
    """
    reviews = sorted(p for p in REVIEW_DIR.glob("review-*.json") if REVIEW_NAME.search(p.name)) if REVIEW_DIR.is_dir() else []
    first_error = None
    for path in reversed(reviews):
        try:
            review = json.loads(path.read_text(encoding="utf-8"))
            validate(review)
        except (OSError, json.JSONDecodeError, RuleReviewError) as exc:
            first_error = first_error or RuleReviewError(f"{path.name}: {exc}")
            continue
        present = {r["id"] for r in parse_rules(RULES_FILE.read_text(encoding="utf-8"))}
        kept_ids = kept()
        review["retire"] = [i for i in review["retire"] if i["id"] in present and i["id"] not in kept_ids]
        review["path"] = str(path)
        review["rules_file"] = str(RULES_FILE)
        return review
    if first_error:
        raise first_error
    return None


# ---------------------------------------------------------------- retire and keep


def _entries(ids: list[str]) -> list[dict]:
    """The latest review's entries for the chosen ids, in the given order."""
    if not ids or len(set(ids)) != len(ids):
        raise RuleReviewError("choose each rule once")
    entries = {i["id"]: i for i in (latest() or {}).get("retire", [])}
    missing = [i for i in ids if i not in entries]
    if missing:
        raise RuleReviewError(f"not in the latest review: {', '.join(missing)}")
    return [entries[i] for i in ids]


def _locked(action):
    REVIEW_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOCK_FILE, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return action()


def keep(ids: list[str]) -> dict:
    def action():
        entries = _entries(ids)
        data = kept()
        now = datetime.now(timezone.utc).isoformat()
        for e in entries:
            data[e["id"]] = {"at": now, "section": e["rule"]["section"], "text": e["rule"]["text"]}
        state_files.write_json(KEPT_FILE, data, ensure_ascii=False, indent=1)
        return {"kept": [e["id"] for e in entries]}
    return _locked(action)


def retire(ids: list[str]) -> dict:
    """Delete each chosen rule from AGENTS.md in its own commit, then record it in the archive.

    Every rule is checked first: still in AGENTS.md exactly once, still
    eligible, and AGENTS.md has no uncommitted change. Then the rules go one
    at a time; a failed commit restores AGENTS.md and stops, so the rules
    before it stay retired and the rest stay.
    """
    def action():
        entries = _entries(ids)
        dirty = _git("status", "--porcelain", "--", RULES_FILE.name)
        if dirty.returncode != 0 or dirty.stdout.strip():
            raise RuleReviewError(f"{RULES_FILE.name} has uncommitted changes; commit or revert them first")
        eligible = {r["id"] for r in collect_rules() if r["eligible"]}
        current = parse_rules(RULES_FILE.read_text(encoding="utf-8"))
        for e in entries:
            if sum(r["id"] == e["id"] for r in current) != 1:
                raise RuleReviewError(f"{e['id']} is not in {RULES_FILE.name} exactly once")
            if e["id"] not in eligible:
                raise RuleReviewError(f"{e['id']} changed in the last {PROTECTION.days} days")
        done = []
        for e in entries:
            try:
                _retire_one(e)
            except RuleReviewError as exc:
                raise RuleReviewError(f"retired {len(done)} of {len(entries)}; {exc}") from exc
            done.append(e["id"])
        return {"retired": done, "archive": str(_archive_path())}
    return _locked(action)


def _archive_path() -> Path:
    return ARCHIVE_ROOT / f"{datetime.now().astimezone():%Y-%m-%d}.md"


def _retire_one(entry: dict) -> None:
    """Record the rule in the archive, delete it, and commit; a failed commit undoes both writes."""
    original = RULES_FILE.read_text(encoding="utf-8")
    rule = next(r for r in parse_rules(original) if r["id"] == entry["id"])
    path = _archive_path()
    before = path.read_text(encoding="utf-8") if path.exists() else None
    record = (before or f"# Retired rules {path.stem}\n") + (
        f"\n## {rule['section']}\n\n- {rule['text']}\n\n{entry['category']}: {entry['reason']}\n")
    if entry.get("evidence"):
        record += f"\nEvidence: {entry['evidence']}\n"
    lines = original.split("\n")
    message = (f"Retire a rule from AGENTS.md {rule['section']}\n\n"
               f"Rule review marked it {entry['category']}. The rule was:\n\n"
               f"{rule['text']}\n")
    try:
        state_files.write_text(path, record)
        state_files.write_text(RULES_FILE, "\n".join(lines[:rule["start"] - 1] + lines[rule["end"]:]))
        commit = _git("commit", "-q", "-m", message, "--", RULES_FILE.name, timeout=120)
        failure = None if commit.returncode == 0 else (commit.stderr or commit.stdout).strip()[:300]
    except (OSError, subprocess.SubprocessError) as exc:
        failure = f"{type(exc).__name__}: {exc}"
    if failure is None:
        return
    state_files.write_text(RULES_FILE, original)
    if before is None:
        path.unlink(missing_ok=True)
    else:
        state_files.write_text(path, before)
    raise RuleReviewError(f"{entry['id']} was not retired; AGENTS.md and the archive are restored: {failure}")


def main(argv: list[str]) -> int:
    try:
        if len(argv) == 2 and argv[0] == "run":
            return run(Path(argv[1]))
        if argv == ["latest"]:
            json.dump(latest(), sys.stdout, ensure_ascii=False, indent=1)
            print()
            return 0
        if len(argv) >= 2 and argv[0] in ("retire", "keep"):
            result = (retire if argv[0] == "retire" else keep)(argv[1:])
            print(json.dumps(result, ensure_ascii=False))
            return 0
    except (RuleReviewError, OSError) as exc:
        print(exc, file=sys.stderr)
        return 1
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
