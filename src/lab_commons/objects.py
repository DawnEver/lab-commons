"""OBJECTS -- the family's ONE store of lock-named objects on an rclone remote (:class:`RcloneObjects`).

WHAT IT HOLDS (user rulings 2026-11-30, D386 U1). Only an object a committed lock file names by sha256
(:data:`LOCK_PATHS`: ``references.lock`` at any depth, ``tests/baselines.lock``, ``migration/baselines.lock``), in
ONE namespace, ``sha256/<hex>`` (:data:`OBJECTS_PREFIX`); what an object IS lives only in the lock row naming it.
An upload declares its class, and the classes are stored in this order (:data:`STORE_ORDER`):

1. :data:`REFERENCE` -- a case's slimmed vendor reference files and their conversion into the family's format;
2. :data:`RAW_INPUT` -- then, while space remains, a NON-regenerable raw input (an image, a DXF, a scan);
3. :data:`REGENERABLE` -- never stored: refused by name. Run output, logs, meshes and caches stay local.

ONE UPLOAD DOOR, :meth:`RcloneObjects.put` (:meth:`RcloneObjects.put_ordered` for several, in class order). It
refuses by name, before the remote is written:

* :class:`OutOfScope` (:data:`SCOPE`) -- a class that is not stored, or a sha256 no lock names (:func:`lock_named`
  reads the locks of a checkout): an object goes up only together with the lock row that names it.
* :class:`OverCapacity` (:data:`CAPACITY`) -- the store's MEASURED total (:meth:`RcloneObjects.measured`, every
  key and tier of the declared path) plus the file would cross the family's ``[storage] objects_cap``; the message
  states measured, asked and cap. The cap is the family's fact (:mod:`lab_commons.storage`), never a number here.

Every byte is re-hashed where it arrives, both ways: an upload is read back and other bytes are removed and refused
(:class:`UploadUnverified`); :meth:`RcloneObjects.fetch` takes the sha256 a lock names, refuses one it does not
(:class:`NotLocked`) before the remote is asked, and a mismatch on arrival is
:class:`~lab_commons.compute.store.ArrivalMismatch` with no file left at or beside the destination.
:meth:`RcloneObjects.fetch_all` is that for many objects in ONE rclone process: a process per object costs about a
second each, whatever the object weighs.

WHAT ARRIVED ONCE IS ASKED ONCE. The store bills by the request and a download is three of them, so the declared store
keeps a copy of each object it fetched in the machine home (:data:`HELD`), for every process of the account, and
serves the next fetch from it, re-hashed like an arrival; a copy that hashes otherwise is dropped and fetched anew.
:meth:`RcloneObjects.verify` always reads the store itself.

WHICH store is the family's fact (``[storage] objects``): :func:`declared_objects` derives it, with the machine's
pinned rclone (:func:`rclone_exe`, under :func:`lab_commons.home.pinned_bin`) and the config dev-lab renders
(:data:`RCLONE_CONFIG`) -- so a product needs no dev-lab import. Either absent is refused by name with its door
(:class:`RcloneAbsent`, :class:`ConfigUnrendered`); ``PATH`` is never guessed.

A PACK (v1 ruling D125 F7) carries objects to a place with no store: :func:`pack` zips named files with a
``manifest.toml`` (:data:`MANIFEST`) naming each member's relative path, sha256 and size, each distinct content
stored ONCE under ``objects/<sha[:2]>/<sha>``; :func:`unpack` re-hashes every byte and refuses a pack that lies
(:class:`PackRefused`) before writing anything.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import tomllib
import zipfile
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from lab_commons import home as _home
from lab_commons import launch as _door
from lab_commons import storage as _storage
from lab_commons import testprocess as _testprocess
from lab_commons.compute.store import ArrivalMismatch
from lab_commons.temp import TEMP_PREFIX

__all__ = [
    'CAPACITY',
    'HELD',
    'LOCK_PATHS',
    'MANIFEST',
    'OBJECTS_PREFIX',
    'PACK_FORMAT',
    'PACK_OBJECTS',
    'RAW_INPUT',
    'RCLONE_CONFIG',
    'REFERENCE',
    'REGENERABLE',
    'SCOPE',
    'SCRATCH_PREFIX',
    'STORE_ORDER',
    'STORE_RESOURCE',
    'ConfigUnrendered',
    'Member',
    'NotLocked',
    'ObjectRefused',
    'OutOfScope',
    'OverCapacity',
    'PackRefused',
    'RcloneAbsent',
    'RcloneObjects',
    'Stored',
    'UploadUnverified',
    'declared_objects',
    'file_sha256',
    'lock_named',
    'pack',
    'rclone_exe',
    'read_manifest',
    'unpack',
]

#: A pack's manifest member name.
MANIFEST: Final = 'manifest.toml'
#: The manifest format this reader reads and the writer writes.
PACK_FORMAT: Final = 1
#: The zip directory a pack's content-addressed objects live under.
PACK_OBJECTS: Final = 'objects'
#: The ONE namespace of the store: an object lives at ``sha256/<hex>`` and nowhere else.
OBJECTS_PREFIX: Final = 'sha256'
#: The first key segment a remote may age out (a lifecycle rule deletes it): never a durable object's place.
SCRATCH_PREFIX: Final = 'scratch'
#: Where dev-lab's ``storage render`` writes this machine's rclone remotes (owner-only, outside every repo).
RCLONE_CONFIG: Final = Path('~/.config/lab-commons/rclone.conf')
#: Where the machine home's ``cache`` keeps the objects that arrived, each under its sha256: disposable.
HELD: Final = 'objects'
#: The lock files that name objects by sha256, as git pathspecs of a checkout (the first at any depth).
LOCK_PATHS: Final = (':(glob)**/references.lock', 'tests/baselines.lock', 'migration/baselines.lock')
#: A case's slimmed vendor reference files and their conversion into the family's format: stored first.
REFERENCE: Final = 'reference'
#: A non-regenerable raw input (an image, a DXF, a scan): stored after the references, while space remains.
RAW_INPUT: Final = 'raw-input'
#: Anything a program can produce again (run output, a log, a mesh, a cache): never stored.
REGENERABLE: Final = 'regenerable'
#: The classes the store holds, in the order they are stored (D386 U1); every other class is refused.
STORE_ORDER: Final = (REFERENCE, RAW_INPUT)
#: The resource a test declares to write to the family's real store (:mod:`lab_commons.testprocess`).
STORE_RESOURCE: Final = 'object-store'
#: The refusal of an object the store does not hold: a class never stored, or a sha256 no lock names.
SCOPE: Final = 'ORACLE-SCOPE'
#: The refusal of an upload that would take the store's measured total over the family's cap.
CAPACITY: Final = 'ORACLE-CAPACITY'

_SHA256: Final = re.compile(r'[0-9a-f]{64}')
_NAMED: Final = re.compile(r'(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])')
_BLOCK: Final = 1 << 20
_GIB: Final = 1 << 30
_RCLONE_TIMEOUT_S: Final = 3600
#: How many objects of a batch arrive at once: 354 of them (442 MB) took 5.8 s so, 11.2 s by the 4 of rclone itself.
_BATCH: Final = ('--transfers=16', '--checkers=16')
_GIT: Final = 'git'


class ObjectRefused(ValueError):
    """An object operation refused: a malformed sha256, no rclone named, or the remote's own refusal."""


