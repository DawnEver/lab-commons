"""THE CATALOGUED PROGRAMS' PROBES: PLECS, SIMBA, OpenFOAM, ngspice, FreeCAD and gmsh read their install.

Each is user-installed in ``tools.toml`` (D524: the catalogue is the family's one third-party program list), so each
check carries a ``within`` reader -- the same layout ``find`` searches, rooted at the home a machine declares
(:mod:`lab_commons.tools.vendor`).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from lab_commons.compute import toolchecks
from lab_commons.compute.toolchecks import CHECKS, openfoam_version, plain_find, searched

#: Each program's binary under a declared home, as its installer lays it out (Windows layout where the tool has one).
_HOMES = [
    ('plecs', 'PLECS.exe'),
    ('freecad', 'bin/FreeCADCmd.exe'),
    ('gmsh', 'gmsh.exe'),
    ('ngspice', 'bin/ngspice_con.exe'),
    ('ngspice', 'Spice64/bin/ngspice_con.exe'),
    ('openfoam', 'platforms/linux64GccDPInt32Opt/bin/blockMesh'),
]


def _plant(root: Path, relative: str) -> Path:
    exe = root / relative
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b'MZ fake')
    return exe


@pytest.mark.parametrize(('tool', 'relative'), _HOMES)
def test_a_program_is_found_under_its_declared_home(tool: str, relative: str, tmp_path: Path) -> None:
    assert CHECKS[tool].within is not None, f'{tool} is user-installed: it is probed under the home a machine declares'
    platform = 'linux' if tool == 'openfoam' else 'win32'
    within = toolchecks.plain_within(tool, platform=platform)
    assert within(tmp_path) is None, 'PLANTED CONTROL: an empty home holds no program'
    exe = _plant(tmp_path, relative)
    assert within(tmp_path) == ('declared home', exe)


def test_simba_is_found_in_the_site_packages_its_home_names(tmp_path: Path) -> None:
    within = CHECKS['simba'].within
    assert within is not None
    assert within(tmp_path) is None, 'PLANTED CONTROL: no aesim.simba under the home'
    init = _plant(tmp_path, 'aesim/simba/__init__.py')
    assert within(tmp_path) == ('declared home', init)


def test_openmagnetics_reads_the_site_packages_its_home_names_and_that_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    check = CHECKS['openmagnetics']
    assert check.within is not None
    assert check.within(tmp_path) is None, 'PLANTED CONTROL: no PyOpenMagnetics under the home'
    bare = _plant(tmp_path / 'bare', 'PyOpenMagnetics/__init__.py')
    assert check.version(bare) is None, 'PLANTED CONTROL: a package with no dist-info beside it states no version'
    init = _plant(tmp_path, 'PyOpenMagnetics/__init__.py')
    assert check.within(tmp_path) == ('declared home', init)
    monkeypatch.setattr(toolchecks.importlib.metadata, 'version', _never_imported)
    meta = tmp_path / 'pyopenmagnetics-1.8.0.dist-info' / 'METADATA'  # the wheel's own folder name
    meta.parent.mkdir()
    meta.write_text('Metadata-Version: 2.1\nName: PyOpenMagnetics\nVersion: 1.8.0\n', encoding='utf-8')
    assert check.version(init) == ('package metadata', '1.8.0')


def test_a_standard_install_directory_is_searched_newest_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(toolchecks.shutil, 'which', lambda _binary: None)
    monkeypatch.setitem(toolchecks._INSTALL_DIRS, 'plecs', {'windows': (f'{tmp_path.as_posix()}/PLECS*',)})
    assert plain_find('plecs', platform='win32')() is None, 'PLANTED CONTROL: nothing installed'
    _plant(tmp_path, 'PLECS 4.7 (64 bit)/PLECS.exe')
    newest = _plant(tmp_path, 'PLECS 4.9 (64 bit)/PLECS.exe')
    assert plain_find('plecs', platform='win32')() == ('install dir', newest)


@pytest.mark.parametrize(
    ('path', 'reading'),
    [
        ('/opt/openfoam11/platforms/linux64GccDPInt32Opt/bin/blockMesh', ('install path', '11')),
        ('/usr/lib/openfoam/openfoam2312/platforms/linux64GccDPInt32Opt/bin/blockMesh', ('install path', '2312')),
        ('/apps/OpenFOAM-v2406/platforms/linux64GccDPInt32Opt/bin/blockMesh', ('install path', '2406')),
        ('/usr/local/bin/blockMesh', ('install', 'unread')),
    ],
)
def test_openfoam_reads_its_release_off_the_install_path(path: str, reading: tuple[str, str]) -> None:
    assert openfoam_version(Path(path)) == reading


def test_the_free_programs_are_light_and_the_solvers_heavy() -> None:
    assert CHECKS['plecs'].heavy
    assert CHECKS['openfoam'].heavy, 'a CFD solver is heavy compute though it needs no license'
    assert not CHECKS['freecad'].heavy
    assert not CHECKS['gmsh'].heavy


@pytest.mark.parametrize(('older', 'newer'), [('openfoam9', 'openfoam11'), ('PLECS 2.9', 'PLECS 2.10')])
def test_the_newest_release_is_ordered_by_number_never_by_letter(
    older: str, newer: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lexical sort ranks ``openfoam9`` above ``openfoam11``; a release's numbers are compared as numbers."""
    monkeypatch.setattr(toolchecks.shutil, 'which', lambda _binary: None)
    monkeypatch.setitem(toolchecks._INSTALL_DIRS, 'plecs', {'windows': (f'{tmp_path.as_posix()}/*',)})
    _plant(tmp_path, f'{older}/PLECS.exe')
    exe = _plant(tmp_path, f'{newer}/PLECS.exe')
    assert plain_find('plecs', platform='win32')() == ('install dir', exe)


