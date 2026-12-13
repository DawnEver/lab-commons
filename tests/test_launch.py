"""THE ONE PROCESS-LAUNCH DOOR: every child the kit starts opens no console window on Windows.

INCIDENT 2026-10-16: the serve Task runs ``pythonw`` (no console) every five minutes, and a console child
a console-less parent starts allocates a console of its OWN -- a window on the user's desktop. The host
refresh's git and uv calls were started that way. :func:`lab_commons.launch.run` and
:func:`lab_commons.launch.popen` are the only spawners; a console-less parent adds ``CREATE_NO_WINDOW``.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from lab_commons import launch

#: The real ``CREATE_NO_WINDOW`` and ``BELOW_NORMAL_PRIORITY_CLASS`` values, readable on every platform.
_NO_WINDOW, _BELOW = 0x08000000, 0x00004000


def _seen_flags(monkeypatch: pytest.MonkeyPatch, call: str, *, console: bool, **kwargs: object) -> object:
    seen: dict[str, object] = {}

    def spy(*_args: object, **kw: object) -> None:
        seen.update(kw)

    # The flag is the Windows branch of the door (e4cdbc63): read it on every platform, with the job ownership --
    # a Windows-only ctypes call -- stubbed.
    monkeypatch.setattr(sys, 'platform', 'win32')
    monkeypatch.setattr(launch, '_own_windows', lambda **_kw: None)
    monkeypatch.setattr(launch, 'console_attached', lambda: console)
    if call == 'run':
        monkeypatch.setattr(subprocess, 'run', spy)
        launch.run(['x'], **kwargs)
    else:
        monkeypatch.setattr(subprocess, 'Popen', spy)
        launch.popen(['x'], **kwargs)
    return seen.get('creationflags')


@pytest.mark.parametrize('call', ['run', 'popen'])
def test_a_console_less_parent_adds_no_window_keeping_the_callers_flags(
    monkeypatch: pytest.MonkeyPatch, call: str
) -> None:
    """Console-less (the serve's ``pythonw``): the flag, OR'd into the caller's; under a console: untouched."""
    no_window, below = _NO_WINDOW, _BELOW
    assert _seen_flags(monkeypatch, call, console=False) == no_window
    assert _seen_flags(monkeypatch, call, console=False, creationflags=below) == below | no_window
    assert _seen_flags(monkeypatch, call, console=True) is None
    assert _seen_flags(monkeypatch, call, console=True, creationflags=below) == below


def test_this_process_reads_its_console() -> None:
    assert launch.console_attached() in {True, False}


#: A console child reporting whether it has a console WINDOW, then starting a PLAIN grandchild that reports the same.
_REPORTER = """
import ctypes, json, subprocess, sys
mine = bool(ctypes.windll.kernel32.GetConsoleWindow())
probe = 'import ctypes; print(bool(ctypes.windll.kernel32.GetConsoleWindow()))'
grand = subprocess.run([sys.executable, '-c', probe], capture_output=True, text=True, encoding='utf-8',
                       check=True, timeout=60)
print(json.dumps({'child': mine, 'grandchild': grand.stdout.strip() == 'True'}))
"""

#: The windowless parent: ``pythonw`` has no console, and starts the reporter through the door.
_PARENT = """
import subprocess, sys
from lab_commons import launch
done = launch.run([sys.argv[1], sys.argv[2]], capture_output=True, text=True, encoding='utf-8',
                stdin=subprocess.DEVNULL, timeout=60, check=True)
open(sys.argv[3], 'w', encoding='utf-8').write(done.stdout)
"""


@pytest.mark.windows  # a console window exists only on Windows: its part is produced by a Windows host
def test_a_windowless_parents_child_and_its_plain_grandchild_have_no_window(tmp_path: Path) -> None:
    """MEASURED: a windowless parent's child and that child's plain grandchild both have no window.

    CREATE_NO_WINDOW gives the child a console with no window, and a grandchild started WITHOUT
    the flag (a pytest-xdist worker, git under uv) inherits that console -- so it has none either.
    """
    pythonw = Path(sys.executable).with_name('pythonw.exe')
    reporter, parent, out = tmp_path / 'reporter.py', tmp_path / 'parent.py', tmp_path / 'out.json'
    reporter.write_text(_REPORTER, encoding='utf-8')
    parent.write_text(_PARENT, encoding='utf-8')
    launch.run([str(pythonw), str(parent), sys.executable, str(reporter), str(out)], check=True, timeout=120)
    assert json.loads(out.read_text(encoding='utf-8')) == {'child': False, 'grandchild': False}


def _fluent_parent() -> dict[str, str]:
    return {'SLURM_JOB_ID': '7', 'SLURM_NTASKS': '4', 'SLURMD_NODENAME': 'n1', 'PATH': '/bin', 'TEMP': 'parent-temp'}


def test_child_env_removes_prefixes_and_names_overlays_values_and_copies() -> None:
    """dev-lab-wide #2399: the Ada Fluent child -- every ``SLURM_*`` gone, the bootstrap forced, the rest inherited."""
    parent = _fluent_parent()
    child = launch.child_env(
        parent, env_set={'I_MPI_HYDRA_BOOTSTRAP': 'fork', 'TEMP': 'job-temp'}, env_unset_prefixes=('SLURM_',),
        env_unset=('PATH',),
    )  # fmt: skip
    assert child == {'SLURMD_NODENAME': 'n1', 'TEMP': 'job-temp', 'I_MPI_HYDRA_BOOTSTRAP': 'fork'}
    assert parent == _fluent_parent(), 'the base is never changed'


def test_child_env_refuses_an_empty_prefix_that_would_clear_everything() -> None:
    with pytest.raises(ValueError, match='env_unset_prefixes'):
        launch.child_env({'A': '1'}, env_unset_prefixes=('',))


@pytest.mark.parametrize('call', ['run', 'popen'])
def test_the_overlay_reaches_the_child_only(monkeypatch: pytest.MonkeyPatch, call: str) -> None:
    """A fake subprocess sees the composed env; this process's environment is unchanged; no overlay, no ``env``."""
    seen: dict[str, object] = {}
    monkeypatch.setattr(subprocess, 'run' if call == 'run' else 'Popen', lambda *_a, **kw: seen.update(kw))
    # The fake Popen returns no child, and a POSIX popen keeps its child in the owned groups, which the NEXT popen
    # sweeps: a list of this test's own, emptied before each later spawn, so the None never reaches a sweep.
    monkeypatch.setattr(launch, '_GROUPS', [])
    for name, value in _fluent_parent().items():
        monkeypatch.setenv(name, value)
    spawn = launch.run if call == 'run' else launch.popen
    spawn(['fluent'], env_set={'I_MPI_HYDRA_BOOTSTRAP': 'fork'}, env_unset_prefixes=('SLURM_',))
    env = seen['env']
    assert isinstance(env, dict)
    assert not any(k.startswith('SLURM_') for k in env)
    assert env['I_MPI_HYDRA_BOOTSTRAP'] == 'fork'
    assert env['SLURMD_NODENAME'] == 'n1'
    import os  # noqa: PLC0415 -- the test reads the parent environment to prove it unchanged

    assert os.environ['SLURM_JOB_ID'] == '7'
    assert 'I_MPI_HYDRA_BOOTSTRAP' not in os.environ or os.environ['I_MPI_HYDRA_BOOTSTRAP'] != 'fork'
    seen.clear()
    launch._GROUPS.clear()
    spawn(['x'], env={'SLURM_X': '1', 'K': 'v'}, env_unset_prefixes=('SLURM_',))
    assert seen['env'] == {'K': 'v'}, "a caller's own env is the base when given"
    seen.clear()
    launch._GROUPS.clear()
    spawn(['x'])
    assert 'env' not in seen, 'no overlay: the child inherits as before'


def test_a_bound_signal_between_spawn_and_registration_still_kills_the_new_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SIGTERM landing while ``popen`` starts its child -- before the child joins the owned groups -- kills it too.

    MEASURED (lab-commons CI 49079675188, Linux): the door killed at its bound left both forked grandchildren alive;
    a signal handled inside ``subprocess.Popen`` found no group to kill. The POSIX branch, read on every platform
    with the spawn, the group kill and the re-raise stubbed.
    """
    import signal  # noqa: PLC0415 -- only this test names the signal

    killed: list[int] = []
    reraised: list[int] = []
    monkeypatch.setattr(launch, '_GROUPS', [])
    monkeypatch.setattr(launch, '_prepared', lambda *_a, **_kw: True)
    monkeypatch.setattr(launch.os, 'killpg', lambda pgid, _sig: killed.append(pgid), raising=False)
    monkeypatch.setattr(launch.os, 'kill', lambda _pid, sig: reraised.append(sig))
    monkeypatch.setattr(launch.signal, 'signal', lambda *_a: None)
    monkeypatch.setattr(launch.signal, 'SIGKILL', 9, raising=False)  # absent on Windows

    class Child:
        pid = 4242

        def __init__(self, *_a: object, **_kw: object) -> None:
            launch._on_signal(signal.SIGTERM, None)  # the bound lands mid-spawn: the child exists, unregistered

        def poll(self) -> None:
            return None

    monkeypatch.setattr(subprocess, 'Popen', Child)
    launch.popen(['x'])
    assert killed == [4242], 'the group started as the bound landed outlived the door'
    assert reraised == [signal.SIGTERM], 'the door still ends by the signal it was sent'
