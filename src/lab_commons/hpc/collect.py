"""Collect the node ids of a tree, reusing what an earlier run collected from the SAME tree.

Shipped to the cluster as ``<root>/serve/bin/lab_ci_collect.py`` and run there with the tree's venv, in the
tree. STANDARD LIBRARY ONLY: it must run under whatever ``lab_commons`` the tested project pins.

THE KEY IS THE WHOLE TREE: every tracked path with its content, the paths asked for, the marker expression and the
caller's seed (the build keys). A test's ids come from its parameters, which are read from data, rule tables and the
source as much as from the test file. INCIDENT 2026-12-29: ids were kept per test file under its content alone, and
six directories holding one same ``test_*.py`` over their own rule tables shared one entry, so the last one's ids
answered for all: 60 rules were not run and no round said so. A tree nobody collected yet costs a few minutes.

A key's ids live in ONE file, ``<cache>/<key>.json``, replaced atomically: a file is an HPC resource. A collection
with an error is reported and never cached. Which keys stay is retention's (``collect-over-budget``,
:mod:`dev_lab.dev.retentionplan`). The output is ``pytest --collect-only -q``'s own shape (ids, then
``ERROR <file>`` lines), written to ``--out`` -- the caller ``cat``s it -- so the reader is unchanged.

Test files are the tracked ``test_*.py`` / ``*_test.py`` under the given paths (all when none given).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
from pathlib import Path, PurePosixPath

import lab_commons.launch as _door

__all__ = ['main']


def _tracked() -> dict[str, str]:
    git = shutil.which('git') or 'git'
    out = _door.run([git, 'ls-files', '-s', '-z'], capture_output=True, check=True).stdout.decode('utf-8')
    files: dict[str, str] = {}
    for entry in filter(None, out.split('\0')):
        meta, _, path = entry.partition('\t')
        files[path] = meta.split()[1]
    return files


def _is_test(path: str) -> bool:
    name = PurePosixPath(path).name
    return name.endswith('.py') and (name.startswith('test_') or name.endswith('_test.py'))


def _under(path: str, roots: list[str]) -> bool:
    return not roots or any(path == r or path.startswith(r.rstrip('/') + '/') for r in roots)


#: pytest exit codes for a run that failed AS A WHOLE (interrupted, internal error, usage error such as
#: a bad ``-m`` expression): its empty id lists are not facts about any file and must never be cached.
_RUN_FAILED = frozenset({2, 3, 4})


class RunFailed(Exception):
    """The collection run failed as a whole; carries pytest's last stderr line."""


def _collect(tests: list[str], marker: list[str]) -> tuple[dict[str, list[str]], list[str]]:
    """One ``pytest --collect-only`` over *tests*: ids per file (every file present) and ERROR lines."""
    argv = [sys.executable, '-m', 'pytest', '--collect-only', '-q', '-p', 'no:cacheprovider', '--color=no']
    argv += ['-rE', '--continue-on-collection-errors', *marker, *tests]
    env = {k: v for k, v in os.environ.items() if k != 'PYTEST_ADDOPTS'}  # the ERROR summary is the protocol
    done = _door.run(argv, capture_output=True, text=True, encoding='utf-8', check=False, env=env)
    if done.returncode in _RUN_FAILED:
        tail = (done.stderr or done.stdout or '').strip().splitlines()
        msg = f'pytest exit {done.returncode}: {tail[-1] if tail else "no output"}'
        raise RunFailed(msg)
    text = done.stdout
    fresh: dict[str, list[str]] = {path: [] for path in tests}
    # Both shapes pytest prints for a file that failed to import: the summary line and the section header.
    named = [m.group(1) for m in re.finditer(r'(?m)^(?:ERROR |_+ ERROR collecting )(\S+)', text)]
    errors = [f'ERROR {path}' for path in dict.fromkeys(named)]
    for line in text.splitlines():
        if '::' in line and not line.startswith((' ', 'ERROR ')):
            fresh.setdefault(line.strip().split('::')[0], []).append(line.strip())
    return fresh, errors


def main(argv: list[str]) -> int:
    """``--cache DIR --key SEED --out FILE [-m EXPR] -- [paths...]``: the ids, then ERROR lines, into FILE."""
    split = argv.index('--')
    opts, roots = argv[:split], [r.removeprefix('./') for r in argv[split + 1 :] if r not in {'.', './'}]
    cache, seed = Path(opts[opts.index('--cache') + 1]), opts[opts.index('--key') + 1]
    marker = ['-m', opts[opts.index('-m') + 1]] if '-m' in opts else []
    files = _tracked()
    tree = sorted(f'{path} {blob}' for path, blob in files.items())
    key = hashlib.sha256('\n'.join([seed, *marker, *roots, '', *tree]).encode('utf-8')).hexdigest()[:24]
    store = cache / f'{key}.json'
    try:
        lines: list[str] = json.loads(store.read_text(encoding='utf-8'))
    except OSError, ValueError:
        tests = [path for path in files if _is_test(path) and _under(path, roots)]
        try:
            found, errors = _collect(tests, marker) if tests else ({}, [])
        except RunFailed as exc:
            Path(opts[opts.index('--out') + 1]).write_text(
                f'ERROR collection run failed -- {exc}' + chr(10), encoding='utf-8'
            )
            return 1
        lines = [node for path in tests for node in found[path]] + errors
        if not errors:
            cache.mkdir(parents=True, exist_ok=True)
            part = store.with_name(f'{store.name}.{os.getpid()}.tmp')
            part.write_text(json.dumps(lines), encoding='utf-8')
            part.replace(store)
    Path(opts[opts.index('--out') + 1]).write_text(''.join(f'{line}\n' for line in lines), encoding='utf-8')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
