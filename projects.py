"""Hierarchical project tracking: load `*.project.yaml`, derive status, render progress.

Project management lives apart from the design documents. Each project is a
`<id>.project.yaml` under the projects root; it links to its design document
but never edits it. Its items are PRs, sub-projects, or groups; a sub-project
item points at another project whose `parent` names this one, and a group
item lists in `parts` the items of the same project that a split PR became. Item status comes
from GitHub (`gh`), from a local branch, or from a manual `state`; nothing
else is stored by hand. `sync` writes a generated page `<id>.md` next to each
project file: links to the design document, the parent and the children, the
progress graph, and the item table. Run `python3 projects.py --help` for the
CLI.

The project files use a small YAML subset so the tool needs no third-party
package: top-level `key: value` pairs and one block list of mappings
(`items:`); values are plain, quoted, or flow-list (`[a, "b"]`) scalars.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import settings
import state_files
import triage

PROJECTS_ROOT = Path(os.environ.get("PROJECTS_ROOT", settings.NOTES_ROOT / "projects")).expanduser()
WORKSPACE = settings.WORKSPACE
PR_CACHE_PATH = triage.DATA_DIR / "project_prs.json"
# Held across each read-merge-write of PR_CACHE_PATH, never across a GitHub
# fetch: a page load reads the cache while a slow fetch runs.
_PR_CACHE_LOCK = threading.Lock()
PR_CACHE_TTL_S = 180
PROJECT_SUFFIX = ".project.yaml"

MANUAL_STATES = {"cancelled", "wip", "done"}
ITEM_KEYS = {"id", "label", "title", "prs", "branch", "depends_on", "after", "optional", "state", "note", "project",
             "parts"}
# A group stands for the PRs its parts carry; it names, waits for, and opens nothing itself.
GROUP_KEYS = {"id", "label", "title", "note", "optional", "parts"}
PROJECT_KEYS = {"id", "title", "doc", "parent", "repo", "worktree", "reason", "parked", "reviews", "issues",
                "invariants", "design_frozen", "courses", "decisions", "items"}
INVARIANT_KEYS = {"id", "text"}
COURSE_KEYS = {"slug", "dir"}
DECISION_KEYS = {"id", "question", "short_question", "status", "choice", "short_choice", "date", "depends_on", "note",
                 "level", "serves", "learn"}
# The decision board shows `short_question` or `short_choice` on a card; the full text is on hover.
SHORT_TEXT_MAX = 60
# A card shows its short text alone, so the text names its subject: it does not open with
# Yes or No and uses no pronoun that would point at the hidden question.
SHORT_TEXT_VAGUE = re.compile(r"^(yes|no)\b|\b(it|its|they|them|their|this|these|those)\b", re.IGNORECASE)
# Nor does it use a label that only the design doc defines, such as P10, C5, G3b, 8d, or T_pkt.
SHORT_TEXT_DOC_LABEL = re.compile(r"\b([A-Z]{1,2}\d+[a-z]?|\d+[a-z]|T_[a-z]+)\b")
DECISION_STATES = ("open", "proposed", "reopened", "decided", "superseded")
# Decision levels from the top of the design down; a decision builds only on its own level or above.
DECISION_LEVELS = ("ownership", "contract", "mechanism")
# The steps of a top-down design: the frame (problem and invariants), one step per
# decision level, the PR split, then the final review of the whole document.
# `design_frozen` lists the steps already frozen.
DESIGN_STEPS = ("frame",) + DECISION_LEVELS + ("split", "review")
DESIGN_STEP_TITLES = {"frame": "L0 Frame", "ownership": "L1 Ownership", "contract": "L2 Contract",
                      "mechanism": "L3 Mechanism", "split": "L4 PR split", "review": "L5 Final review"}
REVIEWS_ROOT = Path(os.environ.get("REVIEWS_ROOT", settings.NOTES_ROOT / "reviews" / "design-docs")).expanduser()
# Session scratchpads, where review skills keep the run directories of reviews in progress.
REVIEW_RUNS_GLOB = os.environ.get("REVIEW_RUNS_GLOB", "/private/tmp/claude-*/*/*/scratchpad")
ARCHIVE_NAME = re.compile(r"\d{8}-\d{4}")
RUN_STALL_S = 6 * 3600
RUN_FINISHED_RECENT_S = 24 * 3600
PROJECT_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
SUGGESTED_DIR = "suggested"


class ProjectError(Exception):
    pass


# ---------------------------------------------------------------- YAML subset


def _strip_comment(line: str) -> str:
    quote = None
    for i, ch in enumerate(line):
        if quote:
            if ch == "\\" and quote == '"':
                continue
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
            return line[:i].rstrip()
    return line.rstrip()


def _split_flow(body: str, where: str) -> list[str]:
    parts, current, quote = [], "", None
    for ch in body:
        if quote:
            current += ch
            if ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
            current += ch
        elif ch == ",":
            parts.append(current.strip())
            current = ""
        elif ch in "[]{}":
            raise ProjectError(f"{where}: nested collections are not supported")
        else:
            current += ch
    if quote:
        raise ProjectError(f"{where}: unterminated quote")
    if current.strip():
        parts.append(current.strip())
    return parts


def _scalar(text: str, where: str):
    text = text.strip()
    if text.startswith("["):
        if not text.endswith("]"):
            raise ProjectError(f"{where}: unterminated flow list")
        return [_scalar(part, where) for part in _split_flow(text[1:-1], where)]
    if text.startswith('"'):
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise ProjectError(f"{where}: bad double-quoted string: {exc}") from None
    if text.startswith("'"):
        if len(text) < 2 or not text.endswith("'"):
            raise ProjectError(f"{where}: unterminated single-quoted string")
        return text[1:-1].replace("''", "'")
    if text in ("", "~", "null"):
        return None
    if text in ("true", "false"):
        return text == "true"
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    return text


_KEY = re.compile(r"([A-Za-z_][A-Za-z0-9_]*):(?:\s+(.*))?$")


def parse_yaml_subset(text: str, path: Path) -> dict:
    lines = []
    for number, raw in enumerate(text.splitlines(), start=1):
        if "\t" in raw[: len(raw) - len(raw.lstrip())]:
            raise ProjectError(f"{path}:{number}: use spaces, not tabs, for indentation")
        content = _strip_comment(raw)
        if content.strip():
            lines.append((len(content) - len(content.lstrip()), content.strip(), number))

    result: dict = {}
    i = 0
    while i < len(lines):
        indent, content, number = lines[i]
        where = f"{path}:{number}"
        if indent != 0:
            raise ProjectError(f"{where}: unexpected indentation")
        match = _KEY.match(content)
        if not match:
            raise ProjectError(f"{where}: expected 'key: value'")
        key, value = match.group(1), match.group(2)
        if key in result:
            raise ProjectError(f"{where}: duplicate key '{key}'")
        i += 1
        if value is not None and value.strip():
            result[key] = _scalar(value, where)
            continue
        block = []
        while i < len(lines) and lines[i][0] > 0:
            block.append(lines[i])
            i += 1
        result[key] = _parse_block_list(block, path) if block else None
    return result


def _parse_block_list(block: list[tuple[int, str, int]], path: Path) -> list:
    items: list = []
    dash_indent = block[0][0]
    current: dict | None = None
    key_indent = None
    for indent, content, number in block:
        where = f"{path}:{number}"
        if indent == dash_indent and content.startswith("-"):
            rest = content[1:].strip()
            match = _KEY.match(rest)
            if match:
                current = {}
                items.append(current)
                key_indent = dash_indent + (len(content) - len(rest))
                key, value = match.group(1), match.group(2)
                current[key] = _scalar(value or "", where)
            else:
                current = None
                items.append(_scalar(rest, where))
            continue
        if current is None or indent != key_indent:
            raise ProjectError(f"{where}: expected '- ' or a key aligned with the item above")
        match = _KEY.match(content)
        if not match:
            raise ProjectError(f"{where}: expected 'key: value'")
        key, value = match.group(1), match.group(2)
        if key in current:
            raise ProjectError(f"{where}: duplicate key '{key}'")
        if value is None or not value.strip():
            raise ProjectError(f"{where}: nested blocks are not supported; use a flow list [a, b]")
        current[key] = _scalar(value, where)
    return items


# ---------------------------------------------------------------- model


@dataclass
class Item:
    project: "Project"
    id: str
    label: str
    title: str
    prs: list[int]
    branch: str | None
    depends_on: list[str]
    after: list[tuple[str, str]]  # (ref, edge label)
    optional: bool
    state: str | None
    note: str | None
    subproject: str | None
    parts: list[str] = field(default_factory=list)
    # Set by `check_tree`: the id of the group that lists this item in `parts`.
    part_of: str | None = None
    # Derived by `derive_status`.
    status: str = "todo"
    ready: bool = False
    blockers: list[str] = field(default_factory=list)
    counts: tuple[int, int] | None = None  # (done, total) for a sub-project or group item
    # From GitHub: the branch the item's open PR merges into, the item that owns
    # that branch, and the warnings about the gap between the two and depends_on.
    base: dict | None = None
    stack_warnings: list[str] = field(default_factory=list)

    @property
    def qid(self) -> str:
        return f"{self.project.id}:{self.id}"

    @property
    def container(self) -> bool:
        """Whether the item finishes with other items rather than with its own PRs."""
        return bool(self.subproject or self.parts)


@dataclass
class Decision:
    id: str
    question: str
    status: str
    choice: str
    date: str | None
    depends_on: list[str]
    note: str | None
    level: str | None = None
    serves: list[str] = field(default_factory=list)
    learn: list[Path] = field(default_factory=list)
    short_question: str = ""
    short_choice: str = ""


@dataclass
class Invariant:
    id: str
    text: str


@dataclass
class Course:
    """A direct-instruction course that teaches the concepts of this design."""
    slug: str
    dir: Path


@dataclass
class Project:
    id: str
    title: str
    path: Path
    doc: Path | None
    parent: str | None
    repo: str | None
    worktree: str | None
    reason: str | None = None
    # Why the project is on hold; a parked project and its sub-projects stay off Needs you.
    parked: str | None = None
    reviews: list[str] = field(default_factory=list)
    # Numbers of the issues in the project's repository that the project works on.
    issues: list[int] = field(default_factory=list)
    invariants: list[Invariant] = field(default_factory=list)
    design_frozen: list[str] = field(default_factory=list)
    courses: list[Course] = field(default_factory=list)
    decisions: list[Decision] = field(default_factory=list)
    items: list[Item] = field(default_factory=list)

    def decision(self, decision_id: str) -> Decision | None:
        return next((d for d in self.decisions if d.id == decision_id), None)

    @property
    def worktree_path(self) -> Path | None:
        return Path(self.worktree).expanduser() if self.worktree else None

    def item(self, item_id: str) -> Item | None:
        return next((it for it in self.items if it.id == item_id), None)


@dataclass
class Tree:
    projects: dict[str, Project]

    def roots(self) -> list[Project]:
        return [p for p in self.projects.values() if not p.parent]

    def children(self, project: Project) -> list[Project]:
        return [self.projects[it.subproject] for it in project.items if it.subproject in self.projects]

    def part_items(self, group: Item) -> list[Item]:
        """The live parts of a group, in `parts` order."""
        parts = [group.project.item(pid) for pid in group.parts]
        return [it for it in parts if it and it.state != "cancelled"]

    def leaf_deps(self, item: Item) -> list[Item]:
        """What an item waits for, with each group replaced by its parts."""
        out = []
        for ref in item.depends_on:
            dep = self.resolve(ref, item.project)
            out += self.part_items(dep) if dep.parts else [dep]
        return out

    def resolve(self, ref: str, context: Project) -> Item:
        project_id, _, item_id = ref.rpartition(":")
        project = self.projects.get(project_id) if project_id else context
        if project is None:
            raise ProjectError(f"{context.path}: unknown project in reference '{ref}'")
        item = project.item(item_id)
        if item is None:
            raise ProjectError(f"{context.path}: unknown item in reference '{ref}'")
        return item


def _str_list(value, where: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        value = [value]
    return [str(v) for v in value]


def _issue_numbers(value, where: str) -> list[int]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(n, int) and not isinstance(n, bool) and n > 0 for n in value) or len(set(value)) != len(value):
        raise ProjectError(f"{where}: 'issues' must list distinct positive issue numbers")
    return list(value)


def _load_project(path: Path) -> Project:
    data = parse_yaml_subset(path.read_text(), path)
    unknown = set(data) - PROJECT_KEYS
    if unknown:
        raise ProjectError(f"{path}: unknown keys {sorted(unknown)}")
    if not data.get("id"):
        raise ProjectError(f"{path}: 'id' is required")
    doc = (path.parent / data["doc"]).resolve() if data.get("doc") else None
    project = Project(
        id=str(data["id"]),
        title=str(data.get("title") or data["id"]),
        path=path,
        doc=doc,
        parent=data.get("parent"),
        repo=data.get("repo"),
        worktree=data.get("worktree"),
        reason=data.get("reason"),
        parked=str(data["parked"]) if data.get("parked") else None,
        reviews=_str_list(data.get("reviews"), str(path)),
        issues=_issue_numbers(data.get("issues"), str(path)),
    )
    for raw in data.get("invariants") or []:
        where = f"{path}: invariant {raw.get('id') if isinstance(raw, dict) else raw!r}"
        if not isinstance(raw, dict) or raw.get("id") is None or not raw.get("text"):
            raise ProjectError(f"{where}: each invariant needs an 'id' and a 'text'")
        unknown = set(raw) - INVARIANT_KEYS
        if unknown:
            raise ProjectError(f"{where}: unknown keys {sorted(unknown)}")
        project.invariants.append(Invariant(id=str(raw["id"]), text=str(raw["text"])))
    project.design_frozen = _str_list(data.get("design_frozen"), str(path))
    unknown_steps = set(project.design_frozen) - set(DESIGN_STEPS)
    if unknown_steps:
        raise ProjectError(f"{path}: design_frozen has unknown steps {sorted(unknown_steps)}; use {list(DESIGN_STEPS)}")
    for raw in data.get("courses") or []:
        where = f"{path}: course {raw.get('slug') if isinstance(raw, dict) else raw!r}"
        if not isinstance(raw, dict) or not raw.get("slug") or not raw.get("dir"):
            raise ProjectError(f"{where}: each course needs a 'slug' and a 'dir'")
        unknown = set(raw) - COURSE_KEYS
        if unknown:
            raise ProjectError(f"{where}: unknown keys {sorted(unknown)}")
        project.courses.append(Course(slug=str(raw["slug"]), dir=(path.parent / str(raw["dir"])).expanduser().resolve()))
    for raw in data.get("decisions") or []:
        where = f"{path}: decision {raw.get('id') if isinstance(raw, dict) else raw!r}"
        if not isinstance(raw, dict) or raw.get("id") is None:
            raise ProjectError(f"{where}: each decision needs an 'id'")
        unknown = set(raw) - DECISION_KEYS
        if unknown:
            raise ProjectError(f"{where}: unknown keys {sorted(unknown)}")
        status = raw.get("status") or "open"
        if status not in DECISION_STATES:
            raise ProjectError(f"{where}: status must be one of {list(DECISION_STATES)}")
        level = raw.get("level")
        if level is not None and level not in DECISION_LEVELS:
            raise ProjectError(f"{where}: level must be one of {list(DECISION_LEVELS)}")
        project.decisions.append(Decision(
            id=str(raw["id"]),
            question=str(raw.get("question") or ""),
            short_question=str(raw.get("short_question") or ""),
            status=status,
            choice=str(raw.get("choice") or ""),
            short_choice=str(raw.get("short_choice") or ""),
            date=str(raw["date"]) if raw.get("date") else None,
            depends_on=_str_list(raw.get("depends_on"), where),
            note=raw.get("note"),
            level=level,
            serves=_str_list(raw.get("serves"), where),
            learn=[(path.parent / ref).expanduser().resolve() for ref in _str_list(raw.get("learn"), where)],
        ))
    for raw in data.get("items") or []:
        where = f"{path}: item {raw.get('id') if isinstance(raw, dict) else raw!r}"
        if not isinstance(raw, dict) or raw.get("id") is None:
            raise ProjectError(f"{where}: each item needs an 'id'")
        unknown = set(raw) - (GROUP_KEYS if "parts" in raw else ITEM_KEYS)
        if unknown:
            kind = "a group item (one with 'parts')" if "parts" in raw else "an item"
            raise ProjectError(f"{where}: unknown keys {sorted(unknown)} for {kind}")
        state = raw.get("state")
        if state is not None and state not in MANUAL_STATES:
            raise ProjectError(f"{where}: state must be one of {sorted(MANUAL_STATES)}")
        after = []
        for entry in _str_list(raw.get("after"), where):
            ref, _, label = entry.partition("|")
            after.append((ref.strip(), label.strip()))
        item_id = str(raw["id"])
        subproject = raw.get("project")
        project.items.append(
            Item(
                project=project,
                id=item_id,
                label=str(raw.get("label") or (item_id if subproject else f"PR {item_id}")),
                title=str(raw.get("title") or ""),
                prs=[int(n) for n in _str_list(raw.get("prs"), where)],
                branch=raw.get("branch"),
                depends_on=_str_list(raw.get("depends_on"), where),
                after=after,
                optional=bool(raw.get("optional")),
                state=state,
                note=raw.get("note"),
                subproject=str(subproject) if subproject else None,
                parts=_str_list(raw.get("parts"), where),
            )
        )
    return project


def load_tree(root: Path = PROJECTS_ROOT) -> Tree:
    projects: dict[str, Project] = {}
    for path in sorted(root.glob(f"*{PROJECT_SUFFIX}")):
        project = _load_project(path)
        if project.id in projects:
            raise ProjectError(f"{path}: project id '{project.id}' also used by {projects[project.id].path}")
        projects[project.id] = project
    tree = Tree(projects)
    check_tree(tree)
    return tree


def check_tree(tree: Tree) -> None:
    for project in tree.projects.values():
        seen = set()
        for item in project.items:
            if item.id in seen:
                raise ProjectError(f"{project.path}: duplicate item id '{item.id}'")
            seen.add(item.id)
            for ref in item.depends_on + [ref for ref, _ in item.after]:
                tree.resolve(ref, project)
            if item.subproject:
                child = tree.projects.get(item.subproject)
                if child is None:
                    raise ProjectError(f"{project.path}: item '{item.id}' names unknown project '{item.subproject}'")
                if child.parent != project.id:
                    raise ProjectError(f"{child.path}: parent must be '{project.id}', which lists it as item '{item.id}'")
                if item.prs or item.branch:
                    raise ProjectError(f"{project.path}: sub-project item '{item.id}' cannot have prs or branch")
            if item.parts:
                _check_group(project, item)
        if project.parent:
            parent = tree.projects.get(project.parent)
            if parent is None:
                raise ProjectError(f"{project.path}: unknown parent '{project.parent}'")
            if not any(it.subproject == project.id for it in parent.items):
                raise ProjectError(f"{parent.path}: no item has 'project: {project.id}', but {project.path} names it as parent")
        if project.doc and not project.doc.exists():
            raise ProjectError(f"{project.path}: doc {project.doc} does not exist")
        if project.issues and not _repo_of(tree, project):
            raise ProjectError(f"{project.path}: 'issues' needs a 'repo' here or on a parent")
        _check_decisions(project)
    _check_cycles(tree)


def _check_group(project: Project, group: Item) -> None:
    """A group's parts are distinct PR items of its own project, each in no other group."""
    if len(set(group.parts)) != len(group.parts):
        raise ProjectError(f"{project.path}: group '{group.id}' lists a part twice")
    for part_id in group.parts:
        part = project.item(part_id)
        if part is None:
            raise ProjectError(f"{project.path}: group '{group.id}' names unknown part '{part_id}' (parts are ids in this file)")
        if part.container:
            raise ProjectError(f"{project.path}: part '{part_id}' of group '{group.id}' must be a PR item, not a group or sub-project")
        if part.part_of and part.part_of != group.id:
            raise ProjectError(f"{project.path}: item '{part_id}' is a part of both '{part.part_of}' and '{group.id}'")
        part.part_of = group.id
        # The progress of a sub-project counts a group through its parts.
        part.optional = part.optional or group.optional


