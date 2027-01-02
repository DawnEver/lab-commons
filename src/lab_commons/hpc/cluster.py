"""Talk to the cluster: probe it, submit a plan as one job array, read back states and results.

EVERYTHING GOES THROUGH A RUNNER. A :data:`Runner` takes one shell command (and optional stdin) and
returns its stdout; :func:`local_runner` runs it here (already on a login node) and is the only runner
that SUBMITS -- a part's producer runs on the cluster (``forge serve``); :func:`ssh_runner` runs it on a
login node from a workstation, for the job-file verbs (``plan``/``submit``/``status``/``gather``/``retry``) only;
where a commit's run is, and what the cluster can take, is read from the forge. Files reach the
cluster as ``cat > path`` on stdin, so a run needs no ``scp`` and no shared filesystem with the caller
-- and a test drives every function below with a fake runner and no cluster.

THE RUN DIRECTORY IS THE RECORD, AND IT IS THREE FILES (:func:`run_home`): the manifest (items and shard
ranges), the array script and the ONE results file every task appends to (:mod:`lab_commons.hpc.worker`). A
task's output goes to node-local ``$TMPDIR`` and only its tail reaches the results file; a task that exits
non-zero -- in set-up, ``cd`` or import, before any close line -- also keeps that tail beside the shard
(:func:`failed_tail_name`), which ``gather`` names. What Slurm itself says about a task (a kill, a script that
never reached its redirect) lands in the bounded :func:`slurm_log_name` beside it, kept only when non-empty or
the task failed. Set-up that owns scratch adds its cleanup to :data:`EXIT_CLEANUP`, which the ONE EXIT trap
runs after keeping the tail -- a second ``trap`` would replace it. Re-running a failed
shard re-reads the same manifest; nothing about a run lives only in the caller's memory. A run written by an
earlier worker (a results file per shard) still gathers: :func:`gather` upgrades it on read.
"""

from __future__ import annotations

import functools
import json
import shlex
import shutil
import subprocess
import time
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass, replace
from typing import Any, Final

import lab_commons.launch as _door
from lab_commons.dimensions import GPU
from lab_commons.hpc import heldlogin
from lab_commons.hpc import reach as reach_module
from lab_commons.hpc.config import Config, JobSpec
from lab_commons.hpc.grants import Grant
from lab_commons.hpc.layout import JOBS, ROOT
from lab_commons.hpc.plan import Plan
from lab_commons.hpc.reach import Reach, require, unreachable
from lab_commons.hpc.slurm import Snapshot, parse_snapshot, probe_command
from lab_commons.hpc.sshgate import Gate
from lab_commons.hpc.worker import ITEM, RESULTS, SHARD, TAIL_LINES
from lab_commons.log import log
from lab_commons.outcomes import Status
from lab_commons.outcomes.record import OUTCOME, Event

__all__ = [
    'BUILD_TIMEOUT',
    'EXIT_CLEANUP',
    'FAILED_TAIL_LINES',
    'SUBMIT_LIMIT',
    'NotOnCluster',
    'QuotaExceeded',
    'Runner',
    'Submission',
    'SubmitLimit',
    'Unreachable',
    'failed_tail_name',
    'failover_runner',
    'files_of',
    'gather',
    'local_runner',
    'probe',
    'render_script',
    'run_home',
    'runner_for',
    'sh_path',
    'slurm_log_name',
    'ssh_runner',
    'submit',
    'submit_bands',
    'submitter',
    'throttle',
]

#: Slurm's refusal of a submit past the per-user QOS ``MaxSubmitPU`` -- a CAPACITY signal, never a failed run.
SUBMIT_LIMIT: Final = 'QOSMaxSubmitJobPerUserLimit'


class SubmitLimit(RuntimeError):
    """``sbatch`` refused a band on :data:`SUBMIT_LIMIT`; the bands this round already queued were cancelled."""


#: Run one shell command, feeding *stdin*, and return its stdout; raise on a non-zero exit.
type Runner = Callable[[str, str | None], str]

_TIMEOUT: Final = 300.0

#: A login-node build of a tree's venv (a Rust extension, say) needs far more than a probe's five minutes.
BUILD_TIMEOUT: Final = 3 * 3600.0

#: Seconds ``ssh`` waits for a login host to answer before the next one is tried.
CONNECT_TIMEOUT: Final = 10

