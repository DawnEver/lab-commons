"""Every process lab-commons starts goes through ONE door, :mod:`lab_commons.launch` (``run``/``popen``).

INCIDENT 2026-10-16: the serve Task's ``pythonw`` has no console, and every console child it started directly -- git
and uv in the host refresh -- opened a window on the user's desktop. The door adds ``CREATE_NO_WINDOW`` on Windows; a
spawn that bypasses it is the incident again. This scan left with the cut-over to dev-lab (2026-10-23), whose copy
reads only dev-lab's ``src``, and raw spawns came back (repostate, tools.vendor, headroom, desktop); user ruling D232
puts it back here, beside the door it guards.

Refused anywhere in ``src`` but the door: a raw ``subprocess`` spawner (called, handed on as a default, or imported
by name), ``os.system``/``os.startfile``/``os.popen``/``os.spawn*``, ``asyncio.create_subprocess_*`` and
``_winapi.CreateProcess``. Refused everywhere: ``DETACHED_PROCESS`` and ``CREATE_NEW_CONSOLE`` -- a child with no
console makes each console program it starts open a visible window (MEASURED 2026-12-14); a child that must outlive
its parent says ``launch.popen(..., outlive=True)``.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Final

import pytest

_PKG: Final = Path(__file__).resolve().parents[1] / 'src' / 'lab_commons'

#: The ``subprocess`` names that start a process.
SUBPROCESS_SPAWNERS: Final = frozenset(
    {'run', 'Popen', 'call', 'check_call', 'check_output', 'getoutput', 'getstatusoutput'}
)
#: The ``os`` names that start a process.
OS_SPAWNERS: Final = frozenset({'system', 'startfile', 'popen'})
#: The ``asyncio`` names that start a process.
ASYNCIO_SPAWNERS: Final = frozenset({'create_subprocess_exec', 'create_subprocess_shell'})
#: The creation flags that start a child with no console or a visible one.
CONSOLE_FLAGS: Final = frozenset({'DETACHED_PROCESS', 'CREATE_NEW_CONSOLE'})
#: The door: the one module allowed to touch the spawners.
DOOR: Final = 'launch.py'
#: Modules that spawn WITHOUT the door, each with the reason: none runs under a console-less Windows parent.
STANDALONE: Final[dict[str, str]] = {
    'hpc/pytest_item.py': 'shipped as TEXT to a cluster node and run there; imports no lab_commons',
}
#: MEASURED 2026-12-14 well above it. A floor, so an empty scan is not a pass.
SOURCE_FLOOR: Final = 80


def _spawner(node: ast.expr) -> str:
    if not (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)):
        return ''
    module, name = node.value.id, node.attr
    if (
        (module == 'subprocess' and name in SUBPROCESS_SPAWNERS)
        or (module == 'os' and (name in OS_SPAWNERS or name.startswith('spawn')))
        or (module == 'asyncio' and name in ASYNCIO_SPAWNERS)
        or (module == '_winapi' and name == 'CreateProcess')
    ):
        return f'{module}.{name}'
    return ''


def _defaults(node: ast.AST) -> list[ast.expr]:
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
        return [d for d in (*node.args.defaults, *node.args.kw_defaults) if d is not None]
    return []


def raw_spawns(tree: ast.Module) -> list[str]:
    """Each raw spawn in *tree*: a spawner called, handed on as a default, or imported by name."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and (name := _spawner(node.func)):
            found.append(f'{node.lineno}:{name}')
        found.extend(f'{d.lineno}:{name}' for d in _defaults(node) if (name := _spawner(d)))
        if isinstance(node, ast.ImportFrom) and node.module == 'subprocess':
            found.extend(f'{node.lineno}:{a.name}' for a in node.names if a.name in SUBPROCESS_SPAWNERS)
    return found


def _flag_name(node: ast.AST) -> str:
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ''


def console_flags(tree: ast.Module) -> list[str]:
    """Each use in *tree* of a creation flag that starts a child with no console or a visible one."""
    return [f'{node.lineno}:{name}' for node in ast.walk(tree) if (name := _flag_name(node)) in CONSOLE_FLAGS]


def _modules() -> dict[str, ast.Module]:
    paths = sorted(p for p in _PKG.rglob('*.py') if '__pycache__' not in p.parts)
    assert len(paths) >= SOURCE_FLOOR, f'{len(paths)} modules scanned, below the floor {SOURCE_FLOOR}'
    return {p.relative_to(_PKG).as_posix(): ast.parse(p.read_text(encoding='utf-8')) for p in paths}


def test_every_process_in_lab_commons_starts_through_the_door() -> None:
    found = [
        f'{rel}:{hit}' for rel, tree in _modules().items() if rel not in {DOOR, *STANDALONE} for hit in raw_spawns(tree)
    ]
    assert found == [], f'start these through lab_commons.launch.run/popen (CREATE_NO_WINDOW): {found}'


def test_every_standalone_row_still_spawns() -> None:
    modules = _modules()
    stale = [rel for rel in STANDALONE if rel not in modules or not raw_spawns(modules[rel])]
    assert stale == [], f'these no longer spawn raw: delete their STANDALONE rows: {stale}'


def test_no_child_starts_without_a_console_or_with_a_visible_one() -> None:
    found = [f'{rel}:{hit}' for rel, tree in _modules().items() for hit in console_flags(tree)]
    assert found == [], f'a child that must outlive its parent says launch.popen(..., outlive=True): {found}'


@pytest.mark.parametrize(
    ('body', 'flagged'),
    [
        ("subprocess.run(['git'])", True),
        ("subprocess.Popen(['git'])", True),
        ("subprocess.check_output(['git'])", True),
        ('def f(run=subprocess.run): ...', True),
        ('from subprocess import Popen', True),
        ("os.system('git')", True),
        ("os.startfile('x')", True),
        ("os.spawnl(os.P_WAIT, 'x')", True),
        ("asyncio.create_subprocess_exec('git')", True),
        ("_winapi.CreateProcess(None, 'git', None, None, 0, 0, None, None, None)", True),
        ("launch.run(['git'])", False),
        ('isinstance(p, subprocess.Popen)', False),
        ('def f(p: subprocess.Popen[bytes]) -> None: ...', False),
    ],
)
def test_a_planted_raw_spawn_is_refused(body: str, *, flagged: bool) -> None:
    """THE PLANTED CONTROL: the real scan flags each raw spawner shape and passes the door."""
    assert bool(raw_spawns(ast.parse(f'import os, subprocess\n{body}\n'))) is flagged


@pytest.mark.parametrize(
    ('body', 'flagged'),
    [
        ('flags = subprocess.DETACHED_PROCESS', True),
        ('flags = CREATE_NEW_CONSOLE', True),
        ('flags = subprocess.CREATE_NEW_PROCESS_GROUP', False),
    ],
)
def test_a_planted_console_flag_is_refused(body: str, *, flagged: bool) -> None:
    """THE PLANTED CONTROL: a detached or new-console flag is flagged; a process group is not."""
    assert bool(console_flags(ast.parse(f'import subprocess\n{body}\n'))) is flagged
