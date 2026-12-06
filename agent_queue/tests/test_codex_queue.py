"""The test queue uses only temporary directories and its own Python process; it never calls Codex."""
import hashlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT / "supervisor"), str(PROJECT / "tools")]
import codex_queue as cq
from codex_processes import ProcessInfo, WindowsProcesses


class FakeChild:
    def __init__(self, backend, pid):
        self.backend, self.pid, self.code = backend, pid, None

    def poll(self):
        return self.code

    def close(self):
        self.backend.rows.pop(self.pid, None)
        return {"remaining": [], "errors": []}


class FakeProcesses:
    def __init__(self):
        self.rows, self.children, self.calls, self.stopped = {}, {}, [], []
        self.environments = []
        self.survive = False

    def snapshot(self, scope=None):
        return list(self.rows.values())

    def identity(self, pid):
        return self.rows[pid].created if pid in self.rows else None

    descendants = staticmethod(WindowsProcesses.descendants)

    def start(self, command, stdin_path, cwd, log, name, *, env=None):
        pid = 900000 + len(self.calls)
        self.calls.append((command, stdin_path.read_bytes(), cwd, name))
        self.environments.append(env)
        self.rows[pid] = ProcessInfo(pid, 0, "codex.exe", pid, tuple(command))
        child = self.children[pid] = FakeChild(self, pid)
        return child

    def stop_job(self, name):
        return {"remaining": [], "errors": []}

    def stop_tree(self, root, members=()):
        selected = {cq.identity(info): info for info in [root, *members, *self.descendants(root, self.snapshot())]}
        for info in selected.values():
            if self.identity(info.pid) == info.created:
                self.stopped.append(info.pid)
                if not self.survive:
                    self.rows.pop(info.pid)
                    if info.pid in self.children:
                        self.children[info.pid].code = 1
        return {"remaining": [info for info in selected.values() if self.identity(info.pid) == info.created],
                "errors": ["simulated access denied"] if self.survive else []}


class QueueTestCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="codex-queue-test-")).resolve()
        self.requirement = self.root / "requirement.md"
        self.requirement.write_text("Check only this requirement revision", encoding="utf-8")
        self.backend = FakeProcesses()
        self.notice = mock.Mock()
        self.queue = cq.CodexQueue(self.root / "state", self.notice, self.backend)
        self.queue.directory.mkdir()
        self.settings = {"model": "queue-main", "reasoning_effort": "high",
                         "subagent_model": "queue-child", "subagent_reasoning_effort": "high"}
        (self.queue.directory / "execution_settings.json").write_text(json.dumps(self.settings), encoding="utf-8")
        self.find = mock.patch.object(cq.execution, "find_codex", return_value=r"C:\test\codex.exe")
        self.find.start()
        self.addCleanup(self.find.stop)

    def add(self, purpose="test"):
        return self.queue.add(self.requirement, purpose, self.root, "lead")

    def state(self):
        return self.queue.list()


