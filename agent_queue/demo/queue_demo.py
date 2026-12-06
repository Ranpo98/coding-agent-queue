#!/usr/bin/env python3
"""Offline queue demo with scripted workers.

This script plays the host: it creates CodexQueue objects and drives the loop by calling cycle() (and patrol() in one
drill), and it calls the reviewer and the confirmation cards the way a host would. The scheduler, admission rules,
result checks, retries and service pause are real. What is scripted: the workers (fake_codex.py), the lead agent's
decisions and the operator's answer. No model is called.

    python agent_queue/demo/queue_demo.py
"""
import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
SYSTEM = HERE.parent
sys.path[:0] = [str(HERE), str(SYSTEM / "supervisor"), str(SYSTEM / "tools")]

import actor  # noqa: E402
import capacity_pause  # noqa: E402
import codex_args  # noqa: E402
import codex_queue as cq  # noqa: E402
import codex_tasks  # noqa: E402
import confirm  # noqa: E402
from local_processes import LocalProcesses  # noqa: E402

FAKE_CODEX = str(HERE / "fake_codex.py")
FINAL = {"done", "failed", "not_done", "cancelled", "waiting_for_lead"}
HEALTHY_MEMORY = {"available_physical_memory_percentage": 60.0, "committed_memory_percentage": 40.0}
LOW_MEMORY = {"available_physical_memory_percentage": 5.0, "committed_memory_percentage": 40.0}
SETTINGS = {"model": "scripted-worker", "reasoning_effort": "low", "subagent_model": "scripted-worker",
            "subagent_reasoning_effort": "low"}


class ScriptedSubprocess:
    """Lets the read-only reviewer launch the Python stand-in the same way it would launch the CLI."""

    def __getattr__(self, name):
        return getattr(subprocess, name)

    @staticmethod
    def run(command, **options):
        return subprocess.run([sys.executable, *command], **options)


class Lab:
    """One isolated queue with its own state folder, workers and notice list."""

    def __init__(self, root, parallel=1, memory=None):
        self.root = Path(root)
        self.state = self.root / "state"
        self.state.mkdir(parents=True)
        (self.state / codex_args.SETTINGS_NAME).write_text(json.dumps(SETTINGS), encoding="utf-8")
        (self.state / cq.SETTINGS).write_text(json.dumps({"parallel": parallel}), encoding="utf-8")
        self.memory_reading = memory or HEALTHY_MEMORY
        self.processes = LocalProcesses()
        self.notices = []
        self.queue = self.new_queue()

    def new_queue(self):
        return cq.CodexQueue(self.state, add_notice=self.note, processes=self.processes,
                             memory=lambda: self.memory_reading)

    def note(self, kind, text, **extra):
        self.notices.append({"kind": kind, "text": text})

    def requirement(self, name, text="Do the assigned work.", **script):
        path = self.root / "requirements" / f"{name}.md"
        path.parent.mkdir(exist_ok=True)
        path.write_text(f"DEMO {json.dumps(script)}\n\n{text}\n", encoding="utf-8")
        return path

    def add(self, name, by="lead", folder=None, **script):
        work = self.root / "work" / (folder or name)
        work.mkdir(parents=True, exist_ok=True)
        return self.queue.add(self.requirement(name, **script), name, work, by)

    def tasks(self):
        return self.queue.list()

    def cycle_until(self, done, timeout=25.0, queue=None):
        queue = queue or self.queue
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            queue.cycle()
            if done():
                return True
            time.sleep(.04)
        return False

    def settled(self, count):
        rows = self.tasks()
        return len(rows) >= count and all(row["status"] in FINAL and not row["cleanup_pending"] for row in rows)

    def close(self):
        try:
            self.queue.close()
        except (OSError, ValueError, RuntimeError):
            pass
        for pid in list(self.processes.children):
            self.processes._stop(pid)


def statuses(rows):
    return [row["status"] for row in rows]


def overlap(first, second):
    return datetime.fromisoformat(second["started_at"]) < datetime.fromisoformat(first["finished_at"])


