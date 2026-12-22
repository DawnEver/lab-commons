"""``lab_commons.hpc`` grants, shared-account allocation and the remote run -- against the recorded cluster.

Usage per session is never stored: it is read back from the ``--comment`` tag every job carries, so
these tests feed the probe's ``@@@ shared`` section the way ``squeue -r -o "%C|%m|%D|%k|%j"`` prints it.
"""

from __future__ import annotations

import hashlib
import tarfile
import tomllib
from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from lab_commons.config import CONFIG_ENV
from lab_commons.hpc import __main__ as cli
from lab_commons.hpc import cluster as cluster_module
from lab_commons.hpc import grants as grants_module
from lab_commons.hpc.builds import Builds
from lab_commons.hpc.cluster import Unreachable, failover_runner, render_script
from lab_commons.hpc.config import Config, Cost, JobSpec, Limits, Policy
from lab_commons.hpc.grants import DEFAULT_VERIFICATION_CONCURRENT_CORES, Grant, Machine, Session, load_grants
from lab_commons.hpc.jobs import built_config, plan_job
from lab_commons.hpc.needsets import Vocabulary
from lab_commons.hpc.plan import Unplaceable, allocate, free_slots, headroom, make_plan, plan_on, spend
from lab_commons.hpc.shell import (
    RunSpec,
    build_script,
    collect_command,
    fetch_script,
    group_items,
    parse_collection_errors,
    parse_ids,
)
from lab_commons.hpc.slurm import PROBE_COMMAND, Held, parse_snapshot, parse_usage, probe_command

FIXTURE = (Path(__file__).parent / '_hpc_fixtures' / 'cluster-2026-10-08.txt').read_text(encoding='utf-8')
IDLE = FIXTURE.split('@@@ running')[0] + '@@@ running\n'
GRANT = Grant(user='me', hosts=('login.example',), slurm_account='acct-free', partitions=('shortq', 'defq'))
SHA = 'a' * 40
WIDE = Session(name='ws-a', tasks=1000, cpus=10000, mem_gb=100000)


def _snap(shared: str = '', running: str = '', *, pending: str = '') -> object:
    """*shared* RUNS and *pending* waits: ``<cpus> <comment>`` per task, each one 1 GB one-node ``squeue -r`` row.

    A running task is listed in ``@@@ running`` (what the quota charges) and ``@@@ shared``; a pending one in
    ``@@@ shared`` and ``@@@ pending``, as the probe reports them. *running* is raw extra ``@@@ running`` text.
    """
    run = [line.partition(' ') for line in shared.splitlines()]
    wait = [line.partition(' ') for line in pending.splitlines()]
    charged = ''.join(f'acct-free|{cpus}|1|1G|N/A\n' for cpus, _, _ in run)
    rows = ''.join(f'{cpus}|1G|1|{comment}\n' for cpus, _, comment in run + wait)
    pends = ''.join(f'{cpus}|1G|1\n' for cpus, _, _ in wait)
    return parse_snapshot(IDLE + charged + running + '@@@ shared\n' + rows + '@@@ pending\n' + pends, 'acct-free')


# -- the grants table -------------------------------------------------------------------------------------


def _table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    path = tmp_path / 'config.toml'
    path.write_text(text, encoding='utf-8')
    monkeypatch.setenv(CONFIG_ENV, str(path))


def test_a_machine_holds_several_grants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _table(
        tmp_path,
        monkeypatch,
        """
[hpc]
reach = ["research"]
[hpc.clusters.one]
hosts = ["login2", "login1"]
partitions = ["shortq"]
slurm_accounts = { acct-free = { billed = false } }
[hpc.clusters.two]
hosts = ["other"]
slurm_accounts = { x = { billed = false } }
[[hpc.grant]]
user = "me"
cluster = "one"
slurm_account = "acct-free"
role = "research"
[[hpc.grant]]
user = "me"
cluster = "two"
slurm_account = "x"
role = "research"
priority = 2
""",
    )
    monkeypatch.setenv('LC_HPC_SESSION', 'ws-a')
    machine = load_grants()
    assert machine.session == Session(name='ws-a'), 'no machine file holds a share: it is derived'
    assert machine.comment == 'lc:session=ws-a'
    assert [g.account for g in machine.grants] == [('me', 'acct-free'), ('me', 'x')]
    assert machine.grants[0].targets == ('me@login2', 'me@login1'), 'hosts keep their order'
    assert machine.grants[0].name == 'me@login2 (acct-free)'
    assert machine.grants[0].cluster().partitions == ('shortq',)
    assert machine.grants[1].priority == 2
    assert not machine.grants[0].same_cluster(machine.grants[1])


_CLUSTER = 'reach = ["r"]\n[clusters.c]\nhosts = ["h"]\nslurm_accounts = { s = { billed = false } }\n'
_ROW = '[[grant]]\nuser = "u"\ncluster = "c"\nslurm_account = "s"\nrole = "r"\n'
_BUDGETED = 'billed = false, budget = { core_time = "1 h", since = "2026-01-01", until = "2027-01-01" }'


def _grant(**extra: object) -> str:
    """One declared cluster and one grant on it, the grant carrying *extra* keys."""
    return _CLUSTER + _ROW + ''.join(f'{k} = {v}\n' for k, v in extra.items())


