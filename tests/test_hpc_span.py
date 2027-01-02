"""One batch over every grant that speeds it up -- the split, the record, and a dead grant's slice re-placed.

Each grant is a fake login node answering the recorded cluster (``_hpc_fixtures``), so a plan is sized by
what Slurm actually printed; nothing reaches a cluster.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lab_commons.hpc import __main__ as cli
from lab_commons.hpc import jobs
from lab_commons.hpc.cluster import Unreachable
from lab_commons.hpc.config import Config, Cost, JobSpec, Policy
from lab_commons.hpc.grants import Grant, Machine, Session
from lab_commons.hpc.jobs import Gathered, built_config, gather_job, retry_job, shard_counts, status_lines, submit_job
from lab_commons.hpc.plan import FILES_PER_RUN, Unplaceable, plan_on
from lab_commons.hpc.slurm import parse_inodes, parse_snapshot
from lab_commons.hpc.span import span, split
from lab_commons.outcomes.record import Event

FIXTURE = (Path(__file__).parent / '_hpc_fixtures' / 'cluster-2026-10-08.txt').read_text(encoding='utf-8')
IDLE = FIXTURE.split('@@@ running')[0] + '@@@ running\n@@@ shared\n'
NEAR = Grant(user='me', hosts=('near',), slurm_account='acct-free', partitions=('shortq', 'defq'))
FAR = Grant(user='you', hosts=('far',), slurm_account='acct-free', partitions=('shortq', 'defq'))
BIG = Cost(cpus=1, mem_gb=2, seconds=600)
#: A batch that spreads over both grants yet fits ONE grant's round under the default ``longest_shard``: 300 BIG
#: items (15 min padded) are 60-min shards alone, 30-min shards spread. A larger batch runs in two waves on
#: one grant.
LARGE = 300


def _snap(files: str = '') -> object:
    return parse_snapshot(IDLE + (f'@@@ files\n{files}\n' if files else ''), 'acct-free')


def test_split_cuts_consecutive_ranges_by_share_of_the_seconds() -> None:
    assert split([1.0] * 10, [1.0, 1.0]) == [(0, 5), (5, 10)]
    assert split([1.0] * 10, [3.0, 1.0]) == [(0, 8), (8, 10)] or split([1.0] * 10, [3.0, 1.0]) == [(0, 7), (7, 10)]
    assert split([9.0, 1.0, 1.0, 1.0], [1.0, 1.0]) == [(0, 1), (1, 4)], 'seconds, not item counts, are shared'


def test_a_large_batch_spans_both_grants_and_finishes_sooner() -> None:
    candidates = [(NEAR, _snap()), (FAR, _snap())]
    placements = span(LARGE, BIG, candidates, session=None, policy=Policy())
    assert [p.grant for p in placements] == [NEAR, FAR]
    assert placements[0].items[0] == 0
    assert placements[0].items[1] == placements[1].items[0]
    assert placements[1].items[1] == LARGE
    alone = plan_on(NEAR, _snap(), LARGE, BIG, session=None, policy=Policy())
    assert max(p.plan.makespan_minutes for p in placements) < alone.makespan_minutes


def test_a_small_batch_stays_on_the_one_fastest_grant() -> None:
    placements = span(4, Cost(seconds=60), [(NEAR, _snap()), (FAR, _snap())], session=None, policy=Policy())
    assert len(placements) == 1
    assert placements[0].items == (0, 4)


def test_a_spread_never_runs_more_at_once_than_the_session_cap() -> None:
    """The cap counts the whole pool: two slices of a capped session would each take the cap, so it stays one."""
    capped = Session(name='s', tasks=4, cpus=1000, mem_gb=10000)
    placements = span(LARGE, BIG, [(NEAR, _snap()), (FAR, _snap())], session=capped, policy=Policy())
    assert len(placements) == 1
    assert placements[0].plan.throttle <= 4
    # Planted control: a cap wider than both slices together keeps the spread.
    wide = Session(name='s', tasks=10000, cpus=10000, mem_gb=100000)
    assert len(span(LARGE, BIG, [(NEAR, _snap()), (FAR, _snap())], session=wide, policy=Policy())) == 2


def test_the_file_quota_is_a_resource_a_grant_is_refused_on() -> None:
    assert parse_inodes('/dev/x 2000000 1999997 3 100% /home') == 3
    assert parse_inodes('') is None
    full = _snap('/dev/x 2000000 1999997 3 100% /home')
    with pytest.raises(ValueError, match='free inodes'):
        plan_on(NEAR, full, 200, Cost(seconds=60), session=None, policy=Policy())
    placements = span(LARGE, BIG, [(NEAR, full), (FAR, _snap())], session=None, policy=Policy())
    assert [p.grant for p in placements] == [FAR]
    assert FILES_PER_RUN == 4, 'a run directory, its manifest, its script and its ONE results file, at any width'


class _Login:
    """One grant's login node: answers the probe, ``sbatch``, ``sacct``, the results read and the file count."""

    def __init__(self, name: str, *, up: bool = True, cluster: str = IDLE) -> None:
        self.name, self.up, self.jobs, self.results, self.files = name, up, 0, '', '3'
        self.slow = False
        self.cluster = cluster
        self.stdin: dict[str, str] = {}

    def __call__(self, command: str, stdin: str | None = None) -> str:
        if not self.up:
            msg = f'ssh could not reach {self.name}'
            raise Unreachable(msg)
        if stdin is not None:
            self.stdin[command] = stdin
        if 'scontrol show node' in command:
            return self.cluster
        if 'sbatch' in command:
            self.jobs += 1
            return f'{self.jobs}{len(self.name)}\n'
        if 'find ' in command:
            return self.files
        if 'results.jsonl' in command:
            if self.slow:
                msg = f'{self.name} did not answer `cat` within 300 s'
                raise Unreachable(msg)
            return self.results + EARLIER
        return ''


