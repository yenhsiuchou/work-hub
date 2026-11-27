"""Keep the `claude` CLI that Work Hub runs up to date.

Work Hub's background runs (ranking, prepare, retro draft) call the `claude`
on PATH, a native install at ~/.local/bin/claude. VS Code sessions use the
binary bundled with the Claude Code extension, which VS Code updates by
itself, so the newest installed extension tells which version is current
without a network call. `claude update` has no check-only mode.

An update is refused while something uses the CLI: a Work Hub job, or any
live process running a binary from the native install.
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

CLI_PATH = Path(os.environ.get("CLAUDE_CLI_PATH", "~/.local/bin/claude")).expanduser()
# The native installer keeps each version here and points CLI_PATH at one of them.
VERSIONS_DIR = Path("~/.local/share/claude/versions").expanduser()
EXTENSIONS_DIR = Path("~/.vscode/extensions").expanduser()
EXTENSION_DIR = re.compile(r"anthropic\.claude-code-(\d+(?:\.\d+)+)(?:-[a-z0-9-]+)?$")
VERSION = re.compile(r"(\d+(?:\.\d+)+)")
UPDATE_TIMEOUT_S = 300


def _key(version: str | None) -> tuple[int, ...]:
    return tuple(int(x) for x in version.split(".")) if version else ()


def installed_version() -> str | None:
    try:
        out = subprocess.run([str(CLI_PATH), "--version"], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = VERSION.search(out)
    return match.group(1) if match else None


def newest_extension_version() -> str | None:
    if not EXTENSIONS_DIR.exists():
        return None
    found = [m.group(1) for p in EXTENSIONS_DIR.iterdir() if (m := EXTENSION_DIR.match(p.name))]
    return max(found, key=_key) if found else None


def _executable(pid: str) -> str | None:
    """The file a process runs; `ps` shows only argv[0], which is a bare name when started from PATH."""
    out = subprocess.run(["lsof", "-a", "-p", pid, "-d", "txt", "-Fn"], capture_output=True, text=True).stdout
    return next((line[1:] for line in out.splitlines() if line.startswith("n")), None)


def cli_processes() -> list[str]:
    """Live processes running a binary of the native install, as "pid command"."""
    out = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
    native = (str(CLI_PATH), str(VERSIONS_DIR) + os.sep)
    found = []
    for line in out.splitlines():
        pid, _, command = line.strip().partition(" ")
        argv0 = command.split(" ", 1)[0]
        if os.path.basename(argv0) != "claude" and not argv0.startswith(native[1]):
            continue
        exe = argv0 if "/" in argv0 else _executable(pid)
        if exe and (exe == native[0] or exe.startswith(native[1])):
            found.append(f"{pid} {command[:120]}")
    return found


class Updater:
    """The CLI's version, whether an update is due, what blocks it, and one update at a time.

    `busy_jobs` returns the Work Hub jobs that use the CLI right now.
    """

    CACHE_S = 60

    def __init__(self, busy_jobs) -> None:
        self.busy_jobs = busy_jobs
        self.lock = threading.Lock()
        self.running = False
        self.last: dict | None = None
        self._versions: tuple[float, str | None, str | None] = (0.0, None, None)

    def _cached_versions(self) -> tuple[str | None, str | None]:
        at, installed, latest = self._versions
        if time.time() - at > self.CACHE_S:
            installed, latest = installed_version(), newest_extension_version()
            self._versions = (time.time(), installed, latest)
        return installed, latest

    def status(self) -> dict:
        installed, latest = self._cached_versions()
        with self.lock:
            running, last = self.running, self.last
        outdated = bool(installed and latest and _key(installed) < _key(latest))
        blockers = []
        if running:
            blockers.append("an update is running")
        if not installed:
            blockers.append(f"{CLI_PATH} is missing or does not run")
        elif not outdated:
            blockers.append("already up to date")
        if outdated and not running:
            blockers += [f"Work Hub job: {job}" for job in self.busy_jobs()]
            blockers += [f"process {p}" for p in cli_processes()]
        return {"path": str(CLI_PATH), "installed": installed, "latest": latest, "outdated": outdated,
                "running": running, "blockers": blockers, "can_update": not blockers, "last": last}

    def start(self) -> dict:
        status = self.status()
        if not status["can_update"]:
            raise RuntimeError("cannot update now: " + "; ".join(status["blockers"]))
        with self.lock:
            if self.running:
                raise RuntimeError("an update is running")
            self.running = True
        threading.Thread(target=self._run, daemon=True).start()
        return self.status()

    def _run(self) -> None:
        env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}
        try:
            proc = subprocess.run([str(CLI_PATH), "update"], capture_output=True, text=True,
                                  timeout=UPDATE_TIMEOUT_S, env=env)
            ok, out = proc.returncode == 0, (proc.stdout + proc.stderr).strip()
        except (OSError, subprocess.TimeoutExpired) as exc:
            ok, out = False, str(exc)
        self._versions = (0.0, None, None)
        with self.lock:
            self.running = False
            self.last = {"ok": ok, "output": out[-600:], "at": datetime.now(timezone.utc).isoformat()}