@pytest.mark.parametrize(
    ('table', 'match'),
    [
        ({}, r'no \[hpc\] table'),
        (_grant() + _ROW, 'granted twice'),
        (_grant(cpus='64'), r'\[\[hpc\.grant\]\] cpus is retired.*admission fits'),
        (_grant(key='"x"'), 'unknown keys'),
        (_grant(account='"u@h"'), 'unknown keys'),
        (_grant(hosts='["h"]'), r'\[\[hpc\.grant\]\] hosts is retired.*\[hpc\.clusters'),
        (_grant(costed='true'), r'\[\[hpc\.grant\]\] costed is retired.*billed'),
        (_grant().replace('hosts = ["h"]', 'hosts = []'), 'declares its login hosts'),
        (_grant().replace('role = "r"\n', ''), 'declares no role'),
        (_grant().replace('cluster = "c"', 'cluster = "elsewhere"'), 'names cluster'),
        (_grant().replace('{ s = {', '{ t = {'), 'names slurm_account'),
        (_grant().replace('billed = false', _BUDGETED), 'a budget belongs to a billed account'),
        (_grant().replace('billed = false', 'billed = false, cores = 0'), 'cores is a whole number of cores >= 1'),
        (_grant().replace('reach = ["r"]\n', ''), 'reach must list the roles'),
        (
            _grant().replace('hosts = ["h"]', 'hosts = ["h"]\nexclude_nodes = "comp047"'),
            r'exclude_nodes is a list of entries',
        ),
        (_grant().replace('hosts = ["h"]', 'hosts = ["h"]\nexclude_nodes = ["comp047"]'), r'temporary and evidenced'),
        (
            _grant().replace('hosts = ["h"]', 'hosts = ["h"]\nexclude_nodes = [{ node = "c" }]'),
            r'temporary and evidenced',
        ),
        (
            _grant().replace(
                'hosts = ["h"]', 'hosts = ["h"]\nexclude_nodes = [{ node = "", until = 2099-01-01, evidence = "e" }]'
            ),
            r'node is one node name',
        ),
        (
            _grant().replace(
                'hosts = ["h"]', 'hosts = ["h"]\nexclude_nodes = [{ node = "a,b", until = 2099-01-01, evidence = "e" }]'
            ),
            r'node is one node name',
        ),
        (
            _grant().replace(
                'hosts = ["h"]',
                'hosts = ["h"]\nexclude_nodes = [{ node = "c[1-2]", until = 2099-01-01, evidence = "e" }]',
            ),
            r'node is one node name',
        ),
        (
            _grant().replace(
                'hosts = ["h"]', 'hosts = ["h"]\nexclude_nodes = [{ node = "c", until = "2099-01-01", evidence = "e" }]'
            ),
            r'until is a TOML date',
        ),
        (
            _grant().replace(
                'hosts = ["h"]',
                'hosts = ["h"]\nexclude_nodes = [{ node = "c", until = 2099-01-01T00:00:00, evidence = "e" }]',
            ),
            r'until is a TOML date',
        ),
        (
            _grant().replace(
                'hosts = ["h"]', 'hosts = ["h"]\nexclude_nodes = [{ node = "c", until = 2099-01-01, evidence = " " }]'
            ),
            r'evidence names why',
        ),
        (_grant(concurrent_cores='0'), 'concurrent_cores is a whole number of cores >= 1'),
        (_grant(concurrent_cores='"16"'), 'concurrent_cores is a whole number of cores >= 1'),
        ({'grant': [], 'reach': []}, r'no \[\[hpc\.grant\]\]'),
    ],
)
def test_a_bad_grants_table_is_refused_by_name(table: str | dict, match: str) -> None:
    raw = table if isinstance(table, dict) else tomllib.loads(table)
    with pytest.raises(ValueError, match=match):
        load_grants(raw)


def test_a_grant_declares_its_role_and_the_roles_table_is_carried_uninterpreted() -> None:
    """A workstation's machine file names each grant's role and an ``[hpc.roles.<name>]`` table; dev-lab reads them.

    lab-commons carries both and interprets neither. PLANTED CONTROL: an unknown grant key is still refused by name.
    """
    raw = tomllib.loads(_grant() + '[roles.r]\nanything = 1\n')
    machine = load_grants(raw)
    assert machine.grants[0].role == 'r'
    assert machine.roles == {'r': {'anything': 1}}
    assert load_grants(tomllib.loads(_grant())).roles == {}
    with pytest.raises(ValueError, match=r"unknown keys \['rolle'\]"):
        load_grants(tomllib.loads(_grant(rolle='"verify"')))


def test_no_machine_file_refuses_by_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(CONFIG_ENV, str(tmp_path / 'absent.toml'))
    with pytest.raises(ValueError, match=r'absent\.toml \[hpc\]: no \[hpc\] table'):
        load_grants()


# -- login-host failover ---------------------------------------------------------------------------------


class _Host:
    def __init__(self, target: str, *, up: bool) -> None:
        self.target, self.up, self.commands = target, up, []

    def __call__(self, command: str, stdin: str | None = None) -> str:
        self.commands.append(command)
        if not self.up:
            msg = f'ssh could not reach {self.target}'
            raise Unreachable(msg)
        return f'{self.target}:{command}'


def test_an_unreachable_first_host_fails_over_and_the_second_stays_chosen() -> None:
    down, up = _Host('me@h1', up=False), _Host('me@h2', up=True)
    run = failover_runner([(down.target, down), (up.target, up)])
    assert run('hostname', None) == 'me@h2:hostname'
    assert run('squeue', None) == 'me@h2:squeue'
    assert down.commands == ['hostname'], 'a host that did not answer is not asked again'


def test_no_host_answering_names_every_host() -> None:
    run = failover_runner([('me@h1', _Host('me@h1', up=False)), ('me@h2', _Host('me@h2', up=False))])
    with pytest.raises(Unreachable, match=r'me@h1.*me@h2'):
        run('true', None)


def test_a_failing_command_is_not_a_failover() -> None:
    def broken(_command: str, _stdin: str | None = None) -> str:
        msg = 'ssh exited 1: sbatch: error'
        raise RuntimeError(msg)

    second = _Host('me@h2', up=True)
    run = failover_runner([('me@h1', broken), ('me@h2', second)])
    with pytest.raises(RuntimeError, match='sbatch'):
        run('sbatch x', None)
    assert second.commands == []


def test_runner_for_tries_the_grants_targets_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []

    def fake(argv: list[str], _stdin: object = None, _timeout: float = 0) -> str:
        seen.append(argv)
        if argv[-2] == 'me@h1':
            msg = 'ssh could not reach me@h1'
            raise Unreachable(msg)
        return 'ok'

    monkeypatch.setattr(cluster_module, '_completed', fake)
    grant = Grant(user='me', hosts=('h1', 'h2'), slurm_account='a')
    assert cluster_module.runner_for(grant)('true', None) == 'ok'
    assert [a[-2] for a in seen] == ['me@h1', 'me@h2']
    assert 'BatchMode=yes' in seen[0]
    assert any(a.startswith('ConnectTimeout=') for a in seen[0])


# -- live usage is read, never stored --------------------------------------------------------------------


def test_usage_is_tasks_cpus_and_memory_summed_per_session_tag() -> None:
    usage = parse_usage(
        '16|64G|1|lc:session=ws-a\n8|2G|1|lc:session=ws-b\n4|1G|2|lc:session=ws-a\n2|1G|1|(null)\n1|500M|1|\n'
    )
    assert usage == {
        'ws-a': Held(tasks=2, cpus=20, mem_mb=66 * 1024),
        'ws-b': Held(tasks=1, cpus=8, mem_mb=2048),
        '': Held(tasks=2, cpus=3, mem_mb=1524),
    }
    # Planted control: the retired workstation tag is no session's, so it is counted untagged.
    assert parse_usage('8|1G|1|lc:ws=ws-a\n') == {'': Held(tasks=1, cpus=8, mem_mb=1024)}