class QueueTests(QueueTestCase):
    def test_worker_environment_drops_codex_home_and_points_temp_into_the_task_folder(self):
        before = {name: os.environ.get(name) for name in ("TEMP", "TMP")}
        self.add()
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.root / "session-home")}):
            self.queue.tick()
        expected = self.root / "tmp"
        self.assertTrue(expected.is_dir())
        [environment] = self.backend.environments
        self.assertEqual((environment["TEMP"], environment["TMP"]), (str(expected), str(expected)))
        self.assertNotIn("CODEX_HOME", {key.upper() for key in environment})
        self.assertEqual({name: os.environ.get(name) for name in ("TEMP", "TMP")}, before)
        self.assertEqual(self.state()[0]["status"], "running")

    def test_an_uncreatable_task_temp_directory_does_not_start_a_process(self):
        (self.root / "tmp").write_bytes(b"not a directory")
        self.add()
        self.queue.tick()
        self.assertEqual(self.backend.calls, [])
        self.assertEqual(self.state()[0]["status"], "failed")
        self.assertIn(str(self.root / "tmp"), self.state()[0]["summary"])

    def test_add_records_md5_and_metadata_without_reading_settings(self):
        with mock.patch.object(cq.execution, "codex_settings", side_effect=AssertionError("enqueue cannot read settings")):
            task = self.add()
        self.assertEqual(task["md5"], hashlib.md5(self.requirement.read_bytes()).hexdigest())
        self.assertEqual(task["by"], "lead")
        self.assertEqual(task["status"], "queued")
        self.assertIsNone(task["pid"])
        self.assertEqual(Path(task["cwd"]), self.root)
        self.assertEqual(Path(task["requirement"]), self.requirement)
        self.assertTrue(task["queued_at"])
        self.assertTrue(Path(task["output"]).is_relative_to(self.queue.directory))
        self.assertEqual(json.loads(self.queue.path.read_text(encoding="utf-8"))["tasks"], self.state())

    def test_settings_are_read_at_start(self):
        settings_path = self.queue.directory / "execution_settings.json"
        settings_path.write_text(json.dumps({**self.settings, "model": "first", "reasoning_effort": "high"}), encoding="utf-8")
        self.add()
        settings_path.write_text(json.dumps({**self.settings, "model": "second", "reasoning_effort": "high"}), encoding="utf-8")
        self.queue.tick()
        command, prompt, cwd, _ = self.backend.calls[0]
        self.assertEqual(command[command.index("-m") + 1], "second")
        self.assertIn('model_reasoning_effort="high"', command)
        self.assertEqual(prompt, self.requirement.read_bytes())
        self.assertEqual(cwd, self.root)
        self.assertEqual(command[command.index("-C") + 1], str(self.root))
        self.assertEqual(command[command.index("--sandbox") + 1], "workspace-write")  # it must be able to hand its work back (only into -C)
        self.assertEqual(self.state()[0]["status"], "running")

    def test_subagent_settings_are_current(self):
        self.add()
        current = {**self.settings, "subagent_model": "changed-child",
                   "subagent_reasoning_effort": "medium"}
        (self.queue.directory / "execution_settings.json").write_text(json.dumps(current), encoding="utf-8")
        self.queue.tick()
        command = self.backend.calls[0][0]
        self.assertIn('agent_default_subagent_model="changed-child"', command)
        self.assertIn('agent_default_subagent_reasoning_effort="medium"', command)

    def test_changed_requirement_waits_for_lead_and_does_not_start(self):
        task = self.add()
        self.requirement.write_text("revised requirement", encoding="utf-8")
        self.queue.tick()
        self.assertEqual(self.state()[0]["status"], "waiting_for_lead")
        self.assertEqual(self.backend.calls, [])
        self.assertEqual(self.notice.call_args.args[0], "action")
        self.assertIn(task["id"], self.notice.call_args.args[1])
        self.assertIn(str(self.requirement), self.notice.call_args.args[1])

    def test_only_one_runs_and_then_next_task_starts(self):
        first, second = self.add("first entry"), self.add("second entry")
        self.queue.tick()
        self.queue.tick()
        self.assertEqual(len(self.backend.calls), 1)
        row = self.state()[0]
        Path(row["output"]).write_text("check done", encoding="utf-8")
        self.backend.children[row["pid"]].code = 0
        self.backend.rows.pop(row["pid"])
        self.queue.tick()
        self.assertEqual(len(self.backend.calls), 2)
        self.assertEqual([(row["id"], row["status"]) for row in self.state()], [(first["id"], "done"), (second["id"], "running")])
        self.assertEqual(self.state()[0]["summary"], "check done")
        # a finished job says so (who queued it and the summary), not only a failed one
        said = [c.args for c in self.notice.call_args_list] + [(n["kind"], n["text"]) for n in self.queue.read()["notices"]]
        self.assertTrue(any(kind == "action" and first["id"] in text and "lead" in text and "finished" in text
                            for kind, text in said))

    def test_external_exec_waits_even_without_model_flag(self):
        self.add()
        self.backend.rows[7] = ProcessInfo(7, 0, "codex.exe", 70, ("codex.exe", "exec", "-"))
        self.queue.tick()
        self.assertEqual(self.backend.calls, [])
        self.assertEqual(self.state()[0]["status"], "queued")

    def test_cancel_queued_task_never_starts(self):
        task = self.add()
        with mock.patch.object(self.backend, "snapshot", side_effect=AssertionError("An unstarted task does not inspect real processes")):
            self.queue.cancel(task["id"])
        self.queue.tick()
        self.assertEqual(self.backend.calls, [])
        self.assertEqual(self.state()[0]["status"], "cancelled")
        self.assertTrue(self.state()[0]["finished_at"])

    def test_cancel_does_not_kill_reused_pid(self):
        task = self.add()
        self.queue.tick()
        row = self.state()[0]
        self.backend.rows[row["pid"]] = replace(self.backend.rows[row["pid"]], created=123)
        self.queue.cancel(task["id"])
        self.assertNotIn(row["pid"], self.backend.stopped)
        self.assertEqual(self.backend.identity(row["pid"]), 123)

    def test_survivors_block_next_task_and_are_reported(self):
        task = self.add()
        self.add("next item")
        self.queue.tick()
        self.backend.survive = True
        cancelled = self.queue.cancel(task["id"])
        self.assertTrue(cancelled["remaining"])
        self.assertIsNone(cancelled["finished_at"])
        self.queue.tick()
        self.assertEqual(len(self.backend.calls), 1)
        self.assertEqual(self.notice.call_args.args[0], "failed")

    def test_restart_marks_interrupted_task_failed_and_retries_once_later(self):
        self.add()
        self.queue.tick()
        self.backend.rows.clear()
        restarted = cq.CodexQueue(self.queue.directory, self.notice, self.backend)
        restarted.tick()
        self.assertEqual(self.state()[0]["status"], "failed")
        self.assertIn("exited after supervisor restart", self.state()[0]["summary"])
        self.assertEqual(len(self.backend.calls), 1)  # re-run once, but only after RETRY_AFTER
        self.assertEqual(self.state()[1]["retry_of"], self.state()[0]["id"])
        self.assertIn("interrupted by supervisor restart", self.state()[1]["resume_note"])

    def test_patrol_keeps_running_queue_descendants(self):
        self.add()
        self.queue.tick()
        row = self.state()[0]
        self.backend.rows[55] = ProcessInfo(55, row["pid"], "codex.exe", row["created"] + 1,
                                            ("codex.exe", "exec", "-m", "test"))
        self.queue.patrol()
        self.assertEqual(self.backend.stopped, [])
        self.assertEqual([info["pid"] for info in json.loads((self.queue.directory / "codex_patrol.json").read_text(encoding="utf-8"))["found"]], [row["pid"], 55])

    def test_patrol_ignores_non_exec_modes_and_quoted_text(self):
        commands = [
            ("codex.exe", ("codex.exe", "app")),
            ("codex.exe", ("codex.exe", "exec-server", "exec", "-m", "x")),
            ("codex.exe", ("codex.exe", "exec", "-")),
            ("bash.exe", ("bash.exe", "-c", "echo 'codex exec -m x'")),
            ("powershell.exe", ("powershell.exe", "-Command", "Write-Output 'codex exec -m x'")),
            ("python.exe", ("python.exe", "-c", "codex exec -m x")),
        ]
        for pid, (name, argv) in enumerate(commands, 10):
            self.backend.rows[pid] = ProcessInfo(pid, 0, name, pid, argv)
        self.assertEqual(self.queue.patrol()["found"], [])
        self.assertEqual(self.backend.stopped, [])

    def test_patrol_stops_external_exec(self):
        self.backend.rows[4] = ProcessInfo(4, 0, "codex.exe", 4, ("codex.exe", "exec", "-m", "fake"))
        result = self.queue.patrol()
        self.assertEqual(self.backend.stopped, [4])
        self.assertTrue(all(not row["remaining"] for row in result["stopped"]))
        self.assertTrue(all(call.args[0] == "failed" for call in self.notice.call_args_list))

    def test_multiple_queue_instances_do_not_lose_concurrent_adds(self):
        other = cq.CodexQueue(self.queue.directory, processes=self.backend)
        errors = []
        def add(queue):
            try:
                for i in range(10):
                    queue.add(self.requirement, str(i), self.root)
            except Exception as error:
                errors.append(error)
        threads = [threading.Thread(target=add, args=(queue,)) for queue in (self.queue, other)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertFalse(errors)
        self.assertEqual(len(self.state()), 20)
        self.assertEqual(len({row["id"] for row in self.state()}), 20)

    def test_close_failure_blocks_next_task(self):
        self.add()
        self.add("next item")
        self.queue.tick()
        row = self.state()[0]
        child = self.backend.children[row["pid"]]
        child.code = 0
        self.backend.rows.pop(row["pid"])
        Path(row["output"]).write_text("done", encoding="utf-8")
        with mock.patch.object(child, "close", return_value={"remaining": [], "errors": ["cannot verify"]}):
            self.queue.tick()
        self.assertEqual(self.state()[0]["status"], "failed")
        self.assertTrue(self.state()[0]["cleanup_pending"])
        self.assertIsNone(self.state()[0]["finished_at"])
        self.assertEqual(len(self.backend.calls), 1)
        self.queue.tick()
        self.assertEqual(len(self.backend.calls), 1)

    def test_newly_discovered_survivor_is_persisted(self):
        task = self.add()
        self.queue.tick()
        orphan = ProcessInfo(123, 999, "python.exe", 123, None)
        def stop(root, members):
            self.backend.rows[orphan.pid] = orphan
            self.backend.rows.pop(root.pid)
            return {"remaining": [orphan], "errors": ["child processes remain"]}
        with mock.patch.object(self.backend, "stop_tree", side_effect=stop):
            result = self.queue.cancel(task["id"])
        self.assertEqual([info["pid"] for info in result["remaining"]], [123])
        self.assertTrue(result["cleanup_pending"])

    def test_cancel_cleanup_error_returns_nonzero(self):
        task = self.add()
        self.queue.tick()
        row = self.state()[0]
        self.backend.rows.pop(row["pid"])
        with mock.patch.object(self.backend, "stop_job", return_value={"remaining": [], "errors": ["cannot verify"]}):
            result = self.queue.cancel(task["id"])
        self.assertIsNone(result["finished_at"])
        with mock.patch.object(cq.CodexQueue, "cancel", return_value=result), redirect_stdout(io.StringIO()):
            self.assertEqual(cq.main(["cancel", task["id"]], directory=self.queue.directory), 1)

    def test_cli_add_list_cancel(self):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cq.main(["add", str(self.requirement), "--purpose", "CLI", "--directory", str(self.root), "--by", "lead"],
                                     directory=self.queue.directory), 0)
        task = json.loads(output.getvalue())
        self.assertEqual((task["cwd"], task["status"]), (str(self.root), "queued"))
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cq.main(["list"], directory=self.queue.directory), 0)
        self.assertEqual(json.loads(output.getvalue())[0]["id"], task["id"])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cq.main(["cancel", task["id"]], directory=self.queue.directory), 0)

    def test_running_state_records_the_identity_seen_in_the_process_table(self):
        start = self.backend.start
        def started(*args, **kwargs):
            child = start(*args, **kwargs)
            self.backend.rows[child.pid] = replace(self.backend.rows[child.pid], ppid=123, argv=("codex.exe", "exec", "--seen"))
            return child
        self.add()
        with mock.patch.object(self.backend, "start", side_effect=started):
            self.queue.tick()
        member = self.state()[0]["members"][0]
        self.assertEqual(member["ppid"], 123)
        self.assertIn("--seen", member["argv"])

    def test_close_failure_still_closes_other_owned_children(self):
        self.add()
        second = self.add("second entry")
        self.queue.tick()
        other = FakeChild(self.backend, 910000)
        self.queue.children[second["id"]] = other
        with mock.patch.object(self.queue, "cancel", side_effect=RuntimeError("simulated cancel query failed")) as cancel, \
                mock.patch.object(other, "close", wraps=other.close) as close:
            with self.assertRaisesRegex(RuntimeError, "simulated cancel query failed"):
                self.queue.close()
        self.assertEqual(cancel.call_count, 2)
        close.assert_called_once()
        self.assertFalse(self.queue.children)
        self.assertTrue(self.queue.closing.is_set())


