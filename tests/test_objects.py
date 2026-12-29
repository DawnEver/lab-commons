"""``lab_commons.objects``: the ONE store of lock-named objects -- scope, capacity, sha256-checked both ways."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from lab_commons import home, hostenv
from lab_commons.compute.store import ArrivalMismatch
from lab_commons.objects import (
    CAPACITY,
    HELD,
    OBJECTS_PREFIX,
    RAW_INPUT,
    RCLONE_CONFIG,
    REFERENCE,
    REGENERABLE,
    SCOPE,
    STORE_ORDER,
    ConfigUnrendered,
    NotLocked,
    ObjectRefused,
    OutOfScope,
    OverCapacity,
    RcloneAbsent,
    RcloneObjects,
    UploadUnverified,
    declared_objects,
    file_sha256,
    lock_named,
    rclone_exe,
)
from lab_commons.storage import Storage, declared

BIG = b'\x02' * 6000
SHA = hashlib.sha256(BIG).hexdigest()
CAP = 10_000
_GIT = shutil.which('git') or 'git'

#: A stand-in rclone over a directory. FAKE_RCLONE_CORRUPT makes every upload land other bytes of the same size.
_FAKE_RCLONE = """
import json, os, shutil, sys
from pathlib import Path
base = Path(os.environ['FAKE_RCLONE_ROOT'])
argv = sys.argv[1:]
at = next(i for i, a in enumerate(argv) if a in {'lsjson', 'copy', 'copyto', 'deletefile', 'size'})
args = [a for a in argv[at:] if not a.startswith('-')]
flags = [a for a in argv if a.startswith('--')]
with open(base / 'calls.jsonl', 'a') as log:
    log.write(json.dumps(sys.argv[1:]) + '\\n')
def local(spec):
    remote, _, path = spec.partition(':')
    target = (base / remote / path).resolve()
    if not target.is_relative_to(base.resolve()):
        sys.stderr.write(f'fake rclone: {spec} resolves outside the fake remote root'); sys.exit(5)
    return target
verb = args[0]
if verb == 'lsjson':
    root = local(args[1])
    if root.is_file():
        print(json.dumps([{'Path': root.name, 'Size': root.stat().st_size}])); sys.exit(0)
    if not root.is_dir():
        sys.stderr.write('directory not found'); sys.exit(3)
    print(json.dumps([{'Path': p.relative_to(root).as_posix(), 'Size': p.stat().st_size}
                      for p in sorted(root.rglob('*')) if p.is_file()]))
elif verb == 'size':
    root = local(args[1])
    if not root.is_dir():
        sys.stderr.write('directory not found'); sys.exit(3)
    held = [p.stat().st_size for p in root.rglob('*') if p.is_file()]
    print(json.dumps({'count': len(held), 'bytes': sum(held)}))
elif verb == 'copy':
    # rclone 1.76: with --no-traverse each listed name is asked for alone, and a missing one is skipped, exit code 0.
    if '--no-traverse' not in flags:
        sys.stderr.write('fake rclone: the whole store would be listed'); sys.exit(4)
    if os.environ.get('FAKE_RCLONE_UNREACHABLE'):
        sys.stderr.write('dial tcp: connection refused'); sys.exit(1)
    listed = next(f.partition('=')[2] for f in flags if f.startswith('--files-from-raw='))
    for name in Path(listed).read_text().splitlines():
        if (source := local(args[1]) / name).is_file():
            Path(args[2]).mkdir(parents=True, exist_ok=True); shutil.copyfile(source, Path(args[2]) / name)
elif verb == 'copyto':
    src, dst = args[1], args[2]
    if ':' in src[2:]:
        Path(dst).parent.mkdir(parents=True, exist_ok=True); shutil.copyfile(local(src), dst)
    else:
        target = local(dst)
        if '--immutable' in flags and target.exists():
            sys.stderr.write('immutable file modified'); sys.exit(1)
        target.parent.mkdir(parents=True, exist_ok=True)
        data = Path(src).read_bytes()
        target.write_bytes(bytes(len(data)) if os.environ.get('FAKE_RCLONE_CORRUPT') else data)
elif verb == 'deletefile':
    local(args[1]).unlink()
else:
    sys.exit(2)
