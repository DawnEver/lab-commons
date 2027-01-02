"""THE PREP JOB: a run's fetch, env build, native build, needs probe and collection run as ONE Slurm job.

User ruling 2026-11-27 (collaboration architecture v2): nothing of a run is built or collected on the LOGIN node.
:func:`lab_commons.hpc.run.submit_run` only ships text there (the item runner, the collector, the pack of an
unpushed commit, this script) and ``sbatch``-es :func:`prep_script`; the compute node fetches the commit
(Ada compute nodes have outbound HTTPS, measured 2026-11-27, job 8516573), probes the declared needs, builds the
env and the native build (each keyed by its inputs, built once under a ``flock`` and stamped
``.lab-ci-installed``: :func:`lab_commons.hpc.shell.keyed_build`), and collects -- once for the run, once per
declared resource marker. Every step's output is a file in :func:`prep_dir`; :func:`read_prep` reads them back
in one call.

THE ARRAY IS DEFERRED TO THE NEXT ADVANCE, never planned blind: a round's items are the COLLECTED ids, packed by
their files' measured walls and peaks, less the ids another part owns (``handed``) and the ids carried from an
earlier run of the same env -- none of which exists before collection. A conservative estimate submitted with
``--dependency=afterok`` would need an items manifest the login node cannot write without collecting. So the
first :func:`lab_commons.hpc.gather.gather_run` after the prep job left Slurm plans and submits round 0.

The dev-lab tick reads the account's build state through :func:`env_ready` and :func:`prep_needed`.

A JOB'S ARTIFACT is built the same way, as one job its caller waits for (:func:`in_job`).

AN ENVIRONMENT PREP JOB (:func:`submit_env_prep`) is the same door for a served repo's own environment: the cron
tick, ON the login node, ``sbatch``-es a shell line as one job of the account's grant keyed by the environment key,
and never queues a second one for a key in flight.

WHAT A PREP JOB ASKS is DECLARED, never the per-test cost: the repo's ``[tool.lab_commons.hpc] prep`` (memory,
CPUs, wall as quantities; :class:`lab_commons.hpc.builds.PrepAsk` holds the family defaults). An ask no grant's
ceiling can ever hold is refused by name before anything is ``sbatch``-ed (:class:`PrepUnsatisfiable`).
"""

from __future__ import annotations

import getpass
import re
import shlex
import time
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Final

from lab_commons.hpc.builds import Builds, PrepAsk, prep_ask
from lab_commons.hpc.cluster import Runner, local_runner, probe
from lab_commons.hpc.config import Cost, Policy
from lab_commons.hpc.grants import Grant, Machine, load_grants
from lab_commons.hpc.layout import BIN, ENVS, JOBS, NATIVE, PACKS, REQUIRE_ROOT, RUNS
from lab_commons.hpc.plan import Plan, allocate
from lab_commons.hpc.shell import (
    COLLECT_MODULE,
    ENTRY_MODULE,
    ITEM_MODULE,
    RunSpec,
    build_script,
    collect_command,
    fetch_script,
    needs_script,
    pack,
)
from lab_commons.hpc.slurm import Snapshot
from lab_commons.hpc.sshgate import poll_after

__all__ = [
    'INSTALLED',
    'STEPS',
    'JobUnfinished',
    'PrepUnsatisfiable',
    'env_prep_dir',
    'env_prep_name',
    'env_ready',
    'in_job',
    'native_ready',
    'own_grants',
    'prep_cost',
    'prep_dir',
    'prep_needed',
    'prep_script',
    'read_prep',
    'refuse_unsatisfiable',
    'submit_env_prep',
    'submit_line',
    'submit_prep',
]

#: The stamp a finished keyed build leaves in its directory (:func:`lab_commons.hpc.shell.keyed_build`).
INSTALLED: Final = '.lab-ci-installed'

#: The prep's steps, in order: each one's output is ``<prep_dir>/<step>.txt``; ``also-<i>``, then ``awaiting-<i>``,
#: follow ``collected``.
STEPS: Final = ('needs', 'fetch', 'built', 'collected')

