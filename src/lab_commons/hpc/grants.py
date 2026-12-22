"""Which cluster accounts THIS MACHINE may use -- the ``[hpc]`` table of the machine file.

A GRANT IS AN ACCOUNT THIS BOX MAY REACH, NEVER A SHARE OF IT. The accounts are ONE POOL: no session owns
one, and admission fits each job against what the account has free now. What each SESSION is USING is read
from Slurm at plan time, never stored, because every job a session submits carries
``--comment=lc:session=<name>`` and ``squeue`` reports it back on every account
(:mod:`lab_commons.hpc.slurm`). A stored usage figure would be a second copy of Slurm's own state, wrong
the moment a job ends.

A SESSION HAS A SHARE, NOT AN ACCOUNT, AND NO MACHINE FILE HOLDS IT (user ruling 2026-10-17).
``$LC_HPC_SESSION`` names the session this process submits for. What it may hold at once across the whole
pool is derived from Slurm at plan time, or set by one expiring forge record
(:mod:`lab_commons.hpc.allocation`) -- an allocation between sessions is temporary. Past its share a job
WAITS (:func:`lab_commons.hpc.plan.allocate` gives it no room); only a task past a per-task ceiling is
refused. No ``$LC_HPC_SESSION`` tags nothing and caps nothing.

AN ACCOUNT IS ``(user, slurm_account)`` ON ONE DECLARED CLUSTER. A cluster's facts -- its login hosts, partitions,
QOS, compute-node set-up, the nodes no job may use, architecture, where an account's trees live, and which of its Slurm
accounts are billed -- are declared ONCE under ``[hpc.clusters.<name>]``; a grant names its cluster and inherits them,
so no fact of a cluster is repeated per account. ``hosts`` is ordered: the runner
(:func:`lab_commons.hpc.cluster.runner_for`) tries each with ``BatchMode`` ssh and a short connect timeout and uses
the first that answers. Every host of one cluster shares Slurm and the home directory, so a run submitted through one
is read back through another.

A MACHINE REACHES AN ACCOUNT BY ITS ROLE (HPC-ACCESS-BY-ROLE). Every grant declares a ``role``; the machine's
``[hpc] reach`` lists the roles it may use, and :func:`load_grants` keeps only the grants whose role it lists.
An account another role reaches is REFUSED by name (:class:`AccessRefused`), never silently skipped, and a machine
whose reach holds no grant is refused outright. What a role DOES is its reader's (``[hpc.roles]``).

NO SECRETS. ``user@host`` is the ``ssh`` target; keys, ports and jump hosts stay in ``~/.ssh/config``.

The ``[hpc]`` table (:mod:`lab_commons.config`; the declarations usually come from the family layer)::

    [hpc]
    reach = ["research"]                 # the roles THIS machine may use; [] reaches nothing

    [hpc.cluster_reach.<name>]           # how THIS machine's network reaches it (lab_commons.hpc.reach)
    reach = "vpn"                        # "direct" | "vpn"; undeclared, no ssh to its hosts is attempted
    direct = ["host-a"]                  # the machines that reach it directly

    [hpc.clusters.<name>]
    hosts = ["login1.cluster.example", "login2.cluster.example"]   # tried in order, >= 1
    partitions = ["shortq", "defq"]      # optional: candidates, in preference order
    qos = { devq = "dev" }               # optional: partitions that need a --qos
    setup = ["module load git/2.42.0"]   # optional: run first in every array task
    architecture = "site-arch"           # optional: its entry in the cluster catalog (lab_commons.hpc.topology)
    root = "/work/proj/{user}"           # optional: an account's trees, when compute nodes cannot see home
    exclude_nodes = [{ node = "node047", until = 2027-01-05, evidence = "jobs 81_0, 82_0 failed 2:0 in seconds" }]
                                         # optional: nodes no job may use (--exclude) UNTIL a date, each with its
                                         # evidence; on/after until it no longer excludes and every load says so
    max_wall = { shortq = "12 h" }       # optional: the longest wall each partition admits (a duration)
    qos_max_wall = { free = "2 d" }      # optional: the longest wall each QOS admits, binding below max_wall

    [hpc.clusters.<name>.slurm_accounts.<slurm account>]
    billed = false                       # true: every job here spends money
    qos = "free"                         # optional: the QOS this account asks where [qos] maps no partition
    budget = { core_time = "1000 h", since = 2026-01-01, until = 2028-01-01 }   # TOTAL core time, until exclusive
    cores = 90                           # optional: the CI ceiling until its GrpTRES cpu is first measured
    request_cores = 16                   # optional: the most cores its test REQUESTS hold at once

    [[hpc.grant]]
    user = "me"
    cluster = "<name>"
    slurm_account = "acct-free"          # one of the cluster's [slurm_accounts]
    role = "research"                    # matched against [hpc] reach
    owner = "A. Person"                  # optional: who holds the account
    priority = 0                         # optional; breaks a tie between equally fast grants
    concurrent_cores = 16                # optional override: the most cores its pending + running jobs hold at
                                         # once; else its account's MEASURED GrpTRES cpu, else its declared
                                         # cores, else 16 on a "verification" grant, none (quota only) else
    request_cores = 8                    # optional override of the request cap: else its slurm account's, else
                                         # [hpc] request_cores, else 16

    [hpc.paging]                         # optional; undeclared, placement ignores size and region
    page_cpus = 8                        # one page: a SMALL task fits it
    page_mem = "20 GiB"
    large_pages = 4                      # more pages than this is LARGE; between, MEDIUM
    movable = "30 min"                   # a rerun-safe task this short may borrow the large-job region

A BILLED ACCOUNT IS CHARGED AGAINST ITS BUDGET BEFORE EVERY ``sbatch`` (:mod:`lab_commons.hpc.budget`): what it
has spent in ``[since, until)`` plus what its queued work may still spend plus this ask must fit ``core_time``, or the
submission is refused; a billed account with no budget is refused. A free account is never budget-checked.

PAGING IS OS MEMORY MANAGEMENT OVER THE POOL (user design 2026-10-17). Tasks are page-sized so free memory
is never shattered into holes no task fits; the emptiest account is the large-job region, borrowed only by
small movable tasks, and drained -- never killed -- while a large job waits (:func:`lab_commons.hpc.region.region`).

A BILLED GRANT RUNS ONLY WHAT NO FREE GRANT CAN HOLD (user ruling 2026-10-27). Work is spanned over the
free grants alone; only when they cannot hold its wall -- the span refuses, or an item's padded wall exceeds
every free partition+QOS ceiling -- is it spanned over the billed grants alone, never a mix. A free-grant
OUTAGE is not that: with free grants declared and none answering, the work is refused
rather than billed (:func:`lab_commons.hpc.jobs.tiered`).

``setup`` IS THE CLUSTER'S, NOT THE JOB'S. A compute node's environment is a fact of the cluster -- a real cluster's
compute nodes have no ``git`` until a module is loaded (measured 2026-10-09: 126 git-calling tests errored
``FileNotFoundError: 'git'`` there, while the login node has it) -- so it is declared once per cluster and
prepended to every shard script its grants submit, before the job's own set-up.

``exclude_nodes`` IS THE CLUSTER'S TOO. A node that is reachable but unfit -- measured 2026-11-26 (Ada): comp047 and
comp049 read GPFS small files at ~15 KB/s and a gate job stalled 56 min on one -- is avoided by every job its grants
submit (``#SBATCH --exclude``, :func:`lab_commons.hpc.cluster.render_script`), and a grant's probe drops it
(:func:`lab_commons.hpc.cluster.probe`), so no plan counts capacity its jobs may not use.

An exclusion is TEMPORARY BY DESIGN (user ruling 2026-12-22): each entry carries its ``evidence`` and an ``until``
date, so a faulty-node exclusion can never silently become permanent. Before ``until`` the node is excluded; on and
after it the entry excludes nothing and every load prints one line naming the entry, its evidence and the door
(re-verify the node, then delete the entry or extend ``until`` with new evidence). It warns rather than refuses: a
lapsed date must not break unrelated runs on every cluster, yet the line is printed by every plan, submit and status.
"""

