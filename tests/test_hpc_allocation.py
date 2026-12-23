"""A session's share of the pool is DERIVED from Slurm, or ONE expiring forge record overrides it (ruling 2026-10-17).

Nothing about an allocation lives in a machine file: the pool is the accounts' measured ceilings, the
sessions are whoever holds tagged tasks in ``squeue`` now, and the override is one record every submitter
reads. These tests feed the probe's ``@@@ shared`` section the way ``squeue -r -o "%C|%m|%D|%k|%j"`` prints it.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta

import pytest
from test_hpc_grants import GRANT, _snap

from lab_commons.hpc import __main__ as cli
from lab_commons.hpc import allocation
from lab_commons.hpc.allocation import (
    UNTAGGED,
    Allocation,
    active,
    fair,
    parse,
    parse_shares,
    render,
    session_for,
    session_room,
)
from lab_commons.hpc.config import Cost, Policy
from lab_commons.hpc.grants import Grant, Machine, Session
from lab_commons.hpc.plan import allocate
from lab_commons.hpc.slurm import FORGE_SESSION, Snapshot, parse_usage, stream_of

NOW = datetime(2026, 10, 17, 12, tzinfo=UTC)
OTHER = Grant(user='you', hosts=('login.example',), slurm_account='acct-free')


# -- max-min fairness, work-conserving ------------------------------------------------------------------------


def test_max_min_gives_an_unbounded_asker_what_the_others_leave() -> None:
    assert fair(96, {'a': math.inf, 'b': 16}) == {'a': 80, 'b': 16}, 'b needs less than half: a takes the rest'
    assert fair(96, {'a': math.inf, 'b': 80}) == {'a': 48, 'b': 48}, 'both want more than half: equal halves'
    assert fair(96, {'a': math.inf}) == {'a': 96}, 'alone, the whole pool'
    # Planted control: three askers, one small.
    assert fair(90, {'a': math.inf, 'b': math.inf, 'c': 10}) == {'a': 40, 'b': 40, 'c': 10}


def test_the_active_streams_are_the_tags_slurm_holds_and_untagged_is_one_more() -> None:
    held = active([_snap('8 lc:session=a\n4 (null)\n'), _snap('8 lc:session=a\n2 lc:session=b\n')])
    assert set(held) == {'a', 'b', UNTAGGED}
    assert held['a'].cpus == 16
    assert held[UNTAGGED].cpus == 4


# -- the derived default -------------------------------------------------------------------------------------


def test_an_idle_session_lends_its_share_and_a_busy_one_is_held_to_half() -> None:
    """The fixture's quota is 96 CPU per account; two accounts are a 192-CPU pool."""
    me = Session(name='me')
    alone = session_room(me, [_snap(), _snap()], Cost(cpus=8))
    assert alone == 192 // 8, 'nobody else active: the whole pool'
    busy = [_snap('96 lc:session=them\n'), _snap('96 lc:session=them\n')]
    assert session_room(me, busy, Cost(cpus=8)) == 96 // 8, 'max-min: half the pool for each active stream'
    # Planted control: an idle session named nowhere in squeue takes nothing from me.
    small = [_snap('8 lc:session=them\n'), _snap()]
    assert session_room(me, small, Cost(cpus=8)) == (192 - 8) // 8


def test_untagged_jobs_are_a_stream_that_takes_a_fair_share() -> None:
    me = Session(name='me')
    held = [_snap('96 (null)\n'), _snap('96 (null)\n')]
    assert session_room(me, held, Cost(cpus=8)) == 96 // 8


def test_past_its_share_a_session_waits_never_refused() -> None:
    """The derived share never binds tighter than the pool's headroom; an override can, and then the job waits."""
    me = Session(name='me', cpus=16, mem_gb=1000)
    pool = [(GRANT, _snap('16 lc:session=me\n')), (OTHER, _snap())]
    _, plan = allocate(10, Cost(cpus=8, seconds=60), pool, session=me, policy=Policy())
    assert plan.room == 0
    assert plan.throttle == 1
    # Planted control: derived, the same holding leaves the rest of the pool.
    _, plan = allocate(10, Cost(cpus=8, seconds=60), pool, session=Session('me'), policy=Policy())
    assert plan.room == 12


# -- the override record ---------------------------------------------------------------------------------------


