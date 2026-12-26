"""A box slot whose holder's tree lost its root is reclaimed (dev-lab #1222), judged by creation time, not pid.

INCIDENT 2026-12-01 (a consumer repo): ``timeout 50m bash -c 'run & run & ... wait'`` -- at the bound ``timeout``
killed only the shell; the eight forked runs, each a ticket waiting in this queue, lived on for ~3.5 h holding
their place while every other run of that session was refused for memory. Real processes throughout.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from lab_commons.box import BOX_ENV, GRACE_S, Capacity, hold
from lab_commons.box.ledger import reap
from lab_commons.box.supply import Reading
from lab_commons.liveness import creation_stamp, gone_from, lineage, orphaned
from lab_commons.proc import pid_alive

#: The real interpreter, not a venv's launcher shim (on Windows the shim is a parent process of its own, so its pid
#: is not the waiter's and killing it leaves the real root alive); the venv's imports ride along in PYTHONPATH.
_PY = getattr(sys, '_base_executable', sys.executable)
_PATH = {'PYTHONPATH': os.pathsep.join(filter(None, sys.path))}

_CAP = Capacity(cpu=4.0, mem_bytes=8 * 2**30, seats={})
_SEEN = Reading(cores=4.0, idle_cores=4.0, total_bytes=8 * 2**30, available_bytes=8 * 2**30)

_WAITER = textwrap.dedent("""
    import sys
    from lab_commons.box import Capacity, hold
    from lab_commons.box.supply import Reading
    cap = Capacity(cpu=4.0, mem_bytes=8 * 2**30, seats={})
    seen = Reading(cores=4.0, idle_cores=4.0, total_bytes=8 * 2**30, available_bytes=8 * 2**30)
    try:
        with hold({'cpu': 1, 'mem_gb': 4.0}, 60, 'sweep', 120, key='k', capacity=cap, read=lambda _p: seen):
            print('admitted', flush=True)
    except Exception as exc:
        print(type(exc).__name__, exc, file=sys.stderr, flush=True)
        sys.exit(3)
""")


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / 'box.sqlite'
    monkeypatch.setenv(BOX_ENV, str(path))
    with hold({'cpu': 1, 'mem_gb': 1.0}, 60, 'schema', 1, key='k', capacity=_CAP, read=lambda _p: _SEEN):
        pass
    return path


@pytest.fixture
def filler() -> Iterator[int]:
    """A live process with a live parent (this test): the holder of the claim that fills the box."""
    child = subprocess.Popen([_PY, '-c', 'import time; time.sleep(120)'])
    yield child.pid
    child.kill()
    child.wait()


def _claim(path: Path, pid: int, mem_gb: float, ends_in: float) -> None:
    with sqlite3.connect(path) as con:
        con.execute(
            'INSERT INTO claims (pid, created, cpu, mem_bytes, seats, deadline, started, what, key) '
            'VALUES (?,?,1,?,?,?,?,?,?)',
            (pid, creation_stamp(pid), int(mem_gb * 2**30), '{}', time.time() + ends_in, time.time(), 'held', 'h'),
        )


def _rows(path: Path, table: str) -> list[int]:
    with sqlite3.connect(path) as con:
        return [row[0] for row in con.execute(f'SELECT pid FROM {table}')]  # noqa: S608 -- a fixed table name


def _under_a_root(code: str, env: dict[str, str], log: Path) -> tuple[subprocess.Popen[str], int]:
    """A root that starts *code* as its child and prints the child's pid; the test kills the root ALONE."""
    spawn = (
        'import subprocess, sys, time\n'
        f'out = open({str(log)!r}, "w")\n'
        f'child = subprocess.Popen([sys.executable, "-c", {code!r}], stdout=out, stderr=out)\n'
        'print(child.pid, flush=True)\n'
        'time.sleep(120)\n'
    )
    root = subprocess.Popen([_PY, '-c', spawn], stdout=subprocess.PIPE, text=True, env={**env, **_PATH})
    assert root.stdout is not None
    return root, int(root.stdout.readline())


def _wait_until(predicate: Callable[[], bool], seconds: float) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.1)
    return predicate()


def _stop(pid: int) -> None:
    with contextlib.suppress(OSError):
        os.kill(pid, signal.SIGTERM)


