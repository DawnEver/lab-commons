"""``python -m lab_commons.hpc sacct`` reads the accounting of the user's own named jobs, read-only."""

from __future__ import annotations

from typing import Final

import pytest

from lab_commons.hpc import __main__ as entry
from lab_commons.hpc import accounting

AT: Final = 'me@login.example'

#: ``sacct -P -n`` rows as the door asks for them: JobID|User|<fields>; a step row names no user.
ROWS: Final = (
    '9281523_0|me|OUT_OF_MEMORY|00:41:10|32G|\n'
    '9281523_0.batch||OUT_OF_MEMORY|00:41:10||33554432K\n'
    '9274681_0|me|COMPLETED|01:16:40|32G|\n'
    '9274681_0.batch||COMPLETED|01:16:40||12582912K\n'
    '777|other|COMPLETED|00:01:00|4G|\n'
)


class FakeSacct:
    """A runner answering ``sacct`` with *ROWS*, recording every command; anything else is refused."""

    def __init__(self, rows: str = ROWS) -> None:
        """Answer ``sacct`` with *rows*."""
        self.rows = rows
        self.commands: list[str] = []

    def __call__(self, command: str, stdin: str | None = None) -> str:
        self.commands.append(command)
        if command.startswith('sacct '):
            return self.rows
        raise AssertionError(command)


def _read(argv: list[str], runner: FakeSacct) -> int:
    return accounting.main(['--at', AT, *argv], at=lambda _target, _timeout: runner)


def test_own_jobs_and_their_steps_are_read_with_the_default_fields(capsys: pytest.CaptureFixture[str]) -> None:
    runner = FakeSacct()
    assert _read(['--job', '9281523', '--job', '9274681'], runner) == 0
    (command,) = runner.commands
    assert command == 'sacct -u me -j 9281523,9274681 -P -n -o JobID,User,State,Elapsed,ReqMem,MaxRSS'
    out = capsys.readouterr().out.splitlines()
    assert out[0] == 'JobID State Elapsed ReqMem MaxRSS'
    assert '9281523_0.batch OUT_OF_MEMORY 00:41:10 - 33554432K' in out
    assert '9274681_0.batch COMPLETED 01:16:40 - 12582912K' in out
    assert not [line for line in out if line.startswith('777')]  # a foreign job is never shown


def test_a_job_with_no_own_row_is_named_with_its_door(capsys: pytest.CaptureFixture[str]) -> None:
    assert _read(['--job', '123'], FakeSacct()) == 1
    err = capsys.readouterr().err
    assert 'no own job 123 in the accounting of me on me@login.example' in err
    assert 'sacct keeps a job only for the cluster' in err


def test_fields_are_named_slurm_columns_only(capsys: pytest.CaptureFixture[str]) -> None:
    runner = FakeSacct()
    assert _read(['--job', '9281523', '--fields', 'MaxRSS;rm -rf'], runner) == 2
    assert not runner.commands
    assert 'not a sacct field' in capsys.readouterr().err


def test_nothing_is_read_without_a_job_or_with_a_malformed_id(capsys: pytest.CaptureFixture[str]) -> None:
    runner = FakeSacct()
    assert _read([], runner) == 2
    assert _read(['--job', '12; scancel 1'], runner) == 2
    assert not runner.commands
    assert '--job <id>' in capsys.readouterr().err


def test_the_door_is_reached_through_the_hpc_entry() -> None:
    assert entry.main(['sacct']) == 2  # reached the door: refused for want of a job, nothing run
