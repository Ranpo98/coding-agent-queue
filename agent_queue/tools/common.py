"""Small shared helpers (time zone, error type, JSON reading and atomic writing)."""
import protected_paths
import json
import os
import uuid
from datetime import datetime
from pathlib import Path

from platform_support import read_text, replace_file

TZ = datetime.now().astimezone().tzinfo  # this computer's local time zone


class QueueError(Exception):
    pass


def now():
    return datetime.now(TZ).isoformat()


def atomic_json(path, value):
    path = Path(path)
    protected_paths.refuse_protected_target(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".writing-" + uuid.uuid4().hex[:8])
    protected_paths.refuse_protected_target(temporary)
    with temporary.open("x", encoding="utf-8") as out:
        json.dump(value, out, ensure_ascii=False, indent=2)
        out.write("\n")
        out.flush()
        os.fsync(out.fileno())
    replace_file(temporary, path)


def read_json(path, default=None):
    return json.loads(read_text(path)) if Path(path).exists() else default
