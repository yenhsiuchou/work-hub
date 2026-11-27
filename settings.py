"""Per-user settings of this Work Hub: the paths and push environment that
differ from one machine to another.

Values come from `config.local.json` beside this file. git ignores that file;
copy `config.example.json` to start. Keys:

| Key                 | Required | Meaning                                                        |
| ------------------- | -------- | -------------------------------------------------------------- |
| `workspace`         | yes      | the git checkout whose PRs, sessions, and branches Work Hub tracks |
| `notes_root`        | yes      | the folder that holds `projects/`, `retros/`, `reviews/`, `memory-archive/` |
| `agent_config_root` | no       | the agent config repository; default `<notes_root>/ai-agent-config` |
| `worktrees_dir`     | no       | where project worktrees go; default `<workspace>-worktrees` beside the workspace |
| `push_env`          | no       | environment variables added to every `git push` Work Hub runs   |

Each path is absolute after `~` expansion, since the server, the CLI, and the
VS Code extension run from different folders. An environment variable
overrides a path when its module names one. A missing required key, an
unknown key, a relative path, or a value of the wrong type (including `null`)
stops the import with a message that names the key. Each value in the file is
checked even when an environment variable overrides it.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parent
CONFIG_PATH = TOOL_DIR / "config.local.json"
KNOWN_KEYS = {"workspace", "notes_root", "agent_config_root", "worktrees_dir", "push_env"}


def _fail(message: str) -> None:
    raise SystemExit(f"Work Hub settings: {message} ({CONFIG_PATH}; see config.example.json)")


def _load() -> dict:
    try:
        data = json.loads(CONFIG_PATH.read_text())
    except FileNotFoundError:
        _fail("config.local.json is missing")
    except (OSError, ValueError) as error:
        _fail(f"cannot read config.local.json: {error}")
    if not isinstance(data, dict):
        _fail("config.local.json must hold a JSON object")
    unknown = sorted(set(data) - KNOWN_KEYS)
    if unknown:
        _fail(f"unknown keys {unknown}")
    for key in sorted((KNOWN_KEYS - {"push_env"}) & set(data)):
        _check_path(key, data[key])
    return data


def _check_path(key: str, raw: object) -> Path:
    if not isinstance(raw, str) or not raw:
        _fail(f"{key!r} must be a non-empty path string")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        _fail(f"{key!r} must be an absolute path or start with ~")
    return path


_CONFIG = _load()


def config_path(key: str, env: str | None = None, default: Path | None = None) -> Path:
    """The path from `env` when set, else from `key` in the config, else `default`."""
    raw = os.environ.get(env) if env else None
    if raw:
        return _check_path(env, raw)
    if key in _CONFIG:
        return _check_path(key, _CONFIG[key])
    if default is None:
        _fail(f"{key!r} is required")
    return default


def _push_env() -> dict[str, str]:
    raw = _CONFIG.get("push_env", {})
    if not isinstance(raw, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in raw.items()):
        _fail("'push_env' must map variable names to string values")
    return dict(raw)


WORKSPACE = config_path("workspace", "PR_TRIAGE_REVIEW_WORKSPACE")
NOTES_ROOT = config_path("notes_root", "WORK_HUB_NOTES_ROOT")
AGENT_CONFIG_ROOT = config_path("agent_config_root", None, NOTES_ROOT / "ai-agent-config")
WORKTREES_DIR = config_path("worktrees_dir", None, WORKSPACE.parent / f"{WORKSPACE.name}-worktrees")
PUSH_ENV = _push_env()
