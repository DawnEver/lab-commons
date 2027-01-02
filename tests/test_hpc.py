"""``lab_commons.hpc`` -- parsing, planning, submission and the worker, against real output.

The fixture is ``scontrol``/``sacctmgr``/``squeue`` text captured on 2026-10-08 through the module's own
:data:`~lab_commons.hpc.slurm.PROBE_COMMAND`, host fields stripped and node, partition, QOS and account
names anonymized by one consistent mapping. Every rule is asserted against what the cluster actually
printed, so a parser that drifts from Slurm's real format reds here.
"""

from __future__ import annotations

import json
import re
import sys
import textwrap
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

import lab_commons.hpc.cluster as cluster_module
import lab_commons.hpc.config as config_module
from lab_commons.hpc.cluster import _completed, render_script, submit, throttle
from lab_commons.hpc.config import Cluster, Config, Cost, JobSpec, Limits, Policy, load_config
from lab_commons.hpc.plan import STALL_MINUTES, Unplaceable, free_slots, make_plan, quota_slots
from lab_commons.hpc.sacct import job_states, shard_states
from lab_commons.hpc.shards import one_wave
from lab_commons.hpc.slurm import parse_minutes, parse_records, parse_snapshot, parse_tres
from lab_commons.width import fits

FIXTURE = (Path(__file__).parent / '_hpc_fixtures' / 'cluster-2026-10-08.txt').read_text(encoding='utf-8')
#: The same instant with none of the caller's own jobs running -- the quota at its full width.
IDLE_CALLER = FIXTURE.split('@@@ running')[0] + '@@@ running\n'

CLUSTER = Cluster(partitions=('devq', 'shortq', 'defq', 'hmemq'), qos={'devq': 'dev'})


def test_a_value_with_spaces_stays_whole() -> None:
    record = parse_records('NodeName=n1 OS=Linux 4.18 #1 SMP State=MIXED')[0]
    assert record == {'NodeName': 'n1', 'OS': 'Linux 4.18 #1 SMP', 'State': 'MIXED'}


@pytest.mark.parametrize(
    ('text', 'minutes'),
    [('7-00:00:00', 7 * 24 * 60), ('01:00:00', 60), ('12:30', 12.5), ('90', 90), ('UNLIMITED', None), ('', None)],
)
def test_durations(text: str, minutes: float | None) -> None:
    assert parse_minutes(text) == minutes


def test_tres_keeps_the_untyped_gpu_and_megabytes() -> None:
    tres = parse_tres('cpu=96,gres/gpu:a100-full=1,gres/gpu=2,mem=360G,node=1')
    assert tres == {'cpu': 96, 'gpu': 2, 'mem': 360 * 1024}


def test_the_recorded_cluster_parses() -> None:
    snap = parse_snapshot(FIXTURE)
    assert len(snap.nodes) == 136
    assert snap.partitions['defq'].max_minutes == 7 * 24 * 60
    assert snap.quota.account == 'acct-free'
    assert snap.quota.default_qos == 'free'
    assert snap.quota.qos_minutes['free'] == 2 * 24 * 60


def test_free_is_configured_minus_allocated() -> None:
    node = next(n for n in parse_snapshot(FIXTURE).nodes if n.name == 'gpu001')
    assert node.cpus == 96 - 59
    assert node.mem_mb == 773700 - 8192 - 387072
    assert node.gpus == 0
    assert node.schedulable


def test_running_jobs_are_taken_off_the_quota() -> None:
    held = parse_snapshot(FIXTURE).quota
    assert held.cpus == 96
    assert held.remaining()['cpu'] == 0
    full = parse_snapshot(IDLE_CALLER).quota
    assert full.cpus == 96
    assert full.mem_mb == 360 * 1024
    assert full.gpus == 2


def test_a_missing_section_is_an_error_not_an_empty_cluster() -> None:
    with pytest.raises(ValueError, match='nodes'):
        parse_snapshot('@@@ partitions\n@@@ assoc\n')


