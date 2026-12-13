"""A research job profile is DERIVED, never hand-written: allocated grants + a plan + the job -> one Config per grant.

User ruling (toolchain ledger): every number a research submission carries -- the Slurm account, the partition and
QOS, the page-rounded CPUs and memory -- follows from what is DECLARED (the cluster's ``max_wall``/``qos_max_wall``,
the account's ``[capabilities.<tool>] max_parallel``) and what the plan asks (its ``[cost]``, its needs, its
parallelism). Nothing here is cluster-specific: every fact arrives on a :class:`~lab_commons.hpc.grants.Grant`.

SPREAD IS EXPLICIT. Each :class:`Item` names the grant it runs on; only a plan that says ``round_robin`` deals the
unnamed ones over the grants in order. There is no implicit default grant.

EXTRA REQUESTS ARE EXPLICIT (user ruling D216). A wall above every declared ceiling is admitted ONLY
through a plan's :class:`Extra` -- a requested wall and a non-empty reason -- never silently: the job then takes the
partition with the largest declared ceiling, is submitted with the requested wall, and its :class:`Profile` records
the request (:class:`ExtraRequest`: reason, requested vs ceiling) so the run's record shows it.

REFUSED, each naming its door (:class:`ProfileRefused`): no allocated grant; an item on no allocated grant; a wall
above every declared partition/QOS ceiling without an :class:`Extra`; an :class:`Extra` whose wall a declared ceiling
already holds (unnecessary) or that is shorter than the plan's wall; a needed capability the grant's account does not
declare; a parallelism above that capability's ``max_parallel``; a billed grant whose budget cannot hold the ask
(:func:`lab_commons.hpc.budget.charge`). A research grant keeps NO concurrency cap: its ``concurrent_cores`` is the
grant's own, never set here.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any

from lab_commons.hpc.budget import OverBudget, charge
from lab_commons.hpc.cluster import Runner
from lab_commons.hpc.config import Config, Cost, JobSpec, Policy
from lab_commons.hpc.grants import Grant, Paging
from lab_commons.quantity import parse

__all__ = ['Extra', 'ExtraRequest', 'Item', 'Plan', 'Profile', 'ProfileRefused', 'derive_config']

_GIB = 1024**3
_HOUR = 3600.0


class ProfileRefused(ValueError):
    """A profile cannot be derived; the message names the cause and the door."""


@dataclass(frozen=True)
class Item:
    """One plan item and the grant (its ``user``) it runs on; ``''``: dealt only by a ``round_robin`` plan."""

    name: str
    grant: str = ''


@dataclass(frozen=True)
class Extra:
    """An explicit request for a wall above every declared ceiling: the ``wall`` (a duration) and why."""

    wall: str
    reason: str
    seconds: float = field(init=False)

    def __post_init__(self) -> None:
        """Parse the wall; refuse an empty reason -- an extra request is recorded, so it must say why."""
        if not self.reason.strip():
            msg = f'an extra wall request ({self.wall!r}) needs a non-empty reason: say why no declared wall suffices'
            raise ValueError(msg)
        object.__setattr__(self, 'seconds', parse('extra wall', self.wall, 'duration', positive=True))


@dataclass(frozen=True)
class ExtraRequest:
    """The record of an admitted :class:`Extra`: its reason, the requested wall and the ceiling it exceeds (s)."""

    reason: str
    requested: float
    ceiling: float


@dataclass(frozen=True)
class Plan:
    """What the plan asks: its items, the per-item ``[cost]``, the capabilities it needs and how many run at once."""

    items: tuple[Item, ...]
    cost: Cost
    round_robin: bool = False
    needs: tuple[str, ...] = ()
    parallel: int = 1
    policy: Policy = field(default_factory=Policy)
    extra: Extra | None = None


@dataclass(frozen=True)
class Profile:
    """One grant's derived share of the plan: where it runs and the :class:`Config` it runs under."""

    grant: Grant
    partition: str
    qos: str
    items: tuple[str, ...]
    config: Config
    extra: ExtraRequest | None = None

    @property
    def slurm_account(self) -> str:
        """The ``--account`` the job is submitted under."""
        return self.grant.slurm_account


def _spread(grants: tuple[Grant, ...], plan: Plan) -> dict[str, list[str]]:
    """Each grant user's items: the ones naming it, plus a ``round_robin`` plan's unnamed ones dealt in order."""
    by_user: dict[str, list[str]] = {grant.user: [] for grant in grants}
    dealt = 0
    for item in plan.items:
        if not item.grant:
            if not plan.round_robin:
                msg = (
                    f'item {item.name!r} names no grant and the plan does not say round_robin = true: name its grant '
                    f'(one of {sorted(by_user)}) or declare round_robin -- there is no default grant'
                )
                raise ProfileRefused(msg)
            by_user[grants[dealt % len(grants)].user].append(item.name)
            dealt += 1
        elif item.grant in by_user:
            by_user[item.grant].append(item.name)
        else:
            msg = f'item {item.name!r} names grant {item.grant!r}, not allocated; allocated: {sorted(by_user)}'
            raise ProfileRefused(msg)
    return by_user


def _ceilings(grant: Grant) -> list[tuple[str, str, float | None]]:
    """Each partition (in preference order), its QOS and its declared ceiling (``None``: undeclared)."""
    out = []
    for partition in grant.partitions:
        qos = grant.qos.get(partition, grant.account_qos)
        ceiling = (
            min(grant.max_wall[partition], grant.qos_max_wall.get(qos, math.inf))
            if partition in grant.max_wall
            else None
        )
        out.append((partition, qos, ceiling))
    return out


