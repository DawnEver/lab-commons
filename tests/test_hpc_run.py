"""``lab_commons.hpc`` remote run: streamed test cells, retried kills and measured plans.

Every number in a docstring here was measured on a real cluster for one downstream run
(2026-10-09): 26233 passed, 13751 lost, 8786 missing. The item runner is exercised by
REALLY running pytest on ids built to be awkward, because the defect behind ``missing`` was a mismatch
between the id pytest collects and the id it reports -- a fake cannot reproduce that.
"""

from __future__ import annotations

import gzip
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, ClassVar, Final

import pytest

from lab_commons.compute import learned
from lab_commons.compute.measured import MEASURED_GROWTH, OOM_GROWTH, Measured, memory_band
from lab_commons.config import CONFIG_ENV
from lab_commons.envkey import env_key
from lab_commons.hpc import __main__ as cli
from lab_commons.hpc import artifact, pytest_item, shell, watch
from lab_commons.hpc import cluster as cluster_module
from lab_commons.hpc import records as record_module
from lab_commons.hpc import run as run_module
from lab_commons.hpc.builds import Builds, ItemWall, PrepAsk, cargo_target
from lab_commons.hpc.cluster import SUBMIT_LIMIT, Unreachable
from lab_commons.hpc.config import Config, Cost, Limits, Policy
from lab_commons.hpc.gather import gather_run, grown_after, oom_bounded
from lab_commons.hpc.grants import Grant, Machine, Session
from lab_commons.hpc.needsets import BASE, Vocabulary
from lab_commons.hpc.phases import describe, phases
from lab_commons.hpc.plan import Plan, live_throttle, make_plan
from lab_commons.hpc.progress import Progress, held_by_a_limit, parse_queue, where
from lab_commons.hpc.pytest_item import canonical, item_argv, read_stream
from lab_commons.hpc.records import (
    STATE_KEYS,
    files_made,
    fold,
    held_cells,
    read_record,
    read_streams,
    record_name,
    run_shas,
    split_streams,
    stream_sources,
    write_record,
)
from lab_commons.hpc.run import OOM_ROUNDS, RETRIES, NoRoom, bounds_of, load_state, set_aside, submit_run
from lab_commons.hpc.shards import balance
from lab_commons.hpc.shell import (
    BUILD_FAILED,
    FULL,
    INCREMENTAL,
    PREP_LOG,
    ROOT,
    TIME,
    UV_CACHE_LOCK_FD,
    RunSpec,
    build_script,
    cache_dir,
    collect_command,
    fetch_script,
    needs_script,
    parse_ids,
    parse_times,
)
from lab_commons.hpc.slurm import parse_snapshot
from lab_commons.hpc.testcells import TestCell
from lab_commons.hpc.watch import PENDING

FIXTURE = (Path(__file__).parent / '_hpc_fixtures' / 'cluster-2026-10-08.txt').read_text(encoding='utf-8')
IDLE = FIXTURE.split('@@@ running')[0] + '@@@ running\n'
GRANT = Grant(user='me', hosts=('login.example',), slurm_account='acct-free', partitions=('shortq', 'defq'))
SHA = 'a' * 40
SOURCE = Path(__file__).parents[1] / 'src' / 'lab_commons' / 'hpc' / 'pytest_item.py'


def test_the_item_runner_is_standalone() -> None:
    """It is shipped as text and imported beside an arbitrary lab_commons -- it must import none."""
    source = SOURCE.read_text(encoding='utf-8')
    assert 'lab_commons' not in ''.join(line for line in source.splitlines() if line.startswith(('import', 'from')))


# -- the stream ------------------------------------------------------------------------------------------


def _words(cells: dict[str, dict[str, object]]) -> dict[str, str]:
    """Each id's test cell as its word (``ok``, ``rejected/expected-rejected``, ...)."""
    return {node: TestCell.from_plain(plain).word() for node, plain in cells.items()}


def _whys(cells: dict[str, dict[str, object]]) -> dict[str, str]:
    """Each id's reason text, where its cell carries one."""
    return {node: one.why for node, one in ((n, TestCell.from_plain(p)) for n, p in cells.items()) if one.why}


def test_the_xdist_group_suffix_is_stripped_only_back_to_a_collected_id() -> None:
    """``--dist loadgroup`` turned ``t`` into ``t@group_0``; 8786 ran tests read as missing."""
    expected = {'tests/a.py::t[x@y]', 'tests/a.py::u'}
    assert canonical('tests/a.py::u@group_0', expected) == 'tests/a.py::u'
    assert canonical('tests/a.py::t[x@y]', expected) == 'tests/a.py::t[x@y]', 'an @ inside the id is the id'
    assert canonical('tests/a.py::v@g', expected) == 'tests/a.py::v@g', 'nothing collected: left alone'


def test_an_unclosed_stream_is_unfinished_and_keeps_what_it_finished() -> None:
    text = (
        '{"id": "t.py::a", "status": "ok", "s": 1.5}\n'
        '{"id": "t.py::b", "status": "ok", "s": 0.5}\n'
        '{"id": "t.py::b", "status": "error", "reason": {"kind": "teardown", "text": "x"}, "s": 0.25}\n'
        '{"id": "t.py::c", "stat'
    )
    folded = read_stream(text, ['t.py::a', 't.py::b', 't.py::c'])
    assert folded['done'] is None
    assert _words(folded['cells']) == {'t.py::a': 'ok', 't.py::b': 'error'}, 'the worse phase is the test'
    assert folded['seconds'] == {'t.py::a': 1.5, 't.py::b': 0.75}


def test_a_retired_stream_line_of_a_round_in_flight_is_upgraded_on_read() -> None:
    """OLD-SHAPE-READER: a round submitted before the change streams the retired words; fold reads them."""
    items = [{'ids': ['t.py::a', 't.py::b']}]
    streams = {
        0: '{"id": "t.py::a", "outcome": "passed", "s": 1}\n'
        '{"id": "t.py::b", "outcome": "failed", "why": "AssertionError", "s": 1}\n'
        '{"done": 0, "wall": 3.0, "peak_mb": null}\n'
    }
    cells: dict[str, dict[str, object]] = {}
    fold(items, streams, cells, Measured.of({}), shards=[(0, 1)], walls=[60.0])
    assert _words(cells) == {'t.py::a': 'ok', 't.py::b': 'rejected'}
    assert _whys(cells) == {'t.py::b': 'AssertionError'}


def test_streams_are_read_back_per_item_in_one_command() -> None:
    calls = []

    def run(command: str, stdin: str | None) -> str:
        calls.append((command, stdin))
        return '{"item": 0, "a": 1}\n{"item": 12, "b": 2}\n{"item": 12, "c": 3}\n'

    assert read_streams(run, '"$LAB_ROOT"/x.jsonl', '"$LAB_ROOT"/y') == {
        0: '{"item": 0, "a": 1}',
        12: '{"item": 12, "b": 2}\n{"item": 12, "c": 3}',
    }
    assert len(calls) == 1


def test_a_restarted_item_keeps_only_its_last_attempt_and_a_kept_file_only_its_round() -> None:
    text = (
        '{"round": "r0"}\n{"item": 0, "begin": 1}\n{"item": 0, "a": 1}\n{"item": 1, "begin": 1}\n'
        '{"item": 0, "begin": 1}\n{"item": 0, "b": 2}\n{"item": 1, "c": 3}\n{"item": 0, "torn'
    )
    assert split_streams(text, 'r0') == {0: '{"item": 0, "b": 2}', 1: '{"item": 1, "c": 3}'}
    assert split_streams(text, 'r1') == {}, 'PLANTED CONTROL: a kept file of another round is no stream of this one'


def bash_executable() -> str:
    """Bash: ``PATH`` first, then the one Git for Windows ships beside its ``git``."""
    if found := shutil.which('bash'):
        return found
    git = shutil.which('git')
    beside = Path(git).resolve().parent.parent / 'bin' / 'bash.exe' if git else None
    assert beside is not None, 'no bash on PATH and no git to find one beside'
    assert beside.is_file(), f'no bash on PATH and none at {beside}'
    return str(beside)


def _bash_runner() -> Callable[[str, str | None], str]:
    bash = bash_executable()  # PATH first, then git's own: a forge producer's PATH carries no bash

    def run(command: str, _stdin: str | None) -> str:
        done = subprocess.run([bash, '-c', command], capture_output=True, text=True, encoding='utf-8', check=True)
        return done.stdout

    return run


def test_a_round_streams_into_one_file_and_a_live_many_file_round_reads_through_the_upgrade(tmp_path: Path) -> None:
    """A round in flight across the change left ``.lab-ci/<tag>/<i>.jsonl``; the upgraded writer appends the rest."""
    live, kept = (d.replace('"$LAB_ROOT"', tmp_path.as_posix()) for d in stream_sources('s1', 'r0'))
    run = _bash_runner()
    assert live.endswith('/.lab-ci/r0.jsonl'), 'ONE file per round, beside the old directory'
    assert kept.endswith('/runs/s1/streams.jsonl'), 'ONE kept file per run'
    old = Path(live).with_suffix('')
    old.mkdir(parents=True)
    (old / '0.jsonl').write_text('{"a": 1}', encoding='utf-8')  # no final newline
    Path(live).write_text('{"item": 1, "begin": 1}\n{"item": 1, "b": 2}\n', encoding='utf-8')
    assert read_streams(run, live, kept) == {0: '{"item": 0, "a": 1}', 1: '{"item": 1, "b": 2}'}
    (old / '0.jsonl').unlink()
    old.rmdir()
    assert read_streams(run, live, kept) == {1: '{"item": 1, "b": 2}'}, 'PLANTED CONTROL: the live file alone'


def test_streams_are_read_where_retention_kept_them_once_the_tree_is_gone(tmp_path: Path) -> None:
    """A superseded run's tree is garbage; its round's streams were kept in ONE file beside its state."""
    live, kept = (d.replace('"$LAB_ROOT"', tmp_path.as_posix()) for d in stream_sources('s1', 'r0'))
    run = _bash_runner()
    old_kept = Path(kept).with_suffix('') / 'r0.txt'  # the shape retention kept before one file per run
    old_kept.parent.mkdir(parents=True)
    old_kept.write_text('@@@ 0.jsonl\n{"a": 1}\n', encoding='utf-8')
    assert read_streams(run, live, kept) == {0: '{"item": 0, "a": 1}'}, 'a kept many-file run reads upgraded'
    Path(kept).write_text('{"round": "r0"}\n{"item": 0, "c": 3}\n', encoding='utf-8')
    assert read_streams(run, live, kept) == {0: '{"item": 0, "c": 3}'}, 'the one kept file wins over the old'
    Path(live).parent.mkdir(parents=True)
    Path(live).write_text('{"item": 0, "b": 2}\n', encoding='utf-8')
    assert read_streams(run, live, kept) == {0: '{"item": 0, "b": 2}'}, 'PLANTED CONTROL: the tree wins'


# -- the item runner, for real ---------------------------------------------------------------------------

_TRICKY = """
import os
import pytest

@pytest.mark.parametrize('v', ['a[b]', 'x::y', 'p/q', 'ünï', '-neg', 'a-b', 'sp ace', 'at@sign'])
def test_param(v):
    assert v

@pytest.mark.grouped
@pytest.mark.parametrize('n', [1, -1])
def test_grouped(n):
    assert n > 0

class TestKind:
    @pytest.mark.xfail(reason='known')
    def test_xfail(self):
        raise AssertionError

    @pytest.mark.not_applicable
    def test_skip(self):
        pytest.skip('not here')

@pytest.fixture
def broken():
    raise RuntimeError('setup')

def test_setup_error(broken):
    pass
"""

#: What xdist's ``--dist loadgroup`` does to a grouped test's id inside a worker.
_LOADGROUP = """
def pytest_collection_modifyitems(items):
    for item in items:
        if item.get_closest_marker('grouped'):
            item._nodeid = item.nodeid + '@group_0'
"""


def _item_runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The runner as the cluster has it: ``lab_ci_pytest_item.py`` on PYTHONPATH, imported by that name."""
    shipped = tmp_path / 'bin' / 'lab_ci_pytest_item.py'
    shipped.parent.mkdir()
    shipped.write_text(SOURCE.read_text(encoding='utf-8'), encoding='utf-8')
    monkeypatch.setenv('PYTHONPATH', str(shipped.parent))
    monkeypatch.chdir(tmp_path)
    spec = importlib.util.spec_from_file_location('lab_ci_pytest_item', shipped)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _tree(tmp_path: Path, body: str) -> list[str]:
    (tmp_path / 'pytest.ini').write_text('[pytest]\nmarkers =\n    grouped: x\n', encoding='utf-8')
    (tmp_path / 'conftest.py').write_text(_LOADGROUP, encoding='utf-8')
    test = tmp_path / 'tests' / 'sub dir' / 'test_tricky.py'
    test.parent.mkdir(parents=True)
    test.write_text(body, encoding='utf-8')
    collected = subprocess.run(
        [sys.executable, '-m', 'pytest', '--collect-only', '-q', '-p', 'no:cacheprovider'],
        capture_output=True,
        text=True,
        encoding='utf-8',
        check=False,
        cwd=tmp_path,
    )
    return parse_ids(collected.stdout)


def test_every_awkward_id_that_ran_is_reported_under_its_collected_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Brackets, '::', '/', unicode, a leading '-', a space and an '@' in params, and a loadgroup suffix."""
    runner = _item_runner(tmp_path, monkeypatch)
    ids = _tree(tmp_path, _TRICKY)
    assert len(ids) == 13
    result = runner.run({'ids': ids, 'stream': '.lab-ci/t.jsonl', 'item': 0})
    words, whys = _words(result['cells']), _whys(result['cells'])
    assert set(words) == set(ids), result['tail']
    grouped = sorted(n for n in ids if 'test_grouped' in n)
    assert [words[n] for n in grouped] == ['rejected', 'ok']
    assert words[next(n for n in ids if n.endswith('test_xfail'))] == 'rejected/expected-rejected'
    assert words[next(n for n in ids if n.endswith('test_skip'))] == 'not_applicable'
    assert whys[next(n for n in ids if n.endswith('test_skip'))] == 'not here', 'a skip keeps its reason'
    assert whys[next(n for n in ids if n.endswith('test_xfail'))] == 'known', 'an xfail keeps its reason'
    assert words[next(n for n in ids if n.endswith('test_setup_error'))] == 'error'
    assert sum(o == 'ok' for o in words.values()) == 9
    assert result['done']['done'] == 1
    assert result['done']['wall'] > 0


def test_a_pytest_that_dies_mid_item_names_the_test_it_was_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _item_runner(tmp_path, monkeypatch)
    body = 'import os\n\ndef test_a():\n    pass\n\ndef test_b():\n    os._exit(3)\n\ndef test_c():\n    pass\n'
    ids = _tree(tmp_path, body)
    result = runner.run({'ids': ids, 'stream': '.lab-ci/t.jsonl', 'item': 0})
    assert _words(result['cells']) == {ids[0]: 'ok'}
    assert result['done']['done'] == 3
    assert result['started'] == ids[1], 'the plugin streams a START line, so the in-flight id is known'


def test_a_test_that_hangs_past_its_wall_is_killed_named_and_the_item_runs_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hang pytest-timeout is not asked to catch: the runner kills the tree, records a timeout, runs the rest.

    Sized for load: a 4 s wall still sits far under the 600 s child and the 60 s bound (under 2 s a busy box charged
    the empty tests too, 2026-12-22).
    """
    runner = _item_runner(tmp_path, monkeypatch)
    body = (
        'import subprocess, sys, time\n\n'
        'def test_a():\n    pass\n\n'
        'def test_hang():\n'
        '    subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])\n'
        '    while True:\n        time.sleep(1)\n\n'
        'def test_c():\n    pass\n'
    )
    ids = _tree(tmp_path, body)
    began = time.monotonic()
    result = runner.run({'ids': ids, 'stream': '.lab-ci/t.jsonl', 'item': 0, 'walls': dict.fromkeys(ids, 4)})
    assert time.monotonic() - began < 60, 'the hang ended within its wall, not at the scheduler limit'
    assert _words(result['cells']) == {ids[0]: 'ok', ids[1]: 'timeout', ids[2]: 'ok'}, result['tail']
    assert _whys(result['cells'])[ids[1]].startswith('timeout after 4s')
    assert ids[1] not in result['seconds'], 'the bound it hit is no measurement of the test'
    assert result['done'] is not None


def test_a_test_that_declares_a_longer_timeout_outlives_the_measured_wall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A test's own ``@pytest.mark.timeout`` is a declared duration: the outer wall never cuts it shorter.

    Sized for load: sleeping twice the 1 s wall is the whole claim (was four times).
    """
    runner = _item_runner(tmp_path, monkeypatch)
    body = 'import time\n\nimport pytest\n\n@pytest.mark.timeout(30)\ndef test_slow():\n    time.sleep(2)\n'
    ids = _tree(tmp_path, body)
    result = runner.run({'ids': ids, 'stream': '.lab-ci/t.jsonl', 'item': 0, 'walls': dict.fromkeys(ids, 1)})
    assert _words(result['cells']) == {ids[0]: 'ok'}, result['tail']