def test_a_waiter_whose_root_dies_leaves_the_queue_and_says_why(box: Path, filler: int, tmp_path: Path) -> None:
    _claim(box, filler, mem_gb=7.0, ends_in=600)  # the waiter cannot fit for ten minutes
    log = tmp_path / 'waiter.log'
    root, waiter = _under_a_root(_WAITER, {**os.environ, BOX_ENV: str(box)}, log)
    try:
        assert _wait_until(lambda: waiter in _rows(box, 'tickets'), 60), log.read_text(encoding='utf-8')
        root.kill()  # as timeout kills the shell: the root alone
        root.wait(timeout=30)
        assert _wait_until(lambda: not pid_alive(waiter), 30), 'the orphaned waiter kept its place in the queue'
        assert waiter not in _rows(box, 'tickets')
        said = log.read_text(encoding='utf-8')
        assert 'Orphaned' in said, said
        assert 'is gone' in said, said
    finally:
        _stop(waiter)


def test_a_waiter_whose_root_lives_keeps_its_place(box: Path, filler: int, tmp_path: Path) -> None:
    _claim(box, filler, mem_gb=7.0, ends_in=600)
    root, waiter = _under_a_root(_WAITER, {**os.environ, BOX_ENV: str(box)}, tmp_path / 'waiter.log')
    try:
        assert _wait_until(lambda: waiter in _rows(box, 'tickets'), 60), (tmp_path / 'waiter.log').read_text(
            encoding='utf-8'
        )
        time.sleep(2)
        assert pid_alive(waiter)
        assert waiter in _rows(box, 'tickets')
    finally:
        _stop(waiter)
        root.kill()
        root.wait(timeout=30)


def test_an_orphan_past_its_bound_is_stopped_and_a_parented_one_is_only_dropped(
    box: Path, filler: int, tmp_path: Path
) -> None:
    root, orphan = _under_a_root('import time; time.sleep(120)', dict(os.environ), tmp_path / 'o.log')
    root.kill()
    root.wait(timeout=30)
    try:
        assert _wait_until(lambda: orphaned(orphan) is not None, 10)
        assert orphaned(filler) is None
        for pid in (orphan, filler):
            _claim(box, pid, mem_gb=1.0, ends_in=-(GRACE_S + 5))
        reap()
        assert _rows(box, 'claims') == []
        assert _wait_until(lambda: not pid_alive(orphan), 30), 'the orphan past its bound still runs'
        assert pid_alive(filler), 'a parented holder past its bound is dropped from the ledger, never killed'
    finally:
        _stop(orphan)


def test_the_lineage_is_refuted_by_creation_time_not_by_pid() -> None:
    rows = {10: ('python.exe', 7), 7: ('bash.exe', 5), 5: ('claude.exe', 3), 3: ('reborn.exe', 0)}
    stamps = {10: 300, 7: 200, 5: 100, 3: 900}  # 3 is younger than 5: a recycled number, the walk ends there
    line = lineage(10, rows=rows, clock=stamps.get)
    assert line == ((7, 200), (5, 100))
    assert gone_from(line, alive=lambda _p: True, clock=stamps.get) is None
    assert gone_from(line, alive=lambda _p: True, clock={**stamps, 7: 400}.get) == 7, 'a reborn pid is gone'
    assert gone_from(line, alive=lambda pid: pid != 5, clock=stamps.get) == 5
    assert gone_from(line, alive=lambda _p: True, clock=lambda _p: None) is None, 'an unreadable stamp proves nothing'
    assert json.dumps(line)


def test_the_lineage_ends_at_an_ancestor_whose_stamp_cannot_be_read() -> None:
    # WS5 2026-12-04: a session launched over WMI has WmiPrvSE.exe (7972) as its root; an unprivileged caller can
    # neither open it nor read its stamp, so pid_alive said "gone" and every wait refused as orphaned.
    rows = {10: ('python.exe', 5), 5: ('claude.exe', 7972), 7972: ('WmiPrvSE.exe', 2036), 2036: ('svchost.exe', 0)}
    stamps = {10: 300, 5: 100}
    line = lineage(10, rows=rows, clock=stamps.get)
    assert line == ((5, 100),), 'an ancestor that cannot be judged by identity is not recorded'
    assert gone_from(line, alive=lambda pid: pid in stamps, clock=stamps.get) is None


@pytest.mark.skipif(os.name == 'nt', reason='the POSIX branch of pid_alive; Windows answers by OpenProcess')
def test_a_live_process_of_another_user_is_alive_and_only_a_missing_one_is_gone(monkeypatch) -> None:
    """Ada 2026-12-26: inside a batch job an ancestor is root's, the probe is refused EPERM, every wait was orphaned."""

    def refuses(error: type[OSError]) -> Callable[[int, int], None]:
        def probe(_pid: int, _signal: int) -> None:
            raise error

        return probe

    me = os.getpid()
    monkeypatch.setattr(os, 'kill', refuses(PermissionError))
    assert pid_alive(me)
    monkeypatch.setattr(os, 'kill', refuses(ProcessLookupError))
    assert not pid_alive(me), 'PLANTED CONTROL: no such process'
