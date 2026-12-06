"""Agent queue rules that the documentation relies on."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
QUEUE = ROOT / "agent_queue"
sys.path[:0] = [str(QUEUE / "tools"), str(QUEUE / "supervisor")]

import actor  # noqa: E402
import codex_queue as cq  # noqa: E402
import codex_queue_health as health  # noqa: E402
import codex_tasks  # noqa: E402
import confirm  # noqa: E402
from codex_processes import ProcessInfo  # noqa: E402

def valid_review():
    return {"verdict": "pass", "summary": "Fine.", "issues": [], "questions": [],
            "checks": {name: "ok" for name in codex_tasks.REVIEW_CHECKS}}


@pytest.fixture
def clean_actor():
    token = actor.ACTOR.set(actor.UNKNOWN)
    yield
    actor.ACTOR.reset(token)


def one_card(tmp_path):
    cards = confirm.Confirm(tmp_path)
    cards.add({"id": "one", "from": "lead", "question": "Accept?", "choices": ["yes", "no"]})
    return cards


def saved_answer(tmp_path):
    return json.loads((tmp_path / "confirmation_cards" / "one.json").read_text(encoding="utf-8"))["answer"]


@pytest.mark.parametrize("name, expected", [("lead", "lead"), ("queue", "queue"), ("operator", "operator"),
                                            ("someone else", "unknown"), ("", "unknown")])
def test_actor_is_recorded_only_when_known(clean_actor, name, expected):
    actor.set_actor(name)
    assert actor.who() == expected


def test_unset_actor_is_not_the_operator(tmp_path, clean_actor):
    cards = one_card(tmp_path)
    assert cards.answer("one", "yes")["answer"]["by"] == "unknown"
    assert saved_answer(tmp_path)["by"] == "unknown"


def test_saved_answer_names_the_real_actor(tmp_path, clean_actor):
    cards = one_card(tmp_path)
    actor.set_actor("lead")
    cards.answer("one", "yes")
    assert saved_answer(tmp_path)["by"] == "lead"


@pytest.mark.parametrize("text", [
    "NOT DONE: the file is missing", "Could not complete the task.", "I couldn't complete the task.",
    "I can’t complete this.", "Permission Denied while saving", "Failed to write the report", "Task failed",
    "Not done yet.", "No. Not done yet.", "No tests ran, and two items remain unresolved.",
])
def test_common_failure_phrases_are_found_in_any_case(text):
    assert health.result_problem(text)


@pytest.mark.parametrize("text", [
    'The log says "not done", which was fixed.', "The file named `write failed` was renamed.", "All checks passed.",
    "No unresolved issues remain.", "The review finished without rejected items.", "Nothing was rejected.",
])
def test_mentions_and_clean_results_are_not_failures(text):
    assert health.result_problem(text) is None


def test_apostrophes_do_not_hide_a_failure():
    assert health.result_problem("I can't say why, but it could not complete and it isn't usable")


def test_review_format_requires_exactly_the_four_named_checks():
    checks = codex_tasks.REVIEW_SCHEMA["properties"]["checks"]
    assert checks["required"] == list(codex_tasks.REVIEW_CHECKS)
    assert list(checks["properties"]) == list(codex_tasks.REVIEW_CHECKS)
    assert set(codex_tasks.ANSWER_SCHEMAS) == {"review"}


def test_valid_reviewer_answer_is_accepted(tmp_path):
    path = tmp_path / "answer.json"
    path.write_text(json.dumps(valid_review()), encoding="utf-8")
    assert codex_tasks.read_answer(path, codex_tasks.REVIEW_SCHEMA)["verdict"] == "pass"


@pytest.mark.parametrize("change, message", [
    ({"verdict": "looks good"}, "answer.verdict"),
    ({"checks": {"requirements": "ok"}}, "answer.checks.correctness is missing"),
    ({"checks": {**valid_review()["checks"], "extra": "x"}}, "answer.checks.extra is not allowed"),
    ({"issues": [{"where": "a", "what": "b", "severity": "fatal"}]}, "answer.issues[0].severity"),
    ({"questions": [{"topic": "t", "question": "q", "where": "w", "choices": ["a"], "recommend": True}]}, "recommend"),
])
def test_invalid_nested_reviewer_answers_are_refused(tmp_path, change, message):
    path = tmp_path / "answer.json"
    path.write_text(json.dumps({**valid_review(), **change}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="does not match its format") as error:
        codex_tasks.read_answer(path, codex_tasks.REVIEW_SCHEMA)
    assert message in str(error.value)


def test_reviewer_answer_that_is_not_json_is_refused(tmp_path):
    path = tmp_path / "answer.json"
    path.write_text("not json", encoding="utf-8")
    with pytest.raises(RuntimeError, match="not valid JSON"):
        codex_tasks.read_answer(path, codex_tasks.REVIEW_SCHEMA)


def queued(name, cwd):
    return {"id": name, "status": "queued", "remaining": [], "cwd": str(cwd)}


def supervisor(tmp_path, parallel=1):
    (tmp_path / cq.SETTINGS).write_text(json.dumps({"parallel": parallel}), encoding="utf-8")
    return cq.CodexQueue(tmp_path, processes=object(),
                         memory=lambda: {"available_physical_memory_percentage": 90, "committed_memory_percentage": 10})


def test_reviewer_command_is_read_only_and_names_its_answer_format(tmp_path, monkeypatch):
    seen = {}

    def fake_run(command, **options):
        seen["command"] = command
        Path(command[command.index("-o") + 1]).write_text(json.dumps(valid_review()), encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, b"", b"")

    monkeypatch.setattr(codex_tasks, "codex_command", lambda directory: ("codex", {}, ["-m", "test-model"]))
    monkeypatch.setattr(codex_tasks, "SCRATCH", tmp_path / "scratch")
    monkeypatch.setattr(codex_tasks.subprocess, "run", fake_run)
    answer, _, _ = codex_tasks.run_codex("Review this.", codex_tasks.REVIEW_SCHEMA, "review", tmp_path)
    command = seen["command"]
    assert answer["verdict"] == "pass"
    assert command[command.index("--sandbox") + 1] == "read-only"
    assert "--output-schema" in command


def test_codex_outside_the_queue_records_why_the_task_is_held(tmp_path):
    state = {"tasks": [queued("first", tmp_path)]}
    outside = ProcessInfo(4001, 0, "codex.exe", 13, ("codex.exe", "exec", "-m", "outside"))
    assert supervisor(tmp_path).next_to_start(state, [outside]) is None
    assert state["held"]["task"] == "first" and "outside the queue" in state["held"]["why"]


def test_queue_is_first_in_first_out_when_the_first_task_is_held(tmp_path):
    shared, other = tmp_path / "shared", tmp_path / "other"
    running = {**queued("running", shared), "status": "running", "members": []}
    state = {"tasks": [running, queued("first", shared), queued("second", other)]}
    assert supervisor(tmp_path, parallel=2).next_to_start(state, []) is None
    assert state["held"]["task"] == "first" and "same directory" in state["held"]["why"]
