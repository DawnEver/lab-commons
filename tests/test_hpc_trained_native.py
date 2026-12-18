"""A TRAINED native (e.g. profile-guided) runs its build as a Slurm job and is selected per job (2026-11-27).

User ruling 2026-11-27: a research job's artifact must be able to carry the consumer's production (PGO) kernel, not
only the plain release build. Design: ``.claude/memory/2026/11/27/a-trained-native-build-runs-as-a-slurm-job.md``.

The last tests REALLY run the artifact build in bash with fake doors -- ``git`` archives a fixture tree, ``uv`` makes
a venv, ``sbatch`` runs the job script it is handed (as ``--wait`` would) and records its argv -- so the job script's
quoting, its inherited environment and the PROVENANCE gate are exercised, not only spelled. No cluster.
"""

from __future__ import annotations

import shutil
import subprocess
import tarfile
from pathlib import Path
from typing import TYPE_CHECKING, Final

import pytest

from lab_commons.hpc import artifact as artifact_module
from lab_commons.hpc.artifact import artifact_path, artifact_script, build_partitions, enter_lines
from lab_commons.hpc.builds import PLAIN, TRAINED, builds_at, read_builds
from lab_commons.hpc.config import JobSpec, load_config
from lab_commons.hpc.declared import InvalidDeclaration
from lab_commons.hpc.grants import Grant
from lab_commons.hpc.jobs import built_config, ensure_artifact
from lab_commons.hpc.shell import RunSpec
from lab_commons.hpc.tree import NotSubmitted

if TYPE_CHECKING:
    from collections.abc import Callable

_GIT: Final = shutil.which('git') or 'git'
URL: Final = 'https://example.invalid/o/r.git'

PLAIN_ONLY: Final = """[project]
name = "x"
[project.optional-dependencies]
dev = ["pytest"]
rust = ["maturin"]
[tool.dev_lab.dep]
extras = ["dev"]
needs = { rust = "rust" }
[tool.lab_commons.hpc]
dependency_inputs = ["pyproject.toml", "uv.lock"]
source_roots = ["src"]
[tool.lab_commons.hpc.native]
inputs = ["rust"]
build = "make plain"
"""
TRAINED_TABLE: Final = """[tool.lab_commons.hpc.native.trained]
prefetch = "cargo fetch"
inputs = ["src"]
build = "make pgo"
needs = ["rust"]
cpus = 32
mem = "64 GiB"
wall = "50 min"
"""
DECLARED: Final = PLAIN_ONLY + TRAINED_TABLE


GRANT: Final = Grant(
    user='u',
    hosts=('login',),
    slurm_account='acct',
    partitions=('shortq', 'defq', 'ampereq'),
    qos={'ampereq': 'free'},
    setup=('module load git',),
    exclude_nodes=('bad1',),
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        [_GIT, '-C', str(repo), *args], capture_output=True, text=True, encoding='utf-8', check=True
    ).stdout.strip()


def _commit(repo: Path, files: dict[str, str]) -> str:
    """Commit *files* into *repo* (made when absent); the new sha."""
    if not repo.exists():
        repo.mkdir(parents=True)
        _git(repo, 'init', '-q')
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding='utf-8')
    _git(repo, 'add', '-A', '.')
    _git(repo, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '-m', 'c')
    return _git(repo, 'rev-parse', 'HEAD')


