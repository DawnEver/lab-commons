"""HOW EACH VENDOR TOOL IS READ -- find its executable, read its version, check its install is whole.

The readers :mod:`lab_commons.compute.presence` turns into one verdict per tool. Every reader of the OS
is a module function, so a test passes fakes.

A CHECK LAUNCHES NOTHING: every reader reads files, the registry or package metadata, and never starts the
tool. On Windows a vendor executable handed a flag may open a window instead of answering -- Electronics
Desktop Student's ``ansysedtsv.exe -help`` shows a modal help dialog (2026-11-07), and Fluent and others pop
up too -- so an unattended probe blocked until its timeout and read the tool as failed. A check therefore
proves the install is there and whole, never that it runs or that a license seat is free; seats are what
the host declares. ``tests/test_compute_toolchecks_launch_nothing.py`` holds every :data:`CHECKS` row to it.
"""

from __future__ import annotations

import importlib.machinery
import importlib.metadata
import importlib.util
import os
import re
import shutil
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from lab_commons.compute.probe import OS_NAMES
from lab_commons.tools.managed import installed

if sys.platform == 'win32':
    import ctypes
    import winreg

__all__ = [
    'ANSYS_ENGINES',
    'CHECKS',
    'FEMM_HEADLESS',
    'FEMM_LEGACY_HOMES',
    'FEMM_VERSION_FILE',
    'INSTALL_DOOR',
    'LSDYNA_SOLVERS',
    'LSDYNA_SUITE_DIRS',
    'LSDYNA_SUITE_GLOBS',
    'VERSION_FILES',
    'AnsysEngine',
    'Check',
    'ProbeCrashed',
    'Unmanaged',
    'VersionUnreadable',
    'ansys_find',
    'ansys_layout',
    'ansys_release',
    'ansys_within',
    'binary_version',
    'femm_find',
    'femm_release',
    'femm_version',
    'file_version',
    'installed_smoke',
    'jmag_find',
    'jmag_within',
    'lsdyna_smoke',
    'managed_find',
    'matlab_find',
    'matlab_version',
    'matlab_within',
    'openfoam_version',
    'openmagnetics_find',
    'openmagnetics_within',
    'plain_binary',
    'plain_find',
    'plain_within',
    'searched',
    'simba_find',
    'simba_within',
    'unmanaged',
]

_SYSTEMS: Final = OS_NAMES

#: The programs read as a Python package of the serving venv: import name and distribution name are one.
_SIMBA: Final = 'aesim.simba'
_OPENMAGNETICS: Final = 'PyOpenMagnetics'


@dataclass(frozen=True)
class Check:
    """How one tool is read: *find* its executable, read its *version*, *smoke*-check its install; launches nothing.

    *find* returns ``(source, path)`` or ``None``; *version* ``(source, value)`` or ``None``; *smoke*
    ``(passed, detail)``, read off the install, never by running it (the module docstring). *heavy*: a vendor
    solver and its license seat -- HEAVY COMPUTE, which a light workstation withholds; a plain tool
    (ngspice, node) is not heavy merely because it is probed. *within*: the executable under an install home a
    machine DECLARES (a user-installed tool's ``[dev.vendors.<vendor>] home``, :mod:`lab_commons.tools.vendor`),
    ``(source, path)`` or ``None`` -- the same layout *find* searches, rooted where the machine says. *absent*:
    what an empty *find* reads as -- its real cause and door (a find that is an import names the venv and the
    extra that installs it), else plainly ``not found``. *home_layout*: the globs *within* searches, relative to
    the home, so an empty search names what it looked for there (empty: unnamed).
    """

    find: Callable[[], tuple[str, Path] | None]
    version: Callable[[Path], tuple[str, str] | None]
    smoke: Callable[[Path], tuple[bool, str]]
    heavy: bool
    within: Callable[[Path], tuple[str, Path] | None] | None = None
    absent: str = 'not found'
    home_layout: tuple[str, ...] = ()


# --- the readers ---------------------------------------------------------------------------------------


class ProbeCrashed(RuntimeError):
    """The PROBE failed to read (it measured nothing); not the tool's answer, so it is never cached."""


class VersionUnreadable(Exception):
    """The tool is found but its install states no version; the message names what was read and the door.

    A *version* reader raises it where a missing version is a defect of the install rather than of the
    tool (FEMM). The probe records it as the reading, so the tool is absent with its cause on the card.
    """


def file_version(path: Path) -> str | None:
    """The Windows file version (``a.b.c.d``) of *path*; ``None`` off Windows or when it carries none."""
    if sys.platform != 'win32':
        return None
    api = ctypes.windll.version
    size = api.GetFileVersionInfoSizeW(str(path), None)
    if not size:
        return None
    data = ctypes.create_string_buffer(size)
    if not api.GetFileVersionInfoW(str(path), 0, size, data):
        return None
    block, length = ctypes.c_void_p(), ctypes.c_uint()
    if not api.VerQueryValueW(data, '\\', ctypes.byref(block), ctypes.byref(length)) or not length.value:
        return None
    words = ctypes.cast(block, ctypes.POINTER(ctypes.c_uint32 * 4)).contents  # VS_FIXEDFILEINFO head
    ms, ls = words[2], words[3]
    return f'{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}'


