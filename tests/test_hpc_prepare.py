"""A job artifact's declared PREPARE step: an argv run in the exported tree before it is packed, never a shell string.

``git archive`` exports only what the commit tracks, so a gitignored GENERATED package (a consumer's schema types)
is absent from the artifact and the job dies on ModuleNotFoundError (WS5 forum, D656). The artifact build is REALLY
run here, in bash, with a fake ``git`` (its archive is a fixture tree) and a fake ``uv`` (its venv's ``python``
execs this interpreter), so what the pack holds is read from the tarball itself.
"""

from __future__ import annotations

import shlex
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Final

import pytest

from lab_commons.hpc import artifact as artifact_module
from lab_commons.hpc.artifact import PREPARE_RECORD, build_artifact
from lab_commons.hpc.builds import Builds, read_builds
from lab_commons.hpc.declared import InvalidDeclaration
from lab_commons.hpc.grants import Grant
from lab_commons.hpc.shell import PREPARE_LINE, RunSpec
from lab_commons.hpc.tree import NotSubmitted

SHA: Final = 'a' * 40
TABLE: Final = '[project]\nname = "x"\n[tool.lab_commons.hpc]\nsource_roots = ["src"]\n'
#: Writes ``<root>/src/gen/marker.py`` holding whether it ran in the fake env (``LAB_FAKE_ENV``, set by its python).
WRITE_MARKER: Final = (
    'import os, pathlib, sys; d = pathlib.Path(sys.argv[1], "src", "gen"); d.mkdir(parents=True); '
    '(d / "marker.py").write_text("ENV = " + repr(os.environ.get("LAB_FAKE_ENV")))'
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


def _fakes(tmp_path: Path) -> Path:
    """A ``bin`` with ``git`` archiving the fixture commit and ``uv`` whose venv's python is this interpreter."""
    commit = tmp_path / 'commit'
    (commit / 'src' / 'pkg').mkdir(parents=True)
    (commit / 'src' / 'pkg' / '__init__.py').write_text('', encoding='utf-8')
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    python = f'#!/bin/sh\\nexport LAB_FAKE_ENV=1\\nexec "{_msys(sys.executable)}" "$@"\\n'  # the env's python, by name
    scripts = {
        'git': f'#!/bin/sh\ncase " $* " in *" archive "*) exec tar -c -C "{_msys(commit)}" . ;; esac\n',
        'uv': (
            '#!/bin/sh\n[ "$1" = venv ] || exit 0\nfor e; do :; done\nmkdir -p "$e/bin"\n'
            f'printf \'{python}\' > "$e/bin/python"\nchmod +x "$e/bin/python"\n'
        ),
    }
    for name, text in scripts.items():
        (bin_dir / name).write_bytes(text.encode())
        (bin_dir / name).chmod(0o755)  # Git Bash runs any shebang file; Linux only an executable one
    return bin_dir


def _build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prepare: tuple[tuple[str, ...], ...]
) -> tuple[str, Path, str]:
    """Build the artifact of a commit declaring *prepare* (:func:`build_artifact`): its path, root and build log."""
    bash, bin_dir, root = _bash(), _fakes(tmp_path), tmp_path / 'root'
    root.mkdir()
    head = f'export LAB_ROOT={_msys(root)} TMPDIR={_msys(tmp_path)} PATH="{_msys(bin_dir)}:$PATH"\n'
    logs: list[str] = []

    def run(script: str, _stdin: str | None) -> str:
        path = tmp_path / 'build.sh'
        path.write_bytes((head + script + '\n').encode())
        done = subprocess.run(
            [bash, _msys(path)], capture_output=True, text=True, encoding='utf-8', check=False, timeout=120
        )
        assert done.returncode == 0, done.stderr
        logs.append(done.stdout)
        return done.stdout

    shadowed = run('command -v git uv', None).split()
    assert shadowed == [f'{_msys(bin_dir)}/git', f'{_msys(bin_dir)}/uv'], (
        f'the build must reach the planted git and uv, never this host own: {shadowed}'
    )
    logs.clear()
    monkeypatch.setattr(artifact_module, 'fetch', lambda *_a: None)
    monkeypatch.setattr(artifact_module, 'in_job', lambda script, _run, _grant, **_asked: run(script, None))
    builds = Builds(source_roots=('src',), install='uv sync --frozen', prepare=prepare)
    spec = RunSpec(sha=SHA, repo_url='https://example.invalid/o/x.git', builds=builds)
    built = build_artifact(spec, run, Grant(user='me', hosts=('login.example',), slurm_account='free'))
    return built, root, ''.join(logs)


def _member(target: Path, name: str) -> bytes:
    with tarfile.open(target) as tar:
        member = tar.extractfile(f'./{name}')
        assert member is not None
        return member.read()


def _members(target: Path) -> set[str]:
    with tarfile.open(target) as tar:
        return {name.removeprefix('./') for name in tar.getnames()}


