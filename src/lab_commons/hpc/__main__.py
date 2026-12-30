"""``python -m lab_commons.hpc <verb>`` -- plan, submit, status, gather, retry, cancel, run {submit|gather|build}.

``fetch -c <job> --item N --path <glob>`` copies files an item WROTE to its ``out`` directory
(:mod:`lab_commons.hpc.fetch`): what ``gather`` cannot return never costs a re-run.

WHERE comes from this machine's grants (:mod:`lab_commons.hpc.grants`, the ``[hpc]`` table of
:mod:`lab_commons.config`); WHAT from the job file ``-c`` (:mod:`lab_commons.hpc.config`). The last
submission of a job file is recorded next to it as ``<job>.submission.json`` -- one placement per grant
the batch spans (:mod:`lab_commons.hpc.jobs`: its ssh targets, items, run directory, job ids, shards), so
``status``/``gather``/``retry`` need nothing more -- through whichever of those login hosts answers.
``submit -c <job> [--sha <sha>] [--only 3,7]`` runs the job file at another commit (its ``repo_url`` stays) and
only the chosen item indices; an item string holding ``{run_dir}`` is bound to the submission's own run directory
(``<root>/jobs/<sha>/<name>-<stamp>-<n>``), so a re-submission never writes over an earlier one. ``status -c a -c b``
reads several jobs with ONE ``sacct`` per grant; ``--watch`` polls until any line changes, prints the change and
exits 0 -- at once when every shard is already settled, and exit :data:`PENDING` after ``--watch-minutes``.
``gather -c <job> -o <out> --wait`` polls as ``status`` does from every ``[policy] poll`` on, ever rarer, prints each
change once (``pending: <why>`` while no login host answers), and gathers once no shard is queued or running.
``cancel -c a [-c b] [--pending-only]`` scancels each job's queued or running shards (only the queued ones with
``--pending-only``: started ones keep running) through the login host ``status`` reads by, and records them in
the submission record, so ``status`` and ``gather --wait`` count them CANCELLED rather than waiting on them.

``run submit --scope full|incremental`` tests one commit on the cluster (:mod:`lab_commons.hpc.run`) and
returns once the first round is queued; ``incremental`` names its re-run ids with ``--only``, ``full``
takes none. ``run build --sha <sha> --repo-url <url> [--artifact tarball]`` builds that commit's ONE
artifact file (:mod:`lab_commons.hpc.artifact`) and prints the ``[job]`` lines that run ANY entry over a job
file's items from it (``submit -c``); it collects, submits and records nothing. ``run gather --sha <sha> -o <dir>`` is
one short call -- where the run is and exit :data:`PENDING`, or the record written to
``<dir>/run-<sha>-<part>-<req>.json.gz`` (exit 1 if any id is red, lost or missing); ``--wait``
blocks until the record. All three RUN ON THE CLUSTER LOGIN NODE with its own shell
(:func:`lab_commons.hpc.cluster.submitter`; ``forge serve`` drives them there) and are refused
on a box without ``sbatch`` -- no workstation submits over ssh. WHERE A RUN IS, AND WHAT THE CLUSTER CAN
TAKE, IS READ FROM THE FORGE: ``python -m dev_lab.dev.forge queue`` shows each run's progress on its
claim and each serving host's card (supply, partitions, quota), so no verb reaches the cluster to ask.
``-c`` is optional for ``run`` and only its ``[cost]``/``[policy]`` are read. ``run submit`` plans from what
the repository's last record measured
(:mod:`lab_commons.compute.learned`); a file never measured is priced at ``[cost]``. A retired verb is
refused by name (:mod:`lab_commons.hpc.retired`). Making a login host a ``forge serve`` host
(``deploy``, its cron ``tick``) and the forge's expiring allocation record (``allocate``) are the forge's,
so they live in dev-lab (``python -m dev_lab.dev.hpcaccount``). The record itself is a runtime fact: every
planning verb here (``plan``, ``submit``, ``retry``, ``run submit``) resolves ``$LC_HPC_SESSION``'s share from
it, else derives it from Slurm (:func:`lab_commons.hpc.allocation.resolve`).

``clean --root <remote abs dir> [--dry-run] [--grant <user>] <name>...`` deletes named directories directly
under that root through the grant, refusing everything if a running job works under one
(:mod:`lab_commons.hpc.clean`).

``cancel-queue (--at <user@host>|--grant <user>) (--job <id>... | --pending-over-mem <GB>) [--dry-run]`` lists and
cancels that user's own selected Slurm jobs (:mod:`lab_commons.hpc.cancel`).

``sacct --at <user@host> --job <id>... [--fields <columns>]`` reads, read-only, what Slurm accounted for that user's
own named jobs -- MaxRSS, ReqMem, Elapsed, State by default (:mod:`lab_commons.hpc.accounting`).

``tree acquire|release|list|reap`` is the ONE door for an ad-hoc commit tree on a cluster (a lease under
``<root>/leases``, reaped once it expires), and ``home`` prints the quota, the reaps and the stray directories the
forge tick reports (:mod:`lab_commons.hpc.homedoor`). Both, and ``run submit``, pass the home quota guard.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Final

from lab_commons.compute import learned
from lab_commons.compute.durable import durable_text
from lab_commons.hpc import accounting, affinity, allocation, cancel, clean, fetch, homedoor, intent, logread
from lab_commons.hpc.artifact import FORMATS, TARBALL, ArtifactRefused, build_artifact
from lab_commons.hpc.builds import builds_at
from lab_commons.hpc.cluster import BUILD_TIMEOUT, NotOnCluster, QuotaExceeded, Unreachable, runner_for, submitter
from lab_commons.hpc.config import Config, load_config
from lab_commons.hpc.grants import Grant, Machine, load_grants
from lab_commons.hpc.jobs import (
    Ensure,
    Reach,
    built_config,
    cancel_job,
    gather_job,
    plan_job,
    retry_job,
    selected_items,
    settled,
    shard_counts,
    status_lines,
    status_view,
    submit_job,
    unsettled,
)
from lab_commons.hpc.needsets import BASE, needs_of, vocabulary_at
from lab_commons.hpc.plan import Unplaceable
from lab_commons.hpc.prep import own_grants
from lab_commons.hpc.reach import ReachRefused
from lab_commons.hpc.restrict import restricted
from lab_commons.hpc.retired import refusal
from lab_commons.hpc.run import submit_run
from lab_commons.hpc.shell import FULL, INCREMENTAL, RunSpec
from lab_commons.hpc.sshgate import poll_after
from lab_commons.hpc.tree import NotSubmitted
from lab_commons.hpc.watch import PENDING, settle
from lab_commons.log import emit

__all__ = ['main']

#: The producer contract's INCONCLUSIVE (``dev_lab.dev.producer.ProducerExit``, which hpc may not import):
#: ``run submit`` exits with it when nothing was submitted, so a failed build is never read as a red run.
_NOT_SUBMITTED = 3


def _state_path(config: Config) -> Path:
    if config.source is None:
        msg = 'a submission is recorded next to its job file; this config was not loaded from one'
        raise ValueError(msg)
    return config.source.with_suffix('.submission.json')


def _items(config: Config) -> list[Any]:
    items = json.loads(config.items_path().read_text(encoding='utf-8'))
    if not isinstance(items, list):
        msg = f'{config.items_path()} must hold a JSON list'
        raise TypeError(msg)
    return items


def _out(text: str) -> None:
    emit(text, flush=True)  # a background ``gather --wait`` writes to a file: each line lands as it is said


def _gathered_path(config: Config) -> Path:
    """Where ``gather`` writes when ``-o`` is not given: beside the job file, as its submission record is."""
    return _state_path(config).with_name(_state_path(config).name.replace('.submission.json', '.gathered.json'))


def _record(config: Config) -> dict[str, Any]:
    record = json.loads(_state_path(config).read_text(encoding='utf-8'))
    if 'placements' not in record:
        msg = (
            f'{_state_path(config)} records one grant and no placements -- written before a batch spanned '
            'every grant (lab_commons.hpc.jobs); submit again'
        )
        raise ValueError(msg)
    return record


def _save_record(config: Config, record: dict[str, Any]) -> None:
    durable_text(_state_path(config), json.dumps(record, indent=2))


def _ensure(config: Config, repo: Path) -> Ensure | None:
    """``[job] sha``: each chosen grant gets the commit's one artifact file, as ``run build`` makes it."""
    job = config.job
    if not job.sha:
        return None
    spec = RunSpec(
        sha=job.sha, repo_url=job.repo_url, pack_from=repo, builds=builds_at(repo, job.sha, python='', needs=job.needs)
    )

    def ensure(grant: Grant) -> None:
        build_artifact(spec, runner_for(grant, BUILD_TIMEOUT), grant, job.artifact)

    return ensure