def binary_version(path: Path) -> tuple[str, str] | None:
    """The executable's Windows file version; a binary elsewhere carries none, so ``unread`` (present, unversioned)."""
    found = file_version(path)
    return ('file version', found) if found else ('install', 'unread')


#: The release banner an ngspice binary carries in its bytes (``ngspice-46``), whatever its OS.
_NGSPICE_BANNER: Final = re.compile(rb'ngspice-(\d+(?:\.\d+)*)')


def ngspice_version(path: Path) -> tuple[str, str] | None:
    """The file version, else the release its banner names (``ngspice-46``), read off the bytes; else ``unread``.

    Its Windows console binary carries no file version (MEASURED 2026-11-30); reading it launches nothing.
    """
    if found := file_version(path):
        return 'file version', found
    try:
        named = _NGSPICE_BANNER.search(path.read_bytes())
    except OSError:
        named = None
    return ('binary banner', named.group(1).decode()) if named else ('install', 'unread')


def installed_smoke(path: Path) -> tuple[bool, str]:
    """The install is there: *path* is an executable file. Launches nothing."""
    if path.is_file() and os.access(path, os.X_OK):
        return True, f'{path} is installed and executable'
    return False, f'no executable {path}'


class Unmanaged(Exception):
    """The tool is installed OUTSIDE the managed tool root (:mod:`lab_commons.tools`); the message names the door.

    A *find* reader raises it for an install it may not accept (user ruling 2026-11-25: every tool goes under the
    family-managed root, never a hand install). The probe records it as the reading: absent, with its cause.
    """


#: The door every tool is installed through: ``<INSTALL_DOOR> <tool>`` (:mod:`lab_commons.tools`).
INSTALL_DOOR: Final = 'python -m lab_commons.tools install'


def managed_find(tool: str) -> tuple[str, Path] | None:
    """*tool*'s binary as the managed root records it (``<home>/tools/<tool>/<version>/...``), when it is there.

    Raises:
        Unmanaged: the record is unreadable as one; the message names the door that rewrites it.

    """
    try:
        one = installed(tool)
    except ValueError as unread:
        msg = f'{unread}: reinstall through the door: {INSTALL_DOOR} {tool}'
        raise Unmanaged(msg) from None
    return ('managed', one.binary) if one is not None and one.binary.is_file() else None


def unmanaged(tool: str, path: Path, where: str) -> Unmanaged:
    """The refusal of an install found by hand at *path* (*where*: how it was found), naming the door."""
    door = f'{INSTALL_DOOR} {tool}'
    return Unmanaged(
        f'unmanaged: {path} ({where}) is outside the managed tool root; reinstall through the door: {door}'
    )


#: The FEMM 5 headless engine's binary per OS.
FEMM_HEADLESS: Final = {'linux': 'femm_headless', 'windows': 'femm_headlessw.exe'}

#: Where FEMM 5 was put by hand before the managed root (user ruling 2026-11-25): the old one tool root
#: ``~/.local/opt/femm-qt`` (ruling 2026-11-06) and the Windows installer's ``C:/femm-qt``. An install found
#: there is UNMANAGED -- reported with the door, never accepted.
FEMM_LEGACY_HOMES: Final = {
    'linux': ('~/.local/opt/femm-qt/bin',),
    'windows': ('~/.local/opt/femm-qt/bin', 'C:/femm-qt/bin'),
}


#: The FEMM 5 install's VERSION FILE, beside the binary: femm-qt's own build stamp, which its
#: ``cmake/BuildInfo.cmake`` writes to ``<build>/generated/version.env`` -- ``#`` comment lines and
#: ``KEY=VALUE`` lines, ``FEMM_VERSION=5.0.YYYYMMDD`` among them, femm-qt's ONE version number (its
#: ``project(VERSION)``, the RELEASE date). Installing femm_headless copies it beside the binary. Read where the
#: binary carries no file version (Linux), so the version is measured there too (user ruling 2026-11-25).
FEMM_VERSION_FILE: Final = 'version.env'

#: The version file's key holding the version, and the shape its value must have.
_FEMM_VERSION_KEY: Final = 'FEMM_VERSION'
_DOTTED: Final = re.compile(r'\d+(\.\d+)+')

#: Tool -> the version file its install carries beside its binary, and the key holding the version: what the
#: install door writes where an installer ships none (:mod:`lab_commons.tools.install`).
VERSION_FILES: Final = {'femm': (FEMM_VERSION_FILE, _FEMM_VERSION_KEY)}


def _femm_door(file: Path) -> str:
    """The door out of a missing or unreadable version file: what the install must carry."""
    return (
        f'reinstall femm_headless through `{INSTALL_DOOR} femm` so its install carries {file} '
        f'(the femm-qt build stamp generated/{FEMM_VERSION_FILE}, beside the binary)'
    )


