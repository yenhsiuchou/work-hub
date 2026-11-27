"""The Toolkit tab's data: what the agent setup holds right now, and how much each skill is used.

Every section is read from its source files on each request, so the page
cannot drift from them:

    skills   ai-agent-config/skills/*/SKILL.md, and whether install.sh linked
             each one into ~/.claude/skills and ~/.codex/skills
    hooks    ai-agent-config/claude/settings-hooks.json, and whether each
             command is in ~/.claude/settings.json with its script linked
    rules    the global CLAUDE.md and the review workspace's CLAUDE.md
    memory   the review workspace's memory index and each memory's frontmatter
    usage    Claude Code transcripts of the last 7 or 30 days
    graph    which skills each skill and each rule section names

A section whose source cannot be read carries {"error": ...}; the others still show.

CLI:
    python3 toolkit.py [days]     print the inventory as JSON
"""

from __future__ import annotations

import ast
import json
import os
import re
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import retro
import settings

HOME = Path("~").expanduser()
CONFIG_ROOT = Path(os.environ.get("TOOLKIT_CONFIG_ROOT", settings.AGENT_CONFIG_ROOT)).expanduser()
# The review workspace's rules and memory; Claude Code names a project's folder
# by its path with every character other than a letter or digit turned into "-".
PROJECT_SCOPE = retro.WORKSPACE.name
PROJECT_RULES = Path(os.environ.get("TOOLKIT_PROJECT_RULES", str(retro.WORKSPACE / ".claude" / "CLAUDE.md"))).expanduser()
MEMORY_DIR = Path(os.environ.get(
    "TOOLKIT_MEMORY_DIR", str(retro.CLAUDE_PROJECTS / re.sub(r"[^A-Za-z0-9]", "-", str(retro.WORKSPACE)) / "memory"))).expanduser()
CLAUDE_SETTINGS = HOME / ".claude" / "settings.json"

USAGE_WINDOWS = (7, 30)
RECENT_MEMORY_DAYS = 7
MEMORY_TYPES = ("user", "feedback", "project", "reference")
HOOK_EVENTS = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "Stop")

MEMORY_INDEX_LINE = re.compile(r"^- \[(?P<title>[^\]]+)\]\((?P<file>[^)]+)\)\s*(?:[—-]\s*(?P<hook>.*))?$")
HEADING = re.compile(r"^(#{2,3})\s+(.*\S)\s*$")


# ---------------------------------------------------------------- helpers

def _mtime(path: Path) -> str:
    return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()


def frontmatter(path: Path) -> dict:
    """The YAML frontmatter of a Markdown file, for the shapes skills and memories use.

    Handles `key: value`, folded `key: >-` blocks, and one level of nested
    mappings (`metadata:` with indented `key: value` lines).
    """
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    data: dict = {}
    key = None
    folded: list[str] | None = None
    nested: dict | None = None
    for line in lines[1:]:
        if line.strip() == "---":
            break
        indented = line.startswith((" ", "\t"))
        if indented and folded is not None:
            folded.append(line.strip())
            data[key] = " ".join(folded)
            continue
        if indented and nested is not None:
            k, _, v = line.strip().partition(":")
            nested[k.strip()] = v.strip().strip("'\"")
            continue
        k, _, v = line.partition(":")
        key, v = k.strip(), v.strip()
        folded = nested = None
        if v in (">", ">-", "|", "|-"):
            folded = []
            data[key] = ""
        elif v == "":
            nested = data[key] = {}
        else:
            data[key] = v.strip("'\"")
    return data


def _section(collect):
    try:
        return collect()
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}


def _links_to(link: Path, target: Path) -> bool:
    return link.is_symlink() and link.resolve() == target.resolve()


# ---------------------------------------------------------------- usage

_usage_lock = threading.Lock()
# path -> ((mtime, size), [(iso moment, name, how), ...]) for each transcript read so far.
_usage_cache: dict[Path, tuple[tuple[float, int], list[tuple[str, str, str]]]] = {}


