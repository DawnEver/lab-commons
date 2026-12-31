"""A part whose items are not pytest ids: ``RunSpec.entry`` runs each item, ``RunSpec.items`` lists them in the prep.

dev-lab runs cargo on the cluster this way (``dev_lab.dev.cargostep``): one item per workspace x command, each
returning ``{'exit': code, 'node': ...}``. The gather reads each item as a cell named by its node.
"""

from __future__ import annotations

import importlib
import json
import shutil
import subprocess
import sys
import types
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from test_hpc_prep import _BUILDING, _login_text
from test_hpc_run import COST, MACHINE, POLICY, SHA, FakeRunCluster

from lab_commons.hpc import pytest_item
from lab_commons.hpc.builds import Builds
from lab_commons.hpc.gather import gather_run
from lab_commons.hpc.prep import prep_dir
from lab_commons.hpc.run import submit_run
from lab_commons.hpc.shell import ENTRY_MODULE, TASK_CARGO_TARGET, RunSpec, collect_command, parse_entry_items
from lab_commons.hpc.tree import NotSubmitted

sys.modules.setdefault('lab_ci_pytest_item', pytest_item)  # the shipped name the entry runner imports
entry_item = importlib.import_module('lab_commons.hpc.entry_item')

PART = 'rust'  # never 'cargo': the login detector reads every command, the run's paths among them
SOURCE = Path(entry_item.__file__)

#: The fake entry module the items and the item runner resolve to; what each node returns, or raises.
_FAKE = 'lab_ci_test_cargo'
_OUTCOME: dict[str, Any] = {
    'cargo fmt a/Cargo.toml': 0,
    'cargo test a/Cargo.toml': 101,
    'cargo clippy a/Cargo.toml': FileNotFoundError('cargo is not on PATH'),
}


@pytest.fixture(autouse=True)
def _cargo_module(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType(_FAKE)

    def items(tree: Path, sha: str, collect: str) -> list[dict[str, Any]]:
        assert tree.is_dir()
        assert sha == SHA
        assert collect == COLLECT
        return [{'node': node, 'manifest': 'a/Cargo.toml'} for node in _OUTCOME]

    def run_item(item: dict[str, Any]) -> dict[str, Any]:
        said = _OUTCOME[item['node']]
        if isinstance(said, Exception):
            raise said
        return {'exit': said, 'node': item['node']}

    module.items, module.run_item = items, run_item  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, _FAKE, module)


#: A run's collect: the request's shell-quoted paths, passed whole as the third argument of ``items``.
COLLECT = 'data/cases/a b/case.toml --flag'


def test_an_empty_collect_still_reaches_items_as_an_argument() -> None:
    spec = RunSpec(sha=SHA, repo_url='u', entry=f'{_FAKE}:run_item', items=f'{_FAKE}:items')
    assert collect_command(spec).count(f"{_FAKE}:items {SHA} ''") == 1


def _spec() -> RunSpec:
    return RunSpec(
        sha=SHA, repo_url='https://g/r.git', part=PART, builds=Builds(install='uv sync --frozen', env_key='k1'),
        entry=f'{_FAKE}:run_item', items=f'{_FAKE}:items', collect=COLLECT,
    )  # fmt: skip


def test_the_entry_runner_is_standalone() -> None:
    """Shipped as text beside the pytest item runner: it imports no lab_commons."""
    assert 'lab_commons' not in SOURCE.read_text(encoding='utf-8').split('"""', 2)[2]


def test_a_part_declares_entry_and_items_together() -> None:
    with pytest.raises(ValueError, match='entry and items'):
        RunSpec(sha=SHA, repo_url='u', entry=f'{_FAKE}:run_item')