def femm_release(fixed: str) -> str:
    """femm-qt's one version number from a Windows file version: ``5.0.2026.1112`` -> ``5.0.20261112``.

    femm-qt's ``cmake/WinVersion.cmake`` fits ``5.0.YYYYMMDD`` into four 16-bit fields by splitting the
    8-digit patch into ``YYYY`` and ``MMDD``; any other patch sits in field three with field four ``0``.
    """
    major, minor, high, low = fixed.split('.')
    return f'{major}.{minor}.{high}{int(low):04d}' if int(low) else f'{major}.{minor}.{high}'


def femm_version(path: Path, *, platform: str = sys.platform) -> tuple[str, str]:
    """FEMM 5's version, MEASURED: the binary's file version on Windows, else the install's version file.

    Raises:
        VersionUnreadable: no file version (Windows), or no version file or no ``FEMM_VERSION`` in it.

    """
    if _SYSTEMS.get(platform) == 'windows':
        found = file_version(path)
        if found is None:
            msg = f'{path} carries no file version: reinstall femm_headless through `{INSTALL_DOOR} femm`'
            raise VersionUnreadable(msg)
        return 'file version', femm_release(found)
    file = path.parent / FEMM_VERSION_FILE
    try:
        text = file.read_text(encoding='utf-8')
    except FileNotFoundError:
        msg = f'{file} is missing: {_femm_door(file)}'
        raise VersionUnreadable(msg) from None
    except (OSError, UnicodeDecodeError) as exc:
        msg = f'{file} is unreadable ({exc}): {_femm_door(file)}'
        raise VersionUnreadable(msg) from None
    rows = (line.partition('=') for line in text.splitlines() if not line.lstrip().startswith('#'))
    value = next((v.strip() for k, _eq, v in rows if k.strip() == _FEMM_VERSION_KEY), '')
    if not _DOTTED.fullmatch(value):
        msg = f'{file} states no {_FEMM_VERSION_KEY}=<a.b.c>: {_femm_door(file)}'
        raise VersionUnreadable(msg)
    return 'version file', value


def femm_find(
    *,
    platform: str = sys.platform,
    environ: Mapping[str, str] = os.environ,
    which: Callable[[str], str | None] = shutil.which,
) -> tuple[str, Path] | None:
    """The FEMM 5 headless binary: the MANAGED install first, else ``FEMM_DIR`` (or its ``bin``).

    ``FEMM_DIR`` is an explicit declaration (a person's, or a job file's setup line), so it is read as given.
    A binary found anywhere else -- a legacy home (:data:`FEMM_LEGACY_HOMES`) or ``PATH`` -- is a hand install.

    Raises:
        Unmanaged: FEMM is found only in a legacy home or on ``PATH``; the message names the install door.

    """
    system = _SYSTEMS.get(platform)
    if system not in FEMM_HEADLESS:
        return None
    tool = 'femm'
    if found := managed_find(tool):
        return found
    binary = FEMM_HEADLESS[system]
    if root := environ.get('FEMM_DIR'):
        for place in (Path(root), Path(root) / 'bin'):
            if (place / binary).is_file():
                return 'FEMM_DIR', place / binary
    for home in FEMM_LEGACY_HOMES[system]:
        if (exe := Path(home).expanduser() / binary).is_file():
            raise unmanaged(tool, exe, 'a legacy home')
    if on_path := which(binary):
        raise unmanaged(tool, Path(on_path), 'on PATH')
    return None


#: Where MATLAB's standard installer puts its launcher, per OS: ``(directory, glob)``; ``R*`` is the release.
MATLAB_INSTALLS: Final = {
    'windows': (('C:/Program Files/MATLAB', 'R*/bin/matlab.exe'),),
    'linux': (('/usr/local/MATLAB', 'R*/bin/matlab'), ('/opt/MATLAB', 'R*/bin/matlab')),
    'macos': (('/Applications', 'MATLAB_R*.app/bin/matlab'),),
}

_RELEASE: Final = re.compile(r'R\d{4}[ab]')


def matlab_find(
    *,
    platform: str = sys.platform,
    which: Callable[[str], str | None] = shutil.which,
    installs: Mapping[str, Sequence[tuple[str, str]]] = MATLAB_INSTALLS,
) -> tuple[str, Path] | None:
    """MATLAB's launcher: ``matlab`` on ``PATH``, else the newest release under the OS's standard install."""
    if on_path := which('matlab'):
        return 'PATH', Path(on_path).resolve()
    for root, pattern in installs.get(_SYSTEMS.get(platform, ''), ()):
        if found := sorted(Path(root).glob(pattern)):
            return 'install dir', found[-1]
    return None


def matlab_within(*, platform: str = sys.platform) -> Callable[[Path], tuple[str, Path] | None]:
    """MATLAB's launcher under a declared release home (``.../R2024b``): the standard layout below its ``R*``."""

    def within(home: Path) -> tuple[str, Path] | None:
        for _root, pattern in MATLAB_INSTALLS.get(_SYSTEMS.get(platform, ''), ()):
            if (exe := home / pattern.split('/', 1)[1]).is_file():
                return 'declared home', exe
        return None

    return within


