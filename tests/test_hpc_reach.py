"""How this machine reaches a cluster is checked before any ssh to its login host (lab_commons.hpc.reach)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from lab_commons.hpc import cluster, reach
from lab_commons.hpc.reach import ReachRefused, require
from lab_commons.hpc.sshgate import Gate

HOST = 'alice@login1.ada.example'
CLUSTERS = {'clusters': {'ada': {'hosts': ['login1.ada.example', 'login2.ada.example']}}}
DIRECT = ('WS1', 'WS2', 'WS5')


def _hpc(by: str | None) -> dict[str, Any]:
    rows = {} if by is None else {'cluster_reach': {'ada': {'reach': by, 'direct': list(DIRECT)}}}
    return {**CLUSTERS, **rows}


def test_a_direct_machine_reaches_the_cluster() -> None:
    assert require(HOST, _hpc('direct')) == reach.Reach('ada', 'direct', DIRECT)


def test_an_undeclared_reach_is_refused_naming_the_declaration() -> None:
    with pytest.raises(ReachRefused, match=r'declares no reach.*\[dev\] hpc_reach.*no ssh was attempted'):
        require(HOST, _hpc(None))


def test_a_host_no_cluster_lists_is_never_checked() -> None:
    assert require('bob@elsewhere.example', _hpc(None)) is None


def test_a_reach_outside_the_set_is_refused() -> None:
    with pytest.raises(ValueError, match="reach = 'campus' is not one of"):
        require(HOST, _hpc('campus'))


@pytest.mark.parametrize('by', ['direct', 'vpn'])
def test_a_silent_host_names_the_vpn_only_over_a_vpn(by: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reach, 'section', lambda _name: _hpc(by))

    def silent(argv: list[str], _stdin: str | None, _timeout: float) -> str:
        msg = f'ssh could not reach {argv[-2]}: timed out'
        raise cluster.Unreachable(msg)

    monkeypatch.setattr(cluster, '_completed', silent)
    monkeypatch.setattr(reach, 'port_answers', lambda _host: False)
    with pytest.raises(cluster.Unreachable) as caught:
        cluster.ssh_runner(HOST, gate=Gate(HOST, root=tmp_path))('true', None)
    said = str(caught.value)
    vpn = 'this machine reaches ada only over VPN: connect the VPN, or run on a direct host (WS1, WS2, WS5)'
    assert (vpn in said) is (by == 'vpn')  # the planted control: a direct machine is never told about a VPN


def test_a_vpn_timeout_names_the_vpn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reach, 'section', lambda _name: _hpc('vpn'))

    def hangs(argv: list[str], _stdin: str | None, timeout: float) -> str:
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(cluster, '_completed', hangs)
    monkeypatch.setattr(reach, 'port_answers', lambda _host: False)
    with pytest.raises(cluster.Unreachable, match='only over VPN'):
        cluster.ssh_runner(HOST, gate=Gate(HOST, root=tmp_path))('true', None)


@pytest.mark.parametrize('by', ['direct', 'vpn'])
@pytest.mark.parametrize('ssh_said', ['timeout', 'Connection timed out during banner exchange'])
def test_a_port_that_answers_without_a_login_names_a_hung_node_not_the_vpn(
    by: str, ssh_said: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TCP 22 answers but no login completes: the node (or its home filesystem) hangs; the VPN is not the cause."""
    monkeypatch.setattr(reach, 'section', lambda _name: _hpc(by))

    def stuck(argv: list[str], _stdin: str | None, timeout: float) -> str:
        if ssh_said == 'timeout':
            raise subprocess.TimeoutExpired(argv, timeout)
        msg = f'ssh could not reach {argv[-2]}: {ssh_said}'
        raise cluster.Unreachable(msg)

    probed: list[str] = []
    monkeypatch.setattr(cluster, '_completed', stuck)
    monkeypatch.setattr(reach, 'port_answers', lambda host: probed.append(host) or True)
    with pytest.raises(cluster.Unreachable) as caught:
        cluster.ssh_runner(HOST, gate=Gate(HOST, root=tmp_path))('true', None)
    said = str(caught.value)
    assert probed == [HOST]
    assert 'accepts TCP on port 22 but did not complete an ssh login' in said
    assert 'retry later' in said
    assert 'status page' in said
    assert 'VPN' not in said


