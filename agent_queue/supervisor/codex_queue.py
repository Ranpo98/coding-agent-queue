"""The queue supervisor: scheduling, admission, result checks, one retry and the service pause.

CodexQueue is a library class. A host process creates it and drives the loop by calling cycle() repeatedly;
in my own setup the lead session is that host, and it is not part of this repository.
agent_queue/demo/queue_demo.py is the example of driving the loop. The command line below only registers and inspects
tasks (add, list, defer, health, pickup, cancel, resume); it does not start the loop or any worker."""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta
from pathlib import Path, PureWindowsPath

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT / "tools"), str(PROJECT / "supervisor")]

import capacity_pause
import execution
import platform_support
import protected_paths
from codex_processes import ProcessInfo, WindowsProcesses, protected_processes
import codex_queue_health as health
from common import TZ, atomic_json, now, read_json

# Deferred tasks wait in a list and enter the queue, in order, when the queue is empty.
# A nonzero worker exit normally gets one delayed retry.
DEFERRED = "codex_deferred.json"
RETRY_AFTER = 15 * 60
STUCK_FEED = 10 * 60    # Return a deferred item to pending if it stays in the middle of queueing too long after the supervisor stopped.
# Read the parallel task limit from codex_queue_settings.json in the state folder.
# Default to one task if the settings file is missing. Before starting a second, check memory: a task can use
# a lot of it, so wait when free physical memory is below 15% or committed memory exceeds 92%.
# Parallel tasks must use separate directories so they do not edit the same files.
SETTINGS = "codex_queue_settings.json"
DEFAULT_PARALLEL = 1
MAX_PARALLEL = 3
MEMORY_LIMITS = {"minimum_available_physical_memory_percentage": 15.0, "maximum_committed_memory_percentage": 92.0}
RESUME_NOTE = ("(queue retry: this task failed partway through the previous attempt ({why}). "
               "Files already in the directory are partial output from the previous attempt. Review them first, keep completed parts, and finish the remaining work; the original requirement follows.)\n\n")

_locks = {}
_locks_guard = threading.Lock()


def executable(word):
    return PureWindowsPath(word).name.lower()


def is_exec(argv, require_model=False):
    if not argv or executable(argv[0]) not in {"codex", "codex.exe"}:
        return False
    args = list(argv[1:])
    while args and args[0] in {"-C", "--cd", "-c", "--config", "-m", "--model"}:
        args = args[2:]
    if not args or args[0] != "exec":
        return False
    options = args[1:]
    for index, word in enumerate(options):
        if word in {"--", "-"}:
            options = options[:index]
            break
    return not require_model or any(word in {"-m", "--model"} or word.startswith("--model=") for word in options)


def queue_process(info, patrol=False):
    """A `codex exec` process. The patrol only counts one started with a model option (-m/--model)."""
    return info.name.lower() in {"codex", "codex.exe"} and is_exec(info.argv, require_model=patrol)


def queue_settings(directory):
    """{"parallel": 1~MAX_PARALLEL, memory threshold...}: if there is no settings file or it cannot be read, parallel defaults to 1."""
    try:
        data = read_json(Path(directory) / SETTINGS, {}) or {}
    except (OSError, ValueError):  # Fall back to one task at a time when settings are corrupt.
        data = {}
    if not isinstance(data, dict):
        data = {}
    try:
        parallel = int(data.get("parallel", DEFAULT_PARALLEL))
    except (TypeError, ValueError, OverflowError):
        parallel = DEFAULT_PARALLEL
    limits = {}
    for key, value in MEMORY_LIMITS.items():
        try:
            limits[key] = float(data.get(key, value))
        except (TypeError, ValueError, OverflowError):
            limits[key] = value
    return {"parallel": max(1, min(MAX_PARALLEL, parallel)), **limits}


def memory_status():
    """{"available_physical_memory_percentage", "committed_memory_percentage"} from the Windows GlobalMemoryStatusEx call.

    Returns None where that call is unavailable (any other OS) or fails; hold_reason then never starts a second worker."""
    try:
        import ctypes

        class Status(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong), ("ullTotalPhys", ctypes.c_ulonglong),
                        ("ullAvailPhys", ctypes.c_ulonglong), ("ullTotalPageFile", ctypes.c_ulonglong),
                        ("ullAvailPageFile", ctypes.c_ulonglong), ("ullTotalVirtual", ctypes.c_ulonglong),
                        ("ullAvailVirtual", ctypes.c_ulonglong), ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        status = Status()
        status.dwLength = ctypes.sizeof(Status)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return None
        return {"available_physical_memory_percentage": round(100.0 * status.ullAvailPhys / status.ullTotalPhys, 1),
                "committed_memory_percentage": round(100.0 * (status.ullTotalPageFile - status.ullAvailPageFile) / status.ullTotalPageFile, 1)}
    except (AttributeError, OSError, ValueError, ZeroDivisionError):
        return None