def test_the_usage_question_rides_the_one_probe_counts_every_pending_task_and_stays_about_the_caller() -> None:
    assert probe_command() == PROBE_COMMAND
    command = probe_command('acct-free')
    assert command.startswith(PROBE_COMMAND)
    assert 'squeue -h --me -r -t PENDING,RUNNING -A acct-free -o "%C|%m|%D|%k|%j"' in command


def test_headroom_is_the_quota_less_every_job_held_with_no_share_carved_out() -> None:
    assert headroom(_snap()) == 96
    assert headroom(_snap('16 lc:session=ws-a\n')) == 80
    assert headroom(_snap('48 lc:session=ws-b\n24 lc:session=ws-a\n')) == 24, 'every box holds against the quota alike'
    assert headroom(_snap('90 (null)\n')) == 6, 'an untagged job counts too'
    assert headroom(_snap('100 lc:session=ws-a\n')) == 0


def test_the_quota_charges_running_cpus_only_and_pending_work_waits_beside_it() -> None:
    """Ada 2026-12-11: GrpTRES cpu=600, 80 CPU running, 512 pending on Priority -- the plan refused at 8 CPU free."""
    assert headroom(_snap(pending='16 (null)\n' * 30)) == 96, 'pending tasks hold none of the running quota'
    assert headroom(_snap('16 (null)\n', pending='16 (null)\n' * 30)) == 80, 'only the running one is charged'
    assert headroom(_snap('16 lc:session=ws-a\n' * 6, pending='16 (null)\n')) == 0, 'PLANTED CONTROL: 96 running'
    assert headroom(_snap('16 (null)\n', pending='16 (null)\n' * 3), ceiling=64) == 0, 'the ceiling counts both'
    assert headroom(_snap('16 (null)\n', pending='16 (null)\n' * 2), ceiling=64) == 16


def test_no_room_names_what_runs_what_pends_whose_and_the_door() -> None:
    snapshot = _snap('16 (null)\n' * 6, pending='16 lc:session=ws-a\n' * 2)
    with pytest.raises(Unplaceable) as refused:
        plan_on(GRANT, snapshot, 1, Cost(cpus=16, seconds=60), session=None, policy=Policy())
    said = str(refused.value)
    assert 'bound by quota 96.0 on your running CPU' in said
    assert 'running 96 CPU, pending 32 CPU' in said
    assert 'untagged=96' in said
    assert 'ws-a=32' in said
    assert 'untagged = yours without lc:session' in said
    assert 'lab_commons.hpc status -c <job>' in said, 'the door to why each shard waits'
    capped = replace(GRANT, concurrent_cores=16)
    with pytest.raises(Unplaceable, match='bound by concurrent_cores 16 on your running \\+ pending CPU'):
        plan_on(capped, _snap(pending='16 (null)\n'), 1, Cost(cpus=16, seconds=60), session=None, policy=Policy())
    # Planted control: the same pending work under the quota plans.
    plan_on(GRANT, _snap(pending='16 (null)\n' * 6), 1, Cost(cpus=16, seconds=60), session=None, policy=Policy())


def test_headroom_is_held_to_the_grants_concurrent_core_ceiling_pending_and_running_alike() -> None:
    assert headroom(_snap(), ceiling=16) == 16, 'the ceiling, not the quota of 96, bounds what runs at once'
    assert headroom(_snap('10 lc:session=ws-a\n'), ceiling=16) == 6, 'every held task counts against the ceiling'
    assert headroom(_snap('20 (null)\n'), ceiling=16) == 0, 'over the ceiling is no room, never negative'
    assert headroom(_snap('90 (null)\n'), ceiling=100) == 6, 'the quota still binds below the ceiling'
    assert headroom(_snap()) == 96, 'PLANTED CONTROL: no ceiling, the quota alone'


def _verification(**extra: object) -> str:
    return _grant(**extra).replace('"r"', '"verification"')


def test_only_a_verification_grant_is_capped_by_default_and_a_declared_ceiling_wins() -> None:
    """U-HPC-CONCURRENT (2026-12-04): 16 at once because verification's main job is testing; research has no cap."""
    verifier = load_grants(tomllib.loads(_verification())).grants[0]
    assert verifier.concurrent_cores == DEFAULT_VERIFICATION_CONCURRENT_CORES == 16
    assert load_grants(tomllib.loads(_grant())).grants[0].concurrent_cores is None, 'research: quota only'
    assert load_grants(tomllib.loads(_grant(concurrent_cores='48'))).grants[0].concurrent_cores == 48
    assert load_grants(tomllib.loads(_verification(concurrent_cores='32'))).grants[0].concurrent_cores == 32


def test_a_grants_ceiling_derives_from_its_slurm_account_and_names_its_source() -> None:
    """D182/D183 (2026-12-10): the core limit is a fact of the Slurm ACCOUNT, derived per grant, never per grant."""
    declared = _verification().replace('billed = false', 'billed = false, cores = 90')
    verifier = load_grants(tomllib.loads(declared)).grants[0]
    assert verifier.concurrent_cores == 90
    assert verifier.concurrent_cores_source == 's cores = 90 (declared; s GrpTRES cpu not yet measured)'
    research = load_grants(tomllib.loads(declared.replace('"verification"', '"r"'))).grants[0]
    assert research.concurrent_cores == 90, "the account's limit binds every role on it"
    override = load_grants(tomllib.loads(declared + 'concurrent_cores = 32\n')).grants[0]
    assert (override.concurrent_cores, override.concurrent_cores_source) == (32, '[[hpc.grant]] concurrent_cores = 32')
    default = load_grants(tomllib.loads(_verification())).grants[0]
    assert default.concurrent_cores == 16
    assert default.concurrent_cores_source == 'verification default 16 (s GrpTRES cpu not yet measured)'


def test_the_request_cap_is_its_own_field_derived_grant_then_account_then_family() -> None:
    """User 2026-12-10: 16 cores caps test requests OUTSIDE CI; CI parts read the account's ``cores``."""
    declared = _verification().replace('billed = false', 'billed = false, cores = 90')
    plain = load_grants(tomllib.loads(declared)).grants[0]
    assert (plain.request_cores, plain.request_cores_source) == (16, 'request_cores = 16 (family default)')
    assert plain.concurrent_cores == 90, 'CI still reads the account cores'
    family = load_grants(tomllib.loads('request_cores = 12' + chr(10) + declared)).grants[0]
    assert (family.request_cores, family.request_cores_source) == (12, '[hpc] request_cores = 12')
    account = declared.replace('cores = 90', 'cores = 90, request_cores = 10')
    by_account = load_grants(tomllib.loads(account)).grants[0]
    assert (by_account.request_cores, by_account.request_cores_source) == (10, 's request_cores = 10')
    own = load_grants(tomllib.loads(account + 'request_cores = 8' + chr(10))).grants[0]
    assert (own.request_cores, own.request_cores_source) == (8, '[[hpc.grant]] request_cores = 8')


