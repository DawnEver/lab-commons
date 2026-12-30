"""A USER-INSTALLED TOOL: licensed and installed by its vendor's own installer; the door RECORDS and PROBES it.

JMAG, Ansys, MATLAB and the like cannot be downloaded or hashed by the family: a person installs them with the
vendor installer and a license. The door's job is to know WHERE this machine has it and to PROBE that install back
through the same lab-commons probe (:data:`~lab_commons.compute.toolchecks.CHECKS`, its ``within`` reader rooted at
the declared home), at the version the serving repo requires.

ONE STORE FOR THE HOME. A machine's vendor install homes already live in the config source's host file,
``hosts/<host>.toml`` ``[dev.vendors.<vendor>] home``, or a tool's own ``[dev.vendors.<tool>] home`` when it is
installed apart from its vendor's (:func:`tool_declared`) (dev-lab's ``devhost``; ``devhost detect`` proposes them,
and the drift notice names an unfilled one); the machine file names that host and clone in ``[devhost]``. The
door READS it there and never keeps a second copy. It never writes it either -- a host file changes through its
pull request -- so a home the door verifies but the host file does not name is refused with the exact line to
record.

Each refusal names its door: ``install <tool> <version> with the vendor installer, then record it``.

AN UNRECORDED INSTALL IS NAMED, NEVER SILENT. A tool installed under the family tool root
(:func:`lab_commons.home.tools`) that the host file does not record is invisible to every probe -- OpenFOAM v2606
inside msys64 and ngspice 47 were, on one workstation, and an agent nearly reinstalled OpenFOAM. :func:`unrecorded`
walks the root for installs each tool's own ``within`` reader verifies, and :func:`unrecorded_row` names the
host-file row to add through a hosts-config pull request.

A STALE RENDER IS NAMED. The machine file records the hosts-config commit it was rendered from (``[devhost]
source_sha``, written by dev-lab's ``devhost render``); :func:`stale_render` compares it with the clone's
``origin/main`` -- a bounded local git read, no network, silent on any failure -- so a host-file row merged after the
render is not mistaken for one this machine has.
"""

from __future__ import annotations

import os
import subprocess
import tomllib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from lab_commons import config, home, launch
from lab_commons.compute.presence import Requirement, probe
from lab_commons.compute.toolchecks import CHECKS, Check, plain_binary
from lab_commons.home import canonical
from lab_commons.tools.catalogue import CATALOGUE, USER_INSTALLED, Tool, load
from lab_commons.tools.install import ToolReport
from lab_commons.tools.managed import STAGING

__all__ = [
    'HOST_TABLE',
    'SCAN_DEPTH',
    'SOURCE_SHA',
    'UNFILLED',
    'Declared',
    'declared_home',
    'record',
    'stale_render',
    'tool_declared',
    'tool_home',
    'unrecorded',
    'unrecorded_row',
]

#: The machine-file table naming this machine's host and its config-source clone (dev-lab ``devhost`` renders it).
HOST_TABLE: Final = 'devhost'

#: dev-lab's placeholder for a home a machine has yet to fill (``dev_lab.dev.devschema.UNFILLED``), restated:
#: lab-commons never imports dev-lab.
UNFILLED: Final = 'FILL-ON-THIS-MACHINE'

#: The ``[devhost]`` key holding the hosts-config commit the machine file was rendered from (dev-lab writes it).
SOURCE_SHA: Final = 'source_sha'

#: How many directories deep under the tool root a tool's binary may sit: OpenFOAM inside msys64 is
#: ``msys64/home/<user>/OpenFOAM/OpenFOAM-v2606/platforms/<arch>/bin/blockMesh.exe`` (8).
SCAN_DEPTH: Final = 10

#: The bound on each local git read of the stale-render check, in seconds.
GIT_TIMEOUT_S: Final = 5.0

#: Directories an install keeps its binary in, walked first so a found install prunes the rest of its tree.
_BINARY_DIRS: Final = frozenset({'bin', 'platforms'})


@dataclass(frozen=True)
class Declared:
    """The home this machine declares for one vendor (``None`` when it declares none), and where it is read."""

    home: Path | None
    where: str


def declared_home(vendor: str, *, machine: Mapping[str, Any] | None = None) -> Declared:
    """``[dev.vendors.<vendor>] home`` of this machine's host file, located through the machine file's ``[devhost]``."""
    own = (config.machine() if machine is None else machine).get(HOST_TABLE, {})
    host, source = own.get('host'), own.get('source')
    if not host or not source:
        why = f'{config.config_path()} names no [{HOST_TABLE}] host and source: it is not rendered from a host file'
        return Declared(None, why)
    file = Path(source) / 'hosts' / f'{host}.toml'
    if not file.is_file():
        return Declared(None, f'{file} (missing: update the config-source clone)')
    vendors = tomllib.loads(file.read_text(encoding='utf-8')).get('dev', {}).get('vendors', {})
    home = vendors.get(vendor, {}).get('home')
    where = f'{file} [dev.vendors.{vendor}]'
    if not isinstance(home, str) or not home or home == UNFILLED:
        return Declared(None, where)
    return Declared(Path(home), where)