def same_folder(a, b):
    a, b = Path(a).resolve(), Path(b).resolve()
    return a == b or a in b.parents or b in a.parents


def time_reached(stamp, clock=None):
    """True when an ISO time (or none) has come."""
    if not stamp:
        return True
    when = datetime.fromisoformat(stamp)
    return (when if when.tzinfo else when.replace(tzinfo=TZ)) <= (clock or datetime.now(TZ))  # no zone given = local time zone


def identity(info):
    return info.pid, info.created


def saved_process(value):
    return ProcessInfo(**{**value, "argv": tuple(value["argv"]) if value.get("argv") is not None else None})


class CodexQueue:
    CLEANUP_RECHECK = 30
    def __init__(self, directory, add_notice=None, processes=None, memory=None):
        self.directory = Path(directory).resolve()
        self.memory = memory or memory_status
        self.path = self.directory / "codex_queue.json"
        self.add_notice = add_notice
        self.closing = threading.Event()
        self.processes = processes or WindowsProcesses()
        self.children = {}
        with _locks_guard:
            self.lock = _locks.setdefault(str(self.directory).casefold(), threading.RLock())

    @contextmanager
    def transaction(self):
        protected_paths.refuse_protected_target(self.directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        with self.lock, protected_paths.open_write((self.directory / ".codex-queue.lock"), "a+b") as handle:
            deadline = time.monotonic() + 10
            while True:
                try:
                    platform_support.try_lock(handle)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("The Codex queue is being updated; please try again shortly")
                    time.sleep(.02)
            try:
                yield
            finally:
                platform_support.unlock(handle)

    def read(self):
        if not self.path.exists():
            return {"tasks": [], "notices": []}
        return json.loads(self.path.read_text(encoding="utf-8-sig"))

    def save(self, state):
        atomic_json(self.path, state)

    def notice(self, state, kind, text, **extra):
        state["notices"].append({"id": uuid.uuid4().hex, "kind": kind, "text": text, **extra})

    def flush_notices(self):
        if self.add_notice is None:
            return
        with self.transaction():
            for notice in self.read()["notices"]:
                extra = {k: v for k, v in notice.items() if k not in {"id", "kind", "text"}}
                self.add_notice(notice["kind"], notice["text"], title="Codex queue", **extra)
                state = self.read()
                state["notices"] = [row for row in state["notices"] if row["id"] != notice["id"]]
                self.save(state)

    def add(self, requirement, purpose, cwd, by="lead"):
        if capacity_pause.stopped(self.directory):
            raise RuntimeError("Worker service is paused; review its status and resume the queue explicitly")
        requirement, cwd = Path(requirement).resolve(), Path(cwd).resolve()
        data = requirement.read_bytes()
        data.decode("utf-8-sig")
        if not cwd.is_dir():
            raise ValueError(f"Working directory missing: {cwd}")
        task = self.new_task(requirement, data, purpose, cwd, by)
        with self.transaction():
            state = self.read()
            state["tasks"].append(task)
            self.save(state)
        return task

    def new_task(self, requirement, data, purpose, cwd, by):
        task_id = uuid.uuid4().hex[:16]
        folder = self.directory / "codex_queue_output" / task_id
        return {"id": task_id, "purpose": purpose, "requirement": str(requirement),
                "md5": hashlib.md5(data).hexdigest(), "cwd": str(cwd), "output": str(folder / "result.md"),
                "by": by, "queued_at": now(), "status": "queued", "started_at": None, "finished_at": None,
                "picked_up_at": None, "picked_up_by": None,
                "pid": None, "created": None, "summary": "", "members": [], "remaining": [], "cleanup_pending": False,
                "job": "Local\\AgentQueueCodex-" + uuid.uuid4().hex}

    def retry(self, state, task, why, paused=False):
        """Requeue a service pause for manual resume, or delay one ordinary failure retry."""
        if task.get("retried_as") or (task.get("retry_of") and not paused):
            return None
        try:
            data = Path(task["requirement"]).read_bytes()
        except OSError as error:
            self.notice(state, "failed", f"task {task['id']} could not be retried after it failed because the requirement file could not be read: {error}")
            return None
        if hashlib.md5(data).hexdigest() != task["md5"]:
            self.notice(state, "action", f"task {task['id']} ({task['purpose']}) failed, but the requirement file changed after it was queued, so the retry was skipped; please check")
            return None
        again = self.new_task(task["requirement"], data, task["purpose"], task["cwd"], task.get("by") or "queue")
        if paused:
            again.update(paused_retry_of=task["id"], resume_note=RESUME_NOTE.format(why=why))
            if task.get("retry_of"):
                again["retry_of"] = task["retry_of"]
        else:
            again.update(retry_of=task["id"], resume_note=RESUME_NOTE.format(why=why),
                         not_before=(datetime.now(TZ) + timedelta(seconds=RETRY_AFTER)).isoformat())
        state["tasks"].insert(state["tasks"].index(task) + 1, again)
        task.update(retried_as=again["id"], picked_up_at=now(), picked_up_by="retry")
        self.notice(state, "action", f"task {task['id']} ({task['purpose']}) {why}, "
                                     + ("waiting for an explicit resume (new task " if paused else
                                        f"{RETRY_AFTER // 60} minutes until the retry (new task ")
                                     + f"{again['id']})")
        return again

    def pause_for_service(self, state, task):
        """Hold queued work after a service usage or access failure."""
        found = capacity_pause.problem(Path(task["output"]).parent / "run.log")
        if not found:
            return False
        line, kind = found["error_line"], found["kind"]
        capacity_pause.pause(self.directory, task["id"], kind, line)
        self.notice(state, "failed", f"Worker service reported a {kind} issue. The queue is paused; task {task['id']} ({task['purpose']}) is retained. Review the service status and resume explicitly.")
        self.retry(state, task, f"Worker service reported a {kind} issue", paused=True)
        return True

    def deferred(self):
        return read_json(self.directory / DEFERRED, {"items": []})

    def defer(self, requirement, purpose, cwd, by="lead"):
        requirement, cwd = Path(requirement).resolve(), Path(cwd).resolve()
        requirement.read_bytes().decode("utf-8-sig")
        if not cwd.is_dir():
            raise ValueError(f"Working directory missing: {cwd}")
        item = {"id": uuid.uuid4().hex[:12], "purpose": purpose, "requirement": str(requirement), "directory": str(cwd), "queued_by": by,
                "added_at": now(), "state": "pending"}
        with self.transaction():
            book = self.deferred()
            book["items"].append(item)
            atomic_json(self.directory / DEFERRED, book)
        return item

    def withdraw_deferred(self, item_id, why, by="lead"):
        """Withdraw only a pending deferred item (state pending); mark it withdrawn without deleting its record.
        Leave queued, scheduled, or queueing items unchanged and report an error."""
        with self.transaction():
            book = self.deferred()
            row = next((row for row in book["items"] if row["id"] == item_id), None)
            if row is None:
                raise ValueError(f"There is no matching deferred item: {item_id}")
            if row.get("state") != "pending":
                raise ValueError(f"{item_id} ({row['purpose'][:40]}) has state \"{row.get('state')}\"; only pending deferred items can be withdrawn")
            row.update(state="withdrawn", withdrawn={"at": now(), "who": by, "why": why})
            atomic_json(self.directory / DEFERRED, book)
        return row

    def feed(self):
        """When no queued task is due, none awaits cleanup and a worker slot is free, the next pending deferred item is queued."""
        path = self.directory / DEFERRED
        if self.closing.is_set() or not path.exists() or capacity_pause.stopped(self.directory):
            return None
        with self.transaction():
            tasks = self.read()["tasks"]
            # A queued retry that is not due yet should not block another slot.
            if any((task["status"] == "queued" and time_reached(task.get("not_before"))) or task.get("cleanup_pending") or task["remaining"]
                   for task in tasks):
                return None
            running = sum(task["status"] == "running" for task in tasks)
            if max(running, len(self.children)) >= queue_settings(self.directory)["parallel"]:
                return None
            book = self.deferred()
            for row in book["items"]:
                if (row.get("state") == "queued"
                        and (datetime.now(TZ) - datetime.fromisoformat(row["queue_started_at"])).total_seconds() > STUCK_FEED):
                    row.update(state="pending", note="The supervisor stopped halfway through queueing last time; returned to the pending list")
            item = next((row for row in book["items"] if row.get("state") == "pending"), None)
            if item is not None:
                item.update(state="queued", queue_started_at=now())
            atomic_json(path, book)
            if item is None:
                return None
        try:
            task = self.add(item["requirement"], item["purpose"], item["directory"], item.get("queued_by") or "deferred list")
            result = {"state": "scheduled", "task": task["id"], "queued_at": now()}
        except (OSError, ValueError, RuntimeError, UnicodeDecodeError) as error:
            result = {"state": "unschedulable", "reason": str(error)[:400], "queued_at": now()}
            if capacity_pause.stopped(self.directory):
                result = {"state": "pending", "note": "Worker service is paused; returned to the pending list: " + str(error)[:300]}
        with self.transaction():
            book = self.deferred()
            for row in book["items"]:
                if row["id"] == item["id"]:
                    row.update(result)
            atomic_json(path, book)
            if result["state"] == "unschedulable":
                state = self.read()
                self.notice(state, "failed", f"A deferred item \"{item['purpose']}\" was not added to the queue: {result['reason']}; continuing with the next item")
                self.save(state)
        return {**item, **result}

    def list(self):
        with self.transaction():
            return self.read()["tasks"]

    @staticmethod
    def remember_protected(task, result):
        protected = result.get("protected") or []
        if protected:
            task["job_protected"] = True
            saved = {(row["pid"], row["created"]): row for row in task.get("protected_members", [])}
            saved.update({identity(row): asdict(row) for row in protected})
            task["protected_members"] = list(saved.values())

    def members(self, task, snapshot):
        current = {identity(info): info for info in snapshot}
        known = {identity(saved_process(info)) for info in task["members"]}
        root = current.get((task["pid"], task["created"]))
        if root:
            known.add(identity(root))
            known.update(identity(info) for info in self.processes.descendants(root, snapshot))
        protected = protected_processes(snapshot)
        protected.update((row["pid"], row["created"]) for row in task.get("protected_members", []))
        return [info for key, info in current.items() if key in known and key not in protected]

    def stop(self, task, snapshot):
        members = self.members(task, snapshot)
        task["members"] = [asdict(info) for info in members]
        if task.get("job_protected"):
            rows = self.processes.job_members(task["job"])
            protected = protected_processes(rows)
            protected.update((row["pid"], row["created"]) for row in task.get("protected_members", []))
            self.remember_protected(task, {"protected": [row for row in rows if identity(row) in protected]})
            result = {"remaining": [row for row in rows if identity(row) not in protected], "errors": []}
        else:
            result = self.processes.stop_job(task["job"])
            self.remember_protected(task, result)
        errors = list(result["errors"])
        discovered = list(result["remaining"])
        if members:
            root = next((info for info in members if info.pid == task["pid"]), members[0])
            stopped = self.processes.stop_tree(root, members)
            errors.extend(stopped["errors"])
            discovered.extend(stopped["remaining"])
        task["members"] = [asdict(info) for info in {identity(row): row for row in [*members, *discovered]}.values()]
        after = self.processes.snapshot(scope={info["pid"] for info in task["members"]})
        remaining = self.members(task, after)
        for info in discovered:
            if self.processes.identity(info.pid) == info.created and identity(info) not in {identity(row) for row in remaining}:
                remaining.append(info)
        task["remaining"] = [asdict(info) for info in remaining]
        if task.get("job_protected"):
            owned = {identity(row) for row in members}
            task["members"] = [asdict(info) for info in remaining if identity(info) in owned]
        else:
            task["members"] = task["remaining"]
        return remaining, errors

    def cancel(self, task_id):
        with self.transaction():
            state = self.read()
            task = next((row for row in state["tasks"] if row["id"] == task_id), None)
            if task is None:
                raise ValueError(f"There is no Codex task: {task_id}")
            if task["status"] in {"done", "failed", "not_done"} and not task.get("cleanup_pending") and not task["remaining"]:
                return task
            needs_cleanup = bool(task["pid"] or task["remaining"] or task.get("cleanup_pending"))
            task.update(status="cancelled", cleanup_pending=True, summary="Cancellation recorded; verifying the process tree")
            self.save(state)
            scope = {task["pid"], *(info["pid"] for info in task["members"])}
            remaining, errors = self.stop(task, self.processes.snapshot(scope=scope)) if needs_cleanup else ([], [])
            task["cleanup_pending"] = bool(remaining or errors)
            task["finished_at"] = None if task["cleanup_pending"] else now()
            task["summary"] = self.stop_summary(remaining, errors)
            if task["cleanup_pending"]:
                task.setdefault("cleanup_since", now())
                task["cleanup_checked_at"] = now()
            else:
                task.pop("cleanup_since", None)
                task.pop("cleanup_checked_at", None)
            if remaining or errors:
                self.notice(state, "failed", f"task {task['id']} ({task['purpose']}) cancellation check: {task['summary']}")
            self.save(state)
        self.flush_notices()
        return task

    @staticmethod
    def stop_summary(remaining, errors, protected=()):
        text = "Processes are still running: " + ", ".join(str(info.pid) for info in remaining) if remaining else "All recorded processes in the tree have been confirmed exited"
        if protected:
            text += "; protected processes were skipped"
        return text + ("; " + "; ".join(errors) if errors else "")

    def refresh(self, state, snapshot):
        busy = any(task.get("cleanup_pending") for task in state["tasks"])
        for task in state["tasks"]:
            live = self.members(task, snapshot)
            task["members"] = [asdict(info) for info in live]
            if task["remaining"]:
                task["remaining"] = [asdict(info) for info in live]
                busy |= bool(live)
            child = self.children.get(task["id"])
            code = child.poll() if child else None
            if task["status"] == "running":
                if (child and code is None) or (not child and live):
                    busy = True
                    continue
                if live:
                    remaining, errors = self.stop(task, snapshot)
                    busy |= bool(remaining)
                else:
                    remaining, errors = [], []
                output = Path(task["output"])
                okay = child is not None and code == 0 and output.is_file() and not remaining and not errors
                task.update(status="done" if okay else "failed", finished_at=None if remaining or errors else now(),
                            cleanup_pending=bool(remaining or errors))
                busy |= bool(remaining or errors)
                text, read_error = None, None
                try:
                    if output.is_file():
                        text = output.read_text(encoding="utf-8-sig", errors="replace")
                except OSError as caught:
                    read_error = str(caught)
                    okay = False
                    task.update(status="failed", result_check_error=read_error, result_check_error_since=now())
                if okay or (text is not None and health.result_problem(text) and not remaining and not errors):
                    self.check_result(state, task, text)
                    if task["status"] == "done":
                        self.notice(state, "action", f"task {task['id']} ({task['purpose']}, {task.get('by') or '?'} queued it) finished: "
                                    f"{task['summary'][:200]}")
                else:
                    task["summary"] = (f"Codex exit code {code}" if child else "The task exited after supervisor restart, so its exit code is unknown")
                    if remaining or errors:
                        task["summary"] += "; " + self.stop_summary(remaining, errors)
                    elif read_error:
                        task["summary"] += "; result.md read failed: " + read_error
                    elif code == 0:
                        task["summary"] += "; no result.md file"
                    self.notice(state, "failed", f"task {task['id']} ({task['purpose']}): {task['summary']}")
                    if (child and code not in (0, None) and not remaining and not errors and not read_error
                            and self.pause_for_service(state, task)):
                        pass
                    elif (code not in (0, None) or not child) and not remaining and not errors and not read_error:
                        self.retry(state, task, f"Codex exit code {code}" if child else "interrupted by supervisor restart")
            if child and task["status"] != "running":
                result = child.close()
                self.remember_protected(task, result)
                if result["remaining"] or result["errors"]:
                    task["remaining"] = [asdict(info) for info in result["remaining"]]
                    task["members"] = task["remaining"]
                    task["cleanup_pending"] = True
                    task["finished_at"] = None
                    if task["status"] != "cancelled":
                        task["status"] = "failed"
                    task["summary"] = "Shutdown check: " + self.stop_summary(**result)
                    busy = True
                    self.notice(state, "failed", f"task {task['id']}: {task['summary']}")
                self.children.pop(task["id"])
            if task.get("cleanup_pending") and task["status"] != "running":
                stamp = now()
                task.setdefault("cleanup_since", stamp)
                checked = task.get("cleanup_checked_at")
                if checked and datetime.fromisoformat(stamp) - datetime.fromisoformat(checked) >= timedelta(seconds=self.CLEANUP_RECHECK):
                    task["cleanup_checked_at"] = stamp
                    try:
                        remaining, errors = self.stop(task, snapshot)
                    except (OSError, ValueError, RuntimeError) as error:
                        task["summary"] = f"Cleanup recheck failed: {error}"
                    else:
                        task["cleanup_pending"] = bool(remaining or errors)
                        if not task["cleanup_pending"]:
                            task["finished_at"] = stamp
                            task["summary"] += "; cleanup verified"
                            task.pop("cleanup_since", None)
                            task.pop("cleanup_checked_at", None)
                elif not checked:
                    task["cleanup_checked_at"] = stamp
        return busy

    def pickup(self, task_id, by):
        with self.transaction():
            state = self.read()
            task = next((row for row in state["tasks"] if row["id"] == task_id), None)
            if task is None:
                raise ValueError(f"There is no Codex task: {task_id}")
            if (task["status"] not in {"done", "failed", "not_done", "cancelled"} or not task.get("finished_at")
                    or task.get("cleanup_pending") or task["remaining"]):
                raise ValueError("The task has not ended and the process exited status has not been verified; pickup cannot be recorded")
            if not by.strip():
                raise ValueError("Who picked the task up must be named")
            if not task.get("picked_up_at"):
                task.update(picked_up_at=now(), picked_up_by=by.strip())
                self.save(state)
        return task

    @staticmethod
    def requirement_changed(task):
        try:
            return hashlib.md5(Path(task["requirement"]).read_bytes()).hexdigest() != task["md5"]
        except OSError:
            return True

    def check_result(self, state, task, text):
        word = (("Requirement file changed during the run" if self.requirement_changed(task) else None)
                or health.result_problem(text) or ("The result.md file is empty" if not text.strip() else None))
        task.update(summary=text[:600].strip() or "Codex exited, but result.md is empty",
                    result_checked_at=now(), result_first_line=next(iter(text.strip().splitlines()), "The result.md file is empty"),
                    result_failure_word=word)
        task.pop("result_check_error", None)
        if word:
            task["status"] = "not_done"
            self.notice(state, "failed", f"task {task['id']} ({task['purpose']}) not_done ({word}): {task['result_first_line']}")
            state.setdefault("health_alerts", []).append("result:" + task["id"])

    def health(self, error=None, scheduling=False):
        stamp = now()
        with self.transaction():
            state = self.read()
            if scheduling:
                state["last_schedule_at"] = stamp
                if error is None:
                    state["scheduler_error"] = None
                else:
                    text = f"Codex queue paused this scheduling pass: {error}"
                    previous = state.get("scheduler_error")
                    _, episode = health.record_repeat([previous] if previous else [], "failed", "Codex queue", text, stamp)
                    state.update(scheduler_error=episode, last_error={"at": stamp, "text": str(error)})
                    if episode["count"] == 1:
                        self.notice(state, "failed", text)
            for task in state["tasks"]:
                if task["status"] == "done" and not task.get("result_checked_at"):
                    try:
                        text = Path(task["output"]).read_text(encoding="utf-8-sig", errors="replace")
                    except OSError as read_error:
                        task["result_check_error"] = str(read_error)
                        task.setdefault("result_check_error_since", stamp)
                    else:
                        self.check_result(state, task, text)
            report = read_json(self.directory / "codex_patrol.json", {})
            repeats = read_json(self.directory / health.REPEATS_FILE, [])
            scheduler = state.get("scheduler_error")
            if scheduler:
                repeats = [*repeats, scheduler]
            last_error = state.get("last_error", {})
            reasons = health.issues(state["tasks"], repeats, stamp, last_error.get("text", ""), scheduler, report)
            pause = capacity_pause.stopped(self.directory)
            if pause:
                reasons.append({"id": "service_paused", "code": "service_paused", "since": pause.get("at", stamp),
                                "reason": "Worker service is unavailable; review its status and resume the queue explicitly"})
            previous_alerts = set(state.get("health_alerts", []))
            for reason in reasons:
                if reason["id"] not in {"scheduler", "service_paused"} and reason["id"] not in previous_alerts:
                    self.notice(state, "failed", reason["reason"])
            result = {"at": stamp, "status": "stuck" if reasons else "ok",
                      "since": max((row["since"] for row in reasons), key=lambda value: health.elapsed(stamp, value),
                                   default=None),
                      "reasons": reasons, "last_error": last_error, "last_schedule_at": state.get("last_schedule_at")}
            state.update(queue_health=result, health_alerts=[row["id"] for row in reasons])
            self.save(state)
            report.update(at=stamp, queue_health=result)
            atomic_json(self.directory / "codex_patrol.json", report)
        return report

    def cycle(self):
        error = None
        try:
            self.feed()
            self.tick()
        except (OSError, ValueError, RuntimeError) as caught:
            error = str(caught)
        report = self.health(error=error, scheduling=True)
        self.flush_notices()
        return report

    def tick(self):
        with self.transaction():
            state = self.read()
            if not any(task["status"] in {"queued", "running"} or task["remaining"] or task.get("cleanup_pending") for task in state["tasks"]) and not self.children:
                return
            snapshot = self.processes.snapshot()
            self.refresh(state, snapshot)
            if not self.closing.is_set():
                task = self.next_to_start(state, snapshot)
                if task:
                    self.launch(state, task)
            self.save(state)
        self.flush_notices()

    def next_to_start(self, state, snapshot):
        """The next queued task that can start; otherwise return None and record the held reason in the queue file for the operator."""
        tasks = state["tasks"]
        blocked = next((task for task in tasks if task.get("cleanup_pending") or task["remaining"]), None)
        if blocked:
            waiting = next((task for task in tasks if task["status"] == "queued" and time_reached(task.get("not_before"))), None)
            pids = ", ".join(str(row["pid"]) for row in blocked["remaining"])
            why = (f"task {blocked['id']} still has task processes running (PID {pids}); checking again" if pids
                   else f"task {blocked['id']} cleanup not yet verified; checking again")
            state["held"] = {"task": waiting["id"] if waiting else blocked["id"], "why": why, "at": now()}
            return None
        running = [task for task in tasks if task["status"] == "running"]
        owned = {(m["pid"], m["created"]) for task in running for m in task.get("members") or []}
        # First in, first out: the first due task is the only candidate, so a held task also holds those behind it.
        task = next((row for row in tasks if row["status"] == "queued" and time_reached(row.get("not_before"))), None)
        if task is None:
            state.pop("held", None)
            return None
        if any(queue_process(info) and identity(info) not in owned for info in snapshot):
            state["held"] = {"task": task["id"], "why": "A Codex process is running outside the queue", "at": now()}
            return None
        stop = capacity_pause.stopped(self.directory)
        if stop:
            state["held"] = {"task": task["id"], "why": "Worker service is paused: " + stop.get("kind", ""), "at": now()}
            return None
        why = self.hold_reason(task, running)
        if why:
            state["held"] = {"task": task["id"], "why": why, "at": now()}
            return None
        state.pop("held", None)
        return task

    def hold_reason(self, task, running):
        """Reason another task cannot start; empty string if it can."""
        settings = queue_settings(self.directory)
        if len(running) >= settings["parallel"]:
            return f"Already have {len(running)} running (parallel {settings['parallel']})"
        for other in running:
            if same_folder(task["cwd"], other["cwd"]):
                return f"Conflicts with running task {other['id']} (same directory)"
        if not running:
            return ""
        memory = self.memory()
        if memory is None:
            return "Cannot read memory state; do not start a second task"
        if memory["available_physical_memory_percentage"] < settings["minimum_available_physical_memory_percentage"]:
            return f"available_physical_memory is only {memory['available_physical_memory_percentage']}% (below {settings['minimum_available_physical_memory_percentage']:g}%); do not start a second task"
        if memory["committed_memory_percentage"] > settings["maximum_committed_memory_percentage"]:
            return f"committed_memory is {memory['committed_memory_percentage']}% (above {settings['maximum_committed_memory_percentage']:g}%); do not start a second task"
        return ""

    def launch(self, state, task):
        try:
            data = Path(task["requirement"]).read_bytes()
            if hashlib.md5(data).hexdigest() != task["md5"]:
                task.update(status="waiting_for_lead", summary="Requirement file changed after the task was queued; it was not started")
                self.notice(state, "action", f"task {task['id']} ({task['purpose']}) requirement file changed: {task['requirement']}. Please ask the lead agent to verify, cancel, and add it back to the queued tasks.")
                return
            settings = execution.codex_settings(self.directory)
            codex = execution.find_codex()
            if not codex:
                raise FileNotFoundError("Codex executable not found on this computer")
            output = Path(task["output"])
            protected_paths.refuse_protected_target(output)
            protected_paths.refuse_protected_target(output.parent)
            output.parent.mkdir(parents=True, exist_ok=True)
            stdin_path = output.parent / "requirement_snapshot.md"
            protected_paths.refuse_protected_target(stdin_path)
            stdin_path.write_bytes(task["resume_note"].encode("utf-8") + data if task.get("resume_note") else data)
            # The worker writes only into its own task folder (a read-only sandbox could not hand results back).
            command = [codex, "exec", *execution.codex_flags(settings), "--ephemeral", "--skip-git-repo-check",
                       "--sandbox", "workspace-write", "-C", task["cwd"], "-o", str(output), "-"]
            if self.closing.is_set():
                raise RuntimeError("The supervisor is shutting down; no task was started")
            environment = execution.worker_environment(task["cwd"])
            child = self.processes.start(command, stdin_path, Path(task["cwd"]), output.parent / "run.log", task["job"],
                                         env=environment)
            self.children[task["id"]] = child
            if self.closing.is_set():
                raise RuntimeError("The supervisor is shutting down; cancelling this launch")
            created = self.processes.identity(child.pid)
            if created is None:
                raise RuntimeError("The new process has already exited; its identity could not be recorded")
            root = next((row for row in self.processes.snapshot(scope={child.pid})
                         if row.pid == child.pid and row.created == created), None)
            if root is None:
                raise RuntimeError("The new process identity cannot verify as safe; it was not marked running")
            task.update(status="running", started_at=now(), pid=child.pid, created=created,
                        settings=settings, members=[asdict(root)], summary="")
            self.save(state)
        except (OSError, ValueError, RuntimeError) as error:
            child = self.children.pop(task["id"], None)
            if child:
                result = child.close()
                self.remember_protected(task, result)
                task["remaining"] = [asdict(info) for info in result["remaining"]]
                task["members"] = task["remaining"]
                task["cleanup_pending"] = bool(result["remaining"] or result["errors"])
                if task["cleanup_pending"]:
                    error = RuntimeError(f"{error}; " + self.stop_summary(**result))
            task.update(status="failed", finished_at=None if task.get("cleanup_pending") else now(), summary=f"Could not start: {error}")
            self.notice(state, "failed", f"task {task['id']} ({task['purpose']}): {task['summary']}")

    def patrol(self):
        try:
            self._patrol()
        except (OSError, ValueError, RuntimeError) as error:
            with self.transaction():
                report = read_json(self.directory / "codex_patrol.json", {})
                stamp = now()
                if report.get("patrol_error") != str(error) or not report.get("patrol_error_since"):
                    report["patrol_error_since"] = stamp
                report.update(patrol_at=stamp, patrol_error=str(error))
                atomic_json(self.directory / "codex_patrol.json", report)
            self.health()
            self.flush_notices()
            raise
        return self.health()

    def _patrol(self):
        with self.transaction():
            state = self.read()
            snapshot = self.processes.snapshot()
            owned = {identity(info) for task in state["tasks"] if task["status"] == "running"
                     for info in self.members(task, snapshot)}
            found = [info for info in snapshot if queue_process(info, patrol=True)]
            stamp = now()
            report = {"at": stamp, "patrol_at": stamp, "snapshot_at": stamp,
                      "found": [asdict(info) for info in found], "stopped": []}
            for info in found:
                if identity(info) in owned or self.processes.identity(info.pid) != info.created:
                    continue
                tree = self.processes.descendants(info, snapshot)
                if any(identity(child) in owned for child in tree):
                    self.notice(state, "failed", f"Script outside the queue, PID {info.pid} contains a running queue process; it was left running for the lead agent to check")
                    continue
                self.notice(state, "failed", f"Found a Codex background task outside the queue, PID {info.pid} ({info.name}), stopping its process tree")
                self.save(state)
                result = self.processes.stop_tree(info, tree)
                report["stopped"].append({"pid": info.pid, "remaining": [asdict(row) for row in result["remaining"]], "errors": result["errors"]})
                self.notice(state, "failed", f"task outside the queue, PID {info.pid}: " + self.stop_summary(**result))
            atomic_json(self.directory / "codex_patrol.json", report)
            self.save(state)
        self.flush_notices()
        return report

    def close(self):
        self.closing.set()
        if not self.lock.acquire(timeout=15):
            raise RuntimeError("Queue startup has not returned; new Codex tasks are blocked and the shutdown check is not done")
        errors = []
        try:
            for task_id, child in list(self.children.items()):
                task_errors = []
                try:
                    self.cancel(task_id)
                except (OSError, ValueError, RuntimeError) as error:
                    task_errors.append(str(error))
                try:
                    result = child.close()
                except (OSError, ValueError, RuntimeError) as error:
                    errors.append(f"{task_id}: Job shutdown failed: {error}")
                    continue
                result = {"remaining": result["remaining"], "errors": [*task_errors, *result["errors"]]}
                try:
                    with self.transaction():
                        state = self.read()
                        task = next(row for row in state["tasks"] if row["id"] == task_id)
                        task.update(status="cancelled", remaining=[asdict(row) for row in result["remaining"]],
                                    cleanup_pending=bool(result["remaining"] or result["errors"]),
                                    summary=self.stop_summary(**result))
                        task["members"] = task["remaining"]
                        task["finished_at"] = None if task["cleanup_pending"] else now()
                        self.save(state)
                except (OSError, ValueError, RuntimeError) as error:
                    errors.append(f"{task_id}: shutdown state was not saved: {error}")
                if result["remaining"] or result["errors"]:
                    errors.append(f"{task_id}: " + self.stop_summary(**result))
                self.children.pop(task_id, None)
        finally:
            self.lock.release()
        if errors:
            raise RuntimeError("; ".join(errors))


def main(argv=None, directory=None):
    parser = argparse.ArgumentParser(description="Register, list, cancel and resume tasks of the Codex queue supervisor "
                                     "(this does not run the loop)")
    sub = parser.add_subparsers(dest="command", required=True)
    add = sub.add_parser("add")
    add.add_argument("requirement_file", type=Path)
    add.add_argument("--purpose", required=True)
    add.add_argument("--directory", required=True, type=Path)
    add.add_argument("--by", default="lead")
    sub.add_parser("list")
    later = sub.add_parser("defer", help="Add a deferred item; the supervisor queues deferred items in order when the queue is empty")
    later.add_argument("requirement_file", type=Path)
    later.add_argument("--purpose", required=True)
    later.add_argument("--directory", required=True, type=Path)
    later.add_argument("--by", default="lead")
    sub.add_parser("deferred-list", help="List deferred items")
    withdraw = sub.add_parser("withdraw-deferred", help="Mark a pending deferred item withdrawn (keep its record)")
    withdraw.add_argument("id")
    withdraw.add_argument("--why", required=True)
    withdraw.add_argument("--by", default="lead")
    sub.add_parser("health", help="Read task and notice records to update the queue health; do not patrol or stop processes")
    pickup = sub.add_parser("pickup")
    pickup.add_argument("id")
    pickup.add_argument("--who", required=True)
    cancel = sub.add_parser("cancel")
    cancel.add_argument("id")
    resume = sub.add_parser("resume", help="Resume after the operator reviews the worker service status")
    resume.add_argument("--by", required=True)
    args = parser.parse_args(argv)
    queue = CodexQueue(directory or PROJECT / "_state" / "queue")
    try:
        if args.command == "add":
            result = queue.add(args.requirement_file, args.purpose, args.directory, args.by)
        elif args.command == "pickup":
            result = queue.pickup(args.id, args.who)
        elif args.command == "defer":
            result = queue.defer(args.requirement_file, args.purpose, args.directory, args.by)
        elif args.command == "deferred-list":
            result = queue.deferred()["items"]
        elif args.command == "withdraw-deferred":
            result = queue.withdraw_deferred(args.id, args.why, args.by)
        elif args.command == "health":
            result = queue.health()
        elif args.command == "cancel":
            result = queue.cancel(args.id)
        elif args.command == "resume":
            result = capacity_pause.resume(queue.directory, args.by)
        else:
            result = queue.list()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 1 if isinstance(result, dict) and (result.get("remaining") or result.get("cleanup_pending")) else 0
    except (OSError, ValueError, RuntimeError) as error:
        print(json.dumps({"error": str(error)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    if os.name == "nt" and not sys.flags.utf8_mode:
        raise SystemExit(subprocess.call([sys.executable, "-X", "utf8", __file__, *sys.argv[1:]],
                                         env={**os.environ, "PYTHONUTF8": "1"}, **platform_support.no_window()))
    raise SystemExit(main())
