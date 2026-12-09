"""An install under the family tool root that no host file records is NAMED, never reported silently absent.

On one workstation OpenFOAM v2606 (inside msys64 under ``~/.motronics/tools``) and ngspice 47 were both invisible
to every probe, and an agent nearly reinstalled OpenFOAM. The scan walks the tool root for installs each tool's own
``within`` reader verifies and names the host-file row to add; a render older than hosts-config main is STALE.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from typing import Final

import pytest

from lab_commons import home
from lab_commons.compute.toolchecks import plain_binary
from lab_commons.tools import vendor
from lab_commons.tools.__main__ import main
from lab_commons.tools.catalogue import CATALOGUE, load

TOOLS: Final = load(CATALOGUE.read_text(encoding='utf-8'))
OPENFOAM_HOME: Final = ('msys64', 'home', 'u', 'OpenFOAM', 'OpenFOAM-v2606')


def _exe(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'MZ fake')
    return path


def _openfoam(root: Path) -> Path:
    """OpenFOAM inside msys64 under *root*, laid out as its build leaves it; its install home."""
    install = root.joinpath(*OPENFOAM_HOME)
    _exe(install / 'platforms' / 'linux64MinGWDPInt32Opt' / 'bin' / 'blockMesh.exe')
    _exe(install / 'src' / 'OpenFOAM' / 'lnInclude' / 'deep' / 'deeper' / 'x.H')
    return install


def _ngspice(root: Path) -> Path:
    """The official ngspice Windows archive under *root*, unpacked as ``Spice64/bin``; its install home."""
    install = root / 'ngspice' / 'ngspice-47'
    _exe(install / 'Spice64' / 'bin' / f'{plain_binary("ngspice", sys.platform)}.exe')
    return install


def _rendered(tmp_path: Path, homes: str = '', *, sha: str | None = None) -> dict[str, object]:
    source = tmp_path / 'hosts-config'
    (source / 'hosts').mkdir(parents=True, exist_ok=True)
    (source / 'hosts' / 'T.toml').write_text(f'[dev]\nos = "windows"\n{homes}', encoding='utf-8')
    own: dict[str, str] = {'host': 'T', 'source': source.as_posix()}
    return {'devhost': own | ({'source_sha': sha} if sha else {})}


def test_a_verified_unrecorded_install_under_the_root_is_named_with_its_host_file_row(tmp_path: Path) -> None:
    root = tmp_path / 'tools'
    foam, spice = _openfoam(root), _ngspice(root)
    found = vendor.unrecorded(TOOLS.values(), root=root, machine=_rendered(tmp_path))
    assert found == {'ngspice': spice, 'openfoam': foam}
    row = vendor.unrecorded_row(TOOLS['openfoam'], foam, machine=_rendered(tmp_path))
    assert f'[dev.vendors.openfoam] home = "{foam.as_posix()}"' in row
    assert 'hosts/T.toml' in row
    assert 'hosts-config' in row


def test_a_recorded_install_and_one_its_probe_refuses_are_not_named(tmp_path: Path) -> None:
    """PLANTED CONTROL: the recorded home and a bare blockMesh outside any platforms/*/bin are not installs to add."""
    root = tmp_path / 'tools'
    foam = _openfoam(root)
    _exe(root / 'stray' / 'blockMesh.exe')
    recorded = _rendered(tmp_path, f'[dev.vendors.openfoam]\nhome = "{foam.as_posix()}"\n')
    assert vendor.unrecorded(TOOLS.values(), root=root, machine=recorded) == {}
    assert vendor.unrecorded(TOOLS.values(), root=tmp_path / 'absent', machine=recorded) == {}


def test_tools_list_and_check_never_say_none_silently_over_a_verified_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    foam = _openfoam(home.tools())
    machine = tmp_path / 'motronics.toml'
    source = _rendered(tmp_path)['devhost']['source']  # type: ignore[index]
    machine.write_text(f'[devhost]\nhost = "T"\nsource = "{source}"\n', encoding='utf-8')
    monkeypatch.setenv('LAB_COMMONS_CONFIG', str(machine))
    assert main(['list']) == 0
    said = capsys.readouterr().out
    line = next(one for one in said.splitlines() if one.startswith('openfoam '))
    assert 'UNRECORDED' in line
    assert f'[dev.vendors.openfoam] home = "{foam.as_posix()}"' in line
    main(['check', 'openfoam', '--repo', str(tmp_path)])
    assert f'[dev.vendors.openfoam] home = "{foam.as_posix()}"' in capsys.readouterr().out


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        [shutil.which('git') or 'git', *args], cwd=cwd, check=True, capture_output=True, text=True, timeout=60
    )
    return done.stdout.strip()


def test_a_render_older_than_hosts_config_main_is_stale_naming_the_re_render(tmp_path: Path) -> None:
    source = tmp_path / 'hosts-config'
    machine = _rendered(tmp_path)
    _git(source, 'init', '-q', '-b', 'main')
    ident = ('-c', 'user.name=t', '-c', 'user.email=t@example')
    _git(source, 'add', '.')
    _git(source, *ident, 'commit', '-q', '-m', 'one')
    old = _git(source, 'rev-parse', 'HEAD')
    _git(source, *ident, 'commit', '-q', '--allow-empty', '-m', 'two')
    new = _git(source, 'rev-parse', 'HEAD')
    _git(source, 'update-ref', 'refs/remotes/origin/main', new)
    machine['devhost']['source_sha'] = old  # type: ignore[index]
    said = vendor.stale_render(machine)
    assert said is not None
    assert said.startswith(f'STALE: rendered from {old[:12]}, main is {new[:12]} -- re-render: ')
    assert f'--host T --from {source.resolve().as_posix()} --write' in said
    machine['devhost']['source_sha'] = new  # type: ignore[index]
    assert vendor.stale_render(machine) is None, 'PLANTED CONTROL: a render of main is fresh'
    assert vendor.stale_render(_rendered(tmp_path / 'no-git', sha=old)) is None, 'fail-open: no clone, no claim'