#: Whose ``.prep`` record names the account's last prep that had an env to build, whatever its key.
ENV_BUILDS: Final = f'{ENVS}/any'

#: The heredoc delimiter that carries each step's script verbatim (quoted: nothing in it is expanded twice).
_STEP: Final = 'LAB_CI_PREP_STEP'

#: Marks each file's start in :func:`read_prep`'s one read.
_FILE: Final = '@@@ prep-file'


class PrepUnsatisfiable(ValueError):
    """A declared prep ask no grant's ceiling can ever hold: a declaration to correct, never a wait."""


class JobUnfinished(RuntimeError):
    """A job :func:`in_job` waited for did not finish by itself, or not yet."""


#: The shortest pause between two questions about a waited-for job (:func:`~lab_commons.hpc.sshgate.poll_after`).
POLL_S: Final = 60.0

#: Seconds a waited-for job may stand in the queue before its caller is told and let go; the job keeps its place.
QUEUE_S: Final = 3600.0

#: ``time.sleep``, named so a test drives the wait without waiting.
_sleep = time.sleep


#: How far past its declared memory a build killed for memory is resubmitted: 24 GiB asks 48, then 96.
OOM_PREP_GROWTH: Final = 4.0


def prep_cost(ask: PrepAsk) -> Cost:
    """The one-task :class:`~lab_commons.hpc.config.Cost` of a prep job asking *ask*."""
    return Cost(cpus=ask.cpus, mem_gb=ask.mem_gb, seconds=ask.seconds)


def refuse_unsatisfiable(ask: PrepAsk, snapshots: list[tuple[Grant, Snapshot]]) -> None:
    """Refuse *ask* by name when no grant's CEILING (memory, CPUs; ``None`` is none) could ever hold it.

    Only the ceiling is read: a grant busy NOW holds the job later, so headroom is :func:`allocate`'s to judge.
    """
    held = [
        g
        for g, s in snapshots
        if (s.quota.mem_mb is None or s.quota.mem_mb >= ask.mem_gb * 1024)
        and (s.quota.cpus is None or s.quota.cpus >= ask.cpus)
    ]
    if held or not snapshots:
        return
    ceilings = '; '.join(
        f'{g.name}: mem {"none" if s.quota.mem_mb is None else f"{s.quota.mem_mb / 1024:g} GiB"}, '
        f'cpus {"none" if s.quota.cpus is None else f"{s.quota.cpus:g}"}'
        for g, s in snapshots
    )
    msg = (
        f'[tool.lab_commons.hpc] prep = {{ mem = "{ask.mem_gb:g} GiB", cpus = {ask.cpus} }} fits no grant ceiling '
        f'({ceilings}): declare a prep the grant can hold, or a grant that holds it'
    )
    raise PrepUnsatisfiable(msg)


def prep_dir(sha: str, part: str) -> str:
    """Where the prep of *sha*'s run of *part* keeps its script, log and step outputs."""
    return f'{RUNS}/{sha}/{part}/prep'


def _head(plan: Plan, name: str, output: str, *more: str) -> list[str]:
    """The first lines of a one-task job *name* on *plan*: its directives, *more* of them, and the grant's setup."""
    directives = [
        f'--job-name={name}',
        f'--partition={",".join(plan.partitions)}',
        f'--account={plan.account}' if plan.account else '',
        f'--qos={plan.qos}' if plan.qos else '',
        f'--exclude={",".join(plan.exclude_nodes)}' if plan.exclude_nodes else '',
        '--nodes=1',
        '--ntasks=1',
        f'--cpus-per-task={plan.cpus}',
        plan.mem_asked,
        f'--time={plan.minutes}',
        f'--output={output}',
        *more,
    ]
    kept = [] if plan.mem_asked else [f'#MEM {plan.mem_mb}M']  # what a killed job had, for :func:`_asked_gb`
    rooted = [plan.rooted] if plan.rooted else []
    return ['#!/bin/bash', *(f'#SBATCH {d}' for d in directives if d), *kept, 'set -u', *rooted, *plan.setup]