#: ``ssh`` exits 255 when it could not reach the host -- the command never ran, so another host may run it.
_SSH_UNREACHABLE: Final = 255


class Unreachable(RuntimeError):
    """``ssh`` could not reach a login host, or it did not answer within the bound; nothing is known to have run."""


class QuotaExceeded(RuntimeError):
    """A cluster command failed on ``Disk quota exceeded``: the account is over its filesystem quota (#1734)."""


#: What a filesystem says when a write passes the account's quota (EDQUOT).
_OVER_QUOTA: Final = 'Disk quota exceeded'

#: The doors of an over-quota account: read its usage and top consumers, then free what it no longer needs.
_QUOTA_DOOR: Final = (
    'read the usage and the top consumers with `python -m lab_commons.hpc home`, free what is no longer needed '
    'with `python -m lab_commons.hpc clean --root <dir> <name>` (or `tree release <sha>`), then retry'
)


#: The door of a login host that does not answer: an outage of the host, not of the work.
_OUTAGE_DOOR: Final = (
    'a login-host outage: retry later, or name another declared login '
    '(`--at <user@host>`, or a grant listing it in its hosts)'
)


#: Words of an ssh failure that only a timeout says: the one failure a TCP probe tells apart (no route vs hung).
_TIMED_OUT: Final = ('timed out', 'timeout')


#: The widest probe a refusal quotes.
_PROBE_WIDTH: Final = 60


def _probe_name(command: str) -> str:
    """The probe a command is, for a refusal: its first line, cut to :data:`_PROBE_WIDTH` characters."""
    lines = command.strip().splitlines()
    head = lines[0] if lines else command
    return head if len(head) <= _PROBE_WIDTH else head[: _PROBE_WIDTH - 3] + '...'


def _ssh_said(err: str) -> str:
    """What ssh gave as its cause: its stderr without the ``** `` banner it prints on every connection to an old server.

    Measured 2026-12-30: a read cut after a minute of silence was refused with three lines about key exchange alone.
    """
    return '\n'.join(line for line in err.strip().splitlines() if not line.startswith('** ')).strip()


