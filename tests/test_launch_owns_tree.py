"""THE PARENT OWNS THE TREE: a child started through the door dies with its parent, and a deadline ends a hang.

INCIDENT 2026-12-01: 236 of 742 processes on a workstation had a dead parent, up to 26 h old (hooks a harness
abandoned at its timeout, loops whose ``timeout`` wrapper alone was killed). Every test here plants REAL processes:
a parent script that starts a child through :mod:`lab_commons.launch` and a grandchild through a raw spawner, writes
their pids, then hangs. Only processes these tests start are ever killed.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from lab_commons import launch, proc

#: The planted parent: a door child (which starts a raw grandchild), then a hang on a stdin nobody closes.
_PARENT = """
import json, subprocess, sys, time
from lab_commons import launch
mode, out = sys.argv[1], sys.argv[2]
if mode == 'deadline':
    launch.deadline(1.5, 'planted hang')
grand = ("import subprocess, sys, time; "
         "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)']); time.sleep(300)")
kw = {'outlive': True} if mode == 'outlive' else {}
quiet = {'stdin': subprocess.DEVNULL, 'stdout': subprocess.DEVNULL, 'stderr': subprocess.DEVNULL}
child = launch.popen([sys.executable, '-c', grand], **quiet, **kw)
deadline = time.monotonic() + 60
while time.monotonic() < deadline:
    from lab_commons import proc
    tree = proc.process_tree(child.pid)
    if len(tree) >= 2:
        break
    time.sleep(0.1)
open(out, 'w', encoding='utf-8').write(json.dumps(sorted(tree)))
sys.stdin.read()
"""

_SETTLE_S = 30.0


def _read(path: Path) -> str:
    return path.read_text(encoding='utf-8').strip() if path.is_file() else ''


def _plant(tmp_path: Path, mode: str) -> tuple[subprocess.Popen[str], list[int]]:
    script, out = tmp_path / 'parent.py', tmp_path / 'tree.json'
    script.write_text(_PARENT, encoding='utf-8')
    parent = launch.popen(
        [sys.executable, str(script), mode, str(out)],
        stdin=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding='utf-8',
    )
    until = time.monotonic() + 60
    # The file exists before its text does: wait for the whole list, whose last character closes it.
    while not (said := _read(out)).endswith(']') and parent.poll() is None and time.monotonic() < until:
        time.sleep(0.1)
    said = said if said.endswith(']') else _read(out)  # written between the last look and the parent's end
    assert said.endswith(']'), f'the planted parent never reported its tree: {parent.poll()} {said!r}'
    tree = json.loads(said)
    assert len(tree) >= 2, f'the planted child and grandchild did not both start: {tree}'
    return parent, tree


def _alive_after(pids: list[int], settle_s: float = _SETTLE_S) -> list[int]:
    until = time.monotonic() + settle_s
    while (alive := [pid for pid in pids if proc.pid_alive(pid)]) and time.monotonic() < until:
        time.sleep(0.2)
    return alive


def _stop(parent: subprocess.Popen[str], survivors: list[int]) -> None:
    """Clean up ONLY the processes this test planted."""
    for pid in survivors:
        proc.kill_pid(pid)
    if parent.poll() is None:
        parent.kill()
    parent.communicate(timeout=60)


@pytest.mark.windows
def test_a_parent_killed_hard_takes_its_children_with_it(tmp_path: Path) -> None:
    """``TerminateProcess`` (a harness timeout) on the parent: the job closes and its child and grandchild die."""
    parent, tree = _plant(tmp_path, 'own')
    proc.kill_pid(parent.pid)
    survivors = _alive_after(tree)
    _stop(parent, survivors)
    assert survivors == [], f'children outlived a hard-killed parent: {survivors}'


def test_a_planted_hang_ends_itself_at_its_deadline_with_zero_descendants(tmp_path: Path) -> None:
    """The parent hangs on stdin; at 1.5 s it says why in one line, stops its tree and exits 0."""
    parent, tree = _plant(tmp_path, 'deadline')
    try:
        code = parent.wait(timeout=30)
    except subprocess.TimeoutExpired:
        code = None
    survivors = _alive_after(tree)
    _, err = parent.communicate(timeout=60) if code is not None else ('', '')
    _stop(parent, survivors)
    assert code == 0, 'the planted hang did not end itself at its deadline'
    assert '[deadline] planted hang: ended itself at its 1.5 s deadline' in err
    assert survivors == [], f'the deadline left descendants: {survivors}'


def test_an_outliving_child_survives_its_parent(tmp_path: Path) -> None:
    """``outlive=True`` is the one way out of the tree: a detached runner must survive the hook that started it."""
    parent, tree = _plant(tmp_path, 'outlive')
    proc.kill_pid(parent.pid)
    parent.wait(timeout=60)
    time.sleep(1.0)
    alive = [pid for pid in tree if proc.pid_alive(pid)]
    _stop(parent, alive)
    assert alive == tree, f'an outliving child died with its parent: {sorted(set(tree) - set(alive))}'


def test_a_deadline_can_be_rearmed_and_cancelled() -> None:
    watch = launch.deadline(3600, 'never fires here')
    watch.rearm(7200)
    watch.cancel()
