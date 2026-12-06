"""Time thresholds, repeat-notice tracking, and result.md assessment for the queue's health check."""
import json
import re
import uuid
from datetime import datetime
from pathlib import Path

REPEAT_GAP = 15
WAIT_SECONDS = 30 * 60
PICKUP_SECONDS = 60 * 60
REPEATS_FILE = "notice_repeats.json"
FAILURE_WORDS = Path(__file__).with_name("codex_result_failure_words.json")


def elapsed(at, since):
    return max(0, datetime.fromisoformat(at).timestamp() - datetime.fromisoformat(since).timestamp())


def record_repeat(rows, kind, title, text, at):
    active = [row for row in rows if 0 <= datetime.fromisoformat(at).timestamp()
              - datetime.fromisoformat(row["last_at"]).timestamp() <= REPEAT_GAP]
    row = next((row for row in active if (row["kind"], row["title"], row["text"]) == (kind, title, text)), None)
    if row is None:
        row = {"id": uuid.uuid4().hex, "kind": kind, "title": title, "text": text,
               "first_at": at, "last_at": at, "count": 0}
        active.append(row)
    row.update(last_at=at, count=row["count"] + 1)
    return active, row


_QUOTED = re.compile(r"“[^”]*”|‘[^’]*’|\"[^\"\n]*\"|`[^`\n]*`|(?<!\w)\x27[^\x27\n]*\x27(?!\w)")


_NEGATED = re.compile(r"\b(?:no|none|zero|without|nothing)\b(?:\s+[\w'-]+){0,2}\s*$")


def _stated(word, text):
    """Whether the phrase occurs without a nearby negation such as "no unresolved issues"."""
    start = text.find(word)
    while start >= 0:
        if not _NEGATED.search(text[max(0, start - 40):start]):
            return True
        start = text.find(word, start + 1)
    return False


def result_problem(text):
    # Quoted failure terms may merely be mentioned, so quotes are removed first. Matching ignores case.
    text = _QUOTED.sub("", text).replace("’", "'").casefold()
    words = json.loads(FAILURE_WORDS.read_text(encoding="utf-8-sig"))
    return max((word for word in words if _stated(word.casefold(), text)), key=len, default=None)


def issues(tasks, repeats, at, last_error="", scheduler_error=None, patrol=None):
    found = []
    if scheduler_error:
        found.append({"id": "scheduler", "code": "scheduling error", "since": scheduler_error["first_at"],
                      "reason": scheduler_error["text"]})
    if patrol and patrol.get("patrol_error"):
        found.append({"id": "patrol", "code": "process patrol error", "since": patrol.get("patrol_error_since") or patrol.get("patrol_at") or patrol["at"],
                      "reason": "Codex process patrol not done: " + patrol["patrol_error"]})
    for row in repeats:
        if (row["count"] > 1 and elapsed(at, row["last_at"]) <= REPEAT_GAP
                and elapsed(row["last_at"], row["first_at"]) > WAIT_SECONDS):
            found.append({"id": "repeat:" + row["id"], "code": "repeat notice", "since": row["first_at"],
                          "count": row["count"], "kind": row["kind"], "title": row["title"], "text": row["text"],
                          "reason": f"Notice ({row['kind']} / {row['title'] or 'untitled'}){row['text']}; "
                                    f"Since {row['first_at']} it has repeated {row['count']} times"})
    for task in tasks:
        if task.get("cleanup_pending") or task.get("remaining"):
            pids = ", ".join(str(row["pid"]) for row in task.get("remaining") or [])
            reason = (f"task {task['id']} still has task processes running (PID {pids}), the queue is held and scheduled for recheck" if pids
                      else f"task {task['id']} cleanup not yet verified; the queue is held and scheduled for recheck")
            found.append({"id": "cleanup:" + task["id"], "code": "process cleanup in progress", "task_id": task["id"],
                          "since": task.get("cleanup_since") or task.get("started_at") or task["queued_at"],
                          "reason": reason})
        waiting_since = task.get("not_before") or task["queued_at"]  # a retry waits on purpose until then
        if task["status"] == "queued" and elapsed(at, waiting_since) > WAIT_SECONDS:
            seconds = int(elapsed(at, waiting_since))
            found.append({"id": "wait:" + task["id"], "code": "queued_timeout", "task_id": task["id"],
                          "since": waiting_since, "wait_seconds": seconds,
                          "reason": f"task {task['id']} ({task['purpose']}) queued since {waiting_since}, "
                                    f"waited {seconds // 60} min {seconds % 60} s; last queue error: {last_error or 'no record'}"})
        if (task.get("finished_at") and task["status"] in {"done", "failed", "not_done", "cancelled"}
                and not task.get("picked_up_at") and elapsed(at, task["finished_at"]) > PICKUP_SECONDS):
            seconds = int(elapsed(at, task["finished_at"]))
            found.append({"id": "pickup:" + task["id"], "code": "not picked up after completion", "task_id": task["id"],
                          "since": task["finished_at"], "wait_seconds": seconds,
                          "reason": f"task {task['id']} ({task['purpose']}, {task['status']}) finished at {task['finished_at']}, "
                                    f"{seconds // 60} min {seconds % 60} s ago with no pickup record"})
        if task.get("result_check_error") and not task.get("picked_up_at"):
            found.append({"id": "read:" + task["id"], "code": "cannot verify result", "task_id": task["id"],
                          "since": task.get("result_check_error_since") or task.get("finished_at") or task["queued_at"],
                          "reason": f"task {task['id']} ({task['purpose']}) result read failed: {task['result_check_error']}"})
        if task["status"] == "not_done" and not task.get("picked_up_at"):
            found.append({"id": "result:" + task["id"], "code": "result_not_done", "task_id": task["id"],
                          "since": task["finished_at"],
                          "reason": f"task {task['id']} ({task['purpose']}) not_done: {task.get('result_first_line', '')}"})
    return found
