#!/usr/bin/env python3
"""Run a build or test command only while holding one of the machine's build slots.

Several Claude Code sessions building and testing at once exhaust the
machine's memory. Each heavy command runs through this wrapper:

    python3 <Work Hub folder>/build_slot.py --label <project>:<item> -- <command...>

The wrapper waits until a slot is free, runs the command, and returns its exit
code. A slot is an exclusive lock on a file under `~/.claude/build-slots/`;
the command inherits the lock, so the slot stays held until both the wrapper
and the command have exited, and the operating system releases it when they
are killed: an interrupted session never keeps a slot. The number of slots is
`BUILD_SLOTS` (default `DEFAULT_SLOTS`). A command run inside a held slot (for example a
test script that builds) runs directly instead of waiting for itself.

`--status` prints the holders and the waiting commands as JSON; the Projects
page and `projects.py status` show the same thing.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

SLOT_DIR = Path(os.environ.get("BUILD_SLOT_DIR", "~/.claude/build-slots")).expanduser()
WAITING_DIR = SLOT_DIR / "waiting"
HELD_ENV = "BUILD_SLOT_HELD"
POLL_S = 5
# Two concurrent builds fit in the machine's memory so far; lower it if builds get killed.
DEFAULT_SLOTS = 2


def slot_count() -> int:
    try:
        return max(1, int(os.environ.get("BUILD_SLOTS", str(DEFAULT_SLOTS))))
    except ValueError:
        return DEFAULT_SLOTS


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except (OSError, ValueError):
        return False
    return True


def _describe(label: str, command: list[str]) -> dict:
    return {"pid": os.getpid(), "label": label, "command": " ".join(command)[:300], "cwd": os.getcwd(), "since": time.time()}


def _try_acquire(info: dict):
    """Lock a free slot and record its holder; return the open slot file, or None."""
    SLOT_DIR.mkdir(parents=True, exist_ok=True)
    for index in range(slot_count()):
        handle = open(SLOT_DIR / f"slot-{index}.lock", "a+")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            continue
        handle.seek(0)
        handle.truncate()
        handle.write(json.dumps(info))
        handle.flush()
        return handle
    return None


def run(label: str, command: list[str]) -> int:
    if os.environ.get(HELD_ENV):
        return subprocess.call(command)
    info = _describe(label, command)
    waiting = WAITING_DIR / f"{os.getpid()}.json"
    handle = _try_acquire(info)
    if handle is None:
        WAITING_DIR.mkdir(parents=True, exist_ok=True)
        waiting.write_text(json.dumps(info))
        try:
            while handle is None:
                holders = ", ".join(f"{h['label']} ({h['command'][:60]}, {int((time.time() - h['since']) / 60)} min)" for h in status()["holders"])
                print(f"build-slot: waiting; held by {holders or 'another command'}", file=sys.stderr, flush=True)
                time.sleep(POLL_S)
                handle = _try_acquire(info)
        finally:
            waiting.unlink(missing_ok=True)
    env = dict(os.environ, **{HELD_ENV: "1"})
    child = subprocess.Popen(command, env=env, pass_fds=(handle.fileno(),))
    info["child_pid"] = child.pid
    handle.seek(0)
    handle.truncate()
    handle.write(json.dumps(info))
    handle.flush()

    def forward(signum, _frame):
        child.send_signal(signum)

    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, forward)
    try:
        return child.wait()
    finally:
        handle.close()


def status() -> dict:
    """The commands holding a slot and the commands waiting for one, oldest first."""
    holders, waiters = [], []
    for path in sorted(SLOT_DIR.glob("slot-*.lock")) if SLOT_DIR.exists() else []:
        try:
            with open(path) as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    continue  # nobody holds this slot
                except BlockingIOError:
                    pass
                info = json.loads(handle.read() or "{}")
        except (OSError, json.JSONDecodeError):
            continue
        if info:
            holders.append(info)  # the lock is held, so the wrapper or its command is alive
    for path in WAITING_DIR.glob("*.json") if WAITING_DIR.exists() else []:
        try:
            info = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if _alive(info.get("pid", 0)):
            waiters.append(info)
        else:
            path.unlink(missing_ok=True)
    return {
        "slots": slot_count(),
        "holders": sorted(holders, key=lambda i: i["since"]),
        "waiting": sorted(waiters, key=lambda i: i["since"]),
    }


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--label", default="", help="who runs it, such as <project>:<item>")
    parser.add_argument("--status", action="store_true", help="print the holders and the waiting commands")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="-- then the command to run")
    args = parser.parse_args(argv)
    if args.status:
        print(json.dumps(status(), indent=1))
        return 0
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("give the command after --")
    return run(args.label or os.path.basename(os.getcwd()), command)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
