"""Serve the PR review queue on localhost for VS Code's Simple Browser.

Run `python3 server.py`, then open http://localhost:8765 with the
"Simple Browser: Show" command.
"""

from __future__ import annotations

import json
import math
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import auto_merge
import build_slot
import claude_cli
import issues
import memory_review
import projects
import retro
import review_sessions
import rule_review
import settings
import state_files
import toolkit
import triage

PORT = 8765
INDEX_PATH = triage.TOOL_DIR / "index.html"
# Author replies the user has read, keyed by PR URL, holding the newest reply time read.
REPLIES_READ_PATH = triage.DATA_DIR / "replies_read.json"
# Design review reports the user marked read; they leave "Needs you".
READ_RUNS_PATH = triage.DATA_DIR / "read_runs.json"
PID_PATH = triage.DATA_DIR / "server.pid"
ALLOWED_HOSTS = {f"localhost:{PORT}", f"127.0.0.1:{PORT}"}
# A cross-site page cannot send this header without a CORS preflight, which
# this server never approves, so every state-changing request must carry it.
REQUEST_HEADER = "X-PR-Triage"


class RefreshJob:
    """One `triage.refresh` at a time: fetch, summarize, and rank the PRs.

    The page's Refresh and Re-summarize run it on a thread (`start`); each PR
    poll runs it in the background in the poll thread (`run_in_background`),
    without asking Claude again for summaries that failed last time. A button
    pressed during a background run is queued and runs right after it; a poll
    that finds a run going is dropped. The page sees only button runs as
    running, so a background run neither disables the buttons nor changes the log.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.running = False
        self.background = False
        # The queued button run: None, or (sources, force_annotate).
        self.queued: tuple[list[str], bool] | None = None
        self.log: list[str] = []
        self.error: str | None = None

    def snapshot(self) -> dict:
        with self.lock:
            shown = self.running and (not self.background or self.queued is not None)
            return {"running": shown, "background": self.running and not shown, "log": self.log[-20:], "error": self.error}

    def start(self, sources: list[str], force_annotate: bool) -> bool:
        """Start a button run, or queue it behind a background run; False when a button run is going."""
        with self.lock:
            if self.running:
                if not self.background or self.queued is not None:
                    return False
                self.queued = (sources, force_annotate)
                return True
            self.running, self.background, self.log, self.error = True, False, [], None
        threading.Thread(target=self._run, args=(sources, force_annotate, True), daemon=True).start()
        return True

    def run_in_background(self, sources: list[str]) -> str | None:
        """Run a poll refresh in this thread; return its error. Does nothing while a run is going."""
        with self.lock:
            if self.running:
                return None
            self.running, self.background = True, True
        return self._run(sources, False, False)

    def _append(self, line: str) -> None:
        # A background run prints only; the page's log and error stay those of the last button run.
        with self.lock:
            if not self.background:
                self.log.append(line)
        print(line, file=sys.stderr)

    def _run(self, sources: list[str], force_annotate: bool, retry_failed: bool) -> str | None:
        error = None
        try:
            triage.refresh(sources, force_annotate=force_annotate, retry_failed=retry_failed, log=self._append)
        except Exception as exc:  # report any failure to the page
            error = str(exc)
            self._append(f"Refresh failed: {exc}")
        finally:
            with self.lock:
                # A background failure goes to the poller's status, not the page's log.
                if not self.background:
                    self.error = error
                queued, self.queued = self.queued, None
                if queued is None:
                    self.running = False
                else:
                    self.background, self.log, self.error = False, [], None
            if queued is not None:
                threading.Thread(target=self._run, args=(*queued, True), daemon=True).start()
        return error


class IssueJob:
    """One `issues.refresh` at a time on a thread: fetch the issues and classify the new ones.

    The page's Refresh and Reclassify all start it, and so does each PR poll,
    which does not ask Claude again for issues whose last classification failed.
    A button pressed while a run is going is queued and runs right after it;
    a poll that finds a run going is dropped.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.running = False
        self.reclassify = False
        # The queued button run: None, or whether it reclassifies.
        self.queued: bool | None = None
        self.log: list[str] = []
        self.error: str | None = None
        self.finished: str | None = None

    def snapshot(self) -> dict:
        with self.lock:
            return {"running": self.running, "reclassify": self.reclassify, "queued": self.queued,
                    "log": self.log[-10:], "error": self.error, "finished": self.finished}

    def start(self, reclassify: bool, retry_failed: bool) -> bool:
        """Start a run; when one is going, queue a button run (`retry_failed`) and drop a poll. False when dropped."""
        with self.lock:
            if self.running:
                if not retry_failed:
                    return False
                self.queued = bool(self.queued) or reclassify
                return True
            self.running, self.reclassify, self.log, self.error = True, reclassify, [], None
        threading.Thread(target=self._run, args=(reclassify, retry_failed), daemon=True).start()
        return True

    def _append(self, line: str) -> None:
        with self.lock:
            self.log.append(line)

    def _run(self, reclassify: bool, retry_failed: bool) -> None:
        error = None
        try:
            error = issues.refresh(reclassify=reclassify, retry_failed=retry_failed, log=self._append)["error"]
        except Exception as exc:  # report any failure to the page
            error = f"Issue refresh failed: {exc}"
            print(error, file=sys.stderr, flush=True)
        finally:
            with self.lock:
                self.error = error
                self.finished = datetime.now(timezone.utc).isoformat()
                queued, self.queued = self.queued, None
                if queued is None:
                    self.running = False
                else:
                    self.reclassify, self.log = queued, []
            if queued is not None:
                self._run(queued, True)