def test_the_record_round_trips_and_names_its_expiry() -> None:
    record = Allocation(NOW, {'a': Session('a', cpus=64, mem_gb=240), 'b': Session('b', cpus=32, mem_gb=120, tasks=2)})
    assert parse(render(record)) == record
    assert parse_shares(['a=64/240', 'b=32/120']) == {
        'a': Session('a', cpus=64, mem_gb=240),
        'b': Session('b', cpus=32, mem_gb=120),
    }
    with pytest.raises(ValueError, match='name=cpus/mem_gb'):
        parse_shares(['a=64'])


def test_an_unexpired_record_decides_and_an_expired_one_is_the_derived_default() -> None:
    record = render(Allocation(NOW + timedelta(hours=1), {'a': Session('a', cpus=64, mem_gb=240)}))
    assert session_for('a', record, now=NOW) == Session('a', cpus=64, mem_gb=240)
    assert session_for('b', record, now=NOW) == Session('b', fixed=(('a', 64, 240),)), 'unnamed: the remainder'
    # Planted control: past the expiry, or with no record, the share is derived.
    assert session_for('a', record, now=NOW + timedelta(hours=2)) == Session('a')
    assert session_for('a', None, now=NOW) == Session('a')
    assert session_for(None, record, now=NOW) is None


def test_an_override_caps_the_room_as_a_record_says() -> None:
    capped = Session('a', cpus=16, mem_gb=1000)
    assert session_room(capped, [_snap(), _snap()], Cost(cpus=8)) == 2
    assert session_room(Session('b', cpus=0, mem_gb=0), [_snap()], Cost(cpus=8)) == 0


# -- the reader: every submitter applies the one record ---------------------------------------------------------

RECORD_A = render(Allocation(datetime(2099, 1, 1, tzinfo=UTC), {'a': Session('a', cpus=8, mem_gb=16)}))


def test_resolve_applies_the_record_to_a_derived_session_and_a_forge_failure_leaves_it_derived() -> None:
    derived_machine = Machine(session=Session('a'), grants=(GRANT,))
    assert allocation.resolve(derived_machine, RECORD_A.encode).session == Session('a', cpus=8, mem_gb=16)

    def down() -> bytes:
        raise OSError

    # Planted control: the forge down, or no record, the share is derived -- never a guessed override.
    assert allocation.resolve(derived_machine, down).session == Session('a')
    assert allocation.resolve(derived_machine, lambda: None).session == Session('a')
    assert allocation.resolve(Machine(session=None, grants=(GRANT,)), RECORD_A.encode).session is None


