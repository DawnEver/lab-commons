"""A job-file submission is INTENT FIRST: what it is about to submit is on disk before any ``sbatch``.

``submit`` used to write ``<job>.submission.json`` only after every ``sbatch`` returned, so a submit that died in
between left live Slurm jobs nothing recorded, and a second submit ran them again (v1 forum #1 70835). Now:

* ONE COLD SUBMIT AT A TIME. ``<job>.submission.lock`` is created exclusively for the whole submit; a second
  submit of the same job file is refused by name, naming the holder (:class:`SubmitHeld`).
* THE INTENT IS WRITTEN FIRST. ``<job>.intent.json`` holds the submission's key (the job file's sha, selection
  and item count), a random token, and every placement record BEFORE its ``sbatch`` (no job id yet) and after.
  Each array is named :func:`~lab_commons.hpc.jobs.intent_name` -- the token is how Slurm finds it again.
* AN INTENT LEFT BEHIND IS SETTLED FIRST, by the next ``submit`` or ``retry`` (:func:`settle`): each placement
  with no job id is looked up by its name in ``squeue`` and ``sacct`` and its ids adopted. Every item covered:
  the record is written, nothing submitted again. Nothing found anywhere: nothing ran, the intent is dropped and
  the submit starts fresh. A part found, a part not: the found part becomes the record (so ``status``,
  ``gather`` and ``cancel`` reach it) and the rest is refused by name (:class:`IntentUnsettled`).
"""

from __future__ import annotations

import contextlib
import json
import os
import secrets
import shlex
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from lab_commons.compute.durable import durable_text
from lab_commons.hpc.cluster import Runner, Unreachable
from lab_commons.hpc.config import Config
from lab_commons.hpc.grants import Machine
from lab_commons.hpc.jobs import Reach, grant_of

__all__ = ['IntentUnsettled', 'SubmitHeld', 'find_jobs', 'held', 'intent_path', 'journal', 'settle', 'token']


class SubmitHeld(ValueError):
    """Another submit of the same job file holds its lock."""


class IntentUnsettled(ValueError):
    """An earlier submit's intent is only partly found in Slurm, or was made for another key."""


def _beside(config: Config, suffix: str) -> Path:
    if config.source is None:
        msg = 'a submission is recorded next to its job file; this config was not loaded from one'
        raise ValueError(msg)
    return config.source.with_suffix(suffix)


def intent_path(config: Config) -> Path:
    """``<job>.intent.json``: the submission in flight, written before its first ``sbatch``."""
    return _beside(config, '.intent.json')


def token() -> str:
    """A fresh submission token: 8 hex digits, carried in each array's Slurm job name."""
    return secrets.token_hex(4)


@contextlib.contextmanager
def held(config: Config) -> Iterator[None]:
    """Hold ``<job>.submission.lock`` for one submit; a held lock is :class:`SubmitHeld`, naming its holder."""
    lock = _beside(config, '.submission.lock')
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        holder = lock.read_text(encoding='utf-8').strip() if lock.exists() else '?'
        msg = (
            f'another submit of {config.source} holds {lock} ({holder}) -- one cold submit at a time, so no job is '
            'submitted twice; wait for it to end. A holder that died leaves its intent: once its process is gone, '
            'remove the lock and submit again, which settles that intent first'
        )
        raise SubmitHeld(msg) from None
    try:
        os.write(fd, f'pid {os.getpid()} since {time.strftime("%Y-%m-%dT%H:%M:%S")}'.encode())
        os.close(fd)
        yield
    finally:
        lock.unlink(missing_ok=True)


def find_jobs(run: Runner, name: str) -> list[str]:
    """The job ids Slurm knows by *name*, queued (``squeue``) or in accounting (``sacct``), in first-seen order."""
    quoted = shlex.quote(name)
    out = run(
        f'squeue -h -n {quoted} -o %i 2>/dev/null; sacct -n -X -P --name {quoted} -o JobID 2>/dev/null; true', None
    )
    ids = [word.split('_')[0].split('[')[0] for word in out.split()]
    return list(dict.fromkeys(i for i in ids if i.isdigit()))


def _adopted(placements: list[dict[str, Any]], machine: Machine, reach: Reach) -> list[dict[str, Any]]:
    """*placements* whose jobs Slurm knows: those recorded with ids, and those found by their intent name."""
    found = []
    for placement in placements:
        if not placement['job_ids'] and placement.get('name'):
            try:
                placement['job_ids'] = find_jobs(reach(grant_of(placement, machine)), placement['name'])
            except Unreachable as silent:
                msg = f'the intent of {placement["grant"]} cannot be looked up: {silent}; submit again later'
                raise IntentUnsettled(msg) from silent
        if placement['job_ids']:
            found.append(placement)
    return found


def settle(
    config: Config,
    key: dict[str, Any] | None,
    machine: Machine,
    reach: Reach,
    save: Callable[[dict[str, Any]], None],
) -> dict[str, Any] | None:
    """Settle an earlier submit's intent: the adopted record (saved), or ``None`` when no intent or nothing ran.

    *key* is the submit's own (``None`` from ``retry``, which settles whatever is there).

    Raises:
        IntentUnsettled: the intent was made for another key, or only part of it is in Slurm.

    """
    path = intent_path(config)
    if not path.exists():
        return None
    intent = json.loads(path.read_text(encoding='utf-8'))
    record = intent['record']
    if not record['placements']:
        # Nothing was placed, so no job of it can exist, whatever key it was made for: a submit that
        # died before its first placement (e.g. the artifact failed to build) never blocks the next.
        # Its own door ("submit that again") could not settle it once the failure was the sha itself.
        path.unlink()
        return None
    if key is not None and intent['key'] != key:
        msg = f'{path} holds an unfinished submit of {intent["key"]}, not {key}: submit that again to settle it first'
        raise IntentUnsettled(msg)
    found = _adopted(record['placements'], machine, reach)
    if not found:
        path.unlink()
        return None
    covered = sum(stop - start for p in found for start, stop in [p['items']])
    record['placements'] = found
    save(record)
    path.unlink()
    if covered < intent['key']['items']:
        names = ', '.join(f'{p["grant"]} items {p["items"][0]}-{p["items"][1]} (job {p["job_ids"][0]})' for p in found)
        msg = (
            f'an earlier submit died part way: adopted {names} into the record; the other '
            f'{intent["key"]["items"] - covered} item(s) were never submitted -- status, gather or cancel the '
            'adopted part, then submit the rest'
        )
        raise IntentUnsettled(msg)
    return record


def journal(config: Config, key: dict[str, Any], tok: str, stamp: str, selected: list[int] | None) -> Callable:
    """What :func:`lab_commons.hpc.jobs.submit_job` hands each placement list to: the intent, written durably."""
    path = intent_path(config)

    def write(placements: list[dict[str, Any]]) -> None:
        record = {'stamp': stamp, 'sha': config.job.sha, 'selected': selected, 'placements': placements, 'moved': []}
        durable_text(path, json.dumps({'key': key, 'token': tok, 'record': record}, indent=2))

    write([])
    return write