@pytest.fixture
def sha_of(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / 'repo'
    files = {'pyproject.toml': DECLARED, 'uv.lock': 'rev = "1"', 'rust/lib.rs': 'fn x() {}', 'src/x.py': ''}
    return repo, _commit(repo, files)


def test_the_trained_build_is_declared_beside_the_plain_one_which_stays_selectable() -> None:
    builds = read_builds(DECLARED)
    assert builds.native_build == 'make plain'
    assert builds.trained is not None
    assert (builds.trained.prefetch, builds.trained.build, builds.trained.needs) == (
        'cargo fetch',
        'make pgo',
        ('rust',),
    )
    assert (builds.trained.cpus, builds.trained.mem_gb, builds.trained.wall_s) == (32, 64.0, 3000)
    assert builds.trained.inputs == ('src',)
    assert read_builds(PLAIN_ONLY).trained is None


def test_a_trained_table_names_its_build_and_its_cost() -> None:
    for missing in ('build = "make pgo"\n', 'cpus = 32\n', 'mem = "64 GiB"\n', 'wall = "50 min"\n'):
        with pytest.raises(InvalidDeclaration, match='trained'):
            read_builds(DECLARED.replace(missing, ''))
    with pytest.raises(InvalidDeclaration, match='trained'):
        read_builds(DECLARED.replace('needs = ["rust"]\n', 'unknown = 1\n'))


def test_the_trained_native_has_its_own_key_and_its_env_carries_the_build_needs(sha_of: tuple[Path, str]) -> None:
    repo, sha = sha_of
    plain = builds_at(repo, sha, python='3.13')
    trained = builds_at(repo, sha, python='3.13', native=TRAINED)
    assert (plain.native, trained.native) == (PLAIN, TRAINED)
    assert trained.native_key != plain.native_key, 'a profile is never served as the plain build, nor the reverse'
    assert '--extra rust' in trained.install
    assert '--extra rust' not in plain.install, 'only the trained build needs its build tools'
    # what the training reads keys the trained native only: a profile is retrained on the tree that drives it
    moved = _commit(repo, {'src/x.py': 'changed = 1\n'})
    assert builds_at(repo, moved, python='3.13', native=TRAINED).native_key != trained.native_key
    assert builds_at(repo, moved, python='3.13').native_key == plain.native_key


def test_the_declared_stamp_keys_and_stamps_the_trained_native_too(tmp_path: Path) -> None:
    """The consumer's identity doors gate a trained native as they gate the plain one (user ruling D196 A)."""
    doors = 'stamp = "stamp-it"\ncheck = "check-it"\n'
    table = PLAIN_ONLY.replace('build = "make plain"\n', 'build = "make plain"\n' + doors) + TRAINED_TABLE
    files = {'pyproject.toml': table, 'uv.lock': '', 'rust/lib.rs': '', 'src/x.py': ''}
    stamped = _commit(tmp_path / 'stamped', files)
    unstamped = _commit(tmp_path / 'unstamped', {**files, 'pyproject.toml': DECLARED})
    trained = builds_at(tmp_path / 'stamped', stamped, python='3.13', native=TRAINED)
    bare = builds_at(tmp_path / 'unstamped', unstamped, python='3.13', native=TRAINED)
    assert trained.native_key != bare.native_key, 'a native built before its stamp was declared is never reused'
    script = artifact_script(RunSpec(sha=stamped, repo_url=URL, builds=trained), grant=GRANT)
    job = script[script.index('#!/bin/bash') :]
    assert job.index('make pgo') < job.index('stamp-it'), 'the job stamps what it built'
    assert script.index('sbatch --wait') < script.rindex('check-it'), 'and the login node checks it before packing'


def test_a_derived_native_can_be_trained(tmp_path: Path) -> None:
    """A repo whose native is derived (an editable path source with a Cargo.toml) declares only the trained table."""
    table = (
        PLAIN_ONLY.split('[tool.lab_commons.hpc.native]')[0]
        + '[tool.uv.sources]\nx-native = { path = "rust/x", editable = true }\n'
        + TRAINED_TABLE
    )
    files = {'pyproject.toml': table, 'uv.lock': '', 'rust/x/Cargo.toml': '[package]\nname = "x"\n', 'src/x.py': ''}
    repo = tmp_path / 'repo'
    sha = _commit(repo, files)
    trained = builds_at(repo, sha, python='3.13', native=TRAINED)
    assert trained.native_inputs == ('rust/x',)
    assert trained.native_key != builds_at(repo, sha, python='3.13').native_key


def test_a_trained_native_with_no_native_to_train_is_refused_by_name(tmp_path: Path) -> None:
    table = PLAIN_ONLY.split('[tool.lab_commons.hpc.native]')[0] + TRAINED_TABLE
    repo = tmp_path / 'repo'
    sha = _commit(repo, {'pyproject.toml': table, 'uv.lock': '', 'src/x.py': ''})
    with pytest.raises(InvalidDeclaration, match='no native to train'):
        builds_at(repo, sha, python='3.13', native=TRAINED)


def test_a_trained_native_on_a_commit_that_declares_none_is_refused_by_name(tmp_path: Path) -> None:
    repo = tmp_path / 'repo'
    sha = _commit(repo, {'pyproject.toml': PLAIN_ONLY})
    with pytest.raises(InvalidDeclaration, match=r'native\.trained'):
        builds_at(repo, sha, python='3.13', native=TRAINED)


def test_the_trained_artifact_is_its_own_file() -> None:
    assert artifact_path('a' * 40).endswith('/' + 'a' * 40 + '.tar.gz')
    assert artifact_path('a' * 40, native=TRAINED).endswith('/' + 'a' * 40 + '.trained.tar.gz')
    assert any('.trained.tar.gz' in line for line in enter_lines('a' * 40, native=TRAINED))
    assert not any('.trained.' in line for line in enter_lines('a' * 40)), 'PLANTED CONTROL: plain enters plain'


def test_a_build_asks_the_partitions_that_need_no_qos() -> None:
    assert build_partitions(GRANT) == (('shortq', 'defq'), '')
    only_special = Grant(user='u', hosts=('h',), slurm_account='a', partitions=('gpu',), qos={'gpu': 'free'})
    assert build_partitions(only_special) == (('gpu',), 'free'), 'a grant with only special partitions uses its qos'


def test_the_trained_build_runs_in_a_slurm_job_of_the_grant_after_a_login_node_prefetch(
    sha_of: tuple[Path, str],
) -> None:
    repo, sha = sha_of
    spec = RunSpec(sha=sha, repo_url=URL, builds=builds_at(repo, sha, python='3.13', native=TRAINED))
    script = artifact_script(spec, grant=GRANT)
    assert 'sbatch --wait' in script
    for directive in ('--account=acct', '--partition=shortq,defq', '--cpus-per-task=32', '--mem=65536M',
                      '--time=50', '--exclude=bad1'):  # fmt: skip
        assert directive in script, directive
    assert 'ampereq' not in script, 'a partition that needs a qos is not a build partition'
    assert 'cargo fetch' in script
    assert script.index('cargo fetch') < script.index('sbatch --wait'), 'the network step runs on the login node'
    assert 'make pgo' in script
    assert 'make plain' not in script, 'no fallback to the plain build'
    assert 'PROVENANCE' in script
    assert '.trained.tar.gz' in script
    assert 'mktemp -d "${TMPDIR:-/tmp}/lab-ci-artifact' not in script, 'the compute node must see what it builds from'
    # planted control: the plain build runs inline on the login node, with no job
    plain = artifact_script(RunSpec(sha=sha, repo_url=URL, builds=builds_at(repo, sha, python='3.13')))
    assert 'sbatch' not in plain
    assert 'make plain' in plain


def test_a_trained_build_needs_the_grant_it_runs_on(sha_of: tuple[Path, str]) -> None:
    repo, sha = sha_of
    spec = RunSpec(sha=sha, repo_url=URL, builds=builds_at(repo, sha, python='3.13', native=TRAINED))
    with pytest.raises(ValueError, match='grant'):
        artifact_script(spec)


def test_a_job_selects_the_trained_native_and_enters_its_artifact(tmp_path: Path) -> None:
    job = tmp_path / 'job.toml'
    job.write_text(
        '[job]\nentry = "m:f"\nitems = "i.json"\nsha = "' + 'b' * 40 + f'"\nrepo_url = "{URL}"\nnative = "trained"\n',
        encoding='utf-8',
    )
    config = load_config(job)
    assert config.job.native == TRAINED
    assert any('.trained.tar.gz' in line for line in built_config(config).job.setup)
    job.write_text(job.read_text(encoding='utf-8').replace('"trained"', '"fast"'), encoding='utf-8')
    with pytest.raises(ValueError, match='native'):
        load_config(job)


# -- the build, really run ------------------------------------------------------------------------------------------

#: The trained build's fake: it needs what the prefetch left in the tree and the grant's setup, then leaves a native.
PGO_BUILD: Final = (
    '[ -f prefetched ] && [ "$SETUP_RAN" = 1 ] && mkdir -p "$LAB_CI_NATIVE" && '
    'echo "pgo=true" > "$LAB_CI_NATIVE/PROVENANCE"'
)
RUN_GRANT: Final = Grant(
    user='u', hosts=('login',), slurm_account='acct', partitions=('defq',), setup=('export SETUP_RAN=1',)
)


def _bash() -> str:
    bash = shutil.which('bash')
    if bash is None:
        pytest.skip('no bash on this host to run the artifact build')
    return bash


def _msys(path: Path | str) -> str:
    """*path* as Git Bash names it on Windows (``C:/x`` -> ``/c/x``): GNU tar reads ``C:`` as a remote host."""
    text = Path(path).as_posix()
    return f'/{text[0].lower()}{text[2:]}' if text[1:3] == ':/' else text


def _runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Callable[[str, str | None], str], Path]:
    """A login node in bash with fake ``git``/``uv``/``flock``/``sbatch``; its runner and its account root."""
    bash, root = _bash(), tmp_path / 'root'
    commit, bin_dir = tmp_path / 'commit', tmp_path / 'bin'
    (commit / 'src').mkdir(parents=True)
    (commit / 'src' / 'x.py').write_text('', encoding='utf-8')
    for made in (root, bin_dir):
        made.mkdir()
    scripts = {
        'git': f'#!/bin/sh\ncase " $* " in *" archive "*) exec tar -c -C "{_msys(commit)}" . ;; esac\n',
        'uv': '#!/bin/sh\n[ "$1" = venv ] || exit 0\nfor e; do :; done\nmkdir -p "$e/bin"\n'
        'printf \'#!/bin/sh\\n\' > "$e/bin/python"\nchmod +x "$e/bin/python"\n',
        'flock': '#!/bin/sh\nexit 0\n',
        # --wait: the job runs to its end before sbatch returns; its argv is kept for the test to read
        'sbatch': '#!/bin/sh\nprintf \'%s\\n\' "$@" > "$LAB_ROOT/sbatch.argv"\nfor a; do :; done\n'
        'bash "$a" > "$LAB_ROOT/job.out" 2>&1 || exit 1\necho 4242\n',
    }
    for name, text in scripts.items():
        (bin_dir / name).write_bytes(text.encode())
        (bin_dir / name).chmod(0o755)  # Git Bash runs any shebang file; Linux only an executable one
    head = f'export LAB_ROOT={_msys(root)} TMPDIR={_msys(tmp_path)} PATH="{_msys(bin_dir)}:$PATH"\n'

    def run(script: str, _stdin: str | None) -> str:
        path = tmp_path / 'login.sh'
        path.write_bytes((head + script + '\n').encode())
        done = subprocess.run(
            [bash, _msys(path)], capture_output=True, text=True, encoding='utf-8', check=False, timeout=120
        )
        assert done.returncode == 0, done.stderr
        return done.stdout

    monkeypatch.setattr(artifact_module, 'fetch', lambda *_a: None)
    return run, root