def _step(name: str, script: str) -> list[str]:
    """Write *script* verbatim beside its output, then run it with no stdin (nothing in it can eat the next line)."""
    return [
        f'cat > "$P/{name}.sh" <<\'{_STEP}\'',
        script,
        _STEP,
        f'bash "$P/{name}.sh" > "$P/{name}.txt" 2>&1 < /dev/null',
    ]


def prep_script(spec: RunSpec, plan: Plan, *, name: str) -> str:
    """The ``sbatch`` script of *spec*'s prep, on *plan*'s partition, account and QOS, under the run's job *name*.

    A step that fails stops the job (exit 1) with its output kept; :func:`read_prep` and the gather name it.
    """
    where = prep_dir(spec.sha, spec.part)
    lines = [*_head(plan, name, 'prep.log'), REQUIRE_ROOT]
    lines += [f'P={where}', 'mkdir -p "$P"', 'rm -f "$P"/*.txt']
    lines += [*_step('needs', needs_script(spec)), 'grep -q "^@@@ missing " "$P/needs.txt" && exit 1']
    lines += [*_step('fetch', fetch_script(spec)), '[ "$(tail -n 1 "$P/fetch.txt")" = have ] || exit 1']
    lines += [*_step('built', build_script(spec)), 'grep -q "^@@@ build-failed" "$P/built.txt" && exit 1']
    lines += _step('collected', collect_command(spec))
    for index, marker in enumerate(() if spec.entry else spec.vocabulary.resources):
        lines += _step(f'also-{index}', collect_command(spec, also=marker))
    for index, (marker, _seconds) in enumerate(() if spec.entry else spec.awaiting):
        lines += _step(f'awaiting-{index}', collect_command(spec, also=marker))
    lines += ['echo ok > "$P/done.txt"']
    return '\n'.join(lines) + '\n'


def submit_line(spec: RunSpec) -> str:
    """The login shell line that ``sbatch``-es *spec*'s prep BEHIND the live jobs whose builds it would meet.

    ONE KEY IS BUILT BY ONE JOB AT A TIME: the build's own ``flock`` lives on the shared root and does not stop
    another node (measured on Ada 2026-12-22: ``look locks``; two preps of one commit compiled one cargo target at
    once, and the first lost an output the second was replacing). Each unbuilt key records its last prep's job id
    beside it (``<root>/envs/<key>.prep``, ``<root>/native/<key>.prep``); a new prep depends ``afterany`` on the ones
    still queued, then finds the key built, or builds it when that one failed. ANY TWO ENV BUILDS OF ONE ACCOUNT WAIT
    FOR EACH OTHER TOO (:data:`ENV_BUILDS`): uv compiles a git dependency inside the ONE cache's checkout, so two env
    keys on two nodes replaced each other's outputs there (measured 2026-12-22, a dependency's extension module).
    Submits are serial on the login host (:func:`lab_commons.hpc.run.admission`), so a record is never read half-way.
    A job's ARTIFACT builds the same native in the same cache, so it records and waits alike (:func:`in_job`): two of
    them compiled one cargo target on two nodes and one lost an rlib the other replaced (Ada, 2027-01-02).
    """
    builds = spec.builds
    keys = [f'{ENVS}/{shlex.quote(builds.env_key)}'] if builds.env_key else []
    keys += [f'{NATIVE}/{shlex.quote(builds.native_key)}'] if builds.native_key else []
    # every env build of the account ends in the shared uv cache: its record is met only while this env is unbuilt
    shared = f'[ -f {keys[0]}/{INSTALLED} ] || S={ENV_BUILDS}; ' if builds.env_key else ''
    return _behind(prep_dir(spec.sha, spec.part), 'prep.sbatch', keys, shared)


