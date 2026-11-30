"""A memory refusal accounts for what is used OUTSIDE the ledger: which processes, how much, and the rest.

2026-11-30, a 32 GB workstation: ``verify`` waited on ``lacking mem_gb (1 asked, 0 free); verify:<tree> (pid ..)
holds 1``. The one ledger claim held 1 GB; ~14 GB was resident in an editor, agent CLIs and node processes and
~14 GB in the kernel's pools, none of them on the ledger. The refusal named the 1 GB holder as the cause and
sent its reader to stop it. Now it states the measured account.
"""

from __future__ import annotations

from lab_commons.box import Capacity, Holding
from lab_commons.box.ledger import _decide
from lab_commons.box.outside import memory_account
from lab_commons.box.supply import Reading, Usage
from lab_commons.compute.model import Demand

GiB = 2**30
_CAP = Capacity(cpu=8.0, mem_bytes=28 * GiB, seats={}, kept_bytes=4 * GiB)
_HELD = Holding(what='verify:tree', pid=10, cpu=1, mem_bytes=GiB, seats={}, deadline=1234.0)
_READING = Reading(
    cores=8.0, idle_cores=8.0, total_bytes=32 * GiB, available_bytes=4 * GiB, usage={10: Usage(GiB, 0.0)}
)
#: ``{pid: (image, parent)}``: the holder 10 and its child 11, two editor processes, one agent CLI.
_ROWS = {
    10: ('python.exe', 1),
    11: ('python.exe', 10),
    20: ('Code.exe', 1),
    21: ('Code.exe', 20),
    30: ('claude.exe', 1),
}
_WS = {10: GiB // 2, 11: GiB // 2, 20: 2 * GiB, 21: GiB, 30: 3 * GiB}


def test_the_account_names_the_unqueued_processes_and_the_unattributed_rest() -> None:
    said = memory_account(_CAP, [_HELD], _READING, rows=lambda: _ROWS, resident=_WS.get)
    assert '32 GB total' in said
    assert '4 GB available' in said
    assert 'ledger claims hold 1 GB' in said
    assert 'outside the ledger 27 GB' in said  # 32 - 4 available - 1 held
    assert 'Code.exe x2 3 GB' in said
    assert 'claude.exe 3 GB' in said
    assert 'python.exe' not in said, "the holder's own tree is the ledger's, never outside it"
    assert '21 GB held by no process' in said  # 27 - 6 GB of outside processes: kernel pools, drivers, the OS


def test_a_memory_refusal_carries_the_account_beside_the_holders() -> None:
    """PLANTED CONTROL: a refusal lacking only cores carries no memory account."""
    refusal = _decide(_CAP, [_HELD], _READING, Demand(cpu=1, mem_gb=2.0), 'w', account=_account)
    assert refusal is not None
    assert 'verify:tree' in refusal
    assert 'outside the ledger' in refusal
    roomy = Reading(cores=8.0, idle_cores=8.0, total_bytes=32 * GiB, available_bytes=20 * GiB)
    cores = _decide(_CAP, [_HELD], roomy, Demand(cpu=8, mem_gb=1.0), 'w', account=_account)
    assert cores is not None
    assert 'outside the ledger' not in cores


def _account(capacity: Capacity, held: list[Holding], reading: Reading) -> str:
    return memory_account(capacity, held, reading, rows=lambda: _ROWS, resident=_WS.get)
