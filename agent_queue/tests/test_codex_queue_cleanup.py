"""Cancellation cleanup uses only fake processes and fake Jobs."""
import unittest
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

try:
    from test_codex_queue import FakeProcesses, QueueTestCase, cq
except ModuleNotFoundError:
    from tests.test_codex_queue import FakeProcesses, QueueTestCase, cq
from codex_processes import ProcessInfo, WindowsProcesses, protected_processes


class FakeJobProcesses(FakeProcesses):
    def __init__(self):
        super().__init__()
        self.job_rows = []
        self.job_stops = 0

    def job_members(self, name):
        return [row for row in self.job_rows if self.identity(row.pid) == row.created]

    def stop_job(self, name):
        self.job_stops += 1
        rows = self.job_members(name)
        protected = protected_processes(rows)
        return {"remaining": [row for row in rows if cq.identity(row) not in protected],
                "protected": [row for row in rows if cq.identity(row) in protected], "errors": []}


class QueueCleanupTests(QueueTestCase):
    def setUp(self):
        super().setUp()
        self.backend = FakeJobProcesses()
        self.queue.processes = self.backend
        self.origin = datetime.now(timezone.utc).replace(microsecond=0)
        self.clock = self.enterContext(mock.patch.object(cq, "now", return_value=self.origin.isoformat()))
        self.protected_root = ProcessInfo(700001, 0, "codex.exe", 700001, ("codex.exe", "app"))
        self.protected_child = ProcessInfo(700002, self.protected_root.pid, "helper.exe", 700002)

    def advance(self):
        self.clock.return_value = (self.origin + timedelta(seconds=self.queue.CLEANUP_RECHECK + 1)).isoformat()

    def test_only_protected_job_members_do_not_block_or_get_stopped(self):
        first = self.add()
        self.add("next item")
        self.queue.tick()
        root = self.state()[0]
        self.backend.rows.pop(root["pid"])
        self.backend.job_rows = [self.protected_root, self.protected_child]
        self.backend.rows.update({row.pid: row for row in self.backend.job_rows})

        cancelled = self.queue.cancel(first["id"])
        self.assertFalse(cancelled["cleanup_pending"])
        self.assertEqual(cancelled["remaining"], [])
        self.queue.tick()
        self.assertEqual(self.state()[1]["status"], "running")
        self.assertEqual(self.backend.stopped, [])
        self.assertTrue(all(row.pid in self.backend.rows for row in self.backend.job_rows))

    def test_saved_pending_state_recovers_without_manual_cancel(self):
        first = self.add()
        self.add("next item")
        self.queue.tick()
        self.queue.children.pop(first["id"])
        root = self.state()[0]
        self.backend.rows.pop(root["pid"])
        self.backend.job_rows = [self.protected_root, self.protected_child]
        self.backend.rows.update({row.pid: row for row in self.backend.job_rows})
        with self.queue.transaction():
            state = self.queue.read()
            state["tasks"][0].update(status="cancelled", cleanup_pending=True,
                                     members=[asdict(row) for row in self.backend.job_rows],
                                     remaining=[asdict(row) for row in self.backend.job_rows])
            self.queue.save(state)

        self.queue.tick()
        self.assertIn("cleanup not yet verified", self.queue.read()["held"]["why"])
        self.advance()
        self.queue.tick()
        state = self.queue.read()
        self.assertFalse(state["tasks"][0]["cleanup_pending"])
        self.assertEqual(state["tasks"][1]["status"], "running")
        self.assertTrue(all(row.pid in self.backend.rows for row in self.backend.job_rows))
        self.assertEqual(self.backend.stopped, [])

    def test_live_task_process_blocks_and_explains_the_hold(self):
        first = self.add()
        self.add("next item")
        self.queue.tick()
        self.queue.children.pop(first["id"])
        self.backend.survive = True
        root = self.backend.rows[self.state()[0]["pid"]]

        self.queue.cancel(first["id"])
        self.queue.tick()
        state = self.queue.read()
        self.assertEqual(state["tasks"][1]["status"], "queued")
        self.assertTrue(state["tasks"][0]["cleanup_pending"])
        self.assertIn(str(root.pid), state["held"]["why"])
        report = self.queue.health()["queue_health"]
        self.assertEqual(report["status"], "stuck")
        self.assertTrue(any(row["code"] == "process cleanup in progress" and str(root.pid) in row["reason"]
                            for row in report["reasons"]))

    def test_task_exit_releases_queue_on_periodic_recheck(self):
        first = self.add()
        self.add("next item")
        self.queue.tick()
        self.queue.children.pop(first["id"])
        self.backend.survive = True
        root = self.backend.rows[self.state()[0]["pid"]]
        self.backend.job_rows = [root, self.protected_root, self.protected_child]
        self.backend.rows.update({row.pid: row for row in self.backend.job_rows})

        self.queue.cancel(first["id"])
        self.queue.tick()
        self.assertEqual(self.state()[1]["status"], "queued")
        self.backend.rows.pop(root.pid)
        self.backend.rows.pop(self.protected_root.pid)
        self.advance()
        self.queue.tick()
        state = self.queue.read()
        self.assertFalse(state["tasks"][0]["cleanup_pending"])
        self.assertEqual(state["tasks"][1]["status"], "running")
        self.assertNotIn("held", state)
        self.assertIn(self.protected_child.pid, self.backend.rows)
        self.assertNotIn(self.protected_child.pid, self.backend.stopped)
        self.assertEqual(self.backend.job_stops, 1)
        self.assertEqual(self.queue.health()["queue_health"]["status"], "ok")


