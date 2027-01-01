"""A login a person opened once with a second factor, ridden by every later command of the machine.

A host that asks a code at each login (key + TOTP) cannot be reached by a program's own ``ssh``. ``python -m
dev_lab.dev.sshhold open <user@host> --hours H`` authenticates once and leaves a holder process that serves the
connection on 127.0.0.1; it records ``{dest, port, token, expires, ...}`` under ``<machine home>/state/sshhold``. This
is the client: :func:`held` says whether a host has one, :func:`run_held` runs one command on it.

THE COMMAND ENDS BEFORE THE LOGIN DOES. The holder closes a connection whose command outlives its timeout, since a
half-read stream cannot be trusted; so each command carries its own ``timeout`` on the far side, a minute shorter. On
2026-12-31 a silent copy of 2.7 GB took a day's login with it.
"""

from __future__ import annotations

import base64
import json
import re
import secrets
import shlex
import socket
import subprocess
from pathlib import Path
from typing import Any, Final

from lab_commons.home import part

__all__ = ['HeldLoginEnded', 'held', 'run_held']

_CONNECT_S: Final = 5.0
#: How much longer the holder waits than the command may run.
_GRACE_S: Final = 60.0
#: ``timeout``'s own exit status when it ended the command.
_TIMED_OUT: Final = 124


class HeldLoginEnded(OSError):
    """The holder is gone or gave no answer; the message names the door that opens another."""


def held(dest: str) -> dict[str, Any] | None:
    """The recorded session of *dest* (``user@host``), or ``None``."""
    record: Path = part('state') / 'sshhold' / f'{re.sub(r"[^A-Za-z0-9._-]", "_", dest)}.json'
    try:
        return json.loads(record.read_text(encoding='utf-8'))
    except OSError, ValueError:
        return None


def _framed(command: str, stdin: str | None, timeout: float, cut: str) -> str:
    """*command* in a login shell, bounded, its stderr printed after *cut* and only when it fails."""
    fed = ''
    data = ''
    if stdin:
        fed = f"base64 -d <<'{cut}' | "
        data = '\n' + base64.encodebytes(stdin.encode('utf-8')).decode('ascii') + cut
    return (
        f'E=$(mktemp)\n{fed}timeout -k 5 {timeout:.0f} bash -lc {shlex.quote(command)} 2>"$E"{data}\n'
        f's=$?; [ $s -eq 0 ] || {{ echo; echo {cut}; cat "$E"; }}; rm -f "$E"; exit $s'
    )


def run_held(dest: str, command: str, stdin: str | None, timeout: float) -> tuple[int, str, str]:
    """``(exit status, stdout, stderr)`` of *command* on *dest*'s held login; stderr is empty after a success.

    Raises:
        HeldLoginEnded: no holder answers for *dest*.
        subprocess.TimeoutExpired: the command was ended after *timeout*; the login stays.

    """
    session = held(dest)
    door = f'open another: python -m dev_lab.dev.sshhold open {dest} --hours H'
    if session is None:
        msg = f'no held login for {dest}; {door}'
        raise HeldLoginEnded(msg)
    cut = f'__HELD_{secrets.token_hex(8)}'
    asked = {
        'verb': 'run',
        'command': _framed(command, stdin, timeout, cut),
        'timeout_s': timeout + _GRACE_S,
        'token': session['token'],
    }
    try:
        with socket.create_connection(('127.0.0.1', session['port']), timeout=_CONNECT_S) as conn:
            conn.settimeout(None)  # one connection serves one command at a time: another caller's may come first
            conn.sendall(json.dumps(asked).encode('utf-8') + b'\n')
            with conn.makefile('rb') as lines:
                reply = json.loads(lines.readline() or b'{"error": "the holder closed without a reply"}')
    except OSError as gone:
        msg = f'the held login of {dest} is gone ({gone}); {door}'
        raise HeldLoginEnded(msg) from gone
    if reply.get('timed_out'):  # the holder gave this command up and goes on serving the others
        raise subprocess.TimeoutExpired(command, timeout)
    if 'error' in reply:
        msg = f'the held login of {dest}: {reply["error"]}; {door}'
        raise HeldLoginEnded(msg)
    out, _, err = str(reply['output']).partition(f'\n{cut}\n')
    if (status := int(reply['status'])) == _TIMED_OUT:
        raise subprocess.TimeoutExpired(command, timeout)
    return status, out, err
