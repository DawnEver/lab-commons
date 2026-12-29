"""A cluster item's outcome contract: a FAILED item's completed work rides back beside its reason."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lab_commons.hpc import worker
from lab_commons.hpc.cluster import gather
from lab_commons.hpc.worker import RESULTS, Failed, run_shard
from lab_commons.outcomes import Reason, Status
from lab_commons.outcomes.jsonl import read_jsonl
from lab_commons.outcomes.record import Event

_CLOSED = json.dumps(Event('shard', '0', data={'code': 0, 'tail': []}).to_plain()) + '\n'


def _entry(item: int) -> int:
    if item < 0:
        raise Failed(Reason('budget', f'{item} spent past its cap'), {'rows': [1, 2]})
    if item == 0:
        raise ZeroDivisionError(item)
    return item


def _gathered(results: Path) -> list[dict]:
    text = results.read_text(encoding='utf-8') + _CLOSED

    def login(_command: str, _stdin: str | None = None) -> str:
        return text + '\n@@@ earlier-layout\n'

    return gather(login, '~/r')[0]


def test_a_failed_item_returns_its_completed_rows_beside_its_reason(tmp_path: Path) -> None:
    """A :class:`Failed` item is an ERROR whose value rides back; a bare crash carries none (control)."""
    results = tmp_path / RESULTS
    run_shard({'items': [3, -1, 0], 'shards': [[0, 3]], 'lanes': []}, 0, results, entry=_entry)
    events = [Event.from_plain(row) for row in read_jsonl(results).rows]
    assert [e.cell.status for e in events] == [Status.OK, Status.ERROR, Status.ERROR]
    assert events[1].cell.reason == Reason('budget', '-1 spent past its cap')
    assert events[1].data['value'] == {'rows': [1, 2]}
    assert 'value' not in events[2].data
    got = _gathered(results)
    assert got[0] == {'index': 0, 'ok': True, 'status': 'ok', 'value': 3}
    assert got[1] == {
        'index': 1,
        'ok': False,
        'status': 'error',
        'error': '-1 spent past its cap',
        'value': {'rows': [1, 2]},
    }
    assert 'value' not in got[2]
    assert 'ZeroDivisionError' in got[2]['error']


def _command(item: int) -> dict:
    return {'exit': item, 'out': f'/o/{item}', 'stdout_tail': 'Traceback (most recent call last)' if item else ''}


def test_a_returned_value_that_reports_a_non_zero_exit_is_an_error_never_ok(tmp_path: Path) -> None:
    """An item returning ``{'exit': N}`` ran a command: N != 0 is ERROR with reason ``exit``; 0 stays OK (control)."""
    results = tmp_path / RESULTS
    run_shard({'items': [0, 2, 1], 'shards': [[0, 3]], 'lanes': []}, 0, results, entry=_command)
    got = _gathered(results)
    assert [(r['ok'], r['status']) for r in got] == [(True, 'ok'), (False, 'error'), (False, 'error')]
    assert got[1]['error'] == 'the command exited 2'
    assert got[1]['value']['exit'] == 2  # the value rides back beside why
    assert sum(not r['ok'] for r in got) == 2  # the gather summary's "item errors"


def test_the_worker_binds_run_dir_to_the_manifests_absolute_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1739: an entry's ``{run_dir}`` is the run directory's absolute path, never a shell string or a relative one."""
    run = tmp_path / 'jobs' / 'sha' / 'run-1'
    run.mkdir(parents=True)
    items = [{'out': '{run_dir}/0', 'args': ['{run_dir}', 3]}, {'out': '/fixed/1'}]
    (run / 'manifest.json').write_text(
        json.dumps({'entry': 'x:y', 'items': items, 'shards': [[0, 2]], 'lanes': []}), encoding='utf-8'
    )
    seen: list[object] = []
    monkeypatch.setattr(worker, 'load_entry', lambda _spec: seen.append)
    monkeypatch.chdir(run.parent)
    assert worker.main(['run-1/manifest.json', '0']) == 0
    home = run.resolve().as_posix()
    assert seen == [{'out': f'{home}/0', 'args': [home, 3]}, {'out': '/fixed/1'}]
    assert Path(home).is_absolute()


def test_a_test_id_that_holds_the_token_is_asked_for_under_its_own_name() -> None:
    item = {'ids': ['t.py::test_x[{run_dir}]'], 'stream': '{run_dir}/0.jsonl'}
    assert worker.bind(item, '/runs/1') == {'ids': item['ids'], 'stream': '/runs/1/0.jsonl'}