# -- allocation ------------------------------------------------------------------------------------------


def test_the_plan_is_capped_by_headroom_and_tagged() -> None:
    grant, plan = allocate(
        500, Cost(seconds=60), [(GRANT, _snap('16 lc:session=ws-a\n'))], session=WIDE, policy=Policy()
    )
    assert grant is GRANT
    assert plan.throttle == len(plan.shards) <= 80, 'the headroom caps the wave; one wave, all running'
    assert plan.comment == 'lc:session=ws-a'
    assert plan.account == 'acct-free'
    assert plan.partitions[0] == 'shortq'


def test_a_submit_debits_the_headroom_before_the_next_plans() -> None:
    """The ezztz tick of 2026-12-01: held forge=168 of a 96 quota: every submit planned on one headroom."""
    grant, plan = allocate(3, Cost(seconds=60, cpus=8), [(GRANT, _snap())], session=WIDE, policy=Policy())
    after = spend([(GRANT, _snap())], grant, plan, len(plan.shards))
    assert headroom(after[0][1]) == 96, 'a submitted task pends: the running quota is not charged'
    assert headroom(after[0][1], ceiling=96) == 96 - 8 * len(plan.shards), 'the next plan sees this one held'
    assert len(after[0][1].pending) == len(plan.shards), 'and pending, as squeue reports it'
    assert after[0][1].usage['ws-a'].tasks == len(plan.shards), 'held under the plan session tag, as squeue reports it'
    assert after[0][1].quota.queued[plan.qos] == len(plan.shards), 'the QOS submit room is spent alike'


def test_the_grant_that_finishes_first_wins() -> None:
    small = Grant(user='me', hosts=('a',), slurm_account='acct-free')
    big = Grant(user='me', hosts=('b',), slurm_account='acct-free')
    busy, idle = _snap('88 lc:session=x\n'), _snap()
    grant, _ = allocate(500, Cost(seconds=60), [(small, busy), (big, idle)], session=None, policy=Policy())
    assert grant is big


def test_a_tie_goes_to_priority() -> None:
    low = Grant(user='me', hosts=('a',), slurm_account='acct-free')
    high = Grant(user='me', hosts=('b',), slurm_account='acct-free', priority=1)
    grant, _ = allocate(10, Cost(seconds=60), [(low, _snap()), (high, _snap())], session=None, policy=Policy())
    assert grant is high


def test_no_headroom_anywhere_names_every_account() -> None:
    other = Grant(user='me', hosts=('b',), slurm_account='acct-free')
    with pytest.raises(ValueError, match=r'me@login\.example') as refused:
        allocate(
            10,
            Cost(cpus=8),
            [(GRANT, _snap('96 lc:session=ws-b\n')), (other, _snap('90 (null)\n'))],
            session=WIDE,
            policy=Policy(),
        )
    assert 'me@b' in str(refused.value)
    assert 'ws-b=96' in str(refused.value)


def test_the_script_carries_the_session_comment(tmp_path: Path) -> None:
    _, plan = allocate(10, Cost(seconds=60), [(GRANT, _snap())], session=WIDE, policy=Policy())
    script = render_script(plan, Config(job=JobSpec(name='j'), source=tmp_path / 'h.toml'), '~/r')
    assert '#SBATCH --comment=lc:session=ws-a\n' in script
    assert '#SBATCH --output=slurm-%a.log\n' in script, "Slurm's own notes land in the run dir, not /dev/null"


def test_a_grants_setup_runs_first_in_every_task(tmp_path: Path) -> None:
    """A real cluster's compute nodes have no git until a module is loaded (2026-10-09: 126 tests errored on it)."""
    loaded = replace(GRANT, setup=('module load git/2.42.0',))
    _, plan = allocate(10, Cost(seconds=60), [(loaded, _snap())], session=WIDE, policy=Policy())
    config = Config(job=JobSpec(name='j', setup=('source .venv/bin/activate',)), source=tmp_path / 'h.toml')
    lines = render_script(plan, config, '~/r').splitlines()
    assert lines.index('module load git/2.42.0') < lines.index('source .venv/bin/activate')


def test_the_grant_table_reads_setup() -> None:
    table = tomllib.loads(_grant().replace('hosts = ["h"]', 'hosts = ["h"]\nsetup = ["module load git"]'))
    assert load_grants(table).grants[0].setup == ('module load git',), "the cluster's set-up reaches its grants"


_EXCLUDED = (
    'exclude_nodes = [{ node = "comp047", until = 2027-01-05, evidence = "jobs 1_0, 2_0 failed 2:0" }, '
    '{ node = "comp049", until = 2027-02-01, evidence = "job 3 stalled" }]'
)


def _excluding(monkeypatch: pytest.MonkeyPatch, today: date) -> Grant:
    monkeypatch.setattr(grants_module, '_today', lambda: today)
    monkeypatch.setattr(grants_module, '_ANNOUNCED', set())
    return load_grants(tomllib.loads(_grant().replace('hosts = ["h"]', f'hosts = ["h"]\n{_EXCLUDED}'))).grants[0]


def test_the_grant_table_reads_the_clusters_excluded_nodes(monkeypatch: pytest.MonkeyPatch) -> None:
    grant = _excluding(monkeypatch, date(2027, 1, 4))
    assert grant.exclude_nodes == ('comp047', 'comp049'), "the cluster's unfit nodes reach its grants until expiry"
    assert grant.cluster().exclude_nodes == ('comp047', 'comp049'), 'and the planner sees them'
    assert load_grants(tomllib.loads(_grant())).grants[0].exclude_nodes == (), 'PLANTED CONTROL: undeclared is none'


