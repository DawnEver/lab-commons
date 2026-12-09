"""``python -m lab_commons.hpc clean``: the one narrow door that deletes named directories under a root."""

from __future__ import annotations

import subprocess
from typing import Final

import pytest

from lab_commons.hpc import clean
from lab_commons.hpc.grants import Grant, Machine

ROOT: Final = '/home/u/tree/output'


@pytest.mark.parametrize('name', ['e69-shard72', 'a', 'x.y_z-1', '9'])
def test_a_plain_component_is_a_name(name: str) -> None:
    assert clean.valid_name(name)


@pytest.mark.parametrize('name', ['', '.', '..', 'a/b', '*', 'a b', '/abs', '-rf', '.hidden', 'a\\b', 'a?'])
def test_anything_else_is_refused(name: str) -> None:
    assert not clean.valid_name(name)


def test_containment_is_the_resolved_parent_equal_to_the_resolved_root() -> None:
    assert clean.contained(ROOT, f'{ROOT}/e69')
    assert not clean.contained(ROOT, f'{ROOT}/e69/deeper')
    assert not clean.contained(ROOT, '/elsewhere/e69')
    assert not clean.contained(ROOT, ROOT)


def test_a_running_workdir_under_a_target_is_named() -> None:
    squeue = f'{ROOT}/e69/run\n/home/u/other\n{ROOT}/e690\n\n'
    assert clean.running_under(squeue, [f'{ROOT}/e69', f'{ROOT}/e70']) == {f'{ROOT}/e69': [f'{ROOT}/e69/run']}
    assert clean.running_under(f'{ROOT}/e70\n', [f'{ROOT}/e70']) == {f'{ROOT}/e70': [f'{ROOT}/e70']}


class FakeCluster:
    """A runner over a fake remote tree: realpath is identity, ``rm`` removes all but foreign-owned paths."""

    def __init__(self, tree: dict[str, str], squeue: str = '', *, root_exists: bool = True) -> None:
        """*tree* maps each remote path to its owner (``me`` is this account)."""
        self.tree = dict(tree)  # path -> owner
        self.squeue = squeue
        self.root_exists = root_exists
        self.commands: list[str] = []
        self.detached: list[str] = []

    def __call__(self, command: str, stdin: str | None = None) -> str:
        self.commands.append(command)
        kind, _, arg = command.partition(clean.MARK)
        path = arg.strip().strip("'")
        if command.startswith('squeue'):
            return self.squeue
        if clean.PROBE in kind:
            exists = path in self.tree
            root = ROOT if self.root_exists else ''
            return f'{root}\t{path}\t{int(exists)}\t{"1.0G" if exists else ""}\n'
        if clean.DETACH in kind:
            self.detached.append(path)
            self.tree = {p: o for p, o in self.tree.items() if not p.startswith(path)}
            return f'detached 4242 {path}.trash\ngone\n'
        if clean.DELETE in kind:
            self.tree = {p: o for p, o in self.tree.items() if not (p.startswith(path) and o == 'me')}
            left = {p: o for p, o in self.tree.items() if p == path or p.startswith(path + '/')}
            if not left:
                return 'gone\n'
            foreign = [f'{o}\t{p}' for p, o in sorted(left.items()) if o != 'me']
            return ''.join(f'{line}\n' for line in [*foreign, 'present'])
        raise AssertionError(command)


def _machine() -> Machine:
    return Machine(session=None, grants=(Grant(user='u', hosts=('login',), slurm_account='acct'),))


def _clean(argv: list[str], cluster: FakeCluster) -> int:
    return clean.main(argv, machine=_machine(), reach=lambda _grant, _timeout: cluster)


def test_a_named_directory_is_deleted_and_verified_gone(capsys: pytest.CaptureFixture[str]) -> None:
    cluster = FakeCluster({f'{ROOT}/e69': 'me', f'{ROOT}/e69/f': 'me'})
    assert _clean(['--root', ROOT, '--wait', 'e69'], cluster) == 0
    assert not cluster.tree
    assert f'gone: {ROOT}/e69' in capsys.readouterr().out


