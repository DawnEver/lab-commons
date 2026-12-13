"""A research job profile is DERIVED from allocated grants and a plan (:mod:`lab_commons.hpc.profile`)."""

from __future__ import annotations

from datetime import date

import pytest

from lab_commons.box.machine import provided
from lab_commons.hpc.config import Cost
from lab_commons.hpc.grants import Budget, Grant, Paging, declared_grants
from lab_commons.hpc.profile import Extra, ExtraRequest, Item, Plan, ProfileRefused, derive_config

H = 3600.0
FREE = Grant(
    user='u1', hosts=('login.example',), slurm_account='acct-free', partitions=('shortq', 'defq'),
    qos={'defq': 'free'}, max_wall={'shortq': 12 * H, 'defq': 7 * 24 * H}, qos_max_wall={'free': 48 * H},
    role='research', cluster_name='c1',
)  # fmt: skip
OTHER = Grant(
    user='u2', hosts=('login.example',), slurm_account='acct-free', partitions=('shortq',),
    max_wall={'shortq': 12 * H}, role='research', cluster_name='c1',
)  # fmt: skip
JOB = {'sha': 'a' * 40, 'repo_url': 'https://example.org/r.git', 'entry': 'pkg.mod:run'}
CAPS = {'u1': {'solver': {'max_parallel': 4}}, 'u2': {'solver': {}}}


def _plan(wall: float = H, *, items: tuple[Item, ...] = (Item('a', 'u1'),), **kw: object) -> Plan:
    return Plan(items=items, cost=Cost(cpus=3, mem_gb=5.0, seconds=wall), **kw)  # type: ignore[arg-type]


def test_the_profile_derives_account_partition_qos_and_the_job() -> None:
    (profile,) = derive_config((FREE,), _plan(), JOB, capabilities=CAPS)
    assert (profile.grant, profile.slurm_account, profile.partition, profile.qos) == (FREE, 'acct-free', 'shortq', '')
    assert profile.items == ('a',)
    assert profile.config.job.sha == JOB['sha']
    assert profile.config.job.entry == JOB['entry']
    assert profile.config.policy.grants == ('u1',)
    assert profile.config.cost == Cost(cpus=3, mem_gb=5.0, seconds=H)


def test_a_longer_wall_takes_the_next_partition_under_its_qos() -> None:
    (profile,) = derive_config((FREE,), _plan(24 * H), JOB, capabilities=CAPS)
    assert (profile.partition, profile.qos) == ('defq', 'free')


def test_a_wall_above_every_declared_ceiling_is_refused_with_its_door() -> None:
    with pytest.raises(ProfileRefused, match=r'max_wall.*qos_max_wall.*Extra\(wall='):
        derive_config((FREE,), _plan(72 * H), JOB, capabilities=CAPS)


def test_an_explicit_extra_request_takes_the_largest_wall_and_is_recorded() -> None:
    extra = Extra(wall='3 d', reason='a 60 h transient')
    (profile,) = derive_config((FREE,), _plan(60 * H, extra=extra), JOB, capabilities=CAPS)
    assert (profile.partition, profile.qos) == ('defq', 'free')
    assert profile.config.cost.seconds == 72 * H
    assert profile.extra is not None
    assert profile.extra == ExtraRequest('a 60 h transient', requested=72 * H, ceiling=48 * H)


def test_no_extra_request_records_none() -> None:
    (profile,) = derive_config((FREE,), _plan(), JOB, capabilities=CAPS)
    assert profile.extra is None


def test_an_extra_request_below_the_ceiling_is_refused_as_unnecessary() -> None:
    with pytest.raises(ProfileRefused, match=r'unnecessary.*48 h'):
        derive_config((FREE,), _plan(extra=Extra(wall='1 d', reason='why')), JOB, capabilities=CAPS)


def test_an_extra_request_shorter_than_the_plan_wall_is_refused() -> None:
    with pytest.raises(ProfileRefused, match='shorter than the plan'):
        derive_config((FREE,), _plan(100 * H, extra=Extra(wall='3 d', reason='why')), JOB, capabilities=CAPS)


@pytest.mark.parametrize('reason', ['', '   '])
def test_an_extra_request_without_a_reason_is_refused(reason: str) -> None:
    with pytest.raises(ValueError, match='reason'):
        Extra(wall='3 d', reason=reason)


def test_an_extra_wall_that_is_no_duration_is_refused() -> None:
    with pytest.raises(ValueError, match='extra wall'):
        Extra(wall='3 kg', reason='why')


def test_cpus_and_memory_are_page_rounded() -> None:
    paging = Paging(page_cpus=8, page_mem=20 * 1024**3, large_pages=4, movable=1800)
    (profile,) = derive_config((FREE,), _plan(), JOB, capabilities=CAPS, paging=paging)
    assert (profile.config.cost.cpus, profile.config.cost.mem_gb) == (8, 20.0)


