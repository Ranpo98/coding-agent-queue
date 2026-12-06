"""A portable process backend for the offline demo.

The Windows scheduler supervises workers with job objects (supervisor/codex_processes.py). This class offers the same
small interface with plain subprocesses, so the scheduler can run offline on other platforms.
It only knows about processes it started, plus rows a fault drill injects to imitate a foreign agent.
"""
import os
import subprocess
import sys
import time

from codex_processes import ProcessInfo, WindowsProcesses


class LocalChild:
    def __init__(self, backend, process, job):
        self.backend, self.process, self.job = backend, process, job
        self.pid = process.pid
        self.closed = None

    def poll(self):
        return self.process.poll()

    def close(self):
        if self.closed is None:
            self.closed = self.backend.stop_job(self.job)
        return self.closed


class LocalProcesses:
    def __init__(self):
        self.children = {}   # pid: (ProcessInfo, Popen, job name)
        self.foreign = {}    # pid: ProcessInfo, injected by a drill
        self.stopped_foreign = []
        self.started = []    # (job name, command) of every start, for assertions

    descendants = staticmethod(WindowsProcesses.descendants)

    def _alive(self):
        return {pid: row for pid, row in self.children.items() if row[1].poll() is None}

    def snapshot(self, scope=None):
        rows = [row[0] for row in self._alive().values()] + list(self.foreign.values())
        return [row for row in rows if scope is None or row.pid in scope]

    def identity(self, pid):
        row = self._alive().get(pid)
        if row:
            return row[0].created
        foreign = self.foreign.get(pid)
        return foreign.created if foreign else None

    def start(self, command, stdin_path, cwd, log, name, *, env=None):
        """env is the complete environment, as for WindowsProcesses.start."""
        argv = [sys.executable, *command] if str(command[0]).endswith(".py") else list(command)
        with open(stdin_path, "rb") as stdin, open(log, "ab") as out:
            process = subprocess.Popen(argv, stdin=stdin, stdout=out, stderr=subprocess.STDOUT, cwd=str(cwd), env=env)
        info = ProcessInfo(process.pid, os.getpid(), "demo-worker", time.time_ns(), tuple(str(word) for word in command))
        self.children[process.pid] = (info, process, name)
        self.started.append((name, tuple(str(word) for word in command)))
        return LocalChild(self, process, name)

    def inject_foreign(self, pid, argv, name="codex.exe"):
        """Pretend an agent that the supervisor did not start is running."""
        info = ProcessInfo(pid, 1, name, time.time_ns(), tuple(argv))
        self.foreign[pid] = info
        return info

    def _stop(self, pid):
        row = self.children.get(pid)
        if row and row[1].poll() is None:
            row[1].terminate()
            try:
                row[1].wait(timeout=5)
            except subprocess.TimeoutExpired:
                row[1].kill()
                row[1].wait(timeout=5)

    def stop_job(self, name):
        for pid, row in list(self.children.items()):
            if row[2] == name:
                self._stop(pid)
        return {"remaining": [], "errors": []}

    def job_members(self, name):
        return [row[0] for row in self._alive().values() if row[2] == name]

    def stop_tree(self, root, members=()):
        for info in [root, *members]:
            if info.pid in self.foreign:
                self.stopped_foreign.append(info.pid)
                del self.foreign[info.pid]
            else:
                self._stop(info.pid)
        return {"remaining": [], "errors": []}