from __future__ import annotations

import importlib
import math
import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Final

from lab_commons.config import config_path, section
from lab_commons.hpc.accountcores import measured_ceiling, recorded
from lab_commons.hpc.config import Cluster, Cost
from lab_commons.hpc.retired import RETIRED
from lab_commons.quantity import Renamed, parse, refuse_renamed

__all__ = [
    'ACCESS_RULE', 'COMMENT_PREFIX', 'SESSION_ENV', 'AccessRefused', 'Budget', 'Grant', 'Machine', 'Paging', 'Session',
    'check_target', 'declared_grants', 'load_grants',
]  # fmt: skip

#: Every submitted job's ``--comment`` starts with this, followed by the session name.
COMMENT_PREFIX: Final = 'lc:session='

#: The session this process submits for; the one source of the tag.
SESSION_ENV: Final = 'LC_HPC_SESSION'

#: The role of a grant that serves the forge's tests: its concurrency is capped by default.
VERIFICATION_ROLE: Final = 'verification'
#: The cores a VERIFICATION grant's pending and running jobs may hold AT ONCE when its ``[[hpc.grant]]`` declares
#: no ``concurrent_cores`` (U-HPC-CONCURRENT: 2026-12-03 "at most 16 cores at once", never a day's total;
#: 2026-12-04 "16 cores because verification's main job is testing -- research accounts get no cap"). A grant of
#: any other role has no ceiling unless it declares one.
DEFAULT_VERIFICATION_CONCURRENT_CORES: Final = 16
#: The cores test REQUESTS made outside CI (``forge request``, seat-filed runs) may hold at once on a grant when
#: neither the grant, its Slurm account nor ``[hpc] request_cores`` declares one (user 2026-12-10, translated:
#: "16 cores is the cap for test requests allowed outside CI"); CI parts read the account's ``cores``.
DEFAULT_REQUEST_CORES: Final = 16

#: The rule a refusal of an unreached account names.
ACCESS_RULE: Final = 'HPC-ACCESS-BY-ROLE'

#: Keys of ``[hpc]`` that were retired, each with its remedy.
_RETIRED_KEYS: Final = {
    'workstation': f'jobs are tagged by session (${SESSION_ENV}) -- delete the line',
    'session': (
        'a session share is derived from Slurm, or overridden by one expiring forge record '
        '(python -m dev_lab.dev.hpcaccount allocate) -- delete the table'
    ),
}