class BackgroundJobs:
    """Background runs, one at a time per key, each judged by the file it must write.

    The jobs live in a JSON file, not only in memory, so their state survives a
    server restart or a sleep: a job whose process is gone is done when its
    output exists, and interrupted otherwise.
    """

    def __init__(self, path, timeout_s: int) -> None:
        self.path = path
        self.timeout_s = timeout_s
        self.lock = threading.Lock()

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, json.JSONDecodeError):
            return {}

    def _save(self, jobs: dict) -> None:
        triage.DATA_DIR.mkdir(exist_ok=True)
        state_files.write_json(self.path, jobs, indent=1)

    @staticmethod
    def _output(job: dict) -> str:
        # Prepare jobs written before the output key existed name their file "brief".
        return job.get("output") or job.get("brief", "")

    @staticmethod
    def _alive(pid) -> bool:
        if not pid:
            return False
        try:
            os.kill(int(pid), 0)
        except (OSError, ValueError):
            return False
        return True

    def snapshot(self) -> dict:
        with self.lock:
            jobs = self._load()
            changed = False
            for job in jobs.values():
                if job["status"] != "running" or self._alive(job.get("pid")) or job.get("pid") is None and job.get("owner") == os.getpid():
                    continue
                done = os.path.exists(self._output(job))
                job.update(status="done" if done else "failed",
                           message=job.get("message") or ("" if done else "Interrupted (the computer slept or the server restarted)"),
                           finished=datetime.now(timezone.utc).isoformat())
                changed = True
            if changed:
                self._save(jobs)
            return jobs

    def running(self, key: str) -> dict | None:
        current = self.snapshot().get(key)
        return current if current and current["status"] == "running" else None

    def _launch(self, key: str, cmd: list[str], output, cwd, env: dict) -> dict:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                cwd=cwd, env=env, start_new_session=True)
        job = {"status": "running", "pid": proc.pid, "owner": os.getpid(), "output": str(output),
               "started": datetime.now(timezone.utc).isoformat(), "message": ""}
        with self.lock:
            jobs = self._load()
            jobs[key] = job
            self._save(jobs)
        threading.Thread(target=self._wait, args=(key, proc, output), daemon=True).start()
        return job

    def _wait(self, key: str, proc: subprocess.Popen, output) -> None:
        try:
            out, _ = proc.communicate(timeout=self.timeout_s)
            ok = proc.returncode == 0 and output.exists()
            tail = (out or "").strip()[-600:]
            result = {"status": "done" if ok else "failed",
                      "message": tail if ok else (tail or f"exited with {proc.returncode}") + ("" if output.exists() else f" (no {output.name} written)")}
        except subprocess.TimeoutExpired:
            # The job runs in its own session; kill its whole group, so a child such as `claude -p` stops too.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            proc.wait()
            result = {"status": "failed", "message": "Timed out"}
        except Exception as exc:  # report any failure to the page
            result = {"status": "failed", "message": str(exc)}
        print(f"job {key}: {result['status']}", file=sys.stderr, flush=True)
        with self.lock:
            jobs = self._load()
            jobs.setdefault(key, {}).update(result, finished=datetime.now(timezone.utc).isoformat())
            self._save(jobs)


def _claude_env() -> dict:
    """The environment for a nested `claude` run, which refuses to start inside a Claude session."""
    return {k: v for k, v in os.environ.items() if k != "CLAUDECODE"}


