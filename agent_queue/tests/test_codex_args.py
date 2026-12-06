"""Build Codex arguments from temporary settings files without launching Codex."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT / "tools"), str(PROJECT / "supervisor")]
import codex_args  # noqa: E402
import codex_tasks  # noqa: E402
import execution  # noqa: E402
from common import QueueError  # noqa: E402


class CodexArgsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="codex-args-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.directory = self.root / "state"
        self.directory.mkdir()
        self.values = {"model": "chosen-main", "reasoning_effort": "high",
                       "subagent_model": "chosen-child", "subagent_reasoning_effort": "low"}
        self.save()

    def save(self):
        (self.directory / codex_args.SETTINGS_NAME).write_text(json.dumps(self.values), encoding="utf-8")

    def test_main_and_subagent_settings_become_distinct_arguments(self):
        flags = codex_args.codex_flags(codex_args.codex_settings(self.directory))
        self.assertEqual(flags[:2], ["-m", "chosen-main"])
        self.assertIn('model_reasoning_effort="high"', flags)
        self.assertIn('agent_default_subagent_model="chosen-child"', flags)
        self.assertIn('agent_default_subagent_reasoning_effort="low"', flags)

    def test_missing_incomplete_and_invalid_settings_are_refused(self):
        with self.assertRaisesRegex(QueueError, "missing"):
            codex_args.codex_settings(self.root)
        self.values.pop("subagent_model")
        self.save()
        with self.assertRaisesRegex(QueueError, "subagent_model"):
            execution.codex_settings(self.directory)
        for invalid in (123, True, "invalid model"):
            self.values["subagent_model"] = invalid
            self.save()
            with self.assertRaisesRegex(QueueError, "invalid"):
                codex_args.codex_settings(self.directory)

    def test_each_review_reads_the_current_settings(self):
        def result(command, **kwargs):
            self.assertEqual(command[1], "exec")
            Path(command[command.index("-o") + 1]).write_text('{"ok": true}', encoding="utf-8")
            return subprocess.CompletedProcess(command, 0, b'{"usage":{"input_tokens":2}}\n', b"")
        with mock.patch.object(codex_tasks, "SCRATCH", self.root / "scratch"), \
                mock.patch.object(execution, "find_codex", return_value="codex.exe"), \
                mock.patch.object(codex_tasks.subprocess, "run", side_effect=result) as run:
            for label, model, effort in (("review-one", "review-model", "high"),
                                         ("second-review", "second-model", "medium")):
                self.values.update(model=model, reasoning_effort=effort)
                self.save()
                answer, usage, settings = codex_tasks.run_codex("test notice", {}, label, self.directory)
                self.assertTrue(answer["ok"])
                self.assertEqual(usage, {"input_tokens": 2})
                self.assertEqual(settings, self.values)
                command = run.call_args.args[0]
                self.assertEqual(command[command.index("-m") + 1], model)
                self.assertIn(f'model_reasoning_effort="{effort}"', command)


if __name__ == "__main__":
    unittest.main()
