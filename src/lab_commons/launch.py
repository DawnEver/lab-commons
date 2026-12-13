"""Tier 1 -- THE ONE PROCESS-LAUNCH DOOR: every child the kit starts opens no window and dies with its parent.

:func:`run` and :func:`popen` are the kit's only spawners (``tests/test_arch_one_door_launches_every_process.py``
refuses any other in ``src``). The door owns three facts about a child.

NO WINDOW (INCIDENT 2026-10-16: the console-less serve Task's git and uv children each opened a window on the
user's desktop). ``CREATE_NO_WINDOW`` is added ONLY when this process has no console (:func:`console_attached`): it
gives the child a console without a window, inherited by every plain descendant (MEASURED in
``tests/test_launch.py``). Under a console the flag would hand the child a new hidden console and cut it off from
the inherited streams (MEASURED: a pytest run under ``verify``'s job object printed nothing), so it is not added.

THE PARENT OWNS THE TREE (INCIDENT 2026-12-01: 236 of 742 processes on a workstation had a dead parent, up to 26 h
old -- hooks a harness abandoned at its timeout, and loops whose ``timeout`` wrapper alone was killed; every process
start then cost 2 to 4 s). On Windows the first spawn puts this process into a ``KILL_ON_JOB_CLOSE`` job
(:func:`lab_commons._winjob.own_tree`): every descendant is born in it, and the kernel kills them all when this
process ends for ANY reason, a hard ``TerminateProcess`` included. On POSIX a :func:`popen` child leads its own
process group, killed at this process's exit and at ``SIGTERM``/``SIGHUP``; a ``SIGKILL`` cannot be caught there,
and the reaper (``dev_lab.dev.reap``) finds what it leaves. A POSIX :func:`run` child is waited and stays in this
process's group, so it keeps the terminal a typed second factor needs.

A CHILD THAT MUST OUTLIVE ITS PARENT SAYS SO: ``outlive=True`` breaks it away from the job (Windows) or gives it a
session of its own (POSIX). An outer job that forbids breakaway refuses that start (``OSError``); the caller decides.

A SHELL LINE RUNS AS AN OWNED TREE THROUGH ``python -m lab_commons.launch -- <command>`` (:func:`main`; dev-lab
#1222). ``timeout`` signals only its child, so ``timeout 50m bash -c 'a & b & wait'`` left ``a`` and ``b`` running
for hours past the bound. Started through this door, the command is the door's child: when ``timeout`` ends the
door at the bound, or the command ends leaving a forked child behind, the whole tree goes with it.

A CHILD'S ENVIRONMENT IS COMPOSED FOR THE CHILD ALONE (#2399, the Ada Fluent recipe: every ``SLURM_*`` removed and
``I_MPI_HYDRA_BOOTSTRAP=fork`` set, or Intel MPI asks Slurm for a step and hangs). :func:`run` and :func:`popen` take
``env_set`` (values set or overridden), ``env_unset`` (names removed) and ``env_unset_prefixes`` (every name starting
with one removed); :func:`child_env` composes them over the caller's ``env`` or, without one, a copy of the inherited
environment (:func:`lab_commons.hostenv.inherited`, the ENV-IS-READ-ONCE entry). The parent's environment is never
changed; with none of the three the child inherits exactly as before.

A PROCESS ENDS ITSELF AT ITS DEADLINE: :func:`deadline` arms a watchdog that, at the declared time, prints one line
naming why, stops this process's descendants and exits -- so a hook never waits unbounded on stdin, a lock or a
network call. Stdlib only; ``subprocess`` is resolved at call time, so a test patching ``subprocess.run`` sees it.
"""

from __future__ import annotations

import atexit
import ctypes
import os
import signal
import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

__all__ = ['USAGE', 'Deadline', 'child_env', 'console_attached', 'deadline', 'main', 'popen', 'run']

#: ``subprocess.CREATE_NO_WINDOW``, spelled so the module imports where that name does not exist.
CREATE_NO_WINDOW: Final = 0x08000000
#: ``CREATE_BREAKAWAY_FROM_JOB``: the child leaves this process's job (``outlive=True``).
CREATE_BREAKAWAY_FROM_JOB: Final = 0x01000000

_LOCK = threading.Lock()
#: Whether this process owns its tree yet: the Windows job's handle (held, never closed, until the process ends; ``0``
#: when Windows refused it), or ``1`` once the POSIX exit and signal handlers are installed.
_OWNER: list[int] = []
#: POSIX children leading their own group, killed at this process's exit.
_GROUPS: list[subprocess.Popen[Any]] = []
#: Owned POSIX spawns in flight (``subprocess.Popen`` running, the child not yet in :data:`_GROUPS`), and the bound
#: signals that landed meanwhile: handled once the child is registered, so its group dies too (CI 49079675188).
_SPAWNING: list[int] = [0]
_DEFERRED: list[int] = []