def _check_decisions(project: Project) -> None:
    ids = [d.id for d in project.decisions] + [i.id for i in project.invariants]
    duplicates = {i for i in ids if ids.count(i) > 1}
    if duplicates:
        raise ProjectError(f"{project.path}: duplicate decision or invariant ids {sorted(duplicates)}")
    invariant_ids = {i.id for i in project.invariants}
    for d in project.decisions:
        for ref in d.depends_on:
            if project.decision(ref) is None:
                raise ProjectError(f"{project.path}: decision {d.id} depends on unknown decision '{ref}'")
        for ref in d.serves:
            if ref not in invariant_ids:
                raise ProjectError(f"{project.path}: decision {d.id} serves unknown invariant '{ref}'")
        for ref in d.learn:
            if not ref.exists():
                raise ProjectError(f"{project.path}: decision {d.id} links missing material {ref}")
    for course in project.courses:
        if not course.dir.is_dir():
            raise ProjectError(f"{project.path}: course {course.slug} directory {course.dir} does not exist")
    state: dict[str, int] = {}

    def visit(d: Decision, path: list[str]) -> None:
        state[d.id] = 1
        for ref in d.depends_on:
            if state.get(ref) == 1:
                raise ProjectError(f"{project.path}: decision cycle: {' -> '.join(path + [ref])}")
            if not state.get(ref):
                visit(project.decision(ref), path + [ref])
        state[d.id] = 2

    for d in project.decisions:
        if not state.get(d.id):
            visit(d, [d.id])


def _check_cycles(tree: Tree) -> None:
    """Reject a cycle through depends_on, after, or a sub-project and its items."""
    edges: dict[str, list[str]] = {}
    for project in tree.projects.values():
        for item in project.items:
            targets = [tree.resolve(r, project).qid for r in item.depends_on + [r for r, _ in item.after]]
            edges.setdefault(item.qid, []).extend(targets)
            if item.subproject:
                child = tree.projects[item.subproject]
                # The sub-project item finishes after each of its items.
                edges[item.qid].extend(it.qid for it in child.items)
            # A group finishes after each of its parts.
            edges[item.qid].extend(f"{project.id}:{pid}" for pid in item.parts)
    color: dict[str, int] = {}

    def visit(node: str, stack: list[str]) -> None:
        color[node] = 1
        for nxt in edges.get(node, []):
            if color.get(nxt) == 1:
                cycle = stack[stack.index(nxt):] + [nxt] if nxt in stack else [node, nxt]
                raise ProjectError(f"dependency cycle: {' -> '.join(cycle)}")
            if not color.get(nxt):
                visit(nxt, stack + [nxt])
        color[node] = 2

    for node in edges:
        if not color.get(node):
            visit(node, [node])


