"""The liveness oracle, and the TWO INCIDENTS it has to satisfy at once.

They point in OPPOSITE directions and the danger is fixing either alone:

* 2026-09-02 -- a dead holder's recycled pid blocked every gate on the box: a bare ``pid_alive`` on a
  recorded number. The box ledger records the creation stamp beside the pid; ``test_box.py``'s
  ``test_a_dead_launchers_row_is_reaped`` plants the recycled pid.
* 2026-09-03 -- a seat was released when the python CLIENT exited while the job it drove ran on for an
  hour. The ledger hands the claim to the job (``lab_commons.box.hand_over``); ``test_box.py``'s
  ``test_a_claim_handed_to_a_vendor_lives_and_is_reaped_with_it`` pins it.

What stays here is the oracle's own conservative direction.
"""

from __future__ import annotations

import os

import pytest

from lab_commons import proc
from lab_commons.liveness import still_the_same_process

_STAMP = 111
_OTHER_STAMP = 222


def test_an_unreadable_stamp_cannot_disprove_an_identity() -> None:
    """``None`` from the clock means STILL HELD; a differing stamp is another process."""
    pid = os.getpid()
    assert still_the_same_process(pid, _STAMP, alive=lambda _p: True, clock=lambda _p: None)
    assert still_the_same_process(pid, None, alive=lambda _p: True, clock=lambda _p: _OTHER_STAMP)
    assert not still_the_same_process(pid, _STAMP, alive=lambda _p: True, clock=lambda _p: _OTHER_STAMP)
    assert not still_the_same_process(pid, _STAMP, alive=lambda _p: False, clock=lambda _p: _STAMP)


def test_a_process_the_caller_may_not_open_is_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    """WS5 2026-12-04: ``OpenProcess`` on a protected live process (WmiPrvSE.exe) fails ACCESS DENIED, not gone."""

    class _Denied:
        def OpenProcess(self, *_args: object) -> int:
            return 0

    monkeypatch.setattr(proc.os, 'name', 'nt')
    monkeypatch.setattr(proc, '_kernel32', _Denied)
    monkeypatch.setattr(proc, '_last_error', lambda: proc._ERROR_ACCESS_DENIED)
    assert proc.pid_alive(7972)
    monkeypatch.setattr(proc, '_last_error', lambda: proc._ERROR_INVALID_PARAMETER)
    assert not proc.pid_alive(7972), 'a pid that names no process is gone'
