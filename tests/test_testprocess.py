"""``lab_commons.testprocess``: a test reaches a shared service only by declaring it."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from lab_commons import objects, testprocess


def test_an_undeclared_service_is_refused_and_names_both_doors() -> None:
    with pytest.raises(testprocess.UndeclaredInTest, match=r"a start of femm needs 'femm'.*verify -- <path>.*marker"):
        testprocess.require('femm', 'a start of femm')


def test_a_declared_one_is_let_through_and_only_inside_the_block() -> None:
    """PLANTED CONTROL: another resource's declaration opens nothing."""
    with testprocess.declaring(['jmag', 'windows']):
        testprocess.require('jmag', 'a start of jmag')
        with pytest.raises(testprocess.UndeclaredInTest):
            testprocess.require('femm', 'a start of femm')
    with pytest.raises(testprocess.UndeclaredInTest):
        testprocess.require('jmag', 'a start of jmag')


def test_a_child_of_a_test_is_judged_as_the_test_and_production_is_not(monkeypatch: pytest.MonkeyPatch) -> None:
    code = "from lab_commons import testprocess; testprocess.require('femm', 'a start')"
    child = [sys.executable, '-c', code]
    assert b'UndeclaredInTest' in subprocess.run(child, capture_output=True, check=False).stderr
    with testprocess.declaring(['femm']):
        assert subprocess.run(child, capture_output=True, check=False).returncode == 0
    monkeypatch.delenv('PYTEST_CURRENT_TEST')
    assert subprocess.run(child, capture_output=True, check=False).returncode == 0, 'PLANTED CONTROL: no test at all'


def test_the_real_store_takes_no_write_of_a_test_and_starts_no_rclone(tmp_path: Path) -> None:
    """2026-12-25: 14 planted objects reached the family's store. A store with another config (a fake) is not it."""
    calls = tmp_path / 'called'
    rclone = (sys.executable, '-c', f'open({str(calls)!r}, "w")')
    real = objects.RcloneObjects('bucket:', (*rclone, f'--config={objects.RCLONE_CONFIG.expanduser()}'), 10_000)
    held = tmp_path / 'a.bin'
    held.write_bytes(b'planted')
    sha = objects.file_sha256(held)
    with pytest.raises(testprocess.UndeclaredInTest, match=objects.STORE_RESOURCE):
        real.put(held, lock={sha}, kind=objects.REFERENCE)
    assert not calls.exists()
