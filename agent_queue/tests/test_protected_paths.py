"""The optional write guard set through AGENT_QUEUE_PROTECTED_ROOTS."""
import os
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import protected_paths
import common


def test_unset_variable_protects_nothing(tmp_path):
    with mock.patch.dict(os.environ, {}, clear=False):
        os.environ.pop(protected_paths.PROTECTED_ENV, None)
        protected_paths.refuse_protected_target(tmp_path / "file.txt")


def test_writes_inside_a_protected_folder_are_refused(tmp_path):
    protected, other = tmp_path / "protected", tmp_path / "other"
    roots = os.pathsep.join([str(protected), str(tmp_path / "second")])
    with mock.patch.dict(os.environ, {protected_paths.PROTECTED_ENV: roots}):
        for target in (protected, protected / "sub" / "state.json"):
            with pytest.raises(protected_paths.ProtectedPathError):
                protected_paths.refuse_protected_target(target)
        with pytest.raises(protected_paths.ProtectedPathError):
            common.atomic_json(protected / "state.json", {"a": 1})
        assert not (protected / "state.json").exists()
        protected_paths.refuse_protected_target(other / "state.json")
        common.atomic_json(other / "state.json", {"a": 1})
        assert common.read_json(other / "state.json") == {"a": 1}
