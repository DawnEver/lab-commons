"""THE RESULT STORE -- a unit's outputs, content-addressed by its unit hash; the first result wins (D16, D18, D19).

TWO TIERS, ONE RULE. The LOCAL tier is a directory per unit hash (``<root>/<hh>/<unit hash>/``: the declared
output files and ``record.json``), installed by ONE atomic rename of a fully written staging directory, so a
crash leaves the whole result or none. The SHARED tier is whatever :class:`SharedTier` the caller hands in --
the forge's (:class:`dev_lab.dev.forgeunit.ForgeResults`), whose writes go through the durable outbox.

THE FIRST RESULT FOR A UNIT HASH WINS. Units are deterministic, so a duplicate run (a lost lease, a partition)
wastes time but cannot corrupt: an identical later result is dropped, and a DIFFERING one raises
:class:`Nondeterministic` -- non-determinism found, which the shared tier also sounds as an alarm.

A LOCAL-ONLY RESULT (a unit of a dirty tree) NEVER LEAVES THE BOX: it is never posted, and the hash it is keyed
by -- which carries the diff hash -- is one no other host can ask for.

FILES ARE THE PAYLOAD. :meth:`ResultStore.put_files` stages named files (bytes, or a path copied) and puts them
like any result, its ``result_hash`` derived from their sha256s, so first-wins and :class:`Nondeterministic`
compare content; :attr:`Result.files` names them in the local tier. A result FETCHED from the shared tier is
re-hashed before it installs: outputs that do not hash to their record raise :class:`ArrivalMismatch` and
nothing installs. A tier declares ``max_bytes`` (its upload limit; ``None``: none). A shareable result over it
installs locally and raises :class:`TooLarge` -- it is never truncated, and never sent anywhere else: run output
stays on the box that made it (user ruling 2026-11-30; the large-object path that moved such files to a remote is
retired with the run store).

A STAGING DIRECTORY NAMES ITS OWNER (host, pid, creation stamp), and the first one a process takes from a store removes
those of processes of this host that are gone: a run killed in the middle of a put leaves its directory, and nothing
else ever came for it. One whose owner lives, sits on another host or cannot be read from its name is left alone.

A TOMBSTONE INVALIDATES AND FREES. :meth:`ResultStore.invalidate` writes a :class:`Tombstone` naming the reason (and
the buried result's hash) to ``<root>/<hh>/<unit hash>.graves/<generation>/`` and removes the live result's bytes --
a dropped result is regenerable, so its bytes are never kept (runtime-execution B119: a drop that kept them grew
lane stores past 100 GB). The removal renames the result out of place first, retrying a foreign handle's Windows
refusal per :data:`INSTALL_BACKOFF_S`, so a crash never leaves half of it. A later get answers
the tombstone (a miss with its reason) until a new result is put. Each tombstone opens the next GENERATION and
first-wins holds per generation, so the re-put after it is a new result, not a non-determinism. The shared tier
carries the tombstones (``bury`` / ``graves``) and posts per generation, and every get, put and invalidate first
applies the tier's graves this host has not seen -- an invalidation on one host is seen on all.

THE LOCAL TIER IS A CACHE BOUNDED BY ITS VOLUME'S FREE-SPACE FLOOR (``free_floor``; ``None``: unbounded;
D54). Every hit -- a local get, an arrival from the shared tier, a put -- stamps the result's recency; after each
install :func:`lab_commons.compute.floor.keep` evicts the least recently hit results -- those a vendor program computed
(``Record.program``) after every other, since they need its license to compute again -- never the one just installed
and never a REFERENCE whose only copy is here -- a unit hash the caller pins (``references``: the rows of its
``references.lock`` / ``baselines.lock``) that the shared tier does not hold (local-only, no shared tier, or over its
``max_bytes`` so never posted) -- until the volume keeps the floor free. Any other result, local-only included, is
reproducible and stays evictable. If the floor cannot hold, the install is undone and refused
(:class:`~lab_commons.compute.floor.BelowFloor`), naming the protected references and their door: free space, or
publish them. Eviction removes a live copy only (renamed out of place first, so
a crash never leaves half a result): an evicted unit is a miss here and a shareable one comes back from the shared
tier; graves (tombstones only) are never evicted. The floor is the caller's -- the machine's ``[storage] free_floor``
(:func:`lab_commons.storage.free_floor`, quota included) -- never a value in this module. ``cap_bytes`` is retired.

EVERY LOOKUP IS LOGGED, AND A MISS SAYS WHY (v1 ruling D125 F3). :meth:`ResultStore.lookup` asks for a UNIT, not a
bare hash, so the store learns the unit's facts (its Identity's encoding, kept under ``<root>/.facts/``: a
regenerable diagnostic, written whole but unfsynced, and read once per process per lineage). Each lookup
appends one JSONL line to ``<root>/`` :data:`LOOKUPS` with OpenTelemetry-style names (``event.name``,
``cache.result``, ``cache.key``, ``cache.tier``, ``code.function``); a miss carries ``cache.miss.reason`` -- ``new``
(no unit of this engine and entry seen), ``changed`` with ``cache.miss.changed`` (the facts that differ from the
nearest seen unit of the same engine and entry: ``version``, ``files.<name>``, ``params.<name>``), ``invalidated``
with the tombstone's reason as ``cache.miss.detail``, or ``absent`` (this unit was seen, but no result is here: never
stored, or evicted). A hit rate is then a count over this file (read back by
:meth:`ResultStore.lookups`), never a second ledger.

THE LIVE RESULTS ARE LISTED BY ONE PUBLIC, READ-ONLY WALK. :meth:`ResultStore.records` yields each live local
:class:`Result` (key: ``record.unit_hash``; its directory and :class:`Record`), never a grave or staging directory;
eviction sizes the same walk, so a consumer never globs ``<root>/*/*/record.json`` itself.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
import socket
import time
from collections.abc import Collection, Iterator, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Protocol

from lab_commons.compute import floor
from lab_commons.compute.durable import atomic_write, durable_write
from lab_commons.compute.unit import Unit, content_hash
from lab_commons.headroom import Floor
from lab_commons.liveness import creation_stamp, still_the_same_process
from lab_commons.outcomes.identity import canonical

__all__ = [
    'INSTALL_BACKOFF_S',
    'LOOKUPS',
    'RECORD',
    'TOMBSTONE',
    'ArrivalMismatch',
    'Nondeterministic',
    'Record',
    'Ref',
    'Result',
    'ResultStore',
    'SharedTier',
    'Tombstone',
    'TooLarge',
    'result_hash',
]

#: The lookup log's file name under the store root: one JSONL line per :meth:`ResultStore.lookup`.
LOOKUPS: Final = 'lookups.jsonl'
#: How often :meth:`ResultStore.facts` reads a file another thread is installing, and the wait between reads (s).
_FACTS_READS: Final = 5
_FACTS_READ_WAIT = 0.05
#: Where the store keeps each looked-up unit's facts, by engine-and-entry lineage, to name what a miss changed.
_FACTS: Final = '.facts'
#: Each lineage directory's facts as last read in this process, with the directory mtime they were read at: a
#: miss compares against them without reopening every seen unit's file, and any write to the directory (here or by
#: another process) moves its mtime and so rereads it.
_SEEN: dict[Path, tuple[int, dict[str, dict[str, object]]]] = {}

#: The record's file name inside a result directory; never an output name.
RECORD: Final = 'record.json'
#: A grave's tombstone file name, beside the buried result's ``result/`` directory.
TOMBSTONE: Final = 'tombstone.json'
#: The waits, in seconds, before each retry of an install rename that a foreign handle refused: Windows denies a
#: directory rename (WinError 5 / 32) while an indexer, a scanner or a just-exited child holds a handle inside it,
#: and that hold is transient. Six retries, 7.75 s of waiting in total, then the refusal is raised.
INSTALL_BACKOFF_S: Final = (0.25, 0.5, 1.0, 1.0, 2.0, 3.0)


class Nondeterministic(RuntimeError):
    """One unit hash, two different results: the first stands; the message names both."""


class ArrivalMismatch(ValueError):
    """A result fetched from the shared tier whose outputs do not hash to its record: refused, nothing installed."""


class TooLarge(ValueError):
    """A shareable result over the shared tier's upload limit: installed locally, never posted, never truncated."""

    def __init__(self, result: Result, size: int, limit: int) -> None:
        """*result* weighs *size* bytes against the tier's *limit*."""
        self.result, self.size, self.limit = result, size, limit
        super().__init__(
            f'unit {result.record.unit_hash[:16]}: result is {size} bytes, over the shared tier limit of {limit} '
            f'bytes; it is kept locally at {result.path} and not shared'
        )


