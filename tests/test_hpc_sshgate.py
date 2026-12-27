"""Every hpc ssh shares a connection and is rate-limited machine-wide (user ruling 2026-11-11)."""

from __future__ import annotations

import subprocess
import threading
import time
from pathlib import Path

import pytest

from lab_commons.hpc import cluster, reach
from lab_commons.hpc.config import POLL_FLOOR_S, Policy
from lab_commons.hpc.sshgate import LIMITS, Gate, HostBusy, Limits, RateLimited, limits_of, patient, poll_after

HOST = 'alice@hpclogin01.example.org'


class Clock:
    """A clock a test moves by hand."""

    def __init__(self) -> None:
        """Start at an arbitrary epoch second."""
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        """A sleep that moves this clock, recorded so a test can read the wait."""
        self.slept = [*getattr(self, 'slept', []), seconds]
        self.now += seconds


def _gate(root: Path, clock: Clock, platform: str = 'linux', limits: Limits = LIMITS) -> Gate:
    return Gate(HOST, root=root, limits=limits, platform=platform, clock=clock, sleep=clock.sleep)


def _enter(gate: Gate) -> None:
    with gate.call(60.0):
        pass


def test_a_second_session_inside_the_interval_waits_it_out_in_the_door(tmp_path: Path) -> None:
    """The interval PACES a pipeline's back-to-back doors; it never refuses them (the window cap does)."""
    clock = Clock()
    _enter(_gate(tmp_path, clock))
    clock.now += 2
    _enter(_gate(tmp_path, clock))
    assert clock.slept == [3.0]  # the planted control: inside the interval, it waited exactly the remainder
    clock.now += 10
    _enter(_gate(tmp_path, clock))
    assert clock.slept == [3.0]  # outside it, no wait


def test_the_window_refusal_names_the_wait_and_the_doors(tmp_path: Path) -> None:
    clock = Clock()
    limits = Limits(min_interval_s=0, max_per_window=1, window_s=60)
    _enter(_gate(tmp_path, clock, limits=limits))
    with pytest.raises(RateLimited, match=r'allowed in 60s') as refused:
        _enter(_gate(tmp_path, clock, limits=limits))
    assert 'forge queue' in str(refused.value)
    assert 'gather -c <job> --wait' in str(refused.value)


def test_one_runner_takes_one_slot_however_many_commands(tmp_path: Path) -> None:
    gate = _gate(tmp_path, Clock())
    for _ in range(5):
        _enter(gate)


def test_the_window_caps_sessions(tmp_path: Path) -> None:
    clock = Clock()
    limits = Limits(min_interval_s=0, max_per_window=2, window_s=60)
    _enter(_gate(tmp_path, clock, limits=limits))
    _enter(_gate(tmp_path, clock, limits=limits))
    with pytest.raises(RateLimited, match='2/2'):
        _enter(_gate(tmp_path, clock, limits=limits))
    clock.now += 60
    _enter(_gate(tmp_path, clock, limits=limits))


def test_a_submission_waits_for_the_slot_of_a_later_window_and_takes_it(tmp_path: Path) -> None:
    """2026-12-27: a case submission was refused while a few waits had spent the window; the rate itself stands."""
    clock = Clock()
    limits = Limits(min_interval_s=0, max_per_window=1, window_s=60)
    _enter(_gate(tmp_path, clock, limits=limits))
    with patient():
        _enter(_gate(tmp_path, clock, limits=limits))
    assert clock.slept == [60.0]
    with pytest.raises(RateLimited):  # PLANTED CONTROL: outside the block a full window refuses at once
        _enter(_gate(tmp_path, clock, limits=limits))
    with patient(0.05), pytest.raises(RateLimited):  # and patience has an end: 30 s of the 60 needed
        _enter(_gate(tmp_path, clock, limits=limits))
    assert clock.slept == [60.0]


def test_a_long_wait_asks_ever_more_rarely() -> None:
    assert poll_after(0, 120) == 120
    assert poll_after(3600, 120) == 360
    assert poll_after(5 * 3600, 120) == 600, 'one question a window from there on'
    assert poll_after(5 * 3600, 900) == 900, 'a declared poll is never shortened'


def test_posix_shares_one_controlmaster_keyed_by_a_hash(tmp_path: Path) -> None:
    options = _gate(tmp_path, Clock()).options()
    assert 'ControlMaster=auto' in options
    assert 'ControlPersist=10m' in options
    path = next(o for o in options if o.startswith('ControlPath='))
    assert path.startswith(f'ControlPath={tmp_path.as_posix()}/')
    assert 'hpclogin01' not in path


