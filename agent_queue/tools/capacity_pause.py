"""Pause queued work when the worker service reports a usage or access limit."""
import json
import os
import re
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import protected_paths
import platform_support

STATE_NAME = "codex_pause.json"
TAIL_BYTES = 65536
TAIL_LINES = 60
ERROR_LINE = re.compile(r"^\s*(?:\d{4}-\d\d-\d\dT[\d:.]+Z?\s+)?(?:\[[^\]]*\]\s*)?(?:ERROR|stream error|turn error)\b", re.I)
TOOL_ERROR = re.compile(r"tools::router|exec_command failed|apply_patch", re.I)
# These phrases match error text printed by the Codex CLI when a usage or access limit is hit.
LIMIT = re.compile(r"usage[ _]limit|rate[ _]limit|insufficient_quota|429 Too Many Requests|hit your (?:usage )?limit", re.I)
ACCESS = re.compile(r"\b40[13]\b|unauthori[sz]ed|forbidden|sign ?in again|log ?in again|invalid_api_key|token_expired", re.I)
_lock = threading.RLock()


@contextmanager
def transaction(directory):
    folder = Path(directory).resolve()
    protected_paths.refuse_protected_target(folder / ".codex-pause.lock")
    folder.mkdir(parents=True, exist_ok=True)
    with _lock, (folder / ".codex-pause.lock").open("a+b") as handle:
        platform_support.try_lock(handle)
        try:
            yield
        finally:
            platform_support.unlock(handle)


def load(directory):
    try:
        data = json.loads((Path(directory) / STATE_NAME).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        data = {}
    return data if isinstance(data, dict) else {}


def save(directory, data):
    path = Path(directory) / STATE_NAME
    protected_paths.refuse_protected_target(path)
    temporary = path.with_name(path.name + ".writing")
    protected_paths.refuse_protected_target(temporary)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(temporary, path)


def stopped(directory):
    value = load(directory).get("paused")
    return value if isinstance(value, dict) and value else None


def redact(value):
    text = str(value or "")
    text = re.sub(r"eyJ[A-Za-z0-9_+/.=\-]{16,}", "[redacted]", text)
    text = re.sub(r"sk-[A-Za-z0-9_\-]+", "[redacted]", text)
    return re.sub(r"[A-Za-z0-9_+/=\-]{40,}", "[redacted]", text)


def kind_of(line):
    if TOOL_ERROR.search(line) or not ERROR_LINE.match(line):
        return None
    if LIMIT.search(line):
        return "limit"
    if ACCESS.search(line):
        return "access"
    return None


def problem(log_path):
    try:
        with open(log_path, "rb") as stream:
            stream.seek(0, 2)
            size = stream.tell()
            stream.seek(max(0, size - TAIL_BYTES))
            raw = stream.read()
    except OSError:
        return None
    text = raw.decode("utf-8", "replace")
    if size > TAIL_BYTES:
        text = text.partition("\n")[2]
    for line in reversed(text.splitlines()[-TAIL_LINES:]):
        kind = kind_of(line)
        if kind:
            return {"kind": kind, "error_line": redact(line.strip())[:300]}
    return None


def pause(directory, task_id, kind, line):
    if kind not in {"limit", "access"}:
        raise ValueError("Unknown service issue")
    with transaction(directory):
        data = load(directory)
        if not data.get("paused"):
            data["paused"] = {"at": datetime.now().astimezone().isoformat(timespec="seconds"),
                              "task": task_id, "kind": kind, "error_line": redact(line)[:300]}
            save(directory, data)
        return data["paused"]


def resume(directory, by):
    with transaction(directory):
        data = load(directory)
        if data.get("paused"):
            data.setdefault("resumed", []).append({"at": datetime.now().astimezone().isoformat(timespec="seconds"),
                                                   "by": by, "previous": data["paused"]})
            data["paused"] = None
            save(directory, data)
        return data