def _behind(where: str, batch: str, keys: Sequence[str], shared: str) -> str:
    """The line ``sbatch``-ing *batch* in *where* behind the last job recorded for each unbuilt one of *keys*.

    *shared* is shell text setting ``$S``, one more record to meet, or nothing. The new job is recorded for each.
    """
    unbuilt = f'for K in {" ".join(keys)} $S; do [ -f "$K/{INSTALLED}" ] && continue;'
    return (
        f'( cd {where} || exit 1; A=; S=; {shared}'
        f'{unbuilt} J=$(cat "$K.prep" 2>/dev/null); [ -n "$J" ] || continue; '
        '[ -n "$(squeue -h -o %i -j "$J" 2>/dev/null)" ] || continue; '
        'case "$A:" in *":$J:"*) ;; *) A="$A:$J" ;; esac; done; '
        'J=$(sbatch --parsable ${A:+--dependency=afterany$A} ' + f'{batch}) || exit 1; J=${{J%%;*}}; '
        f'{unbuilt} mkdir -p "${{K%/*}}"; echo "$J" > "$K.prep"; done; echo "$J" )'
    )


def submit_prep(spec: RunSpec, run: Runner, plan: Plan, *, name: str) -> str:
    """Ship the prep's inputs to the login node as TEXT, ``sbatch`` :func:`prep_script`; the prep's job id.

    The login node runs only ``cat`` (the item runner, the collector, a pack, the script) and ``sbatch``:
    no ``uv``, no ``pytest``, no ``cargo``, no ``git``.
    """
    here = Path(__file__).parent
    where = prep_dir(spec.sha, spec.part)
    run(
        f'{REQUIRE_ROOT} && mkdir -p {BIN} {PACKS} {where} && cat > {BIN}/{ITEM_MODULE}.py',
        _source(here, 'pytest_item'),
    )
    run(f'cat > {BIN}/{COLLECT_MODULE}.py', _source(here, 'collect'))
    run(f'cat > {BIN}/{ENTRY_MODULE}.py', _source(here, 'entry_item'))
    if spec.pack_from is not None:  # indexed by the prep's fetch only when origin lacks the commit
        run(f'base64 -d > {PACKS}/{spec.sha}.pack', pack(spec.pack_from, spec.sha))
    run(f'cat > {where}/prep.sbatch', prep_script(spec, plan, name=name))
    out = run(submit_line(spec), None)
    job_id = out.strip().split(';')[0]
    if not job_id.isdigit():
        msg = f'sbatch did not return a job id for the prep: {out!r}'
        raise RuntimeError(msg)
    return job_id


def _source(here: Path, module: str) -> str:
    return (here / f'{module}.py').read_text(encoding='utf-8')


def read_prep(run: Runner, sha: str, part: str) -> dict[str, str]:
    """Every step output of the prep, ``{step: text}``, in ONE read; a step that never ran is absent."""
    where = prep_dir(sha, part)
    said = run(
        f'for f in {where}/*.txt; do [ -f "$f" ] || continue; '
        f'echo "{_FILE} $(basename "$f" .txt)"; cat "$f"; done; true',
        None,
    )
    files: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in said.splitlines():
        if line.startswith(f'{_FILE} '):
            current = files.setdefault(line[len(_FILE) + 1 :].strip(), [])
        elif current is not None:
            current.append(line)
    return {step: '\n'.join(lines) + '\n' for step, lines in files.items()}


def _installed(run: Runner, directory: str) -> bool:
    return run(f'[ -f {directory}/{INSTALLED} ] && echo yes || true', None).strip() == 'yes'


def env_ready(run: Runner, env_key: str) -> bool:
    """Whether the env of *env_key* (the hash over its inputs, the lock among them) is built and stamped."""
    return _installed(run, f'{ENVS}/{shlex.quote(env_key)}')


def native_ready(run: Runner, native_key: str) -> bool:
    """Whether a commit of *native_key* compiles nothing: it has no native (``''``), or its build is stamped."""
    return not native_key or _installed(run, f'{NATIVE}/{shlex.quote(native_key)}')


def prep_needed(run: Runner, builds: Builds) -> bool:
    """Whether a prep for *builds* must BUILD: its env or its native build is not stamped on this account.

    A run's prep job is always submitted (its commit must be fetched and collected); this says whether that
    job is the cheap one, so a tick can order a build-bound run behind the ones whose env is ready.
    """
    if not env_ready(run, builds.env_key):
        return True
    return not native_ready(run, builds.native_key)


