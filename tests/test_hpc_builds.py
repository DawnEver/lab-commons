"""Cluster build reuse keyed by declared inputs, and the collection cache.

The collector is exercised by REALLY running it (git + pytest in a temporary repository), because what it
saves is a pytest call: a fake could not show which files it collected again.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Final

import pytest

from lab_commons.hpc import builds as builds_module
from lab_commons.hpc.builds import ItemWall, builds_at, read_builds
from lab_commons.hpc.config import load_config

_GIT: Final = shutil.which('git') or 'git'
COLLECTOR: Final = Path(__file__).parents[1] / 'src' / 'lab_commons' / 'hpc' / 'collect.py'

PYPROJECT: Final = """[project]
name = "x"
[tool.lab_commons.hpc]
dependency_inputs = ["pyproject.toml", "uv.lock"]
source_roots = ["src"]
native = { inputs = ["rust"], build = "make" }
"""


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        [_GIT, '-C', str(repo), *args], capture_output=True, text=True, encoding='utf-8', check=True
    ).stdout.strip()


def _commit(repo: Path, files: dict[str, str]) -> str:
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding='utf-8')
    _git(repo, 'add', '-A', '.')
    _git(repo, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '-m', 'c')
    return _git(repo, 'rev-parse', 'HEAD')


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / 'repo'
    path.mkdir()
    _git(path, 'init', '-q')
    return path


def test_the_declaration_is_read_once_and_refuses_a_shared_venv_without_source_roots() -> None:
    builds = read_builds(PYPROJECT)
    assert (builds.dependency_inputs, builds.source_roots) == (('pyproject.toml', 'uv.lock'), ('src',))
    assert (builds.native_inputs, builds.native_build) == (('rust',), 'make')
    assert read_builds('[project]\nname = "x"\n').dependency_inputs == ()
    with pytest.raises(ValueError, match='needs source_roots'):
        read_builds('[tool.lab_commons.hpc]\ndependency_inputs = ["uv.lock"]\n')


def test_a_shared_venv_holds_dependencies_only_so_each_tree_imports_its_own_project() -> None:
    """A shared venv's install never carries the project, which would point into one tree.

    Measured 2026-10-25 (numerics-lab #33): an editable project install in a SHARED venv points at the tree that
    built it, so every later sha reusing the venv imported -- or failed to import -- the FIRST tree's project.
    """
    shared = '[tool.lab_commons.hpc]\ndependency_inputs = ["uv.lock"]\nsource_roots = ["src"]\n'
    assert read_builds(shared).install == 'uv sync --frozen --no-install-project'
    # planted control: a venv per commit belongs to its one tree, so it installs the project
    assert read_builds('[tool.lab_commons.hpc]\n').install == 'uv sync --frozen'


EXTRAS: Final = """[project]
name = "x"
[project.optional-dependencies]
dev = ["pytest"]
learn = ["torch"]
[tool.dev_lab.dep]
extras = ["dev"]
needs = { learn = "learn" }
[tool.lab_commons.hpc]
"""


def test_the_install_is_derived_for_the_need_set_so_a_part_needing_nothing_heavy_builds_nothing_heavy() -> None:
    assert read_builds(EXTRAS).install == 'uv sync --frozen --extra dev'
    assert read_builds(EXTRAS, ('learn',)).install == 'uv sync --frozen --extra dev --extra learn'


def test_a_declared_install_is_retired_and_refused_by_name() -> None:
    with pytest.raises(ValueError, match='install is retired'):
        read_builds('[tool.lab_commons.hpc]\ninstall = "uv sync --all-extras"\n')


def test_optional_dependencies_without_declared_extras_are_refused() -> None:
    undeclared = EXTRAS.replace('[tool.dev_lab.dep]\nextras = ["dev"]\nneeds = { learn = "learn" }\n', '')
    with pytest.raises(ValueError, match=r'no \[tool.dev_lab.dep\] extras'):
        read_builds(undeclared)


def test_a_new_sha_with_unchanged_inputs_keeps_both_keys_and_a_changed_input_moves_only_its_own(repo: Path) -> None:
    first = _commit(repo, {'pyproject.toml': PYPROJECT, 'uv.lock': 'a', 'src/m.py': '1', 'rust/lib.rs': 'r'})
    source_only = _commit(repo, {'src/m.py': '2'})
    native_moved = _commit(repo, {'rust/lib.rs': 's'})
    lock_moved = _commit(repo, {'uv.lock': 'b'})
    keys = [builds_at(repo, sha, python='3.13') for sha in (first, source_only, native_moved)]
    assert keys[0].env_key == keys[1].env_key == keys[2].env_key, 'a source edit or a rust edit keeps the venv'
    assert keys[0].native_key == keys[1].native_key != keys[2].native_key
    moved = builds_at(repo, lock_moved, python='3.13')
    assert moved.env_key != keys[0].env_key
    learn = (
        '[project.optional-dependencies]\nlearn = ["torch"]\n'
        '[tool.dev_lab.dep]\nextras = []\nneeds = {learn = "learn"}\n'
    )
    needing = _commit(repo, {'pyproject.toml': PYPROJECT + learn})
    plain = builds_at(repo, needing, python='3.13')
    assert builds_at(repo, needing, python='3.13', needs=('learn',)).env_key != plain.env_key, 'one venv per need-set'


UNDECLARED: Final = (
    '[project]\nname = "x"\n[project.optional-dependencies]\ndev = ["pytest"]\n'
    '[tool.dev_lab.dep]\nextras = ["dev"]\n[tool.lab_commons.hpc]\n'
)


def test_every_env_is_keyed_by_every_input_that_builds_it_even_with_no_declared_inputs(repo: Path) -> None:
    """PLANTED, the 2026-10-10 resubmit: a corrected install MUST move the key, or the old env is reused."""
    first = _commit(repo, {'pyproject.toml': UNDECLARED})
    wrong = builds_at(repo, first, python='3.13')
    assert wrong.env_key, 'no env goes unkeyed'
    fixed = _commit(repo, {'pyproject.toml': UNDECLARED.replace('extras = ["dev"]', 'extras = []')})
    assert builds_at(repo, fixed, python='3.13').env_key != wrong.env_key
    assert builds_at(repo, first, python='3.12').env_key != wrong.env_key, 'the interpreter request is an input'
    needing = _commit(repo, {'pyproject.toml': UNDECLARED + 'needs = ["cargo"]\n'})
    assert builds_at(repo, needing, python='3.13').needs == ('cargo',)
    assert builds_at(repo, needing, python='3.13').env_key != wrong.env_key, 'the needs are an input'
    assert builds_at(repo, first, python='3.13') == wrong, 'and an unchanged recipe reuses'


def test_a_commit_declaring_no_hpc_table_is_refused_naming_the_table(repo: Path) -> None:
    sha = _commit(repo, {'pyproject.toml': '[project]\nname = "x"\n'})
    with pytest.raises(ValueError, match=r'declares no \[tool\.lab_commons\.hpc\] table'):
        builds_at(repo, sha, python='3.13')


def _collect(repo: Path, cache: Path) -> list[str]:
    out = cache.parent / 'collected.txt'
    argv = [sys.executable, str(COLLECTOR), '--cache', str(cache), '--key', 'k', '--out', str(out), '--', 'tests']
    subprocess.run(argv, cwd=repo, check=True)
    return out.read_text(encoding='utf-8').splitlines()


def test_one_tree_is_collected_once_and_any_change_of_it_collects_again(repo: Path, tmp_path: Path) -> None:
    _commit(
        repo,
        {
            'tests/a/test_rule.py': RULES,
            'tests/a/rules.txt': 'A',
            'tests/b/test_rule.py': RULES,
            'tests/b/rules.txt': 'B',
            # its own [tool.pytest.ini_options] anchors the inner rootdir: the test's tmp may lie inside a checkout
            'pyproject.toml': '[project]\nname = "x"\n[tool.pytest.ini_options]\naddopts = "--import-mode=importlib"\n',
        },
    )
    cache = tmp_path / 'cache'
    both = ['tests/a/test_rule.py::test_rule[A]', 'tests/b/test_rule.py::test_rule[B]']
    assert _collect(repo, cache) == both
    [store] = cache.iterdir()  # ONE file per tree
    assert _collect(repo, cache) == both, 'two directories holding one same test file keep their own ids'
    store.write_text(json.dumps(['tests/a/test_rule.py::from_the_cache']), encoding='utf-8')
    assert _collect(repo, cache) == ['tests/a/test_rule.py::from_the_cache'], 'the same tree is answered from the cache'
    _commit(repo, {'tests/b/rules.txt': 'B C'})
    assert _collect(repo, cache) == [*both, 'tests/b/test_rule.py::test_rule[C]'], 'the data an id comes from moved'
    kept = len(list(cache.iterdir()))
    _commit(repo, {'tests/test_broken.py': 'import nowhere_at_all\n'})
    assert _collect(repo, cache)[-1].startswith('ERROR tests/test_broken.py')
    assert len(list(cache.iterdir())) == kept, 'a tree that failed to collect is never cached'


#: A test file whose parameters are its directory's data, as two directories may hold it word for word.
RULES: Final = """from pathlib import Path

import pytest


@pytest.mark.parametrize('rule', Path(__file__).with_name('rules.txt').read_text().split())
def test_rule(rule):
    pass
"""


GIT_DEPENDENT: Final = PYPROJECT.replace(
    '[tool.lab_commons.hpc]',
    'dependencies = ["dep-a @ git+https://forge.invalid/dep-a"]\n[tool.lab_commons.hpc]',
)


def test_the_lock_keys_the_venv_and_no_remote_is_asked(repo: Path) -> None:
    """PIN + FRESHNESS (2026-10-17): a git dependency's revision is the lock's, so the lock's hash is the key.

    The remote is unresolvable (``.invalid``): a key that asked it would raise. PLANTED CONTROL: a new lock rebuilds.
    """
    before = builds_at(repo, _commit(repo, {'pyproject.toml': GIT_DEPENDENT, 'uv.lock': 'rev = "1"'}), python='3.13')
    assert builds_at(repo, _commit(repo, {'README': 'x'}), python='3.13') == before, 'an unchanged lock reuses'
    after = builds_at(repo, _commit(repo, {'uv.lock': 'rev = "2"'}), python='3.13')
    assert after.env_key != before.env_key, 'a new lock rebuilds the venv'
    assert after.native_key != before.native_key, 'the native build links against the venv it was built in'


def test_the_per_scope_timeout_is_declared_data_and_an_unknown_scope_is_refused() -> None:
    text = '[tool.lab_commons.hpc]\ntimeout = {incremental = "5 min", full = "3000 s"}\n'
    assert read_builds(text).timeout_s == {'incremental': 300, 'full': 3000}
    assert read_builds('[tool.lab_commons.hpc]\n').timeout_s == {}
    with pytest.raises(ValueError, match='timeout'):
        read_builds('[tool.lab_commons.hpc]\ntimeout = {heavy = "50 min"}\n')
    with pytest.raises(ValueError, match=r'timeout\.full = "0 s" must be positive'):
        read_builds('[tool.lab_commons.hpc]\ntimeout = {full = "0 s"}\n')
    with pytest.raises(ValueError, match=r'timeout\.full = 3000 is a bare number'):
        read_builds('[tool.lab_commons.hpc]\ntimeout = {full = 3000}\n')
    with pytest.raises(ValueError, match=r'timeout_s .* is retired.*write timeout = \{ incremental = "300 s" \}'):
        read_builds('[tool.lab_commons.hpc]\ntimeout_s = {incremental = 300}\n')


def test_no_test_wall_passes_the_declared_ceiling_however_inflated_its_measurement() -> None:
    """Ada 2026-10-24..26: eight forge jobs held a core 34-41 h each on ONE test whose wall read 776553..1051465 s.

    The wall was ``multiple`` times a learned kill floor that every wall kill had doubled; nothing capped it, so
    the item runner's kill could never fire before Slurm's. The ceiling holds every wall, measured or not.
    """
    wall = ItemWall(multiple=10, floor_s=300, unmeasured_s=3600, ceiling_s=7200)
    assert wall.bound(104799.0) == 7200, 'the measured floor of the incident, held to the ceiling'
    assert wall.bound(60.0) == 600, 'a sane measurement is untouched'
    assert ItemWall().bound(1e9) == ItemWall().ceiling_s
    text = '[tool.lab_commons.hpc]\nitem_wall = {ceiling = "30 min"}\n'
    assert read_builds(text).item_wall.ceiling_s == 1800
    assert read_builds(text).item_wall.bound(None) == 1800, 'the unmeasured default is held too'
    with pytest.raises(ValueError, match='floor may not pass ceiling'):
        read_builds('[tool.lab_commons.hpc]\nitem_wall = {ceiling = "200 s"}\n')


def test_the_per_test_wall_is_declared_data_with_one_set_of_defaults() -> None:
    text = '[tool.lab_commons.hpc]\nitem_wall = {multiple = 5, floor = "2 min"}\n'
    assert read_builds(text).item_wall == ItemWall(multiple=5, floor_s=120)
    assert read_builds('[tool.lab_commons.hpc]\n').item_wall == ItemWall()
    assert ItemWall(multiple=5, floor_s=120).bound(100.0) == 500
    assert ItemWall(multiple=5, floor_s=120).bound(1.0) == 120
    assert ItemWall(unmeasured_s=900).bound(None) == 900
    with pytest.raises(ValueError, match='item_wall'):
        read_builds('[tool.lab_commons.hpc]\nitem_wall = {ceiling = 3}\n')
    with pytest.raises(ValueError, match=r'item_wall\.floor = "0 s" must be positive'):
        read_builds('[tool.lab_commons.hpc]\nitem_wall = {floor = "0 s"}\n')
    with pytest.raises(ValueError, match='item_wall'):
        read_builds('[tool.lab_commons.hpc]\nitem_wall = {multiple = "5 s"}\n')
    with pytest.raises(ValueError, match=r'item_wall floor_s = 120 is retired.*write floor = "120 s"'):
        read_builds('[tool.lab_commons.hpc]\nitem_wall = {floor_s = 120}\n')


def test_a_job_declares_the_needs_its_environment_serves(tmp_path: Path) -> None:
    """``[job] needs`` names the need-set the job's venv is built for (lab_commons.extras), read as data."""
    path = tmp_path / 'job.toml'
    path.write_text('[job]\nentry = "x"\nneeds = ["learn"]\n', encoding='utf-8')
    assert load_config(path).job.needs == ('learn',)
    path.write_text('[job]\nentry = "x"\n', encoding='utf-8')
    assert load_config(path).job.needs == (), 'planted control: an undeclared job needs nothing heavy'


STAMPED: Final = PYPROJECT.replace(
    'build = "make" }', 'build = "make", stamp = "python -m s --stamp", check = "python -m s --check" }'
)


def test_the_native_stamp_and_check_are_declared_together_and_the_stamp_keys_the_native(repo: Path) -> None:
    """User ruling D196 A: a build made before its stamp was declared is never reused unstamped."""
    builds = read_builds(STAMPED)
    assert (builds.native_stamp, builds.native_check) == ('python -m s --stamp', 'python -m s --check')
    for half in ('stamp = "python -m s --stamp"', 'check = "python -m s --check"'):
        with pytest.raises(ValueError, match='stamp and check are declared together'):
            read_builds(PYPROJECT.replace('build = "make" }', f'build = "make", {half} }}'))
    alone = read_builds(NO_NATIVE_TABLE + DOORS)
    assert (alone.native_build, alone.native_stamp) == ('', 'python -m s --stamp'), 'doors alone: build derived'
    plain = builds_at(
        repo, _commit(repo, {'pyproject.toml': PYPROJECT, 'uv.lock': 'a', 'rust/lib.rs': 'r'}), python='3.13'
    )
    stamped = builds_at(repo, _commit(repo, {'pyproject.toml': STAMPED}), python='3.13')
    assert stamped.native_key != plain.native_key


NO_NATIVE_TABLE: Final = PYPROJECT.replace('native = { inputs = ["rust"], build = "make" }\n', '')
#: The consumer's own identity doors, declared alone: inputs and build are derived, stamp and check never are.
DOORS: Final = 'native = { stamp = "python -m s --stamp", check = "python -m s --check" }\n'
SOURCES: Final = '[tool.uv.sources]\nx-native = { path = "rust/pybind", editable = true }\n'
EDITABLE_NATIVE: Final = NO_NATIVE_TABLE + DOORS + SOURCES
WORKSPACE: Final = {'rust/Cargo.toml': '[workspace]\n', 'rust/pybind/Cargo.toml': '[package]\n'}


def test_an_undeclared_native_is_derived_and_kept_out_of_the_shared_env(repo: Path) -> None:
    """User ruling D196 A: every consumer is stamped per tree with no config of its own."""
    sha = _commit(repo, {'pyproject.toml': EDITABLE_NATIVE, 'uv.lock': 'a', 'rust/lib.rs': 'r', **WORKSPACE})
    builds = builds_at(repo, sha, python='3.13')
    assert builds.native_inputs == ('rust',), 'the whole cargo workspace is the input'
    assert builds.native_build == 'uv pip install -q --no-deps --target "$LAB_CI_NATIVE" ./rust/pybind'
    assert (builds.native_stamp, builds.native_check) == ('python -m s --stamp', 'python -m s --check')
    assert builds.install.endswith('--no-install-package x-native'), 'the lock-keyed env never holds a tree native'
    assert builds.native_key
    moved = builds_at(repo, _commit(repo, {'rust/lib.rs': 's'}), python='3.13')
    assert moved.native_key != builds.native_key, 'the derived inputs key the native per tree'


def test_a_file_outside_the_workspace_that_the_binary_is_built_from_keys_the_derived_native(repo: Path) -> None:
    """Measured 2026-12-30: a schema table alone moved the consumer's stamp and not the key, so no run was possible."""
    outside = EDITABLE_NATIVE.replace('native = { stamp', 'native = { inputs = ["src/schema"], stamp')
    files = {'uv.lock': 'a', 'rust/lib.rs': 'r', 'src/schema/case.toml': 'a', 'src/x.py': 'a', **WORKSPACE}
    before = builds_at(repo, _commit(repo, {'pyproject.toml': outside, **files}), python='3.13')
    assert before.native_inputs == ('rust', 'src/schema'), 'the derived workspace first, then what is declared'
    assert before.native_build.endswith('./rust/pybind'), 'the build stays derived'
    other = builds_at(repo, _commit(repo, {'src/x.py': 'b'}), python='3.13')
    assert other.native_key == before.native_key, 'PLANTED CONTROL: a file the binary does not hold builds nothing'
    moved = builds_at(repo, _commit(repo, {'src/schema/case.toml': 'b'}), python='3.13')
    assert moved.native_key != before.native_key
    blind = builds_at(repo, _commit(repo, {'pyproject.toml': EDITABLE_NATIVE}), python='3.13')
    again = builds_at(repo, _commit(repo, {'src/schema/case.toml': 'c'}), python='3.13')
    assert blind.native_key == again.native_key, 'PLANTED CONTROL: undeclared, the change is not seen'


def test_native_inputs_without_a_native_are_refused(repo: Path) -> None:
    lone = NO_NATIVE_TABLE + 'native = { inputs = ["src/schema"] }\n'
    with pytest.raises(ValueError, match=r'declares native inputs but has no native.*Door: '):
        builds_at(repo, _commit(repo, {'pyproject.toml': lone, 'uv.lock': 'a'}), python='3.13')


def test_the_spec_is_derived_in_process_running_only_read_only_git(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """User ruling 2026-10-09: lab_commons.hpc runs no interpreter on the workstation, only read-only git."""
    sha = _commit(repo, {'pyproject.toml': EDITABLE_NATIVE, 'uv.lock': 'a', **WORKSPACE})
    ran: list[list[str]] = []
    real = builds_module._door.run

    def spy(argv: list[str], **kwargs: object) -> object:
        ran.append(list(argv))
        return real(argv, **kwargs)

    monkeypatch.setattr(builds_module._door, 'run', spy)
    assert builds_at(repo, sha, python='3.13').native_key
    assert ran, 'planted control: the spy sees the calls'
    assert all(Path(argv[0]).stem == 'git' and argv[3] in {'show', 'rev-parse'} for argv in ran), ran


def test_a_declared_native_overrides_the_derived_one(repo: Path) -> None:
    sha = _commit(repo, {'pyproject.toml': PYPROJECT + SOURCES, **WORKSPACE})
    assert builds_at(repo, sha, python='3.13').native_build == 'make', 'the declaration wins'


def test_a_repo_without_a_native_derives_none(repo: Path) -> None:
    builds = builds_at(repo, _commit(repo, {'pyproject.toml': NO_NATIVE_TABLE, 'uv.lock': 'a'}), python='3.13')
    assert (builds.native_key, builds.native_build) == ('', '')
    # planted control: an editable source with no Cargo.toml is a Python package, not a native
    plain = builds_at(repo, _commit(repo, {'pyproject.toml': NO_NATIVE_TABLE + SOURCES}), python='3.13')
    assert plain.native_key == ''
    with pytest.raises(ValueError, match=r'no native to stamp.*Door: '):
        builds_at(repo, _commit(repo, {'pyproject.toml': EDITABLE_NATIVE}), python='3.13')


def test_a_native_whose_spec_cannot_be_derived_is_refused_naming_cause_and_door(repo: Path) -> None:
    two = EDITABLE_NATIVE + 'y-native = { path = "other", editable = true }\n'
    sha = _commit(repo, {'pyproject.toml': two, 'other/Cargo.toml': '[package]\n', **WORKSPACE})
    with pytest.raises(ValueError, match=r'2 editable natives.*Door: .*declare \[tool.lab_commons.hpc\] native'):
        builds_at(repo, sha, python='3.13')