@dataclass(frozen=True)
class Session:
    """What one session may hold at once across the whole pool, pending tasks included.

    Caps ``None`` are DERIVED at plan time (:func:`lab_commons.hpc.allocation.derived`) -- of the whole pool, or
    of what the override record's *fixed* named shares leave (:data:`lab_commons.hpc.allocation.RECORD`).
    Per-task ceilings are optional either way.
    """

    name: str
    cpus: float | None = None
    mem_gb: float | None = None
    tasks: int | None = None
    task_cpus: float | None = None
    task_mem_gb: float | None = None
    #: Under an override that does not name this session: each named session's fixed ``(name, cpus, mem_gb)``.
    fixed: tuple[tuple[str, float, float], ...] = ()

    def __post_init__(self) -> None:
        """No cap is negative; a per-task ceiling is positive."""
        caps = (self.tasks, self.cpus, self.mem_gb)
        ceilings = (self.task_cpus, self.task_mem_gb)
        if any(c is not None and c < 0 for c in caps) or any(c is not None and c <= 0 for c in ceilings):
            msg = f'a session cap is never negative and a per-task ceiling is positive, got {self}'
            raise ValueError(msg)


@dataclass(frozen=True)
class Paging:
    """The page every task is sized in, where LARGE begins, and the wall under which a rerun-safe task is movable."""

    page_cpus: int
    page_mem: float  # bytes
    large_pages: int
    movable: float  # seconds

    def __post_init__(self) -> None:
        """Every bound is positive."""
        if min(self.page_cpus, self.page_mem, self.large_pages, self.movable) <= 0:
            msg = f'every paging bound is positive, got {self}'
            raise ValueError(msg)

    def pages(self, cpus: float, mem_gb: float) -> int:
        """Pages a task of *cpus* and *mem_gb* (GiB, a :class:`Cost`'s unit) occupies -- the larger of the two."""
        return max(1, math.ceil(cpus / self.page_cpus), math.ceil(mem_gb * _GIB / self.page_mem))

    def size(self, cost: Cost) -> str:
        """``small`` (one page), ``large`` (more than ``large_pages``) or ``medium``."""
        pages = self.pages(cost.cpus, cost.mem_gb)
        return 'small' if pages == 1 else 'large' if pages > self.large_pages else 'medium'


def _paging(raw: dict[str, Any] | None, source: str) -> Paging | None:
    """``[hpc.paging]``, every key required (``page_mem`` a size, ``movable`` a duration); ``None`` when undeclared."""
    if raw is None:
        return None
    where = f'{source}: [hpc.paging]'
    refuse_renamed(where, raw, _PAGING_RENAMED)
    known = set(Paging.__dataclass_fields__)
    if set(raw) != known:
        msg = f'{where} declares exactly {sorted(known)}, got {sorted(raw)}'
        raise ValueError(msg)
    return Paging(
        page_cpus=raw['page_cpus'],
        page_mem=parse(f'{where} page_mem', raw['page_mem'], 'size', positive=True),
        large_pages=raw['large_pages'],
        movable=parse(f'{where} movable', raw['movable'], 'duration', positive=True),
    )


def _session(source: str) -> Session | None:
    """``$LC_HPC_SESSION``'s session, its caps derived; ``None`` when unset."""
    name = os.environ.get(SESSION_ENV, '').strip()
    if not name:
        return None
    if any(c.isspace() or c in ',;' for c in name):
        msg = f'{source}: ${SESSION_ENV} must be a name without spaces, commas or semicolons, got {name!r}'
        raise ValueError(msg)
    return Session(name)


_ISO_DATE: Final = re.compile(r'\d{4}-\d{2}-\d{2}')


@dataclass(frozen=True)
class Budget:
    """A billed Slurm account's TOTAL allocation: *core_time* (seconds of one core) over ``[since, until)``.

    Declared ``core_time = "20000 h"``. Both ends are ISO dates (a TOML date or its string); *until* is EXCLUSIVE --
    the first day the allocation is over.
    """

    core_time: float
    since: str
    until: str

    @property
    def core_hours(self) -> float:
        """The budget in core-hours, the unit the ``sacct`` ledger is summed in (:mod:`lab_commons.hpc.budget`)."""
        return self.core_time / 3600

    def __post_init__(self) -> None:
        """A budget is positive and spans a non-empty window of dates; both ends are kept as ISO strings."""
        object.__setattr__(self, 'since', str(self.since))
        object.__setattr__(self, 'until', str(self.until))
        dated = _ISO_DATE.fullmatch(self.since) and _ISO_DATE.fullmatch(self.until)
        if not self.core_time > 0 or not dated or self.until <= self.since:
            msg = f'a budget is positive core_time over ISO dates since < until (YYYY-MM-DD), got {self}'
            raise ValueError(msg)