# Fault drills: each injects one failure and states what must happen.
def drill_crash_retry(lab):
    lab.add("flaky", outcome="crash_once", seconds=.1)
    lab.cycle_until(lambda: lab.settled(2))
    rows = lab.tasks()
    snapshot = Path(rows[-1]["output"]).parent / "requirement_snapshot.md"
    resumed = snapshot.is_file() and "previous attempt" in snapshot.read_text(encoding="utf-8")
    good = statuses(rows) == ["failed", "done"] and rows[1].get("retry_of") == rows[0]["id"] and resumed
    return good, f"statuses {statuses(rows)}, retry told about the earlier attempt: {resumed}"


def drill_retry_limit(lab):
    lab.add("broken", outcome="crash_always")
    lab.cycle_until(lambda: lab.settled(2))
    lab.cycle_until(lambda: False, timeout=1.0)
    rows = lab.tasks()
    return statuses(rows) == ["failed", "failed"], f"statuses {statuses(rows)}"


def drill_service_pause(lab):
    lab.add("limited", outcome="service_limit_once")
    paused = lab.cycle_until(lambda: bool(capacity_pause.stopped(lab.state)))
    waiting = [row for row in lab.tasks() if row["status"] == "queued"]
    calls_before = len(lab.processes.children)
    lab.queue.cycle()
    held = len(lab.processes.children) == calls_before
    notified = any("queue is paused" in row["text"] for row in lab.notices)
    capacity_pause.resume(lab.state, "operator after reviewing the service status")
    finished = lab.cycle_until(lambda: lab.tasks()[-1]["status"] == "done")
    good = paused and len(waiting) == 1 and held and notified and finished
    return good, f"paused: {paused}, task retained: {len(waiting) == 1}, held: {held}, notified: {notified}, resumed: {finished}"


def drill_false_success(lab):
    lab.add("claims", outcome="says_not_done")
    lab.cycle_until(lambda: lab.settled(1))
    lab.cycle_until(lambda: False, timeout=.4)
    rows = lab.tasks()
    flagged = any(row["kind"] == "failed" for row in lab.notices)
    return statuses(rows) == ["not_done"] and flagged, f"exit code was 0, status {statuses(rows)}, notice raised: {flagged}"


def drill_no_result(lab):
    lab.add("silent", outcome="no_result")
    lab.cycle_until(lambda: lab.settled(1))
    rows = lab.tasks()
    return statuses(rows) == ["failed"] and "result" in rows[0]["summary"], f"status {statuses(rows)}: {rows[0]['summary']}"


def drill_tampered(lab):
    task = lab.add("tampered", seconds=.1)
    Path(task["requirement"]).write_text("DEMO {}\n\nA different request.\n", encoding="utf-8")
    lab.cycle_until(lambda: lab.settled(1))
    rows = lab.tasks()
    return statuses(rows) == ["waiting_for_lead"] and not lab.processes.started, f"status {statuses(rows)}, workers started: {len(lab.processes.started)}"


def drill_same_folder(lab):
    lab.add("first", folder="shared", seconds=.6)
    lab.add("second", folder="shared", seconds=.1)
    reasons = []

    def done():
        held = lab.queue.read().get("held")
        if held:
            reasons.append(held["why"])
        return lab.settled(2)

    lab.cycle_until(done)
    rows = lab.tasks()
    good = statuses(rows) == ["done", "done"] and not overlap(rows[0], rows[1]) and any("directory" in why or "folder" in why for why in reasons)
    return good, f"ran one after the other: {not overlap(rows[0], rows[1])}, reason recorded: {reasons[0] if reasons else 'none'}"


def drill_memory(lab):
    lab.add("one", seconds=.6)
    lab.add("two", seconds=.1)
    reasons = []

    def done():
        held = lab.queue.read().get("held")
        if held:
            reasons.append(held["why"])
        return lab.settled(2)

    lab.cycle_until(done)
    rows = lab.tasks()
    good = statuses(rows) == ["done", "done"] and not overlap(rows[0], rows[1]) and any("memory" in why for why in reasons)
    return good, f"second worker waited: {not overlap(rows[0], rows[1])}, reason recorded: {reasons[0] if reasons else 'none'}"


