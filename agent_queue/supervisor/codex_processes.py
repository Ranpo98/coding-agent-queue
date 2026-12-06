"""Windows process identity, process tree verification, and the task Job object tied to supervisor shutdown."""
import ctypes
import subprocess
import time
from ctypes import wintypes
from dataclasses import dataclass, replace
from pathlib import Path

import platform_support
import protected_paths

@dataclass(frozen=True)
class ProcessInfo:
    pid: int
    ppid: int
    name: str
    created: int
    argv: tuple[str, ...] | None = None


def protected_processes(snapshot):
    protected = set()
    for row in snapshot:
        if row.name.lower() != "codex.exe":
            continue
        args = list(row.argv or ())[1:]
        while args and args[0] in {"-C", "--cd", "-c", "--config", "-m", "--model"}:
            args = args[2:]
        if args and args[0] == "exec":
            continue
        protected.add((row.pid, row.created))
        protected.update((child.pid, child.created) for child in WindowsProcesses.descendants(row, snapshot))
    return protected


class _UnicodeString(ctypes.Structure):
    _fields_ = [("Length", wintypes.USHORT), ("MaximumLength", wintypes.USHORT), ("Buffer", ctypes.c_void_p)]


class _BasicLimits(ctypes.Structure):
    _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong), ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]


class _IoCounters(ctypes.Structure):
    _fields_ = [(name, ctypes.c_ulonglong) for name in (
        "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
        "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", _BasicLimits), ("IoInfo", _IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t)]


_CANDIDATES = {"codex.exe"}  # processes whose command line is read, to tell codex exec from interactive Codex
_QUERY, _SYNC, _TERMINATE = 0x1000, 0x100000, 1
_JOB_QUERY, _JOB_SET, _JOB_TERMINATE, _KILL_ON_CLOSE = 4, 2, 8, 0x2000