@dataclass(frozen=True)
class Record:
    """What computed a result, where and when -- and the hash of the outputs it made."""

    unit_hash: str
    engine: str
    version: str
    environment: str
    host: str
    started: str
    finished: str
    result_hash: str
    local_only: bool
    #: The vendor program that computed the result (D613); ``None``: none, and the key is omitted so a record
    #: without one keeps its canonical bytes.
    program: str | None = None

    def to_bytes(self) -> bytes:
        """The record as canonical JSON; an absent ``program`` is omitted, not written as null."""
        fields = asdict(self)
        if fields['program'] is None:
            del fields['program']
        return canonical(fields)

    @classmethod
    def read(cls, path: Path) -> Record:
        """The record written at *path*."""
        return cls(**json.loads(path.read_text(encoding='utf-8')))


@dataclass(frozen=True)
class Result:
    """One installed result: its directory and its record."""

    path: Path
    record: Record

    def output(self, name: str) -> Path:
        """The output file *name*."""
        return self.path / name

    @property
    def files(self) -> dict[str, Path]:
        """Every output, by name, in this tier."""
        return {one.name: one for one in sorted(self.path.iterdir()) if one.name != RECORD}


@dataclass(frozen=True)
class Tombstone:
    """Generation *generation* of *unit_hash* is invalidated: its result (*result_hash*; ``''``: none) and why."""

    unit_hash: str
    generation: int
    result_hash: str
    reason: str
    host: str
    when: str

    def to_bytes(self) -> bytes:
        """The tombstone as canonical JSON."""
        return canonical(asdict(self))

    @classmethod
    def read(cls, path: Path) -> Tombstone:
        """The tombstone written at *path*."""
        return cls(**json.loads(path.read_text(encoding='utf-8')))