def console_attached() -> bool:
    """Whether this process has a console (a visible OR a hidden one); always ``True`` off Windows."""
    return sys.platform != 'win32' or bool(ctypes.windll.kernel32.GetConsoleCP())


def _own_windows(*, breakaway: bool = True) -> None:
    """Make this process the owner of its tree, once; a refusal is said once on stderr, and spawns still happen."""
    with _LOCK:
        if _OWNER:
            return
        from lab_commons import _winjob  # noqa: PLC0415 -- ctypes.WinDLL exists only on Windows

        try:
            _OWNER.append(_winjob.own_tree(breakaway=breakaway))
        except OSError as refused:
            _OWNER.append(0)
            os.write(2, f'[launch] this process cannot own its children ({refused}); they may outlive it\n'.encode())


def _kill_groups() -> None:
    """Kill every owned POSIX group still holding a process."""
    for child in list(_GROUPS):
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError, PermissionError:
            if child.poll() is not None:
                _GROUPS.remove(child)


def _forget_empty_groups() -> None:
    for child in list(_GROUPS):
        try:
            os.killpg(child.pid, 0)
        except ProcessLookupError, PermissionError:
            if child.poll() is not None:
                _GROUPS.remove(child)


def _on_signal(signum: int, _frame: object) -> None:
    if _SPAWNING[0]:
        _DEFERRED.append(signum)
        return
    _kill_groups()
    signal.signal(signum, signal.SIG_DFL)
    os.kill(os.getpid(), signum)


def _own_posix() -> None:
    with _LOCK:
        if _OWNER:
            return
        _OWNER.append(1)
        atexit.register(_kill_groups)
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGTERM, signal.SIGHUP):
                if signal.getsignal(sig) is signal.SIG_DFL:
                    signal.signal(sig, _on_signal)


def _flags(kwargs: dict[str, Any], flag: int) -> None:
    kwargs['creationflags'] = int(kwargs.get('creationflags') or 0) | flag


def _prepared(kwargs: dict[str, Any], *, outlive: bool, waited: bool) -> bool:
    """Set the door's keywords for one spawn in *kwargs*; whether the child leads a group this process owns (POSIX)."""
    if sys.platform == 'win32':
        if not console_attached():
            _flags(kwargs, CREATE_NO_WINDOW)
        if outlive:
            _flags(kwargs, CREATE_BREAKAWAY_FROM_JOB)
        else:
            _own_windows()
        return False
    if outlive:
        kwargs['start_new_session'] = True
        return False
    if waited or kwargs.get('start_new_session') or kwargs.get('process_group') is not None:
        return False
    _own_posix()
    kwargs['process_group'] = 0
    return True


def child_env(
    base: Mapping[str, str], *, env_set: Mapping[str, str] | None = None, env_unset: Iterable[str] = (),
    env_unset_prefixes: Iterable[str] = (),
) -> dict[str, str]:  # fmt: skip
    """A new environment composed from *base*, which is never changed.

    Drops each *env_unset* name and every name starting with an *env_unset_prefixes* entry, then sets *env_set* over
    the rest. An empty prefix (it would clear everything) is refused.
    """
    prefixes = tuple(env_unset_prefixes)
    if '' in prefixes:
        msg = 'env_unset_prefixes holds an empty prefix, which would remove every variable; name the prefix'
        raise ValueError(msg)
    names = set(env_unset)
    kept = {k: v for k, v in base.items() if k not in names and not k.startswith(prefixes)}
    return kept | dict(env_set or {})


def _composed(
    kwargs: dict[str, Any], env_set: Mapping[str, str] | None, env_unset: Iterable[str], prefixes: Iterable[str],
) -> None:  # fmt: skip
    """Put the child's composed ``env`` in *kwargs* when an overlay or removal is declared; else leave it."""
    env_unset, prefixes = tuple(env_unset), tuple(prefixes)
    if env_set is None and not env_unset and not prefixes:
        return
    from lab_commons.hostenv import inherited  # noqa: PLC0415 -- read only when a child's env is composed

    base = kwargs.get('env')
    kwargs['env'] = child_env(inherited() if base is None else base, env_set=env_set, env_unset=env_unset,
                              env_unset_prefixes=prefixes)  # fmt: skip


def run(
    *args: Any,  # noqa: ANN401 -- subprocess.run's own signature
    outlive: bool = False, env_set: Mapping[str, str] | None = None, env_unset: Iterable[str] = (),
    env_unset_prefixes: Iterable[str] = (),
    **kwargs: Any,  # noqa: ANN401 -- the subprocess keywords
) -> subprocess.CompletedProcess[Any]:  # fmt: skip
    """:func:`subprocess.run` through the door: a waited child that opens no window and dies with this process."""
    _composed(kwargs, env_set, env_unset, env_unset_prefixes)
    _prepared(kwargs, outlive=outlive, waited=True)
    return subprocess.run(*args, **kwargs)  # noqa: PLW1510 -- the caller decides check