# ---------------------------------------------------------------- GitHub and git state


def _repo_of(tree: Tree, project: Project) -> str | None:
    while project:
        if project.repo:
            return project.repo
        project = tree.projects.get(project.parent) if project.parent else None
    return None


def _parked_reason(tree: Tree, project: Project) -> str | None:
    """The `parked` of the project or of its nearest parked ancestor."""
    while project:
        if project.parked:
            return project.parked
        project = tree.projects.get(project.parent) if project.parent else None
    return None


def fetch_pr_states(tree: Tree, *, max_age_s: float = PR_CACHE_TTL_S) -> dict[str, dict]:
    """Return {"<repo>#<n>": {state, isDraft, approval, url, baseRefName, headRefName}} for every PR the projects name.

    `approval` is `triage.approval_state`'s first value. When the cache is
    older than `max_age_s`, every PR is fetched again; otherwise only the PRs
    not cached yet are.
    """
    wanted: dict[str, set[int]] = {}
    for project in tree.projects.values():
        repo = _repo_of(tree, project)
        numbers = {n for it in project.items for n in it.prs}
        if numbers and not repo:
            raise ProjectError(f"{project.path}: items name PRs, but no 'repo' is set here or on a parent")
        if numbers:
            wanted.setdefault(repo, set()).update(numbers)

    started = time.time()
    with _PR_CACHE_LOCK:
        cache_at, cached = _read_pr_cache()
        fresh = started - cache_at < max_age_s
        if not wanted and not fresh:
            # No project names a PR: there is nothing to fetch, and nothing is out of date.
            state_files.write_json(PR_CACHE_PATH, {"fetched_at": started, "prs": {}})
            return {}
    states = cached if fresh else {}
    missing = {repo: sorted(n for n in nums if f"{repo}#{n}" not in states) for repo, nums in wanted.items()}
    if not any(missing.values()):
        return states
    fetched = _fetch_pr_states_from_github(missing, started)
    with _PR_CACHE_LOCK:
        cache_at, cached = _read_pr_cache()
        if fresh and cached:
            # Filling in a few missing entries leaves the others as old as before,
            # and keeps an entry another fetch wrote meanwhile.
            prs, fetched_at = {**fetched, **cached}, cache_at
        elif cache_at > started:
            # A full fetch that started later already wrote every PR it wanted.
            prs, fetched_at = cached, cache_at
        else:
            # A full fetch, or a fill of an empty cache: every wanted PR was fetched
            # now. It drops the PRs no project names, and keeps only the entries a
            # fill that started later wrote meanwhile.
            later = {k: v for k, v in cached.items() if v.get("fetched", 0) > started}
            prs, fetched_at = {**fetched, **later}, started
        state_files.write_json(PR_CACHE_PATH, {"fetched_at": fetched_at, "prs": prs})
    return prs


def _read_pr_cache() -> tuple[float, dict[str, dict]]:
    """(fetched_at, states) of PR_CACHE_PATH; an entry without the branch or approval fields counts as missing."""
    cache = state_files.read_json(PR_CACHE_PATH, {})
    if not isinstance(cache, dict):
        cache = {}
    states = cache.get("prs", {})
    if not isinstance(states, dict):
        states = {}
    return cache.get("fetched_at", 0), {k: v for k, v in states.items() if "baseRefName" in v and "approval" in v}


def _fetch_pr_states_from_github(numbers_by_repo: dict[str, list[int]], started: float) -> dict[str, dict]:
    """Fetch the given PRs, 50 to a GraphQL query; raises triage.TriageError when GitHub fails.

    Each state records in `fetched` the time the fetch started.
    """
    states: dict[str, dict] = {}
    for repo, numbers in numbers_by_repo.items():
        owner, name = repo.split("/", 1)
        for start in range(0, len(numbers), 50):
            chunk = numbers[start : start + 50]
            fields = " ".join(
                f"p{n}: pullRequest(number: {n}) {{ number state isDraft reviewDecision url baseRefName headRefName"
                " latestOpinionatedReviews(first: 20) { nodes { author { login } state } } }"
                for n in chunk
            )
            query = f"query($owner: String!, $name: String!) {{ repository(owner: $owner, name: $name) {{ {fields} }} }}"
            data = triage._graphql(query, owner=owner, name=name)["repository"]
            for n in chunk:
                pr = data.get(f"p{n}")
                if pr:
                    pr["approval"] = triage.approval_state(pr)[0]
                    del pr["reviewDecision"], pr["latestOpinionatedReviews"]
                    pr["fetched"] = started
                    states[f"{repo}#{n}"] = pr
    return states


def _branch_exists(branch: str) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(WORKSPACE), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        capture_output=True,
    )
    return proc.returncode == 0


FINISHED = {"done"}
IN_PROGRESS = {"review", "approved", "draft", "wip", "closed"}
GROUP_PROGRESS = ("closed", "wip", "draft", "review", "approved")


def _counted_items(project: Project) -> list[Item]:
    """The items a project's progress counts: live items, with each group counted through its parts."""
    return [it for it in project.items if it.state != "cancelled" and not it.parts]


def derive_status(tree: Tree, pr_states: dict[str, dict]) -> None:
    """Fill status, ready, blockers, and sub-project counts on every item."""
    done_memo: dict[str, str] = {}

    def pr_status(item: Item) -> str:
        repo = _repo_of(tree, item.project)
        states = [pr_states.get(f"{repo}#{n}") for n in item.prs]
        known = [s for s in states if s]
        if known and len(known) == len(states) and all(s["state"] == "MERGED" for s in known):
            return "done"
        open_prs = [s for s in known if s["state"] == "OPEN"]
        if open_prs:
            if all(s["isDraft"] for s in open_prs):
                return "draft"
            if all(s["approval"] == "approved" for s in open_prs if not s["isDraft"]):
                return "approved"
            return "review"
        if any(s["state"] == "CLOSED" for s in known):
            return "closed"
        if any(s["state"] == "MERGED" for s in known):
            return "review"  # some PRs merged, the rest not opened yet
        return "todo"

    def status_of(item: Item) -> str:
        if item.qid in done_memo:
            return done_memo[item.qid]
        if item.state in ("cancelled", "done"):
            status = item.state
        elif item.container:
            members = (tree.part_items(item) if item.parts
                       else _counted_items(tree.projects[item.subproject]))
            statuses = [status_of(it) for it in members]
            required = [s for it, s in zip(members, statuses) if not it.optional]
            done = sum(s == "done" for s in statuses)
            item.counts = (done, len(statuses))
            unfinished = [s for s in statuses if s != "done"]
            if item.parts and not members:
                status = "cancelled"  # every part is cancelled
            elif required and all(s == "done" for s in required):
                status = "done"
            elif item.parts and unfinished and "todo" not in unfinished:
                # A group is as far along as its least advanced unfinished part.
                status = min(unfinished, key=GROUP_PROGRESS.index)
            elif any(s != "todo" for s in statuses):
                status = "wip"
            else:
                status = "todo"
        else:
            status = pr_status(item) if item.prs else "todo"
            if status == "todo" and (item.state == "wip" or (item.branch and _branch_exists(item.branch))):
                status = "wip"
        done_memo[item.qid] = status
        item.status = status
        return status

    for project in tree.projects.values():
        for item in project.items:
            status_of(item)
    for project in tree.projects.values():
        for item in project.items:
            deps = [tree.resolve(ref, project) for ref in item.depends_on]
            item.blockers = [dep.qid for dep in deps if dep.status != "done"]
            item.ready = item.status == "todo" and not item.blockers and not item.container
    _derive_stack_bases(tree, pr_states)


def _open_pr_state(tree: Tree, item: Item, pr_states: dict[str, dict]) -> dict | None:
    repo = _repo_of(tree, item.project)
    return next((s for s in (pr_states.get(f"{repo}#{n}") for n in item.prs) if s and s["state"] == "OPEN"), None)


def _derive_stack_bases(tree: Tree, pr_states: dict[str, dict]) -> None:
    """Fill base and stack_warnings on every item with an open PR.

    The base is the branch the PR merges into; when another item's PR has that
    branch as its head, the item is stacked on that item. A stack is a git
    choice and depends_on is a merge-order choice, so the two are compared:
    a PR stacked on an item it does not wait for can move to the default
    branch, and a PR stacked on a merged PR needs a rebase.
    """
    heads: dict[tuple[str | None, str], tuple[Item, dict]] = {}
    for project in tree.projects.values():
        repo = _repo_of(tree, project)
        for item in project.items:
            for n in item.prs:
                state = pr_states.get(f"{repo}#{n}")
                if state and state.get("headRefName"):
                    heads[(repo, state["headRefName"])] = (item, state)

    def waits_for(item: Item) -> set[str]:
        """Every item that must finish before `item`, through groups and sub-projects."""
        seen: set[str] = set()
        stack = tree.leaf_deps(item)
        while stack:
            dep = stack.pop()
            if dep.qid not in seen:
                seen.add(dep.qid)
                stack += tree.leaf_deps(dep)
                if dep.subproject:
                    stack += tree.projects[dep.subproject].items
        return seen

    for project in tree.projects.values():
        repo = _repo_of(tree, project)
        for item in project.items:
            state = _open_pr_state(tree, item, pr_states)
            if not state or not state.get("baseRefName"):
                continue
            base_branch = state["baseRefName"]
            owner, base_state = heads.get((repo, base_branch), (None, None))
            item.base = {"branch": base_branch, "item": owner.qid if owner else None,
                         "label": owner.label if owner else None, "pr": base_state["number"] if base_state else None}
            if owner is None:
                continue
            name = owner.label if owner.project is item.project else f"{owner.project.id}:{owner.label}"
            if base_state["state"] == "MERGED":
                item.stack_warnings.append(f"stacked on {name}, which is merged: rebase onto the default branch")
            elif owner.qid not in waits_for(item):
                item.stack_warnings.append(f"stacked on {name} without depending on it: it can rebase onto the default branch and merge first")


BRANCH_PR_CACHE_PATH = triage.DATA_DIR / "branch_prs.json"
# Held across each read-merge-write of BRANCH_PR_CACHE_PATH, never across a
# GitHub lookup: a page load reads the cache while a slow lookup runs.
_BRANCH_PR_CACHE_LOCK = threading.Lock()


def discover_prs(tree: Tree, *, max_age_s: float = PR_CACHE_TTL_S) -> bool:
    """Record the PR of each item that has a branch but no PR yet; return whether any was recorded.

    The branch comes from the item's `branch` or its session's status file.
    GitHub is asked for a PR whose head is that branch; answers, including
    "none yet", are cached for `max_age_s`. A failed lookup is skipped, so a
    GitHub outage never breaks the page.
    """
    found = _find_branch_prs(tree, max_age_s)
    for project_id, item_id, number in found:
        link_pr(project_id, item_id, number, root=tree.projects[project_id].path.parent)
    return bool(found)