def matlab_version(path: Path) -> tuple[str, str] | None:
    """The release (``R2024b``) the launcher's install directory is named for."""
    release = next((m.group(0) for part in path.parts if (m := _RELEASE.search(part))), None)
    return ('install path', release) if release else None


def _package_find(module: str, find: Callable[[str], importlib.machinery.ModuleSpec | None]) -> tuple[str, Path] | None:
    """Python package *module* as THIS interpreter -- the serving repo's own venv -- imports it.

    The location is the package's ``__init__.py``, the file its version and smoke readers read; a spec with no origin
    file (a namespace package, no distribution behind it) is absent, never the interpreter.
    """
    try:
        spec = find(module)
    except ImportError, ValueError:
        return None
    if spec is None or not spec.origin:
        return None
    return 'import', Path(spec.origin)


def _package_within(home: Path, module: str) -> tuple[str, Path] | None:
    """Package *module* in a declared home: the ``site-packages`` directory its distribution is installed into."""
    init = home.joinpath(*module.split('.'), '__init__.py')
    return ('declared home', init) if init.is_file() else None


def _package_version(path: Path, module: str) -> tuple[str, str] | None:
    """The version of the distribution named *module* installed where *path* (its ``__init__.py``) is.

    Read off that site-packages' own dist-info, never through this interpreter's import path: a declared home
    stamps ITS release, not the running venv's.
    """
    site = path.parents[len(module.split('.'))]  # <site>/<module as directories>/__init__.py
    found = next(iter(importlib.metadata.distributions(name=module, path=[str(site)])), None)
    return ('package metadata', found.version) if found is not None else None


def _package_smoke(path: Path, module: str) -> tuple[bool, str]:
    """Package *module*'s files are installed -- never imported, so no license is asked and no native code loads."""
    if path.is_file():
        return True, f'{module} installed at {path}'
    return False, f'no {module} at {path}'


def simba_find(
    *, find: Callable[[str], importlib.machinery.ModuleSpec | None] = importlib.util.find_spec
) -> tuple[str, Path] | None:
    """SIMBA's Python API, ``aesim.simba``, as the running venv imports it (:func:`_package_find`)."""
    return _package_find(_SIMBA, find)


def simba_within(home: Path) -> tuple[str, Path] | None:
    """``aesim.simba`` under a declared ``site-packages`` home (:func:`_package_within`)."""
    return _package_within(home, _SIMBA)


def simba_version(path: Path) -> tuple[str, str] | None:
    """The ``aesim.simba`` release installed at *path* (:func:`_package_version`)."""
    return _package_version(path, _SIMBA)


def simba_smoke(path: Path) -> tuple[bool, str]:
    """``aesim.simba`` is installed at *path* (:func:`_package_smoke`)."""
    return _package_smoke(path, _SIMBA)


def openmagnetics_find(
    *, find: Callable[[str], importlib.machinery.ModuleSpec | None] = importlib.util.find_spec
) -> tuple[str, Path] | None:
    """OpenMagnetics MKF's Python binding, ``PyOpenMagnetics``, as the running venv has it (:func:`_package_find`)."""
    return _package_find(_OPENMAGNETICS, find)


def openmagnetics_within(home: Path) -> tuple[str, Path] | None:
    """``PyOpenMagnetics`` under a declared ``site-packages`` home (:func:`_package_within`)."""
    return _package_within(home, _OPENMAGNETICS)


def openmagnetics_version(path: Path) -> tuple[str, str] | None:
    """The ``PyOpenMagnetics`` release installed at *path* (:func:`_package_version`)."""
    return _package_version(path, _OPENMAGNETICS)


def openmagnetics_smoke(path: Path) -> tuple[bool, str]:
    """``PyOpenMagnetics`` is installed at *path* (:func:`_package_smoke`)."""
    return _package_smoke(path, _OPENMAGNETICS)


#: JMAG's COM registration -- read only to FIND the designer's executable; the probe never dispatches it.
JMAG_DESIGNER: Final = 'designer.Application'


def jmag_find() -> tuple[str, Path] | None:
    """The designer's executable, from its COM registration's ``LocalServer32`` (Windows only)."""
    if sys.platform != 'win32':
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, f'{JMAG_DESIGNER}\\CLSID') as key:
            clsid = winreg.QueryValue(key, None)
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, f'CLSID\\{clsid}\\LocalServer32') as key:
            command = winreg.QueryValue(key, None)
    except OSError:
        return None
    exe = command.strip().split('"')[1] if command.strip().startswith('"') else command.split(' /')[0].strip()
    return ('registry', Path(exe)) if Path(exe).is_file() else None


def jmag_within(home: Path) -> tuple[str, Path] | None:
    """The designer's executable in a declared JMAG-Designer home."""
    exe = home / 'designer.exe'
    return ('declared home', exe) if exe.is_file() else None