def _gather(record: dict[str, Any], machine: Machine, reach: Reach, output: Path | None, budget: int) -> int:
    """Every placement's results merged in batch order; a silent grant named; a run over its file budget FAILS."""
    got = gather_job(record, machine, reach, budget=budget)
    shards = sum(p['shards'] for p in record['placements'])
    failed = sum(not r['ok'] for r in got.results)
    _out(f'{got.returned}/{shards} shards returned, {len(got.results)} items, {failed} item errors')
    for name in got.silent:
        _out(f'{name}: did not answer; its shards are not in this result (retry re-places them)')
    for line in got.earlier:
        _out(f'{line}: written by an earlier worker, one file per shard; read through the upgrade')
    for line in got.over:
        _out(f'OVER FILE BUDGET {line}')
    for line in got.failed:
        _out(line)
    if output is not None:
        output.write_text(json.dumps(got.results), encoding='utf-8')
        _out(f'written {output}')
    else:  # a success line with no artifact reads as a result kept (dev-lab #483)
        _out('nothing written: the merged results were read and dropped; pass -o <path> to keep them')
    return 1 if got.over else 0


def _found(record: dict[str, Any], machine: Machine, reach: Reach) -> list[tuple[str, dict[str, int] | Unreachable]]:
    try:
        return shard_counts(record, machine, reach)
    except Unreachable as silent:
        return [('cluster', silent)]