def _simba_home(root: Path, version: str) -> Path:
    init = _plant(root, 'aesim/simba/__init__.py')
    meta = root / f'aesim_simba-{version}.dist-info' / 'METADATA'
    meta.parent.mkdir(parents=True)
    meta.write_text(f'Metadata-Version: 2.1\nName: aesim.simba\nVersion: {version}\n', encoding='utf-8')
    return init


def test_simba_reads_the_version_of_the_site_packages_it_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each declared home stamps ITS OWN distribution's version, read off its dist-info -- never this interpreter's."""
    monkeypatch.setattr(toolchecks.importlib.metadata, 'version', _never_imported)
    one, two = _simba_home(tmp_path / 'one', '2024.1'), _simba_home(tmp_path / 'two', '2025.3')
    assert CHECKS['simba'].version(one) == ('package metadata', '2024.1')
    assert CHECKS['simba'].version(two) == ('package metadata', '2025.3')
    assert CHECKS['simba'].version(_plant(tmp_path / 'bare', 'aesim/simba/__init__.py')) is None, (
        'PLANTED CONTROL: a package with no dist-info beside it states no version'
    )


def _never_imported(_name: str) -> str:
    msg = 'the running interpreter was asked for its own version of a package'
    raise AssertionError(msg)


def test_searched_names_every_place_a_declared_home_is_searched(tmp_path: Path) -> None:
    """A refusal names where it looked: the home's own layout for the program (ngspice's official archive: Spice64)."""
    assert searched('ngspice', home=tmp_path, platform='win32') == (
        tmp_path,
        tmp_path / 'bin',
        tmp_path / 'Spice64/bin',
    )
    assert searched('openfoam', home=tmp_path, platform='linux') == (tmp_path / 'platforms/*/bin',)


def test_searched_names_path_and_the_standard_install_directories(monkeypatch: pytest.MonkeyPatch) -> None:
    # PATH is THIS process's, split on its own separator (``C:/one`` is two entries on POSIX); *platform* picks only
    # the install directories.
    monkeypatch.setenv('PATH', os.pathsep.join(['/one', '/two']))
    assert searched('ngspice', platform='win32') == (Path('/one'), Path('/two'), Path('C:/Spice64/bin'))
    with pytest.raises(ValueError, match='simba'):
        searched('simba')