def test_items_go_to_the_grant_each_names_and_round_robin_only_when_asked() -> None:
    items = (Item('a', 'u1'), Item('b', 'u2'), Item('c', 'u1'))
    out = derive_config((FREE, OTHER), _plan(items=items), JOB, capabilities=CAPS)
    assert {p.grant.user: p.items for p in out} == {'u1': ('a', 'c'), 'u2': ('b',)}
    rr = derive_config(
        (FREE, OTHER), _plan(items=(Item('a'), Item('b'), Item('c')), round_robin=True), JOB, capabilities=CAPS
    )
    assert {p.grant.user: p.items for p in rr} == {'u1': ('a', 'c'), 'u2': ('b',)}


def test_an_item_naming_no_grant_without_round_robin_is_refused() -> None:
    with pytest.raises(ProfileRefused, match='round_robin'):
        derive_config((FREE, OTHER), _plan(items=(Item('a'),)), JOB, capabilities=CAPS)


def test_an_item_naming_an_unallocated_grant_is_refused() -> None:
    with pytest.raises(ProfileRefused, match='u9'):
        derive_config((FREE,), _plan(items=(Item('a', 'u9'),)), JOB, capabilities=CAPS)


def test_no_allocated_grant_is_refused() -> None:
    with pytest.raises(ProfileRefused, match='no allocated grant'):
        derive_config((), _plan(), JOB, capabilities=CAPS)


def test_a_capability_the_account_does_not_declare_is_refused() -> None:
    with pytest.raises(ProfileRefused, match=r'\[capabilities\.mesher\]'):
        derive_config((FREE,), _plan(needs=('mesher',)), JOB, capabilities=CAPS)


def test_parallel_above_max_parallel_is_refused_and_no_cap_means_none() -> None:
    with pytest.raises(ProfileRefused, match='max_parallel = 4'):
        derive_config((FREE,), _plan(needs=('solver',), parallel=5), JOB, capabilities=CAPS)
    derive_config((FREE,), _plan(needs=('solver',), parallel=4), JOB, capabilities=CAPS)
    derive_config((OTHER,), _plan(items=(Item('a', 'u2'),), needs=('solver',), parallel=99), JOB, capabilities=CAPS)


def test_a_research_grant_keeps_no_concurrency_cap() -> None:
    (profile,) = derive_config((FREE,), _plan(), JOB, capabilities=CAPS)
    assert profile.grant.concurrent_cores is None


def test_a_billed_grant_is_charged_against_its_budget() -> None:
    billed = Grant(
        user='u3', hosts=('login.example',), slurm_account='acct-paid', partitions=('shortq',),
        max_wall={'shortq': 12 * H}, billed=True, budget=Budget(10 * H, '2026-01-01', '2027-01-01'), role='research',
    )  # fmt: skip
    plan = _plan(2 * H, items=(Item('a', 'u3'), Item('b', 'u3')))
    with pytest.raises(ProfileRefused, match='runner'):
        derive_config((billed,), plan, JOB, capabilities={'u3': {}})
    with pytest.raises(ProfileRefused, match='core-h'):
        derive_config((billed,), plan, JOB, capabilities={'u3': {}}, run=lambda *_: '', today=date(2026, 6, 1))
    plan = _plan(H, items=(Item('a', 'u3'),))
    derive_config((billed,), plan, JOB, capabilities={'u3': {}}, run=lambda *_: '', today=date(2026, 6, 1))


CLUSTER = {
    'hosts': ['login.example'], 'partitions': ['shortq'],
    'slurm_accounts': {'acct-free': {'billed': False}},
}  # fmt: skip


def _hpc(**cluster: object) -> dict[str, object]:
    return {
        'reach': ['research'],
        'clusters': {'c1': {**CLUSTER, **cluster}},
        'grant': [{'user': 'u1', 'cluster': 'c1', 'slurm_account': 'acct-free', 'role': 'research'}],
    }


def test_the_cluster_declares_walls_per_partition_and_per_qos() -> None:
    (grant,), _ = declared_grants(_hpc(max_wall={'shortq': '12 h'}, qos_max_wall={'free': '2 d'}))
    assert (grant.max_wall, grant.qos_max_wall) == ({'shortq': 12 * H}, {'free': 48 * H})


@pytest.mark.parametrize('bad', [{'shortq': 12}, {'shortq': '12 kg'}, ['shortq']])
def test_a_wall_that_is_no_duration_table_is_refused(bad: object) -> None:
    with pytest.raises(ValueError, match='max_wall'):
        declared_grants(_hpc(max_wall=bad))


def test_max_parallel_is_a_positive_int() -> None:
    assert provided({'solver': {'max_parallel': 2}}) == {'solver': {'max_parallel': 2}}
    for bad in (0, '2', True):
        with pytest.raises(ValueError, match='max_parallel'):
            provided({'solver': {'max_parallel': bad}})