def test_an_active_exclusion_reaches_sbatch_exclude(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    excluded = _excluding(monkeypatch, date(2027, 1, 4)).exclude_nodes
    _, plan = allocate(
        10, Cost(seconds=60), [(replace(GRANT, exclude_nodes=excluded), _snap())], session=WIDE, policy=Policy()
    )
    script = render_script(plan, Config(job=JobSpec(name='j'), source=tmp_path / 'h.toml'), '~/r')
    assert '--exclude=comp047,comp049' in script


def test_an_expired_exclusion_excludes_nothing_and_says_so_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    grant = _excluding(monkeypatch, date(2027, 1, 5))
    assert grant.exclude_nodes == ('comp049',), 'on its until date the entry lapses; the other stays'
    err = capsys.readouterr().err
    assert err.count('EXPIRED') == 1
    assert 'comp047 EXPIRED on 2027-01-05' in err
    assert 'evidence: jobs 1_0, 2_0 failed 2:0' in err
    assert 'delete the entry or extend until with new evidence' in err
    load_grants(tomllib.loads(_grant().replace('hosts = ["h"]', f'hosts = ["h"]\n{_EXCLUDED}')))
    assert 'EXPIRED' not in capsys.readouterr().err, 'a second load in one process says it once'
    _excluding(monkeypatch, date(2027, 1, 4))
    assert 'EXPIRED' not in capsys.readouterr().err, 'PLANTED CONTROL: before until, silence'


def test_the_script_excludes_exactly_the_clusters_declared_nodes(tmp_path: Path) -> None:
    """Ada 2026-11-26: comp047/comp049 read GPFS small files at ~15 KB/s; a gate job stalled 56 min there."""
    config = Config(job=JobSpec(name='j'), source=tmp_path / 'h.toml')
    slow = replace(GRANT, exclude_nodes=('comp047', 'comp049'))
    _, plan = allocate(10, Cost(seconds=60), [(slow, _snap())], session=WIDE, policy=Policy())
    assert plan.exclude_nodes == ('comp047', 'comp049')
    assert '#SBATCH --exclude=comp047,comp049\n' in render_script(plan, config, '~/r')
    _, plain = allocate(10, Cost(seconds=60), [(GRANT, _snap())], session=WIDE, policy=Policy())
    assert '--exclude' not in render_script(plain, config, '~/r'), 'PLANTED CONTROL: no declaration, no directive'


def test_a_grants_snapshot_never_counts_an_excluded_node() -> None:
    """A plan never counts capacity it cannot use: the probe of a grant drops the nodes its jobs exclude."""
    text = IDLE + '@@@ shared\n'
    whole = cluster_module.probe(lambda _command, _stdin=None: text, 'acct-free')
    assert free_slots(whole, ('shortq',), Cost()) == 2 * 96, 'PLANTED CONTROL: cpu001 and cpu002 idle, 96 CPU each'
    seen = cluster_module.probe(lambda _command, _stdin=None: text, 'acct-free', exclude=('cpu001',))
    assert 'cpu001' not in {node.name for node in seen.nodes}
    assert free_slots(seen, ('shortq',), Cost()) == 96


def test_a_placement_plans_on_the_grants_view_without_its_excluded_nodes() -> None:
    config = Config(job=JobSpec(name='j'), cost=Cost(seconds=60))
    text = IDLE + '@@@ shared\n'

    def placed(grant: Grant) -> object:
        machine = Machine(session=None, grants=(grant,))
        (placement,) = plan_job(config, 10, machine, reach=lambda _g: lambda _command, _stdin=None: text)
        return placement.plan

    whole, slow = placed(GRANT), placed(replace(GRANT, exclude_nodes=('cpu001', 'cpu002')))
    assert slow.free_slots == whole.free_slots - 2 * 96, 'the two idle 96-CPU shortq nodes are not its capacity'
    assert slow.exclude_nodes == ('cpu001', 'cpu002')


def test_an_untagged_plan_carries_no_comment(tmp_path: Path) -> None:
    plan = make_plan(10, Cost(seconds=60), _snap(), cluster=GRANT.cluster(), policy=Policy(), limits=Limits())
    assert '--comment' not in render_script(plan, Config(source=tmp_path / 'h.toml'), '~/r')


# -- the remote run ----------------------------------------------------------------------------------


def test_a_run_is_bound_to_a_full_sha() -> None:
    with pytest.raises(ValueError, match='40-hex'):
        RunSpec(sha='99d207471a', repo_url='https://x', builds=Builds(install='true', env_key='k1'))


def test_every_path_stays_under_ci() -> None:
    spec = RunSpec(
        sha=SHA,
        repo_url='https://g/r.git',
        builds=Builds(install='uv pip install -e .', env_key='k1'),
        python='3.13',
        select='not slow',
        vocabulary=Vocabulary(('win',)),
    )
    for script in (fetch_script(spec), build_script(spec), collect_command(spec, also='win')):
        for word in script.replace(';', ' ').replace('=', ' ').split():
            assert '$HOME' not in word, word
            assert not word.startswith('~'), word
            if 'LAB_ROOT' in word:
                assert word.lstrip('\\"').startswith(('"$LAB_ROOT"', '$LAB_ROOT', '${LAB_ROOT')), word
    assert '--python 3.13' in build_script(spec)
    assert '.lab-ci-installed' in build_script(spec), 'the venv is reused once installed'
    assert "-m '(not slow) and (win)'" in collect_command(spec, also='win')
    assert "-m '(not slow)'" in collect_command(spec), (
        'pytest keeps one -m: select and the platform expression are joined'
    )


def test_ids_are_read_from_collect_only_and_grouped_by_file() -> None:
    text = 'tests/a.py::t1\ntests/a.py::t2[x]\ntests/b.py::C::t3\n\n3 tests collected in 0.1s\n'
    ids = parse_ids(text)
    assert ids == ['tests/a.py::t1', 'tests/a.py::t2[x]', 'tests/b.py::C::t3']
    assert group_items(ids) == [ids[:2], ids[2:]]


def test_a_file_that_fails_to_collect_is_an_error_outcome_not_an_aborted_run() -> None:
    """One unimportable file must not hide the rest of the tree: it is recorded, the run goes on."""
    spec = RunSpec(sha='a' * 40, repo_url='https://g/r.git', builds=Builds(install='true', env_key='k1'))
    assert '--continue-on-collection-errors' in collect_command(replace(spec, collect='-x tests')), 'the plain path'
    collector = Path(__file__).parents[1] / 'src' / 'lab_commons' / 'hpc' / 'collect.py'
    assert '--continue-on-collection-errors' in collector.read_text(encoding='utf-8'), 'the per-file collector'
    text = (
        'tests/a.py::t1\n'
        'ERROR tests/b.py - ImportError: no module named x\n'
        'ERROR tests/c.py::C::t - fixture\n'
        'ERROR tests/d.py\n'
        '!!!!! Interrupted: 3 errors during collection !!!!!\n'
    )
    assert parse_collection_errors(text) == ['tests/b.py', 'tests/c.py::C::t', 'tests/d.py']
    assert parse_ids(text) == ['tests/a.py::t1'], 'an ERROR line is not a collected id'


# -- the session is the job's owner; its share is never a machine-file fact ----------------------------------


def test_the_session_is_lc_hpc_session_and_tags_every_job(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('LC_HPC_SESSION', 'G')
    machine = load_grants(tomllib.loads(_grant()))
    assert machine.comment == 'lc:session=G'
    assert machine.session == Session(name='G')


def test_without_lc_hpc_session_no_job_is_tagged_or_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv('LC_HPC_SESSION', raising=False)
    machine = load_grants(tomllib.loads(_grant()))
    assert machine.session is None
    assert machine.comment == ''
    _, plan = allocate(10, Cost(seconds=60), [(GRANT, _snap('40 lc:session=G\n'))], session=None, policy=Policy())
    assert plan.comment == ''
    assert headroom(_snap('40 lc:session=G\n')) == 56, 'every job on the account holds against its quota'


def test_a_bad_session_name_is_refused_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('LC_HPC_SESSION', 'a b')
    with pytest.raises(ValueError, match='LC_HPC_SESSION'):
        load_grants(tomllib.loads(_grant()))


def test_a_leftover_session_table_is_refused_by_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """User ruling 2026-10-17: an allocation between sessions is temporary and never lives in a machine file."""
    monkeypatch.setenv('LC_HPC_SESSION', 'G')
    leftover = _grant() + '[session.G]\ntasks = 1\ncpus = 1\nmem_gb = 1\n'
    with pytest.raises(ValueError, match=r'\[hpc\] session is retired.*dev_lab\.dev\.hpcaccount allocate'):
        load_grants(tomllib.loads(leftover))
    # Planted control: the same file without the table loads.
    load_grants(tomllib.loads(_grant()))


def test_the_retired_workstation_key_is_refused_by_name() -> None:
    with pytest.raises(ValueError, match=r'\[hpc\] workstation is retired.*LC_HPC_SESSION.*delete the line'):
        load_grants(tomllib.loads('workstation = "w"\n' + _grant()))


# -- every declared partition is asked for; the grant with the most room builds ---------------------------


def test_sbatch_asks_for_every_declared_partition_that_admits_the_shard(tmp_path: Path) -> None:
    """Array 1000001 went to ``shortq`` alone and pended for hours while ``defq`` had idle nodes."""
    _, plan = allocate(500, Cost(seconds=60), [(GRANT, _snap())], session=WIDE, policy=Policy())
    assert plan.partitions == ('shortq', 'defq')
    script = render_script(plan, Config(job=JobSpec(workdir=str(tmp_path))), '~/r')
    assert '#SBATCH --partition=shortq,defq\n' in script


def test_a_partition_whose_ceiling_breaks_the_shard_is_left_out() -> None:
    """Planted control: a 30 h shard exceeds ``shortq``'s ceiling, so the list must shrink to ``defq``."""
    _, plan = allocate(1, Cost(seconds=20 * 3600), [(GRANT, _snap())], session=WIDE, policy=Policy())
    assert plan.partitions == ('defq',)


def test_a_partition_needing_another_qos_is_not_merged_into_one_submission() -> None:
    """One ``sbatch`` carries one ``--qos``; ``devq`` needs ``dev``, the others the default."""
    grant = replace(GRANT, partitions=('devq', 'shortq', 'defq'), qos={'devq': 'dev'})
    _, plan = allocate(3, Cost(seconds=60), [(grant, _snap())], session=WIDE, policy=Policy())
    assert plan.partitions == ('devq',)
    assert plan.qos == 'dev'


def test_the_slurm_accounts_qos_reaches_its_grant_and_the_planner() -> None:
    """QOS is the ACCOUNT's on the cluster: ``uon-free`` holds only ``free``, so every partition asks ``free``."""
    table = tomllib.loads(_grant().replace('{ billed = false }', '{ billed = false, qos = "free" }'))
    grant = load_grants(table).grants[0]
    assert grant.account_qos == 'free'
    assert grant.cluster().account_qos == 'free', 'the planner sees it'
    assert load_grants(tomllib.loads(_grant())).grants[0].account_qos == '', 'PLANTED CONTROL: undeclared is none'


def test_an_accounts_qos_is_asked_on_every_partition_its_partition_map_overrides() -> None:
    grant = replace(GRANT, partitions=('shortq',), account_qos='free')
    _, plan = allocate(1, Cost(seconds=60), [(grant, _snap())], session=WIDE, policy=Policy())
    assert plan.qos == 'free', 'no partition map: the account qos, never the cluster default'
    grant = replace(grant, partitions=('devq',), qos={'devq': 'dev'})
    _, plan = allocate(1, Cost(seconds=60), [(grant, _snap())], session=WIDE, policy=Policy())
    assert plan.qos == 'dev', 'a declared partition qos wins'


def test_a_non_string_account_qos_is_refused_by_name() -> None:
    table = tomllib.loads(_grant().replace('{ billed = false }', '{ billed = false, qos = 3 }'))
    with pytest.raises(ValueError, match='qos'):
        load_grants(table)


def test_on_an_even_makespan_the_grant_with_more_headroom_wins_wherever_it_is_listed() -> None:
    first = Grant(user='u1', hosts=('login.example',), slurm_account='acct-free')
    second = Grant(user='u2', hosts=('login.example',), slurm_account='acct-free')
    busy, idle = _snap('60 lc:session=ws-a\n'), _snap()
    grant, _ = allocate(1, Cost(seconds=60), [(first, busy), (second, idle)], session=WIDE, policy=Policy())
    assert grant is second
    # Planted control: equal room falls back to the file order.
    grant, _ = allocate(1, Cost(seconds=60), [(first, idle), (second, idle)], session=WIDE, policy=Policy())
    assert grant is first


# -- a job-file verb reads its job file, never a guessed one in the cwd ---------------------------------


def _cli_on_machine(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> object:

    monkeypatch.chdir(tmp_path)  # no hpc.toml here
    monkeypatch.setattr(cli, 'load_grants', lambda: Machine(session=WIDE, grants=(GRANT,)))
    monkeypatch.setattr(cli, 'runner_for', lambda _g, *_a: None)
    return cli


@pytest.mark.parametrize(
    ('argv', 'remedy'),
    [
        (['probe'], 'host card carries its supply'),
        (['run', 'status'], 'shows its progress'),
        (['run', 'watch'], 'forge serve'),
    ],
)
def test_the_ssh_reads_are_retired_and_name_the_forge_as_their_replacement(
    argv: list[str], remedy: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Where a run is and what the cluster can take are read from the forge. PLANTED CONTROL: run gather parses."""
    cli = _cli_on_machine(monkeypatch, tmp_path)
    with pytest.raises(SystemExit):
        cli.main(argv)
    err = capsys.readouterr().err
    assert 'is retired' in err
    assert remedy in err
    assert cli._parser().parse_args(['run', 'gather', '--sha', 'a', '-o', 'o']).step == 'gather'


@pytest.mark.parametrize('verb', ['plan', 'submit', 'status', 'gather', 'retry'])
def test_a_verb_that_reads_a_job_file_refuses_without_one_and_names_the_remedy(
    verb: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cli = _cli_on_machine(monkeypatch, tmp_path)
    with pytest.raises(SystemExit):
        cli.main([verb])
    assert '-c <job file>' in capsys.readouterr().err


def test_a_named_job_file_that_is_missing_is_refused_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cli = _cli_on_machine(monkeypatch, tmp_path)
    with pytest.raises(SystemExit):
        cli.main(['status', '-c', 'nope.toml'])
    assert 'nope.toml' in capsys.readouterr().err


# -- the accounts are one pool; a session past its cap queues, never refused -----------------------------

TWO = Session(name='G', tasks=2, cpus=128, mem_gb=600, task_cpus=64, task_mem_gb=300)
OTHER = Grant(user='you', hosts=('login.example',), slurm_account='acct-free')


def test_a_session_is_counted_across_every_account_and_past_its_cap_it_queues() -> None:
    """One task on each account fills a two-task cap: the plan is not refused, it has no room and throttles to 1."""
    one = _snap('8 lc:session=G\n')
    _, plan = allocate(10, Cost(cpus=8, seconds=60), [(GRANT, one), (OTHER, one)], session=TWO, policy=Policy())
    assert plan.room == 0
    assert plan.throttle == 1
    assert plan.comment == 'lc:session=G'
    # Planted control: another session's tasks hold the account, never this session's cap.
    theirs = _snap('8 lc:session=H\n')
    _, plan = allocate(10, Cost(cpus=8, seconds=60), [(GRANT, theirs), (OTHER, theirs)], session=TWO, policy=Policy())
    assert plan.room == 2
    assert plan.throttle == 2


def test_the_session_cap_bounds_cpus_and_memory_as_well_as_tasks() -> None:
    by_cpu = replace(TWO, tasks=100, cpus=64)
    _, plan = allocate(10, Cost(cpus=40, seconds=60), [(GRANT, _snap())], session=by_cpu, policy=Policy())
    assert plan.room == 1, 'the account holds two 40-CPU tasks, a 64-CPU session one'
    by_mem = replace(TWO, tasks=100, mem_gb=300)
    cost = Cost(mem_gb=150, seconds=60)
    _, plan = allocate(10, cost, [(GRANT, _snap()), (OTHER, _snap())], session=by_mem, policy=Policy())
    assert plan.room == 2, 'planted control: nothing held, two 150 GB tasks fit 300 GB'
    held = _snap('1 lc:session=G\n')  # one 1 GB task, on the OTHER account
    _, plan = allocate(10, cost, [(GRANT, _snap()), (OTHER, held)], session=by_mem, policy=Policy())
    assert plan.room == 1, 'the 1 GB held elsewhere leaves 299 GB: one more 150 GB task'


def test_a_task_past_the_sessions_per_task_ceiling_is_refused() -> None:
    with pytest.raises(ValueError, match='per-task ceiling'):
        allocate(1, Cost(cpus=65, seconds=60), [(GRANT, _snap())], session=TWO, policy=Policy())
    # Planted control: at the ceiling it plans.
    allocate(1, Cost(cpus=64, seconds=60), [(GRANT, _snap())], session=TWO, policy=Policy())


def test_the_account_with_group_memory_room_takes_the_job() -> None:
    """AssocGrpMemLimit is the real contention: 352 of 360 GB held leaves no room for a 16 GB task."""
    full = _snap(running='acct-free|8|1|352G|N/A\n')
    pool = [(GRANT, full), (OTHER, _snap())]
    grant, plan = allocate(1, Cost(mem_gb=16, seconds=60), pool, session=None, policy=Policy())
    assert grant is OTHER
    assert plan.room
    # Planted control: with room on both and as many CPUs running on each, the file order holds.
    pool = [(GRANT, full), (OTHER, _snap(running='acct-free|8|1|1G|N/A\n'))]
    grant, _ = allocate(1, Cost(mem_gb=4, seconds=60), pool, session=None, policy=Policy())
    assert grant is GRANT


def _msys(path: str) -> str:
    """*path* as Git Bash names it on Windows (``C:/x`` -> ``/c/x``): GNU tar reads ``C:`` as a remote host."""
    return f'/{path[0].lower()}{path[2:]}' if path[1:3] == ':/' else path


def _ran(tmp_path: Path, setup: tuple[str, ...], python: str, *, sha: str = '') -> tuple[int, Path]:
    """Run one array task's script under bash as shard 3, its run dir *tmp_path*/run; ``(exit, run dir)``."""
    import os  # noqa: PLC0415 -- only the script runs need the environment
    import shutil  # noqa: PLC0415
    import subprocess  # noqa: PLC0415

    bash = shutil.which('bash')
    if bash is None:
        pytest.skip('no bash on this host to run an array task script')
    run_dir, scratch = tmp_path / 'run', tmp_path / 'node'
    run_dir.mkdir(exist_ok=True)
    scratch.mkdir(exist_ok=True)
    _, plan = allocate(10, Cost(seconds=60), [(GRANT, _snap())], session=WIDE, policy=Policy())
    job = JobSpec(
        name='j',
        workdir='~' if sha else tmp_path.as_posix(),  # a commit's job runs in its artifact
        setup=setup,
        python=python,
        sha=sha,
        repo_url='https://g/r.git' if sha else '',
    )
    config = Config(job=job, source=tmp_path / 'h.toml')
    script = tmp_path / 'task.sh'
    script.write_bytes(render_script(plan, built_config(config) if sha else config, run_dir.as_posix()).encode())
    env = {**os.environ, 'SLURM_ARRAY_JOB_ID': '77', 'SLURM_ARRAY_TASK_ID': '3', 'SLURM_JOB_ID': '78',
           'TMPDIR': scratch.as_posix(), 'LAB_ROOT': _msys((tmp_path / 'root').as_posix())}  # fmt: skip
    done = subprocess.run([bash, script.as_posix()], env=env, capture_output=True, check=False, timeout=60)
    assert not list(scratch.iterdir()), 'the node-local log is removed whatever the exit'
    return done.returncode, run_dir


def test_a_task_failing_before_its_worker_keeps_its_last_lines_beside_the_shard(tmp_path: Path) -> None:
    """v1 #1 (61556): a setup, cd or import failure left no trace -- its output went to a deleted node-local log."""
    code, run_dir = _ran(tmp_path, ('echo loading the toolchain', 'false'), python='true')
    assert code != 0
    kept = run_dir / cluster_module.failed_tail_name(3)
    assert 'loading the toolchain' in kept.read_text(encoding='utf-8')


def test_a_task_failing_in_its_worker_keeps_a_bounded_tail(tmp_path: Path) -> None:
    lines = '; '.join(f'echo line{n}' for n in range(200))
    code, run_dir = _ran(tmp_path, (), python=f'{lines}; false;')
    assert code != 0
    kept = (run_dir / cluster_module.failed_tail_name(3)).read_text(encoding='utf-8').splitlines()
    assert len(kept) <= cluster_module.FAILED_TAIL_LINES


def test_planted_control_a_task_that_succeeds_keeps_no_tail_and_clears_an_old_one(tmp_path: Path) -> None:
    (tmp_path / 'run').mkdir()
    stale = tmp_path / 'run' / cluster_module.failed_tail_name(3)
    stale.write_text('an earlier round failed\n', encoding='utf-8')
    code, _ = _ran(tmp_path, ('echo fine',), python='true')
    assert code == 0
    assert not stale.exists()


def test_an_artifact_task_failing_in_its_set_up_keeps_its_tail_and_removes_its_scratch(tmp_path: Path) -> None:
    """v1 #1 (64989): the artifact's own EXIT trap replaced the tail keeper -- a failed unpack left no trace.

    PLANTED: the job runs at a commit whose artifact was never built, so ``tar`` fails in set-up.
    """
    code, run_dir = _ran(tmp_path, (), python='true', sha='a' * 40)
    assert code != 0, 'the set-up failure keeps its non-zero exit'
    kept = (run_dir / cluster_module.failed_tail_name(3)).read_text(encoding='utf-8')
    assert 'tar' in kept, f'the tail names the failed unpack: {kept!r}'
    # _ran asserts the node-local scratch is empty: the artifact's removal still ran, chained after the tail.


def test_planted_control_a_task_that_succeeds_keeps_no_empty_slurm_log(tmp_path: Path) -> None:
    (tmp_path / 'run').mkdir()
    empty = tmp_path / 'run' / cluster_module.slurm_log_name(3)
    empty.write_text('', encoding='utf-8')
    assert _ran(tmp_path, (), python='true')[0] == 0
    assert not empty.exists(), 'an empty Slurm log of a passed task is removed'


def test_a_sha_task_keeps_a_failed_artifact_activation_tail(tmp_path: Path) -> None:
    """PLANTED: a built artifact whose ``activate.sh`` fails; the tail keeps its message, the exit stays its code."""
    activation = tmp_path / 'activate.sh'
    failure = 'artifact activation failed before worker'
    activation.write_bytes(f'echo {failure} >&2\nexit 37\n'.encode())
    artifacts = tmp_path / 'root' / 'artifacts'
    artifacts.mkdir(parents=True)
    tree = tmp_path / 'tree'
    tree.mkdir()
    (tree / 'case.toml').write_bytes(b'poles = 8\n')
    manifest = tmp_path / 'MANIFEST'  # as WRITE_MANIFEST writes it: the activation, not the manifest, must fail
    manifest.write_bytes(f'{hashlib.sha256(b"poles = 8\n").hexdigest()}  ./case.toml\n'.encode())
    with tarfile.open(artifacts / f'{SHA}.tar.gz', 'w:gz') as packed:
        for one in (activation, tree, manifest):
            packed.add(one, arcname=one.name)
    code, run_dir = _ran(tmp_path, (), python='false', sha=SHA)
    assert code == 37, "the planted activation's own exit code"
    assert failure in (run_dir / cluster_module.failed_tail_name(3)).read_text(encoding='utf-8')


def _built_artifact(tmp_path: Path, activation: str) -> None:
    """Pack *SHA*'s artifact under *tmp_path*/root, its ``activate.sh`` *activation*, its MANIFEST matching."""
    (tmp_path / 'activate.sh').write_bytes(activation.encode())
    artifacts = tmp_path / 'root' / 'artifacts'
    artifacts.mkdir(parents=True)
    tree = tmp_path / 'tree'
    tree.mkdir()
    (tree / 'case.toml').write_bytes(b'poles = 8\n')
    (tmp_path / 'MANIFEST').write_bytes(f'{hashlib.sha256(b"poles = 8\n").hexdigest()}  ./case.toml\n'.encode())
    with tarfile.open(artifacts / f'{SHA}.tar.gz', 'w:gz') as packed:
        for name in ('activate.sh', 'tree', 'MANIFEST'):
            packed.add(tmp_path / name, arcname=name)


def _interpreter(where: Path, code: int) -> str:
    """A fake ``envpython`` in *where* that exits *code*; its directory, as bash reads it."""
    where.mkdir()
    (where / 'envpython').write_bytes(f'#!/bin/bash\nexit {code}\n'.encode())
    (where / 'envpython').chmod(0o755)
    return _msys(where.as_posix())


def test_a_setup_module_load_never_shadows_the_artifact_envs_interpreter(tmp_path: Path) -> None:
    """v1 #705 (job 8671525): a setup ``module load`` put another Python first on PATH, and the worker ran it.

    Every shard died "No module named lab_commons". PLANTED: the job's setup shadows the env's interpreter.
    """
    env = _interpreter(tmp_path / 'env', 0)
    shadow = _interpreter(tmp_path / 'module', 99)
    _built_artifact(tmp_path, f'export PATH="{env}:$PATH"\n')
    code, _ = _ran(tmp_path, (f'export PATH="{shadow}:$PATH"',), python='envpython', sha=SHA)
    assert code == 0, "the worker ran the env's own interpreter, resolved before setup"


def test_a_missing_env_interpreter_fails_fast_by_name(tmp_path: Path) -> None:
    _built_artifact(tmp_path, ':\n')
    code, run_dir = _ran(tmp_path, (), python='no-such-envpython', sha=SHA)
    assert code == 3
    kept = (run_dir / cluster_module.failed_tail_name(3)).read_text(encoding='utf-8')
    assert "no-such-envpython is not on the artifact env's PATH" in kept