def result_hash(directory: Path, outputs: tuple[str, ...]) -> str:
    """The hash of the *outputs* in *directory*, by content."""
    return _digests_hash({name: content_hash(directory / name) for name in outputs})


def _digests_hash(digests: Mapping[str, str]) -> str:
    """:func:`result_hash` over each output's sha256 already in hand (name -> hex digest)."""
    return hashlib.sha256(canonical(dict(digests))).hexdigest()


#: Between the parts of a staging directory's name; no host name holds it.
_PART: Final = '~'


def _owner() -> str:
    """The calling process as a staging directory names it: host, pid, creation stamp (empty where the box has none)."""
    stamp = creation_stamp(os.getpid())
    return _PART.join((socket.gethostname(), str(os.getpid()), '' if stamp is None else str(stamp)))


def _abandoned(home: Path) -> list[Path]:
    """The staging directories in *home* whose owner, a process of this host, is gone."""
    here = socket.gethostname()
    found: list[Path] = []
    for held in home.iterdir() if home.is_dir() else ():
        match held.name.split(_PART):
            case [host, pid, stamp, _] if host == here and pid.isdigit():
                if not still_the_same_process(int(pid), int(stamp) if stamp.isdigit() else None):
                    found.append(held)
            case _:
                pass
    return found


class SharedTier(Protocol):
    """The tier every host reads: results per generation, and the tombstones that close generations."""

    #: The largest result, in bytes, the tier uploads; ``None``: no limit.
    max_bytes: int | None

    def fetch(self, unit_hash: str, generation: int, dest: Path) -> Path | None:
        """Download *generation*'s first result for *unit_hash* into *dest* (outputs + record); ``None``: none."""

    def post(self, result: Result, generation: int) -> None:
        """Post *result* as *generation*'s: an identical one there is a no-op, a differing one Nondeterministic."""

    def bury(self, tombstone: Tombstone) -> None:
        """Post *tombstone*; one already there for its generation is a no-op."""

    def graves(self, unit_hash: str) -> tuple[Tombstone, ...]:
        """Every tombstone posted for *unit_hash*, by generation."""


