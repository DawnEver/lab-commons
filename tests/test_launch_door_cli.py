"""``python -m lab_commons.launch -- <command>``: the door a bounded shell line runs through (dev-lab #1222).

``timeout`` kills only its child. A line run through this door is a tree the door owns: when the door is killed at
its bound, or its command ends, every descendant goes with it -- forked grandchildren included. Real processes.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from lab_commons.proc import pid_alive

#: The pid line is ONE write: ``verify`` runs with ``PYTHONUNBUFFERED=1``, under which ``print`` writes the number and
#: the newline apart, and two sleepers sharing a pipe interleaved them (CI 48905303066: a bare newline; 48944847604,
#: 49107059040: two pids fused into one that names no process).
_SLEEPER = 'import os, time; os.write(1, b"%d\\n" % os.getpid()); time.sleep(120)'
_TWO = (
    'import subprocess, sys, time\n'
    f'kids = [subprocess.Popen([sys.executable, "-c", {_SLEEPER!r}]) for _ in range(2)]\n'
    'time.sleep(120)\n'
)


def _door(*command: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, '-m', 'lab_commons.launch', '--', *command], stdout=subprocess.PIPE, text=True
    )


def _pids(stream: object, count: int) -> list[int]:
    """The first *count* pids the sleepers print, one whole line each."""
    return [int(stream.readline()) for _ in range(count)]  # type: ignore[attr-defined]


def _gone(pids: list[int], seconds: float = 30) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end and any(pid_alive(pid) for pid in pids):
        time.sleep(0.1)
    return not any(pid_alive(pid) for pid in pids)


def _cleanup(pids: list[int]) -> None:
    for pid in pids:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGTERM)


def test_the_door_killed_at_its_bound_takes_the_forked_grandchildren() -> None:
    door = _door(sys.executable, '-c', _TWO)
    assert door.stdout is not None
    kids = _pids(door.stdout, 2)
    try:
        assert all(pid_alive(kid) for kid in kids)
        if sys.platform == 'win32':
            door.kill()  # TerminateProcess: what msys timeout does to a native process
        else:
            door.send_signal(signal.SIGTERM)  # what timeout sends
        door.wait(timeout=30)
        assert _gone(kids), 'a grandchild outlived the door'
    finally:
        _cleanup(kids)


def test_a_grandchild_left_behind_when_the_command_ends_goes_with_the_door() -> None:
    leave = (
        f'import subprocess, sys, time\nkid = subprocess.Popen([sys.executable, "-c", {_SLEEPER!r}])\ntime.sleep(2)\n'
    )
    door = _door(sys.executable, '-c', leave)
    out, _ = door.communicate(timeout=60)
    kids = [int(out.split()[0])]
    try:
        assert door.returncode == 0
        assert _gone(kids), 'the left-behind grandchild outlived its line'
    finally:
        _cleanup(kids)


def test_the_door_answers_its_command_s_exit_code_and_a_missing_command_is_named() -> None:
    code = [sys.executable, '-m', 'lab_commons.launch', '--', sys.executable, '-c', 'raise SystemExit(7)']
    assert subprocess.run(code, check=False, timeout=60).returncode == 7
    bare = subprocess.run(
        [sys.executable, '-m', 'lab_commons.launch'], capture_output=True, text=True, check=False, timeout=60
    )
    assert bare.returncode == 2
    assert 'python -m lab_commons.launch -- <command>' in bare.stderr


_BASH = shutil.which('bash')


def _msys_timeout() -> str | None:
    r"""The MSYS ``timeout`` of the bash on PATH: the one whose defect the repro plants (5e9212af, measured there).

    Only on Windows: GNU ``timeout`` on POSIX signals its whole process group, so the forked runs die with the line
    and the defect does not exist there; and ``System32\timeout.exe`` (first on a hosted runner's PATH) is a pause,
    not a bound. Looked for beside bash (``usr/bin``) and in Git's ``usr/bin`` when bash is Git's ``bin`` shim.
    """
    if sys.platform != 'win32' or _BASH is None:
        return None
    home = Path(_BASH).parent
    return next((str(p) for d in (home, home.parent / 'usr' / 'bin') if (p := d / 'timeout.exe').is_file()), None)


_TIMEOUT = _msys_timeout()


_MSYS_ONLY = pytest.mark.skipif(
    not (_BASH and _TIMEOUT), reason='the repro is MSYS timeout + bash (Windows); GNU timeout ends its process group'
)


def _line() -> str:
    exe = sys.executable.replace(chr(92), '/')
    return f"'{exe}' -c '{_SLEEPER}' & '{exe}' -c '{_SLEEPER}' & wait"


def _msys_runtime() -> str:
    """The MSYS runtime release (``uname -r``) of the bash on PATH: the fact the plain repro depends on."""
    assert _BASH is not None
    return subprocess.run(
        [_BASH, '-c', 'uname -r'], capture_output=True, text=True, check=False, timeout=60
    ).stdout.strip()


@pytest.mark.windows  # MSYS timeout + bash only: GNU timeout ends its process group
@_MSYS_ONLY
def test_the_repro_plain_timeout_leaves_orphans() -> None:
    """``timeout 3 bash -c 'x & x & wait'``: both forked runs outlive the bound.

    The defect is the MSYS runtime's, and a newer runtime fixed it: Git 2.56.1's (the hosted runner's, CI 49338113773)
    ends the native descendants with the line, 3.5.7 (Git 2.49) leaves them. Where it no longer reproduces the test
    is an xfail naming that runtime, never a pass; the door's own guarantee is measured apart, on every runtime.
    """
    assert _TIMEOUT is not None
    assert _BASH is not None
    plain = subprocess.Popen([_TIMEOUT, '3', _BASH, '-c', _line()], stdout=subprocess.PIPE, text=True)
    assert plain.stdout is not None
    left = _pids(plain.stdout, 2)
    try:
        plain.wait(timeout=60)
        # a runtime that ends them ends one after the other: read once both agree, or after 10 s
        deadline = time.monotonic() + 10
        while len(set(alive := [pid_alive(kid) for kid in left])) > 1 and time.monotonic() < deadline:
            time.sleep(0.1)
    finally:
        _cleanup(left)
    if not any(alive):
        pytest.xfail(f'MSYS runtime {_msys_runtime()}: its timeout ends the forked runs, the defect is fixed upstream')
    assert all(alive), f'one forked run of two outlived the bound ({alive}): a partial defect, read it'


@pytest.mark.windows  # MSYS timeout + bash only: GNU timeout ends its process group
@_MSYS_ONLY
def test_a_bounded_shell_line_through_the_door_leaves_no_orphans() -> None:
    """``timeout 3 python -m lab_commons.launch -- bash -c 'x & x & wait'``: neither forked run outlives the bound."""
    assert _TIMEOUT is not None
    assert _BASH is not None
    door = subprocess.Popen(
        [_TIMEOUT, '3', sys.executable, '-m', 'lab_commons.launch', '--', _BASH, '-c', _line()],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert door.stdout is not None
    kids = _pids(door.stdout, 2)
    try:
        door.wait(timeout=60)
        assert _gone(kids), 'a forked run outlived the bounded line'
    finally:
        _cleanup(kids)