class WindowsProcesses:
    def __init__(self):
        if not platform_support.WINDOWS:
            raise OSError("Codex queue process management requires Windows")
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.nt = ctypes.WinDLL("ntdll")
        self.shell = ctypes.WinDLL("shell32", use_last_error=True)
        self._bind(self.kernel, "OpenProcess", [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE)
        self._bind(self.kernel, "CloseHandle", [wintypes.HANDLE], wintypes.BOOL)
        self._bind(self.kernel, "GetProcessTimes", [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4, wintypes.BOOL)
        self._bind(self.kernel, "WaitForSingleObject", [wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD)
        self._bind(self.kernel, "TerminateProcess", [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL)
        self._bind(self.kernel, "CreateJobObjectW", [ctypes.c_void_p, wintypes.LPCWSTR], wintypes.HANDLE)
        self._bind(self.kernel, "OpenJobObjectW", [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR], wintypes.HANDLE)
        self._bind(self.kernel, "SetInformationJobObject", [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD], wintypes.BOOL)
        self._bind(self.kernel, "QueryInformationJobObject",
                   [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)], wintypes.BOOL)
        self._bind(self.kernel, "AssignProcessToJobObject", [wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL)
        self._bind(self.kernel, "IsProcessInJob", [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)], wintypes.BOOL)
        self._bind(self.kernel, "TerminateJobObject", [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL)
        self._bind(self.kernel, "LocalFree", [ctypes.c_void_p], ctypes.c_void_p)
        self._bind(self.nt, "NtQueryInformationProcess",
                   [wintypes.HANDLE, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)], wintypes.LONG)
        self._bind(self.nt, "NtResumeProcess", [wintypes.HANDLE], wintypes.LONG)
        self._bind(self.shell, "CommandLineToArgvW", [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)], ctypes.POINTER(wintypes.LPWSTR))

    @staticmethod
    def _bind(library, name, args, result):
        function = getattr(library, name)
        function.argtypes, function.restype = args, result

    def _close(self, handle):
        if not self.kernel.CloseHandle(handle):
            raise ctypes.WinError(ctypes.get_last_error())

    def _open(self, pid, rights=_QUERY | _SYNC):
        handle = self.kernel.OpenProcess(rights, False, pid)
        if not handle:
            error = ctypes.get_last_error()
            if error in (87, 1168):
                return None
            raise ctypes.WinError(error)
        return handle

    def _times(self, handle):
        times = [wintypes.FILETIME() for _ in range(4)]
        if not self.kernel.GetProcessTimes(handle, *(ctypes.byref(value) for value in times)):
            raise ctypes.WinError(ctypes.get_last_error())
        return tuple((value.dwHighDateTime << 32) | value.dwLowDateTime for value in times[:2])

    def _alive(self, handle):
        status = self.kernel.WaitForSingleObject(handle, 0)
        if status == 0:
            return False
        if status == 258:
            return True
        raise ctypes.WinError(ctypes.get_last_error())

    def identity(self, pid):
        handle = self._open(pid)
        if handle is None:
            return None
        try:
            return self._times(handle)[0] if self._alive(handle) else None
        finally:
            self._close(handle)

    def _open_row(self, row, rights=_QUERY | _SYNC):
        handle = self._open(row.pid, rights)
        if handle is None:
            return None
        try:
            if self._times(handle)[0] == row.created and self._alive(handle):
                return handle
        except OSError:
            self._close(handle)
            raise
        self._close(handle)
        return None

    def _argv(self, row):
        handle = self._open_row(row)
        if handle is None:
            return None
        try:
            required = wintypes.ULONG()
            self.nt.NtQueryInformationProcess(handle, 60, None, 0, ctypes.byref(required))
            if not required.value:
                if not self._alive(handle):
                    return None
                raise OSError(f"unable to read process {row.pid} command-line length")
            buffer = ctypes.create_string_buffer(required.value)
            status = self.nt.NtQueryInformationProcess(handle, 60, buffer, len(buffer), ctypes.byref(required))
            if status < 0:
                if not self._alive(handle):
                    return None
                raise OSError(f"unable to read process {row.pid} command line, NTSTATUS 0x{status & 0xffffffff:08x}")
            value = _UnicodeString.from_buffer(buffer)
            start, pointer = ctypes.addressof(buffer), value.Buffer or 0
            if not value.Length or value.Length % 2 or not (start <= pointer and pointer + value.Length <= start + len(buffer)):
                raise OSError(f"Process {row.pid} command-line data is invalid")
            command = ctypes.wstring_at(pointer, value.Length // 2)
            count = ctypes.c_int()
            argv = self.shell.CommandLineToArgvW(command, ctypes.byref(count))
            if not argv:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                return tuple(argv[i] for i in range(count.value))
            finally:
                if self.kernel.LocalFree(argv):
                    raise ctypes.WinError(ctypes.get_last_error())
        finally:
            self._close(handle)

    def snapshot(self, scope=None):
        table = platform_support._process_table()
        if not table:
            raise OSError("Read failed: unable to read the Windows process table")
        if scope is not None:
            scope = set(scope)
            while True:
                expanded = scope | {pid for pid, ppid, _ in table if ppid in scope}
                if expanded == scope:
                    break
                scope = expanded
            table = [row for row in table if row[0] in scope]
        rows = []
        for pid, ppid, name in table:
            candidate = name.lower() in _CANDIDATES
            try:
                created = self.identity(pid) if candidate else platform_support._created(pid)
                if not created:
                    continue
                row = ProcessInfo(pid, ppid, name, created)
                if candidate:
                    argv = self._argv(row)
                    if argv is None:
                        continue
                    row = replace(row, argv=argv)
            except PermissionError as error:
                # Other processes that cannot be opened are skipped above (no creation time). An inaccessible
                # codex.exe could still be codex exec, so the snapshot fails and the queue keeps waiting.
                raise PermissionError(error.errno, f"Cannot open process {pid} ({name}); no way to tell whether it is "
                                      "codex exec, so no new worker is started", None, getattr(error, "winerror", None)) from error
            rows.append(row)
        return rows

    @staticmethod
    def descendants(root, snapshot):
        current = next((row for row in snapshot if row.pid == root.pid), None)
        if current is None or current.created != root.created:
            return []
        found, parents, seen = [], [root], {root.pid}
        for parent in parents:
            for row in snapshot:
                if row.pid not in seen and row.ppid == parent.pid and row.created >= parent.created:
                    found.append(row)
                    parents.append(row)
                    seen.add(row.pid)
        return found

    def _protected(self, snapshot, selected):
        return protected_processes(snapshot) & set(selected)

    def stop_tree(self, root, members=()):
        known = {(row.pid, row.created): row for row in (root, *members)}
        handles, errors, attempted, protected_seen = {}, [], set(), set()
        deadline = time.monotonic() + 5
        try:
            while True:
                snapshot = self.snapshot(scope={row.pid for row in known.values()})
                before = set(known)
                for parent in list(known.values()):
                    for child in self.descendants(parent, snapshot):
                        known[(child.pid, child.created)] = child
                # Keep parent handles until the final scan, to catch children born just before termination.
                for key, handle in list(handles.items()):
                    parent = known[key]
                    ended = self._times(handle)[1]
                    for row in snapshot:
                        if row.ppid == parent.pid and row.created >= parent.created and (not ended or row.created <= ended):
                            known[(row.pid, row.created)] = row
                            for child in self.descendants(row, snapshot):
                                known[(child.pid, child.created)] = child
                protected_seen.update(self._protected(snapshot, known))
                did_stop = False
                for key, row in list(known.items()):
                    if key in attempted:
                        continue
                    attempted.add(key)
                    if key in protected_seen:
                        continue
                    try:
                        handle = self._open_row(row, _QUERY | _SYNC | _TERMINATE)
                        if handle is None:
                            continue
                        handles[key] = handle
                        if not self.kernel.TerminateProcess(handle, 1) and self._alive(handle):
                            raise ctypes.WinError(ctypes.get_last_error())
                        did_stop = True
                    except OSError as error:
                        errors.append(f"Terminating PID {row.pid} failed: {error}")
                if time.monotonic() >= deadline:
                    errors.append("Terminating the process tree reached its five-second verification deadline")
                    break
                alive = any(self._alive(handle) for handle in handles.values())
                if not did_stop and set(known) == before and not alive:
                    break
                if not did_stop and not handles:
                    break
                time.sleep(.02)
            remaining = []
            for key, row in known.items():
                if key in protected_seen:
                    continue
                try:
                    alive = self._alive(handles[key]) if key in handles else self.identity(row.pid) == row.created
                except OSError as error:
                    errors.append(f"cannot verify whether PID {row.pid} exited: {error}")
                    alive = True
                if alive:
                    remaining.append(row)
            return {"remaining": remaining, "errors": list(dict.fromkeys(errors))}
        finally:
            for handle in handles.values():
                self._close(handle)

    def _job_limit(self, handle, kill_on_close):
        limits = _ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = _KILL_ON_CLOSE if kill_on_close else 0
        if not self.kernel.SetInformationJobObject(handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())

    def _open_job(self, name, rights=_JOB_QUERY):
        handle = self.kernel.OpenJobObjectW(rights, False, name)
        if not handle:
            error = ctypes.get_last_error()
            if error == 2:
                return None
            raise ctypes.WinError(error)
        return handle

    def _job_pids(self, handle):
        size = 4096
        while True:
            buffer = ctypes.create_string_buffer(size)
            if self.kernel.QueryInformationJobObject(handle, 3, buffer, size, None):
                count = wintypes.DWORD.from_buffer(buffer, 4).value
                return tuple((ctypes.c_size_t * count).from_buffer(buffer, 8))
            error = ctypes.get_last_error()
            if error != 234:
                raise ctypes.WinError(error)
            assigned = wintypes.DWORD.from_buffer(buffer).value
            size = max(size * 2, 8 + assigned * ctypes.sizeof(ctypes.c_size_t))

    def _job_rows(self, handle):
        deadline = time.monotonic() + 1
        rows = {}
        while True:
            pids = set(self._job_pids(handle))
            for row in self.snapshot(scope=pids) if pids else []:
                if row.pid not in pids:
                    continue
                process = self._open_row(row)
                if process is None:
                    continue
                try:
                    belongs = wintypes.BOOL()
                    if not self.kernel.IsProcessInJob(process, handle, ctypes.byref(belongs)):
                        raise ctypes.WinError(ctypes.get_last_error())
                    if belongs.value:
                        rows[row.pid] = row
                finally:
                    self._close(process)
            live = {pid for pid in self._job_pids(handle) if self.identity(pid) is not None}
            missing = live - rows.keys()
            if not missing:
                return [row for pid, row in rows.items() if pid in live]
            if time.monotonic() >= deadline:
                raise OSError(f"Cannot fully verify processes in the Job: {sorted(missing)}")
            time.sleep(.01)

    def job_members(self, name):
        handle = self._open_job(name)
        if handle is None:
            return []
        try:
            return self._job_rows(handle)
        finally:
            self._close(handle)

    def _stop_job_handle(self, handle):
        rows = self._job_rows(handle)
        protected = self._protected(rows, {(row.pid, row.created) for row in rows})
        if any((row.pid, row.created) in protected for row in rows):
            self._job_limit(handle, False)
            return {"remaining": [row for row in rows if (row.pid, row.created) not in protected],
                    "protected": [row for row in rows if (row.pid, row.created) in protected], "errors": []}
        errors, handles = [], {}
        try:
            for row in rows:
                process = self._open_row(row)
                if process is not None:
                    handles[row.pid] = process
            if not self.kernel.TerminateJobObject(handle, 1):
                errors.append(f"Closing the Job failed: {ctypes.WinError(ctypes.get_last_error())}")
            deadline = time.monotonic() + 5
            while (self._job_pids(handle) or any(self._alive(process) for process in handles.values())) and time.monotonic() < deadline:
                time.sleep(.02)
            remaining = {row.pid: row for row in self._job_rows(handle)}
            for row in rows:
                if row.pid in handles and self._alive(handles[row.pid]):
                    remaining[row.pid] = row
            if remaining:
                errors.append("Processes remain in the Job")
            return {"remaining": list(remaining.values()), "errors": errors}
        finally:
            for process in handles.values():
                self._close(process)

    def stop_job(self, name):
        handle = self._open_job(name, _JOB_QUERY | _JOB_SET | _JOB_TERMINATE)
        if handle is None:
            return {"remaining": [], "errors": []}
        try:
            return self._stop_job_handle(handle)
        finally:
            self._close(handle)

    def _new_job(self, name):
        ctypes.set_last_error(0)
        handle = self.kernel.CreateJobObjectW(None, name)
        if not handle:
            raise ctypes.WinError(ctypes.get_last_error())
        if ctypes.get_last_error() == 183:
            self._close(handle)
            raise FileExistsError(f"task Job already exists: {name}")
        try:
            self._job_limit(handle, True)
        except OSError:
            self._close(handle)
            raise
        return handle

    def start(self, command, stdin_path, cwd, log, name, *, env=None):
        """Start command in a new job object named name, without a console window. env is the complete environment
        (the queue passes execution.worker_environment); None inherits this process's environment."""
        handle = self._new_job(name)
        process = None
        try:
            protected_paths.refuse_protected_target(log)
            with Path(stdin_path).open("rb") as source, protected_paths.open_write(Path(log), "ab") as output:
                process = subprocess.Popen(command, stdin=source, stdout=output, stderr=subprocess.STDOUT,
                                           cwd=str(cwd), env=env,
                                           creationflags=subprocess.CREATE_NO_WINDOW | 0x4)  # 0x4: CREATE_SUSPENDED until it joins the job
            if not self.kernel.AssignProcessToJobObject(handle, int(process._handle)):
                raise ctypes.WinError(ctypes.get_last_error())
            status = self.nt.NtResumeProcess(int(process._handle))
            if status < 0:
                raise OSError(f"The task process failed to resume, NTSTATUS 0x{status & 0xffffffff:08x}")
            return Child(self, process, handle)
        except BaseException:
            try:
                if process is not None and process.poll() is None:
                    if not self.kernel.TerminateProcess(int(process._handle), 1):
                        raise ctypes.WinError(ctypes.get_last_error())
                    process.wait(timeout=5)
            finally:
                self._close(handle)
            raise


class Child:
    def __init__(self, backend, process, job):
        self._backend, self._process, self._job = backend, process, job
        self.pid = process.pid
        self._closed = None

    def poll(self):
        return self._process.poll()

    def close(self):
        if self._closed is not None:
            return self._closed
        result = self._backend._stop_job_handle(self._job)
        self._backend._close(self._job)
        self._job = None
        self._process.poll()
        self._closed = result
        return result