def _find_branch_prs(tree: Tree, max_age_s: float) -> list[tuple[str, str, int]]:
    """(project id, item id, PR number) for each branch item whose PR GitHub knows."""
    branch_items = []  # (project id, item id, cache key, repo, branch)
    for project in tree.projects.values():
        repo = _repo_of(tree, project)
        if not repo:
            continue
        for item in project.items:
            if item.prs or item.container or item.state in ("cancelled", "done"):
                continue
            work = work_status(item) if not item.branch else None
            branch = item.branch or (work or {}).get("branch")
            if branch:
                branch_items.append((project.id, item.id, f"{repo}:{branch}", repo, branch))

    now = time.time()
    with _BRANCH_PR_CACHE_LOCK:
        cache = _read_branch_pr_cache()
    stale = {key: (repo, branch) for _, _, key, repo, branch in branch_items
             if key not in cache or now - cache[key].get("checked", 0) >= max_age_s}
    query = ("query($owner: String!, $name: String!, $head: String!) { repository(owner: $owner, name: $name) {"
             " pullRequests(headRefName: $head, first: 1, orderBy: {field: CREATED_AT, direction: DESC}) { nodes { number } } } }")
    checked = {}
    for key, (repo, branch) in stale.items():
        owner, name = repo.split("/", 1)
        try:
            nodes = triage._graphql(query, owner=owner, name=name, head=branch)["repository"]["pullRequests"]["nodes"]
        except triage.TriageError:
            continue  # a failed lookup stays uncached and is retried on the next call
        checked[key] = {"number": nodes[0]["number"] if nodes else None, "checked": now}
    if checked:
        with _BRANCH_PR_CACHE_LOCK:
            cache = _read_branch_pr_cache()
            # A lookup another call finished later wins.
            cache.update({k: v for k, v in checked.items() if (cache.get(k) or {}).get("checked", 0) <= v["checked"]})
            state_files.write_json(BRANCH_PR_CACHE_PATH, cache)
    found = []
    for project_id, item_id, key, _, _ in branch_items:
        number = (cache.get(key) or {}).get("number")
        if number:
            found.append((project_id, item_id, number))
    return found


def _read_branch_pr_cache() -> dict[str, dict]:
    cache = state_files.read_json(BRANCH_PR_CACHE_PATH, {})
    return cache if isinstance(cache, dict) else {}


def pr_states_fetched_at() -> float | None:
    """When every cached PR state was last fetched from GitHub together, as a Unix time."""
    cache = state_files.read_json(PR_CACHE_PATH, {})
    return cache.get("fetched_at") if isinstance(cache, dict) else None


def refresh_pr_states() -> None:
    """Refetch every project PR state, and look up every branch item's PR, from GitHub.

    A PR found for a branch is only cached here; the next `load_with_status`
    records it in the project file, as it did before this ran in the background.
    """
    tree = load_tree()
    _find_branch_prs(tree, 0)
    fetch_pr_states(tree, max_age_s=0)


def load_with_status(*, max_age_s: float = PR_CACHE_TTL_S) -> Tree:
    tree = load_tree()
    if discover_prs(tree, max_age_s=max_age_s):
        tree = load_tree()
    derive_status(tree, fetch_pr_states(tree, max_age_s=max_age_s))
    return tree


# ---------------------------------------------------------------- rendering

STATUS_TEXT = {
    "done": "Done",
    "approved": "Approved",
    "review": "In review",
    "draft": "Draft",
    "wip": "Local WIP",
    "closed": "Closed",
    "todo": "Not started",
    "cancelled": "Cancelled",
}
STYLE = {  # fillcolor, color, fontcolor; the Work Hub board's --st-* ramp in hex
    "ready": ("#e4d9f4", "#8654cc", "#000000"),
    "wip": ("#d9e0f8", "#5270de", "#000000"),
    "draft": ("#cae7f4", "#0c90cd", "#000000"),
    "review": ("#caedf0", "#0dacbc", "#000000"),
    "approved": ("#cdf1ea", "#1dbfa1", "#000000"),
    "done": ("#d5edd7", "#3fac4a", "#000000"),
    "closed": ("#f6d0d0", "#b03a3a", "#000000"),
    "todo": ("#eeeeee", "#999999", "#555555"),
}
CRITICAL = "#2b5fb4"


def _status_text(item: Item) -> str:
    if item.ready:
        return "Ready"
    if item.container and item.counts:
        return f"{STATUS_TEXT[item.status]} {item.counts[0]}/{item.counts[1]}"
    return STATUS_TEXT[item.status]


def _style_key(status: str) -> str:
    if status == "done":
        return "done"
    if status in STYLE:
        return status
    return "todo"


def _pr_refs(item: Item) -> str:
    """PR numbers not already shown by the label."""
    return ", ".join(f"#{n}" for n in item.prs if f"#{n}" != item.label)


def _dot_str(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _node_id(qid: str) -> str:
    return "n_" + re.sub(r"[^A-Za-z0-9]", "_", qid)


def _critical_path(nodes: list[Item], tree: Tree) -> set[tuple[str, str]]:
    """Edges of the longest depends_on chain among unfinished items, as (from qid, to qid)."""
    unfinished = {it.qid: it for it in nodes if it.status not in ("done", "cancelled") and not it.container}
    preds: dict[str, list[str]] = {
        q: [d.qid for d in tree.leaf_deps(it) if d.qid in unfinished]
        for q, it in unfinished.items()
    }
    best: dict[str, tuple[int, str | None]] = {}

    def length(q: str) -> tuple[int, str | None]:
        if q not in best:
            options = [(length(p)[0] + 1, p) for p in sorted(preds[q])]
            best[q] = max(options, default=(1, None))
        return best[q]

    if not unfinished:
        return set()
    end = max(sorted(unfinished), key=lambda q: length(q)[0])
    if length(end)[0] < 2:
        return set()
    path, q = set(), end
    while best[q][1]:
        path.add((best[q][1], q))
        q = best[q][1]
    return path


def _board_members(tree: Tree, container: Item) -> list[Item]:
    """The items drawn inside a container: a group's parts, or a sub-project's items.

    A group inside a sub-project is not drawn; its parts stand for it.
    """
    if container.parts:
        return tree.part_items(container)
    return [c for c in tree.projects[container.subproject].items if c.state != "cancelled" and not c.parts]


def _stack_text(item: Item) -> str:
    """The open PR's base when it is another item's branch, and the stack warnings."""
    if item.stack_warnings:
        return "; ".join(item.stack_warnings)
    return f"stacked on {item.base['label']}" if item.base and item.base["label"] else ""


def render_dot(tree: Tree, project: Project) -> str:
    own = [it for it in project.items if it.state != "cancelled"]
    clusters: dict[str, list[Item]] = {}
    drawn_cluster_items: dict[str, Item] = {}
    for it in own:
        if it.container:
            clusters[it.qid] = _board_members(tree, it)
            drawn_cluster_items[it.qid] = it
    drawn: dict[str, Item] = {it.qid: it for it in own if not it.container and not it.part_of}
    for members in clusters.values():
        drawn.update({c.qid: c for c in members})
    external: dict[str, Item] = {}

    def endpoint(item: Item, as_source: bool) -> tuple[str, str]:
        """Return (node id, compound attribute) for an edge end at `item`."""
        if item.qid in drawn:
            return _node_id(item.qid), ""
        if item.qid in clusters and clusters[item.qid]:
            members = clusters[item.qid]
            member = members[-1] if as_source else members[0]
            attr = "ltail" if as_source else "lhead"
            return _node_id(member.qid), f'{attr}="cluster_{_node_id(item.qid)}"'
        parts = tree.part_items(item) if item.parts else []
        if parts:
            return endpoint(parts[-1] if as_source else parts[0], as_source)
        external[item.qid] = item
        return _node_id(item.qid), ""

    def node_line(item: Item, indent: str, outside: bool = False) -> str:
        fill, color, font = STYLE["ready" if item.ready else _style_key(item.status)]
        styles = ["rounded", "filled"]
        if item.optional:
            styles.append("dashed")
        if outside:
            styles.append("dotted")
        prefix = f"{item.project.title}: " if outside else ""
        head = f"[{_status_text(item)}] {prefix}{item.label}"
        if _pr_refs(item):
            head += f"  {_pr_refs(item)}"
        label = head + (f"\n{item.title}" if item.title else "")
        if item.optional:
            label += " (optional)"
        extra = ', penwidth=2.2' if item.ready else ""
        return (
            f'{indent}{_node_id(item.qid)} [label="{_dot_str(label)}", style="{",".join(styles)}", '
            f'fillcolor="{fill}", color="{color}", fontcolor="{font}"{extra}];'
        )

    critical = _critical_path(list(drawn.values()), tree)
    edges: list[str] = []
    for item in [it for it in own if not it.part_of] + [c for members in clusters.values() for c in members]:
        for ref in item.depends_on:
            dep = tree.resolve(ref, item.project)
            src, src_attr = endpoint(dep, True)
            dst, dst_attr = endpoint(item, False)
            attrs = [a for a in (src_attr, dst_attr) if a]
            if (dep.qid, item.qid) in critical:
                attrs += ["penwidth=2.2", f'color="{CRITICAL}"']
            edges.append(f"  {src} -> {dst}" + (f" [{', '.join(attrs)}]" if attrs else "") + ";")
        for ref, note in item.after:
            dep = tree.resolve(ref, item.project)
            src, src_attr = endpoint(dep, True)
            dst, dst_attr = endpoint(item, False)
            label = "order" + (f": {note}" if note else "")
            attrs = [a for a in (src_attr, dst_attr) if a] + [f'label="{_dot_str(label)}"', "style=dashed"]
            edges.append(f"  {src} -> {dst} [{', '.join(attrs)}];")

    out = [
        f"digraph {_node_id(project.id)} {{",
        "  rankdir=TB;",
        "  compound=true;",
        '  fontname="PingFang TC";',
        '  node [shape=box, style="rounded,filled", fontname="PingFang TC", fontsize=12];',
        '  edge [fontname="PingFang TC", fontsize=10];',
        "",
    ]
    out += [node_line(it, "  ") for it in own if not it.container and not it.part_of]
    for qid, members in clusters.items():
        holder = drawn_cluster_items[qid]
        title = tree.projects[holder.subproject].title if holder.subproject else holder.label
        out += [
            "",
            f"  subgraph cluster_{_node_id(qid)} {{",
            f'    label="[{_status_text(holder)}] {_dot_str(title)}";',
            '    style="dashed"; color="#999999"; fontcolor="#555555"; fontsize=11;',
        ]
        out += [node_line(c, "    ") for c in members]
        if not members:
            out.append(f'    {_node_id(qid)}_empty [label="(no items)", style="dotted"];')
        out.append("  }")
    if external:
        out.append("")
        out += [node_line(it, "  ", outside=True) for it in external.values()]
    out += [""] + edges
    out += [
        "",
        '  legend [shape=plaintext, style="", label=<',
        '    <table border="0" cellborder="0" cellspacing="2">',
        f'      <tr><td align="left"><font color="{CRITICAL}"><b>━━</b></font> longest remaining dependency chain</td></tr>',
        '      <tr><td align="left">- - → scheduling order only</td></tr>',
        f'      <tr><td align="left" bgcolor="{STYLE["ready"][0]}"> Ready (thick border) </td></tr>',
        *(f'      <tr><td align="left" bgcolor="{STYLE[key][0]}"> {STATUS_TEXT[key]} </td></tr>'
          for key in ("wip", "draft", "review", "approved")),
        f'      <tr><td align="left" bgcolor="{STYLE["done"][0]}"> Done (merged) </td></tr>',
        f'      <tr><td align="left" bgcolor="{STYLE["todo"][0]}"> Not started </td></tr>',
        "    </table>>];",
        "}",
    ]
    return "\n".join(out) + "\n"


def render_table(tree: Tree, project: Project) -> str:
    rows = ["| Item | What | Depends on | Status |", "| --- | --- | --- | --- |"]
    for item in project.items:
        deps = []
        for ref in item.depends_on:
            dep = tree.resolve(ref, project)
            deps.append(dep.label if dep.project is project else f"{dep.project.title}: {dep.label}")
        status = _status_text(item)
        if _pr_refs(item):
            status += f" ({_pr_refs(item)})"
        if _stack_text(item):
            status += f"; {_stack_text(item)}"
        if item.optional:
            status += ", optional"
        if item.note:
            status += f"; {item.note}"
        title = item.title.replace("\n", " ").replace("|", "\\|")
        if item.subproject:
            title = title or tree.projects[item.subproject].title
        if item.parts:
            parts = ", ".join(it.label for it in tree.part_items(item))
            title = f"{title} (split into {parts})" if title else f"Split into {parts}"
        rows.append(f"| {item.label} | {title} | {', '.join(deps) or ('—' if item.parts else 'main')} | {status} |")
    return "\n".join(rows) + "\n"


_DATE = re.compile(r"\(\d{4}-\d{2}-\d{2}\)")


def page_path(project: Project) -> Path:
    return project.path.with_name(f"{project.id}.md")


def _link(target: Path, base: Path, text: str) -> str:
    return f"[{text}]({os.path.relpath(target, base.parent).replace(' ', '%20')})"


def render_page(tree: Tree, project: Project) -> str:
    """The generated management page of one project."""
    page = page_path(project)
    live = _counted_items(project)
    lines = [f"# {project.title}", ""]
    lines.append(
        f"_Generated by `projects.py sync` from `{project.path.name}` ({date.today().isoformat()}). Edit the YAML, not this page._"
    )
    lines.append("")
    lines.append(f"- **Progress:** {sum(it.status == 'done' for it in live)}/{len(live)} done")
    if project.doc:
        lines.append(f"- **Design doc:** {_link(project.doc, page, project.doc.name)}")
    if project.parent and project.parent in tree.projects:
        parent = tree.projects[project.parent]
        lines.append(f"- **Parent:** {_link(page_path(parent), page, parent.title)}")
    children = tree.children(project)
    if children:
        lines.append("- **Sub-projects:** " + ", ".join(_link(page_path(c), page, c.title) for c in children))
    if project.worktree:
        lines.append(f"- **Worktree:** `{project.worktree}`")
    lines += ["", "## Progress", "", "```dot", render_dot(tree, project).rstrip("\n"), "```", "", "## Items", ""]
    lines.append(render_table(tree, project).rstrip("\n"))
    return "\n".join(lines) + "\n"


def sync_page(tree: Tree, project: Project) -> tuple[str, str]:
    """Return (old text, new text) of the project's page; a date-only change keeps the old text."""
    page = page_path(project)
    old = page.read_text() if page.exists() else ""
    new = render_page(tree, project)
    if _DATE.sub("", old) == _DATE.sub("", new):
        new = old
    return old, new


def write_pages(tree: Tree) -> list[Path]:
    """Regenerate every project's page; write only the pages whose content changed."""
    changed = []
    for project in tree.projects.values():
        old, new = sync_page(tree, project)
        if old != new:
            page_path(project).write_text(new)
            changed.append(page_path(project))
    return changed


# ---------------------------------------------------------------- preparing an item

PREPARE_TIMEOUT_S = 1200
# Writing a brief is reading and summarizing, so it runs on a fast model.
PREPARE_MODEL = os.environ.get("PROJECT_PREPARE_MODEL", "claude-sonnet-5-5")
WORKTREES_DIR = Path(os.environ.get("PROJECT_WORKTREES_DIR", settings.WORKTREES_DIR)).expanduser()


def prepare_command(tree: Tree, project: Project, item: Item) -> tuple[list[str], Path]:
    """The non-interactive `claude -p` run that prepares an item: worktree, branch, and brief.

    The run may read anything, write only under the briefs directory, and run
    only the git and project-tool commands that set up a worktree. It cannot
    commit, push, or edit code. The caller sets PROJECTS_ROOT in its
    environment: a permission rule does not match a command that starts with
    an environment assignment.
    """
    root = project.path.parent
    brief = brief_path(project, item)
    tool = Path(__file__).resolve()
    prompt = "\n".join([
        f"/project-manager {project.id} start {item.id}",
        "",
        "This is a non-interactive run started from the Projects page: nobody will answer questions.",
        f"Projects root: {root}. Project tool: python3 {tool} (PROJECTS_ROOT is already set; do not prefix it).",
        f"Worktrees directory: {WORKTREES_DIR}. Run git from the repository workspace, without -C.",
        f"Repository workspace: {WORKSPACE}."
        + (f" Project worktree: {project.worktree_path}." if project.worktree_path else ""),
        f"Write the brief to {brief}. End with that path, or with what stopped you.",
    ])
    allowed = [
        "Read", "Glob", "Grep",
        # A permission path that starts with "//" is absolute; "/" would be relative to the workspace.
        f"Write(/{brief.parent}/**)", f"Edit(/{brief.parent}/**)",
        "Bash(git worktree add:*)", "Bash(git worktree list:*)", "Bash(git fetch:*)",
        "Bash(git log:*)", "Bash(git status:*)", "Bash(git rev-parse:*)", "Bash(git show-ref:*)",
        "Bash(git branch --list:*)", "Bash(git diff --stat:*)", "Bash(gh pr view:*)",
        f"Bash(python3 {tool} status:*)", f"Bash(python3 {tool} check:*)",
        "Bash(ls:*)",
    ]
    brief.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "claude", "-p", prompt,
        "--model", PREPARE_MODEL,
        "--permission-mode", "dontAsk",
        "--allowedTools", ",".join(allowed),
        "--add-dir", str(root.parent),
        *(["--add-dir", str(project.worktree_path)] if project.worktree_path and project.worktree_path.exists() else []),
        "--output-format", "text",
    ]
    return cmd, brief