@dataclass(frozen=True)
class Grant:
    """One Slurm account on one cluster, reached over ``ssh`` as ``user`` at the first answering host.

    The cluster's facts (hosts, partitions, qos, setup, exclude_nodes, architecture, root, billed, budget) are copied
    from its ``[hpc.clusters.<name>]`` by :func:`load_grants`; a grant table never states them.
    """

    user: str
    hosts: tuple[str, ...]
    slurm_account: str
    priority: int = 0
    partitions: tuple[str, ...] = ()
    qos: dict[str, str] = field(default_factory=dict)
    setup: tuple[str, ...] = ()
    #: This account's compute costs money: it runs only work no free grant can hold, inside its :attr:`budget`.
    billed: bool = False
    #: A billed account's total allocation; ``None``: undeclared, and a billed submission is then refused.
    budget: Budget | None = None
    #: The cluster catalog's architecture this account runs on (:mod:`lab_commons.hpc.topology`); ``''``: none.
    architecture: str = ''
    #: The role this account plays, matched against ``[hpc] reach``; what a role DOES is ``[hpc.roles]``' reader's.
    role: str = ''
    #: The declared cluster's name; ``''`` for a grant built in code.
    cluster_name: str = ''
    #: Where this account's trees live when its compute nodes cannot see home; ``''``: under home.
    root: str = ''
    #: Who holds the account; ``''``: undeclared.
    owner: str = ''
    #: The cluster's nodes no job of this account may use (``#SBATCH --exclude``); ``()``: none.
    exclude_nodes: tuple[str, ...] = ()
    #: The most cores this account's pending and running jobs may hold at once; admission and every throttle
    #: are held to it (:func:`lab_commons.hpc.plan.headroom`), the cluster's own quota still binding below it.
    #: Its precedence (:func:`lab_commons.hpc.accountcores.measured_ceiling`): the grant's own ``concurrent_cores``,
    #: else its Slurm account's RECORDED ``GrpTRES`` cpu (user rulings 2026-12-10), else -- never measured -- the
    #: account's declared ``cores``, else :data:`DEFAULT_VERIFICATION_CONCURRENT_CORES` on a ``verification``
    #: grant; ``None`` -- any other role unmeasured and undeclared, or a grant built in code -- is no ceiling
    #: beyond the quota.
    concurrent_cores: int | None = None
    #: Where :attr:`concurrent_cores` came from, as a refusal names it (``"uon-free GrpTRES cpu = 96, measured
    #: 2026-12-10T11:00Z"``); ``''``: none.
    concurrent_cores_source: str = ''
    #: The grant's own declared ``concurrent_cores`` (an override above any measurement); ``None``: undeclared.
    cores_override: int | None = None
    #: Its Slurm account's declared ``cores`` (a fallback below the measured ``GrpTRES`` cpu); ``None``: undeclared.
    account_cores: int | None = None
    #: The most cores this account's test REQUESTS (outside CI) may hold at once: the grant's ``request_cores``,
    #: else its Slurm account's, else ``[hpc] request_cores``, else :data:`DEFAULT_REQUEST_CORES`.
    request_cores: int = DEFAULT_REQUEST_CORES
    #: Where :attr:`request_cores` came from, as a refusal names it (``"request_cores = 16 (family default)"``).
    request_cores_source: str = ''
    #: The QOS this Slurm account asks wherever :attr:`qos` maps no partition (``uon-free`` holds only ``free``).
    account_qos: str = ''
    #: The longest wall (seconds) each partition admits, as the cluster declares it; an undeclared one is unknown.
    max_wall: dict[str, float] = field(default_factory=dict)
    #: The longest wall (seconds) each QOS admits; it binds below :attr:`max_wall` (:mod:`lab_commons.hpc.profile`).
    qos_max_wall: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """A grant names who, where and which account."""
        if not self.user or not self.slurm_account or not self.hosts or not all(self.hosts):
            msg = f'a grant names its user, at least one login host and its slurm_account, got {self}'
            raise ValueError(msg)

    @property
    def account(self) -> tuple[str, str]:
        """``(user, slurm_account)`` -- what quota and usage are counted against."""
        return self.user, self.slurm_account

    @property
    def name(self) -> str:
        """``user@first-host (slurm_account)`` -- how messages and records name this grant."""
        return f'{self.user}@{self.hosts[0]} ({self.slurm_account})'

    @property
    def targets(self) -> tuple[str, ...]:
        """The ``ssh`` targets, in the order they are tried."""
        return tuple(f'{self.user}@{host}' for host in self.hosts)

    def same_cluster(self, other: Grant) -> bool:
        """Whether *other* reaches the same cluster -- they share a login host."""
        return not set(self.hosts).isdisjoint(other.hosts)

    def cluster(self) -> Cluster:
        """The planner's view of this grant: which partitions it may ask for, under which QOS, avoiding which nodes."""
        return Cluster(
            partitions=self.partitions, qos=self.qos, exclude_nodes=self.exclude_nodes, account_qos=self.account_qos
        )


@dataclass(frozen=True)
class Affinity:
    """Which accounts produce forge verify parts, and whether research may borrow them (user ruling 2026-10-30).

    Data, never declared here: the forge's host cards carry *verify* and its reader supplies it; *borrow* is the
    user's unexpired opt-in in the allocation record (:func:`lab_commons.hpc.affinity.resolve`). Each is a
    grant's ``user``.
    """

    #: The verify accounts: a research submission never lands on one by default.
    verify: frozenset[str] = frozenset()
    #: The user opted in to research borrowing them (:data:`lab_commons.hpc.allocation.RESEARCH_BORROWS_VERIFY`).
    borrow: bool = False


class AccessRefused(PermissionError):
    """An account this machine's ``[hpc] reach`` does not reach was asked for; the message names rule and remedy."""


