"""An over-quota account's refusal names its cause and its door, never a raw ``exited 1`` (#1734)."""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace

import pytest

from lab_commons.hpc import __main__ as cli
from lab_commons.hpc import cluster


def _ran(code: int, err: bytes) -> Callable[..., SimpleNamespace]:
    return lambda *_a, **_k: SimpleNamespace(returncode=code, stdout=b'', stderr=err)


def test_a_disk_quota_exceeded_names_the_quota_and_its_doors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cluster._door, 'run', _ran(1, b'cat: write error: Disk quota exceeded'))
    with pytest.raises(cluster.QuotaExceeded) as caught:
        cluster.local_runner('cat > x')
    said = str(caught.value)
    assert 'over its filesystem quota' in said
    assert 'Disk quota exceeded' in said
    assert 'python -m lab_commons.hpc home' in said
    assert 'python -m lab_commons.hpc clean' in said
    assert isinstance(caught.value, RuntimeError), 'every RuntimeError handler still sees it'


def test_planted_control_another_failure_is_not_called_a_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cluster._door, 'run', _ran(1, b'No such file or directory'))
    with pytest.raises(RuntimeError) as caught:
        cluster.local_runner('cat x')
    assert not isinstance(caught.value, cluster.QuotaExceeded)


def test_the_cli_refuses_an_over_quota_account_in_one_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def full(_argv: list[str]) -> int:
        msg = 'the account is over its filesystem quota'
        raise cluster.QuotaExceeded(msg)

    monkeypatch.setattr(cli.clean, 'main', full)
    assert cli.main(['clean', '--root', '/x', 'a']) == cli.QUOTA_EXIT
    assert capsys.readouterr().err.strip() == 'hpc refused: the account is over its filesystem quota'