# ---------------------------------------------------------------- adding projects


def load_suggestions(root: Path = PROJECTS_ROOT) -> list[dict]:
    """Draft projects under `suggested/` that the user may add; they are not part of the tree."""
    out = []
    for path in sorted((root / SUGGESTED_DIR).glob(f"*{PROJECT_SUFFIX}")):
        try:
            project = _load_project(path)
        except ProjectError as exc:
            out.append({"id": path.name[: -len(PROJECT_SUFFIX)], "title": path.name, "error": str(exc)})
            continue
        out.append({
            "id": project.id,
            "title": project.title,
            "reason": project.reason,
            "doc": str(project.doc) if project.doc else None,
            "parent": project.parent,
            "items": len(project.items),
        })
    return out


def _yaml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _add_subproject_item(parent_path: Path, child_id: str, label: str) -> None:
    text = parent_path.read_text().rstrip("\n")
    entry = f"  - id: {_yaml_str(child_id)}\n    label: {_yaml_str(label)}\n    project: {_yaml_str(child_id)}"
    if re.search(r"^items:\s*(\[\s*\])?\s*$", text, re.M):
        text = re.sub(r"^items:\s*(\[\s*\])?\s*$", "items:", text, count=1, flags=re.M) + "\n" + entry
    else:
        text += "\n\nitems:\n" + entry
    parent_path.write_text(text + "\n")


def _commit_project(root: Path, new_path: Path, write_new, parent_id: str | None, label: str, child_id: str) -> Tree:
    """Write a new project and its parent item; restore both files when the tree fails to check."""
    tree = load_tree(root)
    if child_id in tree.projects:
        raise ProjectError(f"project id '{child_id}' already exists")
    parent = tree.projects.get(parent_id) if parent_id else None
    if parent_id and parent is None:
        raise ProjectError(f"unknown parent '{parent_id}'")
    if parent and parent.item(child_id):
        raise ProjectError(f"parent '{parent_id}' already has an item '{child_id}'")
    parent_before = parent.path.read_text() if parent else None
    try:
        write_new()
        if parent:
            _add_subproject_item(parent.path, child_id, label)
        return load_tree(root)
    except Exception:
        if new_path.exists():
            new_path.unlink()
        if parent:
            parent.path.write_text(parent_before)
        raise


def link_pr(project_id: str, item_id: str, number: int, root: Path = PROJECTS_ROOT) -> Path:
    """Record an item's PR once it is open, and end the PR session's status file.

    From then on the page follows the PR on GitHub. The project file is
    restored when the edited tree fails to check.
    """
    tree = load_tree(root)
    project = tree.projects.get(project_id)
    item = project.item(item_id) if project else None
    if item is None or item.subproject:
        raise ProjectError(f"unknown item {project_id}:{item_id}")
    if item.parts:
        raise ProjectError(f"{project_id}:{item_id} is a group; record the PR on its part, one of {item.parts}")
    if number in item.prs:
        work_status_path(project, item).unlink(missing_ok=True)
        return project.path
    if item.prs:
        states = fetch_pr_states(tree, max_age_s=0)
        repo = _repo_of(tree, project)
        live = [n for n in item.prs if (states.get(f"{repo}#{n}") or {}).get("state") in ("OPEN", "MERGED")]
        if live:
            raise ProjectError(
                f"{project_id}:{item_id} already has {', '.join(f'#{n}' for n in live)}; an item carries one PR. "
                f"If the PR was split, run: projects.py split {project_id} {item_id} <part id>=<PR> ... (in merge order)")
    before = project.path.read_text()
    lines = before.split("\n")
    start, end = _item_line_range(lines, item_id, project.path)
    prs_line = next((i for i in range(start + 1, end) if lines[i].startswith("    prs:")), None)
    numbers = item.prs + [number]
    entry = f"    prs: [{', '.join(str(n) for n in numbers)}]"
    if prs_line is None:
        after = next((i for i in range(start + 1, end) if lines[i].startswith("    label:")), start)
        lines.insert(after + 1, entry)
    else:
        lines[prs_line] = entry
    try:
        project.path.write_text("\n".join(lines))
        load_tree(root)
    except Exception:
        project.path.write_text(before)
        raise
    work_status_path(project, item).unlink(missing_ok=True)
    return project.path


def _item_line_range(lines: list[str], item_id: str, path: Path) -> tuple[int, int]:
    """The lines of one entry under the top-level `items:` key: its `- id:` line and the end of its block."""
    top = [i for i, line in enumerate(lines) if line[:1] not in ("", " ", "#")]
    items_at = next((i for i in top if _strip_comment(lines[i]) == "items:"), None)
    if items_at is None:
        raise ProjectError(f"{path}: no items: list")
    items_end = next((i for i in top if i > items_at), len(lines))
    for i in range(items_at + 1, items_end):
        content = _strip_comment(lines[i])
        if content.startswith("  - id:") and _scalar(content[len("  - id:"):], str(path)) == item_id:
            end = next((j for j in range(i + 1, items_end) if not lines[j].startswith("    ")), items_end)
            return i, end
    raise ProjectError(f"{path}: cannot find the line '  - id: {item_id}' under items:")


def _flow_ref(ref: str) -> str:
    """A reference as written in a [..] list: plain when it reads back as the same string."""
    return ref if _PLAIN_REF.fullmatch(ref) and _scalar(ref, "") == ref else json.dumps(ref)


_PLAIN_REF = re.compile(r"[A-Za-z0-9][\w-]*")


