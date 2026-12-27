"""Every ``lab_commons.hpc`` ssh to a login host SHARES a connection and is RATE-LIMITED, machine-wide.

User ruling 2026-11-11: every agent may use the key-only doors, but the 2026-11-06 ban came from agents opening
dozens of ssh connections in poll loops until the login nodes refused ssh. So the one ssh runner
(:func:`lab_commons.hpc.cluster.ssh_runner`) goes through a :class:`Gate` per host:

- SHARING, per platform. POSIX: an OpenSSH ControlMaster (``ControlMaster=auto``, a ``ControlPath`` under the
  machine home's ``state/hpc-ssh`` keyed by a hash of ``user@host``, ``ControlPersist`` :data:`PERSIST`), so
  every agent and session on the machine rides ONE connection per host. Windows: OpenSSH for Windows has no
  multiplexing, so a machine-wide per-host file lock serializes the calls -- at most one live ssh per host. The
  wait for it is BOUNDED (``lock_wait``): a login node that authenticates and then stalls (measured on Ada
  2026-11-30: over 60 s before ``hostname`` printed) must not queue every agent on the machine behind it, so past
  the bound the call is refused (:class:`HostBusy`) naming how long the holder has held it and its own bound. The
  holder never outlives its command: the runner's command timeout kills the ssh, which releases the lock.
- RATE, machine-wide, per host (a state file under the same lock): a door invocation (one runner, however many
  commands it sends) takes one slot; slots are at least ``min_interval`` apart and at most ``max_per_window``
  per ``window`` (each a duration, ``"5 s"``, :mod:`lab_commons.quantity`). Over the limit it REFUSES
  (:class:`RateLimited`) naming the wait and the server-side pollers; only the window refuses -- the interval is
  waited out in the door, at most one interval. A submission waits for its slot instead (:func:`patient`).
  Defaults :data:`LIMITS`; the machine file's ``[hpc.ssh]`` overrides them.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sys
import time
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Final

from lab_commons.config import machine
from lab_commons.home import part
from lab_commons.quantity import Renamed, parse, refuse_renamed

__all__ = [
    'LIMITS', 'PERSIST', 'POLL_CEILING_S', 'Gate', 'HostBusy', 'Limits', 'RateLimited', 'limits_of', 'locked',
    'patient', 'poll_after',
]  # fmt: skip

#: How long an idle shared master stays up after its last command.
PERSIST: Final = '10m'


@dataclass(frozen=True)
class Limits:
    """New ssh sessions per host: at least *min_interval_s* apart, at most *max_per_window* per *window_s*.

    *lock_wait_s* bounds the wait for the per-host lock where ssh cannot share a connection (Windows).
    """

    min_interval_s: float = 5.0
    max_per_window: int = 30
    window_s: float = 600.0
    lock_wait_s: float = 60.0

    def __post_init__(self) -> None:
        """A limit that admits nothing, or everything, is refused."""
        if self.min_interval_s < 0 or self.max_per_window < 1 or self.window_s <= 0 or self.lock_wait_s < 0:
            msg = f'an unusable [hpc.ssh] limit: {self}'
            raise ValueError(msg)


LIMITS: Final = Limits()
#: ``[hpc.ssh]``'s duration keys and the :class:`Limits` field (seconds) each fills.
_DURATIONS: Final = {'min_interval': 'min_interval_s', 'window': 'window_s', 'lock_wait': 'lock_wait_s'}
_KEYS: Final = frozenset({*_DURATIONS, 'max_per_window'})
#: The unit-suffixed spellings the 2026-11-25 ruling retired, refused with their new line; never read.
_RENAMED: Final = {'min_interval_s': Renamed('min_interval', 's'), 'window_s': Renamed('window', 's')}


def limits_of(table: dict[str, Any] | None = None) -> Limits:
    """The machine file's ``[hpc.ssh]`` over :data:`LIMITS`; a retired or unknown key is refused by name."""
    raw = (machine().get('hpc', {}) if table is None else table).get('ssh', {})
    refuse_renamed('[hpc.ssh]', raw, _RENAMED)
    if unknown := set(raw) - _KEYS:
        msg = f'[hpc.ssh] has unknown keys {sorted(unknown)}; known: {sorted(_KEYS)}'
        raise ValueError(msg)
    values: dict[str, Any] = {
        str(_DURATIONS.get(key, key)): parse(f'[hpc.ssh] {key}', value, 'duration') if key in _DURATIONS else value
        for key, value in raw.items()
    }
    return Limits(**values)