"""


@pytest.fixture
def cloud(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[tuple[str, ...], Path]:
    """A fake rclone over a directory standing in for the remote."""
    root = tmp_path / 'cloud'
    root.mkdir()
    script = tmp_path / 'rclone.py'
    script.write_text(textwrap.dedent(_FAKE_RCLONE), encoding='utf-8')
    monkeypatch.setenv('FAKE_RCLONE_ROOT', str(root))
    monkeypatch.delenv('FAKE_RCLONE_CORRUPT', raising=False)
    monkeypatch.delenv('FAKE_RCLONE_UNREACHABLE', raising=False)
    return (sys.executable, str(script)), root


def _big(tmp_path: Path) -> Path:
    big = tmp_path / 'big.bin'
    big.write_bytes(BIG)
    return big


def _calls(root: Path) -> list[list[str]]:
    log = root / 'calls.jsonl'
    return [json.loads(line) for line in log.read_text().splitlines()] if log.is_file() else []


def _uploads(root: Path) -> int:
    return sum(1 for call in _calls(root) if call[0] == 'copyto' and '--immutable' in call)


def _held(root: Path) -> list[str]:
    bucket = root / 'bucket'
    return sorted(p.relative_to(bucket).as_posix() for p in bucket.rglob('*') if p.is_file())


@pytest.mark.parametrize(('spec', 'refused'), [('bucket:/sha256/x', True), ('bucket:sha256/x', False)])
def test_the_fake_remote_never_writes_off_its_root(
    tmp_path: Path, cloud: tuple[tuple[str, ...], Path], spec: str, *, refused: bool
) -> None:
    """A rooted remote path joined onto the fake's dir is the drive root: refused (PLANTED: the relative one lands)."""
    rclone, root = cloud
    source = tmp_path / 'one.bin'
    source.write_bytes(b'1')
    run = subprocess.run([*rclone, 'copyto', str(source), spec], capture_output=True, text=True, check=False)
    assert (run.returncode == 5) is refused, run.stderr
    assert (root / 'bucket' / 'sha256' / 'x').is_file() is not refused


def test_a_lock_named_file_goes_up_once_into_the_one_namespace(
    tmp_path: Path, cloud: tuple[tuple[str, ...], Path]
) -> None:
    rclone, root = cloud
    objects = RcloneObjects('bucket:', rclone, CAP)
    stored = objects.put(_big(tmp_path), lock={SHA}, kind=REFERENCE)
    assert (stored.sha256, stored.bytes) == (SHA, len(BIG))
    assert stored.key == objects.key(SHA) == f'{OBJECTS_PREFIX}/{SHA}' == f'sha256/{SHA}'
    assert _held(root) == [f'sha256/{SHA}'], 'one flat namespace: no shard directory, no other prefix'
    assert objects.put(_big(tmp_path), lock={SHA}, kind=REFERENCE) == stored, 'the same bytes again is already there'
    assert _uploads(root) == 1
    assert objects.fetch(SHA, tmp_path / 'back' / 'big.bin', lock={SHA}).read_bytes() == BIG


def test_a_file_no_lock_names_is_refused_by_name_before_the_remote_is_asked(
    tmp_path: Path, cloud: tuple[tuple[str, ...], Path]
) -> None:
    """ORACLE-SCOPE. PLANTED CONTROL: the same file with a lock naming it goes up (the test above)."""
    rclone, root = cloud
    objects = RcloneObjects('bucket:', rclone, CAP)
    with pytest.raises(OutOfScope, match=rf'{SCOPE}: big\.bin \({SHA[:16]}\) is named by no lock') as refused:
        objects.put(_big(tmp_path), lock={'0' * 64}, kind=REFERENCE)
    assert 'references.lock, tests/baselines.lock or migration/baselines.lock' in str(refused.value), 'the door'
    assert _calls(root) == [], 'the remote is never asked'