@dataclass(frozen=True)
class Ref:
    """One file kept in a remote store: which store, its key there, its size and its sha256."""

    backend: str
    ref: str
    bytes: int
    sha256: str

    def to_bytes(self) -> bytes:
        """The ref as canonical JSON."""
        return canonical(asdict(self))

    @classmethod
    def read(cls, path: Path) -> Ref:
        """The ref written at *path*."""
        return cls(**json.loads(path.read_text(encoding='utf-8')))


class ResultStore:
    """The local tier at *root*, backed by *shared* (none: this host's results only)."""

    def __init__(
        self,
        root: Path,
        shared: SharedTier | None = None,
        *,
        free_floor: Floor | None = None,
        references: Collection[str] = (),
        **retired: object,
    ) -> None:
        """Results under *root*; *shared* is asked for a miss and handed every shareable put.

        *free_floor* is what the store's volume (and quota) keeps free (``None``: unbounded); under it, the least
        recently hit results go -- never a unit hash in *references* (pinned by the caller's lock) whose only copy
        is here.
        """
        if retired:
            name = min(retired)
            msg = f'ResultStore() got an unexpected keyword argument {name!r}'
            if name == 'cap_bytes':
                msg = (
                    "cap_bytes is retired (D54): a cache is bounded by its volume's free-space floor -- pass "
                    'free_floor (lab_commons.storage.free_floor())'
                )
            if name == 'objects':
                msg = (
                    'objects is retired (user ruling 2026-11-30): a result over the shared tier limit is TooLarge '
                    'and stays on the box that made it -- run output is never uploaded to a remote'
                )
            raise TypeError(msg)
        self.root, self.shared, self.free_floor = root, shared, free_floor
        self.references = frozenset(references)
        self._clock = 0
        self._swept = False

    def path(self, unit_hash: str) -> Path:
        """Where *unit_hash*'s result lives here."""
        return self.root / unit_hash[:2] / unit_hash

    def staging(self) -> Path:
        """A fresh directory on the store's own filesystem, so an install is one rename; it names its owner."""
        home = self.root / '.staging'
        if not self._swept:
            self._swept = True
            for left in _abandoned(home):
                shutil.rmtree(left, ignore_errors=True)
        # The owner is one process already; a longer token would only spend the path Windows allows a file.
        staged = home / f'{_owner()}{_PART}{secrets.token_hex(4)}'
        staged.mkdir(parents=True)
        return staged

    def _local(self, unit_hash: str) -> Result | None:
        record = self.path(unit_hash) / RECORD
        return Result(record.parent, Record.read(record)) if record.is_file() else None

    def _graves(self, unit_hash: str) -> Path:
        return self.root / unit_hash[:2] / f'{unit_hash}.graves'

    def history(self, unit_hash: str) -> tuple[Tombstone, ...]:
        """Every tombstone here for *unit_hash*, by generation (each names the result hash it buried)."""
        graves = self._graves(unit_hash)
        found = sorted((int(g.name), g) for g in graves.iterdir() if g.name.isdigit()) if graves.is_dir() else []
        return tuple(Tombstone.read(grave / TOMBSTONE) for _, grave in found)

    def generation(self, unit_hash: str) -> int:
        """The generation a result for *unit_hash* is put in here: the number of tombstones before it."""
        return len(self.history(unit_hash))

    def _bury(self, tombstone: Tombstone) -> None:
        """Install *tombstone*'s grave (one rename) and free the live result it buries."""
        grave = self.staging()
        durable_write(grave / TOMBSTONE, tombstone.to_bytes())
        live = self.path(tombstone.unit_hash)
        if (live / RECORD).is_file():
            self._evict(live)
        target = self._graves(tombstone.unit_hash) / str(tombstone.generation)
        target.parent.mkdir(parents=True, exist_ok=True)
        grave.rename(target)

    def _sync(self, unit_hash: str) -> None:
        """Apply the shared tier's tombstones for *unit_hash* that this host has not seen."""
        if self.shared is None:
            return
        for tombstone in self.shared.graves(unit_hash):
            if tombstone.generation == self.generation(unit_hash):
                self._bury(tombstone)

    def get(self, unit_hash: str) -> Result | Tombstone | None:
        """The live result for *unit_hash*: this host's, else the shared tier's (verified, installed here).

        A miss is the latest :class:`Tombstone` when the unit was invalidated, else ``None``.

        Raises:
            ArrivalMismatch: the shared tier's outputs do not hash to their record.

        """
        self._sync(unit_hash)
        found = self._local(unit_hash)
        if found is not None:
            self._hit(found)
            return found
        return self._absent(unit_hash)

    def _absent(self, unit_hash: str) -> Result | Tombstone | None:
        """:meth:`get` for a unit already synced and not held here: the shared tier's result, else its tombstone."""
        generation = self.generation(unit_hash)
        if self.shared is not None:
            dest = self.staging()
            staged = self.shared.fetch(unit_hash, generation, dest)
            if staged is not None:
                return self._install(staged, self._arrived(unit_hash, staged))
            shutil.rmtree(dest, ignore_errors=True)
        return self.history(unit_hash)[-1] if generation else None

    def lookup(self, unit: Unit, files: Mapping[str, Path]) -> Result | Tombstone | None:
        """:meth:`get` for *unit* over its resolved input *files*, logged to :data:`LOOKUPS` with a miss's reason.

        Raises:
            ArrivalMismatch: the shared tier's outputs do not hash to their record.

        """
        identity = unit.identity(files)
        facts = json.loads(identity.canonical)
        self._sync(identity.key)
        held = self._local(identity.key)
        local = held is not None
        if held is not None:
            self._hit(held)
        found: Result | Tombstone | None = held if held is not None else self._absent(identity.key)
        line: dict[str, object] = {
            'timestamp': datetime.now(UTC).isoformat(timespec='milliseconds'),
            'event.name': 'cache.lookup',
            'cache.key': identity.key,
            'code.function': unit.entry,
            'engine.name': unit.engine.name,
            'engine.version': unit.version,
        }
        if isinstance(found, Result):
            line |= {'cache.result': 'hit', 'cache.tier': 'local' if local else 'shared'}
        else:
            line |= {'cache.result': 'miss', **self._why(identity.key, facts, found)}
        self._remember(identity.key, facts)
        with (self.root / LOOKUPS).open('a', encoding='utf-8') as log:
            log.write(json.dumps(line, sort_keys=True) + '\n')
        return found

    def facts(self, unit_hash: str) -> bytes | None:
        """The facts of the unit keyed *unit_hash* as this store keeps them: the canonical bytes its key hashes.

        Kept by :meth:`lookup` (``<root>/.facts/``); ``None`` when no lookup of that unit happened here, or the bytes no
        longer hash to *unit_hash*. They are written without fsync, so a power loss can leave ``None`` for a unit
        looked up before it: a caller proving what a unit declared (its inputs, a citation) looks the unit up again or
        refuses, and never sends a result onward without them. A file another thread is installing refuses a Windows
        reader for a moment: it is read again (:data:`_FACTS_READS`), never answered ``None``.

        Raises:
            PermissionError: the file stayed unreadable over every read.

        """
        for held in (self.root / _FACTS).glob(f'*/{unit_hash}.json'):
            data = _read_installed(held)
            if hashlib.sha256(data).hexdigest() == unit_hash:
                return data
        return None

    def _lineage(self, facts: Mapping[str, object]) -> Path:
        digest = hashlib.sha256(canonical([facts['engine'], facts['entry']])).hexdigest()
        return self.root / _FACTS / digest[:32]

    def _seen(self, lineage: Path) -> tuple[dict[str, dict[str, object]], bool]:
        """Every unit's facts seen in *lineage*, by unit hash, and whether every file could be read.

        A whole reading is kept for the process and reread when the directory's mtime moves. A file another thread
        is installing refuses a reader on Windows: it is left out, and the next lookup reads the lineage again. A file
        whose bytes do not hash to its name (cut by a power loss) is left out too, so :meth:`_remember` rewrites it.
        """
        try:
            stamp = lineage.stat().st_mtime_ns
        except FileNotFoundError:
            return {}, True
        cached = _SEEN.get(lineage)
        if cached is not None and cached[0] == stamp:
            return cached[1], True
        seen: dict[str, dict[str, object]] = {}
        whole = True
        for held in sorted(lineage.glob('*.json')):
            try:
                data = held.read_bytes()
            except PermissionError:
                whole = False
                continue
            # A file cut by a power loss (written without fsync) is left out, so the next lookup rewrites it whole.
            if hashlib.sha256(data).hexdigest() == held.stem:
                seen[held.stem] = json.loads(data)
        if whole:
            _SEEN[lineage] = (stamp, seen)
        return seen, whole

    def _remember(self, unit_hash: str, facts: Mapping[str, object]) -> None:
        """Keep *unit_hash*'s facts for a later miss to compare against, and for :meth:`facts` to read back.

        Written whole but not fsynced: a power loss costs one miss reason, and :meth:`facts` then answers ``None``,
        which its caller meets by looking the unit up again or refusing -- never by sending a result without them.
        """
        lineage = self._lineage(facts)
        seen, whole = self._seen(lineage)
        if unit_hash in seen:
            return
        held = lineage / f'{unit_hash}.json'
        try:
            atomic_write(held, canonical(facts))
        except PermissionError:
            # A concurrent lookup of the same unit (a point set's threads) installed the same bytes first and a
            # reader holds them open; the facts are the unit's, so theirs are ours. Any other refusal is raised.
            if not held.is_file():
                raise
        # A unit another process wrote between the read above and this stamp stays unseen until the directory next
        # moves: that can only name a farther unit in a miss reason, never change a result.
        if whole:
            _SEEN[lineage] = (lineage.stat().st_mtime_ns, {**seen, unit_hash: dict(facts)})

    def _why(self, unit_hash: str, facts: Mapping[str, object], found: Tombstone | None) -> dict[str, object]:
        """A miss's reason: invalidated, absent (seen before), changed (against the nearest seen unit), or new."""
        if isinstance(found, Tombstone):
            return {'cache.miss.reason': 'invalidated', 'cache.miss.detail': found.reason}
        seen, _ = self._seen(self._lineage(facts))
        if unit_hash in seen:
            return {'cache.miss.reason': 'absent'}
        if not seen:
            return {'cache.miss.reason': 'new'}
        changed = min((_changed(facts, other) for _, other in sorted(seen.items())), key=len)
        return {'cache.miss.reason': 'changed', 'cache.miss.changed': changed}

    def _arrived(self, unit_hash: str, staged: Path) -> Record:
        """The record of a fetched result whose outputs hash to it; else drop *staged* and refuse."""
        record = Record.read(staged / RECORD)
        got = result_hash(staged, tuple(sorted(one.name for one in staged.iterdir() if one.name != RECORD)))
        if record.unit_hash != unit_hash or got != record.result_hash:
            shutil.rmtree(staged, ignore_errors=True)
            msg = (
                f'unit {unit_hash[:16]}: the shared result arrived hashing {got[:16]} (record: unit '
                f'{record.unit_hash[:16]}, result {record.result_hash[:16]}); refused, nothing installed'
            )
            raise ArrivalMismatch(msg)
        return record

    def put(self, staged: Path, record: Record) -> Result:
        """Install the outputs in *staged* as *record*'s result, then share it unless it is local-only.

        Raises:
            Nondeterministic: a result with other outputs is already stored for the unit hash in this generation.
            TooLarge: shareable but over the shared tier's ``max_bytes``; installed here, not posted.

        """
        self._sync(record.unit_hash)
        durable_write(staged / RECORD, record.to_bytes())
        result = self._install(staged, record)
        if self.shared is not None and not record.local_only:
            limit = self.shared.max_bytes
            size = sum(one.stat().st_size for one in result.path.rglob('*') if one.is_file())
            if limit is None or size <= limit:
                self.shared.post(result, self.generation(record.unit_hash))
            else:
                raise TooLarge(result, size, limit)
        return result

    def put_files(self, files: Mapping[str, bytes | Path], record: Record) -> Result:
        """Put *files* (name -> bytes, or a file to copy) as *record*'s result; its ``result_hash`` is theirs.

        Raises:
            ValueError: a file name that is not one plain name, or is the record's.
            Nondeterministic: other files are already stored for the unit hash in this generation.
            TooLarge: as :meth:`put`.

        """
        for name in files:
            if name in {'', '.', '..', RECORD} or any(sep in name for sep in '/\\'):
                msg = f'file name {name!r}: a payload file is one plain name, never {RECORD!r} or a path'
                raise ValueError(msg)
        staged = self.staging()
        digests: dict[str, str] = {}
        for name, content in files.items():
            if isinstance(content, Path):
                shutil.copyfile(content, staged / name)
                digests[name] = content_hash(staged / name)
            else:
                (staged / name).write_bytes(content)
                digests[name] = hashlib.sha256(content).hexdigest()  # content_hash of the file, without rereading it
        return self.put(staged, replace(record, result_hash=_digests_hash(digests)))

    def invalidate(self, unit_hash: str, reason: str, *, host: str) -> Tombstone:
        """Tombstone *unit_hash*'s live result for *reason*, here and (unless local-only) on the shared tier."""
        self._sync(unit_hash)
        live = self._local(unit_hash)
        tombstone = Tombstone(
            unit_hash,
            self.generation(unit_hash),
            '' if live is None else live.record.result_hash,
            reason,
            host,
            datetime.now(UTC).isoformat(timespec='seconds'),
        )
        self._bury(tombstone)
        if self.shared is not None and (live is None or not live.record.local_only):
            self.shared.bury(tombstone)
        return tombstone

    def _install(self, staged: Path, record: Record) -> Result:
        """Rename *staged* into place; a foreign handle's refusal is retried per INSTALL_BACKOFF_S."""
        target = self.path(record.unit_hash)
        target.parent.mkdir(parents=True, exist_ok=True)
        for wait in (*INSTALL_BACKOFF_S, None):
            try:
                staged.rename(target)
                return self._kept(Result(target, record))
            except OSError as refused:
                held = self._local(record.unit_hash)
                if held is not None:
                    return self._kept(self._first_stands(staged, record, held))
                if not isinstance(refused, PermissionError):
                    raise
                if wait is None:
                    msg = (
                        f'install of {staged} -> {target} still refused after {len(INSTALL_BACKOFF_S)} retries '
                        f'over {sum(INSTALL_BACKOFF_S)} s: {refused}'
                    )
                    raise PermissionError(refused.errno, msg) from refused
                time.sleep(wait)
        raise AssertionError  # unreachable: the last pass returns or raises

    def _hit(self, result: Result) -> None:
        """Stamp *result* most recently hit: its record's mtime, strictly after every stamp this store made."""
        self._clock = max(time.time_ns(), self._clock + 1)
        os.utime(result.path / RECORD, ns=(self._clock, self._clock))

    def records(self) -> Iterator[Result]:
        """Every live result here (its unit hash is ``record.unit_hash``); never a grave or a staging directory."""
        for record in self.root.glob(f'*/*/{RECORD}'):
            held = record.parent
            if held.parent.name == held.name[:2] and not held.name.endswith('.graves'):
                yield Result(held, Record.read(record))

    def lookups(self) -> Iterator[dict[str, object]]:
        """Every :meth:`lookup` logged to :data:`LOOKUPS`, oldest first, as its JSON line; none before the first."""
        log = self.root / LOOKUPS
        if log.is_file():
            with log.open(encoding='utf-8') as lines:
                yield from (json.loads(line) for line in lines if line.strip())

    def _live(self, only: set[Path]) -> Iterator[tuple[tuple[bool, int], Path, int]]:
        """Every live result as (rank, directory, bytes), walked from :meth:`records` as it is read.

        The rank is (needs its vendor program to come back, last hit): a program's result the shared tier holds comes
        back without it, so it ranks by its last hit alone.

        Each reference whose only copy is here joins *only* as it is listed, so *only* is complete only once this
        generator is exhausted; :func:`~lab_commons.compute.floor.keep` reads it whole before consulting *only*, and
        reads it at all only when the floor does not hold.
        """
        for one in self.records():
            size = sum(each.stat().st_size for each in one.path.rglob('*') if each.is_file())
            alone = not self._held_elsewhere(one.record, size)
            if alone and one.record.unit_hash in self.references:
                only.add(one.path)
            rank = (alone and one.record.program is not None, (one.path / RECORD).stat().st_mtime_ns)
            yield rank, one.path, size

    def _held_elsewhere(self, record: Record, size: int) -> bool:
        """Whether the shared tier holds *record*'s result: shareable and within its ``max_bytes`` (so posted)."""
        if self.shared is None or record.local_only:
            return False
        limit = self.shared.max_bytes
        return limit is None or size <= limit

    def _kept(self, result: Result) -> Result:
        """Stamp *result* hit, then evict the others in :meth:`_live`'s order until the volume keeps the floor.

        Raises:
            BelowFloor: the floor does not hold with every other result evicted but those whose only copy is here
                (references only here, named); *result* is evicted too.

        """
        self._hit(result)
        if self.free_floor is None:
            return result
        only: set[Path] = set()
        try:
            floor.keep(self.root, self._live(only), self.free_floor, evict=self._evict, keep=result.path, spare=only)
        except floor.BelowFloor:
            self._evict(result.path)
            raise
        return result

    def _evict(self, held: Path) -> None:
        """Remove the live result *held*: renamed out of place first, so a crash never leaves half of it.

        Windows refuses a directory rename (WinError 5 / 32) while an indexer, a scanner or a just-exited child holds
        a handle inside it; that hold is transient, so the rename is retried per :data:`INSTALL_BACKOFF_S`, then the
        refusal is raised naming the directory. A read-only file is made writable before its removal.

        Raises:
            PermissionError: the rename still refused after every retry.

        """
        gone = self.staging()
        for wait in (*INSTALL_BACKOFF_S, None):
            try:
                held.rename(gone / 'evicted')
                break
            except PermissionError as refused:
                if wait is None:
                    msg = (
                        f'removal of {held} still refused after {len(INSTALL_BACKOFF_S)} retries over '
                        f'{sum(INSTALL_BACKOFF_S)} s: {refused} -- a process holds a file inside it open; close it '
                        'and drop again'
                    )
                    raise PermissionError(refused.errno, msg) from refused
                time.sleep(wait)
        shutil.rmtree(gone, onexc=_writable_then_retry)

    @staticmethod
    def _first_stands(staged: Path, record: Record, held: Result) -> Result:
        """Drop *staged* for the *held* result; one with other outputs raises Nondeterministic."""
        shutil.rmtree(staged, ignore_errors=True)
        if held.record.result_hash != record.result_hash:
            msg = (
                f'unit {record.unit_hash[:16]}: result {record.result_hash[:16]} from {record.host} differs '
                f'from the stored {held.record.result_hash[:16]} from {held.record.host}; the first stands'
            )
            raise Nondeterministic(msg) from None
        return held


def _writable_then_retry(remove: Any, path: str, _: BaseException) -> None:  # noqa: ANN401 -- shutil's callback
    """Clear a read-only file's attribute (Windows refuses its removal with WinError 5) and remove it again."""
    Path(path).chmod(0o700)
    remove(path)


def _read_installed(held: Path) -> bytes:
    """*held*'s bytes, read again while another thread's install refuses a Windows reader (:data:`_FACTS_READS`)."""
    for _ in range(_FACTS_READS - 1):
        try:
            return held.read_bytes()
        except PermissionError:
            time.sleep(_FACTS_READ_WAIT)
    return held.read_bytes()


def _changed(facts: Mapping[str, Any], other: Mapping[str, Any]) -> list[str]:
    """The fact paths in which two units of one lineage differ: ``version``, ``files.<name>``, ``params.<name>``."""
    out = ['version'] if facts.get('version') != other.get('version') else []
    for group in ('files', 'params'):
        mine, theirs = facts.get(group) or {}, other.get(group) or {}
        out += [f'{group}.{name}' for name in sorted(set(mine) | set(theirs)) if mine.get(name) != theirs.get(name)]
    return out