class PrepareJobs(BackgroundJobs):
    """`claude -p` runs that write a project item's brief."""

    def __init__(self) -> None:
        super().__init__(triage.DATA_DIR / "prepare_jobs.json", projects.PREPARE_TIMEOUT_S)

    def start(self, project_id: str, item_id: str) -> dict:
        tree = projects.load_tree()
        project = tree.projects.get(project_id)
        item = project.item(item_id) if project else None
        if item is None or item.subproject:
            raise projects.ProjectError(f"unknown item {project_id}:{item_id}")
        if item.parts:
            raise projects.ProjectError(f"{item.qid} is a group; prepare one of its parts: {item.parts}")
        if item.state in ("cancelled", "done"):
            raise projects.ProjectError(f"{item.qid} is {item.state}; there is nothing to prepare")
        current = self.running(item.qid)
        if current:
            return current
        cmd, brief = projects.prepare_command(tree, project, item)
        env = _claude_env()
        env["PROJECTS_ROOT"] = str(project.path.parent)
        return self._launch(item.qid, cmd, brief, projects.WORKSPACE, env)


class RetroJobs(BackgroundJobs):
    """`retro.py run` for a week: collect the facts, then draft with `claude -p`."""

    def __init__(self) -> None:
        super().__init__(triage.DATA_DIR / "retro_jobs.json", retro.DRAFT_TIMEOUT_S + 300)

    def start(self, week: str, redraft: bool) -> dict:
        current = self.running(week)
        if current:
            return current
        draft = retro.start_week(week, redraft=redraft)
        cmd = [sys.executable, str(retro.TOOL), "run", week]
        return self._launch(week, cmd, draft, retro.TOOL.parent, _claude_env())


class MemoryReviewJobs(BackgroundJobs):
    """`memory_review.py run`: one `claude -p` review of the memory at a time."""

    KEY = "memory"

    def __init__(self) -> None:
        super().__init__(triage.DATA_DIR / "memory_review_jobs.json", memory_review.TIMEOUT_S + 60)
        self.start_lock = threading.Lock()

    def start(self) -> dict:
        with self.start_lock:
            current = self.running(self.KEY)
            if current:
                return current
            draft = memory_review.new_draft_path()
            cmd = [sys.executable, str(memory_review.TOOL), "run", str(draft)]
            return self._launch(self.KEY, cmd, memory_review.published_path(draft), memory_review.TOOL.parent, _claude_env())


class RuleReviewJobs(BackgroundJobs):
    """`rule_review.py run`: one `claude -p` review of the global rules at a time."""

    KEY = "rules"

    def __init__(self) -> None:
        super().__init__(triage.DATA_DIR / "rule_review_jobs.json", rule_review.TIMEOUT_S + 60)
        self.start_lock = threading.Lock()

    def start(self) -> dict:
        with self.start_lock:
            current = self.running(self.KEY)
            if current:
                return current
            draft = rule_review.new_draft_path()
            cmd = [sys.executable, str(rule_review.TOOL), "run", str(draft)]
            return self._launch(self.KEY, cmd, rule_review.published_path(draft), rule_review.TOOL.parent, _claude_env())


class PromoteJobs(BackgroundJobs):
    """`memory_review.py promote`: one background promotion of rule and skill memories at a time."""

    KEY = "promote"

    def __init__(self) -> None:
        super().__init__(triage.DATA_DIR / "promote_jobs.json", memory_review.PROMOTE_JOB_TIMEOUT_S)
        self.start_lock = threading.Lock()

    def start(self, files: list[str]) -> dict:
        with self.start_lock:
            if self.running(self.KEY):
                raise memory_review.MemoryReviewError("a promotion is already running; wait for it to finish")
            if len(files) > memory_review.PROMOTE_MAX_FILES:
                raise memory_review.MemoryReviewError(f"promote at most {memory_review.PROMOTE_MAX_FILES} rule and skill memories at a time")
            result = memory_review.new_promote_path()
            cmd = [sys.executable, str(memory_review.TOOL), "promote", str(result), *files]
            job = self._launch(self.KEY, cmd, result, memory_review.TOOL.parent, _claude_env())
            with self.lock:
                jobs = self._load()
                jobs[self.KEY]["files"] = files
                self._save(jobs)
            return {**job, "files": files}