def test_windows_cannot_multiplex_so_it_names_no_control_path(tmp_path: Path) -> None:
    assert _gate(tmp_path, Clock(), platform='win32').options() == []


def test_windows_serializes_one_live_ssh_per_host(tmp_path: Path) -> None:
    """PLANTED CONTROL: a second call waits while the first holds the host lock."""
    limits = Limits(min_interval_s=0)
    first, second = (_gate(tmp_path, Clock(), 'win32', limits) for _ in range(2))
    order: list[str] = []
    inside = threading.Event()

    def hold() -> None:
        with first.call(60.0):
            inside.set()
            time.sleep(0.5)
            order.append('first out')

    def follow() -> None:
        with second.call(60.0):
            order.append('second in')

    a = threading.Thread(target=hold)
    a.start()
    inside.wait()
    b = threading.Thread(target=follow)
    b.start()
    a.join()
    b.join()
    assert order == ['first out', 'second in']


def test_the_ssh_runner_carries_the_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []
    monkeypatch.setattr(cluster, '_completed', lambda argv, _s, _t: seen.append(argv) or 'ok')
    clock = Clock()
    one = Limits(min_interval_s=0, max_per_window=1, window_s=60)
    run = cluster.ssh_runner(HOST, gate=_gate(tmp_path, clock, limits=one))
    assert run('true', None) == 'ok'
    assert 'ControlMaster=auto' in seen[0]
    with pytest.raises(RateLimited):
        cluster.ssh_runner(HOST, gate=_gate(tmp_path, clock, limits=one))('true', None)
    assert len(seen) == 1


def test_the_machine_file_overrides_the_limits_and_refuses_unknown_keys() -> None:
    assert limits_of({'ssh': {'min_interval': '9 s', 'window': '5 min'}}) == Limits(min_interval_s=9, window_s=300)
    assert limits_of({}) == LIMITS
    assert limits_of({'ssh': {'lock_wait': '2 min'}}).lock_wait_s == 120
    with pytest.raises(ValueError, match='unknown keys'):
        limits_of({'ssh': {'burst': 3}})
    with pytest.raises(ValueError, match=r'\[hpc.ssh\] min_interval_s = 9 is retired.*write min_interval = "9 s"'):
        limits_of({'ssh': {'min_interval_s': 9}})
    with pytest.raises(ValueError, match=r'\[hpc.ssh\] window = 600 is a bare number'):
        limits_of({'ssh': {'window': 600}})


def test_a_poll_below_the_floor_is_refused() -> None:
    Policy(poll_seconds=POLL_FLOOR_S)
    with pytest.raises(ValueError, match='unusable policy'):
        Policy(poll_seconds=POLL_FLOOR_S - 1)


def test_a_hung_holder_bounds_the_wait_with_a_named_refusal(tmp_path: Path) -> None:
    """The host lock is waited at most ``lock_wait``; past it the refusal names the holder and the door."""
    limits = Limits(min_interval_s=0, lock_wait_s=0.3)
    first, second = (_gate(tmp_path, Clock(), 'win32', limits) for _ in range(2))
    inside, release = threading.Event(), threading.Event()

    def hold() -> None:
        with first.call(bound=300.0):
            inside.set()
            release.wait()

    holder = threading.Thread(target=hold)
    holder.start()
    inside.wait()
    began = time.monotonic()
    try:
        with pytest.raises(HostBusy) as caught, second.call(bound=300.0):
            pass
    finally:
        release.set()
        holder.join()
    assert time.monotonic() - began < 5
    said = str(caught.value)
    assert HOST in said
    assert 'busy behind another ssh call held for 0 s' in said
    assert 'bound 300 s' in said
    assert 'waited 0.3 s' in said
    assert 'retry later; do not loop' in said


def test_a_timed_out_call_releases_the_host_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A held call ends with its command timeout: the next call enters at once."""
    monkeypatch.setattr(reach, 'section', lambda _name: {})
    bounds: list[float] = []

    def hangs(argv: list[str], _stdin: str | None, timeout: float) -> str:
        bounds.append(timeout)
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(cluster, '_completed', hangs)
    limits = Limits(min_interval_s=0, lock_wait_s=0.3)
    gate = _gate(tmp_path, Clock(), 'win32', limits)
    with pytest.raises(cluster.Unreachable):
        cluster.ssh_runner(HOST, 7.0, gate=gate)('hostname', None)
    assert bounds == [7.0]
    _enter(_gate(tmp_path, Clock(), 'win32', limits))