def _trained_repo(tmp_path: Path, build: str) -> tuple[Path, str]:
    table = DECLARED.replace('prefetch = "cargo fetch"', 'prefetch = "touch prefetched"').replace(
        'build = "make pgo"', f"build = '{build}'"
    )
    repo = tmp_path / 'repo'
    return repo, _commit(repo, {'pyproject.toml': table, 'uv.lock': '', 'rust/lib.rs': '', 'src/x.py': ''})


def test_ensure_artifact_builds_the_trained_native_in_a_job_and_packs_its_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run, root = _runner(tmp_path, monkeypatch)
    repo, sha = _trained_repo(tmp_path, PGO_BUILD)
    job = JobSpec(name='bench', sha=sha, repo_url=URL, native=TRAINED)
    built = ensure_artifact(job, repo, RUN_GRANT, run=run)
    assert built.endswith(f'artifacts/{sha}.trained.tar.gz')
    with tarfile.open(root / 'artifacts' / f'{sha}.trained.tar.gz') as tar:
        member = tar.extractfile('./native/PROVENANCE')
        assert member is not None
        assert member.read() == b'pgo=true\n', 'the trained native is what the job unpacks'
    argv = (root / 'sbatch.argv').read_text(encoding='utf-8').splitlines()
    assert {'--wait', '--account=acct', '--partition=defq', '--cpus-per-task=32'} <= set(argv)
    assert 'pgo=true' in capsys.readouterr().out, 'the provenance is said where the artifact is made'
    # an artifact that exists is reused: no second job
    (root / 'sbatch.argv').unlink()
    assert ensure_artifact(job, repo, RUN_GRANT, run=run) == built
    assert not (root / 'sbatch.argv').exists()