def test_dry_run_deletes_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    cluster = FakeCluster({f'{ROOT}/e69': 'me'})
    assert _clean(['--root', ROOT, '--dry-run', 'e69'], cluster) == 0
    assert cluster.tree
    assert not any(clean.DELETE in c for c in cluster.commands)
    assert f'would delete {ROOT}/e69 (1.0G)' in capsys.readouterr().out


def test_an_absent_name_is_reported_and_not_a_failure(capsys: pytest.CaptureFixture[str]) -> None:
    assert _clean(['--root', ROOT, 'nope'], FakeCluster({})) == 0
    assert f'absent: {ROOT}/nope' in capsys.readouterr().out


def test_a_running_job_refuses_the_whole_invocation(capsys: pytest.CaptureFixture[str]) -> None:
    cluster = FakeCluster({f'{ROOT}/a': 'me', f'{ROOT}/b': 'me'}, squeue=f'{ROOT}/b/run\n')
    assert _clean(['--root', ROOT, 'a', 'b'], cluster) == 2
    assert len(cluster.tree) == 2
    assert f'{ROOT}/b/run' in capsys.readouterr().err


def test_a_foreign_owned_residual_is_reported_with_its_owner_and_exits_one(capsys: pytest.CaptureFixture[str]) -> None:
    record = f'{ROOT}/e69/.lab-hpc/rec'
    cluster = FakeCluster({f'{ROOT}/e69': 'me', f'{ROOT}/e69/.lab-hpc': 'me', record: 'other'})
    assert _clean(['--root', ROOT, '--wait', 'e69'], cluster) == 1
    err = capsys.readouterr().err
    assert f'NOT REMOVED: {ROOT}/e69' in err
    assert f'other\t{record}' in err


@pytest.mark.parametrize(
    'argv',
    [
        ['e69'],
        ['--root', 'relative/out', 'e69'],
        ['--root', '/a/../b', 'e69'],
        ['--root', ROOT],
        ['--root', ROOT, '../etc'],
        ['--root', ROOT, 'ok', 'a/b'],
    ],
)
def test_usage_and_validation_exit_two_before_reaching_the_cluster(argv: list[str]) -> None:
    cluster = FakeCluster({f'{ROOT}/ok': 'me'})
    assert _clean(argv, cluster) == 2
    assert not cluster.commands


def test_a_missing_root_is_refused() -> None:
    cluster = FakeCluster({f'{ROOT}/e69': 'me'}, root_exists=False)
    assert _clean(['--root', ROOT, 'e69'], cluster) == 2
    assert cluster.tree


def test_a_target_resolving_outside_the_root_is_refused() -> None:
    class Escaping(FakeCluster):
        def __call__(self, command: str, stdin: str | None = None) -> str:
            out = super().__call__(command, stdin)
            return out.replace(f'\t{ROOT}/link\t', '\t/etc\t') if clean.PROBE in command else out

    cluster = Escaping({f'{ROOT}/link': 'me'})
    assert _clean(['--root', ROOT, 'link'], cluster) == 2
    assert cluster.tree


def test_several_grants_need_one_named() -> None:
    two = Machine(
        session=None,
        grants=(
            Grant(user='u', hosts=('login',), slurm_account='a'),
            Grant(user='v', hosts=('login',), slurm_account='b'),
        ),
    )
    cluster = FakeCluster({f'{ROOT}/e69': 'me'})
    assert clean.main(['--root', ROOT, 'e69'], machine=two, reach=lambda _g, _t: cluster) == 2
    assert clean.main(['--root', ROOT, '--grant', 'v', 'e69'], machine=two, reach=lambda _g, _t: cluster) == 0