class PackRefused(ObjectRefused):
    """A pack that cannot be written or does not verify; the message names the member and why."""


class NotLocked(ObjectRefused):
    """A fetch of a sha256 the caller's lock does not name: only lock-named objects are read."""


class OutOfScope(ObjectRefused):
    """An upload the store does not hold (:data:`SCOPE`): a class never stored, or a sha256 no lock names."""


class OverCapacity(ObjectRefused):
    """An upload that would cross the family's cap (:data:`CAPACITY`); it names measured, asked and cap."""


class UploadUnverified(ObjectRefused):
    """An upload whose stored bytes do not re-hash to the file's sha256; the object was removed."""


class RcloneAbsent(ObjectRefused):
    """The pinned rclone is not placed on this machine: the message names its install door."""


class ConfigUnrendered(ObjectRefused):
    """No rendered rclone config on this machine: the message names the render door."""


def rclone_exe() -> Path:
    """The pinned rclone under :func:`lab_commons.home.pinned_bin`; absent raises :class:`RcloneAbsent`."""
    exe = _home.pinned_bin() / ('rclone.exe' if os.name == 'nt' else 'rclone')
    if not exe.is_file():
        msg = (
            f'the pinned rclone is not at {exe} (a PATH rclone is not the pinned one): '
            '`python -m dev_lab.dev.toolrelease install rclone`'
        )
        raise RcloneAbsent(msg)
    return exe