def test_local_limits_only_lower_the_quota() -> None:
    snap = parse_snapshot(IDLE_CALLER)
    cost = Cost(cpus=4, mem_gb=8)
    assert quota_slots(snap, cost, Limits()) == 24
    assert quota_slots(snap, cost, Limits(cpus=40)) == 10
    assert quota_slots(snap, cost, Limits(cpus=10_000)) == 24


def test_the_plan_fits_the_shard_window_and_the_quota() -> None:
    snap = parse_snapshot(IDLE_CALLER)
    plan = make_plan(500, Cost(cpus=1, mem_gb=2, seconds=60), snap, cluster=CLUSTER, policy=Policy(), limits=Limits())
    per_shard = plan.shards[0][1] - plan.shards[0][0]
    # the quota runs 96 at once: 500 items in ONE wave need 6 a shard (submit limit alone: 5, window: 4)
    assert per_shard == 6
    assert len(plan.shards) <= plan.throttle, 'one wave: no task waits for another to finish'
    assert plan.makespan_minutes == plan.minutes, 'the makespan is the wall, never longer'
    assert plan.shards[-1][1] == 500
    assert plan.minutes == 9
    assert plan.stall_minutes == STALL_MINUTES, 'a disk that stands for minutes kills no short task'
    assert plan.partitions[0] == 'shortq'
    assert plan.qos == 'free'
    assert plan.throttle == len(plan.shards) <= 96
    assert plan.free_slots == free_slots(snap, plan.partitions, Cost(cpus=1, mem_gb=2, seconds=60))


def test_a_long_shard_skips_partitions_whose_ceiling_it_breaks() -> None:
    snap = parse_snapshot(IDLE_CALLER)
    plan = make_plan(10, Cost(seconds=3 * 3600), snap, cluster=CLUSTER, policy=Policy(), limits=Limits())
    assert plan.partitions[0] == 'shortq'  # devq's 1 h ceiling cannot hold a 4.5 h shard
    plan = make_plan(10, Cost(seconds=20 * 3600), snap, cluster=CLUSTER, policy=Policy(), limits=Limits())
    assert plan.partitions[0] == 'defq'


def test_an_item_priced_past_every_ceiling_gets_the_longest_wall_never_a_stuck_refusal() -> None:
    """Measured 2026-10-26 (Ada): an id cut after a day carried a 48 h floor, padded to a 4321-min shard.

    shortq (720) and defq under the free QOS (2880) both refused it, and every run stuck "cannot advance".
    The item is held to the longest ceiling an open candidate grants. PLANTED CONTROL: a shard of
    short items that fits keeps its own measured wall, and the partition too short for the long item
    is still never asked.
    """
    snap = parse_snapshot(IDLE_CALLER)
    seconds = [172_840.0] + [60.0] * 9
    plan = make_plan(10, Cost(), snap, cluster=CLUSTER, policy=Policy(), limits=Limits(), seconds=seconds)
    assert (plan.partitions, plan.minutes) == (('defq',), 2 * 24 * 60)
    assert plan.stall_minutes == 0, 'never past what the partition grants'
    short = make_plan(10, Cost(), snap, cluster=CLUSTER, policy=Policy(), limits=Limits(), seconds=[60.0] * 10)
    assert short.minutes < 2 * 24 * 60


def test_a_held_quota_throttles_by_the_headroom_and_records_that_none_is_left() -> None:
    """The fixture's caller holds all 96 CPUs: the array runs one at a time, and ``room`` 0 says why.

    PLANTED CONTROL: the same quota with nothing held runs every shard at once.
    """
    plan = make_plan(10, Cost(), parse_snapshot(FIXTURE), cluster=CLUSTER, policy=Policy(), limits=Limits())
    assert (plan.throttle, plan.room) == (1, 0)
    idle = make_plan(10, Cost(), parse_snapshot(IDLE_CALLER), cluster=CLUSTER, policy=Policy(), limits=Limits())
    assert (idle.throttle, idle.room) == (len(idle.shards), 96)