class KeepAwake:
    """Holds `caffeinate -i` while agents work, so idle sleep does not pause them.

    Every minute it checks for a Claude session with an open turn, a held
    build slot, or a running prepare or retro job. The display still sleeps; only idle
    system sleep is prevented. `caffeinate -w` ends with this server, so a
    killed server never leaves the machine awake.
    """

    INTERVAL_S = 60

    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.reasons: list[str] = []
        self.lock = threading.Lock()

    def snapshot(self) -> dict:
        with self.lock:
            return {"active": self.proc is not None and self.proc.poll() is None, "reasons": list(self.reasons)}

    def _reasons(self) -> list[str]:
        reasons = [f"session {sid[:8]} running" for sid in review_sessions.running_sessions()]
        reasons += [f"build {h['label']}" for h in build_slot.status()["holders"]]
        reasons += [f"preparing {key}" for key, job in PREPARE.snapshot().items() if job.get("status") == "running"]
        reasons += [f"retro {key}" for key, job in RETRO.snapshot().items() if job.get("status") == "running"]
        reasons += ["memory review"] if MEMORY_REVIEW.running(MemoryReviewJobs.KEY) else []
        reasons += ["memory promote"] if PROMOTE.running(PromoteJobs.KEY) else []
        reasons += ["rule review"] if RULE_REVIEW.running(RuleReviewJobs.KEY) else []
        return reasons

    def check(self) -> None:
        try:
            reasons = self._reasons()
        except Exception as exc:  # keep the machine awake when the check itself fails
            reasons = [f"check failed: {exc}"]
        with self.lock:
            self.reasons = reasons
            alive = self.proc is not None and self.proc.poll() is None
            if reasons and not alive:
                self.proc = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
                print(f"keep awake: on ({'; '.join(reasons)})", file=sys.stderr, flush=True)
            elif not reasons and alive:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait()
                self.proc = None
                print("keep awake: off", file=sys.stderr, flush=True)

    def start(self) -> None:
        def loop() -> None:
            while True:
                self.check()
                time.sleep(self.INTERVAL_S)

        threading.Thread(target=loop, daemon=True).start()


class PrStatePoller:
    """Refetches PRs from GitHub every few minutes, so neither tab has to.

    Each poll refreshes the project PR states and branch PRs
    (`projects.refresh_pr_states`) and runs the PRs tab's refresh in the
    background with the sources of the last result (none before the first
    Refresh). The page only reads what this writes. A failed part keeps its
    last data and is reported in `snapshot`.
    """

    INTERVAL_S = 180

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.checked_at: str | None = None
        self.errors: dict[str, str] = {}

    def snapshot(self) -> dict:
        with self.lock:
            return {"checked_at": self.checked_at, "errors": dict(self.errors)}

    def poll(self) -> None:
        # The projects part is reported as soon as it ends; the PRs part can take minutes.
        try:
            projects.refresh_pr_states()
            projects_error = None
        except Exception as exc:  # one failing part must not stop the other or the loop
            projects_error = str(exc)
            print(f"pr poll: projects: {exc}", file=sys.stderr, flush=True)
        with self.lock:
            self.checked_at = datetime.now(timezone.utc).isoformat()
            self.errors = {k: v for k, v in {**self.errors, "projects": projects_error}.items() if v}
        # A poll does not start `claude -p` while the CLI is being replaced.
        with CLI.lock:
            updating = CLI.running
        if updating:
            return
        ISSUE_JOB.start(reclassify=False, retry_failed=False)
        try:
            last = triage.load_result()
            error = JOB.run_in_background(last["sources"]) if last else None
        except Exception as exc:  # an unreadable result must not stop the loop
            error = str(exc)
        if error:
            print(f"pr poll: prs: {error}", file=sys.stderr, flush=True)
        with self.lock:
            self.errors = {k: v for k, v in {**self.errors, "prs": error}.items() if v}

    def start(self) -> None:
        def loop() -> None:
            while True:
                self.poll()
                time.sleep(self.INTERVAL_S)

        threading.Thread(target=loop, daemon=True).start()


JOB = RefreshJob()
ISSUE_JOB = IssueJob()
PREPARE = PrepareJobs()
RETRO = RetroJobs()
MEMORY_REVIEW = MemoryReviewJobs()
PROMOTE = PromoteJobs()
RULE_REVIEW = RuleReviewJobs()
KEEP_AWAKE = KeepAwake()
PR_POLLER = PrStatePoller()