def _not_final(found: list[tuple[str, dict[str, int] | Unreachable]], why: str) -> int:
    """Refuse to write a gather while a shard has no terminal Slurm state: an empty or partial result is not final."""
    emit(
        f'gather refused: {why}; shards with no terminal Slurm state: {"; ".join(unsettled(found))} -- nothing was'
        ' written. Gather again: python -m lab_commons.hpc gather -c <job> --wait [--watch-minutes N]',
        err=True,
    )
    return PENDING


def _gather_now(config: Config, record: dict[str, Any], machine: Machine, reach: Reach, output: Path | None) -> int:
    """``gather``: write the merged results only once every shard has a terminal state; else refuse, exit PENDING."""
    found = _found(record, machine, reach)
    if not settled(found):
        return _not_final(found, 'the job is not finished')
    return _gather(record, machine, reach, output, config.policy.file_budget)


def _gather_when_settled(
    config: Config, record: dict[str, Any], machine: Machine, reach: Reach, output: Path | None, *, minutes: float
) -> int:
    """``gather --wait``: poll as ``status`` does, print each change once, gather once every shard is terminal.

    A shard ``sacct`` does not list yet (UNKNOWN) is waited on like a queued one; past *minutes* the wait ends in
    the named refusal, never in an empty result.
    """
    last, waited = None, 0.0
    while True:
        found = _found(record, machine, reach)
        silent = [f'{g}: {c}' for g, c in found if isinstance(c, Unreachable)]
        summary = f'pending: {"; ".join(silent)}' if silent else '; '.join(status_lines(found))
        if summary != last:
            _out(summary)
            last = summary
        if settled(found):
            return _gather(record, machine, reach, output, config.policy.file_budget)
        if waited >= minutes * 60:
            break
        pause = min(poll_after(waited, config.policy.poll_seconds), minutes * 60 - waited)
        _sleep(pause)
        waited += pause
    return _not_final(found, f'no terminal state within --watch-minutes {minutes:g}')


