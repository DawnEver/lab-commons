"""``lab_commons.proc`` — the ONE home for reading this box's memory and its process table.

Ported from consumer-a's ``core/utils/proc.py``. That repo carried TWO duplicated
``_MEMORYSTATUSEX`` ctypes structs -- one in production (``core/utils/proc.py``), one in the dev
tree (``scripts/gate/width.py``) -- because its layering rule forbids the dev tree importing
production code. An installed package is importable from both, so the duplication ends here.

The readings themselves are syscalls and are asserted as PROPERTIES (a total, an available, their
ordering), never as values: a box's free RAM is not a constant. Everything that can be PLANTED --
the descendant walk, the pid-reuse refutation, the unreadable-table case -- is planted, by
injecting the table rather than mocking the function under test.
"""

import os
import subprocess
import sys
import time

import pytest

from lab_commons import _proc_darwin, _proc_linux, proc
from lab_commons._proc_darwin import parse_ps_rows, parse_vm_stat
from lab_commons._proc_linux import stat_start_time
from lab_commons.liveness import creation_stamp
from lab_commons.proc import (
    SystemMemory,
    descendants,
    kill_pid,
    kill_process_tree,
    peak_working_set_bytes,
    pid_alive,
    process_tree,
    system_memory,
    working_set_bytes,
)


class TestSystemMemory:
    def test_this_box_is_readable(self) -> None:
        # A floor under the scan: finding NOTHING would make every assertion below vacuous.
        reading = system_memory()
        assert reading is not None, 'neither backend could read this box -- the reader is broken'

    def test_available_never_exceeds_total(self) -> None:
        reading = system_memory()
        assert 0 < reading.available_bytes <= reading.total_bytes

    def test_used_is_derived_not_read_twice(self) -> None:
        reading = SystemMemory(total_bytes=8, available_bytes=3)
        assert reading.used_bytes == 5
        # abs=0.0 IS the floor, stated rather than defaulted: 5/8 is exactly representable in binary
        # and used_bytes/total_bytes is one division of two small exact ints, so there is no rounding
        # path to absorb. A non-zero floor here would forgive an arithmetic change that cannot happen.
        assert reading.used_fraction == pytest.approx(5 / 8, abs=0.0)

    def test_reports_bytes_not_gigabytes(self) -> None:
        # A pool sizer divides by a per-worker footprint; a value pre-rounded to 0.1 GB has thrown
        # away the only precision that division has.
        assert system_memory().total_bytes > 1024**3


class TestWorkingSet:
    def test_reads_our_own_process(self) -> None:
        held = working_set_bytes(os.getpid())
        assert held is not None
        assert held > 0

    def test_unreadable_pid_is_none_not_zero(self) -> None:
        # `None` (gone/denied) and `0` are different facts, and only the first may be read as
        # "unknown". A ceiling enforcer must never read `None` as "under the ceiling".
        assert working_set_bytes(-1) is None
        assert peak_working_set_bytes(-1) is None

    def test_the_peak_keeps_what_the_process_has_given_back(self) -> None:
        """2026-12-26: a run claimed what it held at that moment, 140 MB, and grew to 2.4 GB."""
        before = peak_working_set_bytes(os.getpid())
        if sys.platform == 'darwin':
            assert before is None, 'ps tells no peak of a process there'
            return
        assert before is not None
        block = bytearray(before + 64 * 1024**2)  # more than it ever held, every page touched
        del block
        peak, now = peak_working_set_bytes(os.getpid()), working_set_bytes(os.getpid())
        assert peak is not None
        assert now is not None
        assert peak > before
        assert peak >= now


class TestLiveness:
    def test_our_own_pid_is_alive(self) -> None:
        assert pid_alive(os.getpid()) is True

    def test_a_nonexistent_pid_is_not_alive(self) -> None:
        assert pid_alive(-1) is False
        assert pid_alive(0) is False


class TestDescendants:
    """The closure walk, with the process table INJECTED so pid reuse can be planted."""

    def test_collects_the_whole_tree(self) -> None:
        rows = {10: ('root.exe', 1), 11: ('mid.exe', 10), 12: ('leaf.exe', 11), 20: ('other.exe', 1)}
        assert descendants(10, rows, lambda _pid: None) == frozenset({10, 11, 12})

    def test_a_pid_absent_from_the_table_has_no_tree(self) -> None:
        assert descendants(99, {10: ('root.exe', 1)}, lambda _pid: None) == frozenset()

    def test_refuses_an_edge_whose_child_predates_its_parent(self) -> None:
        # The planted landmine: Windows never clears a dead parent's pid off its orphans, so a
        # recycled pid inherits "children" it never spawned. A child cannot predate its parent.
        rows = {10: ('recycled.exe', 1), 11: ('stranger.exe', 10)}
        created = {10: 5000, 11: 1000}
        assert descendants(10, rows, created.get) == frozenset({10})

    def test_keeps_an_edge_with_equal_creation_stamps(self) -> None:
        # FILETIME granularity is coarse enough that a fast spawn shares its parent's stamp.
        # Dropping those loses REAL children -- the direction that leaves survivors.
        rows = {10: ('root.exe', 1), 11: ('child.exe', 10)}
        created = {10: 5000, 11: 5000}
        assert descendants(10, rows, created.get) == frozenset({10, 11})

    def test_terminates_on_a_forged_cycle(self) -> None:
        rows = {10: ('a.exe', 11), 11: ('b.exe', 10)}
        assert descendants(10, rows, lambda _pid: None) == frozenset({10, 11})