def test_a_trained_native_without_provenance_refuses_the_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, root = _runner(tmp_path, monkeypatch)
    repo, sha = _trained_repo(tmp_path, 'mkdir -p "$LAB_CI_NATIVE"')
    with pytest.raises(NotSubmitted, match='PROVENANCE'):
        ensure_artifact(JobSpec(name='bench', sha=sha, repo_url=URL, native=TRAINED), repo, RUN_GRANT, run=run)
    assert not (root / 'artifacts' / f'{sha}.trained.tar.gz').exists(), 'nothing is packed, so nothing submits'


def test_ensure_artifact_builds_the_plain_native_inline_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PLANTED CONTROL: the default native is the plain build, made on the login node with no job."""
    run, root = _runner(tmp_path, monkeypatch)
    repo, _ = _trained_repo(tmp_path, PGO_BUILD)
    table = (repo / 'pyproject.toml').read_text(encoding='utf-8')
    sha = _commit(repo, {'pyproject.toml': table.replace('make plain', 'mkdir -p $LAB_CI_NATIVE')})
    built = ensure_artifact(JobSpec(name='bench', sha=sha, repo_url=URL), repo, RUN_GRANT, run=run)
    assert built.endswith(f'artifacts/{sha}.tar.gz')
    assert not (root / 'sbatch.argv').exists()


def test_ensure_artifact_needs_a_commit(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match='sha'):
        ensure_artifact(JobSpec(name='bench'), tmp_path, RUN_GRANT, run=lambda _s, _i: '')