def test_the_record_is_read_through_the_installed_reader_and_none_installed_is_derived(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """lab-commons declares the port (:data:`allocation.READER`); the forge that stores the record plugs it."""

    class _Point:
        name = 'forge'

        def load(self) -> object:
            return RECORD_A.encode

    monkeypatch.setattr(allocation, 'entry_points', lambda group: [_Point()] if group == allocation.READER else [])
    assert allocation.recorded() == RECORD_A.encode()
    # Planted control: no reader installed, no record.
    monkeypatch.setattr(allocation, 'entry_points', lambda **_k: [])
    assert allocation.recorded() is None


@pytest.mark.parametrize(
    'argv',
    [
        ['plan', '-c', 'job.toml'],
        ['submit', '-c', 'job.toml'],
        ['retry', '-c', 'job.toml'],
        ['run', 'submit', '--sha', 'a' * 40, '--repo-url', 'https://x/r.git', '--scope', 'full'],
    ],
)
def test_a_plain_hpc_submitter_applies_the_recorded_share(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> None:
    """A human's ``python -m lab_commons.hpc submit`` reads the record too, not only the forge (ruling 2026-10-23)."""
    seen: list[Machine] = []
    monkeypatch.setattr(cli, 'load_grants', lambda: Machine(session=Session('a'), grants=(GRANT,)))
    monkeypatch.setattr(allocation, 'recorded', RECORD_A.encode)
    monkeypatch.setattr(cli, '_job_configs', lambda _p, _a: [cli.Config()])
    monkeypatch.setattr(cli, '_jobs', lambda _verb, _config, machine, *_a, **_k: seen.append(machine) or 0)
    monkeypatch.setattr(cli, '_run_submit', lambda _args, machine, _config: seen.append(machine) or 0)
    assert cli.main(argv) == 0
    assert [m.session for m in seen] == [Session('a', cpus=8, mem_gb=16)]


def test_a_reading_verb_never_reads_the_record(monkeypatch: pytest.MonkeyPatch) -> None:
    """Planted control: ``status`` and ``gather`` plan nothing, so they reach no forge."""
    monkeypatch.setattr(cli, 'load_grants', lambda: Machine(session=Session('a'), grants=(GRANT,)))
    monkeypatch.setattr(allocation, 'recorded', lambda: pytest.fail('status read the record'))
    monkeypatch.setattr(cli, '_job_configs', lambda _p, _a: [cli.Config()])
    monkeypatch.setattr(cli, '_status', lambda *_a, **_k: 0)
    assert cli.main(['status', '-c', 'job.toml']) == 0


def test_an_unnamed_session_shares_the_remainder_and_a_named_sessions_slack_lends_out() -> None:
    """Pool 192 CPU. The record fixes a=128; b is unnamed, c (unnamed) holds 16."""
    b = Session('b', fixed=(('a', 128, 10_000),))
    # a holds its full 128: the remainder is 64, max-min with c's 16 leaves b 48.
    full = [_snap('96 lc:session=a\n'), _snap('32 lc:session=a\n16 lc:session=c\n')]
    assert session_room(b, full, Cost(cpus=8)) == 48 // 8
    # a holds only 32 of its 128: its slack lends out, b gets 192 - 32 - 16.
    slack = [_snap('32 lc:session=a\n'), _snap('16 lc:session=c\n')]
    assert session_room(b, slack, Cost(cpus=8)) == (192 - 32 - 16) // 8
    # Planted control: the named session itself is held to its fixed share, never the remainder.
    assert session_room(Session('a', cpus=128, mem_gb=10_000), slack, Cost(cpus=8)) == (128 - 32) // 8
    # A record naming more than the pool floors the remainder at 0: the unnamed session waits.
    over = Session('b', fixed=(('a', 500, 10_000),))
    assert session_room(over, [_snap('96 lc:session=a\n'), _snap('96 lc:session=a\n')], Cost(cpus=8)) == 0


def test_a_tasks_stream_is_its_tag_else_forge_for_a_run_name_else_untagged() -> None:
    """ONE classifier (:func:`stream_of`) feeds both the untagged alarm and the allocation's streams.

    PLANTED CONTROL: a pre-fix forge array (untagged, named ``run-<sha12>``) is the ``forge`` stream in the
    allocation, while a foreign untagged job stays untagged and a tag always wins over the name.
    """
    assert stream_of('lc:session=campaign', 'run-89f11a39d6fe') == 'campaign'
    assert stream_of('(null)', 'run-89f11a39d6fe') == FORGE_SESSION
    assert stream_of('(null)', 'run-4ad64054bba3-base') == FORGE_SESSION
    assert stream_of('(null)', 'wdg-design') == ''
    assert stream_of('(null)', 'run-notasha12xyz') == ''
    usage = parse_usage('8|1G|1|(null)|run-89f11a39d6fe\n4|1G|1|(null)|wdg-design\n2|1G|1|lc:session=a|x\n')
    snapshot = Snapshot(nodes=(), partitions={}, quota=_snap('').quota, usage=usage)
    held = active([snapshot])
    assert held[FORGE_SESSION].cpus == 8, 'the pre-fix forge array is the forge stream'
    assert held[UNTAGGED].cpus == 4
    assert held['a'].cpus == 2


def test_the_record_assigns_research_accounts_to_tasks_many_to_many_until_it_expires() -> None:
    """User ruling 2026-12-20: one account serves several tasks, and one task uses several accounts."""
    now = datetime(2026, 12, 3, 12, tzinfo=UTC)
    accounts = allocation.parse_assigns(['rsa1=toolchain', 'rsa1=migration', 'rsa2=toolchain'])
    assert accounts == {'rsa1': frozenset({'toolchain', 'migration'}), 'rsa2': frozenset({'toolchain'})}
    record = allocation.render(allocation.Allocation(now + timedelta(hours=1), {}, accounts=accounts))
    assert allocation.parse(record).accounts == accounts
    assert allocation.assignment(record, 'rsa1', now=now) == (frozenset({'toolchain', 'migration'}), '')
    assert allocation.assignment(record, 'rsa3', now=now) == (frozenset(), 'unassigned')
    assert allocation.assignment(record, 'rsa1', now=now + timedelta(hours=2)) == (frozenset(), 'expired')
    assert allocation.assignment(None, 'rsa1', now=now) == (frozenset(), 'unassigned')
    assert 'accounts' not in allocation.render(allocation.Allocation(now, {})), 'PLANTED CONTROL: none, none written'
    with pytest.raises(ValueError, match='account>=<task'):
        allocation.parse_assigns(['rsa1'])


def test_a_record_without_expiry_holds_until_cleared() -> None:
    """User ruling 2026-12-20: allocating a task sets no upper time limit; an expiry stays an option."""
    borrow = frozenset({allocation.VERIFY_BORROWS_RESEARCH})
    open_ended = Allocation(None, {'a': Session('a', cpus=8, mem_gb=16)}, borrow, {'rsa1': frozenset({'toolchain'})})
    record = render(open_ended)
    assert 'expires' not in record
    assert parse(record) == open_ended
    far = NOW + timedelta(days=3650)
    assert session_for('a', record, now=far) == Session('a', cpus=8, mem_gb=16)
    assert allocation.borrowing(record, now=far) == frozenset({allocation.VERIFY_BORROWS_RESEARCH})
    assert allocation.assignment(record, 'rsa1', now=far) == (frozenset({'toolchain'}), '')


def test_a_malformed_accounts_map_borrows_nothing_and_never_stops_serving(capsys: pytest.CaptureFixture[str]) -> None:
    """A stale ``'task@sha'`` value once stalled every cluster run: the accounts only grant research borrowing.

    Unreadable, they degrade to no research borrow; sessions, borrow directions and the session share still hold,
    and the cause is reported once, naming the file and the allocate door.
    """
    stale = (
        '{"sessions": {"a": {"cpus": 8, "mem_gb": 16}}, "borrow": ["verify->research"],'
        ' "accounts": {"rsa1": "toolchain@abc123"}}'
    )
    held = parse(stale)
    assert held.accounts == {}
    assert held.sessions == {'a': Session('a', cpus=8, mem_gb=16)}
    assert allocation.borrowing(stale, now=NOW) == frozenset({allocation.VERIFY_BORROWS_RESEARCH})
    tasks, why = allocation.assignment(stale, 'rsa1', now=NOW)
    assert tasks == frozenset()
    assert allocation.RECORD in why
    assert 'allocate' in why
    machine = Machine(session=Session('a'), grants=(GRANT,))
    assert allocation.resolve(machine, stale.encode).session == Session('a', cpus=8, mem_gb=16)
    allocation.resolve(machine, stale.encode)
    err = capsys.readouterr().err
    assert err.count(allocation.RECORD) == 1, 'reported once, naming the file'
    assert 'allocate' in err, 'the report names the door'
    # PLANTED CONTROL: a well-formed record still assigns its account.
    good = '{"sessions": {}, "accounts": {"rsa1": ["toolchain"]}}'
    assert allocation.assignment(good, 'rsa1', now=NOW) == (frozenset({'toolchain'}), '')
    assert parse(good).fault == ''


def test_the_writer_refuses_an_account_value_that_is_not_a_set_of_tasks() -> None:
    """``render`` is the one writer: a bare ``'task@sha'`` string never reaches the record again."""
    with pytest.raises(TypeError, match='not a set of task names'):
        render(Allocation(None, {}, accounts={'rsa1': 'toolchain@abc123'}))  # type: ignore[dict-item]
    # PLANTED CONTROL: a set of tasks is written as a list.
    assert '"toolchain"' in render(Allocation(None, {}, accounts={'rsa1': frozenset({'toolchain'})}))


def test_claims_narrow_the_named_accounts_and_lapse_alone() -> None:
    """The narrowing ends by itself; the assignment in the same record holds on (user ruling 2026-12-23)."""
    now = datetime(2026, 12, 23, 9, tzinfo=UTC)
    until = now + timedelta(hours=9)
    claims = allocation.parse_claims(['integrate/main', 'v2=pr/a/integration', 'v2=pr/b/integration'])
    held = allocation.Allocation(None, {}, frozenset(), {'r1': frozenset({'a'})}, claims, until)
    record = allocation.render(held)
    assert allocation.parse(record) == held
    assert allocation.claiming(record, 'v1', 'repo-a', now=now) == ('*', frozenset({'integrate/main'}), until)
    both = frozenset({'pr/a/integration', 'pr/b/integration'})
    assert allocation.claiming(record, 'v2', 'repo-a', now=now) == ('v2', both, until)
    assert allocation.claiming(record, 'v1', 'repo-a', now=until) is None, 'at its end every branch is claimed again'
    assert allocation.assignment(record, 'r1', now=until) == (frozenset({'a'}), '')
    assert allocation.claiming(None, 'v1', 'repo-a', now=now) is None
    assert allocation.claiming(allocation.render(allocation.Allocation(None, {})), 'v1', 'repo-a', now=now) is None


def test_the_most_specific_claims_key_wins_alone() -> None:
    """``ACCOUNT/REPO``, then ``ACCOUNT``, then ``*/REPO``, then ``*``: dropping the winner uncovers the next."""
    now = datetime(2026, 12, 23, 9, tzinfo=UTC)
    until = now + timedelta(hours=9)
    words = ['acct1/repo-a=pr/x/integration', 'acct1=pr/y/integration', '/repo-a=pr/z/integration', 'integrate/main']
    order = ['acct1/repo-a', 'acct1', '*/repo-a', '*']
    assert list(allocation.parse_claims(words)) == order
    for at, key in enumerate(order):
        refs = allocation.parse_claims(words[at:])
        record = allocation.render(allocation.Allocation(None, {}, claims=refs, claims_until=until))
        assert allocation.claiming(record, 'acct1', 'repo-a', now=now) == (key, refs[key], until)
    record = allocation.render(
        allocation.Allocation(None, {}, claims=allocation.parse_claims(words[:1] + words[2:3]), claims_until=until)
    )
    assert allocation.claiming(record, 'acct1', 'repo-b', now=now) is None, 'PLANTED CONTROL: another repo is free'
    assert allocation.parse_claims(['*/repo-a=main']) == allocation.parse_claims(['/repo-a=main'])


def test_none_is_stored_as_the_word_and_claims_no_branch() -> None:
    """An empty list stops an installed kit's reader; the word reads there as a branch that never matches."""
    now = datetime(2026, 12, 23, 9, tzinfo=UTC)
    until = now + timedelta(hours=9)
    claims = allocation.parse_claims(['acct1/repo-a=none', 'integrate/main'])
    record = allocation.render(allocation.Allocation(None, {}, claims=claims, claims_until=until))
    assert json.loads(record)['claims']['refs'] == {'acct1/repo-a': ['none'], '*': ['integrate/main']}
    assert allocation.claiming(record, 'acct1', 'repo-a', now=now) == ('acct1/repo-a', frozenset(), until)
    assert allocation.claiming(record, 'acct1', 'repo-b', now=now) == ('*', frozenset({'integrate/main'}), until)


def test_none_beside_a_branch_of_the_same_key_is_refused_by_name() -> None:
    for words in (['acct1=none', 'acct1=main'], ['main', 'none']):
        with pytest.raises(ValueError, match=r"'(acct1|\*)'.*none.*main"):
            allocation.parse_claims(words)
    with pytest.raises(ValueError, match=r"'acct1'.*none.*main"):
        allocation.parse('{"claims": {"until": "2026-12-23T09:00Z", "refs": {"acct1": ["none", "main"]}}}')
    # PLANTED CONTROL: none for one key and a branch for another stand side by side.
    assert allocation.parse_claims(['acct1=none', 'main']) == {'acct1': {'none'}, '*': {'main'}}


def test_a_narrowing_without_an_end_or_a_branch_is_refused() -> None:
    with pytest.raises(ValueError, match='lapses by itself'):
        allocation.render(allocation.Allocation(None, {}, claims={'*': frozenset({'main'})}))
    zoneless = '{"claims": {"until": "2026-12-23T09:00", "refs": {"*": ["a"]}}}'
    for bad in ('{"claims": {"refs": {"*": ["main"]}}}', zoneless,
                '{"claims": {"until": "2026-12-23T09:00Z", "refs": {"*": []}}}'):  # fmt: skip
        with pytest.raises(ValueError, match='claims'):
            allocation.parse(bad)
    for bad in ('v1=', '=main', '', 'v1/=main', '/=main', '/repo-a=', 'C:/Git/repo-a=main'):
        with pytest.raises(ValueError, match='write each claim'):
            allocation.parse_claims([bad])
