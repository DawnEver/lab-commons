"""An artifact carries a MANIFEST of its tree: a task refuses a pack that does not match it, a build never reuses one.

v1 forum #1 70835: nothing attested that the data a job reads equals the committed subtree at the declared sha.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from lab_commons.hpc.artifact import DROP_GIT, STORE_PACK, WRITE_MANIFEST, enter_lines, reuse_lines

SHA = 'c' * 40


def _bash() -> str:
    bash = shutil.which('bash')
    if bash is None:
        pytest.skip('no bash on this host to run the artifact lines')
    return bash


def _msys(path: Path) -> str:
    """*path* as Git Bash names it on Windows (``C:/x`` -> ``/c/x``): GNU tar reads ``C:`` as a remote host."""
    text = path.as_posix()
    return f'/{text[0].lower()}{text[2:]}' if text[1:3] == ':/' else text


def _sh(tmp_path: Path, lines: tuple[str, ...] | list[str]) -> subprocess.CompletedProcess[str]:
    script = tmp_path / 'lines.sh'
    script.write_bytes(('set -eo pipefail\n' + '\n'.join(lines) + '\n').encode())
    argv = [_bash(), _msys(script)]
    return subprocess.run(argv, capture_output=True, text=True, encoding='utf-8', check=False, timeout=60)


def _artifact(tmp_path: Path, *, tamper: bool) -> Path:
    """A pack whose MANIFEST is written as the build writes it; *tamper* edits a case file after that."""
    pack = tmp_path / 'pack'
    (pack / 'tree' / 'cases').mkdir(parents=True)
    (pack / 'tree' / 'cases' / 'motor.toml').write_text('poles = 8\n', encoding='utf-8')
    (pack / 'activate.sh').write_text(':\n', encoding='utf-8')
    root = tmp_path / 'root' / 'artifacts'
    root.mkdir(parents=True)
    target = root / f'{SHA}.tar.gz'
    edit = [f'echo "poles = 6" > {_msys(pack)}/tree/cases/motor.toml'] if tamper else []
    made = _sh(tmp_path, [f'cd {_msys(pack)}', WRITE_MANIFEST, *edit, f'tar -czf {_msys(target)} -C {_msys(pack)} .'])
    assert made.returncode == 0, made.stderr
    return target


def _enter(tmp_path: Path) -> subprocess.CompletedProcess[str]:
    head = [f'export LAB_ROOT={_msys(tmp_path / "root")} TMPDIR={_msys(tmp_path)} SLURM_JOB_ID=7']
    return _sh(tmp_path, [*head, 'LAB_EXIT_CLEANUP=:', *enter_lines(SHA), 'pwd'])


def test_a_task_enters_an_artifact_whose_tree_matches_its_manifest(tmp_path: Path) -> None:
    """PLANTED CONTROL of the refusal below."""
    _artifact(tmp_path, tamper=False)
    entered = _enter(tmp_path)
    assert entered.returncode == 0, entered.stderr
    assert entered.stdout.strip().endswith('lab-artifact-7/tree')


def test_a_task_refuses_an_artifact_that_does_not_match_its_manifest_by_name(tmp_path: Path) -> None:
    _artifact(tmp_path, tamper=True)
    entered = _enter(tmp_path)
    assert entered.returncode == 3, 'the task fails, its tail keeps the refusal'
    assert f'artifact {SHA} does not match its MANIFEST' in entered.stderr
    assert 'cases/motor.toml' in entered.stderr, 'the refusal names the file that differs'


def test_an_artifact_that_does_not_unpack_says_why_and_what_is_free_where_a_full_disk_cannot_lose_it(
    tmp_path: Path,
) -> None:
    """2026-12-27: two tasks died before their work with tar's closing line alone; the cause was gone with the node."""
    target = _artifact(tmp_path, tamper=False)
    target.write_bytes(target.read_bytes()[:40])
    slurm = tmp_path / 'slurm-0.log'
    head = [f'export LAB_ROOT={_msys(tmp_path / "root")} TMPDIR={_msys(tmp_path)} SLURM_JOB_ID=7']
    died = _sh(tmp_path, [*head, f'SLURM_LOG={_msys(slurm)}', 'LAB_EXIT_CLEANUP=:', *enter_lines(SHA), 'echo entered'])
    assert (died.returncode, died.stdout) == (3, '')
    for said in (died.stderr, slurm.read_text(encoding='utf-8')):
        assert f'artifact {SHA} did not unpack into' in said
        assert 'gzip' in said, "tar's first words, the cause"
        assert '-- that volume: ' in said