def test_the_entry_collector_prints_one_line_per_item(capsys: pytest.CaptureFixture[str], tmp_path: Path,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:  # fmt: skip
    monkeypatch.chdir(tmp_path)
    assert entry_item.main([f'{_FAKE}:items', SHA, COLLECT]) == 0
    said = parse_entry_items('noise\n' + capsys.readouterr().out)
    assert list(said) == list(_OUTCOME)
    assert said['cargo fmt a/Cargo.toml'] == {'node': 'cargo fmt a/Cargo.toml', 'manifest': 'a/Cargo.toml'}


def test_an_entry_that_names_no_collect_is_called_without_it(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Measured 2026-12-22: five heads' cargo parts said "no test was collected": ``items() takes 2 ... but 3``.

    PLANTED CONTROL: the entry that names collect receives it (the test above).
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys.modules[_FAKE], 'items', lambda tree, sha: [{'node': f'{sha} {tree.is_dir()}'}])
    assert entry_item.main([f'{_FAKE}:items', SHA, COLLECT]) == 0
    assert list(parse_entry_items(capsys.readouterr().out)) == [f'{SHA} True']


def test_an_item_naming_no_node_is_a_named_refusal_showing_the_item() -> None:
    """v1 #1 (62854): dev-lab's cargo items were ``{manifest, command}`` -- the gather died on ``KeyError: 'node'``.

    PLANTED: the item shape dev-lab's ``cargostep.items`` printed at its 11-29 pin.
    """
    line = '@@@ item ' + json.dumps({'manifest': 'rust/Cargo.toml', 'command': 'fmt'})
    with pytest.raises(ValueError, match="names no 'node'") as refused:
        parse_entry_items(line)
    assert "'manifest': 'rust/Cargo.toml'" in str(refused.value), 'the refusal shows the item'


def test_each_item_is_a_cell_its_exit_decides_and_a_raise_is_an_environment_error(tmp_path: Path) -> None:
    """PLANTED: exit 0 -> ok, exit 101 -> rejected naming the code, a raise -> error naming its cause."""
    payloads = {node: {'node': node} for node in _OUTCOME}
    item = {'ids': list(_OUTCOME), 'stream': str(tmp_path / 'r.jsonl'), 'item': 0, 'entry': f'{_FAKE}:run_item',
            'payloads': payloads}  # fmt: skip
    folded = entry_item.run(item)
    cells = folded['cells']
    assert cells['cargo fmt a/Cargo.toml'] == {'status': 'ok'}
    assert cells['cargo test a/Cargo.toml']['status'] == 'rejected'
    assert 'exit 101' in cells['cargo test a/Cargo.toml']['reason']['text']
    raised = cells['cargo clippy a/Cargo.toml']
    assert raised['status'] == 'error'
    assert raised['reason']['kind'] == 'environment'
    assert 'cargo is not on PATH' in raised['reason']['text']
    assert folded['done']['done'] == 0


def test_the_prep_collects_through_the_entry_items_never_pytest() -> None:
    fake = FakeRunCluster()
    submit_run(_spec(), MACHINE, lambda _g: fake, policy=POLICY, stamp='t0')
    assert f"{ENTRY_MODULE}.py {_FAKE}:items {SHA} '{COLLECT}'" in fake.prep, 'the run collect reaches items'
    assert 'pytest' not in fake.prep.split('"$P/collected.sh"')[1], 'no pytest collection for an entry part'
    sent = _login_text(fake)
    assert not [c for c in sent if any(word in c for word in _BUILDING)], 'the login node runs nothing heavy'
    (submit,) = [c for c in sent if 'sbatch ' in c]
    assert f'cd {prep_dir(SHA, PART)} ' in submit
    assert any(c.endswith(f'/{ENTRY_MODULE}.py') for c in sent), 'the entry runner is shipped as text'


def test_planted_control_the_entry_collection_is_what_the_login_detector_refuses() -> None:
    assert any(word in collect_command(_spec()) for word in _BUILDING)


class _EntryCluster(FakeRunCluster):
    """Answers the entry collection with the items, and a round's streams by RUNNING each item locally."""

    def __init__(self, tmp: Path) -> None:
        super().__init__()
        self.tmp = tmp

    def _answer(self, command: str, stdin: str | None) -> str:
        if f'{ENTRY_MODULE}.py' in command and 'cat >' not in command:
            return ''.join(f'@@@ item {json.dumps({"node": node})}\n' for node in _OUTCOME)
        return super()._answer(command, stdin)

    def _streams(self) -> str:
        stream = self.tmp / f'{len(self.manifests)}.jsonl'
        for item in self.manifests[-1]['items']:
            entry_item.run({**item, 'stream': str(stream)})
        return stream.read_text(encoding='utf-8')


def test_gather_records_each_entry_item_as_a_cell_named_by_its_node(tmp_path: Path) -> None:
    fake = _EntryCluster(tmp_path)
    submit_run(_spec(), MACHINE, lambda _g: fake, policy=POLICY, stamp='t0')
    record = None
    for _ in range(3):
        record = gather_run(SHA, PART, MACHINE, lambda _g: fake, cost=COST, policy=POLICY)
        if record is not None:
            break
    assert record is not None
    assert fake.manifests[0]['entry'] == f'{ENTRY_MODULE}:run'
    assert all(item['entry'] == f'{_FAKE}:run_item' for item in fake.manifests[0]['items'])
    words = {node: cell['status'] for node, cell in record['cells'].items()}
    assert words == {'cargo fmt a/Cargo.toml': 'ok', 'cargo test a/Cargo.toml': 'rejected',
                     'cargo clippy a/Cargo.toml': 'error'}  # fmt: skip
    assert record['handed'] == {}, 'an entry part hands nothing on'
    script = fake.scripts[0]
    target = script.index('CARGO_TARGET_DIR="$PWD/output/cache/cargo/task-$SLURM_ARRAY_TASK_ID"')
    assert script.index('\ncd ') < target < script.index('lab_commons.hpc.worker'), 'each task builds in its own target'
    debug = script.index('CARGO_PROFILE_DEV_DEBUG="${CARGO_PROFILE_DEV_DEBUG:-0}"')
    assert target < debug < script.index('lab_commons.hpc.worker'), 'and without debug info'


def test_a_tasks_build_output_goes_with_the_task(tmp_path: Path) -> None:
    """2026-12-31: kept until the whole run ended, the targets of five runs filled an account in three hours."""
    if (bash := shutil.which('bash')) is None:
        pytest.skip('no bash on this host to run the task lines')
    (tmp_path / 'task.sh').write_text(
        """set -eo pipefail
LAB_EXIT_CLEANUP='touch earlier'; SLURM_ARRAY_TASK_ID=3
trap 'eval "$LAB_EXIT_CLEANUP"' EXIT
"""
        + TASK_CARGO_TARGET
        + """
mkdir -p "$CARGO_TARGET_DIR/debug" output/cache/cargo/task-4; touch "$CARGO_TARGET_DIR/debug/lib"
unset CARGO_TARGET_DIR; exit 101
""",
        encoding='utf-8',
        newline='\n',
    )
    done = subprocess.run([bash, 'task.sh'], cwd=tmp_path, capture_output=True, text=True, check=False, timeout=60)
    assert done.returncode == 101, done.stderr
    assert [one.name for one in (tmp_path / 'output/cache/cargo').iterdir()] == ['task-4'], "another task's stays"
    assert (tmp_path / 'earlier').is_file(), "the set-up's own cleanup still runs"


class _NodelessCluster(_EntryCluster):
    """Answers the entry collection the way dev-lab's ``cargostep.items`` did before it named each node."""

    def _answer(self, command: str, stdin: str | None) -> str:
        if f'{ENTRY_MODULE}.py' in command and 'cat >' not in command:
            return '@@@ item ' + json.dumps({'manifest': 'rust/Cargo.toml', 'command': 'fmt'}) + '\n'
        return super()._answer(command, stdin)


def test_an_item_naming_no_node_ends_the_run_never_stalls_it(tmp_path: Path) -> None:
    """Measured 2026-12-01: a head pinning a node-less ``items`` raised a ValueError every tick.

    Its run "could not advance" forever and was re-read each tick. It is NOT SUBMITTED: released once, naming the item.
    """
    fake = _NodelessCluster(tmp_path)
    submit_run(_spec(), MACHINE, lambda _g: fake, policy=POLICY, stamp='t0')
    with pytest.raises(NotSubmitted, match="names no 'node'") as refused:
        gather_run(SHA, PART, MACHINE, lambda _g: fake, cost=COST, policy=POLICY)
    assert "'command': 'fmt'" in str(refused.value)


def test_an_incremental_only_never_narrows_an_entry_parts_items(tmp_path: Path) -> None:
    """An entry part's items are no test files: the reached files of an incremental run select none of them."""
    fake = _EntryCluster(tmp_path)
    submit_run(replace(_spec(), only=frozenset({'tests/a.py'})), MACHINE, lambda _g: fake, policy=POLICY, stamp='t0')
    gather_run(SHA, PART, MACHINE, lambda _g: fake, cost=COST, policy=POLICY)
    assert sorted(n for item in fake.manifests[0]['items'] for n in item['ids']) == sorted(_OUTCOME)


def test_the_reason_an_entry_returns_rides_on_its_rejected_cell() -> None:
    """Measured 2026-12-19: a red cargo item that RAISED was an ``error`` -- unanswered, so its part never posted.

    Returned, the red is decided (``rejected``) and keeps the reason the entry gave; with none, the code is named.
    """
    given = {'kind': 'compile', 'text': 'cargo doc exited 101: error[E0599]'}
    assert entry_item._cell('n', {'exit': 101, 'reason': given}) == {'status': 'rejected', 'reason': given}
    assert entry_item._cell('n', {'exit': 101})['reason'] == {'kind': 'exit', 'text': 'n: exit 101'}
    assert entry_item._cell('n', {'exit': 101, 'reason': {'text': ''}})['reason']['kind'] == 'exit'