#: Slurm states of a job still in flight (``squeue`` answers for it; ``sacct`` may lag behind).
_LIVE: Final = frozenset({'PENDING', 'RUNNING', 'REQUEUED', 'RESIZING', 'SUSPENDED', 'CONFIGURING', 'COMPLETING'})

#: The lines of a failed job's log its one-line report quotes.
_TAIL: Final = 5

#: The log lines read to find a compiler error (rustc prints it far above uv's 'Caused by' chain).
_SCAN: Final = 400

#: A rustc error line (``error[E0425]: ...`` / ``error: ...``), the first *_ERRORS* of which the report quotes.
_COMPILER_ERROR: Final = re.compile(r'error(\[E\d{4}\])?: ')
_ERRORS: Final = 2

#: uv frames a build backend's stderr with ``|`` (and indents it): the frame is dropped before a line is read.
_UV_FRAME: Final = re.compile(r'^[|\s]+')

#: A linker failure line, quoted when no rustc error is there.
_LINKER: Final = re.compile(r'\b(ld|collect2|linker)\b.*error|undefined reference|linking with .* failed')

#: The longest quoted line, and the longest report: never a whole command line.
_LINE: Final = 200
_SAID: Final = 500


def own_grants(machine: Machine, user: str | None = None) -> list[Grant]:
    """*machine*'s grants of *user* (default: this login's user), the only ones whose Slurm account it may ask."""
    me = user or getpass.getuser()
    grants = [g for g in machine.grants if g.user == me]
    if not grants:
        msg = f'no reached [[hpc.grant]] declares this login user {me!r}: its job has no Slurm account to ask'
        raise LookupError(msg)
    return grants


def _planned(run: Runner, ask: PrepAsk, grants: list[Grant]) -> Plan:
    """Where a one-task job asking *ask* goes among *grants*, all read through *run*."""
    snapshots = [(g, probe(run, g.slurm_account, exclude=g.exclude_nodes)) for g in grants]
    refuse_unsatisfiable(ask, snapshots)
    _, plan = allocate(
        1,
        prep_cost(ask),
        snapshots,
        session=None,
        policy=Policy(shard_minutes_max=ask.seconds / 60),
        seconds=[ask.seconds],
        rerun_safe=True,
    )
    return plan


def in_job(
    script: str,
    run: Runner,
    grant: Grant,
    *,
    name: str,
    ask: PrepAsk,
    native_key: str | None = None,
    queue_s: float = QUEUE_S,
) -> str:
    """Run the shell *script* as the ONE Slurm job *name* of *grant* and wait for it; what it printed.

    For a caller that needs the result before it goes on, from a workstation or a login node: a build never runs on
    the login node, which only takes the script and answers a short question every :data:`POLL_S` seconds. A job of
    that name still queued or running is JOINED, never doubled, so a caller cut off asks again and loses nothing.

    A job KILLED FOR MEMORY is submitted again with twice what it asked, up to :data:`OOM_PREP_GROWTH` times *ask* and
    never past *grant*'s ceiling, as an environment job is (:func:`submit_env_prep`): a job's artifact was killed at
    64 GiB and every ask of it failed the same way until a person raised the declaration (2026-12-30).

    A script that BUILDS an env names its *native_key* (``''``: it has no native): its job then waits for the jobs
    building that native or any env of the account, and the next one waits for it (:func:`submit_line`).

    Raises:
        PrepUnsatisfiable: no ceiling of *grant* holds *ask*.
        JobUnfinished: it still waits after *queue_s*, or it ended in another way than by itself; its log is named.

    """
    where = f'{JOBS}/{name}'
    queued = run(f'squeue -h --me -n {shlex.quote(name)} -o %i', None).split()
    job_id = queued[0] if queued else _submitted(script, run, _planned(run, ask, [grant]), name, native_key)
    while True:
        state = _ended(run, job_id, f'Slurm job {job_id} ({name}) of {grant.name}', queue_s)
        said = run(f'cat {where}/job.log 2>/dev/null || true', None)
        if state == 'COMPLETED':
            return said
        cause = ' / '.join(_cause([line.strip() for line in said.splitlines() if line.strip()])) or '(empty log)'
        killed_gb = _asked_gb(run, f'{where}/job.sbatch') if state == 'OUT_OF_MEMORY' else 0.0
        msg = (
            f'Slurm job {job_id} ({name}) of {grant.name} ended {state}'
            f'{f" at {killed_gb:g} GiB" if killed_gb else ""}; its log $LAB_ROOT/jobs/{name}/job.log: {cause}'
        )
        if not 0.0 < killed_gb * 2 <= ask.mem_gb * OOM_PREP_GROWTH:
            raise JobUnfinished(msg)
        try:
            plan = _planned(run, replace(ask, mem_gb=killed_gb * 2), [grant])
        except PrepUnsatisfiable as ceiling:
            msg = f'{msg} -- and twice that memory: {ceiling}'
            raise JobUnfinished(msg) from ceiling
        job_id = _submitted(script, run, plan, name, native_key)


