"""DISK IS SUPPLY TOO: the box refuses a run whose volumes cannot keep the machine's free-space floor (D54).

The box admits on cpu, memory, seats and devices; a run also WRITES, and a full volume blocks every session that
shares it (WS2, 2026-11-01: D: down to 0.1 MB, nothing warned). The bound is the ONE machine floor every cache
already keeps (:func:`lab_commons.storage.free_floor`, ``[storage] free_floor``, default "50 GiB" and at
most a tenth of the volume; capped by a
declared quota, :mod:`lab_commons.headroom`) -- never a second constant.

THE FLOOR IS MEASURED ON THE VOLUME THE RUN WRITES (ruling 2026-12-01, from the family text "a regenerable cache is
bounded by a free-space floor on ITS volume"): the working directory's -- a checkout's output and environment --
and any further path the caller says the run fills (a package cache). THE STATE VOLUME IS JUDGED FOR WHAT STATE
NEEDS: the ledger is a database, not a cache, so its volume keeps :data:`STATE_NEED`, never the cache floor
(measured 2026-12-01: a host whose ledger volume stood at 50.0 GiB refused every run, while the volume its runs
wrote had 664 GiB free). A state volume a run also writes keeps the larger, the cache floor.

:func:`verdict` measures them (:func:`volumes`: one per device, each remembering WHICH of the run's paths put it
there) and answers ``(refusal, warning)``:

* below its floor -> a refusal naming the volume and why the run touches it, its free space and its shortfall to the
  byte (two numbers that round alike are still told apart), the floor and who declares it (:func:`declarer`), and
  the largest regenerable holders ON THAT VOLUME, measured, each with its door
  (:mod:`lab_commons.box.reclaimable`) -- never a holder on another volume;
* a written volume below the WATERMARK -- twice the floor, derived so the machine declares one fact, but never past
  halfway from the floor to the volume's size (:func:`watermark`; forge-a1 2026-12-10: a 96 GiB volume under a
  100 GiB watermark warned at every admission forever) -- a warning,
  still admitted, which names the volume and the floor's declarer and measures no holder (said at every admission);
* else nothing.

A DOOR THAT ONLY FREES SPACE IS NEVER REFUSED BY THE FLOOR (:data:`FREES`, :func:`frees`; measured 2026-12-16: a
workstation at 49 GiB of a 50 GiB floor named ``cargo clean`` as the door for a 6.2 GiB target, and the boxed
``cargo clean`` was refused by that same floor -- the wall blocked its own exit). A command is classified by what
it does, against the one allow-list here, never by string matching at its callers.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Final

from lab_commons import config, storage
from lab_commons.box import reclaimable
from lab_commons.compute.floor import measure, total_bytes
from lab_commons.headroom import Floor

__all__ = [
    'FREES',
    'LEDGER',
    'STATE_NEED',
    'TREE',
    'WATERMARK',
    'declarer',
    'device_of',
    'frees',
    'total_bytes',
    'verdict',
    'volumes',
    'watermark',
]

#: The warning starts at this multiple of the floor: one declared fact, the watermark derived from it.
WATERMARK: Final = 2

_GIB: Final = 1024**3

#: What the STATE volume keeps free, in bytes: 1 GiB. The ledger and its write-ahead journal are megabytes; a
#: gibibyte is room for them and the rest of ``state/`` to be written whole, so no admission dies mid-transaction on
#: a full disk. It is a database's need, not a cache's floor, and no run fills that volume through the box.
STATE_NEED: Final = 1 * _GIB

#: The role a run's path plays, as the caller names it: the ledger's volume and the working directory's.
LEDGER: Final = 'the box ledger'
TREE: Final = 'the working directory'

#: The commands that only FREE space, as ``(program, *leading words)``: the floor admits each (:func:`frees`).
FREES: Final = (
    ('cargo', 'clean'),
    ('uv', 'cache', 'prune'),
    ('uv', 'cache', 'clean'),
    ('python', 'dev_lab.dev.venvprune'),
    ('python', 'dev_lab.dev.tmpsweep'),
)

_STATE_DECLARER: Final = (
    "the state's own need, lab_commons.box.disk.STATE_NEED: a database and its journal, never the cache floor"
)


def device_of(path: Path) -> int | None:
    """The device holding *path* (its nearest existing parent's); ``None`` when nothing of it exists."""
    here = next((one for one in (path, *path.parents) if one.exists()), None)
    return None if here is None else here.stat().st_dev


def volumes(paths: Mapping[str, Path], device: Callable[[Path], int | None] = device_of) -> list[tuple[Path, str]]:
    """*paths* (role -> path) reduced to one ``(existing path, the roles on it)`` per device, in order."""
    found: dict[int, tuple[Path, list[str]]] = {}
    for role, path in paths.items():
        here = next((one for one in (path, *path.parents) if one.exists()), None)
        where = device(path)
        if here is None or where is None:
            continue
        found.setdefault(where, (here, []))[1].append(f'{role} {path}')
    return [(here, ' and '.join(roles)) for here, roles in found.values()]


def frees(argv: Sequence[str]) -> bool:
    """Whether *argv* only frees space (:data:`FREES`): its program's stem and its leading non-option words.

    A ``python`` program counts only through ``-m <module>``; a ``cargo +toolchain`` skips the toolchain.
    """
    if not argv:
        return False
    stem = Path(argv[0]).name.lower().removesuffix('.exe')
    program = 'python' if stem.startswith('python') else stem
    rest = list(argv[1:])
    if program == 'python':
        rest = rest[rest.index('-m') + 1 :] if '-m' in rest else []
    words = [one for one in rest if not one.startswith(('-', '+'))]
    return any(program == row[0] and words[: len(row) - 1] == list(row[1:]) for row in FREES)


def watermark(floor: int, total: int) -> int:
    """Where a volume of *total* bytes starts warning: :data:`WATERMARK` x *floor*, capped halfway to *total*."""
    return min(WATERMARK * floor, floor + max(total - floor, 0) // 2)


def _exact(count: int) -> str:
    return f'{count / _GIB:.3f} GiB ({count} bytes)'


def declarer() -> str:
    """Who declares the floor: ``[storage] free_floor`` of the machine file, or its default when undeclared."""
    where = config.config_path()
    try:
        declared = config.machine().get(storage.TABLE, {}).get('free_floor')
    except OSError, ValueError:
        declared = None
    said = (
        f'declared {declared!r}'
        if declared is not None
        else 'undeclared there, so the default "50 GiB", at most a tenth of the volume'
    )
    return f'[{storage.TABLE}] free_floor of the machine file {where} ({said})'


def verdict(
    writes: Mapping[str, Path],
    floor: Floor,
    *,
    state: Path | None = None,
    device: Callable[[Path], int | None] = device_of,
    size: Callable[[Path], int] = total_bytes,
    budget_s: float | None = None,
) -> tuple[str | None, str | None]:
    """``(refusal, warning)`` for a run whose *writes* (role -> path) keep *floor*; each ``None`` when clear.

    *state* is the ledger file: its volume keeps :data:`STATE_NEED`, unless the run writes there too (the floor).
    """
    ledger, tree = state or next(iter(writes.values())), writes.get(TREE, next(iter(writes.values())))

    def refusal(volume: Path, where: str, free: int, need: int, *, counted: str, who: str) -> str:
        short = f'{_exact(need - free)} short of' if free < need else 'its file count under'
        on_it = reclaimable.on(reclaimable.candidates(ledger, tree), device(volume) or 0, device)
        held = reclaimable.named(on_it, budget_s=budget_s)
        freeing = (
            f'The largest regenerable holders ON THAT VOLUME: {held}'
            if held
            else 'No regenerable holder of the family lives on that volume: what fills it is outside its trees'
        )
        return (
            f'{where} has {_exact(free)} free{counted}, {short} the floor {_exact(need)} -- the floor is {who}. '
            f'{freeing}. Freeing space on another volume changes nothing here.'
        )

    warnings: list[str] = []
    written = {device(volume) for volume, _roles in volumes(writes, device)}
    for volume, roles in volumes(writes, device):
        free, files = measure(volume, floor)
        where = f'the volume of {volume} (holding {roles})'
        total = size(volume)
        need = floor.on(total)
        if free < need or (files is not None and files[1] < files[0]):
            counted = f', {files[1]} files left of a {files[0]}-file floor' if files else ''
            return refusal(volume, where, free, need, counted=counted, who=declarer()), None
        mark = watermark(need, total)
        if free < mark:
            warnings.append(f'{where} has {_exact(free)} free, under the watermark {_exact(mark)}')
    for volume, roles in volumes({LEDGER: state} if state is not None else {}, device):
        free, _files = measure(volume, Floor(bytes=STATE_NEED))
        if device(volume) not in written and free < STATE_NEED:
            where = f'the volume of {volume} (holding {roles})'
            return refusal(volume, where, free, STATE_NEED, counted='', who=_STATE_DECLARER), None
    if not warnings:
        return None, None
    return None, '; '.join(warnings) + f' -- free space on that volume; the floor is {declarer()}'