def file_sha256(path: Path) -> str:
    """The sha256 of the file *path*, read in MB blocks."""
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        for block in iter(lambda: handle.read(_BLOCK), b''):
            digest.update(block)
    return digest.hexdigest()


def lock_named(tree: Path) -> frozenset[str]:
    """Every sha256 a lock file of the checkout *tree* names (:data:`LOCK_PATHS`, tracked or new, never ignored).

    Raises:
        ObjectRefused: *tree* is not a git checkout, so which files are its locks cannot be read.

    """
    listed = _door.run(
        [_GIT, '-C', str(tree), 'ls-files', '-z', '--cached', '--others', '--exclude-standard', '--', *LOCK_PATHS],
        capture_output=True, text=True, encoding='utf-8', errors='replace', check=False,
    )  # fmt: skip
    if listed.returncode != 0:
        msg = f'{tree} is not a git checkout whose lock files can be listed: {listed.stderr.strip()[-200:]}'
        raise ObjectRefused(msg)
    named: set[str] = set()
    for path in filter(None, listed.stdout.split('\0')):
        if (lock := tree / path).is_file():
            named.update(_NAMED.findall(lock.read_text(encoding='utf-8')))
    return frozenset(named)


def _size(count: int) -> str:
    return f'{count} bytes ({count / _GIB:.2f} GiB)'


@dataclass(frozen=True)
class Stored:
    """One object the store holds: its *sha256*, its size in *bytes* and its *key* (``sha256/<hex>``)."""

    sha256: str
    bytes: int
    key: str