def _place(grant: Grant, seconds: float, extra: Extra | None) -> tuple[str, str, ExtraRequest | None]:
    """The first partition whose declared ceiling holds *seconds*, its QOS -- or, by *extra*, the largest one's."""
    ceilings = _ceilings(grant)
    declared = [(partition, qos, ceiling) for partition, qos, ceiling in ceilings if ceiling is not None]
    if extra is not None:
        if extra.seconds < seconds:
            msg = (
                f'{grant.name}: the extra wall {extra.wall!r} is shorter than the plan [cost] wall of '
                f'{seconds / _HOUR:g} h -- request at least the plan wall'
            )
            raise ProfileRefused(msg)
        if not declared:
            msg = (
                f'{grant.name}: no partition declares a wall, so an extra request has no ceiling to exceed -- declare '
                f'[hpc.clusters.{grant.cluster_name or "<name>"}] max_wall / qos_max_wall'
            )
            raise ProfileRefused(msg)
        partition, qos, ceiling = max(declared, key=lambda row: row[2])  # first of the largest, preference order
        if extra.seconds <= ceiling:
            msg = (
                f'{grant.name}: the extra wall {extra.wall!r} is unnecessary -- {partition} admits '
                f'{ceiling / _HOUR:g} h; drop Plan.extra and let the declared walls place it'
            )
            raise ProfileRefused(msg)
        return partition, qos, ExtraRequest(extra.reason, extra.seconds, ceiling)
    seen = []
    for partition, qos, ceiling in ceilings:
        if ceiling is not None and seconds <= ceiling:
            return partition, qos, None
        shown = 'undeclared' if ceiling is None else f'{ceiling / _HOUR:g} h'
        seen.append(f'{partition}{f" (qos {qos})" if qos else ""}: {shown}')
    msg = (
        f'{grant.name}: a wall of {seconds / _HOUR:g} h fits no partition ({"; ".join(seen) or "none declared"}) -- '
        f'shorten the plan [cost] wall or cut the item, declare the real ceiling in '
        f'[hpc.clusters.{grant.cluster_name or "<name>"}] max_wall / qos_max_wall, or ask explicitly with '
        "Plan(extra=Extra(wall='<duration>', reason='<why>')), which is recorded in the profile"
    )
    raise ProfileRefused(msg)


def _capabilities(grant: Grant, plan: Plan, declared: Mapping[str, Any]) -> None:
    """Refuse a need the account does not declare, or a parallelism past its ``max_parallel``."""
    for need in plan.needs:
        if need not in declared:
            msg = (
                f'{grant.name}: the plan needs {need!r} and the account declares no [capabilities.{need}] -- run it '
                "on a grant that declares it, or declare it in that account's config source"
            )
            raise ProfileRefused(msg)
        cap = declared[need].get('max_parallel')
        if cap is not None and plan.parallel > cap:
            msg = (
                f'{grant.name}: the plan runs {plan.parallel} {need} at once and [capabilities.{need}] max_parallel = '
                f'{cap} -- lower the plan parallel to {cap} or spread the items over more grants'
            )
            raise ProfileRefused(msg)


def _rounded(cost: Cost, paging: Paging | None) -> Cost:
    """*cost* rounded up to whole pages (:meth:`Paging.pages`); unchanged without paging."""
    if paging is None:
        return cost
    pages = paging.pages(cost.cpus, cost.mem_gb)
    return replace(cost, cpus=pages * paging.page_cpus, mem_gb=pages * paging.page_mem / _GIB)


def _charge(grant: Grant, ask: float, run: Runner | None, today: date | None) -> None:
    """A billed grant's budget charged with *ask* core-hours (:func:`charge`); a free grant passes unread."""
    if not grant.billed:
        return
    if run is None:
        msg = f'{grant.name} is billed: pass the runner of its login so its budget is charged before deriving'
        raise ProfileRefused(msg)
    try:
        charge(run, grant, ask, today=today)
    except OverBudget as over:
        raise ProfileRefused(str(over)) from None


def derive_config(
    grants: tuple[Grant, ...],
    plan: Plan,
    job: Mapping[str, str],
    *,
    capabilities: Mapping[str, Mapping[str, Any]],
    paging: Paging | None = None,
    run: Runner | None = None,
    today: date | None = None,
) -> tuple[Profile, ...]:
    """One :class:`Profile` per allocated grant the plan's items land on.

    *job* carries ``sha``, ``repo_url`` and ``entry`` (optionally ``name``); *capabilities* is each grant user's
    validated ``[capabilities]`` (:func:`lab_commons.box.machine.provided`); *run* reaches a billed grant's login.

    Raises:
        ProfileRefused: see the module docstring; every message names its door.

    """
    if not grants:
        msg = "no allocated grant: allocate one in the task's TASK.md hpc: field (the integrator's), then derive"
        raise ProfileRefused(msg)
    cost = _rounded(plan.cost, paging)
    spec = JobSpec(**{key: job[key] for key in ('sha', 'repo_url', 'entry', 'name') if key in job})
    spread = _spread(grants, plan)
    profiles = []
    for grant in grants:
        if not (items := spread[grant.user]):
            continue
        partition, qos, extra = _place(grant, cost.seconds, plan.extra)
        submitted = cost if extra is None else replace(cost, seconds=extra.requested)
        _capabilities(grant, plan, capabilities.get(grant.user, {}))
        _charge(grant, len(items) * submitted.cpus * submitted.seconds / _HOUR, run, today)
        config = Config(job=spec, cost=submitted, policy=replace(plan.policy, grants=(grant.user,)))
        profiles.append(Profile(grant, partition, qos, tuple(items), config, extra))
    return tuple(profiles)
