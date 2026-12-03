"""A job file's ``[policy] grants`` restricts its placement to named grants, refusing a name it cannot honor."""

from __future__ import annotations

from pathlib import Path

import pytest

from lab_commons.hpc.config import load_config
from lab_commons.hpc.grants import Grant, Machine
from lab_commons.hpc.restrict import restricted


def _grant(user: str, account: str = 'acct') -> Grant:
    return Grant(user=user, hosts=('login',), slurm_account=account, cluster_name='ada', role='research')


_MACHINE = Machine(session=None, grants=(_grant('alice'), _grant('bob')), refused=(_grant('carol'),))
_TWO_ACCOUNTS = Machine(session=None, grants=(_grant('erin', 'costed'), _grant('erin', 'free')), refused=())


def test_no_named_grants_keeps_the_whole_pool() -> None:
    """PLANTED CONTROL: an undeclared [policy] grants changes nothing."""
    assert restricted(_MACHINE, ()) is _MACHINE


def test_a_job_is_placed_only_on_its_named_grants() -> None:
    assert [one.user for one in restricted(_MACHINE, ('bob',)).grants] == ['bob']
    assert [one.user for one in restricted(_MACHINE, ('ada-alice',)).grants] == ['alice']


def test_a_user_with_two_accounts_names_one_of_them() -> None:
    """A bare user keeps both of its accounts; ``user/account`` keeps exactly one."""
    assert [one.slurm_account for one in restricted(_TWO_ACCOUNTS, ('erin',)).grants] == ['costed', 'free']
    assert [one.slurm_account for one in restricted(_TWO_ACCOUNTS, ('erin/free',)).grants] == ['free']
    assert [one.slurm_account for one in restricted(_TWO_ACCOUNTS, ('ada-erin/costed',)).grants] == ['costed']


def test_an_account_the_user_does_not_hold_is_refused_with_the_reachable_accounts() -> None:
    with pytest.raises(ValueError, match=r"\['erin/gpu'\] name no declared grant.*erin/costed', 'erin/free'"):
        restricted(_TWO_ACCOUNTS, ('erin/gpu',))


def test_a_name_no_grant_declares_is_refused_by_name() -> None:
    with pytest.raises(ValueError, match=r"\['dave'\] name no declared grant"):
        restricted(_MACHINE, ('dave',))


def test_a_grant_this_machine_does_not_reach_is_refused_by_name() -> None:
    with pytest.raises(ValueError, match=r"\['carol'\] are not reached here"):
        restricted(_MACHINE, ('carol',))


def test_the_job_file_declares_grants_under_policy(tmp_path: Path) -> None:
    job = tmp_path / 'job.toml'
    job.write_text('[policy]\ngrants = ["ada-alice"]\n', encoding='utf-8')
    assert load_config(job).policy.grants == ('ada-alice',)