_OK = {'code': 0, 'tail': []}

#: What the login node prints between the results file and an earlier worker's per-shard files.
EARLIER = chr(10) + '@@@ earlier-layout' + chr(10)


def _lines(*events: tuple[str, str, dict]) -> str:
    """Results-file lines in the worker's own format (one :class:`~lab_commons.outcomes.record.Event` each)."""
    return ''.join(json.dumps(Event(kind, key, data=data).to_plain()) + chr(10) for kind, key, data in events)


def _reach(logins: dict[str, _Login]) -> object:
    return lambda grant: logins[grant.hosts[0]]


def _config(tmp_path: Path, cost: Cost = BIG) -> Config:
    return Config(job=JobSpec(name='sweep', workdir='~/p', entry='m:f'), cost=cost, source=tmp_path / 'job.toml')


def _cluster(*, far_up: bool = True) -> tuple[Machine, dict[str, _Login]]:
    logins = {'near': _Login('near'), 'far': _Login('far', up=far_up)}
    return Machine(session=None, grants=(NEAR, FAR)), logins


def test_one_record_lists_every_grants_slice_and_each_tree_is_ensured(tmp_path: Path) -> None:
    machine, logins = _cluster()
    ensured = []
    record = submit_job(
        _config(tmp_path),
        list(range(LARGE)),
        machine,
        lambda g: logins[g.hosts[0]],
        stamp='t0',
        ensure=ensured.append,
    )
    assert ensured == [NEAR, FAR]
    assert [p['grant'] for p in record['placements']] == [NEAR.name, FAR.name]
    near, far = record['placements']
    assert near['items'][1] == far['items'][0]
    assert far['items'][1] == LARGE
    assert near['run_dir'] != far['run_dir'], 'each slice has its own run directory'
    manifest = json.loads(next(v for k, v in logins['far'].stdin.items() if 'manifest' in k))
    assert manifest['items'][0] == far['items'][0], 'a grant holds only its slice'


def test_a_grant_whose_tree_cannot_be_built_is_dropped_and_the_rest_take_the_batch(tmp_path: Path) -> None:
    machine, logins = _cluster()

    def ensure(grant: Grant) -> None:
        if grant == FAR:
            msg = 'the build failed'
            raise RuntimeError(msg)

    record = submit_job(
        _config(tmp_path), list(range(LARGE)), machine, lambda g: logins[g.hosts[0]], stamp='t0', ensure=ensure
    )
    assert [(p['grant'], p['items']) for p in record['placements']] == [(NEAR.name, [0, LARGE])]


def test_when_no_grant_can_build_the_refusal_names_each_build_failure(tmp_path: Path) -> None:
    """A build failure on every grant is named, never reported as an empty machine.

    2026-10-19 (a consumer T3 at ae1cf8ef77): every artifact build failed on a missing submodule, each
    grant was dropped, and submit said "this machine holds no grant" -- the build error was lost.
    """
    machine, logins = _cluster()

    def ensure(grant: Grant) -> None:
        msg = f'the artifact failed to build on {grant.name}'
        raise RuntimeError(msg)

    with pytest.raises(ValueError, match='failed to build on') as refused:
        submit_job(
            _config(tmp_path), list(range(LARGE)), machine, lambda g: logins[g.hosts[0]], stamp='t0', ensure=ensure
        )
    assert 'holds no grant' not in str(refused.value)
    assert NEAR.name in str(refused.value)
    assert FAR.name in str(refused.value)


def test_a_results_file_too_long_to_read_is_named_with_its_size(tmp_path: Path) -> None:
    """2027-01-02: 3.0 GB of results were never read within the bound, and the gather said to check the grant."""
    machine, logins = _cluster()
    record = submit_job(_config(tmp_path), list(range(LARGE)), machine, _reach(logins), stamp='t0')
    logins['far'].files, logins['far'].slow = '3\nbytes:3000000000\n', True
    why = gather_job(record, machine, _reach(logins), budget=10).silent[FAR.name]
    assert 'results.jsonl holds 3000 MB: far did not answer `cat` within 300 s' in why


def test_gather_merges_the_slices_back_into_batch_order_and_names_a_silent_grant(tmp_path: Path) -> None:
    machine, logins = _cluster()
    reach = _reach(logins)
    record = submit_job(_config(tmp_path), list(range(LARGE)), machine, reach, stamp='t0')
    cut = record['placements'][1]['items'][0]
    logins['near'].results = _lines(('item', '0', {'shard': 0, 'ok': True, 'value': 'n'}), ('shard', '0', _OK))
    logins['far'].results = _lines(('item', '0', {'shard': 0, 'ok': True, 'value': 'f'}), ('shard', '0', _OK))
    got = gather_job(record, machine, reach, budget=10)
    assert [(r['index'], r['value']) for r in got.results] == [(0, 'n'), (cut, 'f')]
    assert (got.returned, got.silent, got.over) == (2, {}, [])
    logins['far'].up = False
    got = gather_job(record, machine, reach, budget=10)
    assert (len(got.results), got.silent) == (1, {FAR.name: 'ssh could not reach far'})
    assert status_lines(shard_counts(record, machine, reach))[1] == f'{FAR.name}: did not answer'