#: Seconds a session of this context waits for a slot of a full window: none, but inside :func:`patient`.
_PATIENCE: ContextVar[float] = ContextVar('hpc-ssh-patience', default=0.0)


@contextlib.contextmanager
def patient(windows: float = 2.0) -> Iterator[None]:
    """Let every new session in this block wait for its slot, up to *windows* rate windows, before it is refused.

    For a caller that has sent nothing yet and would only be asked to start over, a job's submission. The rate stands:
    a waiter takes the slot of a later window. A poll loop never uses it, it asks less often (:func:`poll_after`).
    """
    held = _PATIENCE.set(windows * limits_of().window_s)
    try:
        yield
    finally:
        _PATIENCE.reset(held)


#: The longest pause between two questions about one waited-for job, and the share of its wait a pause may be.
POLL_CEILING_S: Final = 600.0
_POLL_SHARE: Final = 0.1


def poll_after(waited_s: float, base_s: float) -> float:
    """The pause before the next question about a job waited for since *waited_s*: *base_s*, then a tenth of the wait.

    Every question is a session of its host. Measured 2026-12-27: a handful of jobs of hours, each asked about every
    two minutes, spent the whole window, and the next submission was refused.
    """
    return max(base_s, min(waited_s * _POLL_SHARE, POLL_CEILING_S))


class RateLimited(RuntimeError):
    """A new ssh session to a host would exceed its machine-wide rate; nothing ran."""


class HostBusy(RuntimeError):
    """The per-host lock stayed held past ``lock_wait``: another call on this machine holds the host; nothing ran."""


class _Waited(TimeoutError):
    """The lock was not free within the bound."""


_FAR: Final = 2**31 - 2
#: How often a waiter retries the lock.
_RETRY_S: Final = 0.05