def test_at_reaches_the_host_directly_and_reads_no_machine_file(monkeypatch: pytest.MonkeyPatch) -> None:
    """A workstation with no ``[hpc]`` table can still clean: ``--at user@host`` names the target."""

    def no_table() -> Machine:
        msg = 'the machine file was read'
        raise AssertionError(msg)

    monkeypatch.setattr(clean, 'load_grants', no_table)
    cluster = FakeCluster({f'{ROOT}/e69': 'me'})
    targets: list[str] = []
    rc = clean.main(['--root', ROOT, '--at', 'me@login', 'e69'], at=lambda t, _s: targets.append(t) or cluster)
    assert rc == 0
    assert targets == ['me@login']
    assert not cluster.tree


def test_the_timeout_is_a_flag_with_an_hour_by_default() -> None:
    """A GPFS delete of 14 GB outran a fixed 300 s ceiling (2026-11-11): the ceiling is the caller's."""
    cluster = FakeCluster({f'{ROOT}/e69': 'me'})
    seen: list[float] = []
    reach = lambda _g, timeout: seen.append(timeout) or cluster  # noqa: E731
    assert clean.main(['--root', ROOT, '--wait', 'e69'], machine=_machine(), reach=reach) == 0
    cluster.tree = {f'{ROOT}/e69': 'me'}
    assert clean.main(['--root', ROOT, '--wait', '--timeout', '7200', 'e69'], machine=_machine(), reach=reach) == 0
    assert seen == [clean.TIMEOUT_S, 7200]
    assert clean.TIMEOUT_S == 3600


def test_a_delete_that_outruns_the_timeout_says_rerun_not_a_traceback(capsys: pytest.CaptureFixture[str]) -> None:
    cluster = FakeCluster({f'{ROOT}/e69': 'me'})

    def slow(command: str, stdin: str | None = None) -> str:
        if clean.DELETE in command:
            raise subprocess.TimeoutExpired(['ssh'], 60)
        return cluster(command, stdin)

    rc = clean.main(['--root', ROOT, '--wait', '--timeout', '60', 'e69'], machine=_machine(), reach=lambda _g, _t: slow)
    err = capsys.readouterr().err
    assert rc == 1
    assert 'idempotent' in err
    assert 're-run' in err
    assert '--timeout' in err
    assert 'Traceback' not in err


def test_a_success_says_what_it_deleted_and_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    """REPRODUCED 2026-11-25: a clean of 18 directories deleted every one and still gave no account of it."""
    names = [f'e{n}' for n in range(18)]
    cluster = FakeCluster({f'{ROOT}/{name}': 'me' for name in names})
    assert _clean(['--root', ROOT, '--wait', *names], cluster) == 0
    assert not cluster.tree
    out = capsys.readouterr().out
    assert f'clean: deleted 18 of 18 under {ROOT}' in out
    assert all(name in out.splitlines()[-1] for name in names), 'the summary names every deleted directory'


def test_a_remote_command_failing_after_its_delete_is_verified_not_raised(capsys: pytest.CaptureFixture[str]) -> None:
    """REPRODUCED: the delete ran, then its remote command exited 1 (the tree vanished under ``stat``).

    The old door raised out of main -- exit 1, no account of what was deleted. The target's existence, re-read
    through the probe, is the verdict.
    """
    cluster = FakeCluster({f'{ROOT}/a': 'me', f'{ROOT}/b': 'me'})

    def flaky(command: str, stdin: str | None = None) -> str:
        out = cluster(command, stdin)
        if clean.DELETE in command:
            msg = f"ssh exited 1: stat: cannot statx '{ROOT}/a': No such file or directory"
            raise RuntimeError(msg)
        return out

    assert clean.main(['--root', ROOT, '--wait', 'a', 'b'], machine=_machine(), reach=lambda _g, _t: flaky) == 0
    out = capsys.readouterr().out
    assert f'clean: deleted 2 of 2 under {ROOT}' in out
    assert 'verified absent' in out, 'the failed command is still named'