class QueueHealthTests(QueueTestCase):
    def setUp(self):
        super().setUp()
        # a fixed current clock for the queue and the notice log, moved forward by at()
        self.origin = datetime.now(timezone.utc).replace(microsecond=0)
        queue_clock = mock.patch.object(cq, "now", return_value=self.origin.isoformat())
        notice_clock = mock.patch.object(cq.execution, "now", return_value=self.origin.isoformat())
        self.clock, self.notice_clock = queue_clock.start(), notice_clock.start()
        self.addCleanup(queue_clock.stop)
        self.addCleanup(notice_clock.stop)
        self.manager = cq.execution.NoticeLog(self.queue.directory)

    def at(self, seconds):
        stamp = (self.origin + timedelta(seconds=seconds)).isoformat()
        self.clock.return_value = self.notice_clock.return_value = stamp
        return stamp

    def update_task(self, task_id, **values):
        with self.queue.transaction():
            state = self.queue.read()
            task = next(task for task in state["tasks"] if task["id"] == task_id)
            task.update(values)
            self.queue.save(state)
        return task

    def failure_notices(self):
        return [call.args[1] for call in self.notice.call_args_list if call.args[0] == "failed"]

    def health(self):
        report = self.queue.health()
        self.queue.flush_notices()
        return report["queue_health"]

    def repeat_until(self, seconds, start=0, **changes):
        for second in range(start, seconds + 1, 5):
            self.at(second)
            self.manager.add_notice(changes.get("kind", "warning"), changes.get("text", "same fault"),
                                    task=str(second % 2), title=changes.get("title", "test notice"))

    def test_repeated_notices_escalate_once_after_thirty_minutes_and_rearm_after_a_gap(self):
        self.repeat_until(1800)
        self.assertEqual(self.health()["status"], "ok")
        self.repeat_until(1805, start=1805)
        result = self.health()
        self.assertEqual(result["status"], "stuck")
        reason = result["reasons"][0]
        self.assertEqual((reason["code"], reason["count"], reason["since"]),
                         ("repeat notice", 362, self.origin.isoformat()))
        self.assertIn("warning / test notice", self.failure_notices()[0])
        self.assertIn("same fault", self.failure_notices()[0])
        self.health()
        restarted = cq.CodexQueue(self.queue.directory, self.notice, self.backend)
        restarted.health()
        restarted.flush_notices()
        self.assertEqual(len(self.failure_notices()), 1)
        self.at(1821)
        self.assertEqual(self.health()["status"], "ok")
        self.repeat_until(3630, start=1825)
        self.health()
        self.assertEqual(len(self.failure_notices()), 2)

    def test_notice_kind_title_and_text_define_separate_repeat_episodes(self):
        for second, values in [(0, {}), (5, {"kind": "info"}), (10, {"title": "another title"}),
                               (15, {"text": "another body"})]:
            self.repeat_until(second, start=second, **values)
        rows = json.loads((self.queue.directory / cq.health.REPEATS_FILE).read_text(encoding="utf-8"))
        self.assertEqual([row["count"] for row in rows], [1, 1, 1, 1])
        self.assertEqual(self.health()["status"], "ok")

    def test_loop_errors_are_counted_without_flooding_notice_history_and_recover(self):
        self.add()
        self.queue.add_notice = self.manager.add_notice
        with mock.patch.object(self.backend, "snapshot", side_effect=PermissionError("simulated access denied")):
            for seconds in range(0, 1801, 5):
                self.at(seconds)
                report = self.queue.cycle()
            self.assertFalse(any(row["code"] == "repeat notice" for row in report["queue_health"]["reasons"]))
            self.at(1805)
            report = self.queue.cycle()
            self.queue.cycle()
        state = self.queue.read()
        self.assertEqual(state["scheduler_error"]["count"], 363)
        self.assertTrue(any(row["code"] == "repeat notice" for row in report["queue_health"]["reasons"]))
        history = [json.loads(line) for line in self.manager.history_path().read_text(encoding="utf-8").splitlines()]
        self.assertEqual(sum(row.get("text", "").startswith("Codex queue paused this scheduling pass") for row in history), 1)
        self.at(1810)
        self.queue.cycle()
        self.assertIsNone(self.queue.read()["scheduler_error"])
        self.assertEqual(self.queue.read()["last_error"]["text"], "simulated access denied")
        with mock.patch.object(self.backend, "snapshot", side_effect=PermissionError("simulated access denied")):
            self.at(1815)
            self.queue.cycle()
        self.assertEqual(self.queue.read()["scheduler_error"]["count"], 1)
        history = [json.loads(line) for line in self.manager.history_path().read_text(encoding="utf-8").splitlines()]
        self.assertEqual(sum(row.get("text", "").startswith("Codex queue paused this scheduling pass") for row in history), 2)

    def test_scheduler_repeat_episode_survives_queue_reconstruction(self):
        self.add()
        with mock.patch.object(self.backend, "snapshot", side_effect=PermissionError("simulated access denied")):
            self.queue.cycle()
            first = self.queue.read()["scheduler_error"]
            restarted = cq.CodexQueue(self.queue.directory, self.notice, self.backend)
            self.at(5)
            restarted.cycle()
        episode = restarted.read()["scheduler_error"]
        self.assertEqual((episode["id"], episode["count"]), (first["id"], 2))
        self.assertEqual(len(self.failure_notices()), 1)

    def test_waiting_over_thirty_minutes_is_flagged_even_with_another_task_running(self):
        running, waiting = self.add("earlier task"), self.add("still queued")
        self.update_task(running["id"], status="running", started_at=self.origin.isoformat())
        self.at(1800)
        self.assertEqual(self.health()["status"], "ok")
        self.at(1801)
        report = self.queue.health(error="last simulated error", scheduling=True)["queue_health"]
        self.queue.flush_notices()
        reason = next(row for row in report["reasons"] if row["code"] == "queued_timeout")
        self.assertEqual((reason["task_id"], reason["wait_seconds"]), (waiting["id"], 1801))
        self.assertIn("still queued", reason["reason"])
        self.assertIn("last simulated error", reason["reason"])
        self.health()
        self.assertEqual(sum(waiting["id"] in text for text in self.failure_notices()), 1)
        self.update_task(waiting["id"], status="running")
        self.assertFalse(any(row["code"] == "queued_timeout" for row in self.health()["reasons"]))

    def test_finished_task_is_flagged_after_one_hour_until_cli_pickup_is_recorded(self):
        task = self.add()
        self.update_task(task["id"], status="failed", finished_at=self.origin.isoformat())
        self.at(3600)
        self.assertEqual(self.health()["status"], "ok")
        self.at(3601)
        self.assertEqual(self.health()["reasons"][0]["code"], "not picked up after completion")
        self.health()
        self.assertEqual(len(self.failure_notices()), 1)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cq.main(["pickup", task["id"], "--who", "lead"], self.queue.directory), 0)
        picked = self.state()[0]
        self.assertEqual((picked["picked_up_at"], picked["picked_up_by"]), (self.clock.return_value, "lead"))
        self.at(3605)
        self.queue.pickup(task["id"], "other actor")
        self.assertEqual(self.state()[0]["picked_up_by"], "lead")
        self.assertEqual(self.health()["status"], "ok")

    def test_pickup_rejects_unknown_running_and_unverified_cleanup_tasks(self):
        task = self.add()
        for task_id in ["missing", task["id"]]:
            with self.assertRaises(ValueError):
                self.queue.pickup(task_id, "lead")
        self.update_task(task["id"], status="done", finished_at=self.origin.isoformat(), cleanup_pending=True)
        with self.assertRaisesRegex(ValueError, "process exited"):
            self.queue.pickup(task["id"], "lead")

    def finish(self, text, code=0):
        task = self.add()
        self.queue.tick()
        running = next(row for row in self.state() if row["id"] == task["id"])
        Path(running["output"]).write_text(text, encoding="utf-8")
        self.backend.children[running["pid"]].code = code
        self.backend.rows.pop(running["pid"])
        self.queue.tick()
        return next(row for row in self.state() if row["id"] == task["id"])

    def test_concurrent_notice_flushes_deliver_a_threshold_alert_once(self):
        with self.queue.transaction():
            state = self.queue.read()
            self.queue.notice(state, "failed", "threshold alert")
            self.queue.save(state)
        entered, release, duplicate = threading.Event(), threading.Event(), threading.Event()
        calls, failures = [], []

        def deliver(*args, **kwargs):
            calls.append(args)
            if len(calls) > 1:
                duplicate.set()
            entered.set()
            release.wait(2)

        def flush():
            try:
                self.queue.flush_notices()
            except Exception as error:
                failures.append(error)

        self.queue.add_notice = deliver
        first, second = threading.Thread(target=flush), threading.Thread(target=flush)
        first.start()
        try:
            self.assertTrue(entered.wait(2))
            second.start()
            self.assertFalse(duplicate.wait(.05))
        finally:
            release.set()
            first.join(2)
            if second.ident is not None:
                second.join(2)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual((len(calls), failures, self.queue.read()["notices"]), (1, [], []))

    def test_failed_notice_delivery_retains_the_outbox_for_the_next_cycle(self):
        with self.queue.transaction():
            state = self.queue.read()
            self.queue.notice(state, "failed", "threshold alert")
            self.queue.save(state)
        self.notice.side_effect = OSError("simulated notice write failed")
        with self.assertRaisesRegex(OSError, "simulated notice write failed"):
            self.queue.flush_notices()
        self.assertEqual(len(self.queue.read()["notices"]), 1)
        self.notice.side_effect = None
        self.queue.flush_notices()
        self.assertEqual(self.queue.read()["notices"], [])

    def test_patrol_recovery_clears_its_error_without_clearing_scheduler_errors(self):
        with mock.patch.object(self.backend, "snapshot", side_effect=PermissionError("simulated patrol error")):
            with self.assertRaises(PermissionError):
                self.queue.patrol()
        self.at(5)
        result = self.queue.cycle()["queue_health"]
        self.assertEqual([row["code"] for row in result["reasons"]], ["process patrol error"])
        self.at(10)
        self.queue.health(error="independent scheduling error", scheduling=True)
        result = self.queue.patrol()["queue_health"]
        self.assertEqual([row["code"] for row in result["reasons"]], ["scheduling error"])
        self.at(15)
        self.assertEqual(self.queue.cycle()["queue_health"]["status"], "ok")

    def test_nonzero_exit_with_failure_reply_is_also_not_done(self):
        row = self.finish("not done; read rejected", code=1)
        self.assertEqual(row["status"], "not_done")
        self.assertIn("not done; read rejected", self.failure_notices()[-1])

    def test_failure_word_table_marks_zero_exit_results_as_not_done_and_quotes_first_line(self):
        for word in json.loads(cq.health.FAILURE_WORDS.read_text(encoding="utf-8")):
            with self.subTest(word=word):
                row = self.finish("run check record\n" + "normal detail" * 220 + word)
                self.assertEqual((row["status"], row["result_failure_word"]), ("not_done", word))
                self.assertIn("run check record", self.failure_notices()[-1])
                self.assertNotIn("normal detail", self.failure_notices()[-1])
        self.assertEqual(self.finish("File generated; issue resolved; verification passed")["status"], "done")
        self.assertEqual(self.finish("")["status"], "not_done")

    def test_quoted_failure_words_are_mentions_not_failures(self):
        reply = "Updated codex_queue.py and delivered changes.diff.\nThe reply matched the word list entry “not done”; a task with “read rejected” is not counted, and `not generated` also counts."
        self.assertEqual(self.finish(reply)["status"], "done")
        self.assertEqual(self.finish("Both versions were not generated; name the copy report_v2.txt")["status"], "not_done")

    def test_failure_words_are_editable(self):
        table = self.root / "custom_failure_words.json"
        table.write_text(json.dumps(["waiting for completion"]), encoding="utf-8")
        with mock.patch.object(cq.health, "FAILURE_WORDS", table):
            self.assertEqual(self.finish("waiting for completion")["status"], "not_done")
            self.assertEqual(self.finish("not done")["status"], "done")

    def test_health_checks_done_task_without_result_check_once(self):
        for task_id, text in [("t1", "not generated changes.diff"),
                              ("t2", "read rejected; unresolved this run")]:
            task = self.add()
            output = self.root / (task_id + ".md")
            output.write_text(text, encoding="utf-8")
            self.update_task(task["id"], id=task_id, status="done", output=str(output),
                             finished_at=self.origin.isoformat())
        self.assertEqual(self.health()["status"], "stuck")
        self.health()
        self.assertEqual([row["status"] for row in self.state()], ["not_done", "not_done"])
        self.assertEqual(len(self.failure_notices()), 2)
        self.assertIn("not generated changes.diff", self.failure_notices()[0])
        self.assertIn("read rejected; unresolved this run", self.failure_notices()[1])

    def test_unreadable_new_result_still_closes_the_exited_child_and_saves_failure(self):
        task = self.add()
        self.queue.tick()
        running = self.state()[0]
        output = Path(running["output"])
        output.write_text("check record", encoding="utf-8")
        self.backend.children[running["pid"]].code = 0
        self.backend.rows.pop(running["pid"])
        read_text = Path.read_text

        def read(target, *args, **kwargs):
            if target == output:
                raise PermissionError("simulated result read rejected")
            return read_text(target, *args, **kwargs)

        with mock.patch.object(Path, "read_text", read):
            self.queue.tick()
            self.assertEqual(self.health()["status"], "stuck")
        ended = self.state()[0]
        self.assertEqual(ended["status"], "failed")
        self.assertIsNotNone(ended["finished_at"])
        self.assertNotIn(task["id"], self.queue.children)
        self.assertIn("simulated result read rejected", ended["summary"])

    def test_patrol_error_without_since_field_is_readable(self):
        cq.atomic_json(self.queue.directory / "codex_patrol.json",
                       {"at": self.origin.isoformat(), "patrol_at": self.origin.isoformat(),
                        "patrol_error": "previous patrol error"})
        result = self.health()
        self.assertEqual((result["reasons"][0]["code"], result["since"]),
                         ("process patrol error", self.origin.isoformat()))
        self.assertTrue(any("previous patrol error" in text for text in self.failure_notices()))

    def test_unreadable_result_does_not_prevent_health_files(self):
        task = self.add()
        self.update_task(task["id"], status="done", finished_at=self.origin.isoformat())
        report = self.health()
        self.assertEqual(report["reasons"][0]["code"], "cannot verify result")
        self.assertEqual(self.queue.read()["queue_health"]["status"], "stuck")

    def test_snapshot_failure_still_updates_patrol_health(self):
        first = self.queue.patrol()
        self.at(60)
        with mock.patch.object(self.backend, "snapshot", side_effect=PermissionError("simulated snapshot unreadable")):
            with self.assertRaisesRegex(PermissionError, "simulated snapshot unreadable"):
                self.queue.patrol()
        report = json.loads((self.queue.directory / "codex_patrol.json").read_text(encoding="utf-8"))
        self.assertEqual((report["at"], report["patrol_at"]), (self.clock.return_value, self.clock.return_value))
        self.assertEqual(report["snapshot_at"], first["snapshot_at"])
        self.assertEqual(report["queue_health"]["status"], "stuck")
        self.assertIn("simulated snapshot unreadable", report["patrol_error"])
        self.assertEqual(self.queue.read()["queue_health"], report["queue_health"])
        self.assertEqual(self.backend.stopped, [])

    def test_empty_queue_health_and_cli_never_take_a_snapshot_or_start_processes(self):
        with mock.patch.object(self.backend, "snapshot", side_effect=AssertionError("should not take a snapshot")), \
                mock.patch.object(cq, "WindowsProcesses", return_value=self.backend):
            self.queue.cycle()
            self.at(60)
            report = self.queue.cycle()
            self.assertEqual(report["queue_health"]["at"], self.clock.return_value)
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(cq.main(["health"], self.queue.directory), 0)
            self.assertEqual(json.loads(output.getvalue())["queue_health"]["status"], "ok")
        self.assertEqual((self.backend.calls, self.backend.stopped), ([], []))


