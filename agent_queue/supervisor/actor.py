"""Record who acted, so confirmation cards credit the real actor.

The caller sets the actor once per request: the operator answers directly, the lead agent may relay an
operator answer, and the queue may act on its own. A caller that does not identify itself is recorded
as unknown, never as the operator.
"""
import contextvars

UNKNOWN = "unknown"
KNOWN = ("operator", "lead", "queue")
ACTOR = contextvars.ContextVar("actor", default=UNKNOWN)


def set_actor(by):
    ACTOR.set(by if by in KNOWN else UNKNOWN)


def who():
    return ACTOR.get()