def skill_usage(now: datetime | None = None, days: int = USAGE_WINDOWS[-1]) -> dict[str, dict]:
    """Per skill name: {"typed", "auto", "last"} over the last `days` days.

    A transcript is read again only when its mtime or size changed.
    """
    now = now or datetime.now(timezone.utc)
    start = now - timedelta(days=days)
    epoch = datetime.min.replace(tzinfo=timezone.utc)
    usage: dict[str, dict] = {}
    with _usage_lock:
        for path in retro.CLAUDE_PROJECTS.glob("*/*.jsonl"):
            stat = path.stat()
            if datetime.fromtimestamp(stat.st_mtime, timezone.utc) < start:
                continue
            key = (stat.st_mtime, stat.st_size)
            cached = _usage_cache.get(path)
            if cached is None or cached[0] != key:
                uses = [(moment.isoformat(), name, how) for moment, name, how in retro.iter_skill_uses(path, epoch, now)]
                _usage_cache[path] = cached = (key, uses)
            for iso, name, how in cached[1]:
                if datetime.fromisoformat(iso) < start:
                    continue
                row = usage.setdefault(name.lstrip("/"), {"typed": 0, "auto": 0, "last": None})
                row[how] += 1
                if row["last"] is None or iso > row["last"]:
                    row["last"] = iso
    return usage


# ---------------------------------------------------------------- sections

def collect_skills(usage: dict[str, dict]) -> list[dict]:
    root = CONFIG_ROOT / "skills"
    if not root.is_dir():
        raise OSError(f"no skills directory at {root}")
    skills = []
    for skill_file in sorted(root.glob("*/SKILL.md")):
        meta = frontmatter(skill_file)
        name = meta.get("name") or skill_file.parent.name
        use = usage.get(name, {"typed": 0, "auto": 0, "last": None})
        skills.append({
            "name": name,
            "description": meta.get("description", ""),
            "path": str(skill_file),
            "modified": _mtime(skill_file),
            "installed": {
                "claude": _links_to(HOME / ".claude" / "skills" / skill_file.parent.name, skill_file.parent),
                "codex": _links_to(HOME / ".codex" / "skills" / skill_file.parent.name, skill_file.parent),
            },
            **use,
        })
    return skills


def _hook_doc(script: Path) -> tuple[str, str]:
    """A hook script's module docstring as (first paragraph on one line, the rest)."""
    try:
        doc = ast.get_docstring(ast.parse(script.read_text(encoding="utf-8"))) or ""
    except (OSError, SyntaxError):
        return "", ""
    first, _, rest = doc.strip().partition("\n\n")
    first = re.sub(r"^[A-Za-z ]+ hooks?:\s*", "", first.replace("\n", " "))
    return first[:1].upper() + first[1:], rest.strip()


def collect_hooks() -> list[dict]:
    config = json.loads((CONFIG_ROOT / "claude" / "settings-hooks.json").read_text(encoding="utf-8"))
    try:
        installed_text = CLAUDE_SETTINGS.read_text(encoding="utf-8")
    except OSError:
        installed_text = ""
    hooks = []
    for event, groups in config.get("hooks", {}).items():
        for group in groups:
            for hook in group.get("hooks", []):
                command = hook.get("command", "")
                script_name = next((Path(part).name for part in command.split() if part.endswith((".py", ".sh"))), command)
                source = CONFIG_ROOT / "hooks" / script_name
                summary, detail = _hook_doc(source)
                hooks.append({
                    "event": event,
                    "matcher": group.get("matcher", ""),
                    "script": script_name,
                    "command": command,
                    "path": str(source),
                    "summary": summary,
                    "detail": detail,
                    "timeout": hook.get("timeout"),
                    "installed": json.dumps(command)[1:-1] in installed_text
                                 and _links_to(HOME / ".claude" / "hooks" / script_name, source),
                })
    order = {event: i for i, event in enumerate(HOOK_EVENTS)}
    hooks.sort(key=lambda h: order.get(h["event"], len(order)))
    return hooks


def _rule_sections(path: Path) -> list[dict]:
    """Each `##`/`###` heading with the number of top-level bullets under it."""
    sections: list[dict] = []
    in_code = False
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        match = HEADING.match(line)
        if match:
            sections.append({"title": match.group(2), "level": len(match.group(1)), "line": number, "rules": 0})
        elif line.startswith("- ") and sections:
            sections[-1]["rules"] += 1
    return [s for s in sections if s["rules"]]


