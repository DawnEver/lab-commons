"""WHAT COULD BE FREED ON ONE VOLUME: the family's regenerable holders that live there, measured, each with its door.

A floor refusal that names holders on ANOTHER volume teaches the wrong remedy (measured 2026-12-01: a host's ledger
volume was below the floor, the refusal spoke of worktree venvs and scratch trees, those lived on a second volume
with 664 GiB free, and pruning them freed 4 GiB where nothing was short). So the holders are CANDIDATES first
(:func:`candidates`: the uv cache, the temp directory, the machine home beside the ledger, the checkout's storage
kinds), kept only when they sit on the volume that is short (:func:`on`), and MEASURED within a bound
(:func:`size`): a refusal may take seconds, never minutes, so a walk cut short says "at least".
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from lab_commons import hostenv, storage

__all__ = ['BUDGET_S', 'SHOWN', 'Holder', 'candidates', 'named', 'on', 'size', 'uv_cache']

#: Seconds one holder's walk may take before its size is reported as "at least".
BUDGET_S: float = 2.0
#: How many holders a refusal names, largest first.
SHOWN: Final = 4

_GIB: Final = 1024**3

_UV_DOOR: Final = (
    '`uv cache prune` drops what no environment links (no family door prunes it on demand: a door is missing), '
    'or set UV_CACHE_DIR to a directory on another volume'
)
_TEMP_DOOR: Final = '`python -m dev_lab.dev.tmpsweep --apply` removes the aged entries of the family there'
_HOME_DOOR: Final = 'the machine home beside the ledger; each directory is pruned by the tool that wrote it'
_KIND_DOOR: Final = (
    'regenerable: prune it through its owner (old environments: `python -m dev_lab.dev.venvprune --apply`; a '
    'stale worktree; run output)'
)


@dataclass(frozen=True)
class Holder:
    """One regenerable holder: what it is, where it lives, and the door that frees space in it."""

    name: str
    path: Path
    door: str


def uv_cache(host: hostenv.Host, platform: str = sys.platform) -> Path:
    """Where uv keeps its cache on *host*: ``UV_CACHE_DIR``, else uv's own default for *platform*."""
    if host.uv_cache_dir:
        return Path(host.uv_cache_dir).expanduser()
    if platform == 'win32':
        return Path(host.local_appdata or Path.home() / 'AppData' / 'Local') / 'uv' / 'cache'
    return Path(host.xdg_cache_home or Path.home() / '.cache') / 'uv'


def candidates(ledger: Path, tree: Path, host: hostenv.Host | None = None) -> list[Holder]:
    """Every holder the family knows, wherever it lives: the caller keeps those on the short volume (:func:`on`).

    *ledger* is the box ledger file (its grandparent is the machine home), *tree* the directory the run works in,
    *host* the host facts (default: this process's :func:`lab_commons.hostenv.context`).
    """
    facts = hostenv.context() if host is None else host
    found = [
        Holder('the uv cache', uv_cache(facts), _UV_DOOR),
        Holder('the temp directory', Path(tempfile.gettempdir()), _TEMP_DOOR),
    ]
    home = ledger.parent.parent
    if home.is_dir():
        found += [Holder(f'{home.name}/{one.name}', one, _HOME_DOOR) for one in sorted(home.iterdir()) if one.is_dir()]
    for kind, default in storage.KINDS.items():
        if default is not None:
            found.append(Holder(f"the checkout's {kind}", tree / default, _KIND_DOOR))
    return found


def on(holders: list[Holder], device: int, device_of: Callable[[Path], int | None]) -> list[Holder]:
    """The *holders* that exist and live on *device*: a holder on another volume is never named."""
    return [one for one in holders if one.path.is_dir() and device_of(one.path) == device]


def size(path: Path, budget_s: float = BUDGET_S, clock: Callable[[], float] = time.monotonic) -> tuple[int, bool]:
    """``(bytes under *path*, whether the walk finished)``: cut at *budget_s*, links never followed."""
    total, ends, pending = 0, clock() + budget_s, [path]
    while pending:
        if clock() > ends:
            return total, False
        try:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
        except OSError:
            continue
    return total, True


def _sized(count: int) -> str:
    return f'{count / _GIB:.2f} GiB' if count >= _GIB else f'{count / 1024**2:.1f} MiB'


def named(holders: list[Holder], *, budget_s: float | None = None) -> str:
    """The largest :data:`SHOWN` of *holders*, measured: ``<name> <path> holds <size> -- <door>`` each.

    *budget_s* bounds each walk (:data:`BUDGET_S` when ``None``, read at the call).
    """
    bound = BUDGET_S if budget_s is None else budget_s
    measured = sorted(((*size(one.path, bound), one) for one in holders), key=lambda row: -row[0])
    lines = [
        f'{one.name} {one.path} holds {"" if whole else "at least "}{_sized(count)} -- {one.door}'
        for count, whole, one in measured[:SHOWN]
        if count
    ]
    return '; '.join(lines)
