"""The few operating-system calls that differ between Windows and POSIX hosts.

File replacement and reading with a short retry, non-blocking file locks, window-less child processes, and (Windows only)
the process table and process start times. The rest of the code is plain Python and runs on both platforms."""
import protected_paths
import contextlib
import os
import subprocess
import time

WINDOWS = os.name == "nt"

if WINDOWS:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    TH32CS_SNAPPROCESS = 0x2
    INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value

    class _ProcessEntry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wintypes.DWORD),
                    ("szExeFile", ctypes.c_wchar * 260)]

    _kernel32.Process32FirstW.argtypes = (wintypes.HANDLE, ctypes.POINTER(_ProcessEntry))
    _kernel32.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.POINTER(_ProcessEntry))
    _kernel32.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
else:
    import fcntl


# Replacing and reading files that others may hold open.
# On Windows a file cannot be replaced while another thread or process has it
# open, and it cannot be opened in the instant it is being replaced. Both show
# up as PermissionError and clear within milliseconds, so retry briefly.
RETRY_SECONDS = 2.0


def replace_file(source, destination):
    protected_paths.refuse_protected_target(destination, sources=(source,))
    protected_paths.refuse_protected_source(source)
    deadline = time.monotonic() + RETRY_SECONDS
    while True:
        try:
            os.replace(source, destination)
            return
        except PermissionError:
            if not WINDOWS or time.monotonic() >= deadline:
                raise
            time.sleep(.02)


def read_text(path, **options):
    deadline = time.monotonic() + RETRY_SECONDS
    while True:
        try:
            with open(path, encoding=options.get("encoding"), errors=options.get("errors")) as handle:
                return handle.read()
        except PermissionError:
            if not WINDOWS or time.monotonic() >= deadline:
                raise
            time.sleep(.02)


# File locks
def try_lock(handle):
    """Take an exclusive lock on an open lock file without waiting.

    Raises BlockingIOError when another process holds it, like
    fcntl.flock(LOCK_EX | LOCK_NB). The lock goes away when the file is closed.
    """
    if not WINDOWS:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return
    handle.seek(0)
    try:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError as exc:
        raise BlockingIOError(str(exc)) from exc


def unlock(handle):
    if not WINDOWS:
        fcntl.flock(handle, fcntl.LOCK_UN)
        return
    handle.seek(0)
    with contextlib.suppress(OSError):
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


# Processes
def no_window():
    """Popen options that keep a console child (Codex, a helper script) from opening a window of its own,
    whoever starts it."""
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if WINDOWS else {}


def _process_table():
    """[(pid, parent pid, program name)] for every process (Windows)."""
    snapshot = _kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snapshot == INVALID_HANDLE_VALUE or not snapshot:
        return []
    rows = []
    try:
        entry = _ProcessEntry()
        entry.dwSize = ctypes.sizeof(_ProcessEntry)
        ok = _kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            rows.append((entry.th32ProcessID, entry.th32ParentProcessID, entry.szExeFile))
            ok = _kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        _kernel32.CloseHandle(snapshot)
    return rows


def _created(pid):
    """When process pid started (FILETIME ticks), or None when it cannot be asked."""
    handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return None
    try:
        times = [wintypes.FILETIME() for _ in range(4)]
        if not _kernel32.GetProcessTimes(handle, *(ctypes.byref(t) for t in times)):
            return None
        return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
    finally:
        _kernel32.CloseHandle(handle)