def test_the_throttle_is_the_memory_headroom_over_one_tasks_ask() -> None:
    """Measured 2026-10-16: 232 GB of a 360 GB ceiling held by 29 tasks of other campaigns.

    An 8 GB task fits 16 in the 128 GB left (the ceiling alone said 45); a 352 GB task fits none.
    """
    held = parse_snapshot(IDLE_CALLER + 'acct-free|1|1|8G|N/A\n' * 29)
    assert held.quota.remaining()['mem'] == (360 - 232) * 1024
    plan = make_plan(100, Cost(mem_gb=8), held, cluster=CLUSTER, policy=Policy(), limits=Limits())
    assert (plan.room, plan.throttle) == (16, min(16, len(plan.shards)))
    hog = make_plan(52, Cost(mem_gb=352.2), held, cluster=CLUSTER, policy=Policy(), limits=Limits())
    assert (hog.room, hog.throttle) == (0, 1)


def test_an_item_wider_than_the_ceiling_is_refused() -> None:
    with pytest.raises(ValueError, match='quota'):
        make_plan(10, Cost(cpus=200), parse_snapshot(IDLE_CALLER), cluster=CLUSTER, policy=Policy(), limits=Limits())


def test_the_array_never_outgrows_max_array() -> None:
    plan = make_plan(
        10_000,
        Cost(seconds=1),
        parse_snapshot(IDLE_CALLER),
        cluster=CLUSTER,
        policy=Policy(max_array=100),
        limits=Limits(),
    )
    assert len(plan.shards) <= 100


class FakeCluster:
    """A runner that records commands and answers the few a run issues."""

    def __init__(self, answers: dict[str, str]) -> None:
        """*answers* maps a substring of a command to the stdout it gets."""
        self.answers = answers
        self.calls: list[tuple[str, str | None]] = []

    def __call__(self, command: str, stdin: str | None = None) -> str:
        self.calls.append((command, stdin))
        return next((out for key, out in self.answers.items() if key in command), '')


def _config(tmp_path: Path) -> Config:
    return Config(
        job=JobSpec(name='sweep', workdir='~/proj', setup=('source .venv/bin/activate',), entry='m:f'),
        source=tmp_path / 'hpc.toml',
    )


def test_submit_writes_the_manifest_and_the_script_then_submits(tmp_path: Path) -> None:
    config = _config(tmp_path)
    plan = make_plan(
        10, Cost(seconds=60), parse_snapshot(IDLE_CALLER), cluster=CLUSTER, policy=Policy(), limits=Limits()
    )
    fake = FakeCluster({'sbatch': '7654321\n'})
    sub = submit(fake, plan, config, list(range(10)), stamp='t0')
    assert sub.job_id == '7654321'
    assert sub.run_dir == '~/proj/.lab-hpc/sweep-t0'
    manifest = json.loads(fake.calls[0][1] or '')
    assert manifest['shards'] == [list(s) for s in plan.shards]
    assert '--qos=dev' in (fake.calls[1][1] or '')
    assert f'--array=0-{len(plan.shards) - 1}%{plan.throttle}' in fake.calls[2][0]


def test_a_resubmit_reuses_the_run_and_names_only_its_shards(tmp_path: Path) -> None:
    plan = make_plan(
        10, Cost(seconds=60), parse_snapshot(IDLE_CALLER), cluster=CLUSTER, policy=Policy(), limits=Limits()
    )
    fake = FakeCluster({'sbatch': '99\n'})
    submit(fake, plan, _config(tmp_path), list(range(10)), stamp='t0', only=[2, 0])
    assert len(fake.calls) == 1
    assert '--array=0,2%' in fake.calls[0][0]


def test_the_script_keeps_home_expandable(tmp_path: Path) -> None:
    plan = make_plan(
        10, Cost(seconds=60), parse_snapshot(IDLE_CALLER), cluster=CLUSTER, policy=Policy(), limits=Limits()
    )
    script = render_script(plan, _config(tmp_path), '~/proj/.lab-hpc/sweep-t0')
    assert 'cd "$HOME"/proj' in script
    assert 'source .venv/bin/activate' in script
    assert script.startswith('#!/bin/bash\n#SBATCH --job-name=sweep')