def drill_foreign_agent(lab):
    foreign = lab.processes.inject_foreign(424242, ("codex.exe", "exec", "-m", "other-model", "-"))
    lab.add("polite", seconds=.1)
    lab.cycle_until(lambda: False, timeout=.5)
    waited = statuses(lab.tasks()) == ["queued"] and not lab.processes.started
    lab.queue.patrol()
    ended = foreign.pid in lab.processes.stopped_foreign
    lab.cycle_until(lambda: lab.settled(1))
    good = waited and ended and statuses(lab.tasks()) == ["done"]
    return good, f"waited beside the unknown worker: {waited}, patrol ended it: {ended}, task then finished: {statuses(lab.tasks()) == ['done']}"


def drill_cancel(lab):
    task = lab.add("long", seconds=30)
    lab.cycle_until(lambda: lab.tasks()[0]["status"] == "running")
    lab.queue.cancel(task["id"])
    lab.cycle_until(lambda: lab.settled(1), timeout=8)
    return statuses(lab.tasks()) == ["cancelled"] and not lab.processes.snapshot(), f"status {statuses(lab.tasks())}, workers left: {len(lab.processes.snapshot())}"


def drill_restart(lab):
    lab.add("interrupted", seconds=.5, outcome="crash_once")
    lab.cycle_until(lambda: lab.tasks()[0]["status"] == "running")
    restarted = lab.new_queue()
    lab.cycle_until(lambda: len(restarted.list()) >= 2 and all(row["status"] in FINAL for row in restarted.list()), queue=restarted)
    rows = restarted.list()
    restarted.closing.set()
    good = statuses(rows) == ["failed", "done"] and rows[1].get("retry_of") == rows[0]["id"]
    return good, f"after the supervisor restarted: statuses {statuses(rows)}"


def drill_requirement_edited(lab):
    task = lab.add("edited", seconds=.5)
    lab.cycle_until(lambda: lab.tasks()[0]["status"] == "running")
    Path(task["requirement"]).write_text("A different requirement", encoding="utf-8")
    lab.cycle_until(lambda: lab.settled(1))
    row = lab.tasks()[0]
    return row["status"] == "not_done" and "changed" in row["result_failure_word"], f"status {row['status']}: {row['result_failure_word']}"


def drill_pickup(lab):
    task = lab.add("accepted", seconds=.3)
    lab.cycle_until(lambda: lab.tasks()[0]["status"] == "running")
    try:
        lab.queue.pickup(task["id"], "lead")
        early = False
    except ValueError:
        early = True
    lab.cycle_until(lambda: lab.settled(1))
    lab.queue.pickup(task["id"], "lead")
    return early and lab.tasks()[0]["picked_up_by"] == "lead", f"refused while running: {early}, recorded after finish: {lab.tasks()[0]['picked_up_by']}"


def drill_attribution(lab):
    cards = confirm.Confirm(lab.state)
    for card_id in ("relayed", "direct", "unnamed"):
        cards.add({"id": card_id, "from": "reviewer", "question": "Accept this result?", "choices": ["yes", "no"]})
    token = actor.ACTOR.set("operator")
    try:
        actor.set_actor("lead")
        relayed = cards.answer("relayed", "yes", source="lead")["answer"]["by"]
        actor.set_actor("operator")
        direct = cards.answer("direct", "no")["answer"]["by"]
        actor.set_actor("not a known actor")
        unnamed = cards.answer("unnamed", "no")["answer"]["by"]
    finally:
        actor.ACTOR.reset(token)
    recorded = (relayed, direct, unnamed)
    return recorded == ("lead", "operator", "unknown"), f"relayed: {relayed}, direct: {direct}, unnamed caller: {unnamed}"


