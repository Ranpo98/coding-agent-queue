"""Service failures pause one queue until an operator resumes it."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import capacity_pause


def test_limit_detection_ignores_requirement_text_and_tool_errors(tmp_path):
    log = tmp_path / "run.log"
    log.write_text("user: show a usage limit banner\nERROR: disk quota exceeded in exec_command failed\n"
                   "ERROR: You've hit your usage limit. Try again later.\n", encoding="utf-8")
    assert capacity_pause.problem(log)["kind"] == "limit"
    log.write_text("user: show a usage limit banner\nERROR: disk quota exceeded in exec_command failed\n",
                   encoding="utf-8")
    assert capacity_pause.problem(log) is None



def test_access_errors_are_detected_only_on_error_lines(tmp_path):
    log = tmp_path / "run.log"
    for line in ("ERROR: 401 Unauthorized", "ERROR: invalid_api_key", "stream error: please sign in again"):
        log.write_text(f"user: fix the 403 handler\n{line}\n", encoding="utf-8")
        assert capacity_pause.problem(log)["kind"] == "access", line
    log.write_text("user: fix the 403 handler\nnote: the server returned 403 Forbidden\n", encoding="utf-8")
    assert capacity_pause.problem(log) is None


def test_plain_quota_wording_does_not_pause(tmp_path):
    log = tmp_path / "run.log"
    log.write_text("ERROR: test quota of the fixture was exceeded\n", encoding="utf-8")
    assert capacity_pause.problem(log) is None
    log.write_text("ERROR: insufficient_quota\n", encoding="utf-8")
    assert capacity_pause.problem(log)["kind"] == "limit"

def test_pause_requires_explicit_resume(tmp_path):
    first = capacity_pause.pause(tmp_path, "task-1", "limit", "ERROR: usage limit reached")
    second = capacity_pause.pause(tmp_path, "task-2", "limit", "ERROR: usage limit reached")
    assert first == second
    assert capacity_pause.stopped(tmp_path)["task"] == "task-1"
    capacity_pause.resume(tmp_path, "operator review")
    assert capacity_pause.stopped(tmp_path) is None
    assert capacity_pause.load(tmp_path)["resumed"][-1]["by"] == "operator review"