def busy_cli_jobs() -> list[str]:
    """Work Hub jobs that run the `claude` CLI right now."""
    job = JOB.snapshot()
    busy = ["PR summaries"] if job["running"] or job["background"] else []  # either may run `claude -p`
    busy += ["issue classification"] if ISSUE_JOB.snapshot()["running"] else []
    busy += [f"preparing {key}" for key, job in PREPARE.snapshot().items() if job.get("status") == "running"]
    busy += [f"retro {key}" for key, job in RETRO.snapshot().items() if job.get("status") == "running"]
    busy += ["memory review"] if MEMORY_REVIEW.running(MemoryReviewJobs.KEY) else []
    busy += ["memory promote"] if PROMOTE.running(PromoteJobs.KEY) else []
    busy += ["rule review"] if RULE_REVIEW.running(RuleReviewJobs.KEY) else []
    return busy


CLI = claude_cli.Updater(busy_cli_jobs)
WATCHER = auto_merge.Watcher(log=lambda line: print(line, file=sys.stderr, flush=True))


REPLIES_READ_LOCK = threading.Lock()
# Held while a request adds a project, so two requests cannot both pass the
# id check and then write the same project and parent item.
PROJECT_CREATE_LOCK = threading.Lock()
# Where the cross-agent-review skill archives each review run, as
# <repo>/pr<number>/<UTC yyyymmdd-HHMM>-<head sha>/ with final.md inside.
REVIEW_ARCHIVE_ROOT = Path(os.environ.get("CROSS_AGENT_REVIEW_ARCHIVE") or settings.NOTES_ROOT / "reviews").expanduser()


def load_replies_read() -> dict:
    marks = state_files.read_json(REPLIES_READ_PATH, {})
    return marks if isinstance(marks, dict) else {}


def reply_review_archives(result: dict | None) -> dict[str, str]:
    """Map the PR URL of each author reply to the final.md of the newest archived review of that PR.

    The archive names a repository by its checkout's directory name; this assumes
    that name equals the GitHub repository name. Run directories start with
    their UTC time, so the largest name is the newest run.
    """
    archives = {}
    for reply in (result or {}).get("replies") or []:
        repo = reply["repo"].split("/")[-1]
        finals = sorted(REVIEW_ARCHIVE_ROOT.glob(f"{repo}/pr{reply['number']}/*/final.md"))
        if finals:
            archives[reply["url"]] = str(finals[-1])
    return archives


def mark_reply_read(url: str, reply_at: str) -> dict:
    with REPLIES_READ_LOCK:
        marks = load_replies_read()
        marks[url] = reply_at
        state_files.write_json(REPLIES_READ_PATH, marks, indent=1)
        return marks