def _refusal(grant: Grant, reach: frozenset[str]) -> str:
    return (
        f'{grant.user} ({grant.cluster_name} {grant.slurm_account}) is a {grant.role!r} account and this machine '
        f'reaches {sorted(reach)} -- {ACCESS_RULE}: a machine uses only the accounts whose role its declaration '
        f"lists. Run it from a machine that reaches {grant.role!r}, or change this machine's declared reach in the "
        'config source, never by a local edit'
    )


@dataclass(frozen=True)
class Machine:
    """The session this process submits for, and every grant the machine REACHES."""

    session: Session | None
    grants: tuple[Grant, ...]
    paging: Paging | None = None
    #: The verify accounts a research submission yields (:mod:`lab_commons.hpc.affinity`); ``None``: none known.
    affinity: Affinity | None = None
    #: ``[hpc.roles.<name>]`` as written, carried UNINTERPRETED: the roles' meaning is the reader's (dev-lab).
    roles: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    #: The declared grants this machine's reach does NOT hold: named by :meth:`grant`'s refusal, never used.
    refused: tuple[Grant, ...] = ()
    #: The roles this machine reaches (``[hpc] reach``, plus what a verified session role adds).
    reach: frozenset[str] = frozenset()
    #: Per refused role: how a session comes to reach it (``[hpc] session_reach``); ``''``: no session role does.
    hints: Mapping[str, str] = field(default_factory=dict)

    @property
    def comment(self) -> str:
        """The ``--comment`` every job of this session carries; ``''`` without one."""
        return COMMENT_PREFIX + self.session.name if self.session else ''

    def grant(self, user: str) -> Grant:
        """The reached grant of *user*.

        Raises:
            AccessRefused: *user* is a declared account another role reaches.
            LookupError: no grant declares *user*.

        """
        for grant in self.grants:
            if grant.user == user:
                return grant
        for grant in self.refused:
            if grant.user == user:
                raise AccessRefused(_refusal(grant, self.reach) + self.hints.get(grant.role, ''))
        msg = f'no [[hpc.grant]] declares user {user!r}; reached: {sorted({g.user for g in self.grants})}'
        raise LookupError(msg)


#: The keys a ``[[hpc.grant]]`` table may carry: who, which cluster and account, its role. The rest is the cluster's.
_GRANT_KEYS: Final = frozenset(
    {'user', 'cluster', 'slurm_account', 'role', 'owner', 'priority', 'concurrent_cores', 'request_cores'}
)
#: The keys of one ``[hpc.clusters.<name>]``.
_CLUSTER_KEYS: Final = frozenset(
    {
        'hosts',
        'partitions',
        'qos',
        'setup',
        'exclude_nodes',
        'architecture',
        'root',
        'slurm_accounts',
        'max_wall',
        'qos_max_wall',
    }
)
#: What a node name may not hold: ``--exclude`` is comma-joined, and a hostlist range would never match a probed name.
_NOT_IN_A_NODE_NAME: Final = re.compile(r'[\s,\[\]]')
#: The keys of one ``[hpc.clusters.<name>.slurm_accounts.<account>]``.
_ACCOUNT_KEYS: Final = frozenset({'billed', 'budget', 'qos', 'cores', 'request_cores'})
#: Unit-suffixed keys retired by the 2026-11-25 ruling, refused with the line that replaces them; never read.
_BUDGET_RENAMED: Final = {'core_hours': Renamed('core_time', 'h')}
_PAGING_RENAMED: Final = {'page_mem_gb': Renamed('page_mem', 'GiB'), 'movable_minutes': Renamed('movable', 'min')}
_GIB: Final = 1024**3
#: The keys of ``[hpc]``.
_HPC_KEYS: Final = frozenset(
    {
        'reach',
        'session_reach',
        'session_verifier',
        'clusters',
        'cluster_reach',
        'grant',
        'paging',
        'roles',
        'ssh',
        'request_cores',
    }
)


def _refuse_keys(raw: Mapping[str, Any], known: frozenset[str], where: str, source: str) -> None:
    for key in raw:
        if (remedy := RETIRED.get(f'{where} {key}')) is not None:
            msg = f'{source}: {where} {key} is retired: {remedy}'
            raise ValueError(msg)
    if unknown := set(raw) - known:
        msg = f'{source}: {where} has unknown keys {sorted(unknown)}; known: {sorted(known)}'
        raise ValueError(msg)


def _cores(value: object, where: str, source: str) -> int | None:
    """*value* as a core ceiling: ``None`` (undeclared) or a whole number >= 1, else refused naming *where*."""
    if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 1):
        msg = f'{source}: {where} is a whole number of cores >= 1, got {value!r}'
        raise ValueError(msg)
    return value


def _account(facts: object, where: str, source: str) -> tuple[bool, Budget | None, str, int | None, int | None]:
    billed, budget = _billing(facts, where, source)
    qos = facts.get('qos', '')  # type: ignore[union-attr] -- _billing proved a dict
    if not isinstance(qos, str):
        msg = f'{source}: {where} qos names the one QOS this account asks (qos = "free"), got {qos!r}'
        raise ValueError(msg)  # noqa: TRY004 -- a declaration defect, refused like every other
    cores = _cores(facts.get('cores'), f'{where} cores', source)  # type: ignore[union-attr]
    requests = _cores(facts.get('request_cores'), f'{where} request_cores', source)  # type: ignore[union-attr]
    return billed, budget, qos, cores, requests


