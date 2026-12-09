"""The box queue: a ticket that fits is admitted past one that does not, unless that delays the earlier start.

PLANTED (live 2026-10-23, a consumer's long run): a 6.45 GB ``case run`` ticket that could not fit headed the
queue for hours, and three 1.74 GB vendor reads behind it -- each fitting the free room -- waited the whole time.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from _box_fake import quiet

from lab_commons.box import BOX_ENV, Capacity, NotAdmitted, hold, holdings
from lab_commons.box.demand import cores, mem_bytes, seats
from lab_commons.box.order import RESERVE_S, earliest, unreachable
from lab_commons.box.supply import Reading
from lab_commons.compute.model import Demand

_CAP = Capacity(cpu=4.0, mem_bytes=8 * 2**30, seats={'jmag': 1})
_ON: dict[str, Any] = {'key': 'k', 'capacity': _CAP, 'read': quiet(_CAP)}
_HOLDER_S = 600.0


def _demand(cpu: int = 1, mem_gb: float = 1.0, wall_s: int = 60, seats: dict[str, int] | None = None) -> Demand:
    return Demand({**(seats or {}), 'cpu': cpu, 'mem_gb': mem_gb}), wall_s


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / 'box.sqlite'
    monkeypatch.setenv(BOX_ENV, str(path))
    with hold(*_demand(), 'schema', queue_s=1, **_ON):
        pass
    return path


@pytest.fixture
def other() -> Iterator[int]:
    """A live process that is not this one: the pid an other session's claim or ticket is planted under."""
    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
    yield child.pid
    child.kill()
    child.wait()


def _claim(path: Path, pid: int, mem_gb: float, ends_in: float) -> int:
    with sqlite3.connect(path) as con:
        return int(
            con.execute(
                'INSERT INTO claims (pid, created, cpu, mem_bytes, seats, deadline, started, what, key) '
                'VALUES (?,NULL,1,?,?,?,?,?,?)',
                (pid, int(mem_gb * 2**30), json.dumps({}), time.time() + ends_in, time.time(), 'holder', 'h'),
            ).lastrowid
            or 0
        )


def _ticket(path: Path, pid: int, demand: Demand, what: str = 'big', gives_up_in: float = 600.0) -> None:
    with sqlite3.connect(path) as con:
        con.execute(
            'INSERT INTO tickets (pid, created, gives_up, what, cpu, mem_bytes, seats) VALUES (?, NULL, ?, ?, ?, ?, ?)',
            (pid, time.time() + gives_up_in, what, cores(demand), mem_bytes(demand), json.dumps(seats(demand))),
        )


def test_a_small_ticket_behind_an_unfit_big_one_is_admitted_while_it_fits(box: Path, other: int) -> None:
    _claim(box, other, mem_gb=5.0, ends_in=_HOLDER_S)  # 3 GB left: the big one cannot start before it ends
    _ticket(box, other, _demand(mem_gb=4.0)[0])
    with hold(*_demand(mem_gb=1.5, wall_s=60), 'read', queue_s=0.2, **_ON):
        assert sorted(row.what for row in holdings()) == ['holder', 'read']


def test_a_ticket_that_would_delay_the_earlier_start_waits(box: Path, other: int) -> None:
    """PLANTED CONTROL, and the starvation bound: a jumper must end by the earlier ticket's earliest start."""
    _claim(box, other, mem_gb=5.0, ends_in=_HOLDER_S)
    _ticket(box, other, _demand(mem_gb=6.0)[0])  # starts when the holder ends, unless 2.5 GB is still held then
    with hold(*_demand(mem_gb=2.5, wall_s=60), 'short', queue_s=0.2, **_ON):
        pass
    with (
        pytest.raises(NotAdmitted, match="queued behind 'big'"),
        hold(*_demand(mem_gb=2.5, wall_s=int(_HOLDER_S * 2)), 'long', queue_s=0.2, **_ON),
    ):
        pass