@dataclass(frozen=True)
class RcloneObjects:
    """The store of lock-named objects on an rclone remote, content-addressed, capped and re-hashed.

    *remote* is the family's ``<remote>:<path>``; *rclone* the argv of the pinned rclone plus its ``--config=``
    (:func:`declared_objects` builds both); *cap* the bytes *remote* may hold in total (``[storage] objects_cap``);
    *held* the folder a fetched object is kept in and served from, none for a store asked at every fetch.
    """

    remote: str
    rclone: Sequence[str]
    cap: int | None
    held: Path | None = None

    def __post_init__(self) -> None:
        """Refuse an unnamed rclone and a cap that is not a positive size."""
        if not self.rclone:
            msg = (
                'no rclone named: pass the pinned rclone argv (dev-lab resolves it, '
                '`python -m dev_lab.dev.storage check <remote>` proves it) -- never a PATH guess'
            )
            raise ObjectRefused(msg)
        if self.cap is not None and self.cap <= 0:
            msg = f'cap = {self.cap!r} is not a positive size in bytes: it is [storage] objects_cap of the family file'
            raise ObjectRefused(msg)

    def at(self, key: str) -> str:
        """The remote path of *key*; a bare ``name:`` takes *key* relative, never as an absolute ``name:/key``."""
        return f'{self.remote}{key}' if self.remote.endswith(':') else f'{self.remote.rstrip("/")}/{key}'

    def key(self, sha256: str) -> str:
        """``sha256/<hex>``: where the object of *sha256* lives; a malformed sha256 is refused."""
        if _SHA256.fullmatch(sha256) is None:
            msg = f'{sha256!r} is not a sha256 (64 lowercase hex digits)'
            raise ObjectRefused(msg)
        return f'{OBJECTS_PREFIX}/{sha256}'

    def _locked(self, sha256: str, lock: Collection[str]) -> str:
        """The key of *sha256*, which *lock* must name."""
        key = self.key(sha256)
        if sha256 not in lock:
            msg = f'{sha256[:16]} is not named by the lock ({len(lock)} object(s)): only lock-named objects are read'
            raise NotLocked(msg)
        return key

    def _run(self, *args: str, ok: Sequence[int] = (0,)) -> subprocess.CompletedProcess[str]:
        done = _door.run(
            [*self.rclone, *args], capture_output=True, text=True, encoding='utf-8', errors='replace', check=False,
            timeout=_RCLONE_TIMEOUT_S,
        )  # fmt: skip
        if done.returncode not in ok:
            msg = f'rclone {args[0]} exited {done.returncode}: {done.stderr.strip()[-300:]}'
            raise ObjectRefused(msg)
        return done

    def _listed(self, key: str) -> dict[str, Any] | None:
        """The one object *key* as rclone lists it; its folder is never listed (3018 objects took 54 s a question)."""
        done = self._run('lsjson', '--files-only', self.at(key), ok=(0, 3))  # 3: directory not found
        items = json.loads(done.stdout) if done.returncode == 0 and done.stdout.strip() else []
        return next((item for item in items if item['Path'] == key.rpartition('/')[2]), None)

    @staticmethod
    def _rehash(arrived: Path, key: str, sha256: str) -> None:
        """Refuse the file *arrived* of object *key* unless it hashes to *sha256*."""
        if (got := file_sha256(arrived)) != sha256:
            msg = f'{key}: arrived hashing {got[:16]}, the sha256 asked is {sha256[:16]}; discarded'
            raise ArrivalMismatch(msg)

    def _arrived(self, key: str, sha256: str, dest: Path) -> Path:
        """Download *key* beside *dest*, re-hash, then move it in; a mismatch leaves nothing behind."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=f'.{dest.name}.', suffix='.part', dir=dest.parent)
        os.close(fd)  # rclone writes the path itself
        partial = Path(name)
        try:
            self._run('copyto', self.at(key), str(partial))
            self._rehash(partial, key, sha256)
            partial.replace(dest)
        finally:
            partial.unlink(missing_ok=True)
        return dest

    def _from_held(self, sha256: str, dest: Path) -> bool:
        """Whether *dest* now holds the kept copy of *sha256*; one that hashes otherwise is dropped, never served."""
        if self.held is None or not (kept := self.held / sha256).is_file():
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=f'.{dest.name}.', suffix='.part', dir=dest.parent)
        os.close(fd)
        partial = Path(name)
        try:
            with contextlib.suppress(OSError):  # another process dropped it: the store is asked
                shutil.copyfile(kept, partial)
            if file_sha256(partial) != sha256:
                with contextlib.suppress(OSError):
                    kept.unlink()
                return False
            partial.replace(dest)
        finally:
            partial.unlink(missing_ok=True)
        return True

    def _keep(self, sha256: str, arrived: Path) -> None:
        """Keep a copy of the verified file *arrived*; a full or read-only disk costs the copy, never the fetch."""
        if self.held is None:
            return
        with contextlib.suppress(OSError):
            self.held.mkdir(parents=True, exist_ok=True)
            fd, name = tempfile.mkstemp(prefix=f'.{sha256[:16]}.', suffix='.part', dir=self.held)
            os.close(fd)
            try:
                shutil.copyfile(arrived, name)
                Path(name).replace(self.held / sha256)
            finally:
                Path(name).unlink(missing_ok=True)

    def measured(self) -> int:
        """The bytes *remote* holds NOW, every key under it counted (whatever its prefix or storage tier)."""
        done = self._run('size', '--json', self.remote, ok=(0, 3))  # 3: nothing was ever written there
        return int(json.loads(done.stdout)['bytes']) if done.returncode == 0 else 0

    def put(self, path: Path, *, lock: Collection[str], kind: str) -> Stored:
        """Upload the file *path* of class *kind* that *lock* names, unless it is there; re-hash what landed.

        *lock* is the sha256s the caller's lock files name (:func:`lock_named`), read AFTER the row naming *path* is
        written: an object goes up only together with its lock row.

        Raises:
            OutOfScope: *kind* is not a stored class (:data:`STORE_ORDER`), or *lock* does not name the file.
            OverCapacity: the measured total plus the file would cross :attr:`cap`; nothing is uploaded.
            UploadUnverified: the stored bytes do not hash to *path*'s sha256; the object is removed first.
            UndeclaredInTest: a test writes to the family's real store (:mod:`lab_commons.testprocess`).

        """
        if f'--config={RCLONE_CONFIG.expanduser()}' in self.rclone:  # the family's own remotes, not a fake's
            _testprocess.require(STORE_RESOURCE, f'an upload of {path.name} to the family store')
        if kind not in STORE_ORDER:
            why = (
                'what a program can produce again is never stored: it stays local and is regenerated'
                if kind == REGENERABLE
                else 'that is not a class of object'
            )
            msg = (
                f'{SCOPE}: {path.name} is declared {kind!r} -- {why}. Stored, in this order: {REFERENCE!r} (a '
                "case's slimmed vendor reference files and their conversion into the family's format), then "
                f'{RAW_INPUT!r} (a non-regenerable raw input: an image, a DXF, a scan)'
            )
            raise OutOfScope(msg)
        sha256 = file_sha256(path)
        stored = Stored(sha256, path.stat().st_size, self.key(sha256))
        if sha256 not in lock:
            msg = (
                f'{SCOPE}: {path.name} ({sha256[:16]}) is named by no lock ({len(lock)} lock-named object(s)): an '
                'object is uploaded only together with the lock row that names it -- write its row to '
                'references.lock, tests/baselines.lock or migration/baselines.lock first '
                '(`python -m dev_lab.dev.baselines put` writes the row and uploads in one step)'
            )
            raise OutOfScope(msg)
        there = self._listed(stored.key)
        if there is not None and int(there['Size']) == stored.bytes:
            return stored
        if self.cap is None:  # TRANSITIONAL: the retired `runs` store (lab_commons.storage._transitional_runs)
            msg = (
                f'{CAPACITY}: {path.name} -- {self.remote} declares no cap: the family file names it by the retired '
                '[storage] runs; declare objects = "<remote>:<path>" with objects_cap = "<n> GiB" there. Nothing was '
                'uploaded -- an uncapped store is never written'
            )
            raise OverCapacity(msg)
        measured = self.measured()
        if measured + stored.bytes > self.cap:
            msg = (
                f'{CAPACITY}: {path.name} asks {_size(stored.bytes)}; {self.remote} measures {_size(measured)} '
                f'and its cap is {_size(self.cap)} ([storage] objects_cap in the family file), so it would hold '
                f'{_size(measured + stored.bytes)}. Nothing was uploaded -- `python -m dev_lab.dev.oraclegc report` '
                'lists what no lock names; a larger cap is the user`s ruling, never a retry'
            )
            raise OverCapacity(msg)
        self._run('copyto', '--immutable', str(path), self.at(stored.key))
        try:
            self.verify(sha256)
        except ArrivalMismatch as cause:
            self._run('deletefile', self.at(stored.key))
            msg = f'{stored.key}: the upload of {path.name} re-hashed otherwise ({cause}); removed'
            raise UploadUnverified(msg) from cause
        return stored

    def put_ordered(self, files: Sequence[tuple[Path, str]], *, lock: Collection[str]) -> list[Stored]:
        """:meth:`put` each ``(path, kind)`` in the store order -- every reference before any raw input.

        A raw input therefore takes only the space the references left; the first refusal stops the rest.
        """
        rank = {kind: at for at, kind in enumerate(STORE_ORDER)}
        ordered = sorted(files, key=lambda one: rank.get(one[1], len(rank)))
        return [self.put(path, lock=lock, kind=kind) for path, kind in ordered]

    def verify(self, sha256: str) -> None:
        """Re-hash the stored bytes of *sha256*; other bytes raise :class:`ArrivalMismatch`."""
        with tempfile.TemporaryDirectory(prefix=f'{TEMP_PREFIX}objects-') as scratch:
            self._arrived(self.key(sha256), sha256, Path(scratch) / 'object')

    def fetch(self, sha256: str, dest: Path, *, lock: Collection[str]) -> Path:
        """Bring the object a lock names by *sha256* to the file *dest*, re-hashed; from :attr:`held` once it arrived.

        Raises:
            NotLocked: *lock* (the sha256s the caller's lock names) does not name *sha256*; the remote is not asked.
            ArrivalMismatch: the bytes that arrived do not hash to *sha256*; no file is left.

        """
        key = self._locked(sha256, lock)
        if not self._from_held(sha256, dest):
            self._keep(sha256, self._arrived(key, sha256, dest))
        return dest

    def fetch_all(self, sha256s: Collection[str], folder: Path, *, lock: Collection[str]) -> dict[str, Path]:
        """Download the objects a lock names by *sha256s* into *folder*, each as ``<hex>`` and re-hashed, by one rclone.

        The answer maps each sha256 that arrived to its file, in the order asked. One the store does not hold is absent
        from it: rclone skips a listed name it does not find and exits 0, so :meth:`fetch` says why. Nothing is moved
        into *folder* before every object has hashed. The whole batch shares the time one :meth:`fetch` may take.

        Raises:
            NotLocked: *lock* does not name one of *sha256s*; the remote is not asked.
            ArrivalMismatch: the bytes of one do not hash to its sha256; none of the batch is left.
            ObjectRefused: a malformed sha256, or the remote's own refusal; none of the batch is left.

        """
        asked = list(dict.fromkeys(sha256s))
        for sha256 in asked:
            self._locked(sha256, lock)
        if not asked:
            return {}
        folder.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=f'.{folder.name}.', dir=folder.parent) as staging:
            listed, landed = Path(staging) / 'asked.txt', Path(staging) / OBJECTS_PREFIX
            wanted = [sha256 for sha256 in asked if not self._from_held(sha256, landed / sha256)]
            listed.write_text(''.join(f'{sha256}\n' for sha256 in wanted), encoding='utf-8', newline='\n')
            if wanted:
                # --no-traverse asks for each listed name alone: without it rclone lists every object the store holds.
                self._run(
                    'copy', '--no-traverse', *_BATCH, f'--files-from-raw={listed}', self.at(OBJECTS_PREFIX), str(landed)
                )
            arrived = [sha256 for sha256 in asked if (landed / sha256).is_file()]
            for sha256 in arrived:
                self._rehash(landed / sha256, self.key(sha256), sha256)
            for sha256 in set(wanted) & set(arrived):
                self._keep(sha256, landed / sha256)
            folder.mkdir(exist_ok=True)
            return {sha256: (landed / sha256).replace(folder / sha256) for sha256 in arrived}


def declared_objects(
    declared: _storage.Storage | None = None, *, rclone: Sequence[str] | None = None, config: Path | None = None
) -> RcloneObjects | None:
    """The family's object store (``[storage] objects`` and its cap); ``None`` when undeclared, nothing resolved.

    A product passes nothing: the pinned :func:`rclone_exe` and the rendered :data:`RCLONE_CONFIG` are resolved
    here. dev-lab's reach door passes the *rclone* it names and the *config* it just rendered (its ``--to``).
    Reach is not proven here: ``python -m dev_lab.dev.storage check <remote>`` lists the remote. The store resolved
    here keeps what it fetched under :data:`HELD`; one given its *rclone* or *config* is the caller's and keeps nothing.

    Raises:
        RcloneAbsent: no *rclone* given and the pinned one is not placed.
        ConfigUnrendered: no *config* given and :data:`RCLONE_CONFIG` was never rendered.

    """
    declared = _storage.declared() if declared is None else declared
    if declared.objects is None:
        return None
    held = _home.part('cache') / HELD if rclone is None and config is None else None
    argv = (str(rclone_exe()),) if rclone is None else tuple(rclone)
    if config is None:
        config = RCLONE_CONFIG.expanduser()
        if not config.is_file():
            msg = (
                f'no rendered rclone config at {config}: `python -m dev_lab.dev.storage render` '
                f'(then `python -m dev_lab.dev.storage check {declared.objects_remote}`)'
            )
            raise ConfigUnrendered(msg)
    return RcloneObjects(declared.objects, (*argv, f'--config={config.expanduser()}'), declared.objects_cap, held)


# --- PACK AND UNPACK (v1 ruling D125 F7) -------------------------------------------------------------------------


@dataclass(frozen=True)
class Member:
    """One member of a pack: its relative POSIX *name*, the *sha256* of its content and its *size* in bytes."""

    name: str
    sha256: str
    size: int

    @property
    def entry(self) -> str:
        """The zip entry holding the content: ``objects/<sha[:2]>/<sha>``, shared by every member of that content."""
        return f'{PACK_OBJECTS}/{self.sha256[:2]}/{self.sha256}'


def _safe_name(name: str) -> str:
    parts = name.split('/')
    if not name or name.startswith('/') or ':' in name or '\\' in name or any(p in {'', '.', '..'} for p in parts):
        msg = f'pack member {name!r} is not a relative path inside the pack (POSIX, no "..", no drive)'
        raise PackRefused(msg)
    return name


def _manifest_text(members: Sequence[Member], meta: Mapping[str, str]) -> str:
    blocks = [f'[pack]\nformat = {PACK_FORMAT}\n']
    if meta:
        blocks.append('[meta]\n' + ''.join(f'{json.dumps(k)} = {json.dumps(v)}\n' for k, v in sorted(meta.items())))
    blocks += [f'[[member]]\nname = {json.dumps(m.name)}\nsha256 = "{m.sha256}"\nsize = {m.size}\n' for m in members]
    return '\n'.join(blocks)


def pack(files: Mapping[str, Path], archive: Path, *, meta: Mapping[str, str] | None = None) -> Path:
    """Zip *files* (member name -> source path) into *archive* with :data:`MANIFEST`; each content stored once.

    Raises:
        PackRefused: a member name is not a relative path inside the pack.

    """
    members = sorted(
        (Member(_safe_name(name), file_sha256(path), path.stat().st_size) for name, path in files.items()),
        key=lambda m: m.name,
    )
    sources = {m.entry: files[m.name] for m in members}
    archive.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_DEFLATED) as book:
        book.writestr(MANIFEST, _manifest_text(members, meta or {}))
        for entry, source in sorted(sources.items()):
            book.write(source, entry)
    return archive


def read_manifest(archive: Path) -> tuple[Member, ...]:
    """The members *archive*'s manifest names, every name checked safe.

    Raises:
        PackRefused: no manifest, an unknown format, or a member name that escapes the pack.

    """
    with zipfile.ZipFile(archive) as book:
        return _members(book, archive)


def _members(book: zipfile.ZipFile, archive: Path) -> tuple[Member, ...]:
    try:
        manifest = tomllib.loads(book.read(MANIFEST).decode('utf-8'))
    except KeyError:
        msg = f'{archive.name} holds no {MANIFEST}: it is not a pack'
        raise PackRefused(msg) from None
    found = manifest.get('pack', {}).get('format')
    if found != PACK_FORMAT:
        msg = f'{archive.name} is pack format {found!r}; this reader reads format {PACK_FORMAT}'
        raise PackRefused(msg)
    return tuple(
        Member(_safe_name(str(row['name'])), str(row['sha256']), int(row['size'])) for row in manifest.get('member', [])
    )


def _verified(book: zipfile.ZipFile, archive: Path, members: Sequence[Member]) -> dict[str, bytes]:
    named = {MANIFEST} | {m.entry for m in members}
    for entry in book.namelist():
        if entry not in named:
            msg = f'{archive.name}: its manifest names no {entry!r}'
            raise PackRefused(msg)
    contents: dict[str, bytes] = {}
    for member in members:
        if member.entry not in contents:
            try:
                contents[member.entry] = book.read(member.entry)
            except KeyError:
                msg = f'{archive.name}: {member.name} has no content entry {member.entry}'
                raise PackRefused(msg) from None
        data = contents[member.entry]
        if hashlib.sha256(data).hexdigest() != member.sha256 or len(data) != member.size:
            msg = f'{archive.name}: {member.name} does not hash to its manifest ({member.sha256[:16]})'
            raise PackRefused(msg)
    return contents


def unpack(archive: Path, dest: Path) -> dict[str, Path]:
    """Every member of *archive* written under *dest*, each re-hashed first; member name -> written path.

    Nothing is written unless the whole pack verifies.

    Raises:
        PackRefused: a member name escapes *dest*, the zip holds an entry the manifest does not name or lacks one it
            does, or a member's bytes do not hash to the manifest.

    """
    with zipfile.ZipFile(archive) as book:
        members = _members(book, archive)
        contents = _verified(book, archive, members)
    written = {}
    for member in members:
        target = dest.joinpath(*member.name.split('/'))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(contents[member.entry])
        written[member.name] = target
    return written
