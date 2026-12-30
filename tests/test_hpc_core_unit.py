"""A task's CPUs are whole NUMA nodes of the grant's declared hardware (user ruling 2026-12-10, toolchain).

"HPC tasks are best sized by the CPU architecture, e.g. 12 at a time, to use the resources better": the unit is
DERIVED from the grant's architecture in the cluster catalog -- never a hard-coded width -- and every core ask
rounds UP to a multiple of it, held to the node. A grant whose hardware is undeclared keeps its ask and the plan
line says why. The catalogs are SYNTHETIC (shaped like a 96-CPU node), the cluster the recorded fixture.

PLANTED CONTROLS: an undeclared grant plans exactly today's ask; an ask already whole stays as it is.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from lab_commons.hpc.cluster import render_script
from lab_commons.hpc.config import Config, Cost, JobSpec, Policy
from lab_commons.hpc.grants import Grant
from lab_commons.hpc.plan import plan_on
from lab_commons.hpc.slurm import parse_snapshot
from lab_commons.hpc.topology import CoreUnit, core_unit

FIXTURE = (Path(__file__).parent / '_hpc_fixtures' / 'cluster-2026-10-08.txt').read_text(encoding='utf-8')
IDLE = FIXTURE.split('@@@ running')[0] + '@@@ running\n@@@ shared\n'
GRANT = Grant(user='me', hosts=('near',), slurm_account='acct-free', partitions=('shortq', 'defq'), architecture='a')


def _domains(per_numa: int) -> str:
    """16 L3 domains of 6 CPUs over two sockets, *per_numa* consecutive domains to a NUMA node."""
    rows = ''.join(f'  {{ cpus = "{6 * k}-{6 * k + 5}", numa = {k // per_numa} }},\n' for k in range(16))
    return f'[a.class.standard]\npartitions = ["defq", "shortq"]\nsockets = 2\ndomains = [\n{rows}]\n'


#: NPS2-like: two L3 domains (12 CPUs) per NUMA node -- the user's "12".
TWELVE = _domains(2)
#: L3-as-NUMA: every 6-CPU domain its own NUMA node.
SIX = _domains(1)


def _config() -> Config:
    return Config(job=JobSpec(name='x', workdir='~/p', entry='m:f'))


@pytest.fixture
def catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    monkeypatch.setenv('LAB_COMMONS_CONFIG', str(tmp_path / 'config.toml'))
    (tmp_path / 'hpc').mkdir()

    def write(text: str) -> None:
        (tmp_path / 'hpc' / 'clusters.toml').write_text(text, encoding='utf-8')

    return write


def _plan(cpus: int, grant: Grant = GRANT, cpus_per_task: int | None = None) -> object:
    snapshot = parse_snapshot(IDLE, 'acct-free')
    cost = Cost(cpus=cpus, mem_gb=2, seconds=600, cpus_per_task=cpus_per_task)
    return plan_on(grant, snapshot, 4, cost, session=None, policy=Policy())


@pytest.mark.parametrize(('text', 'unit'), [(TWELVE, 12), (SIX, 6)])
def test_the_unit_is_one_numa_node_of_the_declared_class(catalog, text: str, unit: int) -> None:
    catalog(text)
    found = core_unit('a', ('defq',))
    assert (found.cpus, found.node) == (unit, 96)
    assert found.source == f'cores from a standard: {96 // unit} NUMA nodes of {unit}'


@pytest.mark.parametrize(('asked', 'planned'), [(1, 12), (7, 12), (12, 12), (13, 24), (90, 96), (96, 96), (128, 128)])
def test_an_ask_rounds_up_to_whole_units_held_to_the_node(asked: int, planned: int) -> None:
    assert CoreUnit(12, 96, 'x').rounded(asked) == planned


def test_the_sbatch_plan_asks_whole_numa_nodes_and_names_the_source(catalog) -> None:
    catalog(TWELVE)
    plan = _plan(5)
    assert plan.cpus == 12
    assert plan.describe().endswith('(cores from a standard: 8 NUMA nodes of 12)')


@pytest.mark.parametrize(('asked', 'held'), [(4, 12), (8, 12), (12, 12), (16, 24)])
def test_an_mpi_items_tasks_are_derived_from_the_rounded_cpus(catalog, asked: int, held: int) -> None:
    """One task per CPU of the ROUNDED ask: the slots mpirun finds always equal the cores held (motronics vp B20)."""
    catalog(TWELVE)
    plan = _plan(asked, cpus_per_task=1)
    assert (plan.cpus, plan.tasks) == (held, held)
    script = render_script(plan, _config(), '~/p/.lab-hpc/x')
    assert f'#SBATCH --ntasks={held}\n' in script
    assert '#SBATCH --cpus-per-task=1\n' in script


def test_a_share_rounds_with_the_unit_or_is_refused_by_name(catalog) -> None:
    catalog(TWELVE)
    plan = _plan(5, cpus_per_task=8)  # 12-CPU unit, 8-CPU share: their common multiple, 24, is held
    assert (plan.cpus, plan.tasks) == (24, 3)
    with pytest.raises(ValueError, match='cpus_per_task'):
        _plan(96, cpus_per_task=7)  # no multiple of 12 and 7 fits the 96-CPU node


def test_no_share_keeps_one_task_holding_every_cpu(catalog) -> None:
    """PLANTED CONTROL: an item declaring no share is today's one task of all its CPUs."""
    catalog(TWELVE)
    plan = _plan(5)
    assert (plan.cpus, plan.tasks) == (12, 1)
    assert '#SBATCH --cpus-per-task=12\n' in render_script(plan, _config(), '~/p/.lab-hpc/x')


def test_an_undeclared_grant_keeps_its_ask_and_says_why(catalog) -> None:
    """PLANTED CONTROL: no architecture, no catalog entry, no catalog -- today's ask, and the reason in the line."""
    catalog(TWELVE)
    plan = _plan(5, replace(GRANT, architecture=''))
    assert plan.cpus == 5
    assert 'core unit undeclared: the grant names no architecture; the ask is kept' in plan.describe()
    assert _plan(5, replace(GRANT, architecture='b')).cpus == 5
    other = replace(GRANT, partitions=('ampereq',))
    assert core_unit('a', other.partitions).source.startswith("core unit undeclared: no class of a holds ['ampereq']")


def test_a_missing_catalog_keeps_the_ask(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('LAB_COMMONS_CONFIG', str(tmp_path / 'config.toml'))
    found = core_unit('a', ('defq',))
    assert (found.cpus, found.rounded(5)) == (0, 5)
    assert 'no cluster catalog' in found.source