def _submitted(script: str, run: Runner, plan: Plan, name: str, native_key: str | None) -> str:
    """The id of the job *name* running the shell *script* on *plan*, just submitted from its own directory.

    The submitting line asks the queue for *name* once more: two callers that both found none seconds ago each
    submitted one (two artifacts of one commit, 2027-01-02). A job that is ending is none to join.
    """
    where = f'{JOBS}/{name}'
    lines = [*_head(plan, name, 'job.log'), 'bash job.sh < /dev/null']
    run(f'{REQUIRE_ROOT} && mkdir -p {where} && cat > {where}/job.sh', script + '\n')
    run(f'cat > {where}/job.sbatch', '\n'.join(lines) + '\n')
    run(f'rm -f {where}/job.log', None)
    keys = [f'{NATIVE}/{shlex.quote(native_key)}'] if native_key else []
    line = _behind(where, 'job.sbatch', keys, '' if native_key is None else f'S={ENV_BUILDS}; ')
    there = f'squeue -h --me -n {shlex.quote(name)} -t PENDING,RUNNING -o %i'
    out = run(
        f'( flock 9; J=$({there} | head -n 1); [ -z "$J" ] || {{ echo "$J"; exit 0; }}; {line} ) 9> {where}.lock', None
    )
    job_id = out.strip().split(';')[0]
    if not job_id.isdigit():
        msg = f'sbatch did not return a job id for {name}: {out!r}'
        raise RuntimeError(msg)
    return job_id


def _ended(run: Runner, job_id: str, called: str, queue_s: float) -> str:
    """The Slurm state *job_id* ended in, waited for; :class:`JobUnfinished` once it stood *queue_s* in the queue."""
    waited, began = 0.0, time.monotonic()
    while (state := _state(run, job_id)) in _LIVE:
        if state == 'PENDING' and waited >= queue_s:
            msg = (
                f'{called} still waits for a node after {waited / 60:.0f} min; it keeps its place: ask again and the '
                'same job is joined'
            )
            raise JobUnfinished(msg)
        pause = poll_after(time.monotonic() - began, POLL_S)
        _sleep(pause)
        waited = waited + pause if state == 'PENDING' else 0.0
    return state


def _state(run: Runner, job_id: str) -> str:
    """*job_id*'s Slurm state in one word; one that neither the queue nor the accounting names yet is PENDING."""
    said = run(f'squeue -h -j {job_id} -o %T 2>/dev/null || true; sacct -n -X -P -j {job_id} -o State', None).split()
    return said[0] if said else 'PENDING'


def env_prep_name(key: str) -> str:
    """The Slurm job name of the environment prep of *key*: ``envprep-<key12>``."""
    return f'envprep-{key[:12]}'


def env_prep_dir(root: str, key: str) -> str:
    """Where the environment prep of *key* keeps its script, its job id and its log, under the account *root*."""
    return f'{root}/jobs/envprep/{key[:12]}'