def _cancel(configs: list[Config], machine: Machine, reach: Reach, *, pending_only: bool) -> int:
    """``cancel``: scancel every job's active (or only pending) shards; its record keeps what was cancelled."""
    named = len(configs) > 1
    for config in configs:
        record = _record(config)
        lines = cancel_job(record, machine, reach, pending_only=pending_only)
        _save_record(config, record)
        for line in lines:
            _out(f'{config.source.stem if config.source else "job"}: {line}' if named else line)
    return 0


def _at_sha(config: Config, sha: str) -> Config:
    """*config* run at *sha*: the job file's ``repo_url`` is where that commit is fetched from."""
    return replace(config, job=replace(config.job, sha=sha)) if sha else config


def _selection(only: str | None) -> list[int] | None:
    """``--only 3,7``: the item indices a submission runs, in that order; ``None`` runs every item."""
    if only is None:
        return None
    try:
        picked = [int(word) for word in only.split(',') if word.strip()]
    except ValueError:
        msg = f'--only takes item indices of the items file, comma separated (3,7); got {only!r}'
        raise ValueError(msg) from None
    if not picked or len(set(picked)) != len(picked):
        msg = f'--only names each item index once, at least one; got {only!r}'
        raise ValueError(msg)
    return picked


def _status_view(
    configs: list[Config], records: list[dict[str, Any]], machine: Machine, reach: Reach
) -> tuple[list[str], list[str], bool]:
    """Each placement's line (prefixed by its job file when several), the grants' notes, whether all are settled.

    The notes say why pending shards wait: the limits that apply and what the account runs and queues.
    """
    view = status_view(records, machine, reach)
    named = len(configs) > 1
    lines = [
        f'{config.source.stem if config.source else "job"}: {line}' if named else line
        for config, rows in zip(configs, view.lines, strict=True)
        for line in rows
    ]
    return lines, view.notes, all(settled(rows) for rows in view.found)