@unittest.skipUnless(os.name == "nt", "native Windows process tree")
class NativeProcessTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="codex-queue-process-test-")).resolve()
        self.backend = WindowsProcesses()
        self.stdin = self.root / "stdin.txt"
        self.stdin.write_text("", encoding="utf-8")
        self.children = []
        self.addCleanup(self.close_children)

    def close_children(self):
        for child in self.children:
            result = child.close()
            self.assertEqual(result["remaining"], [])
            self.assertEqual(result["errors"], [])

    def start_fake(self, code):
        name = "Local\\AgentQueueCodex-test-" + os.urandom(8).hex()
        child = self.backend.start([sys.executable, "-c", code], self.stdin, self.root,
                                   self.root / f"test-{len(self.children)}.log", name)
        self.children.append(child)
        return child

    def wait_file(self, file):
        deadline = time.monotonic() + 5
        while not file.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(file.exists(), "test subprocess wrote no readiness file")
        return int(file.read_text(encoding="utf-8"))

    def test_cancel_ends_real_fake_process_tree_and_verifies_every_pid(self):
        child_file = self.root / "child.pid"
        code = ("import subprocess,sys,time,pathlib; "
                "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'],creationflags=0x08000000); "
                f"pathlib.Path({str(child_file)!r}).write_text(str(p.pid),encoding='utf-8'); time.sleep(60)")
        child = self.start_fake(code)
        descendant = self.wait_file(child_file)
        root = next(info for info in self.backend.snapshot(scope={child.pid}) if info.pid == child.pid)
        before = self.backend.descendants(root, self.backend.snapshot(scope={child.pid}))
        self.assertIn(descendant, [info.pid for info in before])
        queue = cq.CodexQueue(self.root / "queue", processes=self.backend)
        task = queue.add(self.stdin, "test cancellation", self.root)
        with queue.transaction():
            state = queue.read()
            state["tasks"][0].update(status="running", pid=root.pid, created=root.created, members=[asdict(root), *map(asdict, before)])
            queue.save(state)
        cancelled = queue.cancel(task["id"])
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(cancelled["remaining"], [])
        self.assertNotEqual(self.backend.identity(root.pid), root.created)
        for info in before:
            self.assertNotEqual(self.backend.identity(info.pid), info.created)
        self.assertIsNotNone(child.poll())

    def test_patrol_ends_only_the_fake_process_with_injected_codex_command(self):
        child = self.start_fake("import time; time.sleep(60)")
        actual = next(info for info in self.backend.snapshot(scope={child.pid}) if info.pid == child.pid)
        fake = replace(actual, name="codex.exe", argv=("codex.exe", "exec", "-m", "fake"))
        queue = cq.CodexQueue(self.root / "queue", mock.Mock(), self.backend)
        # Only the candidate list is simulated; termination uses real identities and real handles.
        with mock.patch.object(self.backend, "snapshot", side_effect=lambda **kwargs: [fake] if self.backend.identity(fake.pid) == fake.created else []):
            result = queue.patrol()
        self.assertEqual([row["pid"] for row in result["stopped"]], [child.pid])
        self.assertEqual(result["stopped"][0]["remaining"], [])
        self.assertNotEqual(self.backend.identity(child.pid), actual.created)

    def test_snapshot_skips_shells_it_cannot_open_but_not_codex(self):
        """A shell that cannot be opened must not make the snapshot fail or block the queue."""
        child = self.start_fake("import time; time.sleep(60)")
        table = [(child.pid, os.getpid(), "python.exe"), (999990, 4, "powershell.exe"), (999991, 4, "bash.exe")]
        real_identity = self.backend.identity

        def identity(pid):
            if pid >= 999990:
                raise PermissionError(13, "access denied.", None, 5)
            return real_identity(pid)

        with mock.patch("platform_support._process_table", return_value=table), \
                mock.patch.object(self.backend, "identity", side_effect=identity):
            rows = self.backend.snapshot()
            self.assertEqual([row.pid for row in rows], [child.pid])
            table.append((999992, 4, "codex.exe"))
            with self.assertRaisesRegex(PermissionError, "999992.*codex exec"):
                self.backend.snapshot()

    def test_reads_the_test_process_command_line(self):
        code = "import time; time.sleep(60)"
        child = self.start_fake(code)
        actual = next(info for info in self.backend.snapshot(scope={child.pid}) if info.pid == child.pid)
        self.assertEqual(self.backend._argv(actual)[1:], ("-c", code))

    def test_job_close_ends_descendants_after_parent_exits(self):
        child_file = self.root / "orphan.pid"
        code = ("import subprocess,sys,pathlib; "
                "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'],creationflags=0x08000000); "
                f"pathlib.Path({str(child_file)!r}).write_text(str(p.pid),encoding='utf-8')")
        child = self.start_fake(code)
        pid = self.wait_file(child_file)
        created = self.backend.identity(pid)
        deadline = time.monotonic() + 5
        while child.poll() is None and time.monotonic() < deadline:
            time.sleep(.02)
        info = next(row for row in self.backend.snapshot(scope={pid}) if row.pid == pid)
        self.addCleanup(self.backend.stop_tree, info)
        result = child.close()
        self.assertEqual(result["remaining"], [])
        self.assertNotEqual(self.backend.identity(pid), created)