def test_a_target_still_there_with_no_foreign_owner_says_why(capsys: pytest.CaptureFixture[str]) -> None:
    """PLANTED CONTROL: a target still there after the delete is a failure, and the failure states its cause."""
    cluster = FakeCluster({f'{ROOT}/a': 'me', f'{ROOT}/b': 'me'})

    def stuck(command: str, stdin: str | None = None) -> str:
        if clean.DELETE in command and command.endswith(f'{clean.MARK}{ROOT}/a'):
            return 'present\n'  # every file this account's, yet the tree is still there
        return cluster(command, stdin)

    assert clean.main(['--root', ROOT, '--wait', 'a', 'b'], machine=_machine(), reach=lambda _g, _t: stuck) == 1
    err = capsys.readouterr().err
    assert f'NOT REMOVED: {ROOT}/a' in err
    assert 'still exists' in err
    assert f'clean: deleted 1 of 2 under {ROOT}; NOT removed: a' in err


def test_a_failing_remote_command_with_the_target_still_there_names_the_cause(
    capsys: pytest.CaptureFixture[str],
) -> None:
    cluster = FakeCluster({f'{ROOT}/a': 'me'})

    def refused(command: str, stdin: str | None = None) -> str:
        if clean.DELETE in command:
            msg = 'ssh exited 1: bash: rm: Permission denied'
            raise RuntimeError(msg)
        return cluster(command, stdin)

    assert clean.main(['--root', ROOT, '--wait', 'a'], machine=_machine(), reach=lambda _g, _t: refused) == 1
    err = capsys.readouterr().err
    assert 'Permission denied' in err
    assert 'Traceback' not in err
    assert cluster.tree, 'nothing was deleted'


def test_a_clean_detaches_by_default_and_returns_at_once_naming_what_it_removes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#1734: a GPFS delete outran a 50 min wall holding the ssh gate; by default clean renames, then deletes aside."""
    cluster = FakeCluster({f'{ROOT}/e69': 'me', f'{ROOT}/e70': 'me'})
    assert _clean(['--root', ROOT, 'e69', 'e70'], cluster) == 0
    out = capsys.readouterr().out
    assert cluster.detached == [f'{ROOT}/e69', f'{ROOT}/e70']
    assert not any(clean.DELETE in c for c in cluster.commands), 'no synchronous rm holds the gate'
    assert f'delete {ROOT}/e69 (1.0G)' in out  # what it removes, before it does
    assert f'gone: {ROOT}/e69 (detached: pid 4242 deletes {ROOT}/e69.trash' in out
    assert 'clean: deleted 2 of 2' in out


def test_the_detached_delete_renames_within_the_root_then_backgrounds_rm() -> None:
    assert 'mv -T -- "$T"' in clean.DETACH
    assert 'nohup rm -rf' in clean.DETACH
    assert '>/dev/null 2>&1 </dev/null &' in clean.DETACH


def test_wait_deletes_synchronously_holding_no_background_rm() -> None:
    cluster = FakeCluster({f'{ROOT}/e69': 'me'})
    assert _clean(['--root', ROOT, '--wait', 'e69'], cluster) == 0
    assert not cluster.detached
    assert any(clean.DELETE in c for c in cluster.commands)


def test_detach_is_no_flag_since_it_is_the_default() -> None:
    assert _clean(['--root', ROOT, '--detach', 'e69'], FakeCluster({f'{ROOT}/e69': 'me'})) == 2


def test_a_synchronous_timeout_names_the_detached_default(capsys: pytest.CaptureFixture[str]) -> None:
    cluster = FakeCluster({f'{ROOT}/e69': 'me'})

    def slow(command: str, stdin: str | None = None) -> str:
        if clean.DELETE in command:
            raise subprocess.TimeoutExpired(['ssh'], 60)
        return cluster(command, stdin)

    clean.main(['--root', ROOT, '--wait', '--timeout', '60', 'e69'], machine=_machine(), reach=lambda _g, _t: slow)
    err = capsys.readouterr().err
    assert 'without --wait' in err
    assert '--detach' not in err
