"""The cluster's native is stamped once per native key and gated in every sha's tree (user ruling D196 A).

The generated shell is REALLY run with fake doors: ``build`` counts its runs, ``stamp`` writes the tree's
identity (``$TREE``) into the native, ``check`` compares it with the identity of the tree it runs in. No cluster.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Final

import pytest

from lab_commons.hpc.builds import Builds
from lab_commons.hpc.shell import BUILD_FAILED, native_lines

_BASH: Final = shutil.which('bash')
pytestmark = pytest.mark.skipif(_BASH is None, reason='the generated script is bash')

BUILD: Final = 'mkdir -p "$LAB_CI_NATIVE"; echo x >> "$LAB_ROOT/builds"'
STAMP: Final = 'echo "$TREE" > "$LAB_CI_NATIVE/STAMP"'
CHECK: Final = '[ "$(cat "$LAB_CI_NATIVE/STAMP")" = "$TREE" ] || { echo "stamp is not $TREE"; exit 1; }'


def _builds(key: str = 'n1', stamp: str = STAMP) -> Builds:
    return Builds(native_inputs=('rust',), native_build=BUILD, native_key=key, native_stamp=stamp, native_check=CHECK)


def _run(root: Path, tree: str, builds: Builds) -> str:
    """Run :func:`native_lines` in a fresh sha tree whose native inputs have identity *tree*; its stdout."""
    (here := root / 'runs' / tree).mkdir(parents=True, exist_ok=True)
    preamble = ['flock() { :; }', 'export -f flock', f'export LAB_ROOT={root.as_posix()} E=env TREE={tree}']
    script = '\n'.join([*preamble, *native_lines(builds, '.lab-ci/native-check.log'), 'echo ran'])
    return subprocess.run(
        [str(_BASH), '-eo', 'pipefail', '-c', script], cwd=here, capture_output=True, text=True, check=True
    ).stdout


def _builds_run(root: Path) -> int:
    return len((root / 'builds').read_text().splitlines())


def test_a_native_is_built_and_stamped_once_per_key_and_reused_by_a_tree_of_the_same_inputs(tmp_path: Path) -> None:
    assert _run(tmp_path, 't1', _builds()).strip() == 'ran'
    assert (tmp_path / 'native' / 'n1' / 'STAMP').read_text().strip() == 't1', 'the build is stamped'
    assert _run(tmp_path, 't1', _builds()).strip() == 'ran'
    assert _builds_run(tmp_path) == 1, 'an unchanged native key builds nothing'


def test_a_part_never_runs_on_another_trees_native(tmp_path: Path) -> None:
    _run(tmp_path, 't1', _builds())
    out = _run(tmp_path, 't2', _builds())
    assert BUILD_FAILED in out, 'a native stamped for other inputs stops the run'
    assert 'ran' not in out.splitlines()
    assert 'stamped for other inputs than this tree' in out, 'the refusal names its cause'
    assert 'Door:' in out, 'and its door'
    assert 'stamp is not t2' in out, "the check's own output is shown"


def test_an_unstamped_native_is_refused(tmp_path: Path) -> None:
    _run(tmp_path, 't1', _builds())
    (tmp_path / 'native' / 'n1' / 'STAMP').unlink()
    out = _run(tmp_path, 't1', _builds())
    assert BUILD_FAILED in out
    assert 'ran' not in out.splitlines()


def test_a_failed_stamp_leaves_the_key_unbuilt(tmp_path: Path) -> None:
    out = _run(tmp_path, 't1', _builds(stamp='exit 3'))
    assert BUILD_FAILED in out
    assert not (tmp_path / 'native' / 'n1' / '.lab-ci-installed').exists(), 'the next run rebuilds and stamps'
    assert _run(tmp_path, 't1', _builds()).strip() == 'ran', 'PLANTED CONTROL: a working stamp then passes'


def test_without_declared_doors_no_gate_is_emitted() -> None:
    plain = Builds(native_inputs=('rust',), native_build='make', native_key='n1')
    assert not any('native-check' in line for line in native_lines(plain, '.lab-ci/native-check.log'))
