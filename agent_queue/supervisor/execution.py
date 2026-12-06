"""Codex executable lookup, the worker environment, and an optional notice log a host can pass to CodexQueue as add_notice."""
import glob
import json
import os
import shutil
import threading
from pathlib import Path

import codex_queue_health
import protected_paths
from codex_args import codex_settings, codex_flags  # noqa: F401  (re-exported for codex_queue and codex_tasks)
from common import atomic_json, now, read_json
from platform_support import WINDOWS

# On Windows, npm installs Codex as codex.cmd -> node -> codex.exe. Run the
# native codex.exe directly so the recorded pid is Codex itself, not cmd.exe.
WINDOWS_CODEX_GLOB = os.path.join(os.environ.get("APPDATA", ""), "npm", "node_modules", "@openai", "codex", "node_modules",
                                  "@openai", "codex-win32-*", "vendor", "*", "bin", "codex.exe")
# The Codex desktop app keeps its own, current CLI here (one folder per version) and updates it itself.
# Prefer that CLI over the npm copy.
WINDOWS_APP_CODEX_GLOB = os.path.join(os.environ.get("LOCALAPPDATA", ""), "OpenAI", "Codex", "bin", "*", "codex.exe")


def find_codex():
    """AGENT_QUEUE_CODEX if set; on Windows the newest CLI of the Codex desktop app, then the npm copy; then PATH."""
    configured = os.environ.get("AGENT_QUEUE_CODEX")
    if configured:
        return configured if os.access(configured, os.X_OK) else None
    if WINDOWS:
        app = sorted(glob.glob(WINDOWS_APP_CODEX_GLOB), key=os.path.getmtime)
        if app:
            return app[-1]  # the newest the desktop app installed
        native = sorted(glob.glob(WINDOWS_CODEX_GLOB))
        if native:
            return native[-1]
    return shutil.which("codex")


def worker_environment(cwd):
    """The complete environment for a worker started in cwd: this process's environment without CODEX_HOME, so Codex
    uses its default home folder, and with TEMP and TMP set to a tmp folder inside cwd (created here)."""
    folder = Path(cwd).resolve() / "tmp"
    try:
        protected_paths.refuse_protected_target(folder)
        folder.mkdir(exist_ok=True)
    except OSError as error:
        raise OSError(f"temporary directory: could not write at {folder}, {type(error).__name__}: {error}") from error
    environment = {key: value for key, value in os.environ.items() if key.upper() != "CODEX_HOME"}
    environment.update(TEMP=str(folder), TMP=str(folder))
    return environment


class NoticeLog:
    """An append-only JSONL log of the queue's notices (notice_history.jsonl in the given folder).

    Pass its add_notice to CodexQueue. It also counts repeats of the same notice in notice_repeats.json, which the
    queue's health check reads when the log is kept in the queue's state folder."""

    def __init__(self, directory):
        self.directory = Path(directory)
        protected_paths.refuse_protected_target(self.directory)
        self.lock = threading.Lock()

    def history_path(self):
        return self.directory / "notice_history.jsonl"

    def add_notice(self, kind, text, **extra):
        with self.lock:
            stamp = now()
            repeats_path = self.directory / codex_queue_health.REPEATS_FILE
            repeats, _ = codex_queue_health.record_repeat(read_json(repeats_path, []), kind, extra.get("title"), text, stamp)
            atomic_json(repeats_path, repeats)
            row = {"kind": kind, "text": text, "at": stamp, **extra}
            with protected_paths.open_write(self.history_path(), "a", encoding="utf-8") as out:
                out.write(json.dumps(row, ensure_ascii=False) + "\n")
