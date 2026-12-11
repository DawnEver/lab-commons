"""A placement refusal names what the declaration says and teaches its door (NAMES-MATCH-BEHAVIOR, EVERY-WALL-TEACHES).

The free/billed split is read ONLY from ``billed``: two accounts declared ``billed = false`` are one free tier,
whatever the account or its QOS is called, and a refusal never calls them billed or charged. An ``Unplaceable``
reaching the CLI is one ``REFUSED:`` line with its door and a non-zero exit, never a traceback.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from lab_commons.hpc import __main__ as cli
from lab_commons.hpc import cluster
from lab_commons.hpc.plan import Unplaceable


def test_an_unplaceable_plan_is_one_refused_line_with_its_door(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def full(_argv: list[str] | None) -> int:
        msg = 'uon-free@ada: no headroom for 96 CPU'
        raise Unplaceable(msg)

    monkeypatch.setattr(cli, '_dispatch', full)
    assert cli.main(['plan', '-c', 'j.toml']) == cli.UNPLACEABLE_EXIT != 0
    err = capsys.readouterr().err
    assert err.startswith('REFUSED: uon-free@ada: no headroom for 96 CPU')
    for door in ('[policy] grants', '[cost] cpus', 'again'):
        assert door in err


def test_planted_control_another_value_error_is_not_dressed_as_no_room(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_argv: list[str] | None) -> int:
        msg = 'nothing to plan'
        raise ValueError(msg)

    monkeypatch.setattr(cli, '_dispatch', broken)
    with pytest.raises(ValueError, match='nothing to plan'):
        cli.main(['plan', '-c', 'j.toml'])


def test_a_cluster_command_never_inherits_the_callers_stdin(monkeypatch: pytest.MonkeyPatch) -> None:
    """A background shell's stdin is a terminal it may not read: ssh gets an empty stdin, never the caller's."""
    seen: dict[str, object] = {}

    def run(*_a: object, **kw: object) -> SimpleNamespace:
        seen.update(kw)
        return SimpleNamespace(returncode=0, stdout=b'', stderr=b'')

    monkeypatch.setattr(cluster._door, 'run', run)
    cluster.local_runner('true')
    assert seen['input'] == b''


def test_every_cli_line_is_flushed_so_a_background_wait_shows_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(cli, 'emit', lambda _t, **kw: calls.append(kw))
    cli._out('pending')
    assert calls == [{'flush': True}]