def _billing(facts: object, where: str, source: str) -> tuple[bool, Budget | None]:
    if not isinstance(facts, dict) or not isinstance(facts.get('billed'), bool):
        msg = f'{source}: {where} declares billed = true|false'
        raise ValueError(msg)  # noqa: TRY004 -- a declaration defect, refused like every other
    _refuse_keys(facts, _ACCOUNT_KEYS, where, source)
    budget = facts.get('budget')
    if budget is not None and not facts['billed']:
        msg = f'{source}: {where} is free: a budget belongs to a billed account'
        raise ValueError(msg)
    if budget is None:
        return facts['billed'], None
    if not isinstance(budget, dict):
        msg = f'{source}: {where} budget is a table {{ core_time = "<n> h", since = <date>, until = <date> }}'
        raise ValueError(msg)  # noqa: TRY004 -- a declaration defect, refused like every other
    refuse_renamed(f'{source}: {where} budget', budget, _BUDGET_RENAMED)
    core_time = parse(f'{source}: {where} budget.core_time', budget.get('core_time'), 'duration', positive=True)
    return facts['billed'], Budget(**{**budget, 'core_time': core_time})


#: The keys of one ``exclude_nodes`` entry; all are required.
_EXCLUSION_KEYS: Final = frozenset({'node', 'until', 'evidence'})
_EXCLUSION_FORM: Final = (
    '[{ node = "comp001", until = 2027-01-05, evidence = "jobs 81_0, 82_0 failed 2:0 in seconds" }] -- '
    'a node name, a TOML date the exclusion lapses on, and the evidence for it'
)
#: The expired entries already announced by this process, so a command that loads twice says it once.
_ANNOUNCED: set[tuple[str, str, date]] = set()


def _today() -> date:
    """The clock an exclusion's ``until`` is judged by; tests replace it."""
    return datetime.now().astimezone().date()


def _exclude_nodes(value: object, where: str, source: str) -> tuple[str, ...]:
    """The ACTIVE excluded node names; an expired entry is announced on stderr and excludes nothing.

    Raises:
        ValueError: not a list of ``{ node, until, evidence }`` tables (a bare node name included).

    """
    if not isinstance(value, list):
        msg = f'{source}: {where} exclude_nodes is a list of entries {_EXCLUSION_FORM}, got {value!r}'
        raise ValueError(msg)  # noqa: TRY004 -- a declaration defect, refused like every other
    active, today = [], _today()
    for entry in value:
        if not isinstance(entry, dict) or set(entry) != _EXCLUSION_KEYS:
            msg = (
                f'{source}: {where} exclude_nodes entry {entry!r} is not {{ node, until, evidence }}; an exclusion is '
                f'temporary and evidenced: {_EXCLUSION_FORM}'
            )
            raise ValueError(msg)
        node, until, evidence = entry['node'], entry['until'], entry['evidence']
        if not isinstance(node, str) or not node or _NOT_IN_A_NODE_NAME.search(node):
            msg = f'{source}: {where} exclude_nodes node is one node name (no comma, space or range), got {node!r}'
            raise ValueError(msg)
        if not isinstance(until, date) or isinstance(until, datetime):
            msg = f'{source}: {where} exclude_nodes {node} until is a TOML date (until = 2027-01-05), got {until!r}'
            raise ValueError(msg)  # noqa: TRY004 -- a declaration defect, refused like every other
        if not isinstance(evidence, str) or not evidence.strip():
            msg = f'{source}: {where} exclude_nodes {node} evidence names why (failed job ids), got {evidence!r}'
            raise ValueError(msg)
        if today < until:
            active.append(node)
        elif (where, node, until) not in _ANNOUNCED:
            _ANNOUNCED.add((where, node, until))
            sys.stderr.write(expired_line(where, node, until, evidence, source) + '\n')
    return tuple(active)


def expired_line(where: str, node: str, until: date, evidence: str, source: str) -> str:
    """The one line an expired exclusion prints: the entry, its evidence and the door."""
    return (
        f'{source}: {where} exclude_nodes {node} EXPIRED on {until.isoformat()} and no longer excludes it '
        f'(evidence: {evidence}); re-verify {node}, then delete the entry or extend until with new evidence'
    )


def _walls(value: object, key: str, where: str, source: str) -> dict[str, float]:
    """A ``{ <name> = "<duration>" }`` wall table in seconds; anything else is refused by name."""
    if not isinstance(value, dict):
        msg = f'{source}: {where} {key} maps a name to its longest wall ({key} = {{ shortq = "12 h" }}), got {value!r}'
        raise ValueError(msg)  # noqa: TRY004 -- a declaration defect, refused like every other
    return {
        name: parse(f'{source}: {where} {key}.{name}', wall, 'duration', positive=True) for name, wall in value.items()
    }