@pytest.mark.parametrize('kind', [REGENERABLE, 'run-output', ''])
def test_a_class_that_is_not_stored_is_refused_by_name(
    tmp_path: Path, cloud: tuple[tuple[str, ...], Path], kind: str
) -> None:
    """D386 U1 (3): anything regenerable is never stored -- even when a lock names it."""
    rclone, root = cloud
    objects = RcloneObjects('bucket:', rclone, CAP)
    with pytest.raises(OutOfScope, match=rf"{SCOPE}: big\.bin is declared '{kind}'") as refused:
        objects.put(_big(tmp_path), lock={SHA}, kind=kind)
    assert "'reference'" in str(refused.value)
    assert "then 'raw-input'" in str(refused.value)
    assert ('never stored' in str(refused.value)) is (kind == REGENERABLE)
    assert _calls(root) == []


def test_an_upload_that_would_cross_the_cap_is_refused_stating_measured_asked_and_cap(
    tmp_path: Path, cloud: tuple[tuple[str, ...], Path]
) -> None:
    """ORACLE-CAPACITY: the MEASURED total counts every key of the remote, whatever its prefix."""
    rclone, root = cloud
    old = root / 'bucket' / 'results' / 'run' / 'out.bin'
    old.parent.mkdir(parents=True)
    old.write_bytes(bytes(4001))
    objects = RcloneObjects('bucket:', rclone, CAP)
    assert objects.measured() == 4001
    with pytest.raises(OverCapacity, match=rf'{CAPACITY}: big\.bin asks 6000 bytes') as refused:
        objects.put(_big(tmp_path), lock={SHA}, kind=RAW_INPUT)
    said = str(refused.value)
    assert 'bucket: measures 4001 bytes' in said
    assert 'its cap is 10000 bytes' in said
    assert 'it would hold 10001 bytes' in said
    assert 'objects_cap' in said, 'where the cap is declared'
    assert 'oraclegc report' in said, 'the door'
    assert _uploads(root) == 0
    assert _held(root) == ['results/run/out.bin']
    old.write_bytes(bytes(4000))  # PLANTED CONTROL: exactly at the cap is admitted
    assert objects.put(_big(tmp_path), lock={SHA}, kind=RAW_INPUT).sha256 == SHA
    assert objects.measured() == CAP


def test_an_upload_asks_for_its_own_object_and_never_lists_the_store(
    tmp_path: Path, cloud: tuple[tuple[str, ...], Path]
) -> None:
    """Listing the folder read every object's metadata: 54 s a question at 3018 objects, 1 s for the one key."""
    rclone, root = cloud
    objects = RcloneObjects('bucket:', rclone, CAP)
    objects.put(_big(tmp_path), lock={SHA}, kind=REFERENCE)
    objects.put(_big(tmp_path), lock={SHA}, kind=REFERENCE)
    assert [call[-1] for call in _calls(root) if call[0] == 'lsjson'] == [f'bucket:sha256/{SHA}'] * 2
    assert _uploads(root) == 1, 'the second finds it there'


def test_an_empty_remote_measures_zero(cloud: tuple[tuple[str, ...], Path]) -> None:
    rclone, _root = cloud
    assert RcloneObjects('bucket:', rclone, CAP).measured() == 0


def test_references_are_stored_before_raw_inputs_so_a_raw_input_takes_what_is_left(
    tmp_path: Path, cloud: tuple[tuple[str, ...], Path]
) -> None:
    """D386 U1: (1) references, (2) then raw inputs while space remains -- whatever order the caller lists them in."""
    rclone, root = cloud
    assert STORE_ORDER == (REFERENCE, RAW_INPUT)
    scan, deck = tmp_path / 'scan.png', tmp_path / 'deck.slim'
    scan.write_bytes(b's' * 6000)
    deck.write_bytes(b'd' * 6000)
    lock = {hashlib.sha256(one.read_bytes()).hexdigest() for one in (scan, deck)}
    objects = RcloneObjects('bucket:', rclone, CAP)
    with pytest.raises(OverCapacity, match=r'scan\.png asks 6000 bytes'):
        objects.put_ordered([(scan, RAW_INPUT), (deck, REFERENCE)], lock=lock)
    assert _held(root) == [f'sha256/{hashlib.sha256(b"d" * 6000).hexdigest()}'], 'the reference landed first'


