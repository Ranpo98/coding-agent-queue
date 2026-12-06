"""Write guard used by the queue modules.

Set AGENT_QUEUE_PROTECTED_ROOTS (os.pathsep separated) to name folders the queue modules refuse to write to.
Codex workers started by the queue are not restricted by it.
"""
import os
from pathlib import Path

PROTECTED_ENV = "AGENT_QUEUE_PROTECTED_ROOTS"


class ProtectedPathError(RuntimeError):
    pass


def _lexical(path):
    return Path(os.path.normcase(os.path.abspath(str(path))))


def protected_roots():
    return [_lexical(item) for item in os.environ.get(PROTECTED_ENV, "").split(os.pathsep) if item.strip()]


def inside(path, folder):
    try:
        _lexical(path).relative_to(_lexical(folder))
        return True
    except ValueError:
        return False


def refuse_protected_target(target, sources=()):
    """Raise before anything writes inside a protected root (or onto one of the given sources)."""
    for root in [*protected_roots(), *(_lexical(item) for item in sources)]:
        if inside(target, root):
            raise ProtectedPathError(f"refusing to write inside a protected folder: {target}")


def refuse_protected_source(source):
    """Raise before anything deletes or moves a file inside a protected root."""
    refuse_protected_target(source)


def open_write(target, mode="w", *args, **kwargs):
    refuse_protected_target(target)
    return Path(target).open(mode, *args, **kwargs)