def _clusters(raw: object, source: str) -> dict[str, dict[str, Any]]:
    """Each declared cluster's table, its Slurm accounts resolved to (billed, budget, qos, cores, request_cores)."""
    if not isinstance(raw, dict) or not all(isinstance(table, dict) for table in raw.values()):
        msg = f'{source}: [hpc.clusters] holds one [hpc.clusters.<name>] table per cluster'
        raise ValueError(msg)
    clusters = {}
    for name, table in raw.items():
        where = f'[hpc.clusters.{name}]'
        _refuse_keys(table, _CLUSTER_KEYS, where, source)
        accounts = table.get('slurm_accounts')
        if not table.get('hosts') or not isinstance(accounts, dict) or not accounts:
            msg = f'{source}: {where} declares its login hosts and at least one slurm_accounts.<account>'
            raise ValueError(msg)
        excluded = _exclude_nodes(table.get('exclude_nodes', []), where, source)
        walls = {key: _walls(table.get(key, {}), key, where, source) for key in ('max_wall', 'qos_max_wall')}
        resolved = {acct: _account(facts, f'{where} slurm_accounts.{acct}', source) for acct, facts in accounts.items()}
        clusters[name] = {**table, **walls, 'exclude_nodes': excluded, 'slurm_accounts': resolved}
    return clusters


def _grant(
    raw: dict[str, Any], clusters: Mapping[str, Mapping[str, Any]], source: str, family_requests: int | None = None
) -> Grant:
    _refuse_keys(raw, _GRANT_KEYS, '[[hpc.grant]]', source)
    user, name, account = raw.get('user', ''), raw.get('cluster', ''), raw.get('slurm_account', '')
    if not raw.get('role'):
        msg = f'{source}: [[hpc.grant]] {user!r} declares no role; a machine reaches an account only by its role'
        raise ValueError(msg)
    if name not in clusters:
        msg = f'{source}: [[hpc.grant]] {user!r} names cluster {name!r}; declared: {sorted(clusters)}'
        raise ValueError(msg)
    cluster = clusters[name]
    if account not in cluster['slurm_accounts']:
        msg = (
            f'{source}: [[hpc.grant]] {user!r} names slurm_account {account!r}, not one of '
            f'[hpc.clusters.{name}] slurm_accounts {sorted(cluster["slurm_accounts"])}'
        )
        raise ValueError(msg)
    billed, budget, account_qos, account_cores, account_requests = cluster['slurm_accounts'][account]
    cores, said = _ceiling(raw, account, account_cores, source)
    requests, requests_said = _request_cap(raw, account, account_requests, family_requests, source)
    return Grant(
        user=user,
        hosts=tuple(cluster['hosts']),
        slurm_account=account,
        priority=raw.get('priority', 0),
        partitions=tuple(cluster.get('partitions', ())),
        qos=dict(cluster.get('qos', {})),
        setup=tuple(cluster.get('setup', ())),
        exclude_nodes=tuple(cluster.get('exclude_nodes', ())),
        billed=billed,
        budget=budget,
        account_qos=account_qos,
        architecture=cluster.get('architecture', ''),
        role=raw['role'],
        cluster_name=name,
        root=cluster.get('root', '').replace('{user}', user),
        owner=raw.get('owner', ''),
        concurrent_cores=cores,
        concurrent_cores_source=said,
        cores_override=raw.get('concurrent_cores'),
        account_cores=account_cores,
        request_cores=requests,
        request_cores_source=requests_said,
        max_wall=dict(cluster['max_wall']),
        qos_max_wall=dict(cluster['qos_max_wall']),
    )


def _ceiling(raw: Mapping[str, Any], account: str, account_cores: int | None, source: str) -> tuple[int | None, str]:
    """A grant's concurrent-core ceiling and where it came from (D182/D183).

    Its own ``concurrent_cores`` override, else its Slurm account's ``cores``, else the role default.
    """
    own = _cores(raw.get('concurrent_cores'), f'[[hpc.grant]] {raw.get("user", "")!r} concurrent_cores', source)
    if own is not None:
        return own, f'[[hpc.grant]] concurrent_cores = {own}'
    if account_cores is not None:
        return account_cores, f'{account} cores = {account_cores}'
    if raw['role'] == VERIFICATION_ROLE:
        return DEFAULT_VERIFICATION_CONCURRENT_CORES, f'verification default {DEFAULT_VERIFICATION_CONCURRENT_CORES}'
    return None, ''


def _request_cap(
    raw: Mapping[str, Any], account: str, account_cap: int | None, family_cap: int | None, source: str
) -> tuple[int, str]:
    """A grant's request cap and where it came from: its own, else its account's, else the family's, else 16."""
    own = _cores(raw.get('request_cores'), f'[[hpc.grant]] {raw.get("user", "")!r} request_cores', source)
    if own is not None:
        return own, f'[[hpc.grant]] request_cores = {own}'
    if account_cap is not None:
        return account_cap, f'{account} request_cores = {account_cap}'
    if family_cap is not None:
        return family_cap, f'[hpc] request_cores = {family_cap}'
    return DEFAULT_REQUEST_CORES, f'request_cores = {DEFAULT_REQUEST_CORES} (family default)'


def _roles_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(role, str) and role for role in value)


def _session_roles(raw: Mapping[str, Any], source: str) -> frozenset[str]:
    """The session roles the declared verifier proves THIS session holds; none without a verifier."""
    spec = raw.get('session_verifier', '')
    if not spec:
        return frozenset()
    module, _, name = str(spec).partition(':')
    try:
        held = getattr(importlib.import_module(module), name)()
    except (ImportError, AttributeError) as missing:
        msg = f'{source}: [hpc] session_verifier {spec!r} does not load ({missing}); a session role is never assumed'
        raise ValueError(msg) from None
    return frozenset(held)