def block_item(project_id: str, item_id: str, refs: list[str], root: Path = PROJECTS_ROOT) -> Path:
    """Make an item wait for other items: add them to its depends_on, and pause its PR session.

    When the item's PR session has a status file, the file becomes `blocked`
    with its questions cleared, so the page stops asking the user and asks
    again only when every blocker is done. Both files change together: the
    project file is restored when the edited tree fails to check or the
    status file cannot be written. The PR session must not be writing its
    status file meanwhile: nothing locks it.
    """
    tree = load_tree(root)
    project = tree.projects.get(project_id)
    item = project.item(item_id) if project else None
    if item is None or item.subproject:
        raise ProjectError(f"unknown item {project_id}:{item_id}")
    if item.parts:
        raise ProjectError(f"{project_id}:{item_id} is a group; block the parts that wait: {item.parts}")
    if item.state in ("cancelled", "done"):
        raise ProjectError(f"{project_id}:{item_id} is {item.state}")
    if not refs:
        raise ProjectError("name at least one item to wait for")
    known = {tree.resolve(r, project).qid for r in item.depends_on}
    new_refs = []
    for ref in refs:
        qid = tree.resolve(ref, project).qid
        if qid not in known:
            known.add(qid)
            new_refs.append(ref)
    before = project.path.read_text()
    if new_refs:
        lines = before.split("\n")
        start, end = _item_line_range(lines, item_id, project.path)
        deps_line = next((i for i in range(start + 1, end) if lines[i].startswith("    depends_on:")), None)
        entry = f"    depends_on: [{', '.join(_flow_ref(r) for r in item.depends_on + new_refs)}]"
        if deps_line is None:
            lines.insert(start + 1, entry)
        else:
            content = _strip_comment(lines[deps_line])
            if not content.split(":", 1)[1].strip().startswith("["):
                raise ProjectError(f"{project.path}: write {item_id}'s depends_on as a [..] list first")
            lines[deps_line] = entry + lines[deps_line][len(content):]
        state_files.write_text(project.path, "\n".join(lines))
    status_path = work_status_path(project, item)
    status_before = None
    try:
        load_tree(root)
        if status_path.exists():
            status_before = status_path.read_text()
            data = json.loads(status_before)
            paused_at = str(data.get("step") or "")
            if data.get("state") == "blocked":
                paused_at = paused_at.split(". Paused at: ", 1)[1] if ". Paused at: " in paused_at else ""
            step = f"Waiting for {', '.join(refs)}" + (f". Paused at: {paused_at}" if paused_at else "")
            data.update(state="blocked", questions=[], step=step,
                        updated=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
            state_files.write_json(status_path, data, indent=2, ensure_ascii=False)
    except Exception:
        state_files.write_text(project.path, before)
        if status_before is not None:
            state_files.write_text(status_path, status_before)
        raise
    return project.path


_PART_ID = re.compile(r"[A-Za-z0-9][\w.-]*")
_PR_TAGS = re.compile(r"^(\[[^\]]*\]\s*)+")


def _pr_heads(repo: str, numbers: list[int]) -> dict[int, dict]:
    """{number: {title, headRefName}} from GitHub; empty when GitHub cannot be reached."""
    owner, name = repo.split("/", 1)
    fields = " ".join(f"p{n}: pullRequest(number: {n}) {{ title headRefName }}" for n in numbers)
    query = f"query($owner: String!, $name: String!) {{ repository(owner: $owner, name: $name) {{ {fields} }} }}"
    try:
        data = triage._graphql(query, owner=owner, name=name)["repository"]
    except triage.TriageError:
        return {}
    return {n: data[f"p{n}"] for n in numbers if data.get(f"p{n}")}


def split_item(project_id: str, item_id: str, parts: list[tuple[str, int]], root: Path = PROJECTS_ROOT) -> Path:
    """Turn a PR item into a group whose parts each carry one of the PRs it was split into.

    `parts` lists (part id, PR number) in merge order: the first part takes the
    item's depends_on and after, and each later part depends on the one before
    it. Edit a part's depends_on afterwards when it can merge earlier. Every PR
    the item already names must go to a part, so no PR drops off the page. The
    item keeps its id, label, title, note, brief, and session; references to
    it now wait for all of its parts. Each part's title and branch come from
    its PR on GitHub when GitHub answers. The project file is restored when
    the edited tree fails to check.
    """
    tree = load_tree(root)
    project = tree.projects.get(project_id)
    item = project.item(item_id) if project else None
    if item is None:
        raise ProjectError(f"unknown item {project_id}:{item_id}")
    if item.container or item.part_of:
        raise ProjectError(f"{project_id}:{item_id} is a {'part' if item.part_of else 'group or sub-project'}; only a PR item can be split")
    if item.state in ("cancelled", "done"):
        raise ProjectError(f"{project_id}:{item_id} is {item.state}")
    if len(parts) < 2:
        raise ProjectError("a split needs at least two parts")
    ids = [pid for pid, _ in parts]
    numbers = [n for _, n in parts]
    if len(set(ids)) != len(ids) or len(set(numbers)) != len(numbers):
        raise ProjectError("each part needs its own id and its own PR")
    bad = [pid for pid in ids if not _PART_ID.fullmatch(pid)]
    if bad:
        raise ProjectError(f"part ids {bad} must be letters, digits, '.', '_', or '-'")
    taken = [pid for pid in ids if project.item(pid)]
    if taken:
        raise ProjectError(f"{project.path}: item ids {taken} already exist")
    owners = {n: other for other in project.items if other is not item for n in other.prs}
    claimed = [f"#{n} ({owners[n].label})" for n in numbers if n in owners]
    if claimed:
        raise ProjectError(f"{', '.join(claimed)} already belong to other items")
    unassigned = [n for n in item.prs if n not in numbers]
    if unassigned:
        raise ProjectError(f"{project_id}:{item_id} also names {', '.join(f'#{n}' for n in unassigned)}; give each to a part")
    repo = _repo_of(tree, project)
    heads = _pr_heads(repo, numbers) if repo else {}

    before = project.path.read_text()
    lines = before.split("\n")
    start, end = _item_line_range(lines, item_id, project.path)
    key_of = lambda line: line.strip().split(":", 1)[0]
    body = lines[start + 1 : end]
    kept = GROUP_KEYS - {"id", "parts"}
    group = [lines[start]] + [l for l in body if l.strip().startswith("#") or key_of(l) in kept]
    group.append(f"    parts: [{', '.join(_yaml_str(pid) for pid in ids)}]")
    inherited = [l for l in body if key_of(l) in ("depends_on", "after")]
    stem = item.label[: -len(item_id)] if item.label.endswith(item_id) else f"{item.label} "
    new = []
    for i, (pid, number) in enumerate(parts):
        pr = heads.get(number, {})
        new.append(f"  - id: {_yaml_str(pid)}")
        new.append(f"    label: {_yaml_str(stem + pid)}")
        title = _PR_TAGS.sub("", pr.get("title") or "").strip()
        if title:
            new.append(f"    title: {_yaml_str(title)}")
        new.append(f"    prs: [{number}]")
        if pr.get("headRefName"):
            new.append(f"    branch: {pr['headRefName']}")
        new += inherited if i == 0 else [f"    depends_on: [{_yaml_str(ids[i - 1])}]"]
    lines[start:end] = group + new
    try:
        state_files.write_text(project.path, "\n".join(lines))
        load_tree(root)
    except Exception:
        state_files.write_text(project.path, before)
        raise
    return project.path


def create_project(project_id: str, title: str, doc: str | None, parent: str | None, root: Path = PROJECTS_ROOT,
                   *, repo: str | None = None, issues: list[int] | None = None) -> Path:
    """Write an empty project, and a sub-project item in its parent when it has one.

    `issues` links the project to those issues of `repo`; `repo` is written
    only when the parent chain does not already give it.
    """
    if not PROJECT_ID.fullmatch(project_id or ""):
        raise ProjectError("id must be lowercase letters, digits, and '-'")
    issues = _issue_numbers(issues or None, "issues")
    if issues and not repo:
        raise ProjectError("linking issues needs their repository")
    if repo and not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise ProjectError(f"bad repository {repo!r}; expected owner/name")
    path = root / f"{project_id}{PROJECT_SUFFIX}"
    if path.exists():
        raise ProjectError(f"{path} already exists")
    doc_line = "doc: null"
    if doc:
        doc_path = Path(doc).expanduser()
        if not doc_path.is_absolute():
            doc_path = (root.parent / "docs" / doc_path).resolve()
        if not doc_path.exists():
            raise ProjectError(f"design doc {doc_path} does not exist")
        doc_line = f"doc: {_yaml_str(os.path.relpath(doc_path, root))}"
    if repo and parent:
        tree = load_tree(root)
        if parent in tree.projects and _repo_of(tree, tree.projects[parent]) == repo:
            repo = None
    body = "\n".join([
        f"id: {project_id}",
        f"title: {_yaml_str(title or project_id)}",
        doc_line,
        f"parent: {parent or 'null'}",
        *([f"repo: {repo}"] if repo else []),
        *([f"issues: [{', '.join(map(str, issues))}]"] if issues else []),
        "items: []",
        "",
    ])
    _commit_project(root, path, lambda: path.write_text(body), parent, title or project_id, project_id)
    return path


def adopt_suggestion(project_id: str, root: Path = PROJECTS_ROOT) -> Path:
    source = root / SUGGESTED_DIR / f"{project_id}{PROJECT_SUFFIX}"
    if not source.exists():
        raise ProjectError(f"no suggestion '{project_id}'")
    project = _load_project(source)
    target = root / source.name
    text = source.read_text()
    if project.doc:
        # Keep `doc` pointing at the same file from the new location.
        text = re.sub(r"^doc:.*$", f"doc: {_yaml_str(os.path.relpath(project.doc, root))}", text, count=1, flags=re.M)
    _commit_project(root, target, lambda: target.write_text(text), project.parent, project.title, project.id)
    source.unlink()
    return target


# ---------------------------------------------------------------- API and CLI


def item_json(item: Item) -> dict:
    return {
        "id": item.id,
        "qid": item.qid,
        "label": item.label,
        "title": item.title,
        "prs": item.prs,
        "branch": item.branch,
        "status": item.status,
        "status_text": _status_text(item),
        "ready": item.ready,
        "blockers": item.blockers,
        "optional": item.optional,
        "note": item.note,
        "subproject": item.subproject,
        "parts": item.parts,
        "part_of": item.part_of,
        "base": item.base,
        "stack_warnings": item.stack_warnings,
        "counts": item.counts,
        "work": work_status(item),
    }


def graph_json(tree: Tree, project: Project) -> dict:
    """Nodes and edges of one project's board: its items, with containers expanded one level.

    A sub-project item is replaced by its own items, and a group by its parts;
    an edge to a container goes to the members that depend on nothing inside
    it, and an edge from it leaves from the members nothing inside it depends
    on. Items of other projects that a drawn item names are added as external
    nodes. A group's last part carries the group's brief and PR session until
    it has a brief of its own, since the session that split the PR goes on
    from there.
    """
    own = [it for it in project.items if it.state != "cancelled"]
    nodes: dict[str, tuple[Item, str | None]] = {}
    expanded: dict[str, list[Item]] = {}
    for it in own:
        if it.container:
            members = _board_members(tree, it)
            expanded[it.qid] = members
            title = tree.projects[it.subproject].title if it.subproject else it.label
            for c in members:
                nodes[c.qid] = (c, title)
        elif not it.part_of:
            nodes[it.qid] = (it, None)
    external: dict[str, Item] = {}

    def ends(item: Item, as_source: bool) -> list[str]:
        if item.qid in nodes:
            return [item.qid]
        members = expanded.get(item.qid) or (tree.part_items(item) if item.parts else None)
        if members:
            inside = {m.qid for m in members}
            deps = {m.qid: {d.qid for d in tree.leaf_deps(m)} & inside for m in members}
            if as_source:
                needed = set().union(*deps.values())
                picked = [m for m in members if m.qid not in needed] or [members[-1]]
            else:
                picked = [m for m in members if not deps[m.qid]] or [members[0]]
            return [q for m in picked for q in ends(m, as_source)]
        external[item.qid] = item
        return [item.qid]

    holders = [it for it in own if not it.container and not it.part_of] + [c for ms in expanded.values() for c in ms]
    holders += [it for it in own if it.subproject and not expanded.get(it.qid)]
    critical = _critical_path([n for n, _ in nodes.values()], tree)
    edges: dict[tuple[str, str], dict] = {}
    for item in holders + [it for it in own if it.subproject]:
        targets = ends(item, as_source=False)
        for ref in item.depends_on:
            for src in ends(tree.resolve(ref, item.project), as_source=True):
                for dst in targets:
                    if src != dst:
                        edges.setdefault((src, dst), {"from": src, "to": dst, "kind": "depends", "critical": (src, dst) in critical})
        for ref, note in item.after:
            for src in ends(tree.resolve(ref, item.project), as_source=True):
                for dst in targets:
                    if src != dst and (src, dst) not in edges:
                        edges[(src, dst)] = {"from": src, "to": dst, "kind": "after", "label": note, "critical": False}

    carriers: dict[str, Item] = {}
    groups = {it.project.item(it.part_of).qid: it.project.item(it.part_of) for it, _ in nodes.values() if it.part_of}
    for it in groups.values():
        members = tree.part_items(it)
        if members and brief_path(it.project, it).exists():
            needed = {d.qid for m in members for d in tree.leaf_deps(m)}
            sinks = [m for m in members if m.qid not in needed] or members
            carriers[sinks[-1].qid] = it

    def node_json(item: Item, group: str | None, outside: bool) -> dict:
        data = item_json(item)
        brief = brief_path(item.project, item)
        data.update(
            project_id=item.project.id,
            project_title=item.project.title,
            group=group,
            external=outside,
            brief=str(brief),
            brief_exists=brief.exists(),
        )
        holder = carriers.get(item.qid)
        if holder and not brief.exists():
            data.update(
                session_item={"id": holder.id, "label": holder.label, "title": holder.title},
                brief=str(brief_path(holder.project, holder)),
                brief_exists=True,
                work=data["work"] or work_status(holder),
            )
        return data

    out = [node_json(it, group, False) for it, group in nodes.values()]
    out += [node_json(it, None, True) for it in external.values()]
    return {
        "nodes": out,
        "edges": list(edges.values()),
        "cancelled": [{"label": it.label, "note": it.note} for it in project.items if it.state == "cancelled"],
    }


# ---------------------------------------------------------------- design progress


def _run_step(files: set[str]) -> str:
    """Where a cross-agent review run is, from the files its steps leave behind."""
    if any(f.startswith("final-") for f in files):
        return "Final read"
    if "gate.md" in files:
        return "Principle gate"
    rounds = [int(m.group(1)) for f in files if (m := re.match(r"round-(\d+)-", f))]
    if rounds:
        return f"Exchange round {max(rounds)}"
    if any(f.startswith("review-") for f in files):
        return "Independent review"
    return "Starting"


def _runs(kind: str, prefix: str) -> list[dict]:
    """Run directories of a review skill whose name starts with `prefix`, newest first."""
    runs = []
    now = time.time()
    for scratch in glob.glob(REVIEW_RUNS_GLOB):
        for run in glob.glob(os.path.join(scratch, kind, f"{prefix}*")):
            # A run tree that holds no file is skipped: tmp cleanup empties old runs and
            # leaves their directories, and its own pass bumps their mtimes.
            if not os.path.isdir(run) or not any(names for _, _, names in os.walk(run)):
                continue
            files = os.listdir(run)
            newest = max((os.path.getmtime(os.path.join(run, f)) for f in files), default=os.path.getmtime(run))
            report = os.path.join(run, "report.md") if kind == "cross-agent-design-doc" else os.path.join(run, "final.md")
            finished = os.path.exists(report)
            if finished:
                state = "finished" if now - os.path.getmtime(report) < RUN_FINISHED_RECENT_S else "old"
            else:
                state = "stalled" if now - newest > RUN_STALL_S else "running"
            runs.append({
                "path": run,
                "state": state,
                "step": "Done" if finished else _run_step(set(files)),
                "updated": newest,
                "report": report if finished else None,
            })
    return sorted(runs, key=lambda r: -r["updated"])


def design_runs(project: Project) -> list[dict]:
    """The newest design review run of each review slug, unless it finished long ago.

    An older unfinished run is one a newer run replaced, so only the newest run
    of a slug says whether a review is running, stalled, or just finished.
    """
    runs = []
    for slug in project.reviews:
        found = _runs("cross-agent-design-doc", f"{slug}-")
        if found and found[0]["state"] != "old":
            runs.append(found[0])
    return sorted(runs, key=lambda r: -r["updated"])


def pr_review_runs(numbers: list[int]) -> dict[int, dict]:
    """The newest unfinished cross-agent review run of each PR."""
    out = {}
    for n in numbers:
        live = [r for r in _runs("cross-agent-review", f"pr{n}-") if r["state"] in ("running", "stalled")]
        if live:
            out[n] = live[0]
    return out


def _archives(project: Project) -> list[Path]:
    found = []
    for slug in project.reviews:
        base = REVIEWS_ROOT / slug
        if base.is_dir():
            found += [p for p in base.iterdir() if p.is_dir() and ARCHIVE_NAME.fullmatch(p.name)]
    return sorted(found, key=lambda p: p.name)


def decision_ready(project: Project, d: Decision) -> bool:
    return d.status in ("open", "reopened") and all(project.decision(r).status == "decided" for r in d.depends_on)


def decision_warnings(project: Project) -> dict[str, list[str]]:
    """Top-down violations in the decision tree, keyed by decision id ("" for the project).

    A decision builds on its parents, so it is decided after them, sits on their
    level or below, and is revalidated when one of its ancestors is reopened.
    """
    live = [d for d in project.decisions if d.status != "superseded"]
    out: dict[str, list[str]] = {}

    def add(key: str, text: str) -> None:
        out.setdefault(key, []).append(text)

    def ancestors(d: Decision) -> list[Decision]:
        seen: dict[str, Decision] = {}
        stack = list(d.depends_on)
        while stack:
            parent = project.decision(stack.pop())
            if parent.id not in seen:
                seen[parent.id] = parent
                stack += parent.depends_on
        return list(seen.values())

    if live and not project.invariants:
        add("", "the project has decisions but no invariants")
    if project.design_frozen:
        current = next((step for step in DESIGN_STEPS if step not in project.design_frozen), None)
        if current:
            later = [step for step in DESIGN_STEPS[DESIGN_STEPS.index(current) + 1:] if step in project.design_frozen]
            if later:
                add("", f"{', '.join(later)} frozen after the unfrozen step {current}; unfreeze every step after a reopened one")
        for d in live:
            if current and d.level and DESIGN_STEPS.index(d.level) > DESIGN_STEPS.index(current):
                add(d.id, f"at {d.level}, but the current step {current} is not frozen yet; note it as a later question instead")
    for d in live:
        if d.level in project.design_frozen and d.status in ("open", "proposed", "reopened"):
            add(d.id, f"{d.status} in the frozen step {d.level}; remove {d.level} from design_frozen to rework it")
    for d in live:
        if not d.short_question:
            add(d.id, "no short_question")
        if d.status == "decided" and d.choice and not d.short_choice:
            add(d.id, "no short_choice")
        for key in ("short_question", "short_choice"):
            if len(getattr(d, key)) > SHORT_TEXT_MAX:
                add(d.id, f"{key} has {len(getattr(d, key))} characters; keep it within {SHORT_TEXT_MAX}")
            vague = SHORT_TEXT_VAGUE.search(getattr(d, key))
            if vague:
                add(d.id, f"{key} uses '{vague.group(0)}'; name the subject instead of Yes, No, or a pronoun")
            doc_label = SHORT_TEXT_DOC_LABEL.search(getattr(d, key))
            if doc_label:
                add(d.id, f"{key} uses the design-doc label '{doc_label.group(0)}'; write what it stands for")
        if d.status == "decided" and not d.date:
            add(d.id, "decided without a date")
        if d.level is None:
            add(d.id, "no level")
        if not d.depends_on and not d.serves and project.invariants:
            add(d.id, "a root decision that serves no invariant")
        for parent in (project.decision(r) for r in d.depends_on):
            if d.status == "decided" and parent.status == "decided" and d.date and parent.date and d.date < parent.date:
                add(d.id, f"decided {d.date}, before its parent {parent.id} ({parent.date}); revalidate it and update the date")
            if d.level and parent.level and DECISION_LEVELS.index(d.level) < DECISION_LEVELS.index(parent.level):
                add(d.id, f"level {d.level} builds on {parent.id} at the lower level {parent.level}")
        if d.status == "decided":
            unsettled = [a.id for a in ancestors(d) if a.status in ("open", "proposed", "reopened")]
            if unsettled:
                add(d.id, f"decided while ancestor {', '.join(sorted(unsettled))} is not; revalidate it")
    return out


def is_top_down(project: Project) -> bool:
    """A project designed with the top-down steps, which it records by freezing them."""
    return bool(project.design_frozen)


def review_detail(archives: list[Path]) -> str:
    """The archived doc reviews of every level; the archive does not record which one was final."""
    if not archives:
        return "No archived review yet"
    last = archives[-1].name
    return f"{len(archives)} doc reviews (all levels), last {last[:4]}-{last[4:6]}-{last[6:8]}"


def design_steps(project: Project, archives: list[Path]) -> list[dict]:
    """State of each top-down step: done when frozen; the first step not frozen is current."""
    out, current = [], None
    for step in DESIGN_STEPS:
        if step in project.design_frozen:
            state = "done"
        elif current is None:
            state = current = "current"
        else:
            state = "todo"
        if step == "frame":
            detail = f"{len(project.invariants)} invariants"
        elif step == "split":
            detail = f"{len([it for it in project.items if it.state != 'cancelled'])} PRs"
        elif step == "review":
            detail = review_detail(archives)
        else:
            decisions = [d for d in project.decisions if d.level == step and d.status != "superseded"]
            unsettled = sum(d.status != "decided" for d in decisions)
            detail = f"{len(decisions)} decisions" + (f", {unsettled} not decided" if unsettled else "")
        out.append({"step": step, "name": DESIGN_STEP_TITLES[step], "state": state, "detail": detail})
    return out


def course_json(course: Course) -> dict:
    def existing(name: str) -> str | None:
        path = course.dir / name
        return str(path) if path.exists() else None

    chapters = sorted(course.dir.glob(f"{course.slug}_material_ch*.md"))
    return {
        "slug": course.slug,
        "dir": str(course.dir),
        "session": existing(f"{course.slug}_session.md"),
        "chapters": [{"name": p.stem[len(f"{course.slug}_material_"):], "path": str(p)} for p in chapters],
    }


def design_json(tree: Tree, project: Project) -> dict:
    archives = _archives(project)
    live = [d for d in project.decisions if d.status != "superseded"]
    pending = [d for d in live if d.status in ("open", "proposed", "reopened")]
    warnings = decision_warnings(project)
    # A top-down project shows its design progress in `steps`, so it has no stages.
    stages = [] if is_top_down(project) else [
        ("Draft", bool(project.doc), project.doc.name if project.doc else "No design doc linked"),
        ("Reviewed", bool(archives), review_detail(archives)),
        ("Decided", bool(live) and not pending,
         f"{len(pending)} open" if pending else (f"{len(live)} decided" if live else "No decisions recorded")),
    ]
    out, current = [], False
    for name, ok, detail in stages:
        state = "done" if ok else ("todo" if current else "current")
        current = current or not ok
        out.append({"name": name, "state": state, "detail": detail})
    nodes = [{
        "qid": f"{project.id}:{d.id}",
        "id": d.id,
        "label": d.id,
        "question": d.question,
        "short_question": d.short_question,
        "status": d.status,
        "ready": decision_ready(project, d),
        "choice": d.choice,
        "short_choice": d.short_choice,
        "date": d.date,
        "note": d.note,
        "level": d.level,
        "band": DECISION_LEVELS.index(d.level) if d.level else None,
        "serves": d.serves,
        "learn": [str(p) for p in d.learn],
        "warnings": warnings.get(d.id, []),
        "group": (f"{DECISION_LEVELS.index(d.level) + 1}. {d.level}" if d.level else None),
    } for d in project.decisions]
    edges = [{"from": f"{project.id}:{r}", "to": f"{project.id}:{d.id}", "kind": "depends", "critical": False}
             for d in project.decisions for r in d.depends_on]
    return {
        "stages": out,
        "nodes": nodes,
        "edges": edges,
        "runs": design_runs(project),
        "archives": [str(a) for a in archives[-5:]],
        "proposed": [d.id for d in project.decisions if d.status == "proposed"],
        "invariants": [{"id": i.id, "text": i.text} for i in project.invariants],
        "warnings": warnings.get("", []),
        "steps": design_steps(project, archives),
        "courses": [course_json(c) for c in project.courses],
    }


def brief_path(project: Project, item: Item) -> Path:
    """Where the manager writes the brief that a PR session starts from."""
    return project.path.parent / "briefs" / project.id / f"{item.id}.md"


WORK_STATES = ("implementing", "reviewing", "needs_you", "blocked", "submitting")


def item_session_state(session: dict | None, work: dict | None) -> str | None:
    """The state of an item's PR session, from its process and transcript and its status file.

    A session whose process is gone counts as interrupted while its status
    file still says it is implementing or reviewing, even when its last turn
    ended: it was waiting for a background job when it stopped.
    """
    if not session:
        return None
    state = session["state"]
    if state == "closed" and work and work["state"] in ("implementing", "reviewing", "submitting"):
        return "interrupted"
    return state


def work_status_path(project: Project, item: Item) -> Path:
    """The status file a PR session keeps while it implements and reviews the item."""
    return project.path.parent / "briefs" / project.id / f"{item.id}.status.json"


def work_status(item: Item) -> dict | None:
    """The PR session's status of an unfinished item, or None when it has none.

    A malformed file is reported as state "invalid" rather than raised, so one
    session's bad write does not break the page.
    """
    path = work_status_path(item.project, item)
    if item.status == "done" or not path.exists():
        return None
    updated = path.stat().st_mtime
    try:
        data = json.loads(path.read_text())
        state = data.get("state")
        if state not in WORK_STATES:
            raise ValueError(f"state must be one of {list(WORK_STATES)}")
        questions = [str(q) for q in data.get("questions") or []]
    except (OSError, ValueError, AttributeError) as exc:
        return {"state": "invalid", "error": str(exc), "path": str(path), "updated": updated,
                "step": "", "questions": [], "report": None, "stale": False}
    active = state in ("implementing", "reviewing", "submitting")
    return {
        "state": state,
        "branch": data.get("branch"),
        "step": str(data.get("step") or ""),
        "questions": questions,
        "report": data.get("report"),
        "path": str(path),
        "updated": updated,
        "stale": active and time.time() - updated > RUN_STALL_S,
    }


def tree_json(tree: Tree) -> dict:
    def project_json(project: Project) -> dict:
        live = _counted_items(project)
        items = []
        for it in project.items:
            data = item_json(it)
            brief = brief_path(project, it)
            data.update(brief=str(brief), brief_exists=brief.exists())
            items.append(data)
        return {
            "id": project.id,
            "title": project.title,
            "parent": project.parent,
            "path": str(project.path),
            "doc": str(project.doc) if project.doc else None,
            "page": str(page_path(project)),
            "worktree": project.worktree,
            "repo": _repo_of(tree, project),
            "issues": project.issues,
            "parked": _parked_reason(tree, project),
            "done": sum(it.status == "done" for it in live),
            "total": len(live),
            # Done by the rule derive_status uses for a sub-project item: every
            # required (non-optional) counted item is done, and there is one.
            "complete": any(not it.optional for it in live)
                        and all(it.status == "done" for it in live if not it.optional),
            "items": items,
            "graph": graph_json(tree, project),
            "design": design_json(tree, project),
            "pr_reviews": {str(n): r for n, r in pr_review_runs([n for it in project.items for n in it.prs]).items()},
            "children": [c.id for c in tree.children(project)],
        }

    return {
        "roots": [p.id for p in tree.roots()],
        "projects": {pid: project_json(p) for pid, p in tree.projects.items()},
        "suggestions": load_suggestions(),
    }


def render_svg(tree: Tree, project: Project) -> str:
    proc = subprocess.run(["dot", "-Tsvg"], input=render_dot(tree, project), capture_output=True, text=True, timeout=30)
    if proc.returncode != 0:
        raise ProjectError(f"dot failed: {proc.stderr.strip()[:500]}")
    return proc.stdout


def _ref_text(tree: Tree, qid: str, context: Project) -> str:
    item = tree.resolve(qid, context)
    return item.label if item.project is context else f"{item.project.id}:{item.label}"


def _print_status(tree: Tree, project: Project, depth: int = 0, sessions: dict | None = None) -> None:
    if sessions is None:
        import review_sessions

        sessions = review_sessions.find_project_sessions()
    slots = sessions.get(project.id, {"items": {}})
    pad = "  " * depth
    live = _counted_items(project)
    print(f"{pad}{project.id}  {project.title}  {sum(it.status == 'done' for it in live)}/{len(live)} done")
    for role in ("design", "manager"):
        if role in slots:
            print(f"{pad}  ({role} session {slots[role]['session_id'][:8]}: {slots[role]['state']})")
    for item in project.items:
        session = slots["items"].get(item.id)
        work = work_status(item)
        state = item_session_state(session, work)
        status_text = "Started" if session and item.status == "todo" else _status_text(item)
        line = f"{pad}  {'  ' if item.part_of else ''}[{status_text}] {item.label}"
        if _pr_refs(item):
            line += f" {_pr_refs(item)}"
        if item.title:
            line += "  " + " ".join(item.title.split())
        if _stack_text(item):
            line += f"  — {_stack_text(item)}"
        if item.status == "todo" and item.blockers and not item.container and not (work and work["state"] == "blocked"):
            line += "  — blocked by " + ", ".join(_ref_text(tree, b, project) for b in item.blockers)
        if session and item.status != "done":
            line += f"  — session {session['session_id'][:8]}: {state}"
        if work and work["state"] == "blocked":
            line += ("  — blocked by " + ", ".join(_ref_text(tree, b, project) for b in item.blockers)
                     if item.blockers else "  — was blocked; every blocker is done, resume its session")
        elif work:
            line += f"  — status file: {work['state']}" + (f" ({work['step']})" if work["step"] else "")
            line += "".join(f"\n{pad}      ? {q}" for q in work["questions"])
        print(line)
        if item.subproject:
            _print_status(tree, tree.projects[item.subproject], depth + 2, sessions)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="parse and validate every project file")
    status = sub.add_parser("status", help="print the status tree")
    status.add_argument("project", nargs="?")
    status.add_argument("--refresh", action="store_true", help="ignore the PR cache")
    dot = sub.add_parser("dot", help="print the generated graph of one project")
    dot.add_argument("project")
    table = sub.add_parser("table", help="print the generated table of one project")
    table.add_argument("project")
    link = sub.add_parser("link-pr", help="record an item's open PR and remove its session status file")
    link.add_argument("project")
    link.add_argument("item")
    link.add_argument("number", type=int)
    block = sub.add_parser("block", help="make an item wait for other items and pause its PR session")
    block.add_argument("project")
    block.add_argument("item")
    block.add_argument("refs", nargs="+", metavar="ref", help="item id, or <project>:<item> in another project")
    split = sub.add_parser("split", help="turn a PR item into a group of the PRs it was split into")
    split.add_argument("project")
    split.add_argument("item")
    split.add_argument("parts", nargs="+", metavar="part=PR",
                       help="new item id and its PR number, in merge order, e.g. 2.1=101 2.2=102")
    sync = sub.add_parser("sync", help="regenerate each project's management page <id>.md")
    sync.add_argument("project", nargs="?")
    sync.add_argument("--dry-run", action="store_true", help="print a diff instead of writing")
    args = parser.parse_args(argv)

    try:
        if args.command == "link-pr":
            path = link_pr(args.project, args.item, args.number)
            tree = load_with_status(max_age_s=0)
            write_pages(tree)
            print(f"recorded PR #{args.number} for {args.project}:{args.item} in {path}")
            return 0
        if args.command == "block":
            path = block_item(args.project, args.item, args.refs)
            tree = load_with_status(max_age_s=0)
            write_pages(tree)
            print(f"{args.project}:{args.item} now waits for {', '.join(args.refs)} ({path})")
            return 0
        if args.command == "split":
            pairs = []
            for spec in args.parts:
                pid, _, number = spec.partition("=")
                if not pid or not number.lstrip("#").isdigit():
                    raise ProjectError(f"'{spec}': write each part as <id>=<PR number>")
                pairs.append((pid, int(number.lstrip("#"))))
            path = split_item(args.project, args.item, pairs)
            tree = load_with_status(max_age_s=0)
            write_pages(tree)
            print(f"split {args.project}:{args.item} into {', '.join(p for p, _ in pairs)} in {path}")
            return 0
        if args.command == "check":
            tree = load_tree()
            print(f"OK: {len(tree.projects)} projects under {PROJECTS_ROOT}")
            for project in tree.projects.values():
                for key, texts in decision_warnings(project).items():
                    for text in texts:
                        where = f"decision {key}" if key else "project"
                        print(f"warning: {project.path.name}: {where}: {text}")
            return 0
        tree = load_with_status(max_age_s=0 if getattr(args, "refresh", False) else PR_CACHE_TTL_S)
        if args.command == "status":
            import build_slot

            slots = build_slot.status()
            for h in slots["holders"]:
                print(f"build slot: {h['label']} runs `{h['command'][:80]}` for {int((time.time() - h['since']) / 60)} min")
            for w in slots["waiting"]:
                print(f"  waiting: {w['label']} `{w['command'][:80]}` for {int((time.time() - w['since']) / 60)} min")
            projects = [tree.projects[args.project]] if args.project else tree.roots()
            for project in projects:
                _print_status(tree, project)
        elif args.command == "dot":
            print(render_dot(tree, tree.projects[args.project]), end="")
        elif args.command == "table":
            print(render_table(tree, tree.projects[args.project]), end="")
        elif args.command == "sync":
            import difflib

            for project in [tree.projects[args.project]] if args.project else tree.projects.values():
                page = page_path(project)
                old, new = sync_page(tree, project)
                if old == new:
                    print(f"unchanged: {page}")
                elif args.dry_run:
                    sys.stdout.writelines(difflib.unified_diff(old.splitlines(True), new.splitlines(True), str(page), str(page)))
                else:
                    page.write_text(new)
                    print(f"updated: {page}")
    except (ProjectError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
