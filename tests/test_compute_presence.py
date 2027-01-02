"""D21: a vendor tool is present only when found, at or above its declared floor, smoke-tested, not failed since.

Every OS reading is a fake :class:`Check`; the cache lives in the test's own machine directory.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from importlib.machinery import ModuleSpec
from pathlib import Path

import pytest

from lab_commons.compute import toolchecks
from lab_commons.compute.presence import (
    TTL,
    Evidence,
    Presence,
    Requirement,
    cached,
    declared_versions,
    demote,
    located,
    measured,
    probe,
    refresh,
    renew,
)
from lab_commons.compute.probe import OS_NAMES
from lab_commons.compute.toolchecks import (
    CHECKS,
    Check,
    matlab_find,
    matlab_version,
    openmagnetics_find,
    plain_within,
    simba_find,
)

NOW = datetime(2026, 10, 16, 12, tzinfo=UTC)
EXE = Path('/opt/tool/bin/tool')
FEMM5 = Requirement('5.0', 'FEMM 5 for -run')
FLOORS = {'femm': FEMM5}


class Fake:
    """A tool whose three readings a test sets, counting how often it is smoke-tested."""

    def __init__(self, *, found: bool = True, version: str | None = '5.0', smoke: bool = True) -> None:
        """Found, at version 5.0, passing its smoke -- unless told otherwise."""
        self.found, self.version, self.passes, self.smokes = found, version, smoke, 0

    def check(self) -> Check:
        def smoke(_path: Path) -> tuple[bool, str]:
            self.smokes += 1
            return self.passes, 'exit 0' if self.passes else 'exit 1'

        return Check(
            lambda: ('install dir', EXE) if self.found else None,
            lambda _p: ('--version', self.version) if self.version else None,
            smoke,
            heavy=True,
        )


def test_found_at_the_declared_version_and_smoked_is_present_with_its_evidence() -> None:
    """PLANTED CONTROL for every refusal below: all four agree, and each reading is on record."""
    one = probe('femm', Fake().check(), FEMM5, now=NOW)
    assert one.present
    assert [e.source for e in one.evidence] == ['find: install dir', 'version: --version', 'smoke']
    assert one.evidence[0].value == str(EXE)
    assert {e.time for e in one.evidence} == {NOW.isoformat()}


@pytest.mark.parametrize(
    ('fake', 'declared', 'last'),
    [
        (Fake(found=False), FEMM5, 'not found'),
        (Fake(version=None), FEMM5, 'unreadable'),
        (Fake(version='4.2'), FEMM5, 'below the floor 5.0 (FEMM 5 for -run)'),
        (Fake(smoke=False), None, 'FAILED: exit 1'),
    ],
)
def test_any_one_disagreeing_source_makes_it_absent_and_names_why(
    fake: Fake, declared: Requirement | None, last: str
) -> None:
    one = probe('femm', fake.check(), declared, now=NOW)
    assert not one.present
    assert one.evidence[-1].value == last


def test_a_failed_step_runs_no_later_step() -> None:
    fake = Fake(version='4.2')
    probe('femm', fake.check(), FEMM5, now=NOW)
    assert fake.smokes == 0, 'a version below the floor never spends a license on a smoke'


def test_a_reading_is_cached_for_its_ttl_and_retaken_after(tmp_path: Path) -> None:
    fake, state = Fake(), tmp_path / 'presence.json'
    assert refresh(FLOORS, checks={'femm': fake.check()}, state=state, now=NOW)['femm'].present
    refresh(FLOORS, checks={'femm': fake.check()}, state=state, now=NOW + TTL / 2)
    assert fake.smokes == 1, 'inside its TTL the smoke is not run again'
    later = NOW + TTL + timedelta(seconds=1)
    assert not cached(checks={'femm': fake.check()}, state=state, now=later)['femm'].present, 'stale reads absent'
    refresh(FLOORS, checks={'femm': fake.check()}, state=state, now=later)
    assert fake.smokes == 2


def test_never_probed_is_absent(tmp_path: Path) -> None:
    one = cached(checks={'femm': Fake().check()}, state=tmp_path / 'none.json', now=NOW)['femm']
    assert not one.present
    assert one.evidence[-1].value == 'never run on this host'


def test_a_real_failure_demotes_until_the_next_smoke_passes(tmp_path: Path) -> None:
    fake, state = Fake(), tmp_path / 'presence.json'
    checks = {'femm': fake.check()}
    refresh(FLOORS, checks=checks, state=state, now=NOW)
    demote(['femm'], 'exit 4 on tests/femm', state=state, now=NOW + timedelta(minutes=1))
    after = cached(checks=checks, state=state, now=NOW + timedelta(minutes=2))['femm']
    assert not after.present
    assert (after.evidence[-1].source, after.evidence[-1].value) == ('failure', 'exit 4 on tests/femm')
    fake.passes = False
    assert not refresh(FLOORS, checks=checks, state=state, now=NOW + timedelta(minutes=3))['femm'].present
    assert fake.smokes == 2, 'a demoted tool is smoke-tested again at once, inside its TTL'
    fake.passes = True
    demote(['femm'], 'again', state=state, now=NOW + timedelta(minutes=4))
    assert refresh(FLOORS, checks=checks, state=state, now=NOW + timedelta(minutes=5))['femm'].present


def test_the_family_floor_is_declared_once_in_the_serving_repo_with_its_reason(tmp_path: Path) -> None:
    assert declared_versions(tmp_path) == {}
    (tmp_path / 'pyproject.toml').write_text(
        '[tool.lab_commons.tools]\njmag = {floor = "25.2", reason = "designer.exe -w"}\n'
        'femm = {floor = "5.0", reason = "-run", below = "6", incompatible = "6 drops -run"}\n',
        'utf-8',
    )
    assert declared_versions(tmp_path) == {
        'jmag': Requirement('25.2', 'designer.exe -w'),
        'femm': Requirement('5.0', '-run', '6', '6 drops -run'),
    }


def test_one_release_is_declared_with_the_reason_only_it_serves(tmp_path: Path) -> None:
    """User ruling 2026-11-25: the family runs only the newest FEMM 5 release -- one exact version, as data."""
    (tmp_path / 'pyproject.toml').write_text(
        '[tool.lab_commons.tools]\nfemm = {exact = "5.0.20261112", reason = "only the newest FEMM 5"}\n', 'utf-8'
    )
    assert declared_versions(tmp_path) == {'femm': Requirement('5.0.20261112', 'only the newest FEMM 5', exact=True)}


def test_the_one_release_admits_itself_and_refuses_older_and_newer_naming_each_door() -> None:
    newest = Requirement('5.0.20261112', 'only the newest FEMM 5', exact=True)
    assert probe('femm', Fake(version='5.0.20261112').check(), newest, now=NOW).present  # PLANTED CONTROL
    older = probe('femm', Fake(version='5.0.20261021').check(), newest, now=NOW)
    assert not older.present
    assert older.evidence[-1].value == (
        'older than 5.0.20261112, the one release allowed (only the newest FEMM 5): upgrade to 5.0.20261112'
    )
    newer = probe('femm', Fake(version='5.0.20261201').check(), newest, now=NOW)
    assert not newer.present, 'a newer release is refused too, so the declaration moves deliberately'
    assert newer.evidence[-1].value == (
        'newer than 5.0.20261112, the one release allowed (only the newest FEMM 5): '
        'move the [tool.lab_commons.tools] declaration to it once it is measured'
    )
    unread = probe('femm', Fake(version='unread').check(), newest, now=NOW)
    assert not unread.present, 'an unordered reading is never the one release'


def test_a_reading_against_one_release_survives_the_cache_round_trip(tmp_path: Path) -> None:
    state, fake = tmp_path / 'presence.json', Fake(version='5.0.20261112')
    newest = {'femm': Requirement('5.0.20261112', 'only the newest FEMM 5', exact=True)}
    assert refresh(newest, checks={'femm': fake.check()}, state=state, now=NOW)['femm'].present
    assert json.loads(state.read_text('utf-8'))['femm']['required'] == '==5.0.20261112'
    assert renew('femm', checks={'femm': fake.check()}, state=state, now=NOW + TTL).present
    fake.version = '5.0.20261201'
    assert not renew('femm', checks={'femm': fake.check()}, state=state, now=NOW + 2 * TTL).present, (
        'PLANTED CONTROL: renewed against the stored exact release, a newer build is refused'
    )


@pytest.mark.parametrize(
    'row',
    [
        'femm = "5.0"',  # a bare version: a pin with no reason
        'femm = {exact = "5.0.20261112"}',  # one release with no reason
        'femm = {exact = "5.0.20261112", floor = "5.0", reason = "r"}',  # one release AND a floor
        'femm = {exact = "5.0.20261112", reason = "r", below = "6", incompatible = "x"}',  # one release AND a bound
        'femm = {floor = "5.0"}',  # a floor with no reason
        'femm = {floor = "5.0", reason = "-run", below = "6"}',  # an upper bound with no incompatibility
        'femm = {floor = 5, reason = "-run"}',
    ],
)
def test_a_pin_or_an_unreasoned_bound_is_refused_naming_the_shape(tmp_path: Path, row: str) -> None:
    (tmp_path / 'pyproject.toml').write_text(f'[tool.lab_commons.tools]\n{row}\n', 'utf-8')
    with pytest.raises(ValueError, match='floor with its reason') as refused:
        declared_versions(tmp_path)
    assert 'exact = "' in str(refused.value), 'the refusal quotes the one-release shape too'


def test_a_later_build_meets_the_floor_and_an_earlier_one_is_refused_naming_it() -> None:
    """Live 2026-10-17: JMAG reads 25.2.01zp, which an exact "25.2.0.0" misread as absent."""
    jmag = Requirement('25.2', 'designer.exe -w needs 25.2')
    assert probe('jmag', Fake(version='25.2.01zp').check(), jmag, now=NOW).present  # PLANTED CONTROL
    refused = probe('jmag', Fake(version='25.1').check(), jmag, now=NOW)
    assert not refused.present
    assert refused.evidence[-1].value == 'below the floor 25.2 (designer.exe -w needs 25.2)'


def test_an_upper_bound_refuses_at_and_above_it_naming_the_incompatibility() -> None:
    capped = Requirement('5.0', '-run', below='6', incompatible='6 drops -run')
    assert probe('femm', Fake(version='5.9').check(), capped, now=NOW).present  # PLANTED CONTROL
    refused = probe('femm', Fake(version='6.0').check(), capped, now=NOW)
    assert refused.evidence[-1].value == 'not below 6 (6 drops -run)'


def test_an_undeclared_tool_is_present_at_any_version_and_records_it() -> None:
    one = probe('node', Fake(version='v99.0.1').check(), None, now=NOW)
    assert one.present
    assert measured({'node': one}) == {'node': 'v99.0.1'}


def test_measured_names_only_present_tools_at_the_version_read() -> None:
    gone = probe('femm', Fake(smoke=False).check(), None, now=NOW)
    here = probe('jmag', Fake(version='25.2.01zp').check(), None, now=NOW)
    assert measured({'femm': gone, 'jmag': here}) == {'jmag': '25.2.01zp'}


def test_a_present_tool_is_located_where_the_probe_found_it(tmp_path: Path) -> None:
    """PLANTED CONTROL for the absences below: present, its location survives the cache round trip."""
    one = probe('femm', Fake().check(), FEMM5, now=NOW)
    assert one.location == EXE
    assert located({'femm': one}) == {'femm': EXE}
    state = tmp_path / 'presence.json'
    refresh(FLOORS, checks={'femm': Fake().check()}, state=state, now=NOW)
    assert located(cached(checks={'femm': Fake().check()}, state=state, now=NOW)) == {'femm': EXE}


@pytest.mark.parametrize('fake', [Fake(found=False), Fake(version='4.2'), Fake(smoke=False)])
def test_an_absent_tool_has_no_location_even_when_it_was_found(fake: Fake) -> None:
    one = probe('femm', fake.check(), FEMM5, now=NOW)
    assert not one.present
    assert one.location is None
    assert located({'femm': one}) == {}


def test_a_tool_never_probed_on_this_host_has_no_location(tmp_path: Path) -> None:
    one = cached(checks={'femm': Fake().check()}, state=tmp_path / 'none.json', now=NOW)['femm']
    assert (one.present, one.location) == (False, None)


def test_a_printed_version_is_ordered_by_its_first_numbered_token() -> None:
    reads = {'v20.11.0': ('20.11', '20.12'), 'FEMM 5.0 (build 7)': ('5.0', '5.01'), 'R2025b': ('R2025a', 'R2026a')}
    for printed, (meets, misses) in reads.items():
        assert probe('t', Fake(version=printed).check(), Requirement(meets, 'r'), now=NOW).present
        assert not probe('t', Fake(version=printed).check(), Requirement(misses, 'r'), now=NOW).present


def test_a_reading_taken_against_an_exact_pin_is_upgraded_on_read_and_re_probed(tmp_path: Path) -> None:
    """OLD-SHAPE-READER: a stored entry without ``required`` predates floors, so it is due at once."""
    state, fake = tmp_path / 'presence.json', Fake(version='25.2.01zp')
    pinned = Presence('jmag', present=False, evidence=(Evidence('version', 'declared 25.2.0.0', NOW.isoformat()),))
    state.write_text(json.dumps({'jmag': {**pinned.row(), 'probed': NOW.isoformat()}}), 'utf-8')
    floors = {'jmag': Requirement('25.2', 'designer.exe -w')}
    later = NOW + TTL / 2
    assert refresh(floors, checks={'jmag': fake.check()}, state=state, now=later)['jmag'].present
    assert fake.smokes == 1
    refresh(floors, checks={'jmag': fake.check()}, state=state, now=later)
    assert fake.smokes == 1, 'PLANTED CONTROL: an upgraded reading holds for its TTL like any other'
    refresh({'jmag': Requirement('25.3', 'x')}, checks={'jmag': fake.check()}, state=state, now=later)
    assert fake.smokes == 1, 'a raised floor re-probes at once, and refuses before the smoke'
    assert not cached(checks={'jmag': fake.check()}, state=state, now=later)['jmag'].present


@pytest.mark.parametrize('tool', ['femm', 'jmag', 'matlab', 'simba'])
def test_every_vendor_tool_has_a_check(tool: str) -> None:
    assert tool in CHECKS


@pytest.mark.parametrize(
    ('platform', 'launcher'),
    [('win32', 'R2024b/bin/matlab.exe'), ('linux', 'R2024b/bin/matlab'), ('darwin', 'MATLAB_R2024b.app/bin/matlab')],
)
def test_matlab_is_found_in_its_install_and_its_release_is_its_version(
    tmp_path: Path, platform: str, launcher: str
) -> None:
    system = {'win32': 'windows', 'linux': 'linux', 'darwin': 'macos'}[platform]
    pattern = 'MATLAB_R*.app/bin/matlab' if system == 'macos' else launcher.replace('R2024b', 'R*')
    installs = {system: ((str(tmp_path), pattern),)}
    assert matlab_find(platform=platform, which=lambda _p: None, installs=installs) is None
    (tmp_path / launcher).parent.mkdir(parents=True)
    (tmp_path / launcher).write_bytes(b'')
    found = matlab_find(platform=platform, which=lambda _p: None, installs=installs)
    assert found == ('install dir', tmp_path / launcher)
    assert matlab_version(found[1]) == ('install path', 'R2024b')


def test_simba_is_found_where_its_python_api_imports() -> None:
    spec = ModuleSpec('aesim.simba', None, origin='/venv/aesim/simba/__init__.py')
    assert simba_find(find=lambda name: spec if name == 'aesim.simba' else None) == ('import', Path(spec.origin))
    namespace = ModuleSpec('aesim.simba', None)  # PLANTED: a namespace package has no origin file
    assert simba_find(find=lambda _name: namespace) is None, 'no package file is absent, never the interpreter'
    assert simba_find(find=lambda _name: None) is None

    def missing_parent(_name: str) -> object:
        msg = 'aesim'
        raise ModuleNotFoundError(msg)

    assert simba_find(find=missing_parent) is None, 'no aesim package at all is absent, never an error'


def test_openmagnetics_is_found_where_its_python_binding_is_installed() -> None:
    spec = ModuleSpec('PyOpenMagnetics', None, origin='/venv/PyOpenMagnetics/__init__.py')
    found = openmagnetics_find(find=lambda name: spec if name == 'PyOpenMagnetics' else None)
    assert found == ('import', Path(spec.origin))
    namespace = ModuleSpec('PyOpenMagnetics', None)  # PLANTED: a namespace package has no origin file
    assert openmagnetics_find(find=lambda _name: namespace) is None
    assert openmagnetics_find(find=lambda _name: None) is None
    evidence = probe('openmagnetics', replace(CHECKS['openmagnetics'], find=lambda: None), None, now=NOW).evidence
    assert '`PyOpenMagnetics` is not importable in this venv' in evidence[-1].value
    assert 'python -m dev_lab.dev.dep --sync --extra openmagnetics' in evidence[-1].value


def test_an_absent_import_names_its_cause_and_the_extra_that_syncs_it() -> None:
    """SIMBA's find is an import: its absence names the venv, the repo's `simba` extra and the home door."""
    check = replace(CHECKS['simba'], find=lambda: None)
    evidence = probe('simba', check, None, now=NOW).evidence[-1].value
    assert "SIMBA's Python API `aesim.simba` is not importable in this venv" in evidence
    assert 'python -m dev_lab.dev.dep --sync --extra simba' in evidence
    assert '[dev.vendors.simba] home = <site-packages holding aesim/simba>' in evidence
    # PLANTED CONTROL: a check with no stated absence still reads as plainly not found
    plain = replace(CHECKS['gmsh'], find=lambda: None)
    assert probe('gmsh', plain, None, now=NOW).evidence[-1].value == 'not found'


def test_jmag_is_present_at_the_designer_executables_file_version(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """PLANTED CONTROL: an installed designer carrying file version 25.2.1.0 meets the floor 25.2."""
    exe = tmp_path / 'designer.exe'
    exe.write_bytes(b'')
    exe.chmod(0o755)
    jmag = replace(CHECKS['jmag'], find=lambda: ('registry', exe))
    monkeypatch.setattr(toolchecks, 'file_version', lambda _p: '25.2.1.0')
    one = probe('jmag', jmag, Requirement('25.2', 'designer file version'), now=NOW)
    assert one.present, one.evidence
    assert one.version == '25.2.1.0'


def test_jmag_without_a_file_version_is_absent_naming_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    exe = tmp_path / 'designer.exe'
    exe.write_bytes(b'')
    monkeypatch.setattr(toolchecks, 'file_version', lambda _p: None)
    one = probe('jmag', replace(CHECKS['jmag'], find=lambda: ('registry', exe)), None, now=NOW)
    assert not one.present
    assert one.evidence[-1] == Evidence('version', 'unreadable', NOW.isoformat())


# --- a stale reading is re-probed in place, never read as absent ---------------------------------------


def test_a_stale_but_healthy_reading_is_re_probed_and_admitted(tmp_path: Path) -> None:
    """The 2026-10-20 incident: every check passed, only the TTL clause failed, and a 10-hour step died."""
    fake, state = Fake(), tmp_path / 'presence.json'
    checks = {'femm': fake.check()}
    refresh(FLOORS, checks=checks, state=state, now=NOW)
    later = NOW + TTL + timedelta(seconds=1)
    assert cached(checks=checks, state=state, now=later)['femm'].evidence[-1].source == 'ttl', 'planted control'
    one = renew('femm', checks=checks, state=state, now=later)
    assert one.present
    assert fake.smokes == 2
    assert cached(checks=checks, state=state, now=later)['femm'].present, 'the fresh reading is stored'


def test_a_stale_reading_whose_re_probe_fails_is_absent_naming_the_failing_clause(tmp_path: Path) -> None:
    fake, state = Fake(), tmp_path / 'presence.json'
    checks = {'femm': fake.check()}
    refresh(FLOORS, checks=checks, state=state, now=NOW)
    fake.passes = False
    one = renew('femm', checks=checks, state=state, now=NOW + TTL + timedelta(seconds=1))
    assert not one.present
    assert (one.evidence[-1].source, one.evidence[-1].value) == ('smoke', 'FAILED: exit 1')


def test_the_re_probe_holds_the_stored_floor(tmp_path: Path) -> None:
    fake, state = Fake(), tmp_path / 'presence.json'
    checks = {'femm': fake.check()}
    refresh(FLOORS, checks=checks, state=state, now=NOW)
    fake.version = '4.2'
    one = renew('femm', checks=checks, state=state, now=NOW + TTL + timedelta(seconds=1))
    assert not one.present
    assert one.evidence[-1].value.startswith('below the floor 5.0')


@pytest.mark.parametrize('why', ['failed', 'demoted', 'fresh'])
def test_only_a_merely_stale_reading_is_re_probed(tmp_path: Path, why: str) -> None:
    fake, state = Fake(smoke=why != 'failed'), tmp_path / 'presence.json'
    checks = {'femm': fake.check()}
    refresh(FLOORS, checks=checks, state=state, now=NOW)
    if why == 'demoted':
        demote(['femm'], 'exit 4', state=state, now=NOW + timedelta(minutes=1))
    fake.passes = True
    at = NOW + timedelta(minutes=2) if why == 'fresh' else NOW + TTL + timedelta(seconds=1)
    one = renew('femm', checks=checks, state=state, now=at)
    assert fake.smokes == 1, 'a failed or demoted reading is the forge refresh to retake, not a unit'
    assert one.present == (why == 'fresh')


def test_concurrent_callers_on_one_stale_reading_share_one_probe(tmp_path: Path) -> None:
    fake, state = Fake(), tmp_path / 'presence.json'
    refresh(FLOORS, checks={'femm': fake.check()}, state=state, now=NOW)
    slow = fake.check()

    def smoke(path: Path) -> tuple[bool, str]:
        time.sleep(0.2)
        return slow.smoke(path)

    checks = {'femm': Check(slow.find, slow.version, smoke, heavy=True)}
    later = NOW + TTL + timedelta(seconds=1)
    got: list[bool] = []
    threads = [
        threading.Thread(target=lambda: got.append(renew('femm', checks=checks, state=state, now=later).present))
        for _ in range(8)
    ]
    for one in threads:
        one.start()
    for one in threads:
        one.join()
    assert got == [True] * 8
    assert fake.smokes == 2, 'one re-probe; the other seven read its result'


# INCIDENT 2026-10-20 01:25: `designer -w` smoke-run from a hidden detached serve INHERITED an invalid stdin,
# raised `[WinError 6] The handle is invalid`, and the FAILED reading stuck for its TTL -- every run refused
# while JMAG was fine. A check now starts no child at all (toolchecks' module docstring); a probe that crashed
# measured nothing.


def test_a_probe_that_crashes_records_no_reading_and_is_retaken(tmp_path: Path) -> None:
    """A crash is the probe's own error, not the tool's answer: nothing is stored, so the next refresh re-probes."""
    state, smokes = tmp_path / 'presence.json', []

    def smoke(_path: Path) -> tuple[bool, str]:
        smokes.append(1)
        crashed = 'OSError: [WinError 6] The handle is invalid'
        raise toolchecks.ProbeCrashed(crashed)

    check = Check(lambda: ('install dir', EXE), lambda _p: ('--version', '5.0'), smoke, heavy=True)
    assert not refresh(FLOORS, checks={'femm': check}, state=state, now=NOW)['femm'].present
    assert 'femm' not in json.loads(state.read_text(encoding='utf-8') if state.exists() else '{}')
    refresh(FLOORS, checks={'femm': check}, state=state, now=NOW + timedelta(seconds=1))
    assert len(smokes) == 2, 'a crashed probe must not be cached for its TTL'


def test_a_tool_that_answers_failed_is_still_cached(tmp_path: Path) -> None:
    """The planted other side: the TOOL's own failure is a reading, kept for its TTL."""
    fake, state = Fake(smoke=False), tmp_path / 'presence.json'
    refresh(FLOORS, checks={'femm': fake.check()}, state=state, now=NOW)
    refresh(FLOORS, checks={'femm': fake.check()}, state=state, now=NOW + TTL / 2)
    assert fake.smokes == 1