def _status(configs: list[Config], machine: Machine, reach: Reach, *, watch_minutes: float | None) -> int:
    """``status``: every job's shards now and why the pending ones wait; *watch_minutes* blocks until a line changes.

    Bounded. Only placement lines count as a change: a grant's notes (its account's load) move every poll.
    """
    records = [_record(config) for config in configs]
    lines, notes, done = _status_view(configs, records, machine, reach)
    for line in (*lines, *notes):
        _out(line)
    if watch_minutes is None or done:
        return 0
    poll = min(config.policy.poll_seconds for config in configs)
    for _ in range(max(1, int(watch_minutes * 60 // poll))):
        _sleep(poll)
        now, _notes, _done = _status_view(configs, records, machine, reach)
        changed = [line for line in now if line not in lines]
        if changed:
            for line in changed:
                _out(f'changed {line}')
            return 0
    _out(f'no change in {watch_minutes:g} min')
    return PENDING


def _jobs(
    verb: str,
    config: Config,
    machine: Machine,
    reach: Reach,
    *,
    repo: Path,
    output: Path | None,
    wait: bool = False,
    only: str | None = None,
    watch_minutes: float = 60.0,
) -> int:
    """The job-file verbs: plan, submit, gather, retry -- every grant the batch spans."""
    if verb == 'retry':
        config = _at_sha(config, _record(config).get('sha', ''))  # a retry re-runs the commit it submitted
    config = built_config(config)
    if verb == 'plan':
        for placement in plan_job(config, len(_items(config)), machine, reach):
            start, stop = placement.items
            _out(f'{placement.grant.name}: items {start}-{stop}: {placement.plan.describe()}')
        return 0
    if (
        verb in {'submit', 'retry'}
        and (code := _intent_first(verb, config, machine, reach, repo=repo, only=only)) is not None
    ):
        return code
    record = _record(config)
    if verb == 'gather':
        output = output or _gathered_path(config)  # a gather always writes, and names where (never a silent loss)
        if wait:
            return _gather_when_settled(config, record, machine, reach, output, minutes=watch_minutes)
        return _gather_now(config, record, machine, reach, output)
    batch = selected_items(_items(config), record.get('selected'))
    for line in retry_job(config, batch, record, machine, reach, ensure=_ensure(config, repo)):
        _out(line)
    _save_record(config, record)
    return 0


def _intent_first(
    verb: str, config: Config, machine: Machine, reach: Reach, *, repo: Path, only: str | None
) -> int | None:
    """``submit`` whole, or a ``retry``'s settling of an earlier submit's intent (``None``: go on); refusals exit 2."""
    try:
        if verb == 'submit':
            return _submit(config, machine, reach, repo=repo, selected=_selection(only))
        with intent.held(config):
            intent.settle(config, None, machine, reach, lambda r: _save_record(config, r))
    except (intent.SubmitHeld, intent.IntentUnsettled) as refused:
        sys.stderr.write(f'hpc refused: {refused}\n')
        return 2
    return None


def _submit(config: Config, machine: Machine, reach: Reach, *, repo: Path, selected: list[int] | None) -> int:
    """``submit``: intent first, under the job file's lock; an earlier submit's intent is settled before anything."""
    key = {'sha': config.job.sha, 'selected': selected, 'items': len(selected_items(_items(config), selected))}
    with intent.held(config):
        record, said = intent.settle(config, key, machine, reach, lambda r: _save_record(config, r)), 'adopted'
        if record is None:
            stamp, tok, said = time.strftime('%Y%m%d-%H%M%S'), intent.token(), 'submitted'
            record = submit_job(
                config,
                _items(config),
                machine,
                reach,
                stamp=stamp,
                ensure=_ensure(config, repo),
                selected=selected,
                token=tok,
                journal=intent.journal(config, key, tok, stamp, selected),
            )
            _save_record(config, record)
            intent.intent_path(config).unlink(missing_ok=True)
    for p in record['placements']:
        start, stop = p['items']
        _out(f'{said} job {p["job_ids"][0]} to {p["grant"]} (items {start}-{stop}); {p["run_dir"]}')
    return 0


def _only(path: Path | None) -> frozenset[str] | None:
    """The ids an ``--only`` file selects, one per line; ``None`` runs everything collected."""
    if path is None:
        return None
    return frozenset(line.strip() for line in path.read_text(encoding='utf-8').splitlines() if line.strip())


def _run_submit(args: argparse.Namespace, machine: Machine, config: Config) -> int:
    try:
        builds = builds_at(args.repo, args.sha, python=args.python, needs=needs_of(args.part))
    except ValueError as undeclared:
        emit(f'run submit refused: {undeclared}', err=True)
        return 2
    spec = RunSpec(
        sha=args.sha,
        repo_url=args.repo_url,
        collect=args.collect,
        select=args.select,
        vocabulary=vocabulary_at(args.repo, args.sha),
        part=args.part,
        python=args.python,
        pack_from=args.repo,
        builds=builds,
        only=_only(None if args.only is None else Path(args.only)),
    )
    try:
        state = submit_run(
            spec,
            machine,
            submitter(),
            policy=config.policy,
            history=learned.learned(spec.repo_url),
        )
    except NotSubmitted as why:
        emit(f'run submit inconclusive: {why}', err=True)
        return _NOT_SUBMITTED
    _out(
        f'submitted the prep job {state["prep_job"]["job_id"]} of run {spec.sha} ({spec.scope}); round 0 follows '
        'it from the next gather; '
        f'wait for it: python -m lab_commons.hpc run gather --sha {spec.sha} -o <dir> [--wait]'
    )
    return 0


def _run_build(args: argparse.Namespace, machine: Machine, _config: Config) -> int:
    connect = submitter()
    try:
        grant = own_grants(machine)[0]
        builds = builds_at(args.repo, args.sha, python=args.python, needs=needs_of(args.part))
    except (LookupError, ValueError) as undeclared:
        emit(f'run build refused: {undeclared}', err=True)
        return 2
    spec = RunSpec(sha=args.sha, repo_url=args.repo_url, python=args.python, pack_from=args.repo, builds=builds)
    try:
        built = build_artifact(spec, connect(grant), grant, args.artifact)
    except (NotSubmitted, ArtifactRefused) as why:
        emit(f'run build inconclusive: {why}', err=True)
        return _NOT_SUBMITTED
    _out(f'built {built}; a job file runs any entry from it with:')
    _out('[job]')
    _out(f'sha = "{args.sha}"')
    _out(f'repo_url = "{args.repo_url}"')
    _out(f'artifact = "{args.artifact}"')
    return 0


#: ``time.sleep``, named so a test drives the poll loop without waiting.
_sleep = time.sleep


def _run_gather(args: argparse.Namespace, machine: Machine, config: Config) -> int:
    return settle(
        [args.sha], machine, submitter(), config, args.output, part=args.part, sleep=_sleep if args.wait else None
    )


#: Each ``run`` step and the flags it cannot do without.
_RUN_NEEDS: Final = {
    'submit': ('--sha', '--repo-url', '--scope'),
    'gather': ('--sha', '--output'),
    'build': ('--sha', '--repo-url'),
}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog='python -m lab_commons.hpc', description=__doc__.splitlines()[0])
    parser.add_argument('verb', choices=['plan', 'submit', 'status', 'gather', 'retry', 'cancel', 'run'])
    parser.add_argument('step', nargs='?', choices=list(_RUN_NEEDS), help='run only: submit, then gather')
    parser.add_argument(
        '-c',
        '--config',
        type=Path,
        action='append',
        help='the job file; status takes several (-c a -c b); run needs none ([cost]/[policy])',
    )
    parser.add_argument(
        '-o',
        '--output',
        type=Path,
        help=(
            'gather: merged item results (JSON; default <job>.gathered.json beside the job file); '
            'run gather: the record directory'
        ),
    )
    parser.add_argument(
        '--wait',
        action='store_true',
        help='gather -c: poll status, print each change, gather once no shard is queued or running; '
        'run gather: block until the run has its record',
    )
    parser.add_argument(
        '--watch',
        action='store_true',
        help='status: poll until any job line changes, print the change, exit (bounded by --watch-minutes)',
    )
    parser.add_argument(
        '--watch-minutes',
        type=float,
        default=60.0,
        help='status --watch and gather --wait: give up (exit 3) after this long',
    )
    parser.add_argument(
        '--pending-only', action='store_true', help='cancel: only shards still PENDING; started ones keep running'
    )
    group = parser.add_argument_group('run')
    group.add_argument('--scope', choices=[FULL, INCREMENTAL], help='run submit: every id, or only --only')
    group.add_argument('--sha', help='the full commit id to test; submit -c: run the job file at this commit')
    group.add_argument('--repo-url', help='read-only HTTPS remote the cluster fetches from')
    group.add_argument('--collect', default='', help='pytest arguments selecting the tests (paths, -m ...)')
    group.add_argument('--select', default='', help='marker expression choosing the tests (one -m, joined)')
    group.add_argument('--python', default='', help='interpreter request for `uv venv --python`')
    group.add_argument(
        '--part',
        default=BASE,
        help=f'run submit/gather/build: the part (a need-set) the run runs and its venv serves; default {BASE}',
    )
    group.add_argument(
        '--repo',
        type=Path,
        default=Path.cwd(),
        help='local repository, READ only: its declaration at --sha; a pack if the remote lacks it',
    )
    group.add_argument(
        '--only', help='run submit: a file of node ids, one per line (incremental); submit -c: item indices, 3,7'
    )
    group.add_argument('--artifact', choices=sorted(FORMATS), default=TARBALL, help='run build: the artifact format')
    return parser


def _run(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    """``run <step>``: check the step's flags, then dispatch it."""
    if args.step is None:
        parser.error('run needs a step: submit, then gather')
    if args.wait and args.step != 'gather':
        parser.error('--wait belongs to gather (-c) and run gather')
    values = {
        '--sha': args.sha,
        '--repo-url': args.repo_url,
        '--output': args.output,
        '--scope': args.scope,
    }
    missing = [flag for flag in _RUN_NEEDS[args.step] if not values[flag]]
    if missing:
        parser.error(f'run {args.step} needs {", ".join(missing)}')
    if args.step == 'submit' and (args.scope == INCREMENTAL) != (args.only is not None):
        parser.error('--scope incremental names its re-run ids with --only; --scope full takes no --only')
    if args.config and len(args.config) > 1:
        parser.error('run reads one job file (-c)')
    config = load_config(args.config[0]) if args.config else Config()
    steps = {'submit': _run_submit, 'gather': _run_gather, 'build': _run_build}
    try:
        machine = restricted(load_grants(), config.policy.grants)
        return steps[args.step](args, allocation.resolve(machine) if args.step == 'submit' else machine, config)
    except NotOnCluster as off:
        emit(f'run {args.step} refused: {off}', err=True)
        return 2


def _job_configs(parser: argparse.ArgumentParser, args: argparse.Namespace) -> list[Config]:
    """The job files ``-c`` names -- several only for ``status``. Never a guessed file in the cwd."""
    if not args.config:
        parser.error(
            f'{args.verb} reads a job file and the submission recorded beside it; pass -c <job file> '
            '(the one submit used). A commit test is `run submit`/`run gather --sha`, which need none.'
        )
    if len(args.config) > 1 and args.verb not in {'status', 'cancel'}:
        parser.error(f'{args.verb} reads one job file (-c); only status and cancel take several')
    for path in args.config:
        if not path.is_file():
            parser.error(f'no job file at {path}; pass -c <job file> naming an existing one')
    flags = {'sha': args.sha, 'repo_url': args.repo_url}
    pinned = {key: value for key, value in flags.items() if value}  # submit's flags win over the job file's keys
    try:
        return [load_config(path, job=pinned) for path in args.config]
    except ValueError as refused:
        unset = str(refused).rsplit(' ', 1)[-1]
        door = f' in the job file, or pass --{unset.replace("_", "-")}' if unset in flags else ''
        parser.error(f'{refused}{door}')


def _refuse_retired(parser: argparse.ArgumentParser, argv: list[str]) -> None:
    """A retired verb, step or flag is refused by name with its remedy."""
    if argv and (refused := refusal('lab_commons.hpc', argv[0])):
        parser.error(refused)
    if argv[:1] == ['run'] and len(argv) > 1 and (refused := refusal('lab_commons.hpc run', argv[1])):
        parser.error(refused)
    for word in argv:
        if (refused := refusal('run submit', word.split('=', 1)[0])) is not None:
            parser.error(refused)


#: An unreachable cluster's exit status: the verb did not run; nothing on the cluster changed.
UNREACHABLE_EXIT = 3

#: An over-quota account's exit status: a cluster write failed on ``Disk quota exceeded``; the refusal names the doors.
QUOTA_EXIT = 4

#: No grant has room for the work now: nothing was placed or submitted; the refusal names the cause and the doors.
UNPLACEABLE_EXIT = 5

_UNPLACEABLE_DOOR = (
    'nothing was placed. Door: wait for room and run the same verb again, or change the job file -- '
    "[policy] grants (another grant), the grant's partitions/qos, or a smaller [cost] cpus / [task] lane_domains; "
    'plan -c <job> shows where it would run'
)


def main(argv: list[str] | None = None) -> int:
    """Parse the verb and dispatch it against this machine's grants.

    An unreachable cluster, an over-quota account and work no grant has room for are caught HERE, at the one
    boundary every verb passes: one line naming the cause and the door (EVERY-WALL-TEACHES), never a traceback.
    """
    try:
        return _dispatch(argv)
    except (Unreachable, ReachRefused) as unreachable:
        sys.stderr.write(f'hpc refused: {unreachable}\n')  # its cause and door: a VPN, a hung login (cluster, reach)
        return UNREACHABLE_EXIT
    except QuotaExceeded as full:
        sys.stderr.write(f'hpc refused: {full}\n')
        return QUOTA_EXIT
    except Unplaceable as no_room:
        sys.stderr.write(f'REFUSED: {no_room} -- {_UNPLACEABLE_DOOR}\n')
        return UNPLACEABLE_EXIT


def _refuse_misplaced(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """A step or flag given to a job-file verb it does not belong to is refused by name."""
    if args.step is not None:
        parser.error(f'{args.verb} takes no step')
    if args.wait and args.verb != 'gather':
        parser.error('--wait belongs to gather (-c) and run gather')
    if args.pending_only and args.verb != 'cancel':
        parser.error('--pending-only belongs to cancel')
    if args.watch and args.verb != 'status':
        parser.error('--watch belongs to status')
    if (args.sha or args.only is not None) and args.verb != 'submit':
        parser.error('--sha and --only belong to submit (-c) and run')
    if args.repo_url and args.verb != 'submit':
        parser.error('--repo-url belongs to submit (-c) and run')


def _dispatch(argv: list[str] | None) -> int:
    """Parse the verb and run it."""
    parser = _parser()
    argv = sys.argv[1:] if argv is None else argv
    doors = {
        'cancel-queue': cancel.main,
        'sacct': accounting.main,
        'clean': clean.main,
        'fetch': fetch.main,
        'log': logread.main,
        'tree': homedoor.tree_main,
        'home': homedoor.home_main,
    }
    if argv[:1] and argv[0] in doors:
        return doors[argv[0]](argv[1:])
    _refuse_retired(parser, argv)
    args = parser.parse_args(argv)
    if args.verb == 'run':
        return _run(parser, args)
    _refuse_misplaced(parser, args)
    machine = load_grants()
    if args.verb in {'plan', 'submit', 'retry'}:
        machine = affinity.resolve(allocation.resolve(machine))
    configs = _job_configs(parser, args)
    if args.verb in {'plan', 'submit', 'retry'}:
        try:
            machine = restricted(machine, configs[0].policy.grants)
        except ValueError as refused:
            parser.error(str(refused))
    if args.verb == 'status':
        return _status(configs, machine, runner_for, watch_minutes=args.watch_minutes if args.watch else None)
    if args.verb == 'cancel':
        return _cancel(configs, machine, runner_for, pending_only=args.pending_only)
    only = args.only
    try:
        _selection(only)
    except ValueError as refused:
        parser.error(str(refused))
    return _jobs(
        args.verb,
        configs[0],
        machine,
        runner_for,
        repo=args.repo,
        output=args.output,
        wait=args.wait,
        only=only,
        watch_minutes=args.watch_minutes,
    )


if __name__ == '__main__':
    sys.exit(main())