def collect_rules() -> list[dict]:
    files = [("Global", HOME / ".claude" / "CLAUDE.md"), (PROJECT_SCOPE, PROJECT_RULES)]
    out = []
    for scope, path in files:
        entry = {"scope": scope, "path": str(path.resolve() if path.exists() else path)}
        try:
            entry["sections"] = _rule_sections(path)
        except OSError as exc:
            entry["error"] = f"{type(exc).__name__}: {exc}"
        out.append(entry)
    return out


def collect_memory(now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    index = (MEMORY_DIR / "MEMORY.md").read_text(encoding="utf-8")
    items = []
    indexed = set()
    for line in index.splitlines():
        match = MEMORY_INDEX_LINE.match(line.strip())
        if not match:
            continue
        path = MEMORY_DIR / match.group("file")
        indexed.add(path.name)
        meta = frontmatter(path) if path.exists() else {}
        kind = (meta.get("metadata") or {}).get("type") if isinstance(meta.get("metadata"), dict) else None
        kind = kind or meta.get("type")
        items.append({
            "title": match.group("title"),
            "hook": (match.group("hook") or "").strip(),
            "path": str(path),
            "type": kind if kind in MEMORY_TYPES else "other",
            "modified": _mtime(path) if path.exists() else None,
            "missing": not path.exists(),
        })
    recent = now - timedelta(days=RECENT_MEMORY_DAYS)
    unindexed = sorted(p.name for p in MEMORY_DIR.glob("*.md") if p.name != "MEMORY.md" and p.name not in indexed)
    return {
        "path": str(MEMORY_DIR / "MEMORY.md"),
        "items": items,
        "recent": sum(1 for i in items if i["modified"] and datetime.fromisoformat(i["modified"]) >= recent),
        "recent_days": RECENT_MEMORY_DAYS,
        "unindexed": unindexed,
    }


def _mention(name: str) -> re.Pattern:
    return re.compile(rf"(?<![\w-]){re.escape(name)}(?![\w-])")


def _paragraphs(lines: list[str]) -> list[str]:
    """Markdown lines split into bullets and paragraphs, each joined onto one line."""
    blocks: list[list[str]] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "```", "|")) or re.match(r"(\d+\.|-|\*)\s", stripped) or not blocks:
            blocks.append([])
        if stripped and not stripped.startswith("```"):
            blocks[-1].append(stripped)
    return [" ".join(b) for b in blocks if b]


def _markdown_paragraphs(path: Path) -> list[str]:
    """A Markdown file's paragraphs; its frontmatter contributes only the description."""
    lines = path.read_text(encoding="utf-8").splitlines()
    head: list[str] = []
    if lines and lines[0].strip() == "---":
        end = next((i for i, line in enumerate(lines[1:], 1) if line.strip() == "---"), 0)
        description = frontmatter(path).get("description")
        head = [description] if description else []
        lines = lines[end + 1:]
    return head + _paragraphs(lines)


# A skill calls another when a verb such as "run" or "follow" comes shortly
# before the name, in the same sentence. "For <case>, use X" sends a case
# elsewhere, "as in Step 1 of X" points at X's text, and a path such as
# `../X/references/...` reuses a file; none of them is a call.
CALL_VERB = re.compile(r"\b(run|runs|follow|follows|use|uses|using|with|apply|applies|invoke|calls?)\b[^.;:|]{0,50}$", re.I)
ROUTING = re.compile(r"\bfor\b[^.;]*,\s*use\s*\W*$", re.I)


def _is_call(text: str, match: re.Match) -> bool:
    before = text[:match.start()]
    if before.endswith("../") or text[match.end():match.end() + 1] == "/":
        return False
    verb = CALL_VERB.search(before)
    return bool(verb) and not re.search(r"\bas\b", before[verb.end(1):]) and not ROUTING.search(before)


def _sentence_at(text: str, match: re.Match, limit: int = 220) -> str:
    """The sentence of text that holds match, cut to limit characters."""
    start = max(text.rfind(mark, 0, match.start()) for mark in (". ", "; ", "| "))
    start = 0 if start < 0 else start + 2
    ends = [i for i in (text.find(mark, match.end()) for mark in (". ", "; ")) if i >= 0]
    sentence = text[start:min(ends) + 1 if ends else len(text)].strip()
    return sentence if len(sentence) <= limit else sentence[:limit - 3] + "..."