def env_prep_script(checkout: Path, root: str, plan: Plan, *, name: str, script: str) -> str:
    """The ``sbatch`` script running the shell line *script* in *checkout* on *plan*; it exits as *script* does."""
    where = env_prep_dir(root, name.removeprefix('envprep-'))
    lines = _head(plan, name, f'{where}/prep.log', f'--chdir={checkout.as_posix()}')
    lines += [f'export LAB_ROOT={shlex.quote(root)}', script]
    return '\n'.join(lines) + '\n'


def submit_env_prep(
    checkout: Path,
    key: str,
    *,
    python: str,
    root: str,
    script: str,
    kit: str,
    retry: bool = False,
    machine: Machine | None = None,
    user: str | None = None,
    run: Runner = local_runner,
) -> str:
    """Submit *script* (a POSIX shell line) as ONE Slurm job keyed by *key*; one line saying what it did.

    Runs ON the account's login node (the cron tick) through *run*, its own shell: only ``squeue``, ``sacct``,
    ``cat``, ``tail``, ``mkdir`` and ``sbatch`` reach it. The job is the prep job's shape -- one task of the
    grant :func:`~lab_commons.hpc.plan.allocate` picks among *machine*'s (default: this login's ``[hpc]``), asking
    what *checkout*'s ``[tool.lab_commons.hpc] prep`` declares (:class:`PrepUnsatisfiable` when no grant can) --
    named :func:`env_prep_name`, its log in :func:`env_prep_dir` under *root*.

    - a job of that name queued or running: ``job <id> already queued for <key>``, nothing submitted;
    - the last job of *key* ended non-zero (``sacct``) and its log is there, under the same *kit*:
      ``job <id> failed: <log>: <tail>``, nothing submitted -- a failure is reported, never retried blind;
    - such a failure recorded under ANOTHER kit (*kit* names what builds the env -- the caller's kit commit, written
      beside the job id at submit; none recorded counts as another) is stale, the kit that failed is not the one
      asking: ``job <id> failed under kit <old>, not <kit>: submitted job <new>``, once (the new job records *kit*);
    - such a failure that Slurm calls OUT_OF_MEMORY is resubmitted with twice the memory it was killed at, up to
      :data:`OOM_PREP_GROWTH` times the declared ask: ``job <id> killed for memory at 24 GiB: submitted job <new>``
      (Ada 2026-12-24: eight compilers peaked together, and two accounts served nothing until a person looked);
    - *retry* (the caller's explicit door) resubmits over a failure: ``job <id> failed; retry asked: submitted ...``;
    - else ``submitted job <id>``. Removing the log, or a new key, also re-arms it.

    Only *user*'s own grants (default: this login's user) are candidates: a role's machine file reaches every grant
    of the role, and ``sbatch`` refuses another user's Slurm account (Ada 2026-12-02: one research login asked another's
    ``uon-costed``, "Invalid account or account/partition combination specified").

    *python* is the account's interpreter as the deploy declares it; *script* already names the one it runs.
    A job's failure never raises; a broken invocation (an empty key or script, no grant, ``sbatch`` answering
    no id) does.
    """
    del python  # the contract carries it; the job runs *script* as given
    if not key.strip() or not script.strip():
        msg = f'submit_env_prep needs a key and a script, got key={key!r} script={script!r}'
        raise ValueError(msg)
    name, where = env_prep_name(key), env_prep_dir(root, key)
    queued = run(f'squeue -h --me -n {shlex.quote(name)} -o %i', None).split()
    if queued:
        return f'job {queued[0]} already queued for {key}'
    if not kit.strip():
        msg = f'submit_env_prep needs the kit that builds {key}, got kit={kit!r}'
        raise ValueError(msg)
    why, ask = '', prep_ask(run(f'cat {shlex.quote(checkout.as_posix())}/pyproject.toml 2>/dev/null || true', None))
    last = run(f'cat {shlex.quote(where)}/job 2>/dev/null || true', None).strip()
    if last.isdigit() and (failed := _failed(run, last, where)) is not None:
        under = run(f'cat {shlex.quote(where)}/kit 2>/dev/null || true', None).strip()
        killed_gb = _asked_gb(run, f'{shlex.quote(where)}/prep.sbatch') if failed.startswith('OUT_OF_MEMORY') else 0.0
        if 0.0 < killed_gb * 2 <= ask.mem_gb * OOM_PREP_GROWTH:
            ask = replace(ask, mem_gb=max(ask.mem_gb, killed_gb * 2))
            why = f'job {last} killed for memory at {killed_gb:g} GiB: '
        elif retry:
            why = f'job {last} failed; retry asked: '
        elif under != kit:
            why = f'job {last} failed under kit {under or "(unrecorded)"}, not {kit}: '
        else:
            return f'job {last} failed: {where}/prep.log: {failed}'
    plan = _planned(run, ask, own_grants(machine or load_grants(), user))
    run(
        f'mkdir -p {shlex.quote(where)} && cat > {shlex.quote(where)}/prep.sbatch',
        env_prep_script(checkout, root, plan, name=name, script=script),
    )
    out = run(f'cd {shlex.quote(where)} && sbatch --parsable prep.sbatch', None)
    job_id = out.strip().split(';')[0]
    if not job_id.isdigit():
        msg = f'sbatch did not return a job id for the environment prep of {key}: {out!r}'
        raise RuntimeError(msg)
    run(f'cat > {shlex.quote(where)}/job', f'{job_id}\n')
    run(f'cat > {shlex.quote(where)}/kit', f'{kit}\n')
    return f'{why}submitted job {job_id}'