def _completed(argv: Sequence[str], stdin: str | None, timeout: float = _TIMEOUT) -> str:
    """Run *argv*; stdin goes as UTF-8 BYTES.

    BYTES, BECAUSE TEXT MODE REWRITES IT. On Windows a text-mode pipe turns every LF into CRLF, and the
    array script that reached the cluster that way was refused outright -- measured on a real cluster 2026-10-08:
    ``sbatch: error: Batch script contains DOS line breaks``. What the caller wrote is what the cluster
    gets.
    """
    started = time.monotonic()
    done = _door.run(
        argv,
        input=(stdin or '').encode('utf-8'),  # never the caller's stdin: a background shell's may not be read
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    out, err = done.stdout.decode('utf-8', 'replace'), done.stderr.decode('utf-8', 'replace')
    if done.returncode == _SSH_UNREACHABLE and argv[0] == 'ssh':
        said = _ssh_said(err) or f'the connection ended after {time.monotonic() - started:.0f} s and ssh named no cause'
        msg = f'ssh could not reach {argv[-2]}: {said}'
        raise Unreachable(msg)
    return _said(argv[0], done.returncode, out, err)


def _said(program: str, status: int, out: str, err: str) -> str:
    """*out* after a success; a failure raised with what it said, one over the account's quota named as that."""
    said = err.strip() or out.strip()
    if status != 0 and _OVER_QUOTA in said:
        msg = f'the account is over its filesystem quota ({program} exited {status}: {said}); {_QUOTA_DOOR}'
        raise QuotaExceeded(msg)
    if status != 0:
        msg = f'{program} exited {status}: {said}'
        raise RuntimeError(msg)
    return out


def local_runner(command: str, stdin: str | None = None, *, timeout: float = _TIMEOUT) -> str:
    """Run *command* with ``bash -lc`` on this machine (a login node); *timeout* per command."""
    return _completed(['bash', '-lc', command], stdin, timeout)


class NotOnCluster(RuntimeError):
    """A submitting step was asked for on a box with no ``sbatch``; the message names where it runs."""


def submitter(timeout: float = BUILD_TIMEOUT) -> Callable[[Grant], Runner]:
    """The runner every SUBMITTING step uses: this login node's own shell, whatever the grant.

    A part's producer runs ON the cluster, pulled by ``forge serve`` (design 2026-10-11): no
    workstation submits over ``ssh``, because that path is the VPN dependency the design removes.
    Off a cluster (no ``sbatch`` on PATH) it raises :class:`NotOnCluster`.
    """
    if shutil.which('sbatch') is None:
        msg = (
            'this box has no sbatch: submitting and gathering run ON the cluster login node, where '
            '`python -m dev_lab.dev.forge serve` produces the part (dev-lab docs-src/dev/hpc.md, deployment); '
            'from any machine `python -m dev_lab.dev.forge queue` shows where each run is'
        )
        raise NotOnCluster(msg)
    run = functools.partial(local_runner, timeout=timeout)
    return lambda _grant: run


def ssh_runner(host: str, timeout: float = _TIMEOUT, *, gate: Gate | None = None) -> Runner:
    """A runner that executes on *host* over key-based, non-interactive ``ssh``.

    *timeout* is per command; a login-node build (a per-tree install) needs far more than a probe. Every
    command passes the host's :class:`~lab_commons.hpc.sshgate.Gate`: one shared connection, a machine-wide rate.
    A declared cluster's host is checked against this machine's reach FIRST (:func:`lab_commons.hpc.reach.require`:
    undeclared is refused before any ssh); over a VPN, a silent host's :class:`Unreachable` names the VPN door.
    A host with a held login (:mod:`lab_commons.hpc.heldlogin`: key + TOTP) is asked on it, with no ssh of its own.
    """
    reach = require(host)
    held = gate or Gate(host)

    def run(command: str, stdin: str | None = None) -> str:
        if heldlogin.held(host) is not None:
            try:
                return _said('ssh', *heldlogin.run_held(host, command, stdin, timeout))
            except heldlogin.HeldLoginEnded as gone:
                raise Unreachable(str(gone)) from gone
            except subprocess.TimeoutExpired as slow:
                said = f'`{_probe_name(command)}` did not end within {timeout:.0f} s on the held login of {host}'
                raise Unreachable(said) from slow
        argv = [
            'ssh',
            '-o',
            'BatchMode=yes',
            '-o',
            f'ConnectTimeout={CONNECT_TIMEOUT}',
            *held.options(),
            host,
            f'bash -lc {shlex.quote(command)}',
        ]
        try:
            with held.call(timeout):
                return _completed(argv, stdin, timeout)
        except Unreachable as silent:
            said = str(silent)
            if not any(word in said.lower() for word in _TIMED_OUT):
                raise
            raise Unreachable(_silence(host, reach, said, outage=False)) from silent
        except subprocess.TimeoutExpired as silent:
            said = f'{host} did not answer `{_probe_name(command)}` within {timeout:.0f} s'
            raise Unreachable(_silence(host, reach, said, outage=True)) from silent

    return run


def _silence(host: str, reach: Reach | None, said: str, *, outage: bool) -> str:
    """A timed-out login's cause: port 22 answering means a hung node; only a silent port means no route (or VPN)."""
    answers = reach_module.port_answers(host)
    if not answers and outage and (reach is None or reach.reach != 'vpn'):
        said += f'; {_OUTAGE_DOOR}'
    return unreachable(reach, said, host, answers=answers)


def failover_runner(runners: Sequence[tuple[str, Runner]]) -> Runner:
    """A runner over several login hosts of ONE cluster: the first that answers is used from then on.

    A host that raises :class:`Unreachable` is skipped and the skip is logged; the chosen host stays chosen,
    so one run never straddles two hosts for no reason. Every host refusing raises naming all of them.
    """
    if not runners:
        msg = 'a failover runner needs at least one host'
        raise ValueError(msg)
    order = list(runners)

    def run(command: str, stdin: str | None = None) -> str:
        refusals = []
        while order:
            target, runner = order[0]
            try:
                return runner(command, stdin)
            except Unreachable as refused:
                refusals.append(str(refused))
                order.pop(0)
                if order:
                    log(f'hpc: {target} did not answer; failing over to {order[0][0]}', level='WARNING')
        msg = 'no login host answered: ' + '; '.join(refusals)
        raise Unreachable(msg)

    return run


def runner_for(grant: Grant, timeout: float = _TIMEOUT) -> Runner:
    """``ssh`` to the grant's hosts in order, the first that answers; credentials from ``~/.ssh/config``."""
    return failover_runner([(target, ssh_runner(target, timeout)) for target in grant.targets])


def probe(run: Runner, account: str = '', *, exclude: Collection[str] = ()) -> Snapshot:
    """Read the cluster once -- see :mod:`lab_commons.hpc.slurm`; a named account also reads its usage.

    The *exclude* nodes (a grant's ``exclude_nodes``) are dropped: its jobs may not use them, so nothing sized on
    this snapshot -- free slots, headroom, node widths -- counts them.
    """
    snapshot = parse_snapshot(run(probe_command(account), None), account)
    return replace(snapshot, nodes=tuple(node for node in snapshot.nodes if node.name not in exclude))


def sh_path(path: str) -> str:
    """Quote a path for the shell while keeping a leading ``~`` expandable."""
    if path == ROOT or path.startswith(f'{ROOT}/'):
        return ROOT + shlex.quote(path[len(ROOT) :]) if len(path) > len(ROOT) else ROOT
    if path == '~' or path.startswith('~/'):
        return '"$HOME"' + (shlex.quote(path[1:]) if len(path) > 1 else '')
    return shlex.quote(path)


def lanes_of(plan: Plan) -> list[dict[str, str]]:
    """The manifest's ``lanes``: each lane's CPU ids and NUMA nodes (cpulists); ``[]`` for one unbound item."""
    return [{'cpus': c, 'mems': m} for c, m in zip(plan.lane_cpus, plan.lane_mems, strict=True)]


#: The most lines a failed task keeps in its run directory: the worker's own close tail, one bound.
FAILED_TAIL_LINES: Final = TAIL_LINES


#: The shell variable set-up appends its own exit cleanup to (``VAR="$VAR; cmd"``); the EXIT trap evals it last.
EXIT_CLEANUP: Final = 'LAB_EXIT_CLEANUP'

#: The task script's ONE EXIT trap: a non-zero exit keeps the log's tail in ``$TAIL``, a zero one clears it and
#: Slurm's own empty log; no node-local log stays; then the set-up's :data:`EXIT_CLEANUP` runs, the exit unchanged.
_KEEP_FAILED_TAIL: Final = (
    f"""trap 'code=$?; if [ $code -ne 0 ]; then tail -n {FAILED_TAIL_LINES} "$LOG" > "$TAIL"; """
    f"""else rm -f "$TAIL"; [ -s "$SLURM_LOG" ] || rm -f "$SLURM_LOG"; fi; rm -f "$LOG"; eval "${EXIT_CLEANUP}"' EXIT"""
)


def failed_tail_name(shard: int | str) -> str:
    """The run-directory file holding a failed task's last :data:`FAILED_TAIL_LINES` lines of output."""
    return f'failed-{shard}.log'


def slurm_log_name(shard: int | str) -> str:
    """The run-directory file Slurm writes a task's own stdout/stderr to before its redirect -- and its kill notes."""
    return f'slurm-{shard}.log'


def render_script(plan: Plan, config: Config, run_dir: str) -> str:
    """The array task script. The array range itself is an ``sbatch`` argument, so a resubmit reuses this."""
    directives = [
        f'--job-name={config.job.name}',
        f'--partition={",".join(plan.partitions)}',
        f'--account={plan.account}' if plan.account else '',
        f'--qos={plan.qos}' if plan.qos else '',
        '--nodes=1',
        f'--exclude={",".join(plan.exclude_nodes)}' if plan.exclude_nodes else '',
        '--exclusive' if plan.exclusive else '',
        f'--ntasks={plan.tasks}',
        f'--cpus-per-task={plan.cpus // plan.tasks}',
        plan.mem_asked,
        f'--gres={GPU.name}:{plan.gpus}' if plan.gpus else '',  # Slurm's GRES name is the dimension's
        f'--time={plan.minutes + plan.stall_minutes}',
        f'--comment={plan.comment}' if plan.comment else '',
        # A task's output is node-local (below); Slurm's file catches only what precedes the redirect and its own
        # notes (a time or memory kill), so it stays small -- and the trap removes it when the task passed empty.
        # Relative: ``sbatch`` runs in the run directory, and a directive expands no ``$LAB_ROOT``.
        f'--output={slurm_log_name("%a")}',
    ]
    # A commit's job runs the artifact env's interpreter by the absolute path resolved before its setup
    # (:func:`lab_commons.hpc.artifact.enter_lines`); any other job's env is its setup's own, found after it.
    python = '"$LAB_PYTHON"' if config.job.sha else config.job.python
    worker = f'{python} -m lab_commons.hpc.worker'
    lane = plan.cpus // plan.lanes
    lines = ['#!/bin/bash', *(f'#SBATCH {d}' for d in directives if d), 'set -eo pipefail']
    lines += [plan.rooted] if plan.rooted else []  # before the run directory's own paths, which begin at the root
    lines += [
        f'M={sh_path(run_dir)}/manifest.json',
        f'TAIL={sh_path(run_dir)}/{failed_tail_name("${SLURM_ARRAY_TASK_ID}")}',
        f'SLURM_LOG={sh_path(run_dir)}/{slurm_log_name("${SLURM_ARRAY_TASK_ID}")}',
        f'{EXIT_CLEANUP}=:',
        'LOG="${TMPDIR:-/tmp}/lab-hpc-${SLURM_ARRAY_JOB_ID}-${SLURM_ARRAY_TASK_ID}.log"',
        # EVERYTHING the task prints -- set-up, cd, import and the worker -- goes to the node-local log, and on any
        # non-zero exit its last lines are kept beside the shard (v1 #1: a failure before the worker's own close
        # line left no trace). A task that succeeds clears an earlier round's tail; the node-local log never stays.
        'exec > "$LOG" 2>&1',
        _KEEP_FAILED_TAIL,
    ]
    lines += [*plan.setup, f'cd {sh_path(config.job.workdir)}', *config.job.setup]
    lines += [
        # Each of the task's lanes runs one item on its own lane's CPUs.
        f'export OMP_NUM_THREADS={lane} OPENBLAS_NUM_THREADS={lane} MKL_NUM_THREADS={lane}',
        'code=0',
        f'{worker} "$M" "$SLURM_ARRAY_TASK_ID" || code=$?',
        # The worker is the env's own lab_commons: one without --close leaves no close line, so its shard is
        # simply not returned. The task's exit stays the worker's either way.
        f'{worker} --close "$M" "$SLURM_ARRAY_TASK_ID" "$code" "$LOG" || true',
        'exit "$code"',
    ]
    return '\n'.join(lines) + '\n'


def run_home(job: JobSpec) -> str:
    """Where a job's run directories live: ``<root>/jobs/<sha>`` for a job at a commit, else ``<workdir>/.lab-hpc``.

    A commit's jobs carry the sha in their submit directory, which ``squeue %Z`` reports, so retention reads
    which artifact a queued or running job needs (:mod:`dev_lab.dev.retentionplan`).
    """
    return f'{JOBS}/{job.sha}' if job.sha else f'{job.workdir.rstrip("/")}/.lab-hpc'


@dataclass(frozen=True)
class Submission:
    """Where a run lives on the cluster and which job array holds it."""

    run_dir: str
    job_id: str
    shards: int


def _array_spec(indices: Sequence[int], throttle: int) -> str:
    """Sorted shard indices as Slurm ranges -- ``0-99,104%24`` -- so a large array stays one short argument."""
    runs: list[list[int]] = []
    for index in indices:
        if runs and index == runs[-1][1] + 1:
            runs[-1][1] = index
        else:
            runs.append([index, index])
    spec = ','.join(str(a) if a == b else f'{a}-{b}' for a, b in runs)
    return f'{spec}%{max(1, throttle)}'


def submit(
    run: Runner,
    plan: Plan,
    config: Config,
    items: list[Any],
    *,
    stamp: str,
    only: Sequence[int] | None = None,
    name: str = '',
) -> Submission:
    """Write the manifest and script into a fresh run directory and submit the array.

    The items go into the manifest as given: their ``{run_dir}`` is bound on the node, to the manifest's absolute
    directory (:func:`lab_commons.hpc.worker.bind`).

    *only* resubmits chosen shard indices of an EXISTING run: the manifest and script are reused as
    written, so a retry runs exactly what the first attempt ran. A *name* overrides the script's job name
    (the submission's intent token, :func:`lab_commons.hpc.jobs.intent_name`).
    """
    run_dir = f'{run_home(config.job)}/{config.job.name}-{stamp}'
    quoted = sh_path(run_dir)
    if only is None:
        manifest = {
            'entry': config.job.entry,
            'items': items,
            'shards': [list(s) for s in plan.shards],
            'lanes': lanes_of(plan),
        }
        run(f'mkdir -p {quoted} && cat > {quoted}/manifest.json', json.dumps(manifest))
        run(f'cat > {quoted}/job.sh', render_script(plan, config, run_dir))
    indices = list(range(len(plan.shards))) if only is None else sorted(only)
    if not indices:
        msg = 'no shard to submit'
        raise ValueError(msg)
    named = f' --job-name={shlex.quote(name)}' if name else ''
    out = run(f'cd {quoted} && sbatch --parsable{named} --array={_array_spec(indices, plan.throttle)} job.sh', None)
    job_id = out.strip().split(';')[0]
    if not job_id.isdigit():
        msg = f'sbatch did not return a job id: {out!r}'
        raise RuntimeError(msg)
    return Submission(run_dir=run_dir, job_id=job_id, shards=len(plan.shards))


def submit_bands(
    run: Runner, plans: Sequence[Plan], config: Config, items: list[Any], *, stamp: str
) -> tuple[str, list[str]]:
    """ONE run directory, manifest and script for every band of a round, and ONE ``sbatch`` per band.

    A Slurm array asks ONE memory for every task, so items of different memory classes are different
    arrays: each *plan* covers its own consecutive shard indices of the one manifest (their shards
    concatenated, in order), and its ``sbatch`` overrides the script's ``--mem``, ``--time``,
    ``--partition`` and ``--qos`` with its own. Returns the run directory and each band's job id, in order.
    A band refused on :data:`SUBMIT_LIMIT` cancels the bands already queued and raises :class:`SubmitLimit`.
    """
    run_dir = f'{run_home(config.job)}/{config.job.name}-{stamp}'
    quoted = sh_path(run_dir)
    shards = [list(s) for plan in plans for s in plan.shards]
    manifest = {'entry': config.job.entry, 'items': items, 'shards': shards, 'lanes': lanes_of(plans[0])}
    run(f'mkdir -p {quoted} && cat > {quoted}/manifest.json', json.dumps(manifest))
    run(f'cat > {quoted}/job.sh', render_script(plans[0], config, run_dir))
    job_ids, first = [], 0
    for plan in plans:
        indices = range(first, first + len(plan.shards))
        first += len(plan.shards)
        own = [
            plan.mem_asked or f'--cpus-per-task={plan.cpus // plan.tasks}',  # the band's memory, however it is had
            f'--time={plan.minutes + plan.stall_minutes}',
            f'--partition={",".join(plan.partitions)}',
            *([f'--qos={plan.qos}'] if plan.qos else []),
        ]
        array = _array_spec(indices, plan.throttle)
        try:
            out = run(f'cd {quoted} && sbatch --parsable {" ".join(own)} --array={array} job.sh', None)
        except RuntimeError as refused:
            if SUBMIT_LIMIT not in str(refused):
                raise
            if job_ids:  # a round is whole or not at all: the bands it queued would hold submit slots
                run(f'scancel {" ".join(job_ids)}', None)
            raise SubmitLimit(str(refused)) from refused
        job_id = out.strip().split(';')[0]
        if not job_id.isdigit():
            msg = f'sbatch did not return a job id: {out!r}'
            raise RuntimeError(msg)
        job_ids.append(job_id)
    return run_dir, job_ids


#: ``scancel``'s line for an id Slurm no longer holds: a job already gone is what a cancel asks for.
_GONE: Final = 'Invalid job id specified'


def scancel(shell: Runner, ids: Sequence[str], *flags: str) -> None:
    """``scancel`` *ids*; an id Slurm no longer holds is not a refusal (Ada 2026-10-23), any other line is.

    ``scancel`` still signals every id it holds when one of them is gone, and exits 1 for the gone one.
    """
    try:
        shell(shlex.join(('scancel', *flags, *ids)), None)
    except RuntimeError as refused:
        errors = [line for line in str(refused).splitlines() if 'error' in line]
        if not errors or any(_GONE not in line for line in errors):
            raise


def throttle(run: Runner, job_id: str, tasks: int) -> None:
    """Set array *job_id*'s concurrency limit to *tasks* (``scontrol update ... ArrayTaskThrottle``).

    An array that finished between the state read and the update has nothing left to throttle: Slurm's
    ``Job has already finished`` is a no-op (Ada 2026-10-20: it dropped a live run). Any other refusal raises.
    """
    try:
        run(f'scontrol update JobId={shlex.quote(job_id)} ArrayTaskThrottle={max(1, tasks)}', None)
    except RuntimeError as exc:
        if _ALREADY_FINISHED not in str(exc):
            raise


#: Slurm's answer to an update of a job that has ended (``slurm_strerror(ESLURM_ALREADY_DONE)``).
_ALREADY_FINISHED: Final = 'Job has already finished'


#: Separates the results file from an earlier worker's per-shard files in :func:`gather`'s one read.
_EARLIER: Final = '@@@ earlier-layout'


def gather(run: Runner, run_dir: str) -> dict[int, list[dict[str, Any]]]:
    """Every RETURNED shard's item results, keyed by shard index -- read from the run's one results file.

    A run an earlier worker wrote holds one ``results/<shard>.json`` per shard instead; it is read the same
    way (OLD-SHAPE-READER: jobs still running across the change must gather), never written.
    """
    quoted = sh_path(run_dir)
    out = run(
        f'cat {quoted}/{RESULTS} 2>/dev/null; printf "\\n{_EARLIER}\\n"; '
        f'for f in {quoted}/results/*.json; do [ -e "$f" ] && cat "$f" && echo; done; true',
        None,
    )
    current, _, earlier = out.partition(f'\n{_EARLIER}\n')
    return {**_upgraded(earlier), **_returned(current)}


def _returned(text: str) -> dict[int, list[dict[str, Any]]]:
    """The results file's returned shards: each closed with exit 0, with the latest line of each of its items."""
    lines = [line for line in text.splitlines() if line.strip()]
    events = []
    for number, line in enumerate(lines, start=1):
        try:
            events.append(Event.from_plain(json.loads(line)))
        except ValueError:
            if number < len(lines):
                raise  # only the last line may be a killed writer's torn tail
    items: dict[int, dict[str, Any]] = {}
    codes: dict[int, int] = {}
    for event in events:
        if event.kind == OUTCOME and event.cell is not None:
            ok = event.cell.status is Status.OK
            why = '' if event.cell.reason is None else event.cell.reason.text
            items[int(event.key)] = {**event.data, 'ok': ok, 'status': event.cell.status.value, 'error': why}
        elif event.kind == ITEM:  # a pre-Cell worker's line (OLD-SHAPE-READER)
            items[int(event.key)] = {**event.data, 'status': 'ok' if event.data['ok'] else 'error'}
        elif event.kind == SHARD:
            codes[int(event.key)] = int(event.data['code'])
    returned: dict[int, list[dict[str, Any]]] = {shard: [] for shard, code in codes.items() if code == 0}
    for index in sorted(items):
        data = items[index]
        if data['shard'] in returned:
            result = {'index': index, 'ok': data['ok'], 'status': data['status']}
            result |= {} if data['ok'] else {'error': data['error']}
            result |= {'value': data['value']} if 'value' in data else {}  # a Failed item's value rides back
            returned[data['shard']].append(result)
    return returned


def _upgraded(text: str) -> dict[int, list[dict[str, Any]]]:
    """An earlier worker's per-shard files, one ``{shard, results}`` object per line, read one way."""
    results = {}
    for line in filter(None, (raw.strip() for raw in text.splitlines())):
        record = json.loads(line)
        results[int(record['shard'])] = [{**r, 'status': 'ok' if r['ok'] else 'error'} for r in record['results']]
    return results


def files_of(run: Runner, run_dir: str) -> tuple[int, bool, tuple[int, ...], int]:
    """*run_dir*'s file count, whether an earlier worker wrote it, its failed tails' shards, its results' bytes."""
    quoted = sh_path(run_dir)
    out = run(
        f'find {quoted} -type f | wc -l; [ -d {quoted}/results ] && echo earlier; '
        f'for f in {quoted}/{failed_tail_name("*")} {quoted}/{slurm_log_name("*")}; do '
        '[ -s "$f" ] && f=${f##*-} && echo "failed:${f%.log}"; done; '
        f'stat -c "bytes:%s" {quoted}/{RESULTS} 2>/dev/null; true',
        None,
    ).split()
    failed = tuple(sorted({int(word[7:]) for word in out[1:] if word.startswith('failed:') and word[7:].isdigit()}))
    held = sum(int(word[6:]) for word in out[1:] if word.startswith('bytes:') and word[6:].isdigit())
    return (int(out[0]) if out else 0), 'earlier' in out[1:], failed, held