def jmag_version(path: Path) -> tuple[str, str] | None:
    """The designer executable's file version."""
    found = file_version(path)
    return ('file version', found) if found else None


#: A plain tool's console binary per OS, when not the tool's own name: Windows' ``ngspice.exe`` is the GUI and
#: ``ngspice_con`` its console; FreeCAD's console is ``FreeCADCmd`` (``freecadcmd`` as Linux packages ship it); PLECS
#: Standalone's executable is ``PLECS``; OpenFOAM is read by ``blockMesh``, which every release of either line ships.
_BINARIES: Final = {
    'ngspice': {'windows': 'ngspice_con'},
    'node': {},
    'freecad': {'windows': 'FreeCADCmd', 'linux': 'freecadcmd', 'macos': 'FreeCADCmd'},
    'gmsh': {},
    'plecs': {'windows': 'PLECS', 'linux': 'PLECS', 'macos': 'PLECS'},
    'openfoam': {'windows': 'blockMesh', 'linux': 'blockMesh', 'macos': 'blockMesh'},
}

#: A plain tool's standard install directories per OS (globs, the newest match first), searched when ``PATH`` does
#: not carry it. UNMEASURED on a family machine (D524, 2026-12-04): FreeCAD's and PLECS' default Windows install
#: directories and the OpenFOAM packages' Linux roots (openfoam.org ``/opt/openfoam<N>``, openfoam.com
#: ``/usr/lib/openfoam/openfoam<YYMM>``); a machine with another layout declares its home instead.
_INSTALL_DIRS: Final = {
    'ngspice': {'windows': ('C:/Spice64/bin',)},
    'freecad': {'windows': ('C:/Program Files/FreeCAD*/bin',)},
    'plecs': {'windows': ('C:/Program Files/Plexim/PLECS*',)},
    'openfoam': {'linux': ('/opt/openfoam*/platforms/*/bin', '/usr/lib/openfoam/openfoam*/platforms/*/bin')},
}

#: Where a plain tool's binary sits under a declared install home (globs relative to it); default: the home or ``bin``.
#: ngspice's official Windows archive (``ngspice-<N>_64.7z``) unpacks to ``Spice64/bin``, its installer's layout.
_IN_HOME: Final = {'ngspice': ('', 'bin', 'Spice64/bin'), 'openfoam': ('platforms/*/bin',)}
_HOME_DEFAULT: Final = ('', 'bin')
_GLOB: Final = frozenset('*?[')


def _binary_in(places: Iterable[Path], binary: str) -> Path | None:
    """The first of *places* holding *binary* (or ``<binary>.exe``)."""
    return next((exe for place in places for exe in (place / binary, place / f'{binary}.exe') if exe.is_file()), None)


_RUNS: Final = re.compile(r'(\d+)')


def _release_order(path: Path) -> tuple[tuple[int, int, str], ...]:
    """*path* as runs of text and numbers, each number compared as a number: ``openfoam11`` above ``openfoam9``."""
    runs = _RUNS.split(path.as_posix().lower())
    return tuple((1, int(run), '') if run.isdecimal() else (0, 0, run) for run in runs)


def _newest_first(pattern: Path) -> list[Path]:
    """Every directory an absolute glob *pattern* matches, the newest release (by its numbers) first."""
    anchor = Path(pattern.anchor)
    return sorted(anchor.glob(pattern.relative_to(anchor).as_posix()), key=_release_order, reverse=True)


def _binary(tool: str, platform: str) -> str:
    return _BINARIES[tool].get(_SYSTEMS.get(platform, ''), tool)


def plain_binary(tool: str, platform: str = sys.platform) -> str | None:
    """The console binary a plain tool's probe looks for on *platform* (no ``.exe``); ``None`` for another tool."""
    return _binary(tool, platform) if tool in _BINARIES else None


def searched(tool: str, *, home: Path | None = None, platform: str = sys.platform) -> tuple[Path, ...]:
    """Every place a plain tool's binary is looked for, globs unexpanded, so a refusal can name them all.

    Under a declared *home*: its layout there (:func:`plain_within`); else each ``PATH`` directory, then the standard
    install directories (:func:`plain_find`).

    Raises:
        ValueError: *tool* is not a plain tool -- its check searches no fixed directories.

    """
    if tool not in _BINARIES:
        msg = f'{tool} is not a plain tool ({", ".join(sorted(_BINARIES))}): its check searches no fixed directories'
        raise ValueError(msg)
    if home is not None:
        return tuple(home / rel for rel in _IN_HOME.get(tool, _HOME_DEFAULT))
    on_path = tuple(Path(entry) for entry in os.environ.get('PATH', '').split(os.pathsep) if entry)
    return on_path + tuple(Path(pattern) for pattern in _install_dirs(tool, platform))


def _install_dirs(tool: str, platform: str) -> tuple[str, ...]:
    return _INSTALL_DIRS.get(tool, {}).get(_SYSTEMS.get(platform, ''), ())