class DeferredAndRetryTests(QueueTestCase):
    """Feed deferred work and retry a worker failure once."""

    def run_to_end(self, code, text=None):
        row = next(task for task in self.state() if task["status"] == "running")
        if text is not None:
            Path(row["output"]).write_text(text, encoding="utf-8")
        self.backend.children[row["pid"]].code = code
        self.backend.rows.pop(row["pid"])
        self.queue.tick()
        return next(task for task in self.state() if task["id"] == row["id"])

    def test_a_non_zero_exit_is_requeued_once_later_with_a_resume_note(self):
        first = self.add("flaky task")
        self.queue.tick()
        failed = self.run_to_end(1)
        self.assertEqual(failed["status"], "failed")
        again = next(task for task in self.state() if task.get("retry_of") == first["id"])
        self.assertEqual((failed["retried_as"], failed["picked_up_by"]), (again["id"], "retry"))
        self.assertEqual(again["status"], "queued")
        self.queue.tick()
        self.assertEqual(len(self.backend.calls), 1)  # waits RETRY_AFTER before running again
        rows = self.queue.read()
        next(task for task in rows["tasks"] if task["id"] == again["id"])["not_before"] = cq.now()
        self.queue.save(rows)
        self.queue.tick()
        self.assertEqual(len(self.backend.calls), 2)
        stdin = self.backend.calls[-1][1].decode("utf-8")
        self.assertTrue(stdin.startswith("(queue retry") and "Codex exit code 1" in stdin and stdin.endswith("Check only this requirement revision"))
        second = self.run_to_end(1)
        self.assertEqual(second["status"], "failed")
        self.assertNotIn("retried_as", second)  # only once
        self.assertEqual(sum(1 for task in self.state() if task["status"] == "queued"), 0)

    def test_a_zero_exit_that_says_not_done_is_not_requeued(self):
        self.add()
        self.queue.tick()
        self.assertEqual(self.run_to_end(0, "not done: read rejected")["status"], "not_done")
        self.assertFalse(any(task.get("retry_of") for task in self.state()))

    def test_deferred_items_feed_one_item_each_time_the_queue_is_empty_in_order(self):
        first = self.queue.defer(self.requirement, "first item", self.root)
        second = self.queue.defer(self.requirement, "second item", self.root)
        self.assertEqual(self.queue.feed()["task"], self.state()[0]["id"])
        self.assertIsNone(self.queue.feed())  # something is queued
        self.queue.tick()
        self.assertIsNone(self.queue.feed())  # something is running
        self.run_to_end(0, "done")
        fed = self.queue.feed()
        self.assertEqual(fed["purpose"], "second item")
        items = {row["id"]: row for row in self.queue.deferred()["items"]}
        self.assertEqual([items[first["id"]]["state"], items[second["id"]]["state"]], ["scheduled", "scheduled"])
        self.assertEqual(self.state()[-1]["by"], "lead")

    def test_a_deferred_item_that_cannot_be_queued_is_marked_and_the_next_one_goes(self):
        gone = self.root / "gone"
        gone.mkdir()
        self.queue.defer(self.requirement, "bad_item", gone)
        self.queue.defer(self.requirement, "good_item", self.root)
        gone.rmdir()
        self.assertEqual(self.queue.feed()["state"], "unschedulable")
        self.assertEqual(self.queue.feed()["state"], "scheduled")
        self.assertEqual([task["purpose"] for task in self.state()], ["good_item"])
        self.assertTrue(any("bad_item" in row["text"] and "not added to the queue" in row["text"] for row in self.queue.read()["notices"]))

    def test_cli_defer_and_list(self):
        with redirect_stdout(io.StringIO()):
            code = cq.main(["defer", str(self.requirement), "--purpose", "CLI", "--directory", str(self.root)],
                           directory=self.queue.directory)
        self.assertEqual(code, 0)
        out = io.StringIO()
        with redirect_stdout(out):
            cq.main(["deferred-list"], directory=self.queue.directory)
        self.assertEqual([row["purpose"] for row in json.loads(out.getvalue())], ["CLI"])

    def test_withdraw_deferred_keeps_the_record_and_refuses_items_already_queued(self):
        """Items completed outside the queue can be withdrawn while pending, and their records are kept. A scheduled item cannot be withdrawn."""
        done = self.queue.defer(self.requirement, "already handled elsewhere", self.root)
        keep = self.queue.defer(self.requirement, "keep", self.root)
        with redirect_stdout(io.StringIO()):
            code = cq.main(["withdraw-deferred", done["id"], "--why", "completed elsewhere"], directory=self.queue.directory)
        self.assertEqual(code, 0)
        rows = {row["id"]: row for row in self.queue.deferred()["items"]}
        self.assertEqual(rows[done["id"]]["state"], "withdrawn")
        self.assertEqual(rows[done["id"]]["withdrawn"]["why"], "completed elsewhere")
        self.assertEqual(self.queue.feed()["purpose"], "keep")  # Do not schedule a cancelled task again.
        with self.assertRaises(ValueError):
            self.queue.withdraw_deferred(keep["id"], "already scheduled")
        with self.assertRaises(ValueError):
            self.queue.withdraw_deferred("no such item", "x")