def test_a_refused_login_is_never_probed_nor_called_hung(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The control: an ssh failure that is not a timeout (a refused key) keeps its own words."""
    monkeypatch.setattr(reach, 'section', lambda _name: _hpc('direct'))

    def denied(argv: list[str], _stdin: str | None, _timeout: float) -> str:
        msg = f'ssh could not reach {argv[-2]}: Permission denied (publickey)'
        raise cluster.Unreachable(msg)

    monkeypatch.setattr(cluster, '_completed', denied)
    monkeypatch.setattr(reach, 'port_answers', lambda _host: pytest.fail('probed'))
    with pytest.raises(cluster.Unreachable, match=r'Permission denied \(publickey\)$'):
        cluster.ssh_runner(HOST, gate=Gate(HOST, root=tmp_path))('true', None)


def test_an_undeclared_reach_runs_no_ssh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reach, 'section', lambda _name: _hpc(None))
    ran: list[list[str]] = []
    monkeypatch.setattr(cluster, '_completed', lambda argv, _s, _t: ran.append(argv) or '')
    with pytest.raises(ReachRefused):
        cluster.ssh_runner(HOST)
    assert ran == []


def test_a_direct_timeout_is_a_named_outage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reach, 'section', lambda _name: _hpc('direct'))

    def hangs(argv: list[str], _stdin: str | None, timeout: float) -> str:
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(cluster, '_completed', hangs)
    monkeypatch.setattr(reach, 'port_answers', lambda _host: False)
    with pytest.raises(cluster.Unreachable) as caught:
        cluster.ssh_runner(HOST, 300.0, gate=Gate(HOST, root=tmp_path))('mmlsquota --block-size auto', None)
    said = str(caught.value)
    assert HOST in said
    assert 'mmlsquota' in said  # the probe
    assert '300 s' in said  # the bound
    assert 'retry later' in said
    assert 'another declared login' in said
    assert 'VPN' not in said


def test_every_login_timing_out_is_one_named_outage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reach, 'section', lambda _name: _hpc('direct'))

    def hangs(argv: list[str], _stdin: str | None, timeout: float) -> str:
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(cluster, '_completed', hangs)
    monkeypatch.setattr(reach, 'port_answers', lambda _host: False)
    hosts = ['alice@login1.ada.example', 'alice@login2.ada.example']
    run = cluster.failover_runner([(h, cluster.ssh_runner(h, gate=Gate(h, root=tmp_path))) for h in hosts])
    with pytest.raises(cluster.Unreachable, match=r'no login host answered.*login1.*login2.*retry later'):
        run('squeue', None)


@pytest.mark.parametrize('answers', [True, False])
def test_unreachable_decides_by_the_port_not_the_declared_vpn(
    *, answers: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A vpn machine whose login port answers is told of a hung node, never to connect a VPN that is fine."""
    probed: list[str] = []
    monkeypatch.setattr(reach, 'port_answers', lambda host: probed.append(host) or answers)
    said = reach.unreachable(reach.Reach('ada', 'vpn', ('WS1',)), 'login timed out', HOST)
    assert probed == [HOST]
    assert ('accepts TCP on port 22 but did not complete an ssh login' in said) is answers
    assert ('connect the VPN' in said) is not answers


def test_a_known_port_state_is_not_probed_again(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reach, 'port_answers', lambda _host: pytest.fail('probed'))
    vpn = reach.Reach('ada', 'vpn', ('WS1',))
    assert 'hung' in reach.unreachable(vpn, 'x', HOST, answers=True)
    assert 'connect the VPN' in reach.unreachable(vpn, 'x', HOST, answers=False)
    assert reach.unreachable(reach.Reach('ada', 'direct'), 'x', HOST, answers=False) == 'x'