def plain_find(tool: str, *, platform: str = sys.platform) -> Callable[[], tuple[str, Path] | None]:
    """A plain tool's console binary: on ``PATH``, else in a standard install directory (newest first)."""

    def find() -> tuple[str, Path] | None:
        binary = _binary(tool, platform)
        if on_path := shutil.which(binary):
            return 'PATH', Path(on_path)
        places = [place for pattern in _install_dirs(tool, platform) for place in _newest_first(Path(pattern))]
        exe = _binary_in(places, binary)
        return ('install dir', exe) if exe else None

    return find


def plain_within(tool: str, *, platform: str = sys.platform) -> Callable[[Path], tuple[str, Path] | None]:
    """A plain tool's console binary under a declared install home, where its installer lays it out."""

    def within(home: Path) -> tuple[str, Path] | None:
        places = [
            place
            for pattern in searched(tool, home=home, platform=platform)
            for place in (
                sorted(home.glob(pattern.relative_to(home).as_posix()), key=_release_order, reverse=True)
                if _GLOB & set(pattern.as_posix())
                else [pattern]
            )
        ]
        exe = _binary_in(places, _binary(tool, platform))
        return ('declared home', exe) if exe else None

    return within


#: An OpenFOAM install directory naming its release: openfoam.org ``openfoam11``/``OpenFOAM-11``, openfoam.com
#: ``openfoam2312``/``OpenFOAM-v2406``.
_OPENFOAM_RELEASE: Final = re.compile(r'openfoam-?v?(\d+(?:\.\d+)*)', re.IGNORECASE)


def openfoam_version(path: Path) -> tuple[str, str]:
    """The release the innermost OpenFOAM install directory on *path* names; else ``unread`` (present, unversioned)."""
    found = [m.group(1) for part in path.parts if (m := _OPENFOAM_RELEASE.fullmatch(part))]
    return ('install path', found[-1]) if found else ('install', 'unread')


@dataclass(frozen=True)
class AnsysEngine:
    """Where one Ansys engine lives, per OS.

    *on_path*: globs matched in each ``PATH`` directory; *in_release*: globs under one release root (``.../v251``);
    *in_home*: globs under the home of a standalone install outside any release root (an LS-DYNA Suite);
    *elsewhere*: ``(directory, home glob)``: where such standalone homes sit, searched last. *env*: variables an
    installer sets to the engine's executable itself, read right after ``PATH``.
    """

    on_path: Mapping[str, tuple[str, ...]]
    in_release: Mapping[str, tuple[str, ...]]
    elsewhere: Mapping[str, tuple[tuple[str, str], ...]] = field(default_factory=dict)
    env: tuple[str, ...] = ()
    in_home: Mapping[str, tuple[str, ...]] = field(default_factory=dict)


#: The roots release directories ``v<NNN>`` sit under when no ``AWP_ROOT<NNN>`` names one: the full install, then the
#: Student one (Windows); the conventional Linux roots. Same places as motronics ``core/ansys/install.py``.
ANSYS_INSTALLS: Final = {
    'windows': ('C:/Program Files/ANSYS Inc', 'C:/Program Files/ANSYS Inc/ANSYS Student'),
    'linux': ('/usr/ansys_inc', '/ansys_inc'),
}

#: The solver under a standalone LS-DYNA Suite's own home: the full Suite's, then the Student's.
LSDYNA_SUITE_GLOBS: Final = ('lsdyna/lsdyna_[sd]p.e', 'lsdyna/ls-dyna_*.exe')

#: A standalone LS-DYNA Suite's home, as its installer names it under ``C:/Program Files``.
LSDYNA_SUITE_DIRS: Final = 'LS-DYNA Suite*'

