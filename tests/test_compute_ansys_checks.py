"""The Ansys engine checks: found on PATH, in an AWP_ROOT or a standard release; the release read off the path."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

import pytest

from lab_commons.compute import presence, toolchecks
from lab_commons.compute.toolchecks import ANSYS_ENGINES, CHECKS, ansys_find, ansys_release

ADA = 'ANSYS/2025R1/v251'
NOW: Final = datetime(2026, 12, 30, 12, tzinfo=UTC)

#: (engine, the file a Linux cluster module puts on PATH, relative to its release root).
LINUX_MODULE = [
    ('mapdl', 'ansys/bin/mapdl'),
    ('mapdl', 'ansys/bin/ansys251'),
    ('fluent', 'fluent/bin/fluent'),
    ('lsdyna', 'ansys/bin/lsdyna'),
]

#: (engine, the file under a Windows release root).
WINDOWS_INSTALL = [
    ('mapdl', 'ansys/bin/winx64/ANSYS251.exe'),
    ('fluent', 'fluent/ntbin/win64/fluent.exe'),
    ('fluent', 'AnsysEM/fluent/ntbin/win64/fluent.exe'),
    ('lsdyna', 'ansys/bin/winx64/lsdyna_dp.exe'),
    ('aedt', 'AnsysEM/ansysedt.exe'),
]


def _plant(root: Path, rel: str) -> Path:
    exe = root / rel
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_text('', encoding='utf-8')
    exe.chmod(0o755)
    return exe


@pytest.fixture(autouse=True)
def _no_standard_installs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(toolchecks, 'ANSYS_INSTALLS', {'linux': (str(tmp_path / 'none'),), 'windows': ()})
    engine = toolchecks.ANSYS_ENGINES['lsdyna']  # this host's own LS-DYNA Suite is not a planted install
    monkeypatch.setitem(toolchecks.ANSYS_ENGINES, 'lsdyna', replace(engine, elsewhere={}))


def test_each_engine_is_checked_under_the_serving_repos_resource_name() -> None:
    assert {'aedt', 'mapdl', 'fluent', 'lsdyna'} <= set(CHECKS)
    assert set(ANSYS_ENGINES) == {'aedt', 'mapdl', 'fluent', 'lsdyna'}
    assert all(CHECKS[engine].heavy for engine in ANSYS_ENGINES)


@pytest.mark.parametrize(('engine', 'rel'), LINUX_MODULE)
def test_a_cluster_module_puts_it_on_path_at_its_release(tmp_path: Path, engine: str, rel: str) -> None:
    exe = _plant(tmp_path / ADA, rel)
    found = ansys_find(engine, platform='linux', environ={'PATH': str(exe.parent)})()
    assert found == ('PATH', exe)
    assert ansys_release(exe) == ('install path', '2025 R1')


@pytest.mark.parametrize(('engine', 'rel'), [*LINUX_MODULE, ('aedt', 'AnsysEM/ansysedt')])
def test_linux_finds_it_under_awp_root(tmp_path: Path, engine: str, rel: str) -> None:
    exe = _plant(tmp_path / 'v251', rel)
    environ = {'PATH': '', 'AWP_ROOT251': str(tmp_path / 'v251')}
    assert ansys_find(engine, platform='linux', environ=environ)() == ('AWP_ROOT251', exe)


def test_the_newest_awp_root_wins(tmp_path: Path) -> None:
    _plant(tmp_path / 'v242', 'fluent/bin/fluent')
    new = _plant(tmp_path / 'v251', 'fluent/bin/fluent')
    environ = {'AWP_ROOT242': str(tmp_path / 'v242'), 'AWP_ROOT251': str(tmp_path / 'v251')}
    assert ansys_find('fluent', platform='linux', environ=environ)() == ('AWP_ROOT251', new)


@pytest.mark.parametrize(('engine', 'rel'), WINDOWS_INSTALL)
def test_windows_finds_it_in_the_newest_standard_release(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, engine: str, rel: str
) -> None:
    monkeypatch.setattr(toolchecks, 'ANSYS_INSTALLS', {'windows': (str(tmp_path),)})
    _plant(tmp_path / 'v242', rel)
    exe = _plant(tmp_path / 'v251', rel)
    assert ansys_find(engine, platform='win32', environ={'PATH': ''})() == ('install dir', exe)
    assert ansys_release(exe) == ('install path', '2025 R1')


def test_ada_has_no_aedt(tmp_path: Path) -> None:
    for _engine, rel in LINUX_MODULE:
        _plant(tmp_path / ADA, rel)
    path = str(tmp_path / ADA / 'ansys/bin') + toolchecks.os.pathsep + str(tmp_path / ADA / 'fluent/bin')
    assert ansys_find('aedt', platform='linux', environ={'PATH': path})() is None


# --- planted controls --------------------------------------------------------------------------------


@pytest.mark.parametrize('engine', sorted(ANSYS_ENGINES))
@pytest.mark.parametrize('platform', ['linux', 'win32'])
def test_an_empty_path_and_no_install_finds_nothing(engine: str, platform: str) -> None:
    assert ansys_find(engine, platform=platform, environ={'PATH': ''})() is None


@pytest.mark.parametrize('wrong', ['v25', 'v2511', 'vlatest', 'v25a'])
def test_a_directory_not_spelled_as_a_release_is_never_picked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, wrong: str
) -> None:
    monkeypatch.setattr(toolchecks, 'ANSYS_INSTALLS', {'windows': (str(tmp_path),)})
    _plant(tmp_path / wrong, 'AnsysEM/ansysedt.exe')
    assert ansys_find('aedt', platform='win32', environ={'PATH': ''})() is None
    assert ansys_release(tmp_path / wrong / 'AnsysEM/ansysedt.exe') is None


def test_an_awp_variable_with_another_suffix_is_not_a_release(tmp_path: Path) -> None:
    _plant(tmp_path / 'v251', 'fluent/bin/fluent')
    environ = {'AWP_ROOT': str(tmp_path / 'v251'), 'AWP_ROOT25': str(tmp_path / 'v251')}
    assert ansys_find('fluent', platform='linux', environ=environ)() is None


# --- lsdyna: the install is whole when the solver binary the wrapper execs is there ------------------------


@pytest.mark.parametrize('solver', ['lsdyna_sp.e', 'lsdyna_dp.e'])
def test_lsdyna_smoke_passes_on_the_linux_wrappers_solver_binary(tmp_path: Path, solver: str) -> None:
    wrapper = _plant(tmp_path / ADA, 'ansys/bin/lsdyna')
    _plant(tmp_path / ADA, f'ansys/bin/linx64/{solver}')
    passed, detail = CHECKS['lsdyna'].smoke(wrapper)
    assert passed, detail


@pytest.mark.parametrize('solver', ['lsdyna_sp.exe', 'lsdyna_dp.exe'])
def test_lsdyna_smoke_passes_on_the_windows_solver_binary(tmp_path: Path, solver: str) -> None:
    exe = _plant(tmp_path / 'v251', f'ansys/bin/winx64/{solver}')
    assert CHECKS['lsdyna'].smoke(exe)[0]


def test_lsdyna_smoke_fails_when_the_solver_binary_is_missing(tmp_path: Path) -> None:
    wrapper = _plant(tmp_path / ADA, 'ansys/bin/lsdyna')
    _plant(tmp_path / ADA, 'ansys/bin/linx64/lsdyna_mpp.e')
    passed, detail = CHECKS['lsdyna'].smoke(wrapper)
    assert not passed
    assert 'lsdyna_sp.e' in detail


def test_lsdyna_smoke_fails_when_the_solver_binary_is_not_executable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wrapper = _plant(tmp_path / ADA, 'ansys/bin/lsdyna')
    solver = _plant(tmp_path / ADA, 'ansys/bin/linx64/lsdyna_sp.e')
    monkeypatch.setattr(toolchecks.os, 'access', lambda p, _mode: Path(p) != solver)
    assert not CHECKS['lsdyna'].smoke(wrapper)[0]


def test_windows_finds_the_ls_dyna_suite_and_reads_its_release(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    suites = {'windows': ((str(tmp_path), toolchecks.LSDYNA_SUITE_DIRS),)}
    engine = toolchecks.ANSYS_ENGINES['lsdyna']
    monkeypatch.setitem(toolchecks.ANSYS_ENGINES, 'lsdyna', replace(engine, elsewhere=suites, env=()))
    exe = _plant(tmp_path / 'LS-DYNA Suite R16.1', 'lsdyna/lsdyna_dp.e')
    assert ansys_find('lsdyna', platform='win32', environ={'PATH': ''})() == ('install dir', exe)
    assert ansys_release(exe) == ('install path', 'R16.1')
    assert CHECKS['lsdyna'].smoke(exe)[0]


#: The Student LS-DYNA Suite as MEASURED 2026-11-30: no AWP_ROOT, no ``lsdyna_[sd]p.e``; its installer sets
#: ``ANSYS_LSW_LSDYNA`` to the solver itself, an ``ls-dyna_smp_*`` executable named for its release.
STUDENT_SUITE = (
    'LS-DYNA Suite R16.1 Student/lsdyna/ls-dyna_smp_d_R16.1_180-gd50332dbe5_winx64_ifort190_sse2_studentversion.exe'
)


def test_the_student_suite_is_found_by_its_installers_variable(tmp_path: Path) -> None:
    exe = _plant(tmp_path, STUDENT_SUITE)
    environ = {'PATH': '', 'ANSYS_LSW_LSDYNA': str(exe), 'LSTC_LICENSE': 'Ansys'}
    assert ansys_find('lsdyna', platform='win32', environ=environ)() == ('ANSYS_LSW_LSDYNA', exe)
    assert ansys_release(exe) == ('install path', 'R16.1')
    passed, detail = CHECKS['lsdyna'].smoke(exe)
    assert passed, detail


def test_a_variable_naming_no_file_is_not_a_find(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    engine = toolchecks.ANSYS_ENGINES['lsdyna']
    monkeypatch.setitem(toolchecks.ANSYS_ENGINES, 'lsdyna', toolchecks.AnsysEngine({}, {}, {}, engine.env))
    environ = {'PATH': '', 'ANSYS_LSW_LSDYNA': str(tmp_path / 'gone.exe')}
    assert ansys_find('lsdyna', platform='win32', environ=environ)() is None


def test_the_student_suite_dir_is_found_without_the_variable(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    engine = toolchecks.ANSYS_ENGINES['lsdyna']
    suites = {'windows': ((str(tmp_path), toolchecks.LSDYNA_SUITE_DIRS),)}
    monkeypatch.setitem(toolchecks.ANSYS_ENGINES, 'lsdyna', replace(engine, elsewhere=suites))
    _plant(tmp_path, 'LS-DYNA Suite R16.1 Student/lsdyna/ls-dyna_smp_d_R14.1.1s_1-gef50e1efb1_winx64_ifort190.exe')
    exe = _plant(tmp_path, STUDENT_SUITE)
    assert ansys_find('lsdyna', platform='win32', environ={'PATH': ''})() == ('install dir', exe)


def test_a_declared_suite_home_is_found_by_the_home_probe(tmp_path: Path) -> None:
    """A declared home that IS a standalone LS-DYNA Suite holds no ``v<NNN>``: its own layout is searched there.

    MEASURED on a consumer host: the probe searched only ``v<NNN>/ansys/bin/winx64/lsdyna*.exe`` under the
    Suite home and refused an installed solver.
    """
    home = tmp_path / 'LS-DYNA Suite R16.1 Student'
    exe = _plant(home, 'lsdyna/ls-dyna_smp_d_R16.1_winx64.exe')
    check = replace(CHECKS['lsdyna'], within=toolchecks.ansys_within('lsdyna', platform='win32'))
    one = presence.probe('lsdyna', check, None, now=NOW, home=home)
    assert one.present, one.evidence
    assert (one.evidence[0].source, one.evidence[0].value) == ('find: declared home', str(exe))
    assert (one.evidence[1].source, one.evidence[1].value) == ('version: install path', 'R16.1')


def test_a_declared_release_home_still_wins_over_a_suite_layout(tmp_path: Path) -> None:
    home = tmp_path / 'ANSYS Inc'
    released = _plant(home, 'v251/ansys/bin/winx64/lsdyna_dp.exe')
    _plant(home, 'lsdyna/ls-dyna_smp_d_R16.1_winx64.exe')
    assert toolchecks.ansys_within('lsdyna', platform='win32')(home) == ('declared home', released)


def test_a_declared_home_holding_no_engine_names_that_home_and_both_layouts(tmp_path: Path) -> None:
    """The refusal names the home actually searched and what was looked for under it: a release, or a Suite."""
    home = tmp_path / 'ANSYS Student'
    home.mkdir()
    check = replace(
        CHECKS['lsdyna'],
        within=toolchecks.ansys_within('lsdyna', platform='win32'),
        home_layout=toolchecks.ansys_layout('lsdyna', platform='win32'),
    )
    one = presence.probe('lsdyna', check, None, now=NOW, home=home)
    assert not one.present
    said = one.evidence[-1].value
    assert f'under the declared home {home}' in said
    assert 'v<NNN>/ansys/bin/winx64/lsdyna*.exe' in said
    assert all(glob in said for glob in toolchecks.LSDYNA_SUITE_GLOBS), said
    assert toolchecks.CHECKS['lsdyna'].home_layout == toolchecks.ansys_layout('lsdyna')


# --- ngspice: its console binary carries no Windows file version, but names its release -----------------------------


def test_ngspice_reads_the_release_its_binary_names(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """MEASURED 2026-11-30: ``ngspice_con.exe`` has no file version; its bytes hold ``ngspice-46``. Nothing launched."""
    monkeypatch.setattr(toolchecks, 'file_version', lambda _p: None)
    exe = tmp_path / 'ngspice_con.exe'
    exe.write_bytes(b'MZ\x00\x00 banner ******\x00 ** ngspice-46 : Circuit level simulation program\x00')
    assert CHECKS['ngspice'].version(exe) == ('binary banner', '46')
    exe.write_bytes(b'\x7fELF ngspice-45.2 ')
    assert CHECKS['ngspice'].version(exe) == ('binary banner', '45.2')
    exe.write_bytes(b'no banner here')
    assert CHECKS['ngspice'].version(exe) == ('install', 'unread'), 'a binary naming no release is present, unversioned'


def test_ngspice_prefers_the_file_version(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(toolchecks, 'file_version', lambda _p: '46.0.0.0')
    exe = tmp_path / 'ngspice.exe'
    exe.write_bytes(b'ngspice-46')
    assert CHECKS['ngspice'].version(exe) == ('file version', '46.0.0.0')