def test_a_stream_of_small_tickets_never_starves_the_big_one(box: Path, other: int) -> None:
    """Every jumper ends by the holder's deadline, so when the holder leaves the big one fits -- a bounded wait."""
    holder = _claim(box, other, mem_gb=5.0, ends_in=_HOLDER_S)
    big = _demand(mem_gb=4.0)
    _ticket(box, other, big[0])
    with hold(*_demand(mem_gb=1.0, wall_s=30), 'small-1', queue_s=0.2, **_ON):
        with hold(*_demand(mem_gb=1.0, wall_s=int(_HOLDER_S / 2)), 'small-2', queue_s=0.2, **_ON):
            ends = [h.deadline for h in holdings() if h.what.startswith('small')]
            assert max(ends) <= time.time() + _HOLDER_S
        with sqlite3.connect(box) as con:
            con.execute('DELETE FROM claims WHERE id = ?', (holder,))
            con.execute("DELETE FROM tickets WHERE what = 'big'")
        with hold(*big, 'big-now', queue_s=0.2, **_ON):  # the room the smalls leave holds it at once
            assert 'big-now' in [h.what for h in holdings()]


def test_a_holder_never_waits_behind_a_waiter_that_needs_its_memory(box: Path) -> None:
    """PLANTED (2026-10-19 deadlock): a claim holder's nested request passes an earlier waiter it blocks."""
    code = (
        'import time\n'
        'from _box_fake import quiet\n'
        'from lab_commons.box import Capacity, hold\n'
        'from lab_commons.compute.model import Demand\n'
        "cap = Capacity(cpu=4.0, mem_bytes=8 * 2**30, seats={'jmag': 1})\n"
        "on = {'key': 'k', 'capacity': cap, 'read': quiet(cap)}\n"
        "with hold(Demand(cpu=1, mem_gb=5.0), 600, 'sweep', 1, **on):\n"
        "    print('held', flush=True)\n"
        '    input()\n'
        "    with hold(Demand(cpu=1, mem_gb=1.0), 3600, 'nested', 2, **on):\n"
        "        print('nested', flush=True)\n"
    )
    tests = str(Path(__file__).parent)
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join([tests, os.environ.get('PYTHONPATH', '')])}
    child = subprocess.Popen(
        [sys.executable, '-c', code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env
    )
    try:
        assert child.stdout is not None
        assert child.stdin is not None
        assert child.stdout.readline().strip() == 'held'
        _ticket(box, os.getpid(), _demand(mem_gb=4.0)[0])  # waits on the sweep's memory
        child.stdin.write('\n')
        child.stdin.flush()
        assert child.stdout.readline().strip() == 'nested'
    finally:
        child.kill()
        child.wait()


def test_a_seat_only_ticket_is_untouched_by_memory_contention(box: Path, other: int) -> None:
    _claim(box, other, mem_gb=5.0, ends_in=_HOLDER_S)
    _ticket(box, other, _demand(mem_gb=4.0)[0])
    seat = Demand({'jobslot:n1': 1, 'cpu': 0, 'mem_gb': 0.0}), int(_HOLDER_S * 2)
    with hold(*seat, 'slot', queue_s=0.2, **_ON):
        assert 'slot' in [h.what for h in holdings()]
    _ticket(box, other, Demand({'jobslot:n1': 1}), what='slot-first')
    with (
        pytest.raises(NotAdmitted, match="queued behind 'slot-first'"),
        hold(*seat, 'slot-late', queue_s=0.2, **_ON),
    ):
        pass


def test_a_ticket_near_its_give_up_reserves_its_room_from_smaller_jumpers(box: Path, other: int) -> None:
    """FAIRNESS BOUND (v1 #1869): within RESERVE_S of giving up, an earlier ticket is not passed by a contender."""
    _claim(box, other, mem_gb=5.0, ends_in=_HOLDER_S)
    _ticket(box, other, _demand(mem_gb=4.0)[0], gives_up_in=RESERVE_S / 2)
    with (
        pytest.raises(NotAdmitted, match=r"queued behind 'big'.*reserves"),
        hold(*_demand(mem_gb=1.5, wall_s=60), 'read', queue_s=0.2, **_ON),
    ):
        pass


def test_a_ticket_that_cannot_fit_on_an_empty_ledger_names_the_outside_memory_and_its_doors() -> None:
    """v1 #1869: an 8 GB ask on a box whose unledgered use left <= 7 GB free waited for hours, silent."""
    reading = Reading(cores=4.0, idle_cores=4.0, total_bytes=16 * 2**30, available_bytes=7 * 2**30)
    big = Demand({'cpu': 1, 'mem_gb': 8.0})
    why = unreachable(_CAP, [], reading, big)
    assert why is not None
    assert 'needs 8.0 GB' in why
    assert 'at most 7.0 GB free outside the ledger' in why
    for door in ('smaller declared cost', 'another host', 'free the unboxed memory'):
        assert door in why
    assert unreachable(_CAP, [], reading, Demand({'cpu': 1, 'mem_gb': 2.0})) is None


def test_transient_cpu_pressure_does_not_report_a_memory_shortfall() -> None:
    capacity = Capacity(cpu=3.0, mem_bytes=16 * 2**30, seats={})
    reading = Reading(cores=4.0, idle_cores=2.998, total_bytes=16 * 2**30, available_bytes=14 * 2**30)
    ask = Demand({'cpu': 3, 'mem_gb': 8.0})
    assert earliest(capacity, [], reading, ask, 0.0) == float('inf')
    assert unreachable(capacity, [], reading, ask) is None


def test_a_ticket_kept_out_only_by_busy_cores_is_not_out_of_reach() -> None:
    """dev-lab CI 2026-12-05: 3 GB asked, 14.9 GB free, refused OUT OF REACH -- the runner's cores were busy.

    Idle cores are a momentary reading that frees in time; only memory used outside the ledger is out of reach.
    """
    busy = Reading(cores=4.0, idle_cores=0.5, total_bytes=16 * 2**30, available_bytes=15 * 2**30)
    assert unreachable(_CAP, [], busy, Demand({'cpu': 3, 'mem_gb': 3.0})) is None


@pytest.mark.usefixtures('box')
def test_a_ticket_out_of_reach_is_refused_at_once_not_waited_out() -> None:
    """dev-lab #1381: OUT OF REACH warned, then waited out its whole queue limit; the caller read a crash.

    It must refuse at once as :class:`NotAdmitted` naming the outside memory, so ``box run`` records a Refused
    outcome and exits non-zero.
    """
    cap = Capacity(cpu=4.0, mem_bytes=16 * 2**30, seats={})
    short = Reading(cores=4.0, idle_cores=4.0, total_bytes=16 * 2**30, available_bytes=5 * 2**30)
    started = time.monotonic()
    with (
        pytest.raises(NotAdmitted, match=r'OUT OF REACH.*needs 8\.0 GB'),
        hold(*_demand(mem_gb=8.0), 'cargo', queue_s=30, key='c', capacity=cap, read=lambda _pids: short),
    ):
        pass
    assert time.monotonic() - started < 10


@pytest.mark.usefixtures('box')
def test_a_ticket_in_reach_still_admitted() -> None:
    """PLANTED CONTROL: room enough outside the ledger -- the same ask is admitted, not refused."""
    cap = Capacity(cpu=4.0, mem_bytes=16 * 2**30, seats={})
    roomy = Reading(cores=4.0, idle_cores=4.0, total_bytes=16 * 2**30, available_bytes=12 * 2**30)
    with hold(*_demand(mem_gb=8.0), 'cargo', queue_s=1, key='c', capacity=cap, read=lambda _pids: roomy):
        pass