def _reach(raw: Mapping[str, Any], source: str) -> frozenset[str]:
    """The roles this machine reaches: its own ``reach``, plus what a VERIFIED session role adds on top.

    A session role never widens a machine that reaches nothing: with ``reach = []`` it adds nothing.
    """
    reach, by_session = raw.get('reach'), raw.get('session_reach', {})
    if not _roles_list(reach):
        msg = (
            f'{source}: [hpc] reach must list the roles this machine may use (["research"], or [] for none) -- '
            f'{ACCESS_RULE}: undeclared, it reaches nothing'
        )
        raise ValueError(msg)
    if not isinstance(by_session, dict) or not all(_roles_list(roles) for roles in by_session.values()):
        msg = f'{source}: [hpc] session_reach maps a session role to the account roles it adds, e.g. {{ x = ["y"] }}'
        raise ValueError(msg)
    if not reach:
        return frozenset()
    held = _session_roles(raw, source) & set(by_session)
    return frozenset(reach).union(*(by_session[role] for role in held))


def _hint(raw: Mapping[str, Any], role: str) -> str:
    """How a session comes to reach *role*, when a session role adds it."""
    adders = sorted(name for name, roles in raw.get('session_reach', {}).items() if role in roles)
    if not adders:
        return ''
    # The door is the declared verifier's own: it says which credential grants the role and how to get one.
    module = str(raw.get('session_verifier', '')).partition(':')[0]
    door = f'; ask its verifier: python -m {module} status' if module else ''
    return f' (a session reaches it by holding the {" or ".join(adders)} session role{door})'


def _table(table: dict[str, Any] | None) -> tuple[str, dict[str, Any]]:
    return f'{config_path()} [hpc]', section('hpc') if table is None else table


def declared_grants(table: dict[str, Any] | None = None) -> tuple[tuple[Grant, ...], frozenset[str]]:
    """EVERY grant the ``[hpc]`` table declares, reached or not, and the machine's reach; a defect refused."""
    source, raw = _table(table)
    if not raw:
        msg = f'{source}: no [hpc] table -- write one (see lab_commons.hpc.grants) to give this machine a grant'
        raise ValueError(msg)
    for key, remedy in _RETIRED_KEYS.items():
        if key in raw:
            msg = f'{source}: [hpc] {key} is retired: {remedy}'
            raise ValueError(msg)
    _refuse_keys(raw, _HPC_KEYS, '[hpc]', source)
    roles = raw.get('roles', {})
    if not isinstance(roles, dict) or not all(isinstance(row, dict) for row in roles.values()):
        msg = f'{source}: [hpc.roles] holds one [hpc.roles.<name>] table per role'
        raise ValueError(msg)
    clusters = _clusters(raw.get('clusters', {}), source)
    family_requests = _cores(raw.get('request_cores'), '[hpc] request_cores', source)
    grants = tuple(_grant(g, clusters, source, family_requests) for g in raw.get('grant', []))
    if not grants:
        msg = f'{source}: no [[hpc.grant]] -- this machine reaches no account'
        raise ValueError(msg)
    seen: set[tuple[str, str]] = set()
    for grant in grants:
        if grant.account in seen:
            msg = f'{source}: account {grant.account!r} is granted twice; one grant per account'
            raise ValueError(msg)
        seen.add(grant.account)
    return grants, _reach(raw, source)


def load_grants(table: dict[str, Any] | None = None) -> Machine:
    """The machine's REACHED grants, read from the ``[hpc]`` table (default: this machine's).

    Raises:
        AccessRefused: the reach holds none of the declared grants.
        ValueError: no table; a retired or unknown key; a grant naming an undeclared cluster or Slurm account, or
            no role; a duplicate account; an undeclared reach.

    """
    source, raw = _table(table)
    grants, reach = declared_grants(raw)
    reached = tuple(grant for grant in grants if grant.role in reach)
    if not reached:
        msg = f'{source}: [hpc] reach {sorted(reach)} holds none of the declared accounts -- {ACCESS_RULE}'
        raise AccessRefused(msg)
    measured = recorded()  # the account ceilings the standing probe measured (user ruling 2026-12-10)
    return Machine(
        session=_session(source),
        grants=tuple(measured_ceiling(grant, measured) for grant in reached),
        paging=_paging(raw.get('paging'), source),
        roles=raw.get('roles', {}),
        refused=tuple(grant for grant in grants if grant.role not in reach),
        reach=reach,
        hints={grant.role: _hint(raw, grant.role) for grant in grants if grant.role not in reach},
    )


def check_target(target: str, table: dict[str, Any] | None = None) -> None:
    """Refuse an ``ssh`` *target* (``user@host``) that is a DECLARED account this machine does not reach.

    A door taking ``--at`` reaches its target directly; this keeps it inside the rule. A target no declaration
    names, or a machine with no ``[hpc]`` table (the account's own login node), is not this rule's to judge.
    """
    source, raw = _table(table)
    if not raw:
        return
    grants, reach = declared_grants(raw)
    for grant in grants:
        if target in grant.targets and grant.role not in reach:
            msg = f'{source}: {_refusal(grant, reach)}{_hint(raw, grant.role)}'
            raise AccessRefused(msg)
