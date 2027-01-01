"""``lab_commons.hpc.heldlogin``: a command rides the login a person opened, and never outlives it."""

from __future__ import annotations

import json
import socket
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest

from lab_commons.hpc import cluster, heldlogin

DEST = 'me@login.test'


def _holder(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, reply: dict[str, Any]) -> list[dict[str, Any]]:
    """A holder of :data:`DEST` that answers each request with *reply*; ``CUT`` in an output is the request's own."""
    asked: list[dict[str, Any]] = []
    server = socket.create_server(('127.0.0.1', 0))

    def serve() -> None:
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            with conn, conn.makefile('rb') as lines:
                asked.append(json.loads(lines.readline()))
                cut = asked[-1]['command'].rpartition('echo __HELD_')[2].partition(';')[0]
                said = json.dumps(reply).replace('CUT', f'__HELD_{cut}')
                conn.sendall(said.encode() + b'\n')

    threading.Thread(target=serve, daemon=True).start()
    monkeypatch.setattr(heldlogin, 'part', lambda _name: tmp_path)
    (tmp_path / 'sshhold').mkdir()
    record = {'dest': DEST, 'port': server.getsockname()[1], 'token': 'planted'}
    (tmp_path / 'sshhold' / 'me_login.test.json').write_text(json.dumps(record), encoding='utf-8')
    return asked


def test_a_host_with_a_held_login_is_asked_on_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """2026-12-31: a submission to a key + TOTP cluster ran its own ssh, which only a code answers."""
    asked = _holder(monkeypatch, tmp_path, {'output': '17\n', 'status': 0})
    monkeypatch.setattr(cluster, 'require', lambda _host: None)
    monkeypatch.setattr(cluster, '_completed', lambda *_a: pytest.fail('ssh was started'))
    assert cluster.ssh_runner(DEST, 90)('sbatch --parsable j', 'a\nb\n') == '17\n'
    (request,) = asked
    assert (request['verb'], request['token']) == ('run', 'planted')
    assert request['timeout_s'] > 90, 'the holder closed the login before the command ended'
    assert 'timeout -k 5 90 bash -lc' in request['command']
    assert 'YQpiCg==' in request['command'], 'the stdin did not travel byte for byte'


def test_what_a_failed_command_said_is_its_stderr(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _holder(monkeypatch, tmp_path, {'output': 'half\nCUT\nsbatch: error: no', 'status': 1})
    assert heldlogin.run_held(DEST, 'x', None, 5) == (1, 'half', 'sbatch: error: no')


def test_a_command_ended_by_its_own_bound_leaves_the_login(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _holder(monkeypatch, tmp_path, {'output': '', 'status': 124})
    with pytest.raises(subprocess.TimeoutExpired):
        heldlogin.run_held(DEST, 'x', None, 5)
    assert heldlogin.held(DEST) is not None


def test_a_command_the_holder_gave_up_is_a_timeout_and_never_a_lost_login(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """PLANTED CONTROL: any other error of the holder says the login ended and names the door."""
    _holder(monkeypatch, tmp_path, {'error': 'no reply within 65 s', 'timed_out': True})
    with pytest.raises(subprocess.TimeoutExpired):
        heldlogin.run_held(DEST, 'x', None, 5)
    (tmp_path / 'other').mkdir()
    _holder(monkeypatch, tmp_path / 'other', {'error': 'the ssh connection ended', 'fatal': True})
    with pytest.raises(heldlogin.HeldLoginEnded, match='sshhold open'):
        heldlogin.run_held(DEST, 'x', None, 5)


def test_a_host_without_one_names_the_door(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(heldlogin, 'part', lambda _name: tmp_path)
    assert heldlogin.held(DEST) is None
    with pytest.raises(heldlogin.HeldLoginEnded, match=r'sshhold open me@login\.test'):
        heldlogin.run_held(DEST, 'x', None, 5)