def test_an_upload_is_verified_after_it_lands(
    tmp_path: Path, cloud: tuple[tuple[str, ...], Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """PLANTED CONTROL: the remote keeps other bytes of the same size; the upload is refused and the object removed."""
    rclone, root = cloud
    objects = RcloneObjects('bucket:', rclone, CAP)
    monkeypatch.setenv('FAKE_RCLONE_CORRUPT', '1')
    with pytest.raises(UploadUnverified, match='re-hashed'):
        objects.put(_big(tmp_path), lock={SHA}, kind=REFERENCE)
    assert _held(root) == [], 'a bad object never stays to be found'
    monkeypatch.delenv('FAKE_RCLONE_CORRUPT')
    objects.put(_big(tmp_path), lock={SHA}, kind=REFERENCE)
    objects.verify(SHA)


def test_verify_refuses_a_stored_object_that_no_longer_hashes(
    tmp_path: Path, cloud: tuple[tuple[str, ...], Path]
) -> None:
    """PLANTED CONTROL: verify passes the landed object and refuses it once tampered."""
    rclone, root = cloud
    objects = RcloneObjects('bucket:', rclone, CAP)
    stored = objects.put(_big(tmp_path), lock={SHA}, kind=REFERENCE)
    objects.verify(SHA)
    (root / 'bucket' / stored.key).write_bytes(BIG + b'!')
    with pytest.raises(ArrivalMismatch, match='arrived hashing'):
        objects.verify(SHA)


def test_fetch_of_a_sha_the_lock_does_not_name_is_refused(tmp_path: Path, cloud: tuple[tuple[str, ...], Path]) -> None:
    """PLANTED CONTROL: the object IS stored, but a lock not naming it is refused before anything is fetched."""
    rclone, root = cloud
    objects = RcloneObjects('bucket:', rclone, CAP)
    objects.put(_big(tmp_path), lock={SHA}, kind=REFERENCE)
    calls = len(_calls(root))
    dest = tmp_path / 'cache' / 'big.bin'
    with pytest.raises(NotLocked, match=SHA[:16]):
        objects.fetch(SHA, dest, lock={'0' * 64})
    assert not dest.exists()
    assert len(_calls(root)) == calls, 'the remote is never asked'


def test_fetch_whose_bytes_mismatch_the_locked_sha_leaves_no_file(
    tmp_path: Path, cloud: tuple[tuple[str, ...], Path]
) -> None:
    """PLANTED CONTROL: the stored object no longer hashes to the locked sha: refused, no file at or beside *dest*."""
    rclone, root = cloud
    objects = RcloneObjects('bucket:', rclone, CAP)
    stored = objects.put(_big(tmp_path), lock={SHA}, kind=REFERENCE)
    (root / 'bucket' / stored.key).write_bytes(b'tampered')
    dest = tmp_path / 'cache' / 'big.bin'
    with pytest.raises(ArrivalMismatch, match='arrived hashing'):
        objects.fetch(SHA, dest, lock={SHA})
    assert not dest.parent.exists() or list(dest.parent.iterdir()) == []


def _downloads(root: Path) -> int:
    return sum(1 for call in _calls(root) if call[0] in {'copy', 'copyto'} and '--immutable' not in call)


def test_what_arrived_once_is_served_from_the_kept_copy_and_the_store_is_not_asked_again(
    tmp_path: Path, cloud: tuple[tuple[str, ...], Path]
) -> None:
    """Another process of the account is another store object over the same folder; a batch asks for the rest alone."""
    rclone, root = cloud
    named = _stored(root, b'one', b'two')
    first = RcloneObjects('bucket:', rclone, CAP, tmp_path / 'held').fetch(named[0], tmp_path / 'a', lock=named)
    again = RcloneObjects('bucket:', rclone, CAP, tmp_path / 'held')
    assert again.fetch(named[0], tmp_path / 'deep' / 'b', lock=named).read_bytes() == first.read_bytes() == b'one'
    assert _downloads(root) == 1
    assert sorted(again.fetch_all(named, tmp_path / 'all', lock=named)) == sorted(named)
    assert _downloads(root) == 2, 'the batch asked for the object no copy is kept of'
    again.fetch_all(named, tmp_path / 'all2', lock=named)
    assert _downloads(root) == 2, 'nothing is left to ask'
    again.verify(named[0])
    assert _downloads(root) == 3, 'verify reads the store itself'
    assert sorted(p.name for p in (tmp_path / 'held').iterdir()) == sorted(named), 'no partial file stays'


def test_a_kept_copy_that_hashes_otherwise_is_fetched_anew_and_the_lock_still_rules(
    tmp_path: Path, cloud: tuple[tuple[str, ...], Path]
) -> None:
    rclone, root = cloud
    (sha256,) = _stored(root, b'one')
    objects = RcloneObjects('bucket:', rclone, CAP, tmp_path / 'held')
    objects.fetch(sha256, tmp_path / 'a', lock={sha256})
    (tmp_path / 'held' / sha256).write_bytes(b'torn')
    assert objects.fetch(sha256, tmp_path / 'b', lock={sha256}).read_bytes() == b'one'
    assert (tmp_path / 'held' / sha256).read_bytes() == b'one'
    with pytest.raises(NotLocked):
        objects.fetch(sha256, tmp_path / 'c', lock={'0' * 64})


def test_a_copy_that_cannot_be_kept_costs_no_fetch(tmp_path: Path, cloud: tuple[tuple[str, ...], Path]) -> None:
    rclone, root = cloud
    (sha256,) = _stored(root, b'one')
    (tmp_path / 'held').write_bytes(b'a file where the folder belongs')
    objects = RcloneObjects('bucket:', rclone, CAP, tmp_path / 'held')
    assert objects.fetch(sha256, tmp_path / 'a', lock={sha256}).read_bytes() == b'one'


def _stored(root: Path, *bodies: bytes) -> list[str]:
    """Each of *bodies* as an object the fake remote holds; their sha256s, in order."""
    folder = root / 'bucket' / OBJECTS_PREFIX
    folder.mkdir(parents=True, exist_ok=True)
    named = [hashlib.sha256(body).hexdigest() for body in bodies]
    for sha256, body in zip(named, bodies, strict=True):
        (folder / sha256).write_bytes(body)
    return named


def test_several_objects_arrive_by_one_call_that_never_lists_the_store(
    tmp_path: Path, cloud: tuple[tuple[str, ...], Path]
) -> None:
    rclone, root = cloud
    bodies = (b'one', b'two', BIG)
    named = _stored(root, *bodies, b'not asked for')[:3]
    arrived = RcloneObjects('bucket:', rclone, CAP).fetch_all([*named, named[0]], tmp_path / 'in' / 'all', lock=named)
    assert list(arrived) == named, 'each once, in the order asked'
    assert [path.read_bytes() for path in arrived.values()] == list(bodies)
    assert sorted(p.name for p in (tmp_path / 'in' / 'all').iterdir()) == sorted(named), 'nothing else arrives'
    assert [call[0] for call in _calls(root)] == ['copy'], 'one process for all of them'
    assert [p.name for p in (tmp_path / 'in').iterdir()] == ['all'], 'no list and no partial file is left beside'


def test_an_object_the_store_lacks_is_absent_and_the_single_fetch_says_why(
    tmp_path: Path, cloud: tuple[tuple[str, ...], Path]
) -> None:
    rclone, root = cloud
    (held,) = _stored(root, b'held')
    objects = RcloneObjects('bucket:', rclone, CAP)
    arrived = objects.fetch_all([SHA, held], tmp_path / 'all', lock={SHA, held})
    assert list(arrived) == [held]
    with pytest.raises(ObjectRefused, match='copyto exited'):
        objects.fetch(SHA, tmp_path / 'big.bin', lock={SHA})
    assert objects.fetch_all([SHA], tmp_path / 'none', lock={SHA}) == {}


def test_one_object_arriving_with_other_bytes_refuses_the_whole_batch_and_leaves_nothing(
    tmp_path: Path, cloud: tuple[tuple[str, ...], Path]
) -> None:
    rclone, root = cloud
    named = _stored(root, b'one', b'two')
    (root / 'bucket' / OBJECTS_PREFIX / named[1]).write_bytes(b'tampered')
    with pytest.raises(ArrivalMismatch, match=named[1][:16]):
        RcloneObjects('bucket:', rclone, CAP).fetch_all(named, tmp_path / 'in' / 'all', lock=named)
    assert list((tmp_path / 'in').iterdir()) == []


def test_a_batch_naming_one_object_the_lock_does_not_is_refused_before_the_remote_is_asked(
    tmp_path: Path, cloud: tuple[tuple[str, ...], Path]
) -> None:
    rclone, root = cloud
    named = _stored(root, b'one', b'two')
    objects = RcloneObjects('bucket:', rclone, CAP)
    with pytest.raises(NotLocked, match=named[1][:16]):
        objects.fetch_all(named, tmp_path / 'all', lock=named[:1])
    assert objects.fetch_all([], tmp_path / 'all', lock=named) == {}
    assert _calls(root) == [], 'neither question reaches the remote'


def test_a_batch_the_remote_refuses_is_refused_and_leaves_nothing(
    tmp_path: Path, cloud: tuple[tuple[str, ...], Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    rclone, root = cloud
    named = _stored(root, b'one')
    monkeypatch.setenv('FAKE_RCLONE_UNREACHABLE', '1')
    with pytest.raises(ObjectRefused, match='connection refused'):
        RcloneObjects('bucket:', rclone, CAP).fetch_all(named, tmp_path / 'in' / 'all', lock=named)
    assert list((tmp_path / 'in').iterdir()) == []


@pytest.mark.parametrize('sha', ['ABC', 'g' * 64, 'a' * 63])
def test_a_malformed_sha_is_refused(sha: str) -> None:
    with pytest.raises(ObjectRefused, match='sha256'):
        RcloneObjects('bucket:', ('rclone',), CAP).key(sha)


def test_no_rclone_named_is_refused_with_its_door() -> None:
    """The pinned rclone is the caller's to name: an empty argv is never a PATH guess."""
    with pytest.raises(ObjectRefused, match='rclone'):
        RcloneObjects('bucket:', (), CAP)


def test_a_store_without_a_positive_cap_is_refused() -> None:
    """The cap is never absent or zero: an uncapped store is not a store this door writes."""
    with pytest.raises(ObjectRefused, match='objects_cap'):
        RcloneObjects('bucket:', ('rclone',), 0)


def test_a_bare_remote_takes_the_key_relative_never_from_the_root() -> None:
    assert RcloneObjects('bucket:', ('rclone',), CAP).at('sha256/x') == 'bucket:sha256/x'
    assert RcloneObjects('drive:base/', ('rclone',), CAP).at('k') == 'drive:base/k'


def _checkout(tmp_path: Path) -> Path:
    tree = tmp_path / 'repo'
    tree.mkdir()
    subprocess.run([_GIT, 'init', '-q', str(tree)], check=True)
    (tree / '.gitignore').write_text('output/\n', encoding='utf-8')
    return tree


def test_the_locks_of_a_checkout_name_the_objects(tmp_path: Path) -> None:
    """The three lock files, tracked or new; a lock under an ignored tree or by another name names nothing."""
    tree = _checkout(tmp_path)
    named = {
        'data/cases/ipm/references.lock': 'a',
        'references.lock': 'b',
        'tests/baselines.lock': 'c',
        'migration/baselines.lock': 'd',
    }
    stray = {'output/references.lock': 'e', 'tests/other.lock': 'f', 'docs/baselines.lock': '9'}
    for path, digit in {**named, **stray}.items():
        (tree / path).parent.mkdir(parents=True, exist_ok=True)
        (tree / path).write_text(json.dumps({'name': path, 'sha256': digit * 64}) + '\n', encoding='utf-8')
    assert lock_named(tree) == {digit * 64 for digit in named.values()}


def test_a_directory_that_is_no_checkout_has_no_locks_to_read(tmp_path: Path) -> None:
    with pytest.raises(ObjectRefused, match='not a git checkout'):
        lock_named(tmp_path / 'absent')


def _family(*, objects: str | None = 'bucket:vault') -> Storage:
    remote = {'type': 's3', 'secret_keys': ['secret_access_key']}
    keys = {'objects': objects, 'objects_cap': '20 GiB'} if objects else {}
    return declared({}, {'storage': {'remotes': {'bucket': remote}, **keys}})


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A user home of its own: the pinned bin directory and the rendered config both resolve under *tmp_path*."""
    for name in ('HOME', 'USERPROFILE'):
        monkeypatch.setenv(name, str(tmp_path / 'user'))
    monkeypatch.setenv('LOCALAPPDATA', str(tmp_path / 'local'))
    return tmp_path


def _placed(*, rclone: bool = True, config: bool = True) -> tuple[Path, Path]:
    exe = home.pinned_bin() / ('rclone.exe' if sys.platform == 'win32' else 'rclone')
    conf = RCLONE_CONFIG.expanduser()
    for there, wanted in ((exe, rclone), (conf, config)):
        if wanted:
            there.parent.mkdir(parents=True, exist_ok=True)
            there.write_bytes(b'')
    return exe, conf


@pytest.mark.parametrize(
    ('windows', 'environ', 'expected'),
    [(False, {'HOME': '/h/u'}, Path('/h/u/.local/bin')), (True, {'LOCALAPPDATA': 'C:/L'}, Path('C:/L/dev-lab/bin'))],
)
def test_the_pinned_bin_is_user_space_per_os(windows: bool, environ: dict[str, str], expected: Path) -> None:  # noqa: FBT001
    assert home.pinned_bin(windows=windows, host=hostenv.context(environ)) == expected


def test_the_declared_store_carries_the_family_cap_the_pinned_rclone_and_the_rendered_config(machine: Path) -> None:
    """No argument: the product reads all three from the machine, never from dev-lab and never from PATH."""
    exe, conf = _placed()
    objects = declared_objects(_family())
    assert objects is not None
    assert (objects.remote, objects.cap) == ('bucket:vault', 20 * 1024**3)
    assert objects.rclone == (str(exe), f'--config={conf}'), 'every call reads the rendered config, never a default'
    assert conf.is_relative_to(machine)
    assert objects.held == home.part('cache') / HELD, 'one folder for every process of the account'


def test_an_absent_pinned_rclone_is_refused_with_its_door_even_on_path(
    machine: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PLANTED CONTROL: an rclone on PATH is not the pinned one, so it is still refused by name."""
    _placed(rclone=False)
    stray = machine / 'path'
    stray.mkdir()
    (stray / ('rclone.exe' if sys.platform == 'win32' else 'rclone')).write_bytes(b'')
    monkeypatch.setenv('PATH', str(stray))
    with pytest.raises(RcloneAbsent, match=r'toolrelease install rclone'):
        declared_objects(_family())
    with pytest.raises(RcloneAbsent):
        rclone_exe()


def test_an_unrendered_config_is_refused_with_its_door(machine: Path) -> None:
    """PLANTED CONTROL: the pinned rclone is there, the rendered config is not."""
    del machine
    _placed(config=False)
    with pytest.raises(ConfigUnrendered, match=r'storage render'):
        declared_objects(_family())


def test_explicit_rclone_and_config_are_the_caller_s(tmp_path: Path) -> None:
    """dev-lab's reach door renders to its own ``--to`` and names its rclone: both pass through unchecked."""
    conf = tmp_path / 'c.conf'
    objects = declared_objects(_family(), rclone=('fake',), config=conf)
    assert objects is not None
    assert objects.rclone == ('fake', f'--config={conf}')
    assert objects.held is None, 'a store the caller names keeps nothing in the machine home'


def test_an_undeclared_store_is_none_and_resolves_nothing(machine: Path) -> None:
    """PLANTED CONTROL: no ``[storage] objects`` -- ``None`` with no rclone and no config placed (no refusal)."""
    del machine
    assert declared_objects(_family(objects=None)) is None


def test_transitional_runs_store_reads_but_never_uploads_uncapped(tmp_path: Path) -> None:
    """TRANSITIONAL (user ruling 2026-12-02): a runs-only family builds the store; put refuses naming objects_cap."""
    remote = {'type': 's3', 'secret_keys': ['secret_access_key']}
    held = declared({}, {'storage': {'remotes': {'bucket': remote}, 'runs': 'bucket:vault'}})
    store = declared_objects(held, rclone=('rclone',), config=tmp_path / 'rclone.conf')
    assert store is not None
    assert (store.remote, store.cap) == ('bucket:vault', None)
    data = tmp_path / 'ref.txt'
    data.write_text('x', encoding='utf-8')
    object.__setattr__(store, '_listed', lambda _key: None)
    with pytest.raises(OverCapacity, match='objects_cap'):
        store.put(data, lock={file_sha256(data)}, kind=REFERENCE)