def _asked_gb(run: Runner, sbatch: str) -> float:
    """The memory in GiB a job asked, off its script *sbatch* (a path as the shell reads it); 0: it names none."""
    asked = re.search(r'^#(?:SBATCH --mem=|MEM )(\d+)M$', run(f'cat {sbatch} 2>/dev/null || true', None), re.MULTILINE)
    return int(asked[1]) / 1024 if asked else 0.0


def _failed(run: Runner, job_id: str, where: str) -> str | None:
    """The log tail of *job_id* when it ended non-zero and its log is there, else ``None`` (resubmittable)."""
    states = run(f'sacct -n -X -P -j {job_id} -o State', None).split()
    if not states or states[0] == 'COMPLETED' or states[0] in _LIVE:
        return None
    log = f'{shlex.quote(where)}/prep.log'
    tail = run(f'[ -f {log} ] && tail -n {_SCAN} {log} && echo @@@ log || true', None)
    if not tail.rstrip().endswith('@@@ log'):
        return None
    lines = [line.strip() for line in tail.rstrip().removesuffix('@@@ log').splitlines() if line.strip()]
    said = ' / '.join(_cause(lines)) or '(empty log)'
    return f'{states[0]}: ' + (said if len(said) <= _SAID else said[: _SAID - 3] + '...')


def _cause(lines: list[str]) -> list[str]:
    """The lines naming why: the compiler's first errors with their ``-->`` location, else the log's last lines.

    A uv native build prints rustc's errors ABOVE its 'Caused by' chain, whose last link is the whole cargo
    command line; the tail alone quotes the command and never the error. uv's ``|`` frame around the backend's
    stderr is dropped first (Ada 2026-11-29: it hid every error line). Each quoted line is clipped.
    """
    lines = [_UV_FRAME.sub('', line) for line in lines]
    picked: list[str] = []
    for at, line in enumerate(lines):
        if _COMPILER_ERROR.match(line) and not line.startswith('error: could not compile'):
            picked.append(line)
            if at + 1 < len(lines) and lines[at + 1].startswith('-->'):
                picked.append(lines[at + 1])
        if len(picked) >= _ERRORS * 2:
            break
    if not picked:
        picked = [line for line in lines if _LINKER.search(line)][:_ERRORS]
    return [line if len(line) <= _LINE else line[: _LINE - 3] + '...' for line in picked or lines[-_TAIL:]]