def test_a_launch_slower_than_the_wall_is_charged_to_no_test(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Imports and collection are the launch's time, never a test's (measured 2026-11-04: 4-7 s on a workstation).

    PLANTED: the module itself takes 6 s to import under a 4 s wall; the old watch killed the item at launch. Sized for
    load: under a 1 s wall a busy box charged the test itself (three runs of 2026-12-22).
    """
    runner = _item_runner(tmp_path, monkeypatch)
    ids = _tree(tmp_path, 'import time\n\ntime.sleep(6)\n\ndef test_quick():\n    pass\n')
    result = runner.run({'ids': ids, 'stream': '.lab-ci/t.jsonl', 'item': 0, 'walls': dict.fromkeys(ids, 4)})
    assert _words(result['cells']) == {ids[0]: 'ok'}, result['tail']


def test_a_test_spinning_inside_c_with_the_gil_held_is_killed_at_its_wall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A native loop that never yields to the interpreter is killed from outside (Ada 2026-10-24..26).

    pytest-timeout, declared here at 1 s, cannot fire: ``sum(range(...))`` is one C loop holding the GIL that never
    polls for signals. (Regex backtracking was the probe until CPython 3.14's ``re`` began to poll and so let it fire.)
    Sized for load: the claim needs only declared < wall, so 1 s under a 2 s wall (was 2 s under 4 s).
    """
    runner = _item_runner(tmp_path, monkeypatch)
    body = (
        'import pytest\n\n'
        '@pytest.mark.timeout(1)\n'
        'def test_spin():\n    sum(range(10**12))\n\n'
        'def test_after():\n    pass\n'
    )
    ids = _tree(tmp_path, body)
    began = time.monotonic()
    result = runner.run({'ids': ids, 'stream': '.lab-ci/t.jsonl', 'item': 0, 'walls': dict.fromkeys(ids, 2)})
    assert time.monotonic() - began < 60, 'killed from outside at its wall, not left to the scheduler limit'
    assert _words(result['cells']) == {ids[0]: 'timeout', ids[1]: 'ok'}, result['tail']
    assert _whys(result['cells'])[ids[0]].startswith('timeout after 2s')


def test_a_normal_item_under_a_wall_passes_untouched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = _item_runner(tmp_path, monkeypatch)
    ids = _tree(tmp_path, 'def test_a():\n    pass\n\ndef test_b():\n    pass\n')
    result = runner.run({'ids': ids, 'stream': '.lab-ci/t.jsonl', 'item': 0, 'walls': dict.fromkeys(ids, 30)})
    assert _words(result['cells']) == dict.fromkeys(ids, 'ok')
    assert result['done']['done'] == 0


def test_a_round_of_items_leaves_one_file_where_it_left_two_per_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``runs/*/streams`` measured 600-1000 files per sha (2026-10-17): a stream and an id list per item."""
    runner = _item_runner(tmp_path, monkeypatch)
    ids = _tree(tmp_path, 'def test_a():\n    pass\n\ndef test_b():\n    assert False\n')
    results = [runner.run({'ids': [node], 'stream': '.lab-ci/t.jsonl', 'item': i}) for i, node in enumerate(ids)]
    assert [_words(r['cells']) for r in results] == [{ids[0]: 'ok'}, {ids[1]: 'rejected'}], 'each item reads its own'
    made = [p for p in (tmp_path / '.lab-ci').rglob('*') if p.is_file()]
    assert made == [tmp_path / '.lab-ci' / 't.jsonl'], f'{len(ids)} items, one file: {made}'
    runner.run({'ids': [ids[0]], 'stream': '.lab-ci/t.jsonl', 'item': 0})
    text = (tmp_path / '.lab-ci' / 't.jsonl').read_text(encoding='utf-8')
    assert split_streams(text, 't')[0].count('"done"') == 1, 'a restarted item reads its last attempt only'
    legacy = runner.run({'ids': [ids[1]], 'stream': '.lab-ci/u/3.jsonl'})  # a manifest submitted before the change
    assert _words(legacy['cells']) == {ids[1]: 'rejected'}
    assert not (tmp_path / '.lab-ci' / 'u').exists(), 'PLANTED CONTROL: no writer of the many-file shape remains'
    assert set(split_streams((tmp_path / '.lab-ci' / 'u.jsonl').read_text(encoding='utf-8'), 'u')) == {3}


def test_a_clean_exit_mid_item_fails_the_in_flight_id_and_requeues_only_the_ids_after_it() -> None:
    items = [{'ids': ['t.py::a', 't.py::b', 't.py::c', 't.py::d']}]
    streams = {
        0: '{"start": "t.py::a"}\n{"id": "t.py::a", "status": "ok", "s": 0}\n'
        '{"start": "t.py::b"}\n{"done": 1, "wall": 2.0, "peak_mb": null}\n'
    }
    cells: dict[str, dict[str, object]] = {}
    pending, killed, _ = fold(items, streams, cells, Measured.of({}), shards=[(0, 1)], walls=[60.0])
    assert _words(cells) == {'t.py::a': 'ok', 't.py::b': 'error'}, (
        'nothing is unreported when the in-flight id is known'
    )
    assert 'exited 1' in _whys(cells)['t.py::b']
    assert sorted(node for part in pending for node in part) == ['t.py::c', 't.py::d']
    assert not killed


def test_the_scope_timeout_reaches_the_pytest_argv() -> None:
    files = ['tests/test_a.py']
    with_ceiling = item_argv({'ids': [], 'timeout_s': 3000}, files)
    assert with_ceiling[with_ceiling.index('--timeout') + 1] == '3000'
    assert with_ceiling[-1] == 'tests/test_a.py'
    assert '--timeout' not in item_argv({'ids': []}, files), 'undeclared: the repo default stands'


# -- the measured plan -----------------------------------------------------------------------------------


def test_shards_are_cut_by_measured_time_and_the_wall_is_the_slowest() -> None:
    """A flat 120 s per file planned 129-min shards that ran 1h25-2h07; 23 of 99 hit the limit."""
    seconds = [600.0] * 6 + [3000.0] + [60.0] * 20
    plan = make_plan(
        len(seconds),
        Cost(seconds=120),
        parse_snapshot(IDLE),
        cluster=GRANT.cluster(),
        policy=Policy(shard_minutes_min=20, shard_minutes_max=60, safety=1.5),
        limits=Limits(),
        seconds=seconds,
    )
    padded = [s * 1.5 for s in seconds]
    sums = [sum(padded[a:b]) for a, b in plan.shards]
    assert plan.minutes == max(1, -(-int(max(sums)) // 60))
    assert all(s <= 60 * 60 or b - a == 1 for s, (a, b) in zip(sums, plan.shards, strict=True))
    assert (6, 7) in plan.shards, 'the 75-min item sits alone rather than dragging neighbors over the window'


def test_measured_estimates_fall_back_only_for_files_never_measured() -> None:
    measured = Measured.of({'durations': {'a.py::x': 2.0, 'a.py::y': 4.0}, 'overheads': {'a.py': 10.0}})
    seconds, unmeasured = measured.estimate([['a.py::x', 'a.py::y', 'a.py::z'], ['b.py::t']], Cost(seconds=120))
    assert seconds == [10.0 + 2.0 + 4.0 + 3.0, 120.0]
    assert unmeasured == ['b.py']


def test_memory_is_the_worst_measured_peak_with_margin() -> None:
    """3 shards were OOM-killed at 6 GB; the completed ones peaked at 5.15 GB."""
    measured = Measured(peaks_mb={'a.py': 5274.0, 'b.py': 900.0})
    worst = measured.item_gb(['a.py::t', 'b.py::t'], Cost(mem_gb=6), Policy(safety=1.5))
    # floor: abs=0.0 -- the same float product on both sides, so only the relative 1e-12 rounding is allowed
    assert worst == pytest.approx(5274.0 * 1.5 / 1024, rel=1e-12, abs=0.0)
    assert measured.item_gb(['a.py::t', 'c.py::t'], Cost(mem_gb=9), Policy(safety=1.5)) == 9, 'unmeasured: cost'


def test_a_measured_peak_raises_the_memory_and_never_lowers_it_under_the_declared_cost() -> None:
    """Ada 2026-10-12: a 150 MB peak priced 225M, OOM; 429M, OOM; 598M passed -- 16 OOMs in a day.

    The peak is the pytest child's; the task's cgroup also holds the item runner, so the declared cost
    is the floor a measurement may only raise.
    """
    measured = Measured(peaks_mb={'a.py': 150.0})
    assert measured.item_gb(['a.py::t'], Cost(mem_gb=1), Policy(safety=1.5)) == 1
    assert measured.item_gb(['a.py::t'], Cost(mem_gb=0.1), Policy(safety=1.5)) == pytest.approx(
        150.0 * 1.5 / 1024, rel=1e-12, abs=0.0
    ), 'PLANTED CONTROL: over the floor the peak decides'


def test_a_peak_read_at_a_kill_is_its_ids_floor_grown_and_never_touches_its_files_peak() -> None:
    """Ada 2026-10-13: 24 children OOM-killed at 1 GB read peaks of ~1120 MB -- the limit, not the need.

    The read grown by ``MEASURED_GROWTH`` is the id's floor (run 4fb97faa904f: ungrown, it was re-asked at ~1.5x a
    run and killed again); the round's own growth then skips the id (``taught``), so it is applied once.
    """
    killed = {'cells': {}, 'seconds': {}, 'done': {'done': -9, 'wall': 30.0, 'peak_mb': 1120.0}}
    measured = Measured()
    measured.learn(['a.py::t'], killed)
    assert measured.id_peaks_mb == {'a.py::t': 1120.0 * MEASURED_GROWTH}
    assert measured.peaks_mb == {}, 'no process of the file measured it'
    assert measured.taught == {'a.py::t'}
    known = Measured(peaks_mb={'a.py': 3493.0})
    known.learn(['a.py::t'], killed)
    assert known.peaks_mb == {'a.py': 3493.0}, 'a kill at a lower limit says nothing new'
    finished = {'seconds': {'a.py::t': 1.0}, 'done': {'done': 0, 'wall': 30.0, 'peak_mb': 700.0}}
    later = Measured.of(known.record())  # the NEXT round's fold; within one round a file keeps its worst item
    later.learn(['a.py::t'], finished)
    assert later.peaks_mb == {'a.py': 700.0}, 'PLANTED CONTROL: a finished item is measured, a newer round wins'


def test_a_kill_read_under_its_limit_is_floored_at_the_limit_grown_so_its_retry_outgrows_the_kill() -> None:
    """Ada 2026-11-05, motronics PR #5570: seven 24S spiral ids, each alone, OOM-killed round after round.

    The read was the pytest child's ~435 MB -- the memory blown was a grandchild's -- so the floor learned was
    ~870 MB every round, under the limit that killed it: the retry asked what it was killed at, never reached the
    grant ceiling, and an OOM round is not counted against RETRIES, so the run never settled. A kill says the need
    exceeds the peak its limit allowed (3072 MB over the 1.5 safety); the floor is the larger of that and the read,
    grown, so the retry asks the limit x MEASURED_GROWTH (x OOM_GROWTH when nothing was read).
    PLANTED CONTROL: a read above it still decides.
    """
    killed = {'cells': {}, 'seconds': {}, 'done': {'done': -9, 'wall': 30.0, 'peak_mb': 435.0}}
    measured = Measured()
    measured.learn(['a.py::t'], killed, allowed_mb=2048.0)
    assert measured.id_peaks_mb == {'a.py::t': 2048.0 * MEASURED_GROWTH}
    unread = {'cells': {}, 'seconds': {}, 'done': {'done': -9, 'wall': 30.0}}
    measured = Measured()
    measured.learn(['a.py::t'], unread, allowed_mb=2048.0)
    assert measured.id_peaks_mb == {'a.py::t': 2048.0 * OOM_GROWTH}, 'a kill with no read still learns its limit'
    over = {'cells': {}, 'seconds': {}, 'done': {'done': -9, 'wall': 30.0, 'peak_mb': 4000.0}}
    measured = Measured()
    measured.learn(['a.py::t'], over, allowed_mb=2048.0)
    assert measured.id_peaks_mb == {'a.py::t': 4000.0 * MEASURED_GROWTH}


def test_a_killed_multi_file_item_teaches_no_file_a_peak() -> None:
    """A killed item of several files says nothing about any one of them -- only about the id it cut.

    Ada 2026-10-16: one 56-file item killed at its 120362 MB ask read 120219.2 MB; grown x2, 240438.4 MB
    was taught to all 56 files, and every later run of the part asked 352 GB a task.

    Which file held the memory is unknown, so none is priced by it; the retry bisects the item instead. The id
    in flight is no more known than its mates to hold it: no id is floored either (isolate before growing).
    PLANTED CONTROL: the same item FINISHING teaches its peak to every file, an upper bound for each.
    """
    ids = [f'tests/sweep/test_{n}.py::t' for n in range(56)]
    measured = Measured(peaks_mb={'tests/sweep/test_0.py': 900.0})
    measured.learn(ids, {'cells': {}, 'seconds': {}, 'done': {'done': -9, 'wall': 30.0, 'peak_mb': 120219.2}})
    assert measured.peaks_mb == {'tests/sweep/test_0.py': 900.0}
    assert measured.id_peaks_mb == {}
    assert measured.item_gb(ids[1:], Cost(), Policy()) == pytest.approx(900.0 * 1.5 / 1024, rel=1e-12, abs=0.0)
    measured.learn(ids, {'seconds': {}, 'done': {'done': 0, 'wall': 30.0, 'peak_mb': 3000.0}})
    assert set(measured.peaks_mb.values()) == {3000.0}
    assert len(measured.peaks_mb) == 56


# -- the run flow ------------------------------------------------------------------------------------


#: The resolved environment the fake build reports, as the facts line prints it (envkey.env_record).
RESOLVED: Final = json.dumps(['cpython-3.13.1-linux', 'lab-commons==0.3.0+g1234567', 'numpy==2.3.0'])


#: One step of a prep script: its name and the script written verbatim before it runs.
_PREP_STEP: Final = re.compile(r'cat > "\$P/([\w-]+)\.sh" <<\'LAB_CI_PREP_STEP\'\n(.*?)\nLAB_CI_PREP_STEP\n', re.DOTALL)


class FakeRunCluster:
    """A cluster answering the run flow; an item of a file in *dies* is killed in its first *kills* rounds.

    A killed item streams the first half of its ids (rounded down) and never closes.
    """

    def __init__(
        self,
        *,
        have: bool = True,
        fetch_error: str = '',
        dies: frozenset[str] = frozenset(),
        kills: int = 1,
        oom: bool = False,
        build_fails: bool = False,
        lacking: tuple[str, ...] = (),
        active: int = 0,
        env: str = 'e0ffee0123456789',
        collected: str | None = None,
        hog: str = '',
        mem_ceiling: str | None = '360G',
        held: str = '',
        peak_mb: float = 2048.0,
    ) -> None:
        """*have*: the cache holds the commit; *oom*: round 0 is OUT_OF_MEMORY; *active*: sacct polls RUNNING.

        *hog*: an id whose item is OOM-killed in every round it runs in; *mem_ceiling*: the account's quota
        memory (``None``: the account declares none);
        *closed* (set later): every grant refuses the next round; *peak_mb*: what a finished item peaks at.
        """
        self.have, self.dies, self.kills, self.oom = have, dies, kills, oom
        self.fetch_error = fetch_error  # what git printed before the fetch step's verdict
        self.hog, self.mem_ceiling, self.closed = hog, mem_ceiling, False
        self.peak_mb = peak_mb
        self.held = held  # the account's OTHER running jobs, ``squeue`` lines of the probe's ``running`` section
        self.build_fails, self.lacking, self.active = build_fails, lacking, active
        self.env, self.collected = env, collected
        self.state = ''  # the state last written
        self.states: dict[str, str] = {}  # every state written, by its path
        self.queue = ''
        self.calls: list[tuple[str, str | None]] = []
        self.manifests: list[dict] = []
        self.scripts: list[str] = []
        self.prep = ''  # the prep job's script, as shipped
        self.packed = False  # a pack of the commit was shipped
        self.steps: list[str] = []  # the prep steps that ran
        self.awaiting: tuple[str, ...] = ()  # the ids carrying the marker of an awaited reference
        self.queue_prep = ''  # what squeue says of the prep job ('' once it left Slurm)

    def __call__(self, command: str, stdin: str | None = None) -> str:
        self.calls.append((command, stdin))
        return self._answer(command, stdin)

    def _prep(self) -> str:
        """What the prep job's steps left, as :func:`lab_commons.hpc.prep.read_prep` reads it.

        Each step's script is answered as the cluster answers it, stopping where the job stops (``self.steps``
        names those that ran).
        """
        out: list[str] = []
        for name, script in _PREP_STEP.findall(self.prep):
            said = self._answer(script, None)
            if name == 'fetch' and self.packed:
                said = 'have\n'
            self.steps.append(name)
            out += [f'@@@ prep-file {name}', said.rstrip('\n')]
            if (name == 'needs' and '@@@ missing' in said) or (name == 'fetch' and said.split()[-1:] != ['have']):
                break
            if name == 'built' and '@@@ build-failed' in said:
                break
        return '\n'.join(out) + '\n'

    def _answer(self, command: str, stdin: str | None) -> str:  # noqa: C901, PLR0911, PLR0912 -- one answer per verb
        if command.endswith('prep.sbatch') and 'cat >' in command:
            self.prep = stdin or ''
            return ''
        if command.endswith('.pack') and 'base64 -d' in command:
            self.packed = True
            return ''
        if '@@@ prep-file' in command:
            return self._prep()
        if command.startswith('squeue -h -j '):
            return self.queue_prep
        if command.endswith('state.json') and 'cat >' in command:
            self.state = self.states[command.rsplit(maxsplit=1)[-1]] = stdin or ''
            return ''
        if command.startswith('rm -f ') and command.endswith('/state.json'):
            self.states.pop(command.rsplit(maxsplit=1)[-1], None)
            return ''
        if 'squeue -h -r -j' in command:
            if isinstance(self.queue, Exception):
                raise self.queue
            return self.queue
        if 'state.json' in command:
            return self.states.get(command.split()[1], '')
        if command.startswith('for c in'):
            return ''.join(f'@@@ missing {c}\n' for c in self.lacking)
        if command.startswith('echo "@@@ nodes"'):
            quota = 'cpu=0' if self.closed else 'cpu=96'
            mem = ',mem=360G' if self.mem_ceiling is None else 'mem=360G'
            probed = IDLE.replace('|free|cpu=96,', f'|free|{quota},').replace(
                mem, '' if self.mem_ceiling is None else f'mem={self.mem_ceiling}'
            )
            return probed + self.held + '@@@ shared\n8|1G|1|lc:session=other\n'
        if 'cat-file' in command:
            return self.fetch_error + ('have\n' if self.have else 'missing\n')
        if '@@@ facts' in command and self.build_fails:
            return '@@@ build-failed exit 101\nerror: could not find `cargo`\n'
        if '@@@ facts' in command:
            return (
                f'@@@ time env=12s\n@@@ facts\nplatform=linux-x86_64/glibc2.28\npython=3.13.1\nenv={self.env}\n'
                f'resolved={RESOLVED}\n'
            )
        if '--collect-only' in command or 'lab_ci_collect.py --cache' in command:
            if '(awaits)' in command:
                return ''.join(f'{node}\n' for node in self.awaiting)
            if '(win)' in command:
                return 'tests/w.py::t\n'
            if self.collected is not None:
                return self.collected
            return (
                '@@@ time collect=3s\n'
                'tests/a.py::t1\ntests/a.py::t2\ntests/w.py::t\ntests/b.py::t3\ntests/b.py::t4\ntests/b.py::t5\n'
            )
        if command.endswith('manifest.json'):
            self.manifests.append(json.loads(stdin or ''))
        if command.endswith('job.sh') and 'cat >' in command:
            self.scripts.append(stdin or '')
        if 'sbatch' in command:
            return f'{4242 + len(self.manifests)}\n'
        if 'sacct' in command:  # rows of the job ids asked (``-j a,b``): sacct never answers for another job
            jobs = command.split(' -j ', 1)[1].split(maxsplit=1)[0].split(',')
            rows = self._sacct_rows()
            return ''.join(f'{job}_{row}\n' for job in jobs for row in rows)
        if '*.jsonl' in command:
            return self._streams()
        return ''

    def _sacct_rows(self) -> list[str]:
        """One job's nine shard rows after its ``<job>_`` prefix: RUNNING while *active* polls remain."""
        if self.active:
            self.active -= 1
            return [f'{i}|RUNNING' for i in range(9)]
        state = 'OUT_OF_MEMORY' if (self.oom and len(self.manifests) == 1) or self.hog else 'TIMEOUT'
        hour = 1 + len(self.manifests)
        return [
            f'{i}|{state if i == 0 else "COMPLETED"}|2026-10-11T0{hour}:00:00|2026-10-11T0{hour}:01:00'
            f'|2026-10-11T0{hour}:{2 + i:02d}:00|{60 + 60 * i}|1'
            for i in range(9)
        ]

    def _streams(self) -> str:
        out = []
        dying = len(self.manifests) <= self.kills
        for index, item in enumerate(self.manifests[-1]['items']):
            killed = dying and item['ids'][0].split('::')[0] in self.dies
            ran = item['ids'][: len(item['ids']) // 2] if killed else item['ids']
            out.append(f'@@@ {index}.jsonl')
            if self.hog in item['ids']:
                ran = item['ids'][: item['ids'].index(self.hog)]
                out += [json.dumps({'id': n, 'status': 'ok', 's': 1.0}) for n in ran]
                out.append(json.dumps({'done': -9, 'wall': 5.0, 'peak_mb': 1024.0}))
                continue
            out += [json.dumps({'id': n, 'status': 'ok', 's': 1.0}) for n in ran]
            if not killed:
                out.append(json.dumps({'done': 0, 'wall': 5.0 + len(ran), 'peak_mb': self.peak_mb}))
        return '\n'.join(out) + '\n'


MACHINE = Machine(session=Session(name='ws-a', tasks=1000, cpus=100_000, mem_gb=1_000_000), grants=(GRANT,))
COST, POLICY = Cost(seconds=600), Policy(shard_minutes_min=1, shard_minutes_max=15)


def _launch(
    spec: RunSpec,
    machine: Machine,
    connect: Callable[[Grant], Callable[..., str]],
    *,
    carry: Callable[[str], dict] | None = None,
    **kw: object,
) -> dict:
    """``submit_run`` (the prep job), then the ONE gather that plans round 0 once the prep left Slurm."""
    cost = kw.pop('cost')  # the gather's per-test cost; the prep asks its declared PrepAsk
    submit_run(spec, machine, connect, **kw)
    policy = kw['policy']
    gather_run(spec.sha, spec.part, machine, connect, cost=cost, policy=policy, carry=carry)
    return load_state(spec.sha, spec.part, machine, {g.account: connect(g) for g in machine.grants})[0]


def _submit(
    fake: FakeRunCluster,
    prep: PrepAsk | None = None,
    *,
    awaiting: tuple[tuple[str, float], ...] = (),
    **kw: object,
) -> dict:
    """*prep*: the declared prep ask, the family default unless the test's grant can only hold a smaller one."""
    spec = RunSpec(
        sha=SHA,
        repo_url='https://g/r.git',
        builds=Builds(install='true', env_key='k1', prep=prep or PrepAsk()),
        vocabulary=Vocabulary(('win',)),
        awaiting=awaiting,
    )
    return _launch(spec, MACHINE, lambda _g: fake, cost=COST, policy=POLICY, stamp='t0', **kw)


def _gather(fake: FakeRunCluster) -> dict | None:
    return gather_run(SHA, BASE, MACHINE, lambda _g: fake, cost=COST, policy=POLICY)


def _run(fake: FakeRunCluster, prep: PrepAsk | None = None, **kw: object) -> dict:
    """Submit, then gather until the record comes back -- each gather one short call, as a caller makes them."""
    _submit(fake, prep, **kw)
    for _ in range(2 + RETRIES):
        record = _gather(fake)
        if record is not None:
            return record
    pytest.fail('the gathers never returned a record')


def test_the_run_records_cells_and_never_passes_what_it_did_not_run() -> None:
    fake = FakeRunCluster()
    record = _run(fake)
    assert record['sha'] == SHA
    assert {k: v for k, v in record['prep'].items() if k != 'ship'} == {'env': 12, 'collect': 3}, 'prep is measurable'
    assert record['prep']['ship'] >= 0, 'so is the fetch/pack'
    assert record['handed'] == {'tests/w.py::t': 'win'}, 'handed names the part each id belongs to'
    assert (record['platform'], record['system'], record['cluster'], record['python']) == (
        BASE,
        'linux-x86_64/glibc2.28',
        'login.example',
        '3.13.1',
    ), 'platform is the part it is (its need-set); system is the box it ran on'
    assert (record['scope'], record['req'], record['env']) == ('full', 't0', 'e0ffee0123456789')
    assert record['resolved'] == json.loads(RESOLVED), 'the record says exactly what it ran against'
    assert (record['account'], record['job_ids']) == ('acct-free', ['4243'])
    assert record['plan']['comment'] == 'lc:session=ws-a'
    assert record['plan']['job_ids'] == ['4243']
    assert record['plan']['unmeasured'] == ['tests/a.py', 'tests/b.py']
    assert 'tests/w.py::t' not in record['cells'], 'a handed id is no cell of this run'
    assert set(_words(record['cells']).values()) == {'ok'}
    assert _whys(record['cells']) == {}, 'a green run carries no reasons'
    assert record['overheads'] == {'tests/a.py': 5.0, 'tests/b.py': 5.0}
    assert record['peaks_mb'] == {'tests/a.py': 2048.0, 'tests/b.py': 2048.0}
    assert '#SBATCH --comment=lc:session=ws-a' in fake.scripts[0]
    assert 'CARGO_TARGET_DIR' not in fake.scripts[0], 'a pytest part builds where its tree says'
    assert 'cd "$LAB_ROOT"/runs/' + SHA + '/tree' in fake.scripts[0]
    assert 'lab_ci_pytest_item' in json.dumps(fake.manifests[0])


def test_a_killed_shard_reruns_only_its_unfinished_ids_split_in_halves() -> None:
    fake = FakeRunCluster(dies=frozenset({'tests/b.py'}))
    record = _run(fake)
    assert len(fake.manifests) == 2
    assert [i['ids'] for i in fake.manifests[1]['items']] == [['tests/b.py::t4'], ['tests/b.py::t5']]
    assert all(_words(record['cells'])[f'tests/b.py::t{n}'] == 'ok' for n in (3, 4, 5))
    assert len(record['rounds']) == 2


def test_what_is_still_unfinished_after_the_retries_is_infra() -> None:
    record = _run(FakeRunCluster(dies=frozenset({'tests/b.py'}), kills=1 + RETRIES))
    assert len(record['rounds']) == 1 + RETRIES
    words = _words(record['cells'])
    assert words['tests/b.py::t3'] == 'ok', 'what a killed shard finished is kept'
    assert [words[f'tests/b.py::t{n}'] for n in (4, 5)] == ['infra', 'infra'], 'the machine, not the test, said no'


def test_an_out_of_memory_round_splits_a_multi_id_item_at_the_same_ask() -> None:
    """ISOLATE BEFORE GROWING: the killed multi-id item's halves re-run at its ask, never doubled.

    The finished sibling peaks under the cost floor (512 x 1.5 < 1024 MB), so only an OOM growth could move it.
    """
    record = _run(FakeRunCluster(dies=frozenset({'tests/b.py'}), oom=True, peak_mb=512.0))
    first, second = record['rounds']
    assert second['mem_mb'] == first['mem_mb']


def test_an_oom_item_is_bisected_at_the_grantable_ceiling_and_its_lone_hog_is_out_of_memory_by_id() -> None:
    """Ada 2026-10-14: an item OOM-killed at 62.7 GB was re-asked at 366.77 GB of a 360 GB quota and never ran again."""
    fake = FakeRunCluster(hog='tests/b.py::t4', mem_ceiling='6G')
    record = _run(fake, PrepAsk(mem_gb=2.0, cpus=1))  # a 6 GiB account declares a prep it can hold
    assert [r['mem_mb'] for r in record['rounds']] == [1024, 3072], (
        'grown once (1024 x 1.5 x 2), held to half the quota'
    )
    assert [i['ids'] for i in fake.manifests[1]['items']] == [['tests/b.py::t4'], ['tests/b.py::t5']]
    words = _words(record['cells'])
    assert words['tests/b.py::t4'] == 'out_of_memory', 'PLANTED CONTROL: an OOM-killed test is never REJECTED'
    why = 'alone at 3072 MB, the most any grant gives (peak 1024 MB)'
    assert _whys(record['cells'])['tests/b.py::t4'] == why
    assert [words[f'tests/b.py::t{n}'] for n in (3, 5)] == ['ok', 'ok'], 'its mates got results'


def test_an_oom_item_under_the_ceiling_is_retried_not_failed() -> None:
    """PLANTED CONTROL: a lone id killed BELOW the ceiling is not yet proven a hog -- it is re-asked bigger."""
    fake = FakeRunCluster(hog='tests/b.py::t4', mem_ceiling='360G')
    _submit(fake)
    _gather(fake)
    assert _gather(fake) is None, 'still bisecting/growing, not settled'
    assert 'tests/b.py::t4' not in json.loads(fake.state)['cells']


def test_a_lone_id_oom_killed_round_after_round_below_the_ceiling_settles_out_of_memory() -> None:
    """Motronics ca127cc9f5: the same 7 ids OOM-killed at ~435 MB in rounds 3-11, and the run never closed."""
    fake = FakeRunCluster(hog='tests/b.py::t4', mem_ceiling='360G')
    _submit(fake)
    records = [_gather(fake) for _ in range(1 + OOM_ROUNDS)]
    record = records[-1]
    assert records[:-1] == [None] * OOM_ROUNDS, 'bisected, then re-asked bigger while the bound allows'
    assert record is not None, 'a lone id lost to OOM for OOM_ROUNDS rounds settles the run'
    assert len(record['rounds']) == 1 + OOM_ROUNDS
    words = _words(record['cells'])
    assert words['tests/b.py::t4'] == 'out_of_memory', 'the machine said no: never REJECTED, never INFRA'
    assert _whys(record['cells'])['tests/b.py::t4'] == f'killed for memory alone in {OOM_ROUNDS} rounds'
    assert [words[f'tests/b.py::t{n}'] for n in (3, 5)] == ['ok', 'ok'], 'PLANTED CONTROL: its mates got results'


def test_a_lone_id_oom_killed_with_no_ceiling_is_bisected_past_the_retries_and_settles_out_of_memory() -> None:
    """B156: with no grantable ceiling an OOM round counted against RETRIES, so the hog folded INFRA 'lost'.

    Ids descended from an OOM-killed item keep being retried until oom_bounded ends each lone one.
    """
    fake = FakeRunCluster(hog='tests/b.py::t4', mem_ceiling=None)
    _submit(fake)
    records = [_gather(fake) for _ in range(1 + OOM_ROUNDS)]
    assert records[:-1] == [None] * OOM_ROUNDS, 'past RETRIES: the OOM line is still being retried'
    record = records[-1]
    assert record is not None
    assert len(record['rounds']) == 1 + OOM_ROUNDS > 1 + RETRIES
    words = _words(record['cells'])
    assert words['tests/b.py::t4'] == 'out_of_memory', 'never INFRA lost'
    assert [words[f'tests/b.py::t{n}'] for n in (3, 5)] == ['ok', 'ok']


def test_with_no_ceiling_ids_no_oom_killed_keep_the_retries() -> None:
    """PLANTED CONTROL: an id cut by a TIMEOUT is still INFRA after RETRIES, ceiling or none."""
    record = _run(FakeRunCluster(dies=frozenset({'tests/b.py'}), kills=1 + RETRIES, mem_ceiling=None))
    assert len(record['rounds']) == 1 + RETRIES
    assert [_words(record['cells'])[f'tests/b.py::t{n}'] for n in (4, 5)] == ['infra', 'infra']


def test_a_lost_id_names_its_last_shard_and_its_slurm_state() -> None:
    """B156: 'still unfinished after 3 round(s)' named no shard and no state; the lost id now names both."""
    record = _run(FakeRunCluster(dies=frozenset({'tests/b.py'}), kills=1 + RETRIES))
    whys = _whys(record['cells'])
    lead = f'still unfinished after {1 + RETRIES} round(s); last ran in shard'
    assert whys['tests/b.py::t4'] == f'{lead} 0 of round {RETRIES}: TIMEOUT'
    assert whys['tests/b.py::t5'] == f'{lead} 1 of round {RETRIES}: COMPLETED', 'each id names its own shard'


def test_a_round_no_grant_can_take_settles_as_unavailable_naming_why() -> None:
    """Ada 2026-10-14: 'cannot advance: no grant can take this work' repeated for hours, and no verdict came."""
    fake = FakeRunCluster(dies=frozenset({'tests/b.py'}))
    _submit(fake)
    fake.closed = True
    record = _gather(fake)
    assert record is not None, 'an unplaceable round settles the run in the same gather'
    words = _words(record['cells'])
    assert [words[f'tests/b.py::t{n}'] for n in (4, 5)] == ['unavailable', 'unavailable']
    assert _whys(record['cells'])['tests/b.py::t4'].startswith('could not be placed: no grant can take this work')
    assert words['tests/b.py::t3'] == 'ok', 'PLANTED CONTROL: what ran keeps its result'
    assert len(fake.manifests) == 1, 'nothing was submitted'


#: The measured shape, 2026-10-16: 29 one-core 8 GB tasks of other campaigns held 232 GB of a 360 GB ceiling.
OTHER_CAMPAIGNS = 'acct-free|1|1|8G|N/A\n' * 29


def test_a_first_round_the_headroom_cannot_hold_is_not_submitted_and_nothing_is_learned() -> None:
    """A 352 GB task beside 232 GB held of 360 GB: no array is queued ``%1`` to pend on ``AssocGrpMemLimit``.

    Waiting for room the account's own jobs hold is CONTENTION, not an under-priced need: nothing is learned.
    Ada 2026-11-08: asks recorded on contention ratcheted the base row to 240 GB, x1.5 the whole 360 GB
    ceiling, so a base fitted only an idle account.

    An item asks half of the 360 GB at most, and the 128 GB left hold no such task: the part is refused as a transient
    want of room, nothing is queued and contention writes no floor.
    """
    learned.learn_peaks('https://g/r.git', {'tests/a.py': 240438.4}, ended='exit')
    fake = FakeRunCluster(held=OTHER_CAMPAIGNS)
    with pytest.raises(NoRoom, match=r'no headroom now for one task of 1 CPU and 180\.0 GB'):
        _submit(fake, history=learned.learned('https://g/r.git'))
    assert fake.manifests == [], 'nothing was submitted'
    assert learned.learned('https://g/r.git').get('runs', {}) == {}, 'contention writes no floor'


def test_a_first_round_with_headroom_is_throttled_to_it_not_to_the_ceiling() -> None:
    """PLANTED CONTROL: the same 232 GB held, an 8 GB task: 128 GB of headroom runs 16 at once, not 45."""
    learned.learn_peaks('https://g/r.git', {'tests/a.py': 8 * 1024 / 1.5}, ended='exit')
    fake = FakeRunCluster(held=OTHER_CAMPAIGNS)
    state = _submit(fake, history=learned.learned('https://g/r.git'))
    plan = state['rounds'][0]
    assert (plan['mem_mb'], plan['room']) == (8192, 16)
    assert plan['throttle'] == min(16, len(plan['shards']))


def _asks(state: dict) -> dict[tuple[str, ...], int]:
    """Each item of the round in flight and the memory its array asks."""
    shards, current = state['rounds'][-1]['shards'], state['current']
    return {
        tuple(item['ids']): band['mem_mb']
        for band in current['bands']
        for n in range(*band['shards'])
        for item in current['items'][shards[n][0] : shards[n][1]]
    }


def _sbatched(fake: FakeRunCluster) -> list[str]:
    """The test arrays' ``sbatch`` lines; the prep job's own (``prep.sbatch``) is not a round."""
    return [command for command, _ in fake.calls if 'sbatch' in command and 'prep.sbatch' not in command]


def test_each_memory_class_is_its_own_array_at_its_own_files_peak() -> None:
    """PER-FILE MEMORY (Ada 2026-10-19): a 20 GB file and a 0.5 GB one are two arrays of ONE manifest.

    PLANTED PEAKS. The light file asks the floor, never the heavy file's 30 GB; the two never share an item.
    """
    learned.learn_peaks('https://g/r.git', {'tests/a.py': 20480.0, 'tests/b.py': 512.0}, ended='exit')
    fake = FakeRunCluster()
    state = _submit(fake, history=learned.learned('https://g/r.git'))
    heavy, light = _sbatched(fake)
    assert '--mem=30720M' in heavy
    assert '--mem=1024M' in light, 'the light file asks its own peak (under the floor: the floor)'
    [manifest] = fake.manifests
    assert [item['ids'] for item in manifest['items']] == [
        ['tests/a.py::t1', 'tests/a.py::t2'],
        ['tests/b.py::t3', 'tests/b.py::t4', 'tests/b.py::t5'],
    ]
    bands = state['current']['bands']
    assert [(b['shards'], b['mem_mb']) for b in bands] == [([0, 1], 30720), ([1, 2], 1024)]
    assert '--array=0%' in heavy, 'each array runs its own shards of the one manifest'
    assert '--array=1%' in light


def test_a_declared_floor_sizes_round_0_and_never_reaches_the_record() -> None:
    """PLANTED, run 4fb97faa904f: nothing learned, the commit declares tests/a.py::t1 needs 20 GB for 600 s.

    Round 0 asks it (20 GB x 1.5) in its own class with its declared wall; the undeclared file keeps the floor
    (the control); the run's measured facts -- what the record teaches every host -- carry no declaration.
    """
    fake = FakeRunCluster()
    spec = RunSpec(
        sha=SHA,
        repo_url='https://g/r.git',
        builds=Builds(
            install='true', env_key='k1', priced_floors={'tests/a.py::t1': {'mem_gb': 20.0, 'wall_s': 600.0}}
        ),
        vocabulary=Vocabulary(('win',)),
    )
    state = _launch(spec, MACHINE, lambda _g: fake, cost=COST, policy=POLICY, stamp='t0')
    asks = _asks(state)
    assert asks[('tests/a.py::t1',)] == 30720, 'the declared id is an item of its own'
    assert asks[('tests/a.py::t2',)] == 1024, 'and prices no other id of its file'
    assert asks[('tests/b.py::t3', 'tests/b.py::t4', 'tests/b.py::t5')] == 1024
    [manifest] = fake.manifests
    assert manifest['items'][0]['walls']['tests/a.py::t1'] == 6000, 'the declared wall bounds the id'
    assert 'tests/a.py::t1' not in state['measured']['id_peaks_mb']
    assert 'tests/a.py::t1' not in state['measured']['floors']


def test_the_live_throttle_is_the_ceilings_free_room_bounded_by_the_tasks_and_the_qos() -> None:
    """Ada 2026-10-19: 96 cores a grant, 22 single-core tasks running -- arrays pended on their own ``%N``.

    The throttle is what runs plus what the account's ceiling (GrpTRES cpu=96, mem=360G) has free NOW.
    """
    snapshot = parse_snapshot(IDLE + 'acct-free|1|1|8G|N/A\n' * 40)  # 40 one-core 8 GB tasks hold 320 GB
    task = Cost(cpus=1, mem_gb=8)
    assert live_throttle(snapshot, task, running=2, unfinished=100) == 2 + 5, 'memory binds: 40 GB free is 5 tasks'
    small = Cost(cpus=1, mem_gb=1)
    assert live_throttle(snapshot, small, running=2, unfinished=100) == 2 + 40, 'cpu binds: 96 - 40 held, 56 free'
    assert live_throttle(snapshot, small, running=2, unfinished=10) == 10, 'never past the tasks left'
    assert live_throttle(snapshot, small, running=2, unfinished=100, max_jobs=20) == 20, 'the QOS job limit holds'
    full = parse_snapshot(IDLE + 'acct-free|1|1|8G|N/A\n' * 45)
    assert live_throttle(full, task, running=0, unfinished=9) == 1, 'never zero: a throttle of one still queues'


def test_the_live_throttle_never_lifts_the_account_past_its_concurrent_core_ceiling() -> None:
    """U-HPC-CONCURRENT (2026-12-03/04): at most the grant's ``concurrent_cores`` run at once, whatever is free."""
    snapshot = parse_snapshot(IDLE + 'acct-free|1|1|1G|N/A\n' * 10)  # 10 one-core tasks running on the account
    small = Cost(cpus=1, mem_gb=1)
    assert live_throttle(snapshot, small, running=2, unfinished=100, ceiling=16) == 2 + 6, '16 - 10 running'
    assert live_throttle(snapshot, small, running=2, unfinished=100, ceiling=8) == 2, 'over the ceiling: what runs'
    assert live_throttle(snapshot, small, running=2, unfinished=100) == 2 + 86, 'PLANTED CONTROL: the quota alone'


def test_a_gather_raises_the_throttle_when_the_accounts_other_jobs_end() -> None:
    """Submitted ``%1`` beside 352 GB held; the held jobs end while the array pends: the next gather lifts it."""
    learned.learn_peaks('https://g/r.git', {'tests/a.py': 8 * 1024 / 1.5, 'tests/b.py': 8 * 1024 / 1.5}, ended='exit')
    fake = FakeRunCluster(held='acct-free|1|1|8G|N/A\n' * 44, active=1)
    state = _submit(fake, history=learned.learned('https://g/r.git'))
    assert state['current']['bands'][0]['throttle'] == 1
    fake.held = ''
    assert _gather(fake) is None
    lifted = [c for c, _ in fake.calls if c.startswith('scontrol update')]
    shards = len(state['rounds'][0]['shards'])
    assert lifted == [f'scontrol update JobId=4243 ArrayTaskThrottle={shards}']
    assert json.loads(fake.state)['current']['bands'][0]['throttle'] == shards, 'kept, so the next gather compares'


def test_an_oom_splits_the_multi_id_item_at_its_ask_and_an_id_that_finished_drops_it() -> None:
    """Ada 2026-10-19: an OOM doubled the ask of EVERY later item of the run, so one hog sized them all.

    a.py's two-id item is OOM-killed in round 0 while running t2, and b.py's finishes: nothing grows (isolate
    before growing) -- t2 is re-asked at the ask its item died at, never below it. When t2 then finishes, its
    held ask is dropped.
    """
    learned.learn_peaks('https://g/r.git', {'tests/a.py': 20480.0, 'tests/b.py': 512.0}, ended='exit')
    fake = FakeRunCluster(oom=True, dies=frozenset({'tests/a.py'}))
    _submit(fake, history=learned.learned('https://g/r.git'))
    assert _gather(fake) is None
    state = json.loads(fake.state)
    assert state['grown'] == {}, 'a multi-id kill grows no id'
    assert state['held'] == {'tests/a.py::t2': 30720.0}, 'the id the kill cut keeps the ask it died at'
    assert _asks(state) == {('tests/a.py::t2',): 30720}, 'the half asks its item ask: peak x safety, not doubled'
    record = _gather(fake)
    assert record is not None
    assert json.loads(fake.state)['held'] == {}, 'an id that ran fine drops its held ask'


def test_every_folded_round_teaches_its_repo_not_only_the_record() -> None:
    """A run superseded before its record has still measured what it ran.

    Ada 2026-10-13: no downstream run of the day reached its record, so none was learned, and every
    round 0 planned all ~4670 files blind at 1 GB.
    """
    _submit(FakeRunCluster(dies=frozenset({'tests/b.py'})))
    assert learned.learned('https://g/r.git') == {}, 'PLANTED CONTROL: nothing folded, nothing learned'
    fake = FakeRunCluster(dies=frozenset({'tests/b.py'}))
    _submit(fake)
    assert _gather(fake) is None, 'round 0 folded and its unfinished ids re-submitted: no record yet'
    taught = learned.learned('https://g/r.git')
    assert taught['peaks_mb'].keys() >= {'tests/a.py'}, 'what round 0 measured is history already'


def test_history_prices_the_plan_and_names_nothing_unmeasured() -> None:
    history = {
        'durations': {f'tests/{f}.py::t{n}': 30.0 for f, n in (('a', 1), ('a', 2), ('b', 3), ('b', 4), ('b', 5))},
        'overheads': {'tests/a.py': 20.0, 'tests/b.py': 20.0},
        'peaks_mb': {'tests/a.py': 1000.0, 'tests/b.py': 3000.0},
    }
    record = _run(FakeRunCluster(), history=history)
    assert record['plan']['unmeasured'] == []
    assert record['plan']['mem_mb'] == -(-3000 * 1.5 // 1)


def test_submit_returns_with_the_state_on_the_cluster_and_gather_reports_pending_while_jobs_run() -> None:
    fake = FakeRunCluster(active=2)
    assert _submit(fake)['sha'] == SHA
    assert json.loads(fake.state)['current']['job_ids'] == ['4243'], 'the run state lives on the cluster'
    assert fake.active == 2, 'submit polls no job state'
    assert _gather(fake) is None
    assert _gather(fake) is None
    record = _gather(fake)
    assert record is not None
    assert set(_words(record['cells']).values()) == {'ok'}
    assert _gather(fake) == record, 'a finished run answers its record again'


class _FreshAccounting(FakeRunCluster):
    """sacct lists no row for a fresh submission, then PENDING, then RUNNING, then the finished rows."""

    def __init__(self) -> None:
        super().__init__()
        self.ahead = [[], [f'{i}|PENDING' for i in range(9)], [f'{i}|RUNNING' for i in range(9)]]

    def _sacct_rows(self) -> list[str]:
        return self.ahead.pop(0) if self.ahead else super()._sacct_rows()


def test_a_round_with_no_accounting_row_yet_is_pending_never_a_record() -> None:
    """Slurm job 8606032 (v1 forum #1 68194): a gather before the first accounting row must not record a result.

    PINNED SAFE: the round is pending while sacct lists fewer shards than it submitted (``gather.py``
    ``len(states) < current['shards']``), and while any listed shard is ACTIVE.
    """
    fake = _FreshAccounting()
    _submit(fake)
    assert _gather(fake) is None, 'UNKNOWN (no row): pending'
    assert _gather(fake) is None, 'PENDING: pending'
    assert _gather(fake) is None, 'RUNNING: pending'
    record = _gather(fake)
    assert record is not None, 'COMPLETED: the record'
    assert set(_words(record['cells']).values()) == {'ok'}


class _EmptyState(FakeRunCluster):
    """sacct lists every shard with an EMPTY State column (read ``UNKNOWN``) for *blank* polls, then finished rows."""

    def __init__(self, blank: int) -> None:
        super().__init__()
        self.blank = blank

    def _sacct_rows(self) -> list[str]:
        if self.blank:
            self.blank -= 1
            return [f'{i}|' for i in range(9)]
        return super()._sacct_rows()


def _gather_at(fake: FakeRunCluster, minute: float) -> dict | None:
    return gather_run(SHA, BASE, MACHINE, lambda _g: fake, cost=COST, policy=POLICY, now=lambda: minute * 60)


def test_an_empty_state_row_is_waited_on_never_folded_as_finished() -> None:
    """``sacct.py`` reads an empty State as UNKNOWN: not ACTIVE, yet not terminal -- the round stays pending."""
    fake = _EmptyState(blank=2)
    _submit(fake)
    assert _gather_at(fake, 0) is None, 'UNKNOWN: pending'
    assert _gather_at(fake, 1) is None, 'UNKNOWN still, inside stall_minutes: pending'
    record = _gather_at(fake, 2)
    assert record is not None
    assert set(_words(record['cells']).values()) == {'ok'}


def test_a_shard_slurm_forgot_ends_at_the_stall_bound_named_never_a_wait_without_end() -> None:
    fake = _EmptyState(blank=10_000)
    _submit(fake)
    assert _gather_at(fake, 0) is None
    assert _gather_at(fake, POLICY.stall_minutes - 1) is None, 'inside the bound: still waiting'
    record = None
    for minute in range(10):  # past the bound the round folds what its streams hold; the rest retries, then is lost
        record = _gather_at(fake, (minute + 1) * 10 * POLICY.stall_minutes)
        if record is not None:
            break
    assert record is not None, 'a forgotten job ends in a record, not an endless wait'
    first = json.loads(fake.state)['rounds'][0]
    assert first['forgotten'] == list(range(len(first['shards']))), 'the round names every shard Slurm forgot'


def test_a_retry_round_is_submitted_by_a_gather_and_returns_pending() -> None:
    fake = FakeRunCluster(dies=frozenset({'tests/b.py'}))
    _submit(fake)
    assert _gather(fake) is None, 'the unfinished ids went out as round 1'
    assert len(fake.manifests) == 2


class _SlowShard(FakeRunCluster):
    """Round 0's shard of ``tests/b.py`` is killed while the shard of ``tests/a.py::t1`` runs on (*slow*)."""

    def __init__(self) -> None:
        super().__init__(dies=frozenset({'tests/b.py'}))
        self.slow, self.queued = True, False

    def _shard(self, node: str) -> int:
        """Round 0's shard holding *node*."""
        item = next(i for i, one in enumerate(self.manifests[0]['items']) if node in one['ids'])
        spans = json.loads(self.state)['rounds'][0]['shards']
        return next(n for n, (start, stop) in enumerate(spans) if start <= item < stop)

    def _answer(self, command: str, stdin: str | None) -> str:
        if 'sacct ' in command and ' -j ' in command and self.manifests:
            job = command.split(' -j ', 1)[1].split(maxsplit=1)[0].split(',', 1)[0]
            rows = [row.replace('|TIMEOUT|', '|COMPLETED|') for row in self._sacct_rows()]
            if job == '4243':
                killed, slow = self._shard('tests/b.py::t3'), self._shard('tests/a.py::t1')
                rows[killed] = rows[killed].replace('|COMPLETED|', '|TIMEOUT|')
                if self.slow:
                    rows[slow] = f'{slow}|{"PENDING" if self.queued else "RUNNING"}'
            elif len(self.manifests) <= self.kills:
                rows = [row.replace('|COMPLETED|', '|TIMEOUT|') for row in rows]
            return ''.join(f'{job}_{row}\n' for row in rows)
        if '.jsonl' in command:  # the streams of the round the command names
            every, asked = self.manifests, 1 if 't0-r0' in command else len(self.manifests)
            self.manifests = every[:asked]
            try:
                return super()._answer(command, stdin)
            finally:
                self.manifests = every
        return super()._answer(command, stdin)


def test_what_a_killed_shard_lost_re_runs_while_a_slow_shard_runs_on() -> None:
    """Ada 2026-12-26: 1425 ids lost within minutes waited over an hour for one shard."""
    fake = _SlowShard()
    _submit(fake)
    assert _gather(fake) is None
    assert len(fake.manifests) == 2, 'the lost ids went out beside the running shard'
    assert {n for item in fake.manifests[1]['items'] for n in item['ids']} == {'tests/b.py::t4', 'tests/b.py::t5'}
    state = json.loads(fake.state)
    assert [flight['tag'] for flight in state['lagging']] == ['t0-r0']
    assert 'record' not in state
    assert _gather(fake) is None, 'the repeat is folded, the slow shard still runs'
    assert len(fake.manifests) == 2, 'and nothing is sent twice'
    fake.slow = False
    record = _gather(fake)
    assert record is not None
    assert set(_words(record['cells']).values()) == {'ok'}
    assert [one['depth'] for one in record['rounds']] == [0, 1]


def test_a_repeat_beside_a_slow_shard_counts_its_own_retries() -> None:
    """Killed in every round, the lost ids stop after RETRIES of their own, though the slow shard never ended."""
    fake = _SlowShard()
    fake.kills = 9
    _submit(fake)
    for _ in range(2 * RETRIES + 4):
        assert _gather(fake) is None
    assert len(fake.manifests) == 1 + RETRIES


def test_a_round_with_shards_still_queued_repeats_nothing_early() -> None:
    fake = _SlowShard()
    fake.queued = True
    _submit(fake)
    assert _gather(fake) is None
    assert len(fake.manifests) == 1, "PLANTED CONTROL: the round's own shards take the next room"


def test_a_gather_through_an_outage_raises_unreachable_and_loses_nothing() -> None:
    fake = FakeRunCluster()
    _submit(fake)

    def down(_command: str, _stdin: str | None = None) -> str:
        msg = 'ssh: connect to host login.example port 22: timed out'
        raise Unreachable(msg)

    with pytest.raises(Unreachable, match='keep running'):
        gather_run(SHA, BASE, MACHINE, lambda _g: down, cost=COST, policy=POLICY)
    assert _gather(fake) is not None


def test_a_failed_build_stops_the_run_and_quotes_the_kept_log() -> None:
    """Measured 2026-10-09: an install that failed (no cargo) still submitted 276 shards that all died."""
    fake = FakeRunCluster(build_fails=True)
    with pytest.raises(
        RuntimeError, match=r'(?s)build for a{12} failed .*nothing was submitted.*could not find `cargo`'
    ):
        _submit(fake)
    assert not fake.manifests, 'nothing was submitted'


def test_a_missing_prerequisite_is_named_before_anything_is_fetched() -> None:
    fake = FakeRunCluster(lacking=('cargo',))
    with pytest.raises(RuntimeError, match='lacks cargo'):
        _submit(fake)
    assert fake.steps == ['needs'], 'the prep stops at the probe: nothing was fetched or built'


def test_the_build_runs_in_its_own_errexit_shell_and_checks_the_venv() -> None:
    spec = RunSpec(sha=SHA, repo_url='u', builds=Builds(install='false; true', needs=('cargo',), env_key='k1'))
    script = build_script(spec)
    assert "bash -eo pipefail -c 'exec " in script, 'a failing first install line cannot be masked by the next'
    assert '[ -x "$E/bin/python" ]' in script
    assert 'E="$LAB_ROOT"/envs/k1' in script, 'every env lives under its key'
    assert '"$LAB_ROOT"/envs/k1.log' in script, 'the build log sits beside the env it builds'
    assert 'git uv cargo' in needs_script(spec)


def test_a_build_marks_its_tree_in_flight_before_the_env_step() -> None:
    """A build marks its tree in flight before the env step.

    Measured 2026-11-11 on a cluster account: a re-run REUSED an old tree, touched none of its mtimes, and
    retention's ``tree-not-in-flight`` (dev_lab.dev.retentionplan: active = tree or ``.lab-ci`` touched within
    min_age_hours) removed it under ``uv sync`` -- the env log ended ``Current directory does not exist``.
    """
    script = build_script(RunSpec(sha=SHA, repo_url='u', builds=Builds(install='uv sync', env_key='k1')))
    mark = 'touch .lab-ci'
    assert mark in script, 'a reused tree must read as being built, or retention removes the cwd of the build'
    assert script.index(f'cd "$LAB_ROOT"/runs/{SHA}/tree') < script.index(mark) < script.index('uv venv')


def test_no_build_prunes_the_shared_uv_cache() -> None:
    """No build removes anything from the ONE uv cache: other nodes' builds are live in it.

    Measured 2026-12-01: one build's extraction lost ``cache/uv/.tmp...`` to another's prune. Measured 2026-12-19 and
    again 2026-12-21, after every build held ``$UV_CACHE_DIR.lock`` shared: a native build's ``metadata_directory``
    vanished between uv's metadata and build-wheel steps. A lock file is not proven to exclude another node, so no
    build prunes at all; the account's retention does, while no job of the account is queued or running.
    """
    builds = Builds(install='uv sync', env_key='k1', native_key='n1', native_build='uv pip install ./rust')
    script = build_script(RunSpec(sha=SHA, repo_url='u', builds=builds))
    assert 'uv sync' in script, 'planted control: the script holds the env build'
    assert 'uv cache' not in script
    assert f'flock -s {UV_CACHE_LOCK_FD}' in script, 'a prune on this node still waits for the build'


def test_a_native_build_holds_the_uv_cache_like_an_env_build() -> None:
    """The native build's PEP 517 metadata lives in the uv cache for minutes; no prune may run under it.

    Measured 2026-12-19 on ezxmw9 (``native/2097b0cad4772571215f378c.log``, four commits): cargo finished in 5m 57s,
    then ``maturin failed -- MATURIN_PEP517_METADATA_DIR is set to .../cache/uv/builds-v0/.tmp.../metadata_directory/
    ... but no .dist-info directory was found``: another sha's env build pruned the cache between uv's metadata step and
    its build-wheel step, since the native build took no cache lock.

    PLANTED CONTROL: the env build's own shared lock (test above) stays; this pins the native one beside it.
    """
    builds = Builds(install='uv sync', env_key='k1', native_key='n1', native_build='uv pip install ./rust')
    script = build_script(RunSpec(sha=SHA, repo_url='u', builds=builds))
    native = script[script.index('export N=') :]
    build = native[native.index('bash -eo pipefail -c') :]
    held = f'flock -s {UV_CACHE_LOCK_FD}'
    assert held in build, 'the native build holds the uv cache SHARED: no prune removes its build temp dirs'
    assert build.index(held) < build.index('uv pip install ./rust')


def test_a_run_tree_runs_the_declared_prepare_so_its_generated_package_exists() -> None:
    """A gitignored GENERATED package is absent from a run's ``git worktree`` unless the declared ``prepare`` runs.

    Measured 2026-12-19 on both cluster accounts: every consumer ``tests/base`` collected nothing -- ``pytest exit 4:
    ModuleNotFoundError: No module named motronics.contracts.generated`` -- with the native built and no maturin
    failure: the package is gitignored and only a job artifact ran ``prepare``.
    PLANTED CONTROL: none declared, none run.
    """
    declared = Builds(install='uv sync', env_key='k1', prepare=(('python', '-m', 'pkg.generate', '--root', '{root}'),))
    script = build_script(RunSpec(sha=SHA, repo_url='u', builds=declared))
    run = '"$E/bin/python" -m pkg.generate --root "$PWD"'
    assert run in script, 'the env interpreter, never a PATH lookup, with {root} the run tree'
    assert script.index('bash -eo pipefail -c') < script.index(run) < script.index('@@@ facts')
    after = script[script.index(run) :]
    assert BUILD_FAILED in after[: after.index('@@@ facts')], 'a failed prepare is named, and no part runs'
    assert '[prepare] python -m pkg.generate --root' in after, 'named with its exit, as an artifact names it'
    plain = Builds(install='uv sync', env_key='k1')
    assert '-m pkg.generate' not in build_script(RunSpec(sha=SHA, repo_url='u', builds=plain))


def test_every_round_runs_as_the_user_whose_home_holds_the_built_tree() -> None:
    """Measured 2026-10-09: built as one user, submitted as another on the same cluster -- no venv there."""
    other = Grant(user='you', hosts=GRANT.hosts, slurm_account='acct-free', partitions=GRANT.partitions)
    mine, theirs = FakeRunCluster(dies=frozenset({'tests/b.py'})), FakeRunCluster()
    machine = Machine(session=None, grants=(GRANT, other))
    connect = {GRANT.account: mine, other.account: theirs}

    spec = RunSpec(sha=SHA, repo_url='https://g/r.git', builds=Builds(install='true', env_key='k1'))
    _launch(spec, machine, lambda g: connect[g.account], cost=COST, policy=POLICY, stamp='t0')
    builder = mine if any('prep.sbatch' in c for c, _ in mine.calls) else theirs
    for _ in range(2 + RETRIES):
        if gather_run(SHA, BASE, machine, lambda g: connect[g.account], cost=COST, policy=POLICY) is not None:
            break
    bystander = theirs if builder is mine else mine
    assert builder.manifests, 'the rounds ran where the tree was built'
    assert not bystander.manifests, 'no round went to another user on the same cluster'


def test_only_runs_the_ids_the_caller_selected() -> None:
    fake = FakeRunCluster()
    spec = RunSpec(
        sha=SHA, repo_url='u', builds=Builds(install='true', env_key='k1'), only=frozenset({'tests/b.py::t4'})
    )
    _launch(spec, MACHINE, lambda _g: fake, cost=COST, policy=POLICY, stamp='t0')
    assert [i['ids'] for i in fake.manifests[0]['items']] == [['tests/b.py::t4']]
    assert (
        RunSpec(sha=SHA, repo_url='u', builds=Builds(install='true', env_key='k1'), only=frozenset({'x'})).scope
        == INCREMENTAL
    )
    assert RunSpec(sha=SHA, repo_url='u', builds=Builds(install='true', env_key='k1')).scope == FULL


def test_only_naming_test_files_runs_every_id_of_those_files() -> None:
    """Measured 2026-12-01: dev-lab's incremental ``only`` is the reached test FILES.

    The state keeps it as a list, and ``node in <list of files>`` held no id -- every incremental run was released
    "no test was collected" although its collector listed tests.
    """
    fake = FakeRunCluster()
    builds = Builds(install='true', env_key='k1')
    spec = RunSpec(sha=SHA, repo_url='u', builds=builds, only=frozenset({'tests/b.py'}))
    _launch(spec, MACHINE, lambda _g: fake, cost=COST, policy=POLICY, stamp='t0')
    ran = sorted(node for item in fake.manifests[0]['items'] for node in item['ids'])
    assert ran, 'the files the diff reached ran'
    assert all(node.startswith('tests/b.py::') for node in ran), 'PLANTED CONTROL: no other file ran'


def test_every_round_adds_its_job_to_the_record() -> None:
    record = _run(FakeRunCluster(dies=frozenset({'tests/b.py'})))
    assert record['job_ids'] == ['4243', '4244'], 'a retry round is part of the same run'


def test_an_empty_collection_refuses_carrying_the_collectors_own_error() -> None:
    """PLANTED, a consumer 2026-10-10: the import error that emptied the collection is in the refusal."""
    said = 'ImportError while loading conftest tests/conftest.py\nE   ModuleNotFoundError: No module named thing\n'
    fake = FakeRunCluster(collected='@@@ time collect=1s\n' + said)
    with pytest.raises(RuntimeError, match='an empty run is not a pass') as refused:
        _submit(fake)
    assert 'ModuleNotFoundError: No module named thing' in str(refused.value)
    assert '[tool.lab_commons.hpc] install' in str(refused.value), 'the refusal names the remedy'
    assert not fake.manifests


def test_a_venv_that_cannot_name_its_env_refuses_the_run() -> None:
    """A run without its env hash cannot be carried as a base (P2); it is refused before any job."""
    fake = FakeRunCluster(env='')
    with pytest.raises(RuntimeError, match='env hash') as refused:
        _submit(fake)
    assert not fake.manifests
    # Measured 2026-12-19: a forge status cut at ~139 characters kept 'the venv built for <sha> on <where>' and lost
    # the cause; the cause and its door lead, the sha and host follow.
    said = str(refused.value)
    assert said.startswith('no env hash: lab_commons.envkey is not importable in the venv'), said
    assert said.index('relock') < said.index(' built for '), 'the door precedes the where'


def test_the_record_is_named_for_its_sha_part_and_request_and_round_trips_gzipped(tmp_path: Path) -> None:
    record = _run(FakeRunCluster())
    assert record_name(record) == f'run-{SHA}-base-t0.json.gz'
    path = write_record(record, tmp_path / 'runs')
    assert path == tmp_path / 'runs' / record_name(record)
    assert read_record(path) == record


def test_record_explicit_byte_bounds_and_same_buffer_digest(tmp_path: Path) -> None:
    record = {'sha': SHA, 'platform': 'base', 'req': 'bounded', 'cells': {}, 'metadata': 'x' * 200000}
    path = write_record(record, tmp_path)
    compressed = path.read_bytes()
    expanded = gzip.decompress(compressed)
    options = {
        'max_compressed_bytes': len(compressed),
        'max_decompressed_bytes': len(expanded),
        'expected_sha256': hashlib.sha256(compressed).hexdigest(),
    }
    assert read_record(path, **options) == record
    for limits in (
        dict(options, max_compressed_bytes=len(compressed) - 1),
        dict(options, max_decompressed_bytes=len(expanded) - 1),
        dict(options, expected_sha256='0' * 64),
    ):
        with pytest.raises(record_module.RecordRefused, match='record'):
            read_record(path, **limits)


@pytest.mark.parametrize(
    'payload',
    [
        b'{"a":1,"a":2}',
        b'{"nested":{"a":1,"a":2}}',
        b'{"x":NaN}',
        b'{"x":Infinity}',
        b'{"x":1e400}',
        b'[]',
        b'{"x":"\xff"}',
        '{}'.encode('utf-16'),
        b'[' * 2000 + b']' * 2000,
    ],
)
def test_record_strict_json_refuses_invalid_payload(tmp_path: Path, payload: bytes) -> None:
    path = tmp_path / 'invalid.gz'
    path.write_bytes(gzip.compress(payload))
    with pytest.raises(record_module.RecordRefused, match='record'):
        read_record(path)


@pytest.mark.parametrize('value', [float('nan'), float('inf'), float('-inf')])
def test_record_writer_refuses_nonfinite_before_partial_write(tmp_path: Path, value: float) -> None:
    with pytest.raises(record_module.RecordRefused, match='record'):
        write_record({'sha': SHA, 'platform': 'base', 'req': 'invalid', 'value': value}, tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_record_writer_refuses_deep_record_before_any_output_change(tmp_path: Path) -> None:
    record: dict[str, object] = {'sha': SHA, 'platform': 'base', 'req': 'deep', 'cells': {}}
    directory = tmp_path / 'existing'
    target = write_record(record, directory)
    original = target.read_bytes()
    nested: object = 0
    for _ in range(10000):
        nested = [nested]
    record['nested'] = nested
    for destination in (directory, tmp_path / 'not-created'):
        with pytest.raises(record_module.RecordRefused, match='record'):
            write_record(record, destination)
    assert target.read_bytes() == original
    assert list(directory.iterdir()) == [target]
    assert not (tmp_path / 'not-created').exists()


def test_record_os_read_error_remains_os_error(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        read_record(tmp_path / 'absent.gz')


@pytest.mark.parametrize(
    'options',
    [
        {'max_compressed_bytes': 10},
        {'max_decompressed_bytes': 10},
        {'max_compressed_bytes': True, 'max_decompressed_bytes': 10},
        {'max_compressed_bytes': 10, 'max_decompressed_bytes': 0},
        {'max_compressed_bytes': -1, 'max_decompressed_bytes': 10},
        {'expected_sha256': 'not-sha'},
    ],
)
def test_record_read_limits_require_explicit_valid_pair(tmp_path: Path, options: dict[str, object]) -> None:
    with pytest.raises(record_module.RecordRefused, match='record'):
        read_record(tmp_path / 'not-opened.gz', **options)


@pytest.mark.parametrize('fault', ['truncated', 'crc', 'metadata'])
def test_record_gzip_integrity_and_expanded_metadata_budget(tmp_path: Path, fault: str) -> None:
    data = gzip.compress(json.dumps({'metadata': 'x' * 200000}).encode())
    if fault == 'truncated':
        data = data[:-1]
    if fault == 'crc':
        data = data[:-8] + bytes([data[-8] ^ 1]) + data[-7:]
    path = tmp_path / 'record.gz'
    path.write_bytes(data)
    with pytest.raises(record_module.RecordRefused, match='record'):
        read_record(
            path,
            max_compressed_bytes=len(data),
            max_decompressed_bytes=128 if fault == 'metadata' else 300000,
            expected_sha256=hashlib.sha256(data).hexdigest(),
        )


def test_declared_inputs_share_one_env_and_native_build_and_put_the_source_on_pythonpath() -> None:
    builds = Builds(('uv.lock',), ('src',), ('rust',), 'make', 'uv sync', env_key='e1', native_key='n1')
    script = build_script(RunSpec(sha=SHA, repo_url='u', builds=builds))
    assert 'export E="$LAB_ROOT"/envs/e1' in script
    assert 'export N="$LAB_ROOT"/native/n1' in script
    assert 'flock 9' in script, 'two runs building one key wait for each other'
    assert f'$LAB_ROOT/runs/{SHA}/tree/src:$LAB_ROOT/native/n1:$LAB_ROOT/serve/bin' in script
    assert '.venv' not in script, 'no per-sha venv when the inputs are declared'


def test_a_commit_off_the_remote_without_a_pack_source_is_refused() -> None:
    fake = FakeRunCluster(have=False)
    with pytest.raises(RuntimeError, match=r'not on https://g/r\.git'):
        _launch(
            RunSpec(sha=SHA, repo_url='https://g/r.git', builds=Builds(install='true', env_key='k1')),
            Machine(session=None, grants=(GRANT,)),
            lambda _g: fake,
            cost=Cost(),
            policy=Policy(),
        )


def test_env_and_native_builds_share_persistent_caches_and_cargo_is_locked() -> None:
    builds = Builds(('uv.lock',), ('src',), ('rust',), 'make', 'uv sync', env_key='e1', native_key='n1')
    script = build_script(RunSpec(sha=SHA, repo_url='u', builds=builds))
    assert ' UV_CACHE_DIR="$LAB_ROOT"/cache/uv' in script, 'one uv cache across every env key'
    assert ' UV_LINK_MODE=hardlink' in script, 'an env shares its inodes with the cache: files are a quota'
    assert 'export CARGO_TARGET_DIR="$LAB_ROOT"/cache/cargo/n1\n' in script, "the target is the native key's own"
    assert 'flock 8' in script, 'two runs building one native key take turns on its target'
    other = build_script(RunSpec(sha=SHA, repo_url='u', builds=replace(builds, native_key='n2')))
    assert 'CARGO_TARGET_DIR="$LAB_ROOT"/cache/cargo/n2\n' in other
    assert 'CARGO_TARGET_DIR="$LAB_ROOT"/cache/cargo\n' not in script, 'PLANTED CONTROL: no account-wide target'


def test_a_cargo_target_is_shared_only_by_identical_native_inputs() -> None:
    """Cargo's freshness is mtime-based: a target shared across different sources reuses stale artifacts."""
    assert cargo_target('n1') == cargo_target('n1')
    assert cargo_target('n1') != cargo_target('n2')
    with pytest.raises(ValueError, match='native key'):
        cargo_target('')


def test_prep_steps_are_timed_into_the_tree_log_and_the_record() -> None:
    builds = Builds(('uv.lock',), ('src',), ('rust',), 'make', 'uv sync', env_key='e1', native_key='n1')
    spec = RunSpec(sha=SHA, repo_url='u', builds=builds, collect='tests')
    for script, step in (
        (build_script(spec), 'env'),
        (build_script(spec), 'native'),
        (collect_command(spec), 'collect'),
    ):
        assert f'{TIME} {step}=' in script
        assert PREP_LOG in script
    assert parse_times(f'x\n{TIME} env=12s\n{TIME} collect=3s\nt.py::a\n') == {'env': 12, 'collect': 3}


class _RedCluster(FakeRunCluster):
    """Every ``tests/a.py`` id fails with a reason; the rest pass."""

    def _streams(self) -> str:
        out = []
        for raw in super()._streams().splitlines():
            line = json.loads(raw) if raw.startswith('{') else {}
            if line.get('id', '').startswith('tests/a.py'):
                line = {
                    **line,
                    'status': 'rejected',
                    'reason': {'kind': 'assertion', 'text': f'AssertionError: {line["id"]}'},
                }
            out.append(json.dumps(line) if line else raw)
        return '\n'.join(out) + '\n'


def test_the_record_names_why_each_red_failed() -> None:
    """A 3000-red run triages from the record: every failed/error id carries its crash line, nothing else does."""
    record = _run(_RedCluster())
    red = {n for n, o in _words(record['cells']).items() if o == 'rejected'}
    assert red
    assert _whys(record['cells']) == {n: f'AssertionError: {n}' for n in red}


def test_a_multi_file_item_pays_each_files_overhead_and_its_memory_reads_every_file() -> None:
    """A file's overhead is its own (imports, module fixtures); an item holding two pays both."""
    measured = Measured(
        durations={'a.py::x': 2.0, 'b.py::y': 3.0},
        overheads={'a.py': 7.0, 'b.py': 8.0},
        peaks_mb={'a.py': 100.0, 'b.py': 4096.0},
    )
    seconds, unmeasured = measured.estimate([['a.py::x', 'b.py::y'], ['a.py::x', 'c.py::t']], Cost(seconds=120))
    assert seconds == [7.0 + 8.0 + 2.0 + 3.0, 7.0 + 2.0 + 120.0], 'the overheads add: a 600 s file is not hidden'
    assert unmeasured == ['c.py']
    assert measured.item_gb(['a.py::x', 'b.py::y'], Cost(mem_gb=1), Policy(safety=1.0)) == 4.0


def test_whole_files_are_packed_into_items_up_to_the_budget() -> None:
    measured = Measured(
        durations={'a.py::x': 10.0, 'a.py::y': 10.0, 'b.py::z': 15.0, 'c.py::t': 50.0, 'd.py::u': 5.0},
        overheads={'a.py': 3.0, 'b.py': 3.0, 'c.py': 3.0, 'd.py': 3.0},
    )
    files = [['a.py::x', 'a.py::y'], ['b.py::z'], ['c.py::t'], ['d.py::u']]
    items = measured.pack(files, Cost(seconds=120), budget=45.0)
    assert items == [['a.py::x', 'a.py::y', 'b.py::z'], ['c.py::t'], ['d.py::u']], (
        'a file within the budget is never split; a lone test over it sits alone; the next does not join it'
    )
    assert measured.pack([['e.py::t'], ['f.py::t']], Cost(seconds=120), budget=45.0) == [['e.py::t'], ['f.py::t']]


def test_an_id_killed_for_memory_prices_itself_alone_and_runs_alone() -> None:
    """Ada 2026-12-25: one id killed run after run taught its file 236 GB; its 4417 mates asked 346 of 360 GB each."""
    ids = [f't.py::x{n}' for n in range(4)]
    older = {'durations': dict.fromkeys(ids, 1.0), 'peaks_mb': {'t.py': 236006.0}, 'id_peaks_mb': {ids[2]: 236006.0}}
    measured = Measured.of(older)
    assert measured.peaks_mb == {}, 'an older kit wrote the kill as the file peak: no process measured it'
    cost, policy = Cost(mem_gb=1.0), Policy()
    items = measured.pack([ids], cost, 600.0)
    assert items == [[ids[0], ids[1], ids[3]], [ids[2]]]
    light, hog = (measured.item_gb(item, cost, policy) for item in items)
    assert light < 2.0
    assert hog > 200.0


def test_a_measured_file_over_the_budget_is_split_into_runs_of_its_tests_that_nothing_joins() -> None:
    """Ada 2026-12-24: one file of 4417 tests and 6.1 h was one process while the rest of its part had ended."""
    long = [f'long.py::t{i}' for i in range(6)]
    measured = Measured(
        durations={**dict.fromkeys(long, 10.0), 'long.py::t3': 90.0, 'a.py::t': 1.0},
        overheads={'long.py': 5.0, 'a.py': 1.0},
    )
    cost = Cost(seconds=120)
    items = measured.pack([['a.py::t'], long], cost, budget=30.0)
    assert items == [['a.py::t'], long[:2], [long[2]], [long[3]], long[4:]], 'a test over the budget is alone'
    assert measured.pack([long], cost, budget=30.0, alone={'long.py'}) == items[1:], 'a heavy file is split too'
    assert measured.pack([[*long, 'long.py::new']], cost, budget=1e9) == [[*long, 'long.py::new']]


def test_a_split_never_pays_more_start_up_than_tests_and_an_unmeasured_file_stays_whole() -> None:
    ids = [f'slow_start.py::t{i}' for i in range(8)]
    measured = Measured(durations=dict.fromkeys(ids, 10.0), overheads={'slow_start.py': 40.0})
    assert measured.pack([ids], Cost(seconds=120), budget=30.0) == [ids[:4], ids[4:]]
    new = [f'new.py::t{i}' for i in range(8)]
    assert measured.pack([new], Cost(seconds=120), budget=30.0) == [new], 'its price is a guess, no length to split'


def test_packing_groups_files_of_one_memory_class_so_a_heavy_file_never_sizes_a_light_one() -> None:
    """Ada 2026-10-19: every task of a part asked 12-47 GB on ONE core -- the array's memory was its worst file's.

    PLANTED PEAKS: a 20 GB file between two 0.5 GB ones. Without a band the three share one item and it asks
    30 GB; with the band the light files share an item at the floor and the heavy one is alone at its own.
    """
    measured = Measured(
        durations={'a.py::t': 1.0, 'h.py::t': 1.0, 'b.py::t': 1.0},
        overheads={'a.py': 1.0, 'h.py': 1.0, 'b.py': 1.0},
        peaks_mb={'a.py': 512.0, 'h.py': 20480.0, 'b.py': 512.0},
    )
    cost, policy = Cost(seconds=120, mem_gb=1), Policy(safety=1.5)
    files = [['a.py::t'], ['h.py::t'], ['b.py::t']]
    assert measured.pack(files, cost, budget=60.0) == [['a.py::t', 'h.py::t', 'b.py::t']], 'PLANTED CONTROL'

    def band(ids: list[str]) -> int:
        return memory_band(measured.item_gb(ids, cost, policy))

    items = measured.pack(files, cost, budget=60.0, band=band)
    assert items == [['a.py::t', 'b.py::t'], ['h.py::t']]
    assert [measured.item_gb(ids, cost, policy) for ids in items] == [1.0, 30.0]


def test_an_items_memory_is_its_own_files_peaks_grown_only_where_this_run_grew_them() -> None:
    measured = Measured(peaks_mb={'a.py': 2048.0, 'b.py': 4096.0})
    cost, policy = Cost(mem_gb=1), Policy(safety=1.5)
    assert measured.item_gb(['a.py::t'], cost, policy, {'b.py::t': 2.0}) == 3.0, 'b grew; a did not'
    assert measured.item_gb(['b.py::t'], cost, policy, {'b.py::t': 2.0}) == 12.0
    assert measured.item_gb(['c.py::t'], cost, policy) == pytest.approx(3072 * 1.5 / 1024, rel=1e-12, abs=0.0), (
        "an unmeasured file asks its siblings' median, never the table's max"
    )


def test_a_multi_file_item_shares_its_overhead_and_teaches_its_peak_to_every_file() -> None:
    measured = Measured()
    folded = {'seconds': {'a.py::x': 2.0, 'b.py::y': 3.0}, 'done': {'wall': 12.0, 'peak_mb': 900.0}}
    measured.learn(['a.py::x', 'b.py::y'], folded)
    assert measured.overheads == {'a.py': 3.5, 'b.py': 3.5}, 'the shares sum back to the 7 s measured'
    assert measured.estimate([['a.py::x', 'b.py::y']], Cost())[0] == [12.0], 'the same item is priced at its wall'
    assert measured.peaks_mb == {'a.py': 900.0, 'b.py': 900.0}


# -- an id that dies is priced from its death ------------------------------------------------------------


def test_an_id_killed_mid_run_is_floored_at_the_time_it_was_given_not_its_files_mean() -> None:
    """Measured 2026-10-10: a file's costly id kept dying and was re-priced from its cheap survivors."""
    measured = Measured(durations={'a.py::cheap': 1.0}, overheads={'a.py': 10.0})
    folded = {'cells': {'a.py::cheap': {'status': 'ok'}}, 'seconds': {'a.py::cheap': 1.0}, 'done': None}
    measured.killed(['a.py::cheap', 'a.py::slow', 'a.py::after'], folded, spent=600.0)
    assert measured.floors == {'a.py::slow': 589.0}, 'the interrupted id; the one after it never started'
    seconds, _ = measured.estimate([['a.py::slow', 'a.py::after']], Cost())
    assert seconds == [10.0 + 589.0 + 1.0], 'the slow id at its floor, not the 1 s mean of the survivors'
    measured.learn(['a.py::slow'], {'seconds': {'a.py::slow': 700.0}, 'done': None})
    assert measured.floors == {}, 'once it finishes, its duration is known and the floor goes'
    assert Measured.of(measured.record()).durations['a.py::slow'] == 700.0


def test_a_floor_survives_the_record_and_prices_a_file_with_nothing_else_measured() -> None:
    measured = Measured(floors={'a.py::slow': 900.0})
    again = Measured.of(measured.record())
    assert again.estimate([['a.py::slow']], Cost(seconds=60))[0] == [900.0]


def test_fold_charges_a_killed_item_what_its_shard_wall_had_left() -> None:
    """Items in a shard run back to back: the unclosed one was killed after the wall minus its predecessors."""
    items = [{'ids': ['a.py::x']}, {'ids': ['b.py::fast', 'b.py::slow']}, {'ids': ['c.py::never']}]
    streams = {
        0: json.dumps({'id': 'a.py::x', 'status': 'ok', 's': 50.0})
        + '\n'
        + json.dumps({'done': 0, 'wall': 100.0, 'peak_mb': 1.0}),
        1: json.dumps({'id': 'b.py::fast', 'status': 'ok', 's': 20.0}),
    }
    measured, cells = Measured(), {}
    pending, killed, busy = fold(items, streams, cells, measured, shards=[(0, 3)], walls=[1000.0])
    assert not killed
    assert busy == 100.0, 'only the closed item reports its wall'
    assert pending == [['b.py::slow'], ['c.py::never']]
    assert measured.floors == {'b.py::slow': 880.0}, '1000 s wall - 100 s item 0 - 20 s finished'
    assert 'c.py::never' not in measured.floors, 'an item after the kill never started'


def test_a_file_whose_costly_id_dies_is_replanned_with_more_wall_than_it_died_at() -> None:
    """No TIMEOUT state here (the round is OUT_OF_MEMORY), so only the floor can lengthen the retry."""
    record = _run(FakeRunCluster(dies=frozenset({'tests/b.py'}), oom=True))
    _, second = record['rounds']
    assert record['floors'] == {}, 'the retry finished it, so its floor gave way to its duration'
    assert second['minutes'] * 60 >= 60.0, 'the retry is never sized shorter than the 60 s sacct says it died at'


def test_a_timeout_doubles_the_floor_of_the_id_it_cut_and_nothing_else() -> None:
    """Ada 2026-10-25: a TIMEOUT doubled the wall of EVERY later band of the run (1.4 h -> 45 h on defq).

    PLANTED CONTROL: the same shard ended by anything but its wall charges the cut id its plain floor.
    """
    items = [{'ids': ['h.py::hung']}, {'ids': ['f.py::f1', 'f.py::f2']}]

    def floors(timed_out: set[int]) -> dict[str, float]:
        measured = Measured()
        fold(items, {}, {}, measured, shards=[(0, 2)], walls=[1000.0], timed_out=timed_out)
        return measured.floors

    assert floors(set()) == {'h.py::hung': 1000.0}
    assert floors({0}) == {'h.py::hung': 2000.0}, 'the id the wall cut asks twice what it ran; f never started'


_TOP_S: Final = 2880 * 60.0  # defq, the longest wall any Ada partition grants


def test_a_timeout_at_the_longest_ceiling_is_final_and_names_the_wall() -> None:
    """Ada 2026-10-26: two ids cut after ~1 day learned 48 h floors and would hold defq 48 h, then retry.

    A wall that is already the most any partition gives cannot be bought again: the cut id is a TIMEOUT
    cell naming the wall, never re-queued; the ids after it never started and still run.
    PLANTED CONTROL: the same cut on a shorter wall re-queues the id, to run at a longer one.
    """
    items = [{'ids': ['h.py::hung', 'h.py::after']}]

    def cut(wall: float) -> tuple[list[list[str]], dict[str, dict], Measured]:
        measured, cells = Measured(), {}
        pending, _, _ = fold(items, {}, cells, measured, shards=[(0, 1)], walls=[wall], timed_out={0}, tops={0: _TOP_S})
        return pending, cells, measured

    pending, cells, _ = cut(_TOP_S + 5)
    assert pending == [['h.py::after']], 'the cut id is not re-queued; the id after it never ran'
    assert cells['h.py::hung']['status'] == 'timeout'
    assert '2880 min' in json.dumps(cells['h.py::hung']), 'the cell names the wall it was cut at'

    pending, cells, measured = cut(720 * 60.0)
    assert pending == [['h.py::hung'], ['h.py::after']], 'a shortq cut gets its retry at a longer wall'
    assert 'h.py::hung' not in cells
    assert measured.floors == {'h.py::hung': 1440 * 60.0}


def test_a_test_cut_at_its_own_wall_is_priced_by_it_and_runs_again_until_the_ceiling(tmp_path: Path) -> None:
    """2026-12-28: cells priced by a case's older settings were cut at 441 s on two heads and never answered."""
    node, wall = 'h.py::dear', ItemWall()

    def cut(bound: float, measured: Measured) -> tuple[list[list[str]], dict[str, dict[str, Any]]]:
        stream = tmp_path / 's.jsonl'
        stream.unlink(missing_ok=True)
        pytest_item._timed_out(str(stream), 0, node, bound)
        with stream.open('a', encoding='utf-8') as out:
            out.write(json.dumps({'item': 0, 'done': 1, 'wall': bound, 'peak_mb': 100.0}) + '\n')
        cells: dict[str, dict[str, Any]] = {}
        pending, killed, _ = fold(
            [{'ids': [node, 'h.py::ok']}], {0: stream.read_text(encoding='utf-8')}, cells, measured, shards=[(0, 1)],
            walls=[bound], wall_ceiling_s=wall.ceiling_s,
        )  # fmt: skip
        assert not killed
        return pending, cells

    measured = Measured(durations={node: 44.1})
    pending, cells = cut(441.0, measured)  # the ids after it of the item are PENDING cells of their own
    assert pending == [[node]]
    assert node not in cells, 'no verdict yet'
    assert wall.bound(max(measured.durations[node], measured.floors[node])) == wall.ceiling_s
    pending, cells = cut(wall.ceiling_s, measured)
    assert pending == []
    assert cells[node]['status'] == 'timeout'


def test_a_timeout_below_the_top_learns_a_floor_held_to_the_top() -> None:
    """Twice what it ran, never past the longest ceiling: 2x beyond it is a guess no partition can host."""
    measured = Measured()
    items = [{'ids': ['h.py::hung']}]
    fold(items, {}, {}, measured, shards=[(0, 1)], walls=[100000.0], timed_out={0}, tops={0: _TOP_S})
    assert measured.floors == {'h.py::hung': _TOP_S}


def test_a_plan_records_the_longest_ceiling_it_could_have_asked() -> None:
    snap = parse_snapshot(IDLE)
    plan = make_plan(1, Cost(seconds=60), snap, cluster=GRANT.cluster(), policy=Policy(), limits=Limits())
    assert plan.top_minutes == 2880


def test_a_timeout_round_prices_its_item_not_the_run() -> None:
    """One hung id among fast ones: the retry wall follows the learned durations, never a run-wide doubling."""
    fake = FakeRunCluster(dies=frozenset({'tests/b.py'}), peak_mb=512.0)
    record = _run(fake)
    first, second = record['rounds']
    assert second['minutes'] < first['minutes'], 'the fast leftovers ask what they were measured to take'
    assert second['mem_mb'] == first['mem_mb'], 'a timeout is not a memory problem'
    assert 'min_minutes' not in json.loads(fake.state), 'no run-wide wall floor is kept'


def test_a_retry_prices_its_unmeasured_file_at_the_measured_siblings_median() -> None:
    """D5: round 0 measured tests/a.py at 2048 MB and nothing of the killed tests/b.py, so b's retry is a's peak.

    PLANTED CONTROL: the same run with the sibling under the floor keeps the floor (the timeout test above).
    """
    record = _run(FakeRunCluster(dies=frozenset({'tests/b.py'})))
    first, second = record['rounds']
    assert (first['mem_mb'], second['mem_mb']) == (1024, 2048 * 1.5), 'a timeout adds nothing; the evidence does'


def test_a_long_item_is_held_to_a_partition_that_allows_it() -> None:
    snap = parse_snapshot(IDLE)

    def plan(seconds: float) -> Plan:
        return make_plan(
            4, Cost(seconds=60), snap, cluster=GRANT.cluster(), policy=Policy(), limits=Limits(), seconds=[seconds] * 4
        )

    assert plan(60).partitions == ('shortq', 'defq')
    assert plan(60).minutes < 60
    long = plan(24 * 3600)
    assert long.minutes >= 24 * 60, 'the item gets the minutes it was measured to take'
    assert long.partitions == ('defq',), 'only a partition whose ceiling holds the wall is named'


def test_round_zero_packs_measured_files_into_one_item() -> None:
    history = {
        'durations': {f'tests/{f}.py::t{n}': 1.0 for f, n in (('a', 1), ('a', 2), ('b', 3), ('b', 4), ('b', 5))},
        'overheads': {'tests/a.py': 7.0, 'tests/b.py': 7.0},
    }
    fake = FakeRunCluster()
    _submit(fake, history=history)
    assert [len(i['ids']) for i in fake.manifests[0]['items']] == [5], 'two files, one start-up'


# -- where a run is, and when it stalls ------------------------------------------------------------------


def _queue(minutes: int, partitions: str, *, pending: int = 3, running: int = 1) -> str:
    rows = [f'RUNNING|None|{partitions}|2026-10-10T09:00:00'] * running
    rows += [f'PENDING|Priority|{partitions}|2026-10-10T09:00:00'] * pending
    return f'2026-10-10T{9 + minutes // 60:02d}:{minutes % 60:02d}:00\n' + '\n'.join(rows) + '\n'


def test_the_queue_says_pending_running_why_and_for_how_long() -> None:
    assert parse_queue(_queue(45, 'shortq,defq')) == (3, 1, ('Priority',), ('shortq', 'defq'), 45.0)
    assert parse_queue('') == (0, 0, (), (), 0.0)


def _held(minutes: int, reason: str, *, running: int = 0) -> Progress:
    """The measured shape, 2026-10-16: 52 tasks pending on *reason*, *running* of them started."""
    text = '2026-10-16T01:00:00\n' + 'RUNNING|None|shortq|2026-10-16T00:00:00\n' * running
    text += f'PENDING|{reason}|shortq,defq|2026-10-16T{(60 - minutes) // 60:02d}:{(60 - minutes) % 60:02d}:00\n' * 52
    pending, run, reasons, partitions, waited = parse_queue(text)
    return Progress(SHA, '7', 52, pending, run, reasons, partitions, waited)


def test_a_job_with_nothing_running_held_by_an_account_limit_past_the_bound_is_returned() -> None:
    """PLANTED CONTROLS: under the bound, with a task running, or pending for priority, it is kept."""
    policy = Policy(stall_minutes=30)
    assert 'AssocGrpMemLimit' in held_by_a_limit(_held(59, 'AssocGrpMemLimit'), policy)
    assert held_by_a_limit(_held(59, 'QOSMaxCpuPerUserLimit'), policy)
    assert held_by_a_limit(_held(10, 'AssocGrpMemLimit'), policy) == ''
    assert held_by_a_limit(_held(59, 'AssocGrpMemLimit', running=1), policy) == ''
    assert held_by_a_limit(_held(59, 'Priority'), policy) == ''
    assert held_by_a_limit(_held(59, 'JobArrayTaskLimit'), policy) == ''


def test_where_counts_queued_running_and_done_then_finished() -> None:
    fake = FakeRunCluster()
    _submit(fake)
    fake.queue = _queue(5, 'shortq,defq', pending=0, running=0)
    shards = json.loads(fake.state)['current']['shards']
    progress = where(SHA, BASE, MACHINE, lambda _g: fake, policy=POLICY)
    assert (progress.pending, progress.running, progress.done, progress.stall) == (0, 0, shards, '')
    assert _gather(fake) is not None
    assert where(SHA, BASE, MACHINE, lambda _g: fake, policy=POLICY).finished


class _NoRowFor(FakeRunCluster):
    """sacct answers for every array task but the planted *lost* shards (2026-12-19: shards 0-1 in no row)."""

    def __init__(self, lost: set[int]) -> None:
        super().__init__()
        self.lost = lost

    def _sacct_rows(self) -> list[str]:
        return [row for row in super()._sacct_rows() if int(row.split('|')[0]) not in self.lost]


def test_where_names_a_shard_no_array_task_answers_for_and_never_counts_it_done() -> None:
    """2026-12-19: 'running 1/9 done 8/9' for hours while shards 0-1 had no job; PLANTED CONTROL: none lost."""
    fake = _NoRowFor({0, 1})
    _submit(fake)
    fake.queue = _queue(5, 'shortq,defq', pending=0, running=0)
    shards = json.loads(fake.state)['current']['shards']
    progress = where(SHA, BASE, MACHINE, lambda _g: fake, policy=POLICY)
    assert progress.missing == (0, 1)
    assert progress.done == shards - 2
    assert 'no job for shard(s) 0,1' in progress.describe()
    control = _NoRowFor(set())
    _submit(control)
    control.queue = fake.queue
    whole = where(SHA, BASE, MACHINE, lambda _g: control, policy=POLICY)
    assert (whole.missing, whole.done) == ((), shards)
    assert 'no job' not in whole.describe()


def test_a_running_shard_accounting_has_no_row_of_yet_is_running_and_not_missing_too() -> None:
    """2026-12-22: 'running 5/5 done -3/5' of a round just started. PLANTED CONTROL: a shard in neither is missing."""
    fake = _NoRowFor({0, 1})
    _submit(fake)
    shards = json.loads(fake.state)['current']['shards']
    fake.queue = '2026-10-10T09:05:00\nRUNNING|None|shortq|2026-10-10T09:00:00|0\n'
    progress = where(SHA, BASE, MACHINE, lambda _g: fake, policy=POLICY)
    assert (progress.running, progress.missing, progress.done) == (1, (1,), shards - 2)


def test_a_pend_past_the_threshold_beside_an_unnamed_idle_partition_names_the_requeue() -> None:
    fake = FakeRunCluster()
    _submit(fake)
    fake.queue = _queue(45, 'shortq')
    progress = where(SHA, BASE, MACHINE, lambda _g: fake, policy=POLICY)
    assert progress.pending == 3
    assert f'scontrol update JobId={progress.job_id} Partition=shortq,defq' in progress.stall
    assert 'defq on' in progress.stall


def test_a_stall_on_every_declared_partition_quotes_slurms_reason_not_capacity() -> None:
    fake = FakeRunCluster()
    _submit(fake)
    fake.queue = _queue(45, 'shortq,defq')
    stall = where(SHA, BASE, MACHINE, lambda _g: fake, policy=POLICY).stall
    assert 'already names every declared partition' in stall
    assert 'Priority' in stall
    assert 'scontrol' not in stall


def test_a_pend_under_the_threshold_is_no_stall() -> None:
    """Planted control: the same queue 10 minutes in is just a queue."""
    fake = FakeRunCluster()
    _submit(fake)
    fake.queue = _queue(10, 'shortq')
    assert where(SHA, BASE, MACHINE, lambda _g: fake, policy=POLICY).stall == ''


# -- gather and gather --wait share one path, on this login node's shell ---------------------------------


def _gather_cli(fake: FakeRunCluster, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[object, list]:

    monkeypatch.setenv(CONFIG_ENV, str(tmp_path / 'machine' / 'config.toml'))
    monkeypatch.setattr(cli, 'load_grants', lambda: MACHINE)
    monkeypatch.setattr(cli, 'submitter', lambda: lambda _g: fake)  # gather: this login node's shell
    slept: list[float] = []

    def sleep(seconds: float) -> None:  # a wait that never settles FAILS here, never hangs the suite
        slept.append(seconds)
        if len(slept) > _POLLS_MAX:
            pytest.fail(f'gather --wait polled {len(slept)} times and never settled')

    monkeypatch.setattr(cli, '_sleep', sleep)
    _submit(fake)
    return cli, slept


#: More polls than any gather --wait scenario here needs; past it the wait is a hang, failed by name.
_POLLS_MAX: Final = 50


def test_gather_wait_polls_until_the_run_has_its_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:

    fake = FakeRunCluster(active=4)  # each poll reads sacct twice: the gather's, then where's per-shard rows
    fake.queue = _queue(3, 'shortq,defq', pending=2, running=2)
    cli, slept = _gather_cli(fake, tmp_path, monkeypatch)
    assert cli.main(['run', 'gather', '--sha', SHA, '--wait', '-o', str(tmp_path / 'out')]) == 0
    assert 'queued 2 for 3 min (Priority) on shortq,defq; running 2 of' in ''.join(capsys.readouterr())
    assert len(slept) == 2, 'two polls saw it running, the third gathered it'
    assert len(list((tmp_path / 'out').iterdir())) == 1


def test_gather_without_wait_says_where_the_run_is_and_exits_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeRunCluster(active=1)
    fake.queue = _queue(3, 'shortq,defq', pending=1, running=0)
    cli, slept = _gather_cli(fake, tmp_path, monkeypatch)
    assert cli.main(['run', 'gather', '--sha', SHA, '-o', str(tmp_path / 'out')]) == PENDING
    assert 'queued 1 for 3 min' in ''.join(capsys.readouterr())
    assert slept == []
    assert cli.main(['run', 'gather', '--sha', SHA, '--wait', '-o', str(tmp_path / 'out')]) == 0


def test_a_job_id_slurm_has_forgotten_is_a_finished_run_for_gather(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PLANTED CONTROL, 2026-10-11: squeue forgets a finished job and refuses its id; that is DONE, not a crash."""
    fake = FakeRunCluster(active=1)
    fake.queue = RuntimeError('ssh exited 1: slurm_load_jobs error: Invalid job id specified')
    cli, _ = _gather_cli(fake, tmp_path, monkeypatch)
    assert cli.main(['run', 'gather', '--sha', SHA, '--wait', '-o', str(tmp_path / 'out')]) == 0
    assert len(list((tmp_path / 'out').iterdir())) == 1


def test_any_other_squeue_failure_still_raises() -> None:
    """The other half of the control: only the forgotten-id refusal reads as finished."""
    fake = FakeRunCluster()
    _submit(fake)
    fake.queue = RuntimeError('ssh exited 1: slurm_load_jobs error: Unable to contact slurm controller')
    with pytest.raises(RuntimeError, match='Unable to contact'):
        where(SHA, BASE, MACHINE, lambda _g: fake, policy=POLICY)


def test_a_red_record_makes_gather_exit_nonzero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Planted control beside the green gather: same path, failing ids, exit 1."""
    cli, _ = _gather_cli(_RedCluster(), tmp_path, monkeypatch)
    assert cli.main(['run', 'gather', '--sha', SHA, '-o', str(tmp_path / 'out')]) == 1


# -- efficiency: measured phases, carried measurements, balanced shards (census 2026-10-11) ----------------


def test_a_kill_is_charged_the_seconds_slurm_says_the_shard_ran_not_its_planned_wall() -> None:
    """Measured 2026-10-11: a shard killed after 7 s was charged its 216-min plan; one id got a 12960 s floor."""
    items = [{'ids': ['a.py::dies', 'a.py::after']}]
    measured = Measured()
    fold(items, {}, {}, measured, shards=[(0, 1)], walls=[7.0])
    assert measured.floors == {'a.py::dies': 7.0}
    planted = Measured()
    fold(items, {}, {}, planted, shards=[(0, 1)], walls=[12960.0])
    assert planted.floors == {'a.py::dies': 12960.0}, 'PLANTED CONTROL: the wall given is the wall charged'


def test_every_round_keeps_slurms_clock_and_the_record_breaks_its_wall_down() -> None:
    record = _run(FakeRunCluster(dies=frozenset({'tests/b.py'})))
    first, second = (r['clock'] for r in record['rounds'])
    assert first['queue_s'] == 60.0, 'median start minus submit'
    assert first['core_s'] == sum(60 + 60 * i for i in range(9))
    assert first['tail_s'] == 540.0 - 300.0, 'the longest task minus the median'
    assert record['prep']['ship'] >= 0
    breakdown = phases(record)
    assert breakdown['retry_s'] == second['wall_s'] + (second['submit'] - first['end'])
    assert breakdown['utilization'] == pytest.approx(
        (first['busy_s'] + second['busy_s']) / (first['core_s'] + second['core_s']), rel=1e-12, abs=0.0
    )
    band = record['rounds'][0]['bands'][0]
    asked = sum((60 + 60 * i) * band['mem_mb'] / 1024 for i in range(*band['shards']))
    assert first['gb_s'] >= asked > 0, 'what every shard asked, for as long as it ran'
    assert breakdown['gb_h'] == pytest.approx((first['gb_s'] + second['gb_s']) / 3600, rel=1e-12, abs=0.0)
    assert describe(breakdown).startswith('phases: wall ')
    assert describe(phases({'prep': {'env': 60}})) == 'phases: prep 1.0 min, no round finished yet'


def test_lpt_refills_the_same_shards_so_the_heavy_items_are_not_neighbors() -> None:
    seconds = [100.0, 90.0, 80.0, 1.0, 1.0, 1.0]
    order, shards = balance(seconds, ((0, 3), (3, 6)))
    loads = [sum(seconds[order[i]] for i in range(a, b)) for a, b in shards]
    assert len(shards) == 2
    assert max(loads) == 170.0, 'LPT: 100 with the three 1 s items, 90 + 80 beside it'
    assert sorted(order) == list(range(6)), 'a permutation: no item lost or doubled'
    balanced = [10.0, 10.0, 10.0, 10.0]
    assert balance([1.0, 1.0, 9.0], ((0, 2), (2, 3))) == ([2, 0, 1], ((0, 1), (1, 3))), 'the longest starts first'
    assert balance(balanced, ((0, 2), (2, 4))) == ([0, 1, 2, 3], ((0, 2), (2, 4))), (
        'PLANTED CONTROL: a refill no faster than the input keeps the input'
    )


def test_a_gathered_record_plans_the_next_submit_of_its_repo_and_no_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Measured 2026-10-11: --history was optional, nobody passed it, and 4441 of 4441 files planned blind."""
    fake = FakeRunCluster()
    cli, _ = _gather_cli(fake, tmp_path, monkeypatch)
    assert cli.main(['run', 'gather', '--sha', SHA, '-o', str(tmp_path / 'out')]) == 0
    assert learned.learned('https://g/r.git')['durations'], 'the record taught its repository'
    assert learned.learned('https://g/other.git') == {}, 'PLANTED CONTROL: another repository learned nothing'
    state = _submit(FakeRunCluster(), history=learned.learned('https://g/r.git'))
    assert state['rounds'][0]['unmeasured'] == []
    assert _submit(FakeRunCluster())['rounds'][0]['unmeasured'] == ['tests/a.py', 'tests/b.py']


def test_a_runs_file_cost_counts_its_tree_and_run_apart_from_its_shared_env() -> None:
    """The home's FILE quota is a supply (user ruling 2026-10-14): a run's file cost is learned like its memory.

    Its env is shared by every run of its key (v1 #1 61252), so it is counted apart: a part asks it only when missing.
    """
    asked: list[str] = []

    def home(command: str, _stdin: object) -> str:
        asked.append(command)
        return '1436\n' if '/runs/' in command else '42827\n'

    state = {'sha': SHA, 'builds': {'env': 'e1', 'native': 'n1'}}
    assert files_made(home, state) == (1436.0, 42827.0)
    assert asked == [
        f'find "$LAB_ROOT"/runs/{SHA} -xdev 2>/dev/null | wc -l',
        'find "$LAB_ROOT"/envs/e1 -xdev 2>/dev/null | wc -l',
    ]
    assert files_made(lambda *_a: '', state) == (0.0, 0.0), 'PLANTED CONTROL: unread is 0, the prior prices it'


def test_history_is_no_flag_and_its_spelling_is_refused_with_the_remedy(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(['run', 'submit', '--sha', SHA, '--repo-url', 'u', '--scope', 'full', '--history', 'r.json.gz'])
    assert 'lab_commons.compute.learned' in capsys.readouterr().err


def test_a_workstation_never_submits_or_gathers_over_ssh(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    """PLANTED CONTROL: the same step on a box with sbatch reaches the local shell (and fails there, not here)."""
    monkeypatch.setattr(cli, 'load_grants', lambda: MACHINE)
    monkeypatch.setattr(cluster_module.shutil, 'which', lambda _name: None)
    assert cli.main(['run', 'gather', '--sha', SHA, '-o', 'out']) == 2
    assert 'no sbatch' in capsys.readouterr().err
    reached: list[str] = []

    def shell(command: str, _stdin: str | None = None, **_kw: object) -> str:
        reached.append(command)
        msg = 'no state here'
        raise RuntimeError(msg)

    monkeypatch.setattr(cluster_module.shutil, 'which', lambda _name: '/usr/bin/sbatch')
    monkeypatch.setattr(cluster_module, 'local_runner', shell)
    assert cli.main(['run', 'gather', '--sha', SHA, '-o', 'out']) == 1, 'it ran here, and here had no run'
    assert reached, 'on a cluster the step runs in this login node shell'


def test_every_item_carries_the_timeout_its_scope_declares() -> None:
    timeouts = {'incremental': 300, 'full': 3000}
    builds = Builds(install='true', env_key='k1', timeout_s=timeouts)
    full, incremental = FakeRunCluster(), FakeRunCluster()
    _launch(RunSpec(sha=SHA, repo_url='u', builds=builds), MACHINE, lambda _g: full, cost=COST, policy=POLICY)
    narrowed = RunSpec(sha=SHA, repo_url='u', builds=builds, only=frozenset({'tests/b.py::t4'}))
    _launch(narrowed, MACHINE, lambda _g: incremental, cost=COST, policy=POLICY)
    assert {i['timeout_s'] for i in full.manifests[0]['items']} == {3000}
    assert {i['timeout_s'] for i in incremental.manifests[0]['items']} == {300}


def test_every_id_carries_a_wall_derived_from_its_measured_duration() -> None:
    builds = Builds(install='true', env_key='k1', item_wall=ItemWall(multiple=10, floor_s=60, unmeasured_s=900))
    history = {'durations': {'tests/a.py::t1': 30.0, 'tests/a.py::t2': 0.1}}
    fake = FakeRunCluster()
    spec = RunSpec(sha=SHA, repo_url='u', builds=builds)
    _launch(spec, MACHINE, lambda _g: fake, cost=COST, policy=POLICY, history=history)
    walls = {n: s for i in fake.manifests[0]['items'] for n, s in i['walls'].items()}
    assert walls['tests/a.py::t1'] == 300, 'ten times its measured 30 s'
    assert walls['tests/a.py::t2'] == 60, 'never under the floor'
    assert {s for n, s in walls.items() if n not in history['durations']} == {900}, 'unmeasured: the declared default'


def test_no_test_runs_longer_than_the_run_allows_however_often_it_was_killed() -> None:
    """2027-01-02: six tests had climbed from 2700 s to a wall of two hours, one kill at a time."""
    history = {'floors': {'tests/a.py::t1': 5400.0}}

    def wall(longest_s: int | None) -> int:
        fake = FakeRunCluster()
        spec = RunSpec(sha=SHA, repo_url='u', builds=Builds(install='true', env_key='k1'), longest_s=longest_s)
        state = _launch(spec, MACHINE, lambda _g: fake, cost=COST, policy=POLICY, history=history)
        walls = {node: s for item in fake.manifests[0]['items'] for node, s in item['walls'].items()}
        assert state['item_wall']['ceiling_s'] == (longest_s or 7200)
        return walls['tests/a.py::t1']

    assert wall(900) == 900
    assert wall(None) == 7200, 'PLANTED CONTROL: a promotion or a person asks for the long ones'


def test_the_run_state_names_the_build_directories_it_runs_in() -> None:
    """Retention ties ``<root>/envs/<key>`` and ``<root>/native/<key>`` to a run only through these keys."""
    builds = Builds(install='true', env_key='k1', native_key='n1')
    fake = FakeRunCluster()
    state = _launch(RunSpec(sha=SHA, repo_url='u', builds=builds), MACHINE, lambda _g: fake, cost=COST, policy=POLICY)
    assert state['builds'] == {'env': 'k1', 'native': 'n1'}


class _AdaRounds(FakeRunCluster):
    """sacct answers PER JOB ID, as Ada did for 18f128d on 2026-10-12: r0 and r1 OUT_OF_MEMORY, r2 COMPLETED."""

    STATES: ClassVar[dict[str, str]] = {'4243': 'OUT_OF_MEMORY', '4244': 'OUT_OF_MEMORY', '4245': 'COMPLETED'}

    def __call__(self, command: str, stdin: str | None = None) -> str:
        if command.startswith('sacct '):
            self.calls.append((command, stdin))
            job = command.split(' -j ')[1].split(maxsplit=1)[0]
            row = f'{self.STATES[job]}|2026-10-12T16:25:27|2026-10-12T16:25:39|2026-10-12T16:26:08|29|1'
            return ''.join(f'{job}_{i}|{row}\n' for i in range(9))
        return super().__call__(command, stdin)


def test_two_out_of_memory_rounds_then_a_completed_one_is_gathered_from_the_latest_job() -> None:
    """THE ADA RUN OF 2026-10-12: the record comes from r2, and only the CURRENT round's job is ever asked about.

    sacct, never squeue, decides a round: a job squeue has forgotten is finished, not running.
    """
    fake = _AdaRounds(dies=frozenset({'tests/b.py'}), kills=2, peak_mb=512.0)
    record = _run(fake)
    # r1 splits the killed item at its ask; r2 grows only the lone t4 killed alone -- and the fake
    # numbers a round's jobs by its manifest
    assert list(dict.fromkeys(record['job_ids'])) == ['4243', '4244', '4245']
    first, second, third = record['rounds']
    assert (second['mem_mb'], third['mem_mb']) == (first['mem_mb'], 2 * first['mem_mb'])
    assert [band['mem_mb'] for band in third['bands']] == [2 * first['mem_mb']]
    assert all(_words(record['cells'])[f'tests/b.py::t{n}'] == 'ok' for n in (3, 4, 5)), 'r2 results gathered'
    asked = [c.split(' -j ')[1].split()[0] for c, _ in fake.calls if c.startswith('sacct ')]
    assert list(dict.fromkeys(asked)) == ['4243', '4244', '4245'], 'each gather asks sacct about the current round only'
    # 4242: the prep job, whose own submit asks squeue about the last prep of its keys
    rounds = [c for c, _ in fake.calls if 'squeue' in c and ' -j 4242 ' not in c and 'prep.sbatch' not in c]
    assert not any(' -j ' in c for c in rounds), 'squeue decides no round in a gather'


def _build_cli(monkeypatch: pytest.MonkeyPatch, fake: FakeRunCluster) -> None:
    monkeypatch.setattr(cli, 'load_grants', lambda: MACHINE)
    monkeypatch.setattr(cli, 'submitter', lambda: lambda _g: fake)
    monkeypatch.setattr(cli, 'builds_at', lambda *_a, **_k: Builds(install='true', env_key='k1'))
    monkeypatch.setattr(cli, 'own_grants', lambda machine: list(machine.grants))


def test_run_build_builds_the_artifact_and_names_the_job_lines(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeRunCluster()
    _build_cli(monkeypatch, fake)
    built = []
    monkeypatch.setattr(cli, 'build_artifact', lambda spec, *_a: built.append(spec.sha) or f'/r/artifacts/{SHA}.tar.gz')
    assert cli.main(['run', 'build', '--sha', SHA, '--repo-url', 'u']) == 0
    out = capsys.readouterr().out
    assert built == [SHA]
    assert f'sha = "{SHA}"' in out
    assert 'artifact = "tarball"' in out
    assert '/tree' not in out, 'a job never runs in a test run tree'
    assert not fake.manifests


def test_a_failed_run_build_is_inconclusive(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _build_cli(monkeypatch, FakeRunCluster(build_fails=True))
    monkeypatch.setattr(artifact, 'in_job', lambda script, run, _grant, **_asked: run(script, None))
    assert cli.main(['run', 'build', '--sha', SHA, '--repo-url', 'u']) == 3
    assert 'could not find `cargo`' in capsys.readouterr().err


# -- carried cells (dev_lab.dev.forgecarry) ------------------------------------------------------

A_SHA = 'a' * 40
OK_CELL: dict[str, object] = {'status': 'ok', 'evidence': 'observed'}
RED_CELL: dict[str, object] = {
    'status': 'rejected',
    'evidence': 'observed',
    'reason': {'kind': 'assertion', 'text': 'x'},
}


def test_carried_ids_are_never_submitted_and_the_record_names_their_origin() -> None:
    fake, envs = FakeRunCluster(), []

    def carry(env: str) -> dict[str, tuple[dict[str, object], str, str]]:
        envs.append(env)
        return {
            'tests/a.py::t1': (OK_CELL, A_SHA, A_SHA),
            'tests/a.py::t2': (RED_CELL, A_SHA, A_SHA),
            'x::y': (OK_CELL, A_SHA, A_SHA),
        }

    record = _run(fake, carry=carry)
    assert envs == ['e0ffee0123456789'], 'the carry is asked for the env the build reported'
    submitted = {node for item in fake.manifests[0]['items'] for node in item['ids']}
    assert submitted == {'tests/b.py::t3', 'tests/b.py::t4', 'tests/b.py::t5'}
    assert record['carried'] == {'tests/a.py::t1': A_SHA, 'tests/a.py::t2': A_SHA}, 'an id not collected is not taken'
    assert _words(record['cells'])['tests/a.py::t2'] == 'rejected', 'a carried red stays red'
    assert record['scope'] == FULL, 'a carried run is still the full suite'


def test_a_run_whose_every_id_is_carried_writes_its_record_without_a_job() -> None:
    fake = FakeRunCluster()
    ids = ['tests/a.py::t1', 'tests/a.py::t2', 'tests/b.py::t3', 'tests/b.py::t4', 'tests/b.py::t5']
    state = _submit(fake, carry=lambda _env: dict.fromkeys(ids, (OK_CELL, A_SHA, A_SHA)))
    assert not fake.manifests, 'nothing was submitted'
    assert state['rounds'] == []
    assert _gather(fake) == state['record']


def _bounds(*, only: list[str] | None = None, awaiting: Sequence[tuple[str, float]] = (('a', 300.0),)) -> dict:
    said = {'awaiting-0': 't::long\nt::short\n', 'awaiting-1': 't::long\nt::map\n'}
    return bounds_of({'prep_job': {'awaiting': awaiting, 'only': only}}, said)


def test_each_marker_bounds_its_own_ids_and_the_least_bound_holds() -> None:
    assert _bounds() == {'t::long': 300.0, 't::short': 300.0}
    both = _bounds(awaiting=(('a', 300.0), ('b', 900.0)))
    assert both == {'t::long': 300.0, 't::short': 300.0, 't::map': 900.0}
    assert _bounds(only=['t::long']) == {'t::short': 300.0}, 'named, it runs'
    assert _bounds(only=['t']) == _bounds(), 'its file named is not the id named'
    assert _bounds(awaiting=()) == {}, 'a run that sets nothing aside runs all'


def test_a_bounded_id_is_set_aside_by_its_own_learned_time_and_any_other_runs() -> None:
    learned = {'t::long': 900.0, 't::short': 20.0, 't::judged': 5000.0}
    bounded = dict.fromkeys(['t::long', 't::short', 't::new'], 300.0)
    assert set_aside(learned, bounded) == {'t::long': 900.0}, 'a short one runs, and a new one runs to learn its time'


def test_a_finished_run_outweighs_the_floor_a_kill_left() -> None:
    """2027-01-01: a cell of 9 s stood at a floor of 14,400 s, left by the kill of the item it was in."""
    fake = FakeRunCluster()
    fake.awaiting = ('tests/a.py::t1', 'tests/a.py::t2')
    floors = {'tests/a.py::t1': 14400.0, 'tests/a.py::t2': 14400.0}
    history = {'durations': {'tests/a.py::t1': 9.0}, 'floors': floors}
    record = _run(fake, awaiting=(('awaits', 300.0),), history=history)
    assert record['awaiting'] == {'tests/a.py::t2': 14400.0}, 'PLANTED CONTROL: one that never finished is set aside'
    assert _words(record['cells'])['tests/a.py::t1'] == 'ok', 'it ran, and the gather did not take the old floor'


def test_a_set_aside_id_is_never_submitted_and_the_record_counts_it_apart() -> None:
    fake = FakeRunCluster()
    fake.awaiting = ('tests/a.py::t1', 'tests/a.py::t2', 'tests/b.py::t3')
    history = {'durations': {'tests/a.py::t1': 900.0, 'tests/a.py::t2': 900.0}}
    carry = {'tests/a.py::t2': (OK_CELL, A_SHA, A_SHA)}
    record = _run(fake, awaiting=(('awaits', 300.0),), history=history, carry=lambda _env: carry)
    submitted = {node for item in fake.manifests[0]['items'] for node in item['ids']}
    assert submitted == {'tests/b.py::t3', 'tests/b.py::t4', 'tests/b.py::t5'}
    assert record['awaiting'] == {'tests/a.py::t1': 900.0}
    assert 'tests/a.py::t1' not in record['cells'], 'not run is never an answer'
    assert record['carried'] == {'tests/a.py::t2': A_SHA}, 'an answer an earlier run holds still stands'


def test_an_untimed_id_awaiting_its_reference_is_cut_at_the_bound_and_set_aside_not_red() -> None:
    """2026-12-30: a map of 486 points no reference judges ran five rounds, for 4 core hours, and stood unanswered."""
    fake = FakeRunCluster()
    fake.awaiting = ('tests/a.py::t1', 'tests/a.py::t2')
    state = _submit(fake, awaiting=(('awaits', 300.0),))
    walls = {node: s for item in fake.manifests[0]['items'] for node, s in item['walls'].items()}
    assert walls['tests/a.py::t1'] == 300
    assert walls['tests/b.py::t3'] > 300, 'PLANTED CONTROL: a judged test keeps its wall'
    assert state['bounded'] == {'tests/a.py::t1': 300.0, 'tests/a.py::t2': 300.0}
    streams = fake._streams().splitlines()
    said = [n for n, line in enumerate(streams) if '"tests/a.py::t1"' in line]
    cut = {'id': 'tests/a.py::t1', 'status': 'timeout', 'reason': {'kind': 'timeout', 'text': 'cut'}, 'bound_s': 300.0}
    streams[said[0]] = json.dumps(cut)
    fake._streams = lambda: '\n'.join(streams) + '\n'
    record = _gather(fake)
    assert record is not None, 'no further round'
    assert len(fake.manifests) == 1, 'and never tried again'
    assert record['awaiting'] == {'tests/a.py::t1': 600.0}
    assert 'tests/a.py::t1' not in record['cells'], 'not run is never a red'
    assert _words(record['cells'])['tests/a.py::t2'] == 'ok', 'a short one is answered'


def test_the_writer_writes_every_key_the_reader_requires() -> None:
    """The state :func:`submit_run` writes holds every :data:`STATE_KEYS`, so the reader may fill none."""
    fake = FakeRunCluster()
    _submit(fake)
    assert json.loads(fake.state).keys() >= STATE_KEYS


def test_two_parts_of_one_sha_are_two_runs_with_two_states_and_two_job_names() -> None:
    """Two parts of one sha never share a run state or a job name.

    Measured on Ada 2026-10-17: the femm part of a sha whose base part ran there found BASE's state at
    ``<root>/runs/<sha>``, took it as its own submission, settled it into a base record and never ran a job.
    """
    fake = FakeRunCluster()
    _submit(fake)
    with pytest.raises(RuntimeError, match='no run'):
        load_state(SHA, 'femm', MACHINE, {GRANT.account: fake})
    state, _ = load_state(SHA, BASE, MACHINE, {GRANT.account: fake})
    assert state['platform'] == BASE
    assert any(f'--job-name=run-{SHA[:12]}-{BASE}' in s for s in fake.scripts), (
        'the job name names its part, so another part of the sha never reads it as an orphan'
    )


def test_a_superseded_run_holds_its_folded_rounds_and_every_id_its_last_round_streamed() -> None:
    fake = FakeRunCluster(dies=frozenset({'tests/b.py'}), kills=5)
    state = _submit(fake)
    held = held_cells(json.loads(fake.state), fake)
    assert held == {
        'tests/a.py::t1': (OK_CELL, SHA),
        'tests/a.py::t2': (OK_CELL, SHA),
        'tests/b.py::t3': (OK_CELL, SHA),
    }, 'the killed item kept what it streamed; the handed id is not a cell'
    assert state['sha'] == SHA
    assert run_shas(MACHINE, {GRANT.account: lambda _c, _s: f'/r/runs/{SHA}/{BASE}/state.json\n'}, BASE) == [SHA]


def test_the_build_facts_report_the_key_and_the_resolved_list_of_one_reading() -> None:
    """The facts line is run for real: both facts parse, and they describe ONE environment (envkey.env_record).

    PLANTED CONTROL: the key recomputed over the reported list is the reported key.
    """
    assert '"' not in shell._ENV_FACTS, 'it runs inside python -c "..."'
    out = subprocess.run(
        [sys.executable, '-c', shell._ENV_FACTS], capture_output=True, text=True, encoding='utf-8', check=True
    ).stdout
    told = shell.facts('@@@ facts\nenv=' + out)
    resolved = json.loads(told['resolved'])
    assert told['env'] == env_key(resolved)
    assert any(line.startswith('lab-commons==') for line in resolved)


def test_each_repository_fetches_into_its_own_cache_whose_origin_is_that_repository() -> None:
    url = 'https://github.com/family/numerics-lab.git'
    cache = cache_dir(url)
    assert cache.startswith(f'{ROOT}/cache/git/family-numerics-lab-'), cache
    assert cache.endswith('.git'), cache
    spec = RunSpec(sha=SHA, repo_url=url, builds=Builds(install='true', env_key='k1'))
    script = fetch_script(spec)
    assert f'{ROOT}/cache.git' not in script, 'the shared cache is retired'
    assert f'git -C {cache} remote add origin {url}' in script
    assert f'git -C {cache} remote set-url origin {url}' in script, 'a cache never keeps a stale origin'
    assert f'git -C {cache} fetch -q --prune origin "+refs/heads/*:refs/remotes/origin/*"' in script
    assert f'update-ref refs/lab-ci/{SHA} {SHA}' in script, "a shipped pack is named inside its repo's cache"
    assert f'git -C {cache} worktree add' in build_script(spec), "a tree is a worktree of its repository's cache"


def test_concurrent_preps_on_one_cache_wait_for_each_other_instead_of_failing() -> None:
    """v1 #442: half the prep jobs exited 1 in 1-13 s, on every node, for every part.

    Every part of every sha fetches into ONE cache per repository; two concurrent ``git fetch --prune`` (or
    ``remote set-url``, or ``worktree add`` of a sha's shared tree) collide on git's ref and config locks, and the
    unguarded heads fetch under ``set -e`` ended the fetch step before its have/missing verdict.
    """
    spec = RunSpec(sha=SHA, repo_url='https://g/r.git', builds=Builds(install='true', env_key='k1'))
    cache = cache_dir(spec.repo_url)
    lock = f'exec 7> {cache}.lock; flock 7'
    fetch = fetch_script(spec).splitlines()
    assert lock in fetch, 'one cache, one writer at a time'
    first_git = min(i for i, line in enumerate(fetch) if f'git -C {cache}' in line or 'git init' in line)
    assert fetch.index(lock) < first_git, 'the lock is taken before the cache is touched'
    heads = next(line for line in fetch if 'refs/remotes/origin/*' in line)
    assert heads.endswith('|| true'), 'a failed heads fetch falls through to the sha fetch, the pack and the verdict'
    add = next(line for line in build_script(spec).splitlines() if 'worktree add' in line)
    assert lock in add, 'two parts of one sha add their shared tree once, never both'


def test_a_failed_fetch_names_what_git_said() -> None:
    fake = FakeRunCluster(have=False, fetch_error="error: cannot lock ref 'refs/remotes/origin/main'\n")
    with pytest.raises(RuntimeError, match=r"(?s)not on https://g/r\.git.*cannot lock ref 'refs/remotes/origin/main'"):
        _launch(
            RunSpec(sha=SHA, repo_url='https://g/r.git', builds=Builds(install='true', env_key='k1')),
            Machine(session=None, grants=(GRANT,)),
            lambda _g: fake,
            cost=Cost(),
            policy=Policy(),
        )


def test_two_repositories_never_share_a_cache() -> None:
    urls = ('https://g/a/consumer-studio.git', 'https://g/a/numerics-lab.git', 'https://h/a/numerics-lab.git', 'u')
    assert len({cache_dir(u) for u in urls}) == len(urls)
    assert cache_dir(urls[1]) == cache_dir(urls[1]), 'deterministic'


def test_the_build_checks_out_submodules_from_their_own_caches_never_the_shared_update() -> None:
    script = shell.build_script(
        RunSpec(sha='a' * 40, repo_url='https://h/o/r.git', builds=Builds(install='true', env_key='k1'))
    )
    assert 'git submodule update' not in script, 'PLANTED CONTROL: the update wrote into the parent cache'
    worktree, subs, env = (script.index(s) for s in ('worktree add -q --detach', 'lc_subs "$PWD"', 'uv venv'))
    assert worktree < subs < env, 'submodules land after the tree and before the env build reads a path dep'


def _git(*args: str | Path, cwd: Path | None = None) -> str:
    done = subprocess.run(
        [shell._GIT, *map(str, args)], cwd=cwd, capture_output=True, text=True, encoding='utf-8', check=True
    )
    return done.stdout.strip()


def _commit(work: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (work / name).write_text(text, encoding='utf-8')
    _git('add', '.', cwd=work)
    _git('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'c', '--allow-empty', cwd=work)


def _planted(tmp_path: Path) -> tuple[str, Path]:
    """``top.git`` pins ``../mid.git`` (relative), which pins ``../leaf.git``: two levels, both bare remotes."""
    remotes = tmp_path / 'remotes'
    urls = {name: (remotes / f'{name}.git').as_posix() for name in ('leaf', 'mid', 'top')}
    for name, child in (('leaf', None), ('mid', 'leaf'), ('top', 'mid')):
        work = tmp_path / 'work' / name
        _git('init', '-q', '-b', 'main', work)
        _git('remote', 'add', 'origin', urls[name], cwd=work)  # a relative URL resolves against it
        _commit(work, {f'{name}.txt': name})
        if child:
            _git('-c', 'protocol.file.allow=always', 'submodule', 'add', '-q', f'../{child}.git', child, cwd=work)
            _commit(work, {})
        _git('clone', '-q', '--bare', work, urls[name])
    tree = tmp_path / 'tree'
    _git('clone', '-q', urls['top'], tree)
    return urls['top'], tree


def test_a_tree_gets_every_submodule_recursively_each_from_its_own_cache(tmp_path: Path) -> None:
    top, tree = _planted(tmp_path)
    home = tmp_path / 'home'
    home.mkdir()
    command = '\n'.join(['set -eo pipefail', f'cd {tree.as_posix()}', *shell.submodules_script(top)])
    env = {
        **os.environ,
        'HOME': home.as_posix(),
        'LAB_ROOT': home.as_posix(),
        'GIT_CONFIG_PARAMETERS': "'protocol.file.allow=always'",
    }
    for attempt in ('first', 'reused'):
        done = subprocess.run(
            [bash_executable(), '-c', command], capture_output=True, text=True, encoding='utf-8', env=env, check=False
        )
        assert done.returncode == 0, (attempt, done.stdout, done.stderr)
        assert (tree / 'mid' / 'mid.txt').is_file(), attempt
        assert (tree / 'mid' / 'leaf' / 'leaf.txt').is_file(), f'{attempt}: recursive'
    for name in ('mid', 'leaf'):
        url = top.replace('top.git', f'{name}.git')
        assert Path(shell.cache_dir(url).replace('"$LAB_ROOT"', home.as_posix())).is_dir(), f'{name} has cache_dir'
    assert not (Path(top) / 'modules').exists(), 'nothing written into the parent repository'
    pinned = _git('ls-tree', 'HEAD', 'mid', cwd=tree).split()[2]
    assert _git('rev-parse', 'HEAD', cwd=tree / 'mid') == pinned, 'the checkout is the recorded gitlink'


def test_a_run_that_cannot_be_gathered_has_its_live_jobs_cancelled_before_it_is_dropped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Ada 2026-10-20: a run dropped as "cannot be gathered" left its arrays queued, holding QOS submit slots.

    The drop cancels every job of the run Slurm still holds. PLANTED CONTROL: a run still pending cancels nothing.
    """
    asked: list[str] = []

    def runner(command: str, _stdin: object) -> str:
        asked.append(command)
        return '1000003\n' if command.startswith('squeue') else ''

    machine = Machine(session=None, grants=(GRANT,))
    sha = 'a' * 40

    def unreadable(*_a: object, **_k: object) -> None:
        msg = 'ssh exited 1: scontrol: error: something else'
        raise RuntimeError(msg)

    monkeypatch.setattr(watch, 'gather_run', unreadable)
    args = ([sha], machine, lambda _grant: runner, Config(), tmp_path)
    assert watch.settle(*args, part='base', sleep=None) == 1
    assert 'scancel 1000003' in asked, 'a dropped run leaves no live job'

    asked.clear()
    monkeypatch.setattr(watch, 'gather_run', lambda *_a, **_k: None)
    monkeypatch.setattr(watch, 'where', lambda *_a, **_k: SimpleNamespace(describe=lambda: 'pending'))
    assert watch.settle(*args, part='base', sleep=None) == PENDING
    assert not any(command.startswith('scancel') for command in asked), asked


def test_a_cancelled_run_scancels_every_band_of_every_round_it_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ada 2026-10-21: a superseded run leaves NO job -- every band of every round, the forge's ids, squeue's by name.

    PLANTED CONTROL: a run with no state and nothing held by name runs no ``scancel`` at all.
    """
    asked: list[str] = []
    held = ['9000\n']

    def runner(command: str, _stdin: object) -> str:
        asked.append(command)
        return held[0] if command.startswith('squeue') else ''

    rounds = {'rounds': [{'job_ids': ['100', '101']}, {'job_ids': ['200', '201']}]}
    monkeypatch.setattr(run_module, 'load_state', lambda *_a, **_k: (rounds, runner))
    machine = Machine(session=None, grants=(GRANT,))
    ids = run_module.cancel_run('a' * 40, 'base', machine, lambda _grant: runner, also=('300',))
    assert ids == ['100', '101', '200', '201', '300', '9000']
    assert f'scancel {" ".join(ids)}' in asked

    asked.clear()
    held[0] = ''
    monkeypatch.setattr(run_module, 'load_state', lambda *_a, **_k: ({'rounds': []}, runner))
    assert run_module.cancel_run('a' * 40, 'base', machine, lambda _grant: runner) == []
    assert not any(command.startswith('scancel') for command in asked), asked


class _QosFull(FakeRunCluster):
    """The cluster refuses the SECOND ``sbatch`` of a round on the per-user QOS submit limit (Ada 2026-10-21)."""

    def __call__(self, command: str, stdin: str | None = None) -> str:
        if 'sbatch' in command and len(_sbatched(self)) == 1:
            self.calls.append((command, stdin))
            msg = f'bash exited 1: sbatch: error: {SUBMIT_LIMIT} (Job violates accounting/QOS policy)'
            raise RuntimeError(msg)
        return super().__call__(command, stdin)


def test_withdrawing_a_superseded_run_scancels_only_its_pending_tasks_and_names_the_started(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """NEWEST-HEAD-ONLY (user ruling 2026-10-22): ``scancel --state=PENDING``, never a bare ``scancel``.

    PLANTED CONTROL: a run with no state and nothing held by name runs no ``scancel`` and reports nothing started.
    """
    asked: list[str] = []
    held = {'squeue -h --me -n run-aaaaaaaaaaaa-base -o %F': '9000\n'}

    def runner(command: str, _stdin: object) -> str:
        asked.append(command)
        if ' -t ' in command:
            return '100\n' if held else ''
        return held.get(command, '')

    monkeypatch.setattr(run_module, 'load_state', lambda *_a, **_k: ({'rounds': [{'job_ids': ['100']}]}, runner))
    machine = Machine(session=None, grants=(GRANT,))
    assert run_module.withdraw_pending('a' * 40, 'base', machine, lambda _grant: runner) == ['100']
    scancels = [command for command in asked if command.startswith('scancel')]
    assert scancels == ['scancel --state=PENDING 100 9000'], 'a started task is never cancelled for supersession'

    asked.clear()
    held.clear()
    monkeypatch.setattr(run_module, 'load_state', lambda *_a, **_k: ({'rounds': []}, runner))
    assert run_module.withdraw_pending('a' * 40, 'base', machine, lambda _grant: runner) == []
    assert not any(command.startswith('scancel') for command in asked), asked


def test_a_first_round_refused_on_the_qos_submit_limit_is_no_room_and_its_queued_band_is_cancelled() -> None:
    """A per-user QOS submit refusal is CAPACITY: :class:`NoRoom` (released open), never a stuck ``bash exited 1``.

    Ada 2026-10-21: one account's run hit the QOS submit limit and alarmed "cannot advance" every tick, holding
    its claim while four other grants had headroom. The band already queued is cancelled, so the refused
    round holds no submit slot. PLANTED CONTROL: :func:`test_each_memory_class_is_its_own_array_at_its_own_files_peak`
    -- the same two bands with room submit both.
    """
    learned.learn_peaks('https://g/r.git', {'tests/a.py': 20480.0, 'tests/b.py': 512.0}, ended='exit')
    fake = _QosFull()
    with pytest.raises(NoRoom, match=SUBMIT_LIMIT):
        _submit(fake, history=learned.learned('https://g/r.git'))
    assert len(_sbatched(fake)) == 2
    assert any(command.startswith('scancel') and '4243' in command for command, _ in fake.calls), fake.calls


def test_the_bands_of_a_round_share_one_qos_submit_room() -> None:
    """Each memory band was planned against the WHOLE submit room, so two bands asked more than the QOS takes.

    Planted: 99 of the ``free`` QOS's 100 submits queued, two bands of one shard each. One fits, two do not:
    the round is NoRoom before any ``sbatch``. PLANTED CONTROL: the same bands at 98 queued submit both.
    """
    learned.learn_peaks('https://g/r.git', {'tests/a.py': 20480.0, 'tests/b.py': 512.0}, ended='exit')
    full = FakeRunCluster(held='@@@ queued\n' + 'free\n' * 99)
    with pytest.raises(NoRoom):
        _submit(full, history=learned.learned('https://g/r.git'))
    assert _sbatched(full) == [], 'nothing queued past the limit'
    room = FakeRunCluster(held='@@@ queued\n' + 'free\n' * 98)
    _submit(room, history=learned.learned('https://g/r.git'))
    assert len(_sbatched(room)) == 2


class _RetryQosFull(FakeRunCluster):
    """Every ``sbatch`` after round 0 is refused on the per-user QOS submit limit while :attr:`full` holds."""

    full = False

    def __call__(self, command: str, stdin: str | None = None) -> str:
        if 'sbatch' in command and self.full:
            self.calls.append((command, stdin))
            msg = f'bash exited 1: sbatch: error: {SUBMIT_LIMIT} (Job violates accounting/QOS policy)'
            raise RuntimeError(msg)
        return super().__call__(command, stdin)


def _gather_at(fake: FakeRunCluster, minute: float) -> dict | None:
    return gather_run(SHA, BASE, MACHINE, lambda _g: fake, cost=COST, policy=POLICY, now=lambda: 60.0 * minute)


def test_a_retry_round_refused_on_the_qos_submit_limit_waits_in_flight_and_submits_when_the_room_returns() -> None:
    """A QOS submit refusal at ANY round is capacity: a refused retry round leaves the run in flight.

    Ada 2026-10-21 (a downstream run): 42 items ran ~6 h, the retry round hit ``QOSMaxSubmitJobPerUserLimit``,
    and the run settled "ended without a record".

    PLANTED CONTROL: the same refusal lifted at the next tick submits the round and the record keeps every cell.
    """
    fake = _RetryQosFull(dies=frozenset({'tests/b.py'}))
    _submit(fake)
    fake.full = True
    assert _gather_at(fake, 0) is None, 'a refused retry is pending, never a raise that settles the run'
    state = json.loads(fake.state)
    assert 'record' not in state
    assert _words(state['cells'])['tests/b.py::t3'] == 'ok', 'what round 0 finished is kept'
    assert _gather_at(fake, 1) is None, 'still no room: still waiting'
    assert len(json.loads(fake.state)['rounds']) == 1
    fake.full = False
    assert _gather_at(fake, 2) is None, 'the room came back: round 1 is out'
    assert len(json.loads(fake.state)['rounds']) == 2
    record = _gather_at(fake, 3)
    assert record is not None
    assert set(_words(record['cells']).values()) == {'ok'}


def test_a_retry_round_that_never_finds_room_settles_with_what_ran_and_names_the_unrun() -> None:
    """Past ``policy.stall_minutes`` with no room, the record carries round 0's cells and the waiting ids as unrun.

    PLANTED CONTROL: one minute short of the bound the run is still pending.
    """
    fake = _RetryQosFull(dies=frozenset({'tests/b.py'}))
    _submit(fake)
    fake.full = True
    assert _gather_at(fake, 0) is None
    assert _gather_at(fake, POLICY.stall_minutes - 1) is None
    record = _gather_at(fake, POLICY.stall_minutes)
    assert record is not None, 'a record of what DID run, never "no record"'
    words = _words(record['cells'])
    assert words['tests/b.py::t3'] == 'ok'
    assert [words[f'tests/b.py::t{n}'] for n in (4, 5)] == ['infra', 'infra']
    assert _whys(record['cells'])['tests/b.py::t4'].startswith('never ran: no submit room')


def test_a_job_slurm_no_longer_holds_does_not_stop_a_withdrawal(monkeypatch: pytest.MonkeyPatch) -> None:
    """A job Slurm no longer holds is the state a withdrawal or a cancel asks for (Ada 2026-10-23).

    A recorded round's job had finished, ``scancel`` named it ``Invalid job id`` and exited 1,
    so the superseded run never withdrew and every newer integration head waited behind it.

    PLANTED CONTROL: any other ``scancel`` refusal still raises.
    """
    refusal = ['scancel: error: Kill job error on job id 100: Invalid job id specified']

    def runner(command: str, _stdin: object) -> str:
        if command.startswith('scancel'):
            raise RuntimeError('bash exited 1: ' + '\n'.join(refusal))
        return ''

    monkeypatch.setattr(run_module, 'load_state', lambda *_a, **_k: ({'rounds': [{'job_ids': ['100']}]}, runner))
    machine = Machine(session=None, grants=(GRANT,))
    assert run_module.withdraw_pending('a' * 40, 'base', machine, lambda _grant: runner) == []
    assert run_module.cancel_run('a' * 40, 'base', machine, lambda _grant: runner) == ['100']

    refusal[:] = ['scancel: error: Kill job error on job id 100: Access/permission denied']
    with pytest.raises(RuntimeError, match='permission denied'):
        run_module.withdraw_pending('a' * 40, 'base', machine, lambda _grant: runner)


def test_a_file_whose_item_was_killed_keeps_growing_though_a_sibling_item_finished() -> None:
    """Ada 2026-10-24: the finished sibling reset the killed file's growth, so it only ever doubled from 1."""
    items = [{'ids': ['tests/f.py::a']}, {'ids': ['tests/f.py::b']}]
    cells = {'tests/f.py::b': {}}
    grown = {'tests/f.py::a': 2.0}
    after = grown_after(items, cells, {0: 0, 1: 1}, {0: 'OUT_OF_MEMORY', 1: 'COMPLETED'}, grown, oom=True)
    assert after == {'tests/f.py::a': 4.0}
    assert grown_after(items[1:], cells, {0: 1}, {1: 'COMPLETED'}, {'tests/f.py::b': 2.0}, oom=False) == {}, (
        'PLANTED CONTROL: an id no kill cut this round is back at its peak'
    )


def test_a_file_whose_kill_taught_its_grown_floor_is_not_grown_again() -> None:
    """Ada 2026-10-16: a read grown twice re-asked a 20 GB kill at 120 GB. The taught floor IS the growth."""
    items = [{'ids': ['tests/f.py::a']}, {'ids': ['tests/g.py::a']}]
    states = {0: 'OUT_OF_MEMORY', 1: 'OUT_OF_MEMORY'}
    after = grown_after(items, {}, {0: 0, 1: 1}, states, {'tests/f.py::a': 2.0}, oom=True, taught={'tests/f.py'})
    assert after == {'tests/g.py::a': 2.0}, 'f was taught read x growth; g, killed with no read, grows'


def test_an_oom_grows_no_id_of_a_multi_id_item() -> None:
    """A multi-id item's kill grows nothing (it is split); a one-id item's kill grows its id."""
    items = [{'ids': ['tests/f.py::a', 'tests/f.py::b']}, {'ids': ['tests/g.py::a']}]
    states = {0: 'OUT_OF_MEMORY', 1: 'OUT_OF_MEMORY'}
    after = grown_after(items, {}, {0: 0, 1: 1}, states, {}, oom=True)
    assert after == {'tests/g.py::a': OOM_GROWTH}


def test_only_a_lone_id_killed_for_memory_counts_an_oom_round() -> None:
    """A lone id whose shard FAILED (or was forgotten) in an OOM round was not killed for memory: it counts nothing.

    PLANTED CONTROL: the same id in an OUT_OF_MEMORY shard counts one round.
    """
    items = [{'ids': ['tests/f.py::a']}, {'ids': ['tests/g.py::a']}]
    pending = [['tests/f.py::a'], ['tests/g.py::a']]
    state: dict = {'cells': {}}
    kept = oom_bounded(pending, items, state, shard_of={0: 0, 1: 1}, states={0: 'OUT_OF_MEMORY', 1: 'FAILED'})
    assert kept == pending
    assert state['oom_lost'] == {'tests/f.py::a': 1}, 'a FAILED shard is no memory kill'
    oom_bounded(pending, items, state, shard_of={0: 0, 1: 1}, states={0: 'OUT_OF_MEMORY'})
    assert state['oom_lost'] == {'tests/f.py::a': 2}, 'a shard with no state is no memory kill'
