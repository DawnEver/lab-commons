"""WHAT COULD BE FREED ON ONE VOLUME: the family's regenerable holders that live there, measured, each with its door.

A floor refusal that names holders on ANOTHER volume teaches the wrong remedy (measured 2026-12-01: a host's ledger
volume was below the floor, the refusal spoke of worktree venvs and scratch trees, those lived on a second volume
with 664 GiB free, and pruning them freed 4 GiB where nothing was short). So the holders are CANDIDATES first
(:func:`candidates`: the uv cache, the temp directory, the machine home beside the ledger, the checkout's storage
kinds, and every worktree's build caches, :func:`worktree_caches`), kept only when they sit on the volume that is
short (:func:`on`), and MEASURED within a bound (:func:`size`): a refusal may take seconds, never minutes, so a walk
cut short says "at least".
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

__all__ = [
    'BUDGET_S',
    'BUILD_CACHES',
    'CLEAN_DOOR',
    'SHOWN',
    'Holder',
    'candidates',
    'named',
    'on',
    'size',
    'uv_cache',
    'worktree_caches',
]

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

#: The command that frees a build cache, admitted by the floor (:data:`lab_commons.box.disk.FREES`); ``{cache}``: its
#: path. The refusal quotes it behind the family's boxed cargo door, as text: lab-commons never launches dev-lab.
CLEAN_DOOR: Final = 'cargo clean --target-dir {cache}'
_OWN_BUILD_DOOR: Final = (
    'your own worktree: `python -m dev_lab.dev.cargobox -- ' + CLEAN_DOOR + '` (the floor admits it, the next build '
    'regenerates it)'
)
_OTHER_BUILD_DOOR: Final = (
    'another worktree: `python -m dev_lab.dev.cargobox -- '
    + CLEAN_DOOR
    + '` run in {owner}, only when no process of that worktree is live -- a live '
    "worktree's target is never cleaned by someone else, ask its owner; or reclaim the worktree once its branch lands "
    '(`python -m dev_lab.dev.reclaimrun --root <main checkout>`)'
)

#: The build caches under each worktree, relative to it: cargo's target-dir (B60, measured 2026-12-10: sibling
#: worktrees' ``output/cache/cargo`` filled a checkout volume, tens of GiB each) and the ``build`` kind's default.
BUILD_CACHES: Final = ('output/cache/cargo', 'target')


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
    return found + worktree_caches(tree)


def _common_dir(tree: Path) -> Path | None:
    """The git common dir of *tree*, read from git's own files (a ``.git`` dir, or a worktree's ``gitdir:`` file)."""
    dot = tree / '.git'
    if dot.is_dir():
        return dot
    try:
        meta = Path(dot.read_text(encoding='utf-8').strip().removeprefix('gitdir:').strip())
        common = (meta / 'commondir').read_text(encoding='utf-8').strip()
    except OSError:
        return None
    return (meta / common).resolve()


def _branch(head: Path) -> str:
    """The branch a ``HEAD`` file names, else its detached commit, short; ``'?'`` when unreadable."""
    try:
        text = head.read_text(encoding='utf-8').strip()
    except OSError:
        return '?'
    return text.removeprefix('ref: refs/heads/') if text.startswith('ref: ') else f'detached {text[:12]}'


def worktree_caches(tree: Path) -> list[Holder]:
    """Every existing :data:`BUILD_CACHES` directory of every worktree of *tree*'s repository, naming its owner.

    The worktrees are git's (the main checkout, and each ``<common dir>/worktrees/<id>`` whose ``gitdir`` names
    one): the holder says the worktree's path and the branch it holds, so the refusal names whose cache it is, and
    a door the floor admits (:data:`CLEAN_DOOR`): the caller's own worktree cleans as is, another only when no
    process of it is live.
    """
    common = _common_dir(tree)
    if common is None:
        return []
    owners = [(common.parent, _branch(common / 'HEAD'))]
    meta = common / 'worktrees'
    for one in sorted(meta.iterdir()) if meta.is_dir() else ():
        try:
            owners.append((Path((one / 'gitdir').read_text(encoding='utf-8').strip()).parent, _branch(one / 'HEAD')))
        except OSError:
            continue
    holding = [owner for owner, _ in owners if owner == tree or owner in tree.parents]
    mine = max(holding, key=lambda owner: len(owner.parts), default=None)  # the innermost: a worktree in main's
    return [
        Holder(
            f'the build cache {cache} of worktree {owner.as_posix()} (branch {branch})',
            owner / cache,
            (_OWN_BUILD_DOOR if owner == mine else _OTHER_BUILD_DOOR).format(cache=owner / cache, owner=owner),
        )
        for owner, branch in owners
        for cache in BUILD_CACHES
        if (owner / cache).is_dir()
    ]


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
