"""Keep the agent CLIs that Work Hub and the review skills run up to date.

- Claude: Work Hub's background runs call the `claude` on PATH, a native
  install at ~/.local/bin/claude. VS Code sessions use the binary bundled with
  the Claude Code extension, which VS Code updates by itself, so the newest
  installed extension tells which version is current without a network call.
  `claude update` has no check-only mode.
- Codex: the review skills call the `codex` on PATH, normally the Homebrew
  install, which is the one updated here. Homebrew
  tells which version is current; the Codex extension bundles pre-releases
  that Homebrew does not offer.

An update of a CLI is refused while something uses it: a Work Hub job, or any
live process running a binary from that install.
"""

from __future__ import annotations

import json
import os
import re
import shutil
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
CODEX_PATH = Path(os.environ.get("CODEX_CLI_PATH", "/opt/homebrew/bin/codex")).expanduser()
CODEX_CASK = "codex"
CASKROOM_DIR = Path("/opt/homebrew/Caskroom") / CODEX_CASK
BREW = shutil.which("brew") or "/opt/homebrew/bin/brew"
CHECK_TIMEOUT_S = 120
UPDATE_TIMEOUT_S = 900


def _key(version: str | None) -> tuple[int, ...]:
    return tuple(int(x) for x in version.split(".")) if version else ()