def _own_home(tool: Tool, machine: Mapping[str, Any] | None) -> Declared | None:
    """*tool*'s own ``[dev.vendors.<tool>]`` when it declares a home apart from its vendor's, else ``None``."""
    if tool.vendor == tool.name:
        return None
    own = declared_home(tool.name, machine=machine)
    return own if own.home is not None else None


def tool_declared(tool: Tool, *, machine: Mapping[str, Any] | None = None) -> Declared:
    """The home this machine declares for user-installed *tool*: its own ``[dev.vendors.<tool>]``, else its vendor's.

    One Ansys home holds every engine's ``v<NNN>`` releases, but a standalone install of one engine (an LS-DYNA
    Suite) lives apart from it; the host file then declares that engine's own home, and it is the one searched.
    """
    return _own_home(tool, machine) or declared_home(tool.vendor, machine=machine)


def tool_home(tool: str, *, machine: Mapping[str, Any] | None = None) -> Path | None:
    """The home this machine declares for catalogued user-installed *tool* (:func:`tool_declared`), else ``None``."""
    row = load(CATALOGUE.read_text(encoding='utf-8')).get(tool)
    if row is None or row.mode != USER_INSTALLED:
        return None
    return tool_declared(row, machine=machine).home


def _wanted(tool: str, requirement: Requirement | None) -> str:
    if requirement is None:
        return f'install {tool}'
    release = requirement.floor if requirement.exact else f'{requirement.floor} or newer'
    return f'install {tool} {release}'


def record(
    tool: Tool,
    requirement: Requirement | None,
    *,
    home: Path | None = None,
    checks: Mapping[str, Check] = CHECKS,
    now: datetime,
    machine: Mapping[str, Any] | None = None,
) -> ToolReport:
    """Probe user-installed *tool* at *home*, else at its declared home; ``recorded`` only when both agree.

    The outcome is ``refused`` -- naming the door -- when no home is declared or given, the probe finds no binary
    under it, the version misses *requirement*, or a verified *home* is not the one the host file records.
    """
    own = _own_home(tool, machine)
    declared = own or declared_home(tool.vendor, machine=machine)
    table = f'[dev.vendors.{tool.name if own else tool.vendor}]'
    door = f'{_wanted(tool.name, requirement)} with the vendor installer, then record it'
    line = f'{table} home = "<install dir>"'
    target = home or declared.home
    if target is None:
        msg = (
            f'{tool.name} is user-installed and this machine declares no install home ({declared.where}): {door} -- '
            f'{line} in the host file through its pull request (`python -m dev_lab.dev.devhost detect` proposes it), '
            'or pass --home <install dir> to verify one first'
        )
        return ToolReport('refused', msg)
    check = checks[tool.name]
    found = check.within(target) if check.within is not None else None
    if found is None:
        looked = f' (looked for {" or ".join(check.home_layout)})' if check.home_layout else ''
        return ToolReport('refused', f'no {tool.name} under {target}{looked}: {door}')
    reading = probe(tool.name, replace(check, find=lambda: found), requirement, now=now)
    if not reading.present:
        evidence = '; '.join(f'{one.source}: {one.value}' for one in reading.evidence)
        return ToolReport('refused', f'{tool.name} at {found[1]} is refused by its probe ({evidence}): {door}')
    version = reading.version or 'its version'
    if declared.home is None or canonical(declared.home) != canonical(target):
        msg = (
            f'{tool.name} {version} at {target} verifies, but this machine records '
            f'{declared.home or "no home"} ({declared.where}): record it -- set {table} '
            f'home = "{target.as_posix()}" in the host file through its pull request, then render the machine file'
        )
        return ToolReport('refused', msg)
    return ToolReport('recorded', f'{tool.name} {version} at {found[1]} verifies; recorded in {declared.where} home')


def _host(machine: Mapping[str, Any] | None) -> str:
    return str((config.machine() if machine is None else machine).get(HOST_TABLE, {}).get('host') or '<machine>')


def _install_home(found: Path, root: Path, within: Callable[[Path], tuple[str, Path] | None]) -> Path | None:
    """The highest directory below *root* above binary *found* whose ``within`` reader finds exactly *found*."""
    homes = [d for d in found.parents if d != root and d.is_relative_to(root) and (w := within(d)) and w[1] == found]
    return homes[-1] if homes else None