class ProtectedJobTests(unittest.TestCase):
    def test_job_with_only_protected_processes_never_terminates_the_job(self):
        protected_root = ProcessInfo(700001, 0, "codex.exe", 700001, ("codex.exe", "app"))
        child = ProcessInfo(700002, protected_root.pid, "helper.exe", 700002)
        backend = object.__new__(WindowsProcesses)
        backend._job_rows = mock.Mock(return_value=[protected_root, child])
        backend._job_limit = mock.Mock()
        backend.kernel = SimpleNamespace(TerminateJobObject=mock.Mock())

        result = backend._stop_job_handle(77)
        self.assertEqual(result["remaining"], [])
        self.assertEqual(result["protected"], [protected_root, child])
        self.assertEqual(result["errors"], [])
        backend._job_limit.assert_called_once_with(77, False)
        backend.kernel.TerminateJobObject.assert_not_called()

    def test_mixed_job_reports_only_task_processes(self):
        protected_root = ProcessInfo(700001, 0, "codex.exe", 700001, ("codex.exe", "app"))
        child = ProcessInfo(700002, protected_root.pid, "helper.exe", 700002)
        task = ProcessInfo(900001, 0, "python.exe", 900001)
        backend = object.__new__(WindowsProcesses)
        backend._job_rows = mock.Mock(return_value=[task, protected_root, child])
        backend._job_limit = mock.Mock()
        backend.kernel = SimpleNamespace(TerminateJobObject=mock.Mock())

        result = backend._stop_job_handle(77)
        self.assertEqual(result["remaining"], [task])
        self.assertEqual(result["protected"], [protected_root, child])
        backend.kernel.TerminateJobObject.assert_not_called()

    def test_protected_tree_is_never_terminated(self):
        protected_root = ProcessInfo(700001, 0, "codex.exe", 700001, ("codex.exe", "app"))
        child = ProcessInfo(700002, protected_root.pid, "helper.exe", 700002)
        backend = object.__new__(WindowsProcesses)
        backend.snapshot = mock.Mock(return_value=[protected_root, child])
        backend.kernel = SimpleNamespace(TerminateProcess=mock.Mock())

        result = backend.stop_tree(protected_root, [child])
        self.assertEqual(result, {"remaining": [], "errors": []})
        backend.kernel.TerminateProcess.assert_not_called()