def test_a_gpu_plan_asks_slurm_for_its_gpus_by_the_one_dimension_name(tmp_path: Path) -> None:
    """``--gres=gpu:N`` is derived from the plan's GPUs; untested live (no cluster reachable), the mapping is pinned.

    PLANTED CONTROL: a plan of no GPU asks for no GRES.
    """
    plan = make_plan(
        10, Cost(seconds=60), parse_snapshot(IDLE_CALLER), cluster=CLUSTER, policy=Policy(), limits=Limits()
    )
    assert '--gres' not in render_script(plan, _config(tmp_path), '~/r')
    assert '#SBATCH --gres=gpu:2' in render_script(replace(plan, gpus=2), _config(tmp_path), '~/r')


def test_states_expand_pending_ranges_and_a_resubmit_supersedes() -> None:
    """The resubmit (job 2) is listed FIRST by sacct, yet still supersedes: order is the job ids', not the output's."""
    fake = FakeCluster({'-j 1,2 ': '2_1|RUNNING\n1_0|COMPLETED\n1_1|FAILED\n1_[2-3%4]|PENDING\n'})
    assert shard_states(fake, ['1', '2']) == {0: 'COMPLETED', 1: 'RUNNING', 2: 'PENDING', 3: 'PENDING'}
    assert len(fake.calls) == 1, 'one sacct over every job id'


def test_job_states_answers_every_job_from_one_sacct_and_ignores_a_job_not_asked_for() -> None:
    fake = FakeCluster({'-j 11,12 ': '11_0|RUNNING\n12_[0-1]|PENDING\n99_0|FAILED\n'})
    assert job_states(fake, ['11', '12']) == {'11': {0: 'RUNNING'}, '12': {0: 'PENDING', 1: 'PENDING'}}
    assert len(fake.calls) == 1
    assert job_states(fake, []) == {}
    assert len(fake.calls) == 1, 'no job id, no ssh'


def test_submit_keeps_the_run_dir_token_for_the_node_to_bind(tmp_path: Path) -> None:
    """#1739: the submit side's run dir is a shell string (``"$LAB_ROOT"/...``); only the node knows its path."""
    plan = make_plan(
        2, Cost(seconds=60), parse_snapshot(IDLE_CALLER), cluster=CLUSTER, policy=Policy(), limits=Limits()
    )
    fake = FakeCluster({'sbatch': '5\n'})
    items = [{'out': '{run_dir}/0', 'args': ['{run_dir}', 3]}, {'out': '/fixed/1'}]
    submit(fake, plan, _config(tmp_path), items, stamp='t1')
    manifest = json.loads(fake.calls[0][1] or '')
    assert manifest['items'] == items


def test_config_round_trip_and_typos_are_refused(tmp_path: Path) -> None:
    path = tmp_path / 'hpc.toml'
    path.write_text(
        '[cost]\ncpus = 2\nmem = "4 GiB"\nwall = "90 s"\n[job]\nitems = "items.json"\n'
        '[policy]\nlongest_shard = "30 min"\nstall = "1 h"\npoll = "2 min"\n',
        encoding='utf-8',
    )
    config = load_config(path)
    assert config.policy.shard_minutes_max == pytest.approx(30.0, abs=1e-9)
    assert config.policy.stall_minutes == pytest.approx(60.0, abs=1e-9)
    assert config.policy.poll_seconds == pytest.approx(120.0, abs=1e-9)
    assert config.cost == Cost(cpus=2, mem_gb=4, seconds=90)
    assert config.items_path() == tmp_path / 'items.json'
    path.write_text('[cost]\ncpu = 2\n', encoding='utf-8')
    with pytest.raises(ValueError, match='unknown keys'):
        load_config(path)


@pytest.mark.parametrize('moved', ['cluster', 'limits'])
def test_where_a_job_runs_is_not_the_job_files_to_say(tmp_path: Path, moved: str) -> None:
    """Host, account, partitions and the share moved to the machine's grants file."""
    path = tmp_path / 'hpc.toml'
    path.write_text(f'[{moved}]\n', encoding='utf-8')
    with pytest.raises(ValueError, match=f"unknown sections \\['{moved}'\\]"):
        load_config(path)