def _try_lock(handle: BinaryIO) -> bool:
    """Take the lock without waiting; ``False`` while another holder has it."""
    try:
        if os.name == 'nt':
            import msvcrt  # noqa: PLC0415 -- the platform's own lock

            handle.seek(_FAR)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl  # noqa: PLC0415 -- the platform's own lock

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(handle: BinaryIO) -> None:
    if os.name == 'nt':
        import msvcrt  # noqa: PLC0415 -- the platform's own lock

        handle.seek(_FAR)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl  # noqa: PLC0415 -- the platform's own lock

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def locked(path: Path, wait: float | None = None) -> Iterator[None]:
    """An exclusive machine-wide lock on *path*, waited for at most *wait* seconds (``None``: until free).

    Raises:
        _Waited: *wait* passed with the lock still held elsewhere.

    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as handle:
        deadline = None if wait is None else time.monotonic() + wait
        while not _try_lock(handle):
            if deadline is not None and time.monotonic() >= deadline:
                raise _Waited
            time.sleep(_RETRY_S)
        try:
            yield
        finally:
            _unlock(handle)


@dataclass
class Gate:
    """One host's sharing and rate state; one per runner, so its first command takes the session's slot."""

    host: str
    root: Path = field(default_factory=lambda: part('state') / 'hpc-ssh')
    limits: Limits | None = None
    platform: str = sys.platform
    clock: Callable[[], float] = time.time
    sleep: Callable[[float], None] = time.sleep
    _admitted: bool = False

    @property
    def key(self) -> str:
        """The host's file stem: a hash, so no fleet name lands in a path."""
        return hashlib.sha256(self.host.encode()).hexdigest()[:16]

    @property
    def multiplexed(self) -> bool:
        """POSIX shares one ControlMaster; Windows OpenSSH cannot, so it serializes on a lock."""
        return self.platform != 'win32'

    def options(self) -> list[str]:
        """The ssh ``-o`` options that share the connection (none where the platform cannot)."""
        if not self.multiplexed:
            return []
        sock = self.root / f'{self.key}.sock'
        return ['-o', 'ControlMaster=auto', '-o', f'ControlPath={sock.as_posix()}', '-o', f'ControlPersist={PERSIST}']

    def _admit(self) -> None:
        """Take the session's slot, waiting out a full window only inside :func:`patient`.

        Raises:
            RateLimited: the window is full, for longer than the caller has the patience to wait.

        """
        until = self.clock() + _PATIENCE.get()
        while (wait := self._slot(until)) > 0:  # slept outside the rate lock: another host's caller is not held
            sys.stderr.write(f'hpc: {wait:.0f} s until the next session to this host is allowed; waiting\n')
            self.sleep(wait)
        self._admitted = True

    def _slot(self, until: float) -> float:
        """``0`` with a slot taken, else the seconds until one is free, which end by *until*."""
        limits = self.limits or limits_of()
        state = self.root / f'{self.key}.json'
        with locked(self.root / f'{self.key}.rate.lock'):
            now = self.clock()
            stamps = json.loads(state.read_text(encoding='utf-8')) if state.is_file() else []
            stamps = [s for s in stamps if now - s < limits.window_s]
            if len(stamps) >= limits.max_per_window:
                wait = limits.window_s - (now - stamps[0])
                if now + wait <= until:
                    return wait
                msg = (
                    f'hpc ssh rate limit: the next session to this host is allowed in {wait:.0f}s '
                    f'({len(stamps)}/{limits.max_per_window} in {limits.window_s:g}s, at least '
                    f'{limits.min_interval_s:g}s apart; [hpc.ssh] in the machine file). Do not poll in a loop: '
                    'read where a run is with `python -m dev_lab.dev.forge queue`, or let ONE '
                    '`python -m lab_commons.hpc gather -c <job> --wait` poll (one session, polls >= 60 s apart).'
                )
                raise RateLimited(msg)
            if stamps and now - stamps[-1] < limits.min_interval_s:
                # PACED, not refused: a pipeline's back-to-back doors wait out at most one interval here,
                # under the rate lock, so concurrent callers queue in order rather than fail.
                self.sleep(limits.min_interval_s - (now - stamps[-1]))
                now = self.clock()
            state.parent.mkdir(parents=True, exist_ok=True)
            state.write_text(json.dumps([*stamps, now]), encoding='utf-8')
        return 0.0

    @contextlib.contextmanager
    def call(self, bound: float) -> Iterator[None]:
        """Hold for one ssh command of at most *bound* s: the session's slot, the host lock where it cannot share.

        Raises:
            HostBusy: the host lock stayed held past ``lock_wait``; the message names the holder's age and bound.

        """
        if not self._admitted:
            self._admit()
        if self.multiplexed:
            yield
            return
        limits = self.limits or limits_of()
        holder = self.root / f'{self.key}.held.json'
        try:
            with locked(self.root / f'{self.key}.lock', limits.lock_wait_s):
                holder.write_text(json.dumps({'since': self.clock(), 'bound': bound}), encoding='utf-8')
                yield
        except _Waited:
            raise HostBusy(self._busy(holder, limits.lock_wait_s)) from None

    def _busy(self, holder: Path, waited: float) -> str:
        held = json.loads(holder.read_text(encoding='utf-8')) if holder.is_file() else {}
        age = f'{self.clock() - held["since"]:.0f} s' if 'since' in held else 'an unknown time'
        bound = f'bound {held["bound"]:.0f} s' if 'bound' in held else 'bound unknown'
        return (
            f'hpc ssh: {self.host} is busy behind another ssh call held for {age} ({bound}); waited {waited:g} s '
            '([hpc.ssh] lock_wait in the machine file). A login node that stalls after authenticating holds every '
            'call to it on this machine: retry later; do not loop.'
        )