#: The four engines, named as the serving repo's resources. MAPDL on Windows is ``ANSYS<NNN>.exe`` (Student:
#: ``MAPDL.exe``); a Student AEDT is ``ansysedtsv`` and its working Fluent is the one inside ``AnsysEM`` (MEASURED on
#: G 2026-11-05 by motronics: Student's standalone Fluent lacks its DLLs). A cluster ``module load`` puts
#: ``mapdl``/``ansys<NNN>``/``fluent``/``lsdyna`` on ``PATH`` and no ``ansysedt``.
ANSYS_ENGINES: Final[Mapping[str, AnsysEngine]] = {
    'mapdl': AnsysEngine(
        on_path={'linux': ('mapdl', 'ansys[0-9][0-9][0-9]'), 'windows': ('ANSYS[0-9][0-9][0-9].exe', 'MAPDL.exe')},
        in_release={
            'linux': ('ansys/bin/mapdl', 'ansys/bin/ansys[0-9][0-9][0-9]'),
            'windows': ('ansys/bin/winx64/ANSYS[0-9][0-9][0-9].exe', 'ansys/bin/winx64/MAPDL.exe'),
        },
    ),
    'fluent': AnsysEngine(
        on_path={'linux': ('fluent',), 'windows': ('fluent.exe',)},
        in_release={
            'linux': ('fluent/bin/fluent',),
            'windows': ('fluent/ntbin/win64/fluent.exe', 'AnsysEM/fluent/ntbin/win64/fluent.exe'),
        },
    ),
    'lsdyna': AnsysEngine(
        on_path={'linux': ('lsdyna',), 'windows': ('lsdyna*.exe',)},
        in_release={'linux': ('ansys/bin/lsdyna',), 'windows': ('ansys/bin/winx64/lsdyna*.exe',)},
        # The standalone LS-DYNA Suite, as motronics ``core/ansys/install.py`` finds it on G; its Student edition
        # (``LS-DYNA Suite R16.1 Student``, MEASURED 2026-11-30) ships the solver as ``ls-dyna_smp_*.exe``
        # and its installer names it in ``ANSYS_LSW_LSDYNA``.
        elsewhere={'windows': (('C:/Program Files', LSDYNA_SUITE_DIRS),)},
        env=('ANSYS_LSW_LSDYNA',),
        in_home={'windows': LSDYNA_SUITE_GLOBS},
    ),
    'aedt': AnsysEngine(
        on_path={'linux': ('ansysedt',), 'windows': ('ansysedt.exe', 'ansysedtsv.exe')},
        in_release={'linux': ('AnsysEM/ansysedt',), 'windows': ('AnsysEM/ansysedt.exe', 'AnsysEM/ansysedtsv.exe')},
    ),
}

_RELEASE_DIR: Final = re.compile(r'^v(\d\d)(\d)$')
_AWP_ROOT: Final = re.compile(r'^AWP_ROOT(\d{3})$')


def _release_roots(system: str, environ: Mapping[str, str]) -> list[tuple[str, Path]]:
    """Every release root, newest first: each ``AWP_ROOT<NNN>``, then each ``v<NNN>`` under the standard installs."""
    named = sorted(((m.group(1), v) for k, v in environ.items() if (m := _AWP_ROOT.match(k))), reverse=True)
    roots = [(f'AWP_ROOT{ver}', Path(value)) for ver, value in named]
    for base in ANSYS_INSTALLS.get(system, ()):
        found = [d for d in Path(base).glob('v*') if _RELEASE_DIR.match(d.name) and d.is_dir()]
        roots += [('install dir', d) for d in sorted(found, key=lambda d: d.name, reverse=True)]
    return roots


def _newest(base: Path, patterns: Iterable[str]) -> Path | None:
    """The last-sorted file under *base* matching the first of *patterns* that matches any."""
    for pattern in patterns:
        if hits := sorted(p for p in base.glob(pattern) if p.is_file()):
            return hits[-1]
    return None


def ansys_find(
    engine: str, *, platform: str = sys.platform, environ: Mapping[str, str] = os.environ
) -> Callable[[], tuple[str, Path] | None]:
    """One Ansys engine: on ``PATH``, else its installer's variable, else an ``AWP_ROOT<NNN>``, else a standard release.

    ``PATH`` is a cluster module's; the variable names the executable itself (``ANSYS_LSW_LSDYNA``). A file under a
    directory not spelled ``v<NNN>`` is never a release.
    """
    spec = ANSYS_ENGINES[engine]

    def find() -> tuple[str, Path] | None:
        system = _SYSTEMS.get(platform, '')
        for place in filter(None, environ.get('PATH', '').split(os.pathsep)):
            if hit := _newest(Path(place), spec.on_path.get(system, ())):
                return 'PATH', hit
        for name in spec.env:
            if (named := environ.get(name)) and Path(named).is_file():
                return name, Path(named)
        for source, root in _release_roots(system, environ):
            if hit := _newest(root, spec.in_release.get(system, ())):
                return source, hit
        in_home = spec.in_home.get(system, ())
        for base, homes in spec.elsewhere.get(system, ()):
            if hit := _newest(Path(base), [f'{homes}/{pattern}' for pattern in in_home]):
                return 'install dir', hit
        return None

    return find


def ansys_within(engine: str, *, platform: str = sys.platform) -> Callable[[Path], tuple[str, Path] | None]:
    """One Ansys engine under a declared home: a release ``v<NNN>`` (it, else the newest under it), else a standalone.

    A standalone install's home (an LS-DYNA Suite's) holds no release: its own layout (*in_home*) is searched there.
    :func:`ansys_layout` names what this searches, for a refusal.
    """
    spec = ANSYS_ENGINES[engine]

    def within(home: Path) -> tuple[str, Path] | None:
        system = _SYSTEMS.get(platform, '')
        if _RELEASE_DIR.match(home.name):
            roots = [home]
        else:
            found = [d for d in home.glob('v*') if _RELEASE_DIR.match(d.name) and d.is_dir()]
            roots = sorted(found, key=lambda d: d.name, reverse=True)
        for root in roots:
            for pattern in spec.in_release.get(system, ()):
                if hits := sorted(p for p in root.glob(pattern) if p.is_file()):
                    return 'declared home', hits[-1]
        hit = _newest(home, spec.in_home.get(system, ()))
        return ('declared home', hit) if hit else None

    return within