def test_a_dead_grants_slice_is_re_placed_on_the_grants_still_answering(tmp_path: Path) -> None:
    machine, logins = _cluster()
    reach = _reach(logins)
    items = list(range(LARGE))
    record = submit_job(_config(tmp_path), items, machine, reach, stamp='t0')
    dead = record['placements'][1]
    logins['far'].up = False
    logins['near'].stdin.clear()
    said = retry_job(_config(tmp_path), items, record, machine, reach)
    assert record['moved'] == [dead]
    assert [p['grant'] for p in record['placements']] == [NEAR.name, NEAR.name]
    assert record['placements'][1]['items'] == dead['items']
    assert any('did not answer' in line for line in said)
    manifest = json.loads(next(v for k, v in logins['near'].stdin.items() if 'manifest' in k))
    assert manifest['items'] == items[dead['items'][0] : dead['items'][1]]


def test_a_commit_runs_from_its_artifact_never_a_tree() -> None:
    config = Config(job=JobSpec(entry='m:f', sha='a' * 40, repo_url='https://x/r.git', setup=('echo',)))
    job = built_config(config).job
    assert job.workdir == '~', 'no checkout: the task enters the unpacked artifact'
    assert job.setup[-1] == 'echo'
    assert any(f'/artifacts/{"a" * 40}.tar.gz' in line for line in job.setup)
    assert not any('/runs/' in line for line in job.setup)
    with pytest.raises(ValueError, match='come together'):
        JobSpec(sha='a' * 40)
    with pytest.raises(ValueError, match='drop \\[job\\] workdir'):
        built_config(Config(job=JobSpec(workdir='~/p', sha='a' * 40, repo_url='https://x/r.git')))
    with pytest.raises(ValueError, match='test run tree, retired for jobs'):
        built_config(Config(job=JobSpec(workdir=f'/r/runs/{"a" * 40}/tree')))


def test_a_one_grant_record_is_refused_by_its_retired_name(tmp_path: Path) -> None:
    config = _config(tmp_path)
    (tmp_path / 'job.submission.json').write_text(json.dumps({'grant': 'g', 'job_ids': ['1']}), encoding='utf-8')
    with pytest.raises(ValueError, match='placements'):
        cli._record(config)


# -- gather -c --wait: poll the shards' status, print each change once, gather when none is left active ----


RECORD = {
    'placements': [
        {
            'grant': NEAR.name,
            'account': list(NEAR.account),
            'targets': ['me@near'],
            'job_ids': ['1'],
            'shards': 2,
            'items': [0, 2],
            'run_dir': '~/r',
        }
    ]
}


def test_an_only_submission_records_its_selection_and_gathers_at_the_items_file_index(tmp_path: Path) -> None:
    machine, logins = _cluster()
    reach = _reach(logins)
    config = _config(tmp_path)
    record = submit_job(config, list(range(10, 20)), machine, reach, stamp='t0', selected=[7, 3])
    assert (record['selected'], record['sha']) == ([7, 3], '')
    manifest = json.loads(next(v for k, v in logins['near'].stdin.items() if 'manifest' in k))
    assert manifest['items'] == [17, 13], 'only the chosen items, in the chosen order'
    logins['near'].results = _lines(('item', '1', {'shard': 0, 'index': 1, 'ok': True}), ('shard', '0', _OK))
    got = gather_job(record, machine, reach, budget=10)
    assert [r['index'] for r in got.results] == [3], 'batch position 1 is items-file index 3'
    with pytest.raises(ValueError, match=r'\[10\] are not in the items file'):
        submit_job(config, list(range(10)), machine, reach, stamp='t1', selected=[10])


def _submit_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: dict | None = None
) -> tuple[Path, dict[str, object]]:
    """``main`` with the cluster faked: what ``submit_job``/``retry_job`` were handed lands in the returned dict."""
    job = tmp_path / 'j.toml'
    job.write_text(
        f'[job]\nname = "sweep"\nentry = "m:f"\nitems = "items.json"\nsha = "{"a" * 40}"\n'
        'repo_url = "https://x/r.git"\n',
        encoding='utf-8',
    )
    (tmp_path / 'items.json').write_text(json.dumps(list(range(5))), encoding='utf-8')
    got: dict[str, object] = {}

    def submit(config: Config, items: list, *_a: object, selected: list | None = None, **_k: object) -> dict:
        got.update(sha=config.job.sha, items=items, selected=selected)
        return {'placements': []}

    def retry(config: Config, items: list, *_a: object, **_k: object) -> list[str]:
        got.update(sha=config.job.sha, items=items)
        return []

    monkeypatch.setattr(cli, 'load_grants', lambda: Machine(session=None, grants=(NEAR,)))
    monkeypatch.setattr(cli.allocation, 'resolve', lambda m: m)
    monkeypatch.setattr(cli.affinity, 'resolve', lambda m: m)
    monkeypatch.setattr(cli, '_ensure', lambda _c, _r: None)
    monkeypatch.setattr(cli, 'submit_job', submit)
    monkeypatch.setattr(cli, 'retry_job', retry)
    monkeypatch.setattr(cli, '_save_record', lambda _c, _r: None)
    monkeypatch.setattr(cli, '_record', lambda _c: record or {})
    monkeypatch.setattr(cli, '_out', lambda _t: None)
    return job, got