def test_a_re_probe_that_crashes_keeps_the_stale_reading_and_raises_nothing(tmp_path: Path) -> None:
    """The crash rule through :func:`renew`: a probe that measured nothing replaces no reading."""
    fake, state = Fake(), tmp_path / 'presence.json'
    refresh(FLOORS, checks={'femm': fake.check()}, state=state, now=NOW)
    before = state.read_text(encoding='utf-8')

    def crashes(_path: Path) -> tuple[bool, str]:
        crashed = 'OSError: [WinError 6] The handle is invalid'
        raise toolchecks.ProbeCrashed(crashed)

    check = Check(lambda: ('install dir', EXE), lambda _p: ('--version', '5.0'), crashes, heavy=True)
    one = renew('femm', checks={'femm': check}, state=state, now=NOW + TTL + timedelta(seconds=1))
    assert one.evidence[-1].source == 'ttl', 'still the stale reading, never a crash cached as absent'
    assert state.read_text(encoding='utf-8') == before


def test_the_toolchecks_os_map_is_the_probe_map() -> None:
    assert toolchecks._SYSTEMS is OS_NAMES


@pytest.mark.parametrize('tool', ['ngspice', 'node'])
def test_a_plain_tool_is_supplied_only_where_its_probe_finds_it_installed(
    tool: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A plain tool (ngspice, node) is PROBED, never assumed on every OS: absent -> unfound; present -> its version."""
    check = CHECKS[tool]
    monkeypatch.setattr(toolchecks, '_INSTALL_DIRS', {})
    monkeypatch.setattr(toolchecks.shutil, 'which', lambda _binary: None)
    assert check.find() is None, 'PLANTED CONTROL: an absent tool is not supplied'
    exe = tmp_path / 'tool'
    monkeypatch.setattr(toolchecks.shutil, 'which', lambda _binary: str(exe))
    assert check.find() == ('PATH', exe)
    assert not check.smoke(exe)[0], 'a path with no file behind it is not installed'
    exe.write_bytes(b'')
    monkeypatch.setattr(toolchecks, 'file_version', lambda _p: '45.2.0.0')
    assert check.version(exe) == ('file version', '45.2.0.0')
    monkeypatch.setattr(toolchecks, 'file_version', lambda _p: None)
    assert check.version(exe) == ('install', 'unread'), 'a binary with no file version is present, unversioned'
    monkeypatch.setattr(toolchecks.os, 'access', lambda _p, _mode: True)
    assert check.smoke(exe)[0]


def test_heavy_compute_is_the_vendor_solvers_and_nothing_else() -> None:
    """HEAVY is a declared mark, never "every probed tool".

    A light workstation withholds heavy compute; a plain tool (ngspice, node) is not heavy because it gained a probe.
    """
    assert {name for name, check in CHECKS.items() if check.heavy} == {
        'aedt',
        'femm',
        'fluent',
        'jmag',
        'lsdyna',
        'mapdl',
        'matlab',
        'openfoam',
        'plecs',
        'simba',
    }
    assert {name for name, check in CHECKS.items() if not check.heavy} == {
        'freecad',
        'gmsh',
        'ngspice',
        'node',
        'openmagnetics',
    }


def _ngspice_off_path() -> Check:
    """The ngspice Windows layout, NOT on PATH nor in a standard install dir: only its declared home holds it."""
    return Check(
        lambda: None,
        lambda _p: ('banner', '46'),
        lambda path: (True, f'read {path.name}'),
        heavy=False,
        within=plain_within('ngspice', platform='win32'),
    )


def _spice64(tmp_path: Path) -> Path:
    home = tmp_path / 'ngspice' / 'ngspice-46'
    (home / 'Spice64' / 'bin').mkdir(parents=True)
    (home / 'Spice64' / 'bin' / 'ngspice_con.exe').write_bytes(b'ngspice-46')
    return home


def test_a_tool_under_its_declared_home_is_present_though_off_path(tmp_path: Path) -> None:
    """The recurring defect (user report 2026-12-17): the probe read only PATH and ignored the declared home."""
    home = _spice64(tmp_path)
    one = probe('ngspice', _ngspice_off_path(), None, now=NOW, home=home)
    assert one.present, one.evidence
    assert one.evidence[0].source == 'find: declared home'
    assert one.evidence[0].value == str(home / 'Spice64' / 'bin' / 'ngspice_con.exe')


def test_a_declared_home_holding_nothing_is_absent_naming_it_and_its_door(tmp_path: Path) -> None:
    on_path = replace(_ngspice_off_path(), find=lambda: ('PATH', EXE))
    one = probe('ngspice', on_path, None, now=NOW, home=tmp_path / 'wrong')
    assert not one.present, 'a wrong declaration is never masked by a binary on PATH'
    assert str(tmp_path / 'wrong') in one.evidence[-1].value
    assert 'hosts-config' in one.evidence[-1].value


def test_a_reading_taken_without_the_declared_home_is_retaken_with_it(tmp_path: Path) -> None:
    state, home = tmp_path / 'tool-presence.json', _spice64(tmp_path)
    checks = {'ngspice': _ngspice_off_path()}
    assert not refresh({}, checks=checks, state=state, now=NOW, homes=lambda _t: None)['ngspice'].present
    assert refresh({}, checks=checks, state=state, now=NOW, homes=lambda _t: home)['ngspice'].present
    stored = json.loads(state.read_text(encoding='utf-8'))
    stored['ngspice'] = {**stored['ngspice'], 'home': None, 'present': True}
    state.write_text(json.dumps(stored), encoding='utf-8')
    later = NOW + TTL + timedelta(seconds=1)
    assert renew('ngspice', checks=checks, state=state, now=later, homes=lambda _t: home).present
