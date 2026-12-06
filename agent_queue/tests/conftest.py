"""Test setup so the suite also runs outside Windows and on Python 3.10."""
import os
import unittest

import pytest

if not hasattr(unittest.TestCase, "enterContext"):  # added in Python 3.11
    def _enter_context(self, manager):
        result = manager.__enter__()
        self.addCleanup(manager.__exit__, None, None, None)
        return result

    unittest.TestCase.enterContext = _enter_context

WINDOWS_ONLY = [
    "test_withdraw_deferred_keeps_the_record_and_refuses_items_already_queued",
    "test_cancel_cleanup_error_returns_nonzero",
    "test_cli_add_list_cancel",
    "test_cli_defer_and_list",
    "test_finished_task_is_flagged_after_one_hour_until_cli_pickup_is_recorded",
]


def pytest_collection_modifyitems(items):
    if os.name == "nt":
        return
    marker = pytest.mark.skip(reason="the command line and process control need Windows")
    for item in items:
        if item.originalname in WINDOWS_ONLY or item.name in WINDOWS_ONLY:
            item.add_marker(marker)
