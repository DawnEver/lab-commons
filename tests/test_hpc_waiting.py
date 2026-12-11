"""Why a queued shard waits (:mod:`lab_commons.hpc.waiting`): parsed from Slurm's own text, rendered by name."""

from __future__ import annotations

from lab_commons.hpc.waiting import parse_waiting, pending_reasons, waiting_command, waiting_lines

TEXT = (
    '@@@ reasons\n7_0|Priority\n7_[3-5%2]|JobArrayTaskLimit\n8_1|AssocGrpCpuLimit\n'
    '@@@ assoc\nacct|costed|cpu=600||||\n'
    '@@@ qos\ncosted||||1000\nunused|cpu=1|||\n'
    '@@@ jobs\nme|RUNNING|16|costed\nme|PENDING|32|costed\n'
    '@@@ me\nme\n'
)


def test_each_pending_shard_keeps_its_reason_an_unsplit_range_included() -> None:
    waiting = parse_waiting(TEXT)
    capped = dict.fromkeys((3, 4, 5), 'JobArrayTaskLimit')
    assert waiting.reasons == {'7': {0: 'Priority', **capped}, '8': {1: 'AssocGrpCpuLimit'}}
    assert pending_reasons(['7'], waiting) == {'Priority': 1, 'JobArrayTaskLimit': 3}
    assert pending_reasons(['7', '8'], waiting)['AssocGrpCpuLimit'] == 1
    assert pending_reasons(['9'], waiting) == {}, 'PLANTED CONTROL: an id with no pending shard names none'


def test_only_the_limits_in_use_are_named_and_yours_stand_apart_from_nobody() -> None:
    lines = waiting_lines('g', parse_waiting(TEXT))
    assert lines == ['g: limits: assoc acct: GrpTRES=cpu=600; qos costed: MaxSubmitPU=1000',
                     'g: account now: you run 16 CPU, pend 32 CPU']  # fmt: skip


def test_the_question_reads_every_user_of_a_named_account_and_only_yours_without_one() -> None:
    assert '-A acct -t PENDING,RUNNING' in waiting_command(['7'], 'acct')
    assert 'account=acct' in waiting_command(['7'], 'acct')
    bare = waiting_command(['7', '8'], '')
    assert '--me -t PENDING,RUNNING' in bare
    assert '-j 7,8' in bare