class TestProcessTree:
    def test_unreadable_table_is_empty_never_just_the_root(self, monkeypatch) -> None:
        # `frozenset()` and `{pid}` must differ: a caller may not mistake an unreadable machine
        # for a childless process and report having reaped something it never saw.
        monkeypatch.setattr('lab_commons.proc._process_rows', lambda: None)
        assert process_tree(os.getpid()) == frozenset()

    def test_includes_ourselves_on_a_readable_box(self) -> None:
        assert os.getpid() in process_tree(os.getpid())


class TestKill:
    def test_killing_a_nonexistent_pid_reports_failure(self) -> None:
        # It must be able to FAIL. A cleanup that always reports success is indistinguishable
        # from one that works, from the outside.
        assert kill_pid(-1) is False

    def test_killing_an_unreadable_tree_reaps_nothing(self, monkeypatch) -> None:
        monkeypatch.setattr('lab_commons.proc._process_rows', lambda: None)
        assert kill_process_tree(424242) == frozenset()

    def test_kills_descendants_before_the_root(self, monkeypatch) -> None:
        # Killing the root first is what leaves survivors: children are orphaned, not reaped,
        # and once orphaned nothing links them back to the tree that spawned them.
        order: list[int] = []
        monkeypatch.setattr('lab_commons.proc.process_tree', lambda _pid: frozenset({10, 11, 12}))
        monkeypatch.setattr('lab_commons.proc.kill_pid', lambda pid: (order.append(pid), True)[1])
        monkeypatch.setattr('lab_commons.proc.pid_alive', lambda _pid: False)
        assert kill_process_tree(10) == frozenset({10, 11, 12})
        assert order[-1] == 10, 'the root must be killed LAST'

    def test_reports_only_what_it_confirmed(self, monkeypatch) -> None:
        monkeypatch.setattr('lab_commons.proc.process_tree', lambda _pid: frozenset({10, 11}))
        monkeypatch.setattr('lab_commons.proc.kill_pid', lambda pid: pid == 11)
        monkeypatch.setattr('lab_commons.proc.pid_alive', lambda _pid: False)
        assert kill_process_tree(10) == frozenset({11})

    def test_a_survivor_past_the_ceiling_is_not_confirmed(self, monkeypatch) -> None:
        # PLANTED CONTROL: a pid that ignores its kill must not be reported as reaped.
        monkeypatch.setattr('lab_commons.proc.process_tree', lambda _pid: frozenset({10, 11, 12}))
        monkeypatch.setattr('lab_commons.proc.kill_pid', lambda _pid: True)
        monkeypatch.setattr('lab_commons.proc.pid_alive', lambda pid: pid == 11)
        started = time.monotonic()
        assert kill_process_tree(10, ceiling_s=0.2) == frozenset({10, 12})
        assert time.monotonic() - started < 5, 'the wait must honor its ceiling'

    def test_every_returned_pid_is_gone_on_return(self) -> None:
        # A SIGKILL is asynchronous: measured on Ada, the grandchild was still running right after
        # the old return. Confirmed means GONE, observed at the moment the function returns.
        grandchild = 'import time; time.sleep(120)'
        parent = (
            'import subprocess, sys, time; '
            f'c = subprocess.Popen([sys.executable, "-c", {grandchild!r}]); '
            'print(c.pid, flush=True); time.sleep(120)'
        )
        proc = subprocess.Popen([sys.executable, '-c', parent], stdout=subprocess.PIPE, text=True, encoding='utf-8')
        try:
            child = int(proc.stdout.readline())
            confirmed = kill_process_tree(proc.pid)
            alive = {pid for pid in (proc.pid, child) if pid_alive(pid)}
            assert {proc.pid, child} <= confirmed
            assert alive == set(), f'pids still alive on return: {sorted(alive)}'
        finally:
            proc.kill()
            proc.wait()
            proc.stdout.close()