# Each row: id, title, the injected fault, what must happen, the drill function, and the Lab options.
DRILLS = [
    ("crash_retry", "Worker crashes once", "Worker exits with code 3 on its first attempt", "One automatic retry, with context from the earlier attempt", drill_crash_retry, {}),
    ("retry_limit", "Worker keeps crashing", "Worker exits with code 3 every time", "Exactly one retry, then it stays failed", drill_retry_limit, {}),
    ("service_pause", "Worker service limit", "A scripted worker reports a usage limit", "Pause, notify, retain the task and wait for explicit resume", drill_service_pause, {}),
    ("false_success", "Worker exits 0 but did not finish", "Exit code 0 with a result saying the report was not generated", "Marked not done, no retry, notice raised", drill_false_success, {}),
    ("no_result", "Worker exits 0 with no result file", "Exit code 0 and no output file", "Marked failed", drill_no_result, {}),
    ("tampered", "Requirement changes after queueing", "Task file edited before launch", "No worker starts; the task is held for the lead agent", drill_tampered, {}),
    ("edited_during_run", "Requirement changes during the run", "Task file edited while the worker runs", "Result is not accepted; marked not done", drill_requirement_edited, {}),
    ("same_folder", "Two tasks share a folder", "Parallel limit 2, same working folder", "They never overlap, and the reason is recorded", drill_same_folder, {"parallel": 2}),
    ("memory", "Memory pressure", "Free memory reads 5 percent", "The second worker waits", drill_memory, {"parallel": 2, "memory": LOW_MEMORY}),
    ("foreign_agent", "Worker outside the queue", "An unregistered Codex process appears", "The queue waits, the patrol ends the outside worker, then work continues", drill_foreign_agent, {}),
    ("cancel", "Cancel a running worker", "Lead cancels a long task", "Worker process is gone and the task is cancelled", drill_cancel, {}),
    ("restart", "Supervisor restarts mid-task", "A new supervisor takes over a running worker", "Exit cannot be confirmed, so the task is marked failed and retried once", drill_restart, {}),
    ("pickup", "Picking up unfinished work", "Lead tries to pick up a running task", "Refused until the worker has finished", drill_pickup, {}),
    ("attribution", "Who answered a card", "One answer relayed by the lead, one direct, one from an unnamed caller", "Each answer records its real author; an unnamed caller is unknown", drill_attribution, {}),
]


def readable(observed):
    """A drill's observation as plain words, not Python values."""
    text = str(observed).replace("['", "").replace("']", "").replace("', '", ", ")
    return text.replace(": True", ": yes").replace(": False", ": no")


def run_drills(root):
    results = []
    for name, title, injected, expected, function, options in DRILLS:
        folder = Path(root) / name
        folder.mkdir(parents=True)
        lab = None
        try:
            lab = Lab(folder, **options)
            passed, observed = function(lab)
        except Exception as error:  # a broken drill is a failed drill, and the others still run
            passed, observed = False, f"{type(error).__name__}: {error}"
        finally:
            if lab:
                lab.close()
        results.append({"title": title, "injected": injected, "expected": expected, "observed": readable(observed),
                        "passed": bool(passed)})
    return results


# Scheduling run: a simulation. The tags task-a to task-e are labels only; every task runs the same scripted worker
# with the same model setting and permissions.
REVIEW_REJECT = {"verdict": "reject", "summary": "The fix misses the empty-input case.", "issues": [{"where": "parser", "what": "Empty input raises", "severity": "major"}],
                 "checks": {name: "see summary" for name in codex_tasks.REVIEW_CHECKS},
                 "questions": []}
# The passing review leaves one decision open; the host turns it into a confirmation card for the operator.
REVIEW_PASS = {**REVIEW_REJECT, "verdict": "pass", "summary": "The empty-input case is handled.", "issues": [],
               "questions": [{"topic": "parser fix", "question": "Accept the reviewed parser fix?", "where": "parser",
                              "choices": ["Accept", "Hold"], "recommend": 0}]}
PLAN = [("Map the modules to change", "task-a", .7, "ok"), ("Implement the parser fix", "task-b", 1.5, "ok"),
        ("Run the long benchmark", "task-c", 3.0, "ok"), ("Write the migration notes", "task-d", .8, "crash_once")]
REVIEWED = "task-b"  # the task whose result the reviewer checks; its rework is task-e


def review(state, answer):
    """One reviewer call; the scripted worker returns the given answer, which is checked against the review format."""
    prompt = "DEMO " + json.dumps({"answer": answer}) + "\n\nReview the change."
    result, _, _ = codex_tasks.run_codex(prompt, codex_tasks.ANSWER_SCHEMAS["review"], "review", state)
    return result