def _edges_from(source: str, paragraphs: list[str], targets: list[str], edges: dict) -> None:
    """Add an edge from source to each target its paragraphs name.

    A skill's edge is a "call" when one paragraph calls the target (see
    CALL_VERB), and a "mention" otherwise; a rule section's edge is a "rule".
    """
    for target in targets:
        pattern = _mention(target)
        for text in paragraphs:
            for match in pattern.finditer(text):
                call = source.startswith("skill:") and _is_call(text, match)
                edge = edges.setdefault((source, target), {
                    "source": source, "target": f"skill:{target}",
                    "kind": "rule" if source.startswith("rule:") else "mention", "count": 0, "examples": []})
                edge["count"] += 1
                if call and edge["kind"] != "call":
                    edge["kind"] = "call"
                    edge["examples"] = []
                if (call or edge["kind"] != "call") and len(edge["examples"]) < 3:
                    edge["examples"].append(_sentence_at(text, match))


def collect_graph(skill_names: list[str]) -> dict:
    """Nodes and edges for the skill map.

    An edge A -> B means A's text names skill B: a skill's own Markdown files
    (SKILL.md and its references), or a `##`/`###` section of a rules file.
    Only rule sections that name a skill become nodes.
    """
    nodes = [{"id": f"skill:{name}", "kind": "skill", "label": name} for name in skill_names]
    edges: dict = {}
    for name in skill_names:
        folder = CONFIG_ROOT / "skills" / name
        paragraphs = [p for f in sorted(folder.rglob("*.md")) for p in _markdown_paragraphs(f)]
        _edges_from(f"skill:{name}", paragraphs, [n for n in skill_names if n != name], edges)
    for scope, path in (("Global", HOME / ".claude" / "CLAUDE.md"), (PROJECT_SCOPE, PROJECT_RULES)):
        if not path.exists():
            continue
        sections: list[tuple[str, list[str]]] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            match = HEADING.match(line)
            if match:
                sections.append((match.group(2), []))
            elif sections:
                sections[-1][1].append(line)
        for title, lines in sections:
            source = f"rule:{scope}:{title}"
            before = len(edges)
            _edges_from(source, _paragraphs(lines), skill_names, edges)
            if len(edges) > before:
                nodes.append({"id": source, "kind": "rule", "label": title, "scope": scope, "path": str(path.resolve())})
    return {"nodes": nodes, "edges": list(edges.values())}


def _is_skill(name: str, row: dict) -> bool:
    """Whether a used name is a skill; a typed name may also be a built-in command such as /compact."""
    return (row["auto"] > 0 or ":" in name
            or (HOME / ".claude" / "skills" / name).exists() or (PROJECT_RULES.parent / "skills" / name).exists())


def inventory(now: datetime | None = None, days: int = USAGE_WINDOWS[-1]) -> dict:
    now = now or datetime.now(timezone.utc)
    if days not in USAGE_WINDOWS:
        days = USAGE_WINDOWS[-1]
    usage = _section(lambda: skill_usage(now, days))
    usage_ok = isinstance(usage, dict) and "error" not in usage
    skills = _section(lambda: collect_skills(usage if usage_ok else {}))
    own = {s["name"] for s in skills} if isinstance(skills, list) else set()
    other = sorted(({"name": name, **row} for name, row in (usage.items() if usage_ok else [])
                    if name not in own and _is_skill(name, row)),
                   key=lambda r: -(r["typed"] + r["auto"]))
    return {
        "skills": skills,
        "usage_error": None if usage_ok else usage.get("error"),
        "usage_days": days,
        "usage_windows": list(USAGE_WINDOWS),
        "other_skill_uses": other,
        "hooks": _section(collect_hooks),
        "hook_events": list(HOOK_EVENTS),
        "rules": _section(collect_rules),
        "graph": _section(lambda: collect_graph(sorted(own))),
        "memory": _section(lambda: collect_memory(now)),
        "generated_at": now.isoformat(),
    }


if __name__ == "__main__":
    json.dump(inventory(days=int(sys.argv[1]) if len(sys.argv) > 1 else USAGE_WINDOWS[-1]), sys.stdout, ensure_ascii=False, indent=2)
    print()