def load_read_runs() -> dict:
    """Read marks keyed by report path; a mark whose report is gone is dropped."""
    try:
        marks = json.loads(READ_RUNS_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return {path: at for path, at in marks.items() if os.path.exists(path)}


def save_read_runs(marks: dict) -> None:
    triage.DATA_DIR.mkdir(exist_ok=True)
    READ_RUNS_PATH.write_text(json.dumps(marks, indent=1))


def issues_payload() -> dict:
    """The Issues tab: the last refresh, with mentions read again from the project files, and the projects to pick a parent from."""
    data = issues.load()
    try:
        tree = projects.load_tree()
        project_list = [{"id": p.id, "title": p.title} for p in tree.projects.values()]
        project_error = None
    except projects.ProjectError as exc:
        project_list, project_error = [], str(exc)
    if data:
        data = issues.with_mentions(data)
    return {"data": data, "job": ISSUE_JOB.snapshot(), "projects": project_list, "projects_error": project_error}


def retro_payload(week: str = "") -> dict:
    """The Retro tab's data: one week (the current one by default), the history, and its sessions."""
    jobs = RETRO.snapshot()
    data = retro.overview(jobs.get)
    if week and week != data["current"]["week"]:
        data["shown"] = retro.week_state(week, jobs.get(week))
    else:
        data["shown"] = data["current"]
    data["weeks"] = retro.weeks()
    data["sessions"] = review_sessions.find_retro_sessions()
    data["claude_cli"] = CLI.status()
    return data


def memory_review_payload() -> dict:
    """The Toolkit tab's memory review: the latest valid review, the current run, and promote status."""
    try:
        review = memory_review.latest()
    except (OSError, json.JSONDecodeError, memory_review.MemoryReviewError) as exc:
        review = {"error": str(exc)}
    try:
        promote_result = memory_review.latest_promote()
    except OSError as exc:
        promote_result = {"read_error": str(exc)}
    return {"review": review, "job": MEMORY_REVIEW.snapshot().get(MemoryReviewJobs.KEY),
            "promote_job": PROMOTE.snapshot().get(PromoteJobs.KEY), "promote_result": promote_result,
            "promote_outcomes": memory_review.promote_outcomes(),
            "promote_sessions": _memory_sessions()}


def rule_review_payload() -> dict:
    """The Toolkit tab's rule review: the latest valid review and the current run."""
    try:
        review = rule_review.latest()
    except (OSError, ValueError, rule_review.RuleReviewError) as exc:
        review = {"error": str(exc)}
    try:
        sections = rule_review.outline()
    except (OSError, ValueError) as exc:
        sections = {"error": f"{type(exc).__name__}: {exc}"}
    return {"review": review, "outline": sections, "job": RULE_REVIEW.snapshot().get(RuleReviewJobs.KEY),
            "protection_days": rule_review.PROTECTION.days}


def _memory_sessions() -> dict:
    """The promote sessions by memory file; empty when the session index cannot be read."""
    try:
        return review_sessions.find_memory_sessions()
    except (OSError, ValueError) as exc:
        print(f"memory sessions: {exc}", file=sys.stderr, flush=True)
        return {}


def retro_reminder() -> dict:
    """What the Projects tab's Needs you says about the retro."""
    try:
        data = retro.overview(RETRO.snapshot().get)
    except retro.RetroError as exc:
        return {"error": str(exc)}
    current = data["current"]
    apply_session = (review_sessions.find_retro_sessions().get(current["week"]) or {}).get("apply")
    return {"week": current["week"], "stage": current["stage"], "remind": data["remind"],
            "pending": current["pending"], "to_apply": current["to_apply"],
            "apply_state": apply_session.get("state") if apply_session else None, "claude_cli": CLI.status()}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        pass

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, payload: dict) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False).encode(), "application/json")

    def _host_ok(self) -> bool:
        return self.headers.get("Host") in ALLOWED_HOSTS

    def do_GET(self) -> None:
        if not self._host_ok():
            return self._json(HTTPStatus.FORBIDDEN, {"error": "bad host"})
        path = urlsplit(self.path).path
        if path == "/":
            return self._send(HTTPStatus.OK, INDEX_PATH.read_bytes(), "text/html; charset=utf-8")
        if path == "/api/state":
            result = triage.load_result()
            return self._json(
                HTTPStatus.OK,
                {
                    "result": result,
                    "job": JOB.snapshot(),
                    "replies_read": load_replies_read(),
                    "review_archives": reply_review_archives(result),
                    "auto_merge": auto_merge.load_state(),
                    "pr_poll": PR_POLLER.snapshot(),
                },
            )
        if path == "/api/issues":
            return self._json(HTTPStatus.OK, issues_payload())
        if path == "/api/review-sessions":
            return self._json(HTTPStatus.OK, {"sessions": review_sessions.find_review_sessions()})
        if path == "/api/projects":
            refresh = parse_qs(urlsplit(self.path).query).get("refresh") == ["1"]
            try:
                # PR_POLLER keeps the PR states fresh; a plain load fetches only PRs not cached yet.
                tree = projects.load_with_status(max_age_s=0 if refresh else math.inf)
                projects.write_pages(tree)
            except projects.ProjectError as exc:
                return self._json(HTTPStatus.OK, {"error": str(exc), "error_kind": "project"})
            except triage.TriageError as exc:
                return self._json(HTTPStatus.OK, {"error": str(exc), "error_kind": "github"})
            return self._json(
                HTTPStatus.OK,
                {
                    "tree": projects.tree_json(tree),
                    "sessions": review_sessions.find_project_sessions(),
                    "prepare": PREPARE.snapshot(),
                    "read_runs": sorted(load_read_runs()),
                    "build_slots": build_slot.status(),
                    "keep_awake": KEEP_AWAKE.snapshot(),
                    "retro": retro_reminder(),
                    "my_prs": {str(p["number"]): {"unanswered_threads": p.get("unanswered_threads", 0), "url": p["url"], "title": p["title"]}
                               for p in ((triage.load_result() or {}).get("my_items") or [])},
                    "pr_states_at": projects.pr_states_fetched_at(),
                    "pr_poll": PR_POLLER.snapshot(),
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                },
            )
        if path == "/api/retro":
            week = (parse_qs(urlsplit(self.path).query).get("week") or [""])[0]
            try:
                return self._json(HTTPStatus.OK, retro_payload(week))
            except retro.RetroError as exc:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        if path == "/api/toolkit":
            days = (parse_qs(urlsplit(self.path).query).get("days") or [""])[0]
            data = toolkit.inventory(days=int(days) if days.isdigit() else toolkit.USAGE_WINDOWS[-1])
            data["memory_review"] = memory_review_payload()
            data["rule_review"] = rule_review_payload()
            return self._json(HTTPStatus.OK, data)
        if path == "/api/projects/svg":
            project_id = (parse_qs(urlsplit(self.path).query).get("id") or [""])[0]
            try:
                tree = projects.load_with_status()
                project = tree.projects.get(project_id)
                if project is None:
                    return self._json(HTTPStatus.NOT_FOUND, {"error": "unknown project"})
                svg = projects.render_svg(tree, project)
            except (projects.ProjectError, triage.TriageError) as exc:
                return self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
            return self._send(HTTPStatus.OK, svg.encode(), "image/svg+xml")
        self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:
        if not self._host_ok() or self.headers.get(REQUEST_HEADER) != "1":
            return self._json(HTTPStatus.FORBIDDEN, {"error": "forbidden"})
        length = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self._json(HTTPStatus.BAD_REQUEST, {"error": "bad json"})

        if self.path == "/api/refresh":
            sources = ["assigned"] + (["reviewed"] if body.get("includeReviewed") else [])
            started = JOB.start(sources, bool(body.get("forceAnnotate")))
            # Recheck auto-merge now, e.g. after the laptop slept and main moved on.
            WATCHER.wake()
            return self._json(HTTPStatus.ACCEPTED if started else HTTPStatus.CONFLICT, JOB.snapshot())

        if self.path == "/api/issues/refresh":
            ISSUE_JOB.start(reclassify=bool(body.get("reclassify")), retry_failed=True)
            return self._json(HTTPStatus.ACCEPTED, issues_payload())

        if self.path == "/api/open":
            url = str(body.get("url", ""))
            if not url.startswith("https://github.com/"):
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "only GitHub URLs"})
            subprocess.run(["open", url], check=False)
            return self._json(HTTPStatus.OK, {})

        if self.path == "/api/memory/review":
            MEMORY_REVIEW.start()
            return self._json(HTTPStatus.ACCEPTED, memory_review_payload())

        if self.path == "/api/rules/review":
            RULE_REVIEW.start()
            return self._json(HTTPStatus.ACCEPTED, rule_review_payload())

        if self.path == "/api/rules/retire":
            # Retire commits to the agent config on this thread: a documented slow call of a few seconds.
            ids = body.get("ids")
            if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "ids must be a list of rule ids"})
            try:
                result = rule_review.retire(ids)
            except (rule_review.RuleReviewError, OSError, subprocess.SubprocessError) as exc:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc), **rule_review_payload()})
            return self._json(HTTPStatus.OK, {**result, **rule_review_payload()})

        if self.path == "/api/memory/archive":
            files = body.get("files")
            if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "files must be a list of names"})
            try:
                result = memory_review.archive(files)
            except (memory_review.MemoryReviewError, OSError) as exc:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return self._json(HTTPStatus.OK, {**result, **memory_review_payload()})

        if self.path == "/api/memory/promote":
            # Rule and skill changes to AGENTS.md or skills/ go to the background job; the
            # rest, and any memory listed in `session`, each get an interactive session prompt.
            files, session = body.get("files"), body.get("session", [])
            if (not isinstance(files, list) or not all(isinstance(f, str) for f in files)
                    or not isinstance(session, list) or not all(isinstance(f, str) for f in session)):
                return self._json(HTTPStatus.BAD_REQUEST, {"error": "files and session must be lists of names"})
            try:
                entries = memory_review.promote_entries(files)
                job_now = PROMOTE.running(PromoteJobs.KEY)
                in_job = [f for f in files if job_now and f in job_now.get("files", [])]
                live = [f for f, x in _memory_sessions().items() if f in files and x.get("state") in ("running", "waiting")]
                if in_job or live:
                    raise memory_review.MemoryReviewError(
                        f"already being promoted: {', '.join(in_job + live)}; wait for it, or open its session")
                interactive = [e["file"] for e in entries if not memory_review.runs_in_background(e) or e["file"] in session]
                background = [e["file"] for e in entries if e["file"] not in interactive]
                # One session per memory: each is reviewed, approved, and archived on its own.
                prompts = [{"file": f, "prompt": memory_review.promote_prompt([f])} for f in interactive]
                job = PROMOTE.start(background) if background else None
            except (memory_review.MemoryReviewError, OSError, json.JSONDecodeError) as exc:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return self._json(HTTPStatus.OK, {"job": job, "prompts": prompts, "background": background,
                                              "interactive": interactive, **memory_review_payload()})

        if self.path == "/api/copy":
            subprocess.run(["pbcopy"], input=str(body.get("text", "")), text=True, check=False)
            return self._json(HTTPStatus.OK, {})

        if self.path == "/api/replies/read":
            marks = mark_reply_read(str(body.get("url", "")), str(body.get("reply_at", "")))
            return self._json(HTTPStatus.OK, {"replies_read": marks})

        if self.path == "/api/runs/read":
            marks = load_read_runs()
            report = str(body.get("report", ""))
            if body.get("read"):
                marks[report] = datetime.now(timezone.utc).isoformat()
            else:
                marks.pop(report, None)
            save_read_runs(marks)
            return self._json(HTTPStatus.OK, {"read_runs": sorted(marks)})

        if self.path == "/api/auto-merge":
            url = str(body.get("url", ""))
            result = triage.load_result() or {}
            mine = {p["url"]: p for p in result.get("my_items", [])}
            if body.get("enabled"):
                if url not in mine:
                    return self._json(HTTPStatus.BAD_REQUEST, {"error": "not one of my PRs"})
                if mine[url]["approval"] != "approved":
                    return self._json(HTTPStatus.BAD_REQUEST, {"error": "the PR is not approved"})
                if mine[url]["unresolved_threads"]:
                    return self._json(HTTPStatus.BAD_REQUEST, {"error": "resolve all review threads first"})
                state = auto_merge.request(url, mine[url]["number"], mine[url]["title"])
            else:
                state = auto_merge.cancel(url)
            WATCHER.wake()
            return self._json(HTTPStatus.OK, {"auto_merge": state})

        if self.path == "/api/projects/prepare":
            try:
                job = PREPARE.start(str(body.get("project", "")), str(body.get("item", "")))
            except projects.ProjectError as exc:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return self._json(HTTPStatus.ACCEPTED, job)

        if self.path == "/api/claude-cli/update":
            try:
                return self._json(HTTPStatus.ACCEPTED, {"claude_cli": CLI.start()})
            except RuntimeError as exc:
                return self._json(HTTPStatus.CONFLICT, {"error": str(exc), "claude_cli": CLI.status()})

        if self.path in ("/api/retro/start", "/api/retro/decide", "/api/retro/close"):
            week = str(body.get("week", ""))
            try:
                if self.path == "/api/retro/start":
                    RETRO.start(week, bool(body.get("redraft")))
                elif self.path == "/api/retro/decide":
                    retro.decide(week, str(body.get("kind", "")), str(body.get("id", "")), body.get("value"))
                else:
                    retro.close(week, none_chosen=bool(body.get("none_chosen")))
                return self._json(HTTPStatus.OK, retro_payload(week))
            except retro.RetroError as exc:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        if self.path in ("/api/projects/create", "/api/projects/adopt"):
            PROJECT_CREATE_LOCK.acquire()
            try:
                if self.path == "/api/projects/create":
                    numbers = body.get("issues") or []
                    if not isinstance(numbers, list):
                        raise projects.ProjectError("'issues' must be a list of issue numbers")
                    path = projects.create_project(
                        str(body.get("id", "")).strip(),
                        str(body.get("title", "")).strip(),
                        str(body.get("doc", "")).strip() or None,
                        str(body.get("parent", "")).strip() or None,
                        repo=str(body.get("repo", "")).strip() or None,
                        issues=numbers,
                    )
                else:
                    path = projects.adopt_suggestion(str(body.get("id", "")))
                project_id = path.name[: -len(projects.PROJECT_SUFFIX)]
                projects.write_pages(projects.load_with_status())
            except (projects.ProjectError, triage.TriageError) as exc:
                return self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            finally:
                PROJECT_CREATE_LOCK.release()
            return self._json(HTTPStatus.OK, {"id": project_id, "path": str(path)})

        self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})


def main() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    triage.DATA_DIR.mkdir(exist_ok=True)
    PID_PATH.write_text(str(os.getpid()))
    WATCHER.start()
    KEEP_AWAKE.start()
    PR_POLLER.start()

    def stop(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    print(f"Work Hub at http://localhost:{PORT}  (Ctrl-C to stop)", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if PID_PATH.exists() and PID_PATH.read_text() == str(os.getpid()):
            PID_PATH.unlink()


if __name__ == "__main__":
    main()