def installed_version(path: Path) -> str | None:
    try:
        out = subprocess.run([str(path), "--version"], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    match = VERSION.search(out)
    return match.group(1) if match else None


def newest_extension_version() -> str | None:
    if not EXTENSIONS_DIR.exists():
        return None
    found = [m.group(1) for p in EXTENSIONS_DIR.iterdir() if (m := EXTENSION_DIR.match(p.name))]
    return max(found, key=_key) if found else None


def homebrew_codex_version() -> str | None:
    """The version Homebrew offers; None when Homebrew cannot tell. May use the network."""
    try:
        proc = subprocess.run([BREW, "outdated", "--cask", "--greedy", "--json=v2", CODEX_CASK],
                              capture_output=True, text=True, timeout=CHECK_TIMEOUT_S)
        casks = json.loads(proc.stdout)["casks"]
        # Homebrew lists only outdated casks, so an empty list means the installed one is current.
        return VERSION.search(casks[0]["current_version"]).group(1) if casks else installed_version(CODEX_PATH)
    except (OSError, subprocess.TimeoutExpired, ValueError, LookupError, TypeError, AttributeError):
        return None


def _executable(pid: str) -> str | None:
    """The file a process runs; `ps` shows only argv[0], which is a bare name when started from PATH."""
    out = subprocess.run(["lsof", "-a", "-p", pid, "-d", "txt", "-Fn"], capture_output=True, text=True).stdout
    return next((line[1:] for line in out.splitlines() if line.startswith("n")), None)


def cli_processes(path: Path, install_dir: Path) -> list[str]:
    """Live processes running a binary of the install, as "pid command"."""
    out = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
    inside = str(install_dir) + os.sep
    found = []
    for line in out.splitlines():
        pid, _, command = line.strip().partition(" ")
        argv0 = command.split(" ", 1)[0]
        if os.path.basename(argv0) != path.name and not argv0.startswith(inside):
            continue
        exe = argv0 if "/" in argv0 else _executable(pid)
        if exe and (exe == str(path) or exe.startswith(inside)):
            found.append(f"{pid} {command[:120]}")
    return found


class Updater:
    """One CLI's version, whether an update is due, what blocks it, and one update at a time.

    `latest_version` returns the newest version the update can install.
    `busy_jobs` returns the Work Hub jobs that use the CLI right now.
    Version checks run in a background thread, because one may use the network.
    """

    def __init__(self, name: str, path: Path, install_dir: Path, command: list[str],
                 latest_version, check_every_s: int, busy_jobs=lambda: []) -> None:
        self.name = name
        self.path = path
        self.install_dir = install_dir
        self.command = command
        self.latest_version = latest_version
        self.check_every_s = check_every_s
        self.busy_jobs = busy_jobs
        self.lock = threading.Lock()
        self.running = False
        self.checking = False
        self.last: dict | None = None
        self.checked_at: float | None = None
        self.installed: str | None = None
        self.latest: str | None = None

    def _check(self) -> None:
        installed = latest = None
        try:
            installed, latest = installed_version(self.path), self.latest_version()
        finally:
            with self.lock:
                self.installed, self.latest = installed, latest
                self.checked_at, self.checking = time.time(), False

    def _check_when_due(self) -> None:
        with self.lock:
            due = self.checked_at is None or time.time() - self.checked_at > self.check_every_s
            if self.running or self.checking or not due:
                return
            self.checking = True
        threading.Thread(target=self._check, daemon=True).start()

    def status(self) -> dict:
        self._check_when_due()
        with self.lock:
            running, last, checked = self.running, self.last, self.checked_at is not None
            installed, latest = self.installed, self.latest
        outdated = bool(installed and latest and _key(installed) < _key(latest))
        blockers = []
        if running:
            blockers.append("an update is running")
        if not checked:
            blockers.append("the version check is running")
        elif not installed:
            blockers.append(f"{self.path} is missing or does not run")
        elif not latest:
            blockers.append("the latest version is unknown")
        elif not outdated:
            blockers.append("already up to date")
        if outdated and not running:
            blockers += [f"Work Hub job: {job}" for job in self.busy_jobs()]
            blockers += [f"process {p}" for p in cli_processes(self.path, self.install_dir)]
        return {"name": self.name, "command": " ".join(self.command), "checked": checked,
                "installed": installed, "latest": latest, "outdated": outdated,
                "running": running, "blockers": blockers, "can_update": not blockers, "last": last}

    def start(self) -> bool:
        """Start the update; False when something blocks it."""
        if not self.status()["can_update"]:
            return False
        with self.lock:
            if self.running:
                return False
            self.running = True
        threading.Thread(target=self._run, daemon=True).start()
        return True

    def _run(self) -> None:
        # Homebrew's cleanup after an upgrade also removes files of unrelated packages.
        env = {k: v for k, v in os.environ.items() if k != "CLAUDECODE"} | {"HOMEBREW_NO_INSTALL_CLEANUP": "1"}
        try:
            proc = subprocess.run(self.command, capture_output=True, text=True,
                                  timeout=UPDATE_TIMEOUT_S, env=env)
            ok, out = proc.returncode == 0, (proc.stdout + proc.stderr).strip()
        except (OSError, subprocess.TimeoutExpired) as exc:
            ok, out = False, str(exc)
        try:
            self._check()
        finally:
            with self.lock:
                self.running = False
                self.last = {"ok": ok, "output": out[-600:], "at": datetime.now(timezone.utc).isoformat()}


class AgentClis:
    """Every agent CLI, shown together and updated by one action."""

    def __init__(self, busy_claude_jobs) -> None:
        self.claude = Updater("Claude", CLI_PATH, VERSIONS_DIR, [str(CLI_PATH), "update"],
                              newest_extension_version, check_every_s=60, busy_jobs=busy_claude_jobs)
        self.codex = Updater("Codex", CODEX_PATH, CASKROOM_DIR, [BREW, "upgrade", "--cask", CODEX_CASK],
                             homebrew_codex_version, check_every_s=1800)
        self.updaters = [self.claude, self.codex]

    def status(self) -> list[dict]:
        return [updater.status() for updater in self.updaters]

    def claude_updating(self) -> bool:
        """Whether the `claude` CLI is being replaced, so no new `claude -p` should start."""
        with self.claude.lock:
            return self.claude.running

    def start(self) -> list[str]:
        """Update each outdated CLI that nothing blocks; return their names.

        A blocked CLI does not hold back the others. Raises RuntimeError when none can start.
        """
        started = [updater.name for updater in self.updaters if updater.start()]
        if not started:
            raise RuntimeError("cannot update now: " + "; ".join(
                f"{cli['name']}: {', '.join(cli['blockers'])}" for cli in self.status()))
        return started