def test_fits_is_the_tightest_dimension() -> None:
    assert fits({'cpu': 96, 'memory': 360 * 2**30}, {'cpu': 4, 'memory': 32 * 2**30}) == 11
    assert fits({'cpu': 96, 'memory': None}, {'cpu': 4, 'memory': 1}) == 24
    assert fits({'cpu': 96}, {'cpu': 1, 'gpu': 0}) == 96
    assert fits({'cpu': 96}, {'cpu': 1, 'gpu': 1}) == 0, 'an unread capacity is not an unlimited one'
    with pytest.raises(ValueError, match='DIMENSIONS'):
        fits({'cpu': 1}, {'cores': 1})


def test_stdin_reaches_the_child_byte_for_byte() -> None:
    """A text-mode pipe on Windows turned the script's LF into CRLF and sbatch refused it."""
    echo = [sys.executable, '-c', 'import sys; sys.stdout.write(repr(sys.stdin.buffer.read()))']
    assert _completed(echo, 'a\nb\n') == repr(b'a\nb\n')


def test_a_cut_connection_says_so_and_never_the_banner_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """2026-12-30: ssh prints three ``** `` lines on every connection to an old server; they stood as the cause."""
    banner = b'** WARNING: connection is not using a post-quantum key exchange algorithm.\n** See https://openssh.com\n'
    said = {'err': banner}

    def run(argv: list[str], **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(args=argv, returncode=255, stdout=b'half an answer', stderr=said['err'])

    monkeypatch.setattr(cluster_module._door, 'run', run)
    with pytest.raises(cluster_module.Unreachable, match=r'reach me@h: the connection ended after \d+ s'):
        _completed(['ssh', 'me@h', 'ls'], None)
    said['err'] = banner + b'ssh: connect to host h port 22: Connection timed out\n'
    with pytest.raises(cluster_module.Unreachable, match='reach me@h: ssh: connect to host h port 22: Connection'):
        _completed(['ssh', 'me@h', 'ls'], None)


def test_a_small_batch_fits_the_dev_qos_submit_limit() -> None:
    snap = parse_snapshot(IDLE_CALLER)
    plan = make_plan(3, Cost(seconds=60), snap, cluster=CLUSTER, policy=Policy(), limits=Limits())
    assert plan.partitions[0] == 'devq'
    assert len(plan.shards) <= (snap.quota.qos_max_submit['dev'] or 0)


def test_queued_jobs_use_up_the_submit_room() -> None:
    snap = parse_snapshot(IDLE_CALLER + '@@@ queued\n' + 'dev\n' * 4)
    assert snap.quota.submit_room('dev') == 0
    plan = make_plan(3, Cost(seconds=60), snap, cluster=CLUSTER, policy=Policy(), limits=Limits())
    assert plan.partitions[0] == 'shortq'


def test_a_throttle_on_an_array_that_already_finished_is_a_no_op_and_any_other_refusal_raises() -> None:
    """Ada 2026-10-20: a live re-throttle met ``1000003_12: Job has already finished``, exit 1, and the run was dropped.

    The array ended between the sacct read and the update: there is nothing left to throttle. PLANTED
    CONTROL: any other scontrol refusal still raises.
    """

    def finished(_command: str, _stdin: object) -> str:
        msg = 'ssh exited 1: scontrol: error: 1000003_12: Job has already finished'
        raise RuntimeError(msg)

    throttle(finished, '1000003', 4)  # no raise

    def refused(_command: str, _stdin: object) -> str:
        msg = 'ssh exited 1: scontrol: error: Access/permission denied'
        raise RuntimeError(msg)

    with pytest.raises(RuntimeError, match='permission denied'):
        throttle(refused, '1000003', 4)


@pytest.mark.parametrize(
    ('section', 'old', 'line'),
    [
        ('cost', 'mem_gb = 4', 'write mem = "4 GiB"'),
        ('cost', 'seconds = 90', 'write wall = "90 s"'),
        ('policy', 'shard_minutes_min = 5', 'write shortest_shard = "5 min"'),
        ('policy', 'shard_minutes_max = 30', 'write longest_shard = "30 min"'),
        ('policy', 'stall_minutes = 30', 'write stall = "30 min"'),
        ('policy', 'poll_seconds = 120', 'write poll = "120 s"'),
    ],
)
def test_a_unit_suffixed_job_key_is_refused_with_its_new_line(
    tmp_path: Path, section: str, old: str, line: str
) -> None:
    """FORMATS-MIGRATE-ONCE (user ruling 2026-11-25): the old key is never read; its refusal is its migration."""
    path = tmp_path / 'hpc.toml'
    path.write_text(f'[{section}]\n{old}\n', encoding='utf-8')
    with pytest.raises(ValueError, match=re.escape(line)):
        load_config(path)


def test_a_bare_job_quantity_is_refused_naming_its_key(tmp_path: Path) -> None:
    """PLANTED: the defect the ruling names -- a number whose unit is nowhere."""
    path = tmp_path / 'hpc.toml'
    path.write_text('[cost]\nmem = 4\n', encoding='utf-8')
    with pytest.raises(ValueError, match=r'\[cost\] mem = 4 is a bare number'):
        load_config(path)


def test_every_job_file_example_the_package_documents_loads(tmp_path: Path) -> None:
    """The ``Example::`` job file in :mod:`lab_commons.hpc.config` is the one the package documents; it must load.

    PLANTED: the same example with a retired ``mem_gb`` line is refused, so this test can say no.
    """
    doc = config_module.__doc__ or ''
    block = doc.split('Example::', 1)[1].split('\n\nA QUANTITY', 1)[0]
    example = textwrap.dedent(block)
    assert '[cost]' in example
    assert '[policy]' in example
    path = tmp_path / 'hpc.toml'
    path.write_text(example, encoding='utf-8')
    config = load_config(path)
    assert config.cost.mem_gb == pytest.approx(2.0, abs=1e-9)  # GiB
    assert config.cost.seconds == pytest.approx(90.0, abs=1e-9)  # s
    assert config.policy.shard_minutes_max == pytest.approx(30.0, abs=1e-9)  # min

    path.write_text(example.replace('mem = "2 GiB"', 'mem_gb = 2'), encoding='utf-8')
    with pytest.raises(ValueError, match=re.escape('write mem = "2 GiB"')):
        load_config(path)


def test_a_qos_the_account_does_not_hold_is_never_planned() -> None:
    """#292: a costed account asked shortq under qos 'free' it does not hold; sbatch refused the pair."""
    costed = IDLE_CALLER.replace('@@@ qos\n', 'acct-paid||costed|costed|cpu=96,mem=360G||\n@@@ qos\n')
    snap = parse_snapshot(costed, account='acct-paid')
    assert snap.quota.qos_allowed == ('costed',)
    cluster = Cluster(partitions=('devq', 'shortq'), qos={'devq': 'dev'}, account_qos='free')
    with pytest.raises(Exception, match=r"qos 'free' not held by account 'acct-paid'"):
        make_plan(10, Cost(seconds=60), snap, cluster=cluster, policy=Policy(), limits=Limits())
    legal = make_plan(10, Cost(seconds=60), snap, cluster=replace(cluster, account_qos=''), policy=Policy(),
                      limits=Limits())  # fmt: skip
    assert legal.qos == 'costed'
    assert 'devq' not in legal.partitions, 'dev is not held by acct-paid either'


def test_items_that_pack_past_longest_shard_wait_in_a_second_wave() -> None:
    """2026-12-25: a class of 66 items that runs 4 at once was refused at every tick, and its round with it."""
    snap = parse_snapshot(IDLE_CALLER)
    policy = Policy(shard_minutes_max=60, safety=1.0)
    plan = make_plan(66, Cost(seconds=6 * 60), snap, cluster=CLUSTER, policy=policy, limits=Limits(cpus=4))
    assert plan.throttle == 4
    assert len(plan.shards) > plan.throttle, 'more tasks than run at once: the rest wait in the array'
    assert plan.minutes <= 60
    assert plan.makespan_minutes > plan.minutes
    one = make_plan(20, Cost(seconds=6 * 60), snap, cluster=CLUSTER, policy=policy, limits=Limits(cpus=4))
    assert len(one.shards) == 4, 'PLANTED CONTROL: what fits one wave stays one wave'


def test_items_packed_past_longest_shard_are_refused_with_the_remedy_and_a_long_item_alone_is_not() -> None:
    """#1748: items that each fit `longest_shard` were packed into one task past it for want of submit room.

    PLANTED CONTROL: a single item longer than `longest_shard` by itself is planned, never refused.
    """
    snap = parse_snapshot(IDLE_CALLER)
    policy = Policy(shard_minutes_max=58, safety=1.0, max_array=2)
    with pytest.raises(Unplaceable, match=r'longest_shard[\s\S]*--only'):
        make_plan(5, Cost(seconds=30 * 60), snap, cluster=CLUSTER, policy=policy, limits=Limits(cpus=1))
    alone = make_plan(1, Cost(seconds=90 * 60), snap, cluster=CLUSTER, policy=policy, limits=Limits(cpus=1))
    assert (alone.shards, alone.minutes) == (((0, 1),), 90)


def test_where_memory_comes_with_the_cpus_it_is_asked_through_them() -> None:
    """2026-12-31, Cirrus: "Please do not specify memory". 20 GB at 2586 MB a CPU is 8 CPUs; ranks still divide them.

    PLANTED CONTROL: a partition that states no share is asked for the memory itself, on the CPUs written.
    """
    snap = parse_snapshot(IDLE_CALLER)
    own = make_plan(4, Cost(cpus=2, mem_gb=20), snap, cluster=CLUSTER, policy=Policy(), limits=Limits())
    assert (own.cpus, own.mem_asked) == (2, f'--mem={20 * 1024}M')
    shared = replace(snap, partitions={n: replace(p, mem_per_cpu_mb=2586) for n, p in snap.partitions.items()})
    plan = make_plan(4, Cost(cpus=2, mem_gb=20), shared, cluster=CLUSTER, policy=Policy(), limits=Limits())
    assert (plan.cpus, plan.mem_asked, plan.mem_mb) == (8, '', 20 * 1024)
    ranks = make_plan(1, Cost(cpus=6, tasks=3, mem_gb=20), shared, cluster=CLUSTER, policy=Policy(), limits=Limits())
    assert ranks.cpus == 9
    script = render_script(plan, Config(job=JobSpec(name='j', entry='m:f', workdir='/w')), '/r')
    assert '--mem' not in script
    assert '--cpus-per-task=8' in script


def test_a_partitions_memory_share_is_read_and_unlimited_is_none() -> None:
    line = 'PartitionName=p State=UP MaxTime=UNLIMITED MaxMemPerCPU={}'
    for said, read in (('2586', 2586), ('UNLIMITED', None), ('0', None)):
        text = IDLE_CALLER.replace('@@@ partitions\n', '@@@ partitions\n' + line.format(said) + '\n')
        assert parse_snapshot(text).partitions['p'].mem_per_cpu_mb == read


def test_an_item_that_fills_a_shard_gets_one_to_itself_and_a_wave_is_cut_to_half_an_hour() -> None:
    """2027-01-02: 57 of 59 tasks of a round had ended within 35 minutes, and two ran four hours on."""
    policy = Policy(safety=1.0)
    shards, _ = one_wave([60.0, 60.0, 1200.0, 60.0], policy, None, at_once=90, ceiling=None)
    assert (2, 3) in shards, 'twenty minutes of one item, never behind the short ones before it'
    many = [120.0] * 120
    shards, minutes = one_wave(many, policy, 90, at_once=4, ceiling=None)
    assert minutes <= 30, 'four at once would hold an hour each: the queue has room for more, shorter tasks'
    behind = [2.0] * 3000 + [7200.0] + [2.0] * 3000
    shards, _ = one_wave(behind, policy, 400, at_once=2, ceiling=None)
    assert (3000, 3001) in shards, 'nothing stands behind an item of two hours, though only two tasks run at once'
    assert max(sum(behind[a:b]) for a, b in shards if b - a > 1) <= 1800
    _, minutes = one_wave(many, policy, 4, at_once=4, ceiling=None)
    assert minutes == 60, 'PLANTED CONTROL: no room for more tasks, so the aim gives way and nothing is refused'
