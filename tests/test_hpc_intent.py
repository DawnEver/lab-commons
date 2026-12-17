"""A job-file submit is intent first (:mod:`lab_commons.hpc.intent`): a lost ``sbatch`` answer is adopted, never resent.

v1 forum #1 70835: the record was written only after every ``sbatch`` returned, so a submit that died in between
left live jobs nothing knew, and the next submit ran them again; two cold submits both ran.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from test_hpc_span import IDLE, NEAR

from lab_commons.hpc import __main__ as cli
from lab_commons.hpc.cluster import Unreachable
from lab_commons.hpc.grants import Machine


class _Login:
    """One login node: the probe, ``sbatch`` (remembering each job's name) and ``squeue -n`` / ``sacct --name``."""

    def __init__(self) -> None:
        self.named: dict[str, str] = {}
        self.sbatches = 0
        self.after_sbatch: object = None  # an exception to raise once ``sbatch`` has run, or a callable to run

    def __call__(self, command: str, _stdin: str | None = None) -> str:
        if 'scontrol show node' in command:
            return IDLE
        if 'sbatch' in command:
            self.sbatches += 1
            job_id = str(4000 + self.sbatches)
            name = re.search(r'--job-name=(\S+)', command)
            self.named[name.group(1) if name else ''] = job_id
            then, self.after_sbatch = self.after_sbatch, None
            if isinstance(then, Exception):
                raise then
            if callable(then):
                then()
            return f'{job_id}\n'
        if command.startswith('squeue -h -n'):
            wanted = command.split()[3]
            return f'{self.named[wanted]}_[0-3%4]\n' if wanted in self.named else ''
        return ''


def _job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, login: _Login) -> Path:
    job = tmp_path / 'j.toml'
    job.write_text('[job]\nname = "sweep"\nentry = "m:f"\nitems = "items.json"\n', encoding='utf-8')
    (tmp_path / 'items.json').write_text(json.dumps(list(range(5))), encoding='utf-8')
    monkeypatch.setattr(cli, 'load_grants', lambda: Machine(session=None, grants=(NEAR,)))
    monkeypatch.setattr(cli.allocation, 'resolve', lambda m: m)
    monkeypatch.setattr(cli.affinity, 'resolve', lambda m: m)
    monkeypatch.setattr(cli, '_ensure', lambda _c, _r: None)
    monkeypatch.setattr(cli, 'runner_for', lambda _g, *_a: login)
    monkeypatch.setattr(cli, '_out', lambda _t: None)
    return job


def test_no_intent_control_submits_once_names_the_array_and_leaves_no_intent_or_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    login = _Login()
    job = _job(tmp_path, monkeypatch, login)
    assert cli.main(['submit', '-c', str(job)]) == 0
    assert login.sbatches == 1
    (name,) = login.named
    assert re.fullmatch(r'sweep\.[0-9a-f]{8}\.0', name), 'the array carries the intent token'
    record = json.loads(job.with_suffix('.submission.json').read_text(encoding='utf-8'))
    assert record['placements'][0]['job_ids'] == [login.named[name]]
    assert not job.with_suffix('.intent.json').exists()
    assert not job.with_suffix('.submission.lock').exists()


def test_a_submit_that_dies_after_sbatch_is_adopted_by_the_next_never_submitted_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """PLANTED: ``sbatch`` ran on the cluster, then the connection dropped before its answer came back."""
    login = _Login()
    job = _job(tmp_path, monkeypatch, login)
    login.after_sbatch = Unreachable('ssh could not reach near')
    assert cli.main(['submit', '-c', str(job)]) == cli.UNREACHABLE_EXIT
    assert job.with_suffix('.intent.json').exists(), 'the intent outlives the submit that wrote it'
    assert not job.with_suffix('.submission.json').exists()
    assert not job.with_suffix('.submission.lock').exists(), 'the lock is released whatever the exit'
    capsys.readouterr()
    assert cli.main(['submit', '-c', str(job)]) == 0
    assert login.sbatches == 1, 'the lost job was found by its name and adopted, not submitted again'
    record = json.loads(job.with_suffix('.submission.json').read_text(encoding='utf-8'))
    assert record['placements'][0]['job_ids'] == list(login.named.values())
    assert not job.with_suffix('.intent.json').exists()


def test_an_intent_nothing_in_slurm_knows_is_dropped_and_the_submit_starts_fresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PLANTED: the submit died before its ``sbatch`` reached Slurm -- nothing ran, so nothing is adopted."""
    login = _Login()
    job = _job(tmp_path, monkeypatch, login)
    login.after_sbatch = Unreachable('ssh could not reach near')
    assert cli.main(['submit', '-c', str(job)]) == cli.UNREACHABLE_EXIT
    login.named.clear()  # Slurm never took it
    assert cli.main(['submit', '-c', str(job)]) == 0
    assert login.sbatches == 2, 'one fresh submit'
    assert len(json.loads(job.with_suffix('.submission.json').read_text(encoding='utf-8'))['placements']) == 1


def _plant_intent(job: Path, key: dict[str, object], placements: list[dict[str, object]]) -> Path:
    path = job.with_suffix('.intent.json')
    record = {'stamp': '20261216-223538', 'sha': key['sha'], 'selected': None, 'placements': placements, 'moved': []}
    path.write_text(json.dumps({'key': key, 'token': 'a5e1680d', 'record': record}), encoding='utf-8')
    return path


def test_an_intent_with_no_placement_never_blocks_a_submit_of_another_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PLANTED: a submit died before its first placement (its artifact failed to build) under another sha.

    2026-12-16 (a downstream repo, commit efb56f226): the build failed, the intent held no placement, and every later
    submit of the fixed sha was refused with "submit that again to settle it first" -- which rebuilt
    the broken sha and failed again. Nothing was placed, so nothing can be adopted: it is dropped.
    """
    login = _Login()
    job = _job(tmp_path, monkeypatch, login)
    intent = _plant_intent(job, {'sha': 'efb56f226', 'selected': None, 'items': 5}, [])
    assert cli.main(['submit', '-c', str(job)]) == 0
    assert login.sbatches == 1, 'one fresh submit'
    assert not intent.exists()


def test_an_intent_with_a_placement_still_refuses_a_submit_of_another_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The control: a placed submit may have live jobs, so a different submit must settle it first."""
    login = _Login()
    job = _job(tmp_path, monkeypatch, login)
    placement = {'grant': NEAR.name, 'items': [0, 5], 'job_ids': ['4001'], 'name': 'sweep-x'}
    intent = _plant_intent(job, {'sha': 'efb56f226', 'selected': None, 'items': 5}, [placement])
    assert cli.main(['submit', '-c', str(job)]) != 0
    assert login.sbatches == 0
    assert intent.exists()
    said = capsys.readouterr()
    assert 'submit that again to settle it first' in said.err + said.out


def test_two_racing_submits_give_exactly_one_sbatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    login = _Login()
    job = _job(tmp_path, monkeypatch, login)
    raced: list[int] = []
    login.after_sbatch = lambda: raced.append(cli.main(['submit', '-c', str(job)]))
    assert cli.main(['submit', '-c', str(job)]) == 0
    assert raced == [2], 'the second submit was refused while the first held the lock'
    assert login.sbatches == 1
    err = capsys.readouterr().err
    assert 'another submit of' in err
    assert 'submission.lock' in err
