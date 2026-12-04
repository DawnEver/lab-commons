"""THE CATALOGUED PROGRAMS' PROBES: PLECS, SIMBA, OpenFOAM, ngspice, FreeCAD and gmsh read their install.

Each is user-installed in ``tools.toml`` (D524: the catalogue is the family's one third-party program list), so each
check carries a ``within`` reader -- the same layout ``find`` searches, rooted at the home a machine declares
(:mod:`lab_commons.tools.vendor`).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lab_commons.compute import toolchecks
from lab_commons.compute.toolchecks import CHECKS, openfoam_version, plain_find

#: Each program's binary under a declared home, as its installer lays it out (Windows layout where the tool has one).
_HOMES = [
    ('plecs', 'PLECS.exe'),
    ('freecad', 'bin/FreeCADCmd.exe'),
    ('gmsh', 'gmsh.exe'),
    ('ngspice', 'bin/ngspice_con.exe'),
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