def test_prepare_writes_into_the_artifact_before_it_is_packed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    built, root, _ = _build(tmp_path, monkeypatch, (('python', '-c', WRITE_MARKER, '{root}'),))
    target = root / 'artifacts' / f'{SHA}.tar.gz'
    assert built.endswith(f'artifacts/{SHA}.tar.gz')
    assert 'tree/src/gen/marker.py' in _members(target), 'the generated package is packed with the source roots'
    marker = _member(target, 'tree/src/gen/marker.py')
    assert marker == b"ENV = '1'", 'argv[0] "python" is the env python the job runs, not a PATH lookup'
    assert b'./src/gen/marker.py' in _member(target, 'MANIFEST'), 'the generated file is attested like the others'


def test_a_prepare_that_ran_is_named_with_its_exit_in_the_build_log_and_the_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A later "no module named ..." is told from "prepare never ran": the build and the artifact both say it ran."""
    argv = ('python', '-c', WRITE_MARKER, '{root}')
    _, root, log = _build(tmp_path, monkeypatch, (argv,))
    line = PREPARE_LINE.format(argv=shlex.join(argv), code=0)
    assert line in log.splitlines(), 'the build log names the step and its exit'
    record = _member(root / 'artifacts' / f'{SHA}.tar.gz', PREPARE_RECORD).decode()
    assert record == f'{line}\n', 'exactly that one line, which a reused artifact still hands every job'


def test_a_failing_prepare_refuses_the_artifact_by_name_and_packs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    failing = ('python', '-c', 'import sys; sys.stderr.write("schema types not generated\\n"); sys.exit(1)')
    with pytest.raises(NotSubmitted) as refused:
        _build(tmp_path, monkeypatch, (failing,))
    said = str(refused.value)
    assert PREPARE_LINE.format(argv=shlex.join(failing), code=1) in said, 'the refusal names the argv and exit'
    assert 'schema types not generated' in said, "the refusal quotes the stderr's tail"
    assert not (tmp_path / 'root' / 'artifacts' / f'{SHA}.tar.gz').exists(), 'nothing is packed, so nothing submits'
    assert isinstance(refused.value, RuntimeError), 'a grant whose artifact fails is dropped before any sbatch'


def test_no_prepare_declared_builds_the_artifact_as_before(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """PLANTED CONTROL: undeclared, the artifact is the committed source roots only."""
    assert read_builds(TABLE).prepare == ()
    _, root, log = _build(tmp_path, monkeypatch, ())
    members = _members(root / 'artifacts' / f'{SHA}.tar.gz')
    assert 'tree/src/pkg/__init__.py' in members
    assert not any('gen' in m for m in members)
    assert '[prepare]' not in log, 'no step declared, none named'
    assert PREPARE_RECORD not in members, 'no record means no prepare was declared'


def test_prepare_is_read_as_an_argv_with_root_its_only_placeholder() -> None:
    declared = read_builds(TABLE + 'prepare = ["python", "-m", "x.generate", "--out", "{root}/src"]\n')
    assert declared.prepare == (('python', '-m', 'x.generate', '--out', '{root}/src'),)


def test_a_list_of_argvs_is_read_in_order_and_each_is_judged() -> None:
    declared = read_builds(TABLE + 'prepare = [["python", "-m", "x.generate"], ["python", "-m", "x.data", "{root}"]]\n')
    assert declared.prepare == (('python', '-m', 'x.generate'), ('python', '-m', 'x.data', '{root}'))
    for bad in ('[["python"], "x"]', '[["python"], []]', '[["python"], ["{other}"]]'):
        with pytest.raises(InvalidDeclaration, match='prepare'):
            read_builds(TABLE + f'prepare = {bad}\n')


def test_steps_run_in_order_and_each_is_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A second step reads what the first wrote; the artifact names both."""
    reads = 'import pathlib, sys; assert (pathlib.Path(sys.argv[1]) / "src/gen/marker.py").exists()'
    steps = (('python', '-c', WRITE_MARKER, '{root}'), ('python', '-c', reads, '{root}'))
    _, root, _ = _build(tmp_path, monkeypatch, steps)
    record = _member(root / 'artifacts' / f'{SHA}.tar.gz', PREPARE_RECORD).decode()
    assert record.splitlines() == [PREPARE_LINE.format(argv=shlex.join(step), code=0) for step in steps]


def test_a_prepare_string_is_refused_by_name() -> None:
    with pytest.raises(InvalidDeclaration, match=r'prepare .*a list of strings'):
        read_builds(TABLE + 'prepare = "python -m x.generate {root}"\n')


@pytest.mark.parametrize('arg', ['{other}', '--out={home}/x', '{root!r}', '{}'])
def test_a_placeholder_other_than_root_is_refused_by_name(arg: str) -> None:
    with pytest.raises(InvalidDeclaration, match=r'prepare') as refused:
        read_builds(TABLE + f'prepare = ["python", "-m", "x.generate", "{arg}"]\n')
    placeholder = arg[arg.index('{') : arg.index('}') + 1]
    assert placeholder in str(refused.value), 'the refusal names the placeholder'
    assert '{root}' in str(refused.value), 'and the one it may use'