def ansys_layout(engine: str, *, platform: str = sys.platform) -> tuple[str, ...]:
    """The globs :func:`ansys_within` searches under a declared home, relative to it: each release's, then a Suite's."""
    spec = ANSYS_ENGINES[engine]
    system = _SYSTEMS.get(platform, '')
    return tuple(f'v<NNN>/{pattern}' for pattern in spec.in_release.get(system, ())) + spec.in_home.get(system, ())


def ansys_release(path: Path) -> tuple[str, str] | None:
    """The release the path names: ``v<NNN>`` (``v251`` -> ``2025 R1``, innermost wins), else a Suite's ``R16.1``."""
    found = [m for part in Path(path).parts if (m := _RELEASE_DIR.match(part))]
    if found:
        return 'install path', f'20{found[-1].group(1)} R{found[-1].group(2)}'
    suite = re.findall(r'R(\d+\.\d+)', Path(path).as_posix())
    return ('install path', f'R{suite[-1]}') if suite else None


#: The solver binaries the LS-DYNA wrapper execs, beside it or in its ``linx64``/``winx64`` directory.
LSDYNA_SOLVERS: Final = ('lsdyna_sp.e', 'lsdyna_dp.e', 'lsdyna_sp.exe', 'lsdyna_dp.exe')


def lsdyna_smoke(path: Path) -> tuple[bool, str]:
    """Passes when a solver binary the wrapper execs exists and is executable -- the install is whole.

    The wrapper would answer no flag license-free anyway: on Ada (2025R1) it exits 1 for ``-h``, ``-help``,
    ``--help``, ``-v``, ``-version`` and ``help`` alike, because it always execs the licensed
    ``lsdyna_sp.e``, which checks out a seat (MEASURED 2026-11-07). So this smoke proves the
    install is whole, never that a seat is free.
    """
    if path.name.startswith('ls-dyna_') and path.is_file() and os.access(path, os.X_OK):
        return True, f'{path} is the solver binary itself (an LS-DYNA Suite Student) and is executable'
    places = (path.parent, path.parent / 'linx64', path.parent / 'winx64')
    for exe in (place / name for place in places for name in LSDYNA_SOLVERS):
        if exe.is_file() and os.access(exe, os.X_OK):
            return True, f'solver binary {exe} is executable'
    return False, f'no executable {"/".join(LSDYNA_SOLVERS)} beside {path} or in its linx64/winx64'


#: Tool -> how it is read. A tool without a check is present where the machine file declares it.
CHECKS: Final[Mapping[str, Check]] = {
    'femm': Check(femm_find, femm_version, installed_smoke, heavy=True),
    'jmag': Check(jmag_find, jmag_version, installed_smoke, heavy=True, within=jmag_within),
    'matlab': Check(matlab_find, matlab_version, installed_smoke, heavy=True, within=matlab_within()),
    'simba': Check(
        simba_find,
        simba_version,
        simba_smoke,
        heavy=True,
        within=simba_within,
        absent=(
            "SIMBA's Python API `aesim.simba` is not importable in this venv -- sync the repo's `simba` extra "
            '(`python -m dev_lab.dev.dep --sync --extra simba`), or declare [dev.vendors.simba] home = '
            '<site-packages holding aesim/simba>'
        ),
    ),
    'openmagnetics': Check(
        openmagnetics_find,
        openmagnetics_version,
        openmagnetics_smoke,
        heavy=False,
        within=openmagnetics_within,
        absent=(
            "OpenMagnetics MKF's Python binding `PyOpenMagnetics` is not importable in this venv -- sync the repo's "
            '`openmagnetics` extra (`python -m dev_lab.dev.dep --sync --extra openmagnetics`), or declare '
            '[dev.vendors.openmagnetics] home = <site-packages holding PyOpenMagnetics>'
        ),
    ),
    'ngspice': Check(
        plain_find('ngspice'), ngspice_version, installed_smoke, heavy=False, within=plain_within('ngspice')
    ),
    'plecs': Check(plain_find('plecs'), binary_version, installed_smoke, heavy=True, within=plain_within('plecs')),
    'openfoam': Check(
        plain_find('openfoam'), openfoam_version, installed_smoke, heavy=True, within=plain_within('openfoam')
    ),
    'freecad': Check(
        plain_find('freecad'), binary_version, installed_smoke, heavy=False, within=plain_within('freecad')
    ),
    'gmsh': Check(plain_find('gmsh'), binary_version, installed_smoke, heavy=False, within=plain_within('gmsh')),
    **{
        engine: Check(
            ansys_find(engine),
            ansys_release,
            lsdyna_smoke if engine == 'lsdyna' else installed_smoke,
            heavy=True,
            within=ansys_within(engine),
            home_layout=ansys_layout(engine),
        )
        for engine in ANSYS_ENGINES
    },
    'node': Check(plain_find('node'), binary_version, installed_smoke, heavy=False),
}
