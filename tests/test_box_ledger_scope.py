"""The box never decides silently on a ledger that is not the machine's.

Measured 2026-12-01 by a consumer: an application told its user to set ``MOTRONICS_HOME`` to the checkout so its data
could be found. That variable relocates the WHOLE machine home, so a new ledger appeared inside the checkout and a
run started beside it was admitted against an empty ledger instead of the machine's, with nothing saying so.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from lab_commons.box import ledger
from lab_commons.box._store import BOX_ENV, box_path, scope
from lab_commons.box.demand import Refused
from lab_commons.hostenv import HOME_ENV

_ASK = ({'cpu': 1, 'mem_gb': 0.1}, 60)


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    """A git work tree, as the ledger sees one: a directory holding ``.git``."""
    root = tmp_path / 'checkout'
    (root / '.git').mkdir(parents=True)
    return root


def test_a_home_relocated_into_a_checkout_is_refused_naming_the_variable_and_the_scope(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(BOX_ENV)
    monkeypatch.setenv(HOME_ENV, str(checkout))
    with pytest.raises(Refused) as caught:
        box_path()
    said = str(caught.value)
    assert f'${HOME_ENV}={checkout}' in said
    assert f'inside the git checkout {checkout}' in said
    assert "holding none of this machine's claims" in said
    assert str(Path.home() / '.motronics' / 'state' / 'box.sqlite') in said
    assert f'${BOX_ENV}' in said
    assert not (checkout / 'state').exists(), 'the refusal made no ledger in the checkout'


def test_an_admission_under_that_variable_is_refused_before_any_ledger_exists(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The measured path: the run beside the redirected application is REFUSED, never admitted on an empty ledger."""
    monkeypatch.delenv(BOX_ENV)
    monkeypatch.setenv(HOME_ENV, str(checkout / 'deep' / 'inside'))
    with pytest.raises(Refused, match='inside the git checkout'), ledger.hold(*_ASK, 'verify', queue_s=0, key='k'):
        pass
    assert not list(checkout.rglob('box.sqlite'))


def test_the_default_home_is_unaffected(monkeypatch: pytest.MonkeyPatch) -> None:
    """PLANTED CONTROL: nothing relocated -- the machine's own ledger, judged by nothing and named by nothing.

    The default is never judged, whatever lies above it (a home directory kept in git is somebody's own choice).
    """
    monkeypatch.delenv(BOX_ENV)
    monkeypatch.delenv(HOME_ENV)
    assert box_path() == Path.home() / '.motronics' / 'state' / 'box.sqlite'
    assert scope() == ''


def test_a_home_relocated_outside_every_checkout_is_admitted_and_its_ledger_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A test's own home, or a copy an operator points a run at: still allowed, and VISIBLE on the admission."""
    home = tmp_path / 'a-home-of-its-own'
    monkeypatch.delenv(BOX_ENV)
    monkeypatch.setenv(HOME_ENV, str(home))
    with ledger.hold(*_ASK, 'relocated', queue_s=0, key='k') as claim:
        assert claim.id
    said = capsys.readouterr().err
    assert 'box: relocated is decided on a relocated ledger' in said
    assert str(home / 'state' / 'box.sqlite') in said
    assert f'placed by ${HOME_ENV}' in said


def test_a_ledger_named_on_purpose_is_not_judged_and_its_refusals_name_it(
    checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``$LAB_COMMONS_BOX`` is the caller's explicit choice of ledger: allowed anywhere, named in what the box says."""
    named = checkout / 'box.sqlite'
    monkeypatch.setenv(BOX_ENV, str(named))
    assert box_path() == named
    assert f'[ledger {named}, placed by ${BOX_ENV}' in scope()
    with pytest.raises(Refused) as caught, ledger.hold({'cpu': 10**6, 'mem_gb': 0.1}, 60, 'huge', queue_s=0, key='k'):
        pass
    assert f'[ledger {named}, placed by ${BOX_ENV}' in str(caught.value)