def _walk(root: Path, depth: int, pruned: list[Path]) -> Iterable[Path]:
    """Every file under *root* at most *depth* directories down; binary directories first, nothing hidden or staged.

    Nothing under a directory the caller appends to *pruned* (a found install) is walked any further.
    """
    stack: list[tuple[Path, int]] = [(root, 0)]
    while stack:
        here, level = stack.pop()
        if any(here.is_relative_to(done) for done in pruned):
            continue
        try:
            entries = list(os.scandir(here))
        except OSError:
            continue
        dirs = []
        for entry in entries:
            if entry.name.startswith('.') or entry.name == STAGING:
                continue
            if entry.is_dir(follow_symlinks=False):
                dirs.append(entry.name)
            elif entry.is_file(follow_symlinks=False):
                yield here / entry.name
        if level < depth:
            dirs.sort(key=lambda name: name.lower() in _BINARY_DIRS)  # the stack pops the last first
            stack += [(here / name, level + 1) for name in dirs]


def unrecorded(
    tools: Iterable[Tool],
    *,
    root: Path | None = None,
    checks: Mapping[str, Check] = CHECKS,
    machine: Mapping[str, Any] | None = None,
    depth: int = SCAN_DEPTH,
) -> dict[str, Path]:
    """``{tool: install home}`` for each user-installed tool verified under *root* that the host file does not record.

    *root*: default the family tool root. A tool is looked for by the binary its probe names
    (:func:`~lab_commons.compute.toolchecks.plain_binary`), and an install counts only where the tool's own
    ``within`` reader finds that binary under the home (OpenFOAM: ``platforms/*/bin``) -- what :func:`record`
    verifies before it records a home.
    """
    root = home.tools() if root is None else root
    wanted: dict[str, Tool] = {}
    for tool in tools:
        binary = plain_binary(tool.name)
        if tool.mode == USER_INSTALLED and binary and checks[tool.name].within is not None:
            wanted |= {binary.lower(): tool, f'{binary.lower()}.exe': tool}
    found: dict[str, Path] = {}
    pruned: list[Path] = []
    if not root.is_dir():
        return found
    for file in _walk(root, depth, pruned):
        tool = wanted.get(file.name.lower())
        within = checks[tool.name].within if tool is not None and tool.name not in found else None
        if tool is not None and within is not None and (install := _install_home(file, root, within)) is not None:
            found[tool.name] = install
            pruned.append(install)
    tools_by_name = {tool.name: tool for tool in wanted.values()}
    return {
        name: install
        for name, install in sorted(found.items())
        if (declared := tool_declared(tools_by_name[name], machine=machine).home) is None
        or canonical(declared) != canonical(install)
    }


def unrecorded_row(tool: Tool, install: Path, *, machine: Mapping[str, Any] | None = None) -> str:
    """The sentence naming verified-but-unrecorded *install* and the exact host-file row to add."""
    return (
        f'UNRECORDED: {tool.name} at {install.as_posix()} verifies under the tool root, but no host file records it '
        f'-- add [dev.vendors.{tool.vendor}] home = "{install.as_posix()}" to hosts/{_host(machine)}.toml through a '
        'hosts-config pull request, then render the machine file'
    )


def _git(clone: Path, *args: str) -> str | None:
    """``git -C clone <args>``'s answer, bounded; ``None`` on any failure (the caller fails open)."""
    try:
        done = launch.run(
            ['git', '-C', str(clone), *args],
            capture_output=True,
            text=True,
            encoding='utf-8',
            check=False,
            timeout=GIT_TIMEOUT_S,
        )
    except OSError, subprocess.TimeoutExpired:
        return None
    return done.stdout.strip() or None if done.returncode == 0 else None


def stale_render(machine: Mapping[str, Any] | None = None) -> str | None:
    """``STALE: rendered from <sha>, main is <sha> -- re-render: <command>`` when the render lags hosts-config main.

    ``None`` when it does not, or when the answer cannot be read cheaply (no ``source_sha``, no clone, no
    ``origin/main``): a bounded local read, never the network.
    """
    own = (config.machine() if machine is None else machine).get(HOST_TABLE, {})
    sha, source = own.get(SOURCE_SHA), own.get('source')
    if not sha or not source or not Path(source).is_dir():
        return None
    main = _git(Path(source), 'rev-parse', '--verify', '-q', 'origin/main^{commit}')
    if main is None or main == sha:
        return None
    common = _git(Path(source), 'rev-parse', '--path-format=absolute', '--git-common-dir')
    clone = Path(common).parent if common else Path(source)
    door = (
        f'`python -m dev_lab.dev.devhost render --host {own.get("host") or "<machine>"} '
        f'--from {clone.resolve().as_posix()} --write` (after `git -C {clone.resolve().as_posix()} switch main && '
        'git pull --ff-only`)'
    )
    return f'STALE: rendered from {sha[:12]}, main is {main[:12]} -- re-render: {door}'