class ServicePauseTests(QueueTestCase):
    def test_service_limit_pauses_and_retains_task_until_explicit_resume(self):
        first = self.add("limited task")
        self.queue.tick()
        task = self.state()[0]
        (Path(task["output"]).parent / "run.log").write_text(
            "ERROR: You've hit your usage limit. Try again later.\n", encoding="utf-8")
        self.backend.children[task["pid"]].code = 1
        self.backend.rows.pop(task["pid"])
        self.queue.tick()

        rows = self.state()
        self.assertEqual([row["status"] for row in rows], ["failed", "queued"])
        self.assertEqual(rows[1]["paused_retry_of"], first["id"])
        self.assertIsNotNone(cq.capacity_pause.stopped(self.queue.directory))
        self.assertEqual(len(self.backend.calls), 1)
        self.queue.tick()
        self.assertEqual(len(self.backend.calls), 1)

        cq.capacity_pause.resume(self.queue.directory, "operator review")
        self.queue.tick()
        self.assertEqual(len(self.backend.calls), 2)
        self.assertIsNone(cq.capacity_pause.stopped(self.queue.directory))



class ParallelTests(QueueTestCase):
    """Two parallel Codex tasks. Read parallel from settings; before launching the second, guard memory, and avoid the same directory."""

    def setUp(self):
        super().setUp()
        self.mem = {"available_physical_memory_percentage": 50.0, "committed_memory_percentage": 50.0}
        self.queue = cq.CodexQueue(self.queue.directory, self.notice, self.backend,
                                   memory=lambda: dict(self.mem))
        (self.queue.directory / cq.SETTINGS).write_text(json.dumps({"parallel": 2}), encoding="utf-8")

    def folder(self, name):
        path = self.root / name
        path.mkdir(exist_ok=True)
        return path

    def add_in(self, name):
        return self.queue.add(self.requirement, name, self.folder(name), "lead")

    def running(self):
        return [task for task in self.state() if task["status"] == "running"]

    def held(self):
        return self.queue.read().get("held", {}).get("why", "")

    def test_two_tasks_in_different_folders_run_together(self):
        self.add_in("item_a")
        self.add_in("item_b")
        self.queue.tick()
        self.queue.tick()
        self.assertEqual(len(self.running()), 2)
        self.assertEqual(len(self.backend.calls), 2)
        self.add_in("item_c")
        self.queue.tick()
        self.assertEqual(len(self.running()), 2)  # Parallel limit is two.
        self.assertIn("parallel 2", self.held())

    def test_without_the_setting_it_is_one_at_a_time(self):
        (self.queue.directory / cq.SETTINGS).unlink()
        self.add_in("item_a")
        self.add_in("item_b")
        self.queue.tick()
        self.queue.tick()
        self.assertEqual(len(self.running()), 1)

    def test_the_same_folder_never_runs_twice(self):
        self.add_in("item_a")
        self.queue.add(self.requirement, "same directory", self.folder("item_a"), "lead")
        self.queue.tick()
        self.queue.tick()
        self.assertEqual(len(self.running()), 1)
        self.assertIn("same directory", self.held())

    def test_low_memory_or_high_commit_holds_the_second(self):
        for mem, word in (({"available_physical_memory_percentage": 12.0, "committed_memory_percentage": 50.0}, "available_physical_memory"),
                          ({"available_physical_memory_percentage": 40.0, "committed_memory_percentage": 93.5}, "committed_memory")):
            with self.subTest(word=word):
                self.setUp()
                self.mem = mem
                self.add_in("item_a")
                self.add_in("item_b")
                self.queue.tick()
                self.queue.tick()
                self.assertEqual(len(self.running()), 1)
                self.assertIn(word, self.held())

    def test_deferred_items_feed_the_second_slot(self):
        self.queue.defer(self.requirement, "first item", self.folder("item_a"))
        self.queue.defer(self.requirement, "second item", self.folder("item_b"))
        self.assertEqual(self.queue.feed()["state"], "scheduled")
        self.assertIsNone(self.queue.feed())  # Do not add work while a queued task awaits a slot.
        self.queue.tick()
        second = self.queue.feed()
        self.assertEqual(second["state"], "scheduled")
        self.assertEqual(next(t for t in self.state() if t["id"] == second["task"])["purpose"], "second item")
        self.queue.tick()
        self.assertEqual(len(self.running()), 2)

    def test_a_retry_waiting_for_its_time_does_not_block_the_free_slot(self):
        self.queue.defer(self.requirement, "first item", self.folder("item_a"))
        self.queue.defer(self.requirement, "second item", self.folder("item_b"))
        self.queue.feed()
        self.queue.tick()
        rows = self.queue.read()
        later = self.queue.new_task(self.requirement, self.requirement.read_bytes(), "rerun", self.folder("item_c"), "lead")
        later["not_before"] = (cq.datetime.now(cq.TZ) + cq.timedelta(minutes=15)).isoformat()
        rows["tasks"].append(later)
        self.queue.save(rows)
        self.assertEqual(self.queue.feed()["state"], "scheduled")  # Fill the second slot while the retry waits for its scheduled time.
        self.queue.tick()
        self.assertEqual(len(self.running()), 2)
        self.assertEqual(next(t for t in self.state() if t["id"] == later["id"])["status"], "queued")

    def test_settings_are_clamped(self):
        (self.queue.directory / cq.SETTINGS).write_text(json.dumps({"parallel": 9}), encoding="utf-8")
        self.assertEqual(cq.queue_settings(self.queue.directory)["parallel"], cq.MAX_PARALLEL)
        (self.queue.directory / cq.SETTINGS).write_text("bad_item", encoding="utf-8")
        self.assertEqual(cq.queue_settings(self.queue.directory)["parallel"], 1)