class TestTheDarwinBackend:
    """macOS has neither ``kernel32`` nor ``/proc``, so it reads ``ps``/``sysctl``/``vm_stat``.

    Until 2026-10-10 every reader here answered NOTHING on macOS -- the unreadable-machine shape the
    module docstring names as the defect -- and the macOS CI legs said so. The parsers are planted
    here so a Windows desk exercises them; the live readings are the class tests above, on macOS.
    """

    def test_vm_stat_available_is_free_plus_inactive_pages(self) -> None:
        text = (
            'Mach Virtual Memory Statistics: (page size of 16384 bytes)\n'
            'Pages free:                               1000.\n'
            'Pages active:                             5000.\n'
            'Pages inactive:                           3000.\n'
            'Pages speculative:                         200.\n'
        )
        reading = parse_vm_stat(text, total_bytes=16 * 1024**3)
        assert reading == (16 * 1024**3, 4000 * 16384)

    def test_vm_stat_without_its_page_size_is_unreadable(self) -> None:
        assert parse_vm_stat('Pages free: 1.\nPages inactive: 2.\n', total_bytes=1024**3) is None

    def test_ps_rows_are_pid_to_name_and_parent(self) -> None:
        text = '    1     0 /sbin/launchd\n  412     1 /usr/bin/some tool\n garbage\n'
        assert parse_ps_rows(text) == {1: ('/sbin/launchd', 0), 412: ('/usr/bin/some tool', 1)}


def test_a_linux_stat_line_yields_its_start_time_even_with_a_paren_in_the_name() -> None:
    fields = ' '.join(str(n) for n in range(3, 53))  # field 3 (state) onward; starttime is field 22
    assert stat_start_time(f'4242 (odd) name)) {fields}') == 22
    assert stat_start_time('garbage') is None


def test_this_process_has_a_creation_stamp_wherever_the_kernel_offers_one() -> None:
    stamp = creation_stamp(os.getpid())
    assert stamp is not None, 'Windows, Linux and macOS must each refute a recycled pid'


class TestDarwinZombie:
    """macOS has no ``/proc``: a zombie is read from ``ps -o stat=``, stubbed here so any desk runs it."""

    @pytest.mark.parametrize(('stat', 'zombie'), [('Z+\n', True), ('Z\n', True), ('S+\n', False), (None, False)])
    def test_a_ps_stat_starting_with_z_is_a_zombie(self, monkeypatch, stat, zombie) -> None:
        monkeypatch.setattr(_proc_darwin, '_tool', lambda *argv: stat if argv[:3] == ('ps', '-o', 'stat=') else None)
        assert _proc_darwin.is_zombie(4242) is zombie

    def test_the_posix_reader_is_the_darwin_one_on_darwin(self, monkeypatch) -> None:
        monkeypatch.setattr(proc.sys, 'platform', 'darwin')
        assert proc._posix() is _proc_darwin
        monkeypatch.setattr(proc.sys, 'platform', 'linux')
        assert proc._posix() is _proc_linux, 'planted control: linux keeps reading /proc'


class TestDarwinStartTime:
    """macOS has no ``/proc/<pid>/stat``: the creation stamp is ``ps -o lstart=``, stubbed so any desk runs it."""

    def test_an_lstart_is_read_as_local_epoch_seconds(self) -> None:
        expected = int(time.mktime(time.strptime('Thu Oct 30 10:11:12 2026', '%a %b %d %H:%M:%S %Y')))
        assert _proc_darwin.parse_lstart('Thu Oct 30 10:11:12 2026\n') == expected
        assert _proc_darwin.parse_lstart('Thu Oct  2 09:01:02 2026') is not None, 'ps pads a one-digit day'
        assert _proc_darwin.parse_lstart('garbage') is None, 'planted control: an unparsable stamp is unknown'

    def test_the_start_time_asks_ps_for_this_pid(self, monkeypatch) -> None:
        asked = []
        monkeypatch.setattr(_proc_darwin, '_tool', lambda *argv: asked.append(argv) or 'Thu Oct 30 10:11:12 2026\n')
        assert _proc_darwin.start_time(4242) == _proc_darwin.parse_lstart('Thu Oct 30 10:11:12 2026')
        assert asked == [('ps', '-o', 'lstart=', '-p', '4242')]
        monkeypatch.setattr(_proc_darwin, '_tool', lambda *_argv: None)
        assert _proc_darwin.start_time(4242) is None

    def test_the_creation_stamp_asks_the_darwin_reader_on_darwin(self, monkeypatch) -> None:
        monkeypatch.setattr(proc.sys, 'platform', 'darwin')
        monkeypatch.setattr(proc.os, 'name', 'posix')
        monkeypatch.setattr(_proc_darwin, 'start_time', lambda _pid: 1_700_000_000)
        assert proc._creation_time(4242) == 1_700_000_000