def test_submit_sha_runs_the_job_file_at_that_commit_and_only_picks_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    job, got = _submit_cli(tmp_path, monkeypatch)
    assert cli.main(['submit', '-c', str(job), '--sha', 'b' * 40, '--only', '3,1']) == 0
    assert (got['sha'], got['selected']) == ('b' * 40, [3, 1])
    assert cli.main(['submit', '-c', str(job)]) == 0
    assert (got['sha'], got['selected']) == ('a' * 40, None), 'no flag: the job file as written (control)'
    for bad in ['x', '1,1', ',']:
        with pytest.raises(SystemExit):
            cli.main(['submit', '-c', str(job), '--only', bad])
        assert '--only' in capsys.readouterr().err


def test_retry_re_runs_the_recorded_commit_and_selection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    job, got = _submit_cli(tmp_path, monkeypatch, {'sha': 'c' * 40, 'selected': [4, 0], 'placements': []})
    assert cli.main(['retry', '-c', str(job)]) == 0
    assert (got['sha'], got['items']) == ('c' * 40, [4, 0])


def test_sha_only_watch_and_several_job_files_are_refused_where_they_do_not_belong(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    job, _got = _submit_cli(tmp_path, monkeypatch)
    refusals = {
        ('status', '-c', str(job), '--sha', 'b' * 40): '--sha and --only belong to submit',
        ('gather', '-c', str(job), '--only', '1'): '--sha and --only belong to submit',
        ('gather', '-c', str(job), '--watch'): '--watch belongs to status',
        ('gather', '-c', str(job), '-c', str(job)): 'only status and cancel take several',
    }
    for argv, why in refusals.items():
        with pytest.raises(SystemExit):
            cli.main(list(argv))
        assert why in capsys.readouterr().err


# -- status over several jobs: one sacct per grant; --watch returns on the first change, bounded ----------------


def _placement(grant: Grant, job_id: str, shards: int = 1) -> dict:
    return {'grant': grant.name, 'account': list(grant.account), 'targets': [f'{grant.user}@{grant.hosts[0]}'],
            'job_ids': [job_id], 'shards': shards, 'items': [0, shards], 'run_dir': '~/r'}  # fmt: skip


def _status_cli(
    monkeypatch: pytest.MonkeyPatch, polls: list[dict[str, dict[int, str]]], waiting: str = ''
) -> tuple[list[str], list[float], list[list[str]]]:
    """Jobs ``a`` (job 1 on NEAR) and ``b`` (job 2 on NEAR, job 3 on FAR); each poll answers every job id.

    *waiting* is what the cluster says to :func:`lab_commons.hpc.waiting.waiting_command` on the same call.
    """
    out: list[str] = []
    slept: list[float] = []
    asked: list[list[str]] = []
    script = iter(polls)
    answer: dict[str, dict[int, str]] = {}
    records = {'a': {'placements': [_placement(NEAR, '1')]},
               'b': {'placements': [_placement(NEAR, '2'), _placement(FAR, '3')]}}  # fmt: skip

    def states(_run: object, ids: list[str]) -> dict[str, dict[int, str]]:
        nonlocal answer
        if ids[0] == '1':  # the first grant asked opens each poll
            answer = next(script)
        asked.append(list(ids))
        return {i: answer.get(i, {}) for i in ids}

    configs = [Config(source=Path(f'{n}.toml'), policy=Policy(poll_seconds=90)) for n in records]
    monkeypatch.setattr(cli, 'load_grants', lambda: Machine(session=None, grants=(NEAR, FAR)))
    monkeypatch.setattr(cli, 'runner_for', lambda _g, *_a: None)
    monkeypatch.setattr(cli, '_job_configs', lambda _p, _a: configs)
    monkeypatch.setattr(cli, '_record', lambda c: records[c.source.stem])
    monkeypatch.setattr(cli, '_out', out.append)
    monkeypatch.setattr(cli, '_sleep', slept.append)
    monkeypatch.setattr(jobs, 'states_with', lambda run, ids, _extra: (states(run, ids), waiting))
    return out, slept, asked


RUN = {'1': {0: 'RUNNING'}, '2': {0: 'PENDING'}, '3': {0: 'RUNNING'}}


def test_status_over_several_jobs_asks_each_grant_once_and_names_each_job(monkeypatch: pytest.MonkeyPatch) -> None:
    out, slept, asked = _status_cli(monkeypatch, [RUN])
    assert cli.main(['status', '-c', 'a.toml', '-c', 'b.toml']) == 0
    assert asked == [['1', '2'], ['3']], 'one sacct per grant, every job on it at once'
    assert out == [f'a: {NEAR.name}: RUNNING=1', f'b: {NEAR.name}: PENDING=1', f'b: {FAR.name}: RUNNING=1']
    assert slept == []


#: Ada 2026-12-11, as recorded: job 2's shard pends on Priority; GrpTRES cpu=600 binds RUNNING cpus only.
ADA_WAITING = (
    '@@@ reasons\n2_0|Priority\n'
    '@@@ assoc\nuon-costed|costed,dev,gpu-dev|cpu=600,gres/gpu=6,mem=3000G|||\n'
    '@@@ qos\nnormal||||\ncosted||||1000\ndev||cpu=96||4\n'
    '@@@ jobs\nme|RUNNING|16|costed\nme|PENDING|16|costed\nother|PENDING|432|costed\nthird|RUNNING|96|costed\n'
    '@@@ me\nme\n'
)


def test_status_names_why_each_pending_shard_waits_and_the_limits_on_the_same_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out, _slept, asked = _status_cli(monkeypatch, [RUN], ADA_WAITING)
    assert cli.main(['status', '-c', 'a.toml', '-c', 'b.toml']) == 0
    assert asked == [['1', '2'], ['3']], 'the reasons ride the sacct call: still one ssh per grant'
    assert f'b: {NEAR.name}: PENDING=1 -- pending on Priority=1' in out
    assert f'a: {NEAR.name}: RUNNING=1' in out, 'PLANTED CONTROL: a running placement names no reason'
    assoc = 'assoc uon-costed: GrpTRES=cpu=600,gres/gpu=6,mem=3000G'
    assert f'{NEAR.name}: limits: {assoc}; qos costed: MaxSubmitPU=1000; qos dev: MaxTRESPU=cpu=96 MaxSubmitPU=4' in out
    assert f'{NEAR.name}: account now: you run 16 CPU, pend 16 CPU; 2 other users run 96 CPU, pend 432 CPU' in out


def test_watch_prints_the_first_change_and_returns(monkeypatch: pytest.MonkeyPatch) -> None:
    moved = {**RUN, '2': {0: 'RUNNING'}}
    out, slept, _asked = _status_cli(monkeypatch, [RUN, RUN, moved])
    assert cli.main(['status', '-c', 'a.toml', '-c', 'b.toml', '--watch']) == 0
    assert out[3:] == [f'changed b: {NEAR.name}: RUNNING=1']
    assert slept == [90, 90]


def test_watch_ends_itself_after_its_bound_and_at_once_when_nothing_can_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out, slept, _asked = _status_cli(monkeypatch, [RUN] * 5)
    assert cli.main(['status', '-c', 'a.toml', '-c', 'b.toml', '--watch', '--watch-minutes', '6']) == cli.PENDING
    assert slept == [90] * 4, '6 min of 90-s polls'
    assert out[-1] == 'no change in 6 min'
    done = {'1': {0: 'COMPLETED'}, '2': {0: 'FAILED'}, '3': {0: 'COMPLETED'}}
    out, slept, _asked = _status_cli(monkeypatch, [done])
    assert cli.main(['status', '-c', 'a.toml', '-c', 'b.toml', '--watch']) == 0
    assert (len(out), slept) == (3, []), 'every shard settled: no poll'


def _wait_cli(monkeypatch: pytest.MonkeyPatch, polls: list[object]) -> tuple[list[str], list[float], list[int]]:
    """``main`` over scripted polls: each a ``{shard: state}`` answer or an :class:`Unreachable` to raise."""
    out: list[str] = []
    slept: list[float] = []
    gathered: list[int] = []
    script = iter(polls)

    def states(_run: object, _ids: object) -> dict[int, str]:
        answer = next(script)
        if isinstance(answer, Unreachable):
            raise answer
        return answer

    def gather(*_a: object, **_k: object) -> Gathered:
        gathered.append(1)
        return Gathered([], 2, {}, [], [])

    monkeypatch.setattr(cli, 'load_grants', lambda: Machine(session=None, grants=(NEAR,)))
    monkeypatch.setattr(cli, 'runner_for', lambda _g, *_a: None)
    monkeypatch.setattr(cli, '_job_configs', lambda _p, _a: [Config(policy=Policy(poll_seconds=70))])
    monkeypatch.setattr(cli, '_record', lambda _c: RECORD)
    monkeypatch.setattr(cli, '_out', out.append)
    monkeypatch.setattr(cli, '_sleep', slept.append)
    monkeypatch.setattr(cli, 'gather_job', gather)
    monkeypatch.setattr(jobs, 'job_states', lambda run, ids: {'1': states(run, ids)})
    return out, slept, gathered


def test_gather_wait_prints_each_status_change_once_and_gathers_once_nothing_is_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    running = {0: 'RUNNING', 1: 'PENDING'}
    polls = [
        Unreachable('no login host answered'),
        Unreachable('no login host answered'),
        running,
        running,
        {0: 'COMPLETED', 1: 'RUNNING'},
        {0: 'COMPLETED', 1: 'FAILED'},
    ]
    out, slept, gathered = _wait_cli(monkeypatch, polls)
    assert cli.main(['gather', '-c', 'j.toml', '-o', str(tmp_path / 'o.json'), '--wait']) == 0
    assert out[:4] == [
        f'pending: {NEAR.name}: no login host answered',
        f'{NEAR.name}: PENDING=1, RUNNING=1',
        f'{NEAR.name}: COMPLETED=1, RUNNING=1',
        f'{NEAR.name}: COMPLETED=1, FAILED=1',
    ]
    assert out[4].startswith('2/2 shards returned')
    assert gathered == [1], 'one gather, after the last shard left RUNNING'
    assert slept == [70] * 5


def test_gather_without_wait_gathers_at_once_and_wait_belongs_to_gather(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    out, slept, gathered = _wait_cli(monkeypatch, [{0: 'COMPLETED', 1: 'FAILED'}])
    assert cli.main(['gather', '-c', 'j.toml', '-o', str(tmp_path / 'o.json')]) == 0
    assert (gathered, slept) == ([1], [])
    assert out[0].startswith('2/2 shards returned'), 'one status read, no poll, without --wait'
    for verb in ['plan', 'submit', 'status', 'retry']:
        with pytest.raises(SystemExit):
            cli.main([verb, '-c', 'j.toml', '--wait'])
        assert '--wait belongs to gather' in capsys.readouterr().err


#: The paid account: same cluster facts, but every partition asked for under the 7-day ``costed`` QOS.
COSTED = Grant(
    user='pay',
    hosts=('pay',),
    slurm_account='acct-free',
    partitions=('shortq', 'defq'),
    qos={'shortq': 'costed', 'defq': 'costed'},
    billed=True,
)
#: The recorded cluster as an account whose associations also hold ``costed``: the recorded ``acct-free`` holds
#: dev,free,gpu-dev only, and a plan offers only a QOS the account holds (#292).
HOLDS_COSTED = IDLE.replace('acct-free||dev,free,gpu-dev|', 'acct-free||costed,dev,free,gpu-dev|')
assert HOLDS_COSTED != IDLE, 'the recorded association row moved'
#: Padded (x1.5) to 4320 min: past the free QOS's 2-day (2880-min) ceiling, inside the costed 7 days.
LONG = Cost(cpus=1, mem_gb=2, seconds=3 * 24 * 3600 / 1.5)


def _paid(*, near_up: bool = True) -> tuple[Machine, dict[str, _Login]]:
    logins = {'near': _Login('near', up=near_up), 'pay': _Login('pay', cluster=HOLDS_COSTED)}
    return Machine(session=None, grants=(NEAR, COSTED)), logins


def test_a_job_free_grants_hold_never_touches_a_costed_grant(tmp_path: Path) -> None:
    machine, logins = _paid()
    placed = jobs.plan_job(_config(tmp_path), LARGE, machine, _reach(logins))
    assert [p.grant for p in placed] == [NEAR]
    # Planted control: the billed grant alone CAN take this work -- free was chosen, not forced.
    alone = Machine(session=None, grants=(COSTED,))
    assert [p.grant for p in jobs.plan_job(_config(tmp_path), LARGE, alone, _reach(logins))] == [COSTED]


def test_a_wall_past_every_free_ceiling_runs_on_the_costed_grant(tmp_path: Path) -> None:
    machine, logins = _paid()
    placed = jobs.plan_job(_config(tmp_path, LONG), 4, machine, _reach(logins))
    assert [p.grant for p in placed] == [COSTED]
    assert placed[0].plan.qos == 'costed'
    assert placed[0].plan.minutes >= 4320


def test_a_free_grant_outage_never_falls_through_to_a_costed_grant(tmp_path: Path) -> None:
    machine, logins = _paid(near_up=False)
    with pytest.raises(ValueError, match='no free grant answers'):
        jobs.plan_job(_config(tmp_path), 4, machine, _reach(logins))


#: A second free account whose 7-day QOS WOULD hold a 3-day wall -- when it answers.
FREE7 = Grant(user='b', hosts=('b',), slurm_account='acct-free', partitions=('defq',), qos={'defq': 'costed'})


def test_a_free_grant_dropped_from_the_candidates_is_not_an_outage(tmp_path: Path) -> None:
    """``_place`` drops a grant whose tree cannot be built: costed still takes only a wall free cannot hold."""
    machine, logins = _paid()
    with pytest.raises(ValueError, match='free tier holds this work') as refused:
        jobs.tiered(_config(tmp_path), 4, (COSTED,), machine=machine, reach=_reach(logins))
    assert 'is not for that' not in str(refused.value), 'the refusal names its door'
    assert 'policy] grants' in str(refused.value)
    placed = jobs.tiered(_config(tmp_path, LONG), 4, (COSTED,), machine=machine, reach=_reach(logins))
    assert [p.grant for p in placed] == [COSTED]


def test_a_silent_free_grant_is_never_billed_for(tmp_path: Path) -> None:
    logins = {
        'near': _Login('near'),
        'b': _Login('b', up=False, cluster=HOLDS_COSTED),
        'pay': _Login('pay', cluster=HOLDS_COSTED),
    }
    machine = Machine(session=None, grants=(NEAR, FREE7, COSTED))
    with pytest.raises(Unplaceable, match='silent'):
        jobs.plan_job(_config(tmp_path, LONG), 4, machine, _reach(logins))
    # Planted control: with B answering, B holds the wall and costed is still untouched.
    logins['b'] = _Login('b', cluster=HOLDS_COSTED)
    assert [p.grant for p in jobs.plan_job(_config(tmp_path, LONG), 4, machine, _reach(logins))] == [FREE7]


def test_a_refusal_that_is_not_about_room_never_spills_to_costed(tmp_path: Path) -> None:
    machine, logins = _paid()
    with pytest.raises(ValueError, match='nothing to plan') as refused:
        jobs.plan_job(_config(tmp_path), 0, machine, _reach(logins))
    assert not isinstance(refused.value, Unplaceable)
    assert 'pay@' not in str(refused.value)


def test_a_wall_refusal_with_costed_down_names_the_free_tier_reason(tmp_path: Path) -> None:
    machine, logins = _paid()
    logins['pay'] = _Login('pay', up=False, cluster=HOLDS_COSTED)
    with pytest.raises(Unplaceable, match=r'ceiling.*no billed grant answers'):
        jobs.plan_job(_config(tmp_path, LONG), 4, machine, _reach(logins))
    with pytest.raises(Unplaceable, match=r'headroom.*no billed grant answers'):
        jobs.plan_job(_config(tmp_path, Cost(cpus=500, mem_gb=2, seconds=600)), 4, machine, _reach(logins))


def test_gather_without_output_writes_beside_the_job_file_and_names_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No ``-o``: the merged results still land (``<job>.gathered.json``) and the line names them; ``-o`` wins."""
    out, _slept, _gathered = _wait_cli(monkeypatch, [{0: 'COMPLETED', 1: 'COMPLETED'}] * 2)
    job = tmp_path / 'j.toml'
    monkeypatch.setattr(cli, '_job_configs', lambda _p, _a: [Config(source=job, policy=Policy(poll_seconds=70))])
    assert cli.main(['gather', '-c', str(job)]) == 0
    default = tmp_path / 'j.gathered.json'
    assert default.read_text(encoding='utf-8') == '[]'
    assert out[-1] == f'written {default}'
    chosen = tmp_path / 'chosen.json'
    assert cli.main(['gather', '-c', str(job), '-o', str(chosen)]) == 0
    assert chosen.exists()
    assert out[-1] == f'written {chosen}'


# -- cancel: scancel through the status runner; --pending-only spares started shards; the record says CANCELLED --


class _Queue:
    """One login node's ``sacct`` (job ``7``: shard 0 RUNNING, shards 1-3 PENDING) and every ``scancel`` it took."""

    def __init__(self, *, up: bool = True) -> None:
        self.up, self.scancels = up, []

    def __call__(self, command: str, _stdin: str | None = None) -> str:
        if not self.up:
            msg = 'ssh could not reach the login host'
            raise Unreachable(msg)
        if command.startswith('sacct'):
            return '7_0|RUNNING|||||\n7_[1-3%4]|PENDING|||||\n'
        if command.startswith('scancel'):
            self.scancels.append(command)
            return ''
        msg = f'unexpected command {command}'
        raise AssertionError(msg)


def _cancel_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, queue: _Queue) -> tuple[list[str], Path]:
    job = tmp_path / 'j.toml'
    record = job.with_suffix('.submission.json')
    record.write_text(json.dumps({'placements': [_placement(NEAR, '7', shards=4)]}), encoding='utf-8')
    out: list[str] = []
    monkeypatch.setattr(cli, 'load_grants', lambda: Machine(session=None, grants=(NEAR,)))
    monkeypatch.setattr(cli, 'runner_for', lambda _g, *_a: queue)
    monkeypatch.setattr(cli, '_job_configs', lambda _p, _a: [Config(source=job)])
    monkeypatch.setattr(cli, '_out', out.append)
    return out, record


def test_cancel_pending_only_spares_the_started_shard_and_records_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        cli.cancel, 'main', lambda _argv: pytest.fail('submission cancel must not enter the queue door')
    )
    queue = _Queue()
    out, record = _cancel_cli(tmp_path, monkeypatch, queue)
    assert cli.main(['cancel', '-c', 'j.toml', '--pending-only']) == 0
    assert queue.scancels == ['scancel 7_1 7_2 7_3'], 'one scancel, through the runner status reads by'
    assert out == [f'{NEAR.name}: cancelled 3 shards (1, 2, 3); 1 started keep running']
    assert json.loads(record.read_text(encoding='utf-8'))['placements'][0]['cancelled'] == [1, 2, 3]


