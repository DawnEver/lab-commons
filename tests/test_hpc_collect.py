"""The cluster collector: one tree is one answer, and a failed collection is never kept."""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from lab_commons.hpc import collect


def _fake_run(stdout: str, returncode: int) -> Callable[..., subprocess.CompletedProcess[Any]]:
    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[Any]:
        if argv[1:3] == ['ls-files', '-s']:
            return subprocess.CompletedProcess(argv, 0, stdout=b'100644 aaaa 0\ttests/test_a.py\0', stderr=b'')
        return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr='ERROR: bad -m expression\n')

    return run


@pytest.mark.parametrize('returncode', [2, 3, 4])
def test_a_failed_collection_run_is_reported_and_never_cached(tmp_path: Path, monkeypatch, returncode: int) -> None:
    monkeypatch.setattr(collect._door, 'run', _fake_run('', returncode))
    out = tmp_path / 'out.txt'
    collect.main(['--cache', str(tmp_path / 'c'), '--key', 'k', '--out', str(out), '--', 'tests'])
    assert not list((tmp_path / 'c').rglob('*.json')), 'a failed run poisoned the cache with empty id lists'
    assert out.read_text(encoding='utf-8').startswith('ERROR '), 'the failure must reach the reader'


def test_a_clean_run_still_caches_its_ids(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(collect._door, 'run', _fake_run('tests/test_a.py::test_x\n', 0))
    out = tmp_path / 'out.txt'
    collect.main(['--cache', str(tmp_path / 'c'), '--key', 'k', '--out', str(out), '--', 'tests'])
    assert len(list((tmp_path / 'c').rglob('*.json'))) == 1
    assert out.read_text(encoding='utf-8') == 'tests/test_a.py::test_x\n'


def test_a_key_is_one_file_however_many_test_files_it_caches(tmp_path: Path, monkeypatch) -> None:
    """FILES ARE A RESOURCE: one cache file per global key, never one per test file (1 M files measured)."""
    listing = b''.join(f'100644 {i:040x} 0\ttests/test_{i}.py\0'.encode() for i in range(50))
    ids = ''.join(f'tests/test_{i}.py::t\n' for i in range(50))
    calls: list[list[str]] = []

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[Any]:
        calls.append(argv)
        if argv[1:3] == ['ls-files', '-s']:
            return subprocess.CompletedProcess(argv, 0, stdout=listing, stderr=b'')
        return subprocess.CompletedProcess(argv, 0, stdout=ids, stderr='')

    monkeypatch.setattr(collect._door, 'run', run)
    cache, out = tmp_path / 'c', tmp_path / 'out.txt'
    collect.main(['--cache', str(cache), '--key', 'k', '--out', str(out), '--', 'tests'])
    assert [p.suffix for p in cache.rglob('*')] == ['.json'], 'one file, directly under the cache'
    calls.clear()
    collect.main(['--cache', str(cache), '--key', 'k', '--out', str(out), '--', 'tests'])
    assert len(calls) == 1, 'a warm key runs only ls-files'
    assert out.read_text(encoding='utf-8') == ids


def _collector(tmp_path: Path, monkeypatch, tracked: dict[str, str], ids: str) -> tuple[str, int]:
    """What the collector writes for a tree of *tracked* ``{path: blob}``, and how many pytest runs it took."""
    runs: list[list[str]] = []

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[Any]:
        if argv[1:3] == ['ls-files', '-s']:
            listing = ''.join(f'100644 {blob} 0\t{path}\0' for path, blob in tracked.items())
            return subprocess.CompletedProcess(argv, 0, stdout=listing.encode(), stderr=b'')
        runs.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=ids, stderr='')

    monkeypatch.setattr(collect._door, 'run', run)
    out = tmp_path / 'out.txt'
    collect.main(['--cache', str(tmp_path / 'c'), '--key', 'k', '--out', str(out), '--', 'tests'])
    return out.read_text(encoding='utf-8'), len(runs)


def test_two_test_files_of_one_content_keep_their_own_ids(tmp_path: Path, monkeypatch) -> None:
    # 2026-12-29: six directories hold one same test file over their own rule tables; a warm cache answered with the
    # ids of the last one for all six.
    tree = {'tests/a/test_rule.py': 'same', 'tests/b/test_rule.py': 'same'}
    ids = 'tests/a/test_rule.py::t[A]\ntests/b/test_rule.py::t[B]\n'
    assert _collector(tmp_path, monkeypatch, tree, ids) == (ids, 1)
    assert _collector(tmp_path, monkeypatch, tree, ids) == (ids, 0), 'the same tree answers from the cache, whole'


def test_a_change_of_what_a_test_reads_collects_again(tmp_path: Path, monkeypatch) -> None:
    before = {'tests/test_case.py': 'aaaa', 'data/cases/one.toml': 'bbbb'}
    _collector(tmp_path, monkeypatch, before, 'tests/test_case.py::t[one]\n')
    ids = 'tests/test_case.py::t[one]\ntests/test_case.py::t[two]\n'
    assert _collector(tmp_path, monkeypatch, {**before, 'data/cases/two.toml': 'cccc'}, ids) == (ids, 1)