def scheduling_run(root):
    lab = Lab(root, parallel=2)
    codex_tasks.SCRATCH = Path(root) / "scratch"
    verdicts, answers, labels, asked = [], [], {}, []
    cards = confirm.Confirm(lab.state)

    def queue_task(label, tag, seconds, outcome, folder):
        task = lab.add(folder, seconds=seconds, outcome=outcome, result=f"{label}: finished.")
        labels[task["id"]] = (label, tag)
        return task

    for index, (label, tag, seconds, outcome) in enumerate(PLAN):
        queue_task(label, tag, seconds, outcome, f"task_{index + 1}")
    reviewed = next(task for task in lab.tasks() if labels[task["id"]][1] == REVIEWED)
    phase, rework = "build", None
    deadline = time.monotonic() + 40
    try:
        while time.monotonic() < deadline:
            lab.queue.cycle()
            for task in lab.tasks():
                if task["id"] not in labels and task.get("retry_of") in labels:
                    labels[task["id"]] = (labels[task["retry_of"]][0] + " (retry)", labels[task["retry_of"]][1])
            by_id = {task["id"]: task for task in lab.tasks()}
            if phase == "build" and by_id[reviewed["id"]]["status"] == "done":
                verdicts.append(review(lab.state, REVIEW_REJECT)["verdict"])
                rework = queue_task("Rework the parser fix", "task-e", .9, "ok", "task_rework")
                phase = "rework"
            elif phase == "rework" and by_id[rework["id"]]["status"] == "done":
                answer = review(lab.state, REVIEW_PASS)
                verdicts.append(answer["verdict"])
                asked = confirm.from_review(lab.state, answer, label="task-e")
                phase = "card"
            elif phase == "card":
                actor.set_actor("operator")
                answers += [cards.answer(card_id, "Accept")["answer"]["choice"] for card_id in asked]
                phase = "finish"
            elif phase == "finish" and lab.settled(len(by_id)):
                for task in lab.tasks():
                    if task["status"] == "done" or task.get("retried_as"):
                        lab.queue.pickup(task["id"], "lead")
                phase = "complete"
                break
            time.sleep(.04)
        rows = lab.tasks()
        base = min(datetime.fromisoformat(task["queued_at"]) for task in rows)
        offset = lambda value: round((datetime.fromisoformat(value) - base).total_seconds(), 2) if value else None
        tasks = []
        for task in rows:
            label, tag = labels.get(task["id"], (task["purpose"], "untagged"))
            tasks.append({"label": label, "tag": tag, "status": task["status"],
                          "started": offset(task["started_at"]), "finished": offset(task["finished_at"])})
        return {"complete": phase == "complete" and bool(answers), "tasks": tasks, "verdicts": verdicts, "answers": answers}
    finally:
        lab.close()


def prepare():
    cq.execution.find_codex = lambda: FAKE_CODEX
    cq.RETRY_AFTER = 0.4          # the real delay is 15 minutes
    codex_tasks.subprocess = ScriptedSubprocess()
    actor.set_actor("operator")


def main():
    parser = argparse.ArgumentParser(description="Offline queue demo with scripted workers")
    parser.add_argument("--out", help="folder for the run's working files (default: a temporary folder)")
    args = parser.parse_args()
    prepare()
    temporary = None if args.out else tempfile.mkdtemp(prefix="agent-queue-demo-")
    root = Path(args.out or temporary)
    root.mkdir(parents=True, exist_ok=True)
    try:
        print("Scheduling run: scripted workers under the real supervisor (parallel limit 2)")
        run = scheduling_run(root / "scheduling")
        for task in run["tasks"]:
            print(f"  {task['started']:>5}s to {task['finished']:>5}s  {task['status']:<10} {task['tag']:<8} {task['label']}")
        print(f"  reviewer verdicts (scripted): {', '.join(run['verdicts'])}; "
              f"operator answer to the reviewer's card: {run['answers'][0] if run['answers'] else 'none'}")
        print(f"  finished the whole plan: {run['complete']}\n")
        drills = run_drills(root / "drills")
        print("Offline checks")
        for row in drills:
            print(f"  {'PASS' if row['passed'] else 'FAIL'}  {row['title']}")
            print(f"        injected: {row['injected']}")
            print(f"        expected: {row['expected']}")
            print(f"        observed: {row['observed']}")
        passed = sum(row["passed"] for row in drills)
        print(f"\n{passed}/{len(drills)} offline checks passed; scheduling run {'complete' if run['complete'] else 'INCOMPLETE'}")
        return 0 if passed == len(drills) and run["complete"] else 1
    finally:
        if temporary:
            shutil.rmtree(temporary, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