def test_cancel_without_the_flag_stops_every_active_shard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    queue = _Queue()
    out, _record = _cancel_cli(tmp_path, monkeypatch, queue)
    assert cli.main(['cancel', '-c', 'j.toml']) == 0
    assert queue.scancels == ['scancel 7_0 7_1 7_2 7_3']
    assert out == [f'{NEAR.name}: cancelled 4 shards (0, 1, 2, 3)']


def test_a_silent_grant_cancels_nothing_and_records_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out, record = _cancel_cli(tmp_path, monkeypatch, _Queue(up=False))
    assert cli.main(['cancel', '-c', 'j.toml', '--pending-only']) == 0
    assert 'nothing cancelled' in out[0]
    assert 'cancelled' not in json.loads(record.read_text(encoding='utf-8'))['placements'][0]


def test_pending_only_belongs_to_cancel(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(['status', '-c', 'j.toml', '--pending-only'])
    assert '--pending-only belongs to cancel' in capsys.readouterr().err


def test_a_recorded_cancellation_settles_status_while_sacct_still_lists_the_shard_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``scancel`` returned but accounting lags: ``gather --wait`` must not wait on a cancelled shard forever."""
    monkeypatch.setattr(jobs, 'job_states', lambda _run, ids: {i: {0: 'COMPLETED', 1: 'PENDING'} for i in ids})
    machine = Machine(session=None, grants=(NEAR,))
    cancelled = {'placements': [{**_placement(NEAR, '7', shards=2), 'cancelled': [1]}]}
    found = jobs.shard_counts(cancelled, machine, lambda _g: None)
    assert jobs.status_lines(found) == [f'{NEAR.name}: CANCELLED=1, COMPLETED=1']
    assert jobs.settled(found)
    # Planted control: without the record the same answer is still active.
    plain = {'placements': [_placement(NEAR, '7', 2)]}
    assert not jobs.settled(jobs.shard_counts(plain, machine, lambda _g: None))


def test_gather_names_a_failed_shards_kept_tail_and_the_door_that_reads_it(tmp_path: Path) -> None:
    """A shard that never returned but left its last lines: gather names the file and ``hpc log`` to read it."""
    machine, logins = _cluster()
    reach = _reach(logins)
    record = submit_job(_config(tmp_path), list(range(LARGE)), machine, reach, stamp='t0')
    logins['near'].files = '4\nfailed:2\n'
    got = gather_job(record, machine, reach, budget=10)
    where = record['placements'][0]['run_dir']
    (line,) = got.failed
    assert f'{where}/failed-2.log' in line
    assert f'python -m lab_commons.hpc log --at {NEAR.targets[0]}' in line
    assert got.failed == [line], 'PLANTED CONTROL: the far grant kept no tail and is not named'


def test_gather_wait_waits_through_a_fresh_submission_with_no_accounting_row_yet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Slurm job 8606032: gathered 19 s before it started, sacct listing no row -- zero items written as final.

    PLANTED: each shard UNKNOWN (no row) -> PENDING -> RUNNING -> COMPLETED; the one gather comes after the last.
    """
    polls = [{}, {0: 'PENDING', 1: 'PENDING'}, {0: 'RUNNING', 1: 'RUNNING'}, {0: 'COMPLETED', 1: 'COMPLETED'}]
    out, slept, gathered = _wait_cli(monkeypatch, polls)
    assert cli.main(['gather', '-c', 'j.toml', '-o', str(tmp_path / 'o.json'), '--wait']) == 0
    assert out[0] == f'{NEAR.name}: UNKNOWN=2'
    assert gathered == [1], 'gathered once, after every shard reached a terminal state'
    assert slept == [70] * 3


def test_gather_wait_on_a_shard_that_never_gets_a_row_ends_in_the_named_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _out, slept, gathered = _wait_cli(monkeypatch, [{0: 'COMPLETED'}] * 10)
    code = cli.main(['gather', '-c', 'j.toml', '-o', str(tmp_path / 'o.json'), '--wait', '--watch-minutes', '3.5'])
    assert code == cli.PENDING
    assert gathered == [], 'no empty or partial result is written as final'
    assert slept == [70] * 3, '3.5 min of 70-s polls, then one last read'
    err = capsys.readouterr().err
    assert 'gather refused' in err
    assert f'{NEAR.name}: UNKNOWN=1' in err, 'names the shards with no terminal state'
    assert 'Gather again' in err
    assert not (tmp_path / 'o.json').exists()


def test_gather_without_wait_refuses_while_a_shard_is_unknown_or_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _out, slept, gathered = _wait_cli(monkeypatch, [{0: 'RUNNING'}])
    assert cli.main(['gather', '-c', 'j.toml', '-o', str(tmp_path / 'o.json')]) == cli.PENDING
    assert (gathered, slept) == ([], [])
    assert f'{NEAR.name}: RUNNING=1, UNKNOWN=1' in capsys.readouterr().err


def test_a_fresh_submission_is_not_settled_but_unknown_is_not_active_for_retry_and_cancel() -> None:
    """``settled`` waits on UNKNOWN; :data:`ACTIVE`, which retry and cancel act on, stays the queued and running."""
    assert not jobs.settled([(NEAR.name, {'UNKNOWN': 1})])
    assert jobs.settled([(NEAR.name, {'COMPLETED': 1, 'FAILED': 1})]), 'PLANTED CONTROL: terminal is settled'
    assert 'UNKNOWN' not in jobs.ACTIVE


def test_two_free_accounts_one_on_a_costed_qos_are_one_free_tier_never_called_billed(tmp_path: Path) -> None:
    """User ruling 2026-11-12: an account NAMED costed, under QOS costed, declared billed = false is free."""
    logins = {'near': _Login('near'), 'b': _Login('b', cluster=HOLDS_COSTED)}
    machine = Machine(session=None, grants=(NEAR, FREE7))
    assert not any(g.billed for g in machine.grants)
    assert [p.grant for p in jobs.plan_job(_config(tmp_path, LONG), 4, machine, _reach(logins))] == [FREE7]
    with pytest.raises(Unplaceable) as refused:
        jobs.plan_job(_config(tmp_path, Cost(cpus=500, mem_gb=2, seconds=600)), 4, machine, _reach(logins))
    assert 'billed' not in str(refused.value)
    assert 'charged' not in str(refused.value)


@pytest.mark.parametrize('pinned', ['', f'sha = "{"a" * 40}"\n'])
def test_submit_flags_feed_the_sha_and_repo_url_pairing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], pinned: str
) -> None:
    """MEASURED: ``submit -c <job> --sha S --repo-url U`` on a job file naming no repo_url died in a traceback."""
    job, got = _submit_cli(tmp_path, monkeypatch)
    monkeypatch.setattr(
        cli, 'submit_job', lambda c, *_a, **_k: got.update(sha=c.job.sha, url=c.job.repo_url) or {'placements': []}
    )
    job.write_text(f'[job]\nname = "sweep"\nentry = "m:f"\nitems = "items.json"\n{pinned}', encoding='utf-8')
    assert cli.main(['submit', '-c', str(job), '--sha', 'b' * 40, '--repo-url', 'https://x/r.git']) == 0
    assert (got['sha'], got['url']) == ('b' * 40, 'https://x/r.git')
    with pytest.raises(SystemExit):
        cli.main(['submit', '-c', str(job), '--sha', 'b' * 40])
    err = capsys.readouterr().err
    assert '--repo-url' in err
    assert '[job] repo_url' in err
    assert 'Traceback' not in err


def test_repo_url_belongs_to_submit_and_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    job, _got = _submit_cli(tmp_path, monkeypatch)
    with pytest.raises(SystemExit):
        cli.main(['status', '-c', str(job), '--repo-url', 'https://x/r.git'])
    assert '--repo-url belongs to submit' in capsys.readouterr().err


def test_gather_names_a_failed_tail_by_its_expanded_absolute_path() -> None:
    """v1 #705: gather printed ``"$LAB_ROOT"/jobs/...``, which ``hpc log`` read literally as "does not exist"."""
    rooted = Grant(user='me', hosts=('near',), slurm_account='acct-free', partitions=('defq',), root='/work/me')
    machine, logins = Machine(session=None, grants=(rooted,)), {'near': _Login('near')}
    placement = {**_placement(rooted, '7', 4), 'run_dir': '"$LAB_ROOT"/jobs/abc/t0'}
    logins['near'].files = '4\nfailed:2\n'
    (line,) = gather_job({'placements': [placement]}, machine, _reach(logins), budget=10).failed
    assert '/work/me/jobs/abc/t0/failed-2.log' in line
    assert 'LAB_ROOT' not in line