def popen(
    *args: Any,  # noqa: ANN401 -- Popen's own signature
    outlive: bool = False, env_set: Mapping[str, str] | None = None, env_unset: Iterable[str] = (),
    env_unset_prefixes: Iterable[str] = (),
    **kwargs: Any,  # noqa: ANN401 -- the subprocess keywords
) -> subprocess.Popen[Any]:  # fmt: skip
    """:class:`subprocess.Popen` through the door: a managed child that opens no window and dies with this process.

    ``outlive=True``: the child is meant to outlive this process (a detached runner, a held session) and leaves its
    tree. Every other child is killed with this process: however it ends (Windows), at its exit or at
    ``SIGTERM``/``SIGHUP`` (POSIX).
    """
    _composed(kwargs, env_set, env_unset, env_unset_prefixes)
    owned = _prepared(kwargs, outlive=outlive, waited=False)
    if not owned:
        return subprocess.Popen(*args, **kwargs)
    with _LOCK:
        _SPAWNING[0] += 1
    try:
        child = subprocess.Popen(*args, **kwargs)
        with _LOCK:
            _forget_empty_groups()
            _GROUPS.append(child)
    finally:
        with _LOCK:
            _SPAWNING[0] -= 1
            landed = [] if _SPAWNING[0] else _DEFERRED[:1]
            if landed:
                _DEFERRED.clear()
        if landed:
            _on_signal(landed[0], None)
    return child


class Deadline:
    """A watchdog: at its time this process prints one line naming why, stops its descendants and exits."""

    def __init__(self, seconds: float, why: str, *, code: int = 0) -> None:
        """Arm the watchdog: *seconds* from now, saying *why*, exiting with *code*."""
        self._why, self._code = why, code
        self._cond = threading.Condition()
        self._at: float | None = time.monotonic() + seconds
        self._armed_s = seconds
        if sys.platform == 'win32':
            _own_windows()  # a child started from here on, by ANY spawner, dies with this process
        threading.Thread(target=self._watch, name='deadline', daemon=True).start()

    def rearm(self, seconds: float) -> None:
        """Move the deadline to *seconds* from now (a runner arms each job's own bound)."""
        with self._cond:
            self._at, self._armed_s = time.monotonic() + seconds, seconds
            self._cond.notify()

    def cancel(self) -> None:
        """Disarm: the process ends on its own terms."""
        with self._cond:
            self._at = None
            self._cond.notify()

    def _watch(self) -> None:
        with self._cond:
            while True:
                left = None if self._at is None else self._at - time.monotonic()
                if left is not None and left <= 0:
                    break
                self._cond.wait(left)
        self._expire()

    def _expire(self) -> None:
        from lab_commons import proc  # noqa: PLC0415 -- the process table is read only when a deadline fires

        me = os.getpid()
        mine = proc.process_tree(me) - {me}
        line = f'[deadline] {self._why}: ended itself at its {self._armed_s:g} s deadline'
        line += f', stopping {len(mine)} descendants\n'
        os.write(2, line.encode('utf-8', 'replace'))  # never through sys.stderr: a hung writer may hold its lock
        if sys.platform != 'win32':
            _kill_groups()
        for pid in mine:
            proc.kill_pid(pid)
        os._exit(self._code)  # the owner job's handle closes here: the kernel kills whatever is left in it


def deadline(seconds: float, why: str, *, code: int = 0) -> Deadline:
    """Arm a :class:`Deadline`: this process ends itself *seconds* from now, saying *why*, exiting with *code*."""
    return Deadline(seconds, why, code=code)


#: How the tree door is spelled, in its own refusal and in every remedy that names it.
USAGE: Final = 'python -m lab_commons.launch -- <command> [args...]'


def main(argv: list[str] | None = None) -> int:
    """``python -m lab_commons.launch -- <command>``: run *command* as a tree this process owns; its exit code.

    Every descendant -- a ``&``-forked grandchild included -- ends with this process: at its exit, at ``SIGTERM``
    (POSIX) and at a hard kill (Windows, the owner job). 2 with the usage when no command is named.
    """
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ['--']:
        args = args[1:]
    if not args:
        os.write(2, f'usage: {USAGE} -- runs the command as a tree that ends with this process\n'.encode())
        return 2
    if sys.platform == 'win32':
        _own_windows(breakaway=False)  # an MSYS shell asks breakaway for every child: none may leave this line's tree
    try:
        return popen(args).wait()
    except OSError as cannot:
        os.write(2, f'[launch] cannot start {args[0]!r}: {cannot}\n'.encode())
        return 127
    except KeyboardInterrupt:
        return 130


if __name__ == '__main__':
    sys.exit(main())