def test_an_unpack_that_fails_at_length_still_says_why(tmp_path: Path) -> None:
    """2026-12-29: tar named every file a full volume refused, and the script ended in its own message, exit 141."""
    _artifact(tmp_path, tamper=False)
    slurm = tmp_path / 'slurm-0.log'
    head = [f'export LAB_ROOT={_msys(tmp_path / "root")} TMPDIR={_msys(tmp_path)} SLURM_JOB_ID=7']
    full = 'tar() { seq -f "tar: ./file-%.0f: Cannot write: No space left on device" 1 20000; return 2; }'
    died = _sh(tmp_path, ['set -eo pipefail', *head, f'SLURM_LOG={_msys(slurm)}', 'LAB_EXIT_CLEANUP=:', full,
                          *enter_lines(SHA), 'echo entered'])  # fmt: skip
    assert (died.returncode, died.stdout) == (3, '')
    said = slurm.read_text(encoding='utf-8')
    assert 'file-1: Cannot write: No space left on device' in said
    assert 'file-3:' not in said, 'its first words, not all of them'


def test_a_build_reuses_a_matching_artifact_and_removes_a_tampered_one(tmp_path: Path) -> None:
    good = _artifact(tmp_path / 'good', tamper=False)
    kept = _sh(tmp_path, [f'A={_msys(good)}', *reuse_lines()])
    assert kept.returncode == 0, kept.stderr
    assert good.exists(), 'PLANTED CONTROL: a matching artifact is reused'
    bad = _artifact(tmp_path / 'bad', tamper=True)
    dropped = _sh(tmp_path, [f'A={_msys(bad)}', *reuse_lines()])
    assert dropped.returncode == 0, dropped.stderr
    assert not bad.exists(), 'a tampered artifact is removed, so the build remakes it'
    assert 'does not match its MANIFEST, rebuilding' in dropped.stderr


def test_a_pack_leaves_the_git_data_of_a_packed_checkout_behind(tmp_path: Path) -> None:
    library = tmp_path / 'tree' / 'library'
    (library / '.git').mkdir(parents=True)
    (library / '.git' / 'config').write_text('url = https://host/x.git\n', encoding='utf-8')
    (library / '.gitattributes').write_text('*.toml text\n', encoding='utf-8')
    (library / 'recipe.toml').write_text('slots = 48\n', encoding='utf-8')
    done = _sh(tmp_path, [f'cd {_msys(tmp_path)}', DROP_GIT])
    assert done.returncode == 0, done.stderr
    assert sorted(path.name for path in library.iterdir()) == ['.gitattributes', 'recipe.toml']


def test_two_builds_of_one_commit_leave_one_whole_artifact(tmp_path: Path) -> None:
    """2026-12-31: both wrote one ``.part``; one could not rename it and the other's tarball unpacked nowhere."""
    target = tmp_path / 'artifacts' / f'{SHA}.tar.gz'
    target.parent.mkdir()
    lines = [f'A={_msys(target)}']
    for job in ('1', '2'):
        pack = tmp_path / job / 'pack'
        pack.mkdir(parents=True)
        (pack / 'which').write_text(job, encoding='utf-8')
        own = '\n'.join([f'S={_msys(tmp_path / job)} SLURM_JOB_ID={job}', *STORE_PACK])
        lines.append(f'( {own}\n) & pids="$pids $!"')
    both = _sh(tmp_path, [*lines, 'for p in $pids; do wait "$p"; done', 'tar -xzOf "$A" ./which'])
    assert both.returncode == 0, both.stderr
    assert both.stdout in {'1', '2'}, 'one of the two, whole'
    assert [file.name for file in target.parent.iterdir()] == [target.name], 'no part is left behind'
