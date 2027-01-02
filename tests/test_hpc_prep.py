"""The PREP JOB (:mod:`lab_commons.hpc.prep`): nothing of a run is built or collected on the login node.

User ruling 2026-11-27: fetch, env build, native build, needs probe and collection run as their own Slurm job; the
test array follows on a later advance. These tests read what the LOGIN runner was sent.
"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from test_hpc_run import MACHINE, POLICY, SHA, FakeRunCluster, _gather

from lab_commons.hpc import artifact
from lab_commons.hpc import prep as prep_module
from lab_commons.hpc import run as run_module
from lab_commons.hpc.builds import Builds, PrepAsk, read_builds
from lab_commons.hpc.declared import InvalidDeclaration
from lab_commons.hpc.grants import Machine
from lab_commons.hpc.needsets import BASE, Vocabulary
from lab_commons.hpc.plan import Plan
from lab_commons.hpc.prep import (
    PrepUnsatisfiable,
    env_ready,
    prep_dir,
    prep_needed,
    prep_script,
    read_prep,
    submit_env_prep,
    submit_line,
)
from lab_commons.hpc.run import NoRoom, load_state, submit_run
from lab_commons.hpc.shell import RunSpec, build_script, cache_lock, collect_command
from lab_commons.hpc.sshgate import locked
from lab_commons.hpc.tree import NotSubmitted

#: What only a build or a collection runs; the login node must never be sent one.
_BUILDING = (
    'lab_ci_entry_item.py ',
    'uv venv',
    'uv sync',
    'uv cache',
    'python -m pytest',
    'lab_ci_collect.py --cache',
    'cargo',
    'worktree add',
)
_FETCHING = ('git -C', 'git init', 'index-pack')


def _spec(prep: PrepAsk | None = None) -> RunSpec:
    builds = Builds(
        install='uv sync --frozen', env_key='k1', native_key='n1', native_build='cargo build', prep=prep or PrepAsk()
    )
    return RunSpec(sha=SHA, repo_url='https://g/r.git', builds=builds, vocabulary=Vocabulary(('win',)))


def _login_text(fake: FakeRunCluster) -> list[str]:
    """Every command the login runner ran; a shipped file's TEXT (stdin) is data, not a command."""
    return [command for command, _ in fake.calls]


def test_submit_sends_the_login_node_only_writes_and_one_sbatch() -> None:
    fake = FakeRunCluster()
    state = submit_run(_spec(), MACHINE, lambda _g: fake, policy=POLICY, stamp='t0')
    sent = _login_text(fake)
    assert not [c for c in sent if any(word in c for word in (*_BUILDING, *_FETCHING))], 'no build, fetch or collect'
    (submit,) = [c for c in sent if 'sbatch ' in c]
    assert f'cd {prep_dir(SHA, BASE)} ' in submit
    assert state['prep_job']['job_id'] == '4242'
    assert state['rounds'] == [], 'no test array before the collection exists'
    assert not fake.manifests


def test_the_probe_and_the_sbatch_share_one_admission_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The ezztz tick of 2026-12-01 detached twenty submits on one headroom: a probe waits for the last sbatch."""
    lock = tmp_path / 'admission.lock'
    monkeypatch.setattr(run_module, 'admission_lock', lambda: lock)
    fake, seen = FakeRunCluster(), []

    def runner(command: str, stdin: str | None = None) -> str:
        if '@@@ shared' in command or 'sbatch ' in command:
            try:
                with locked(lock, wait=0):
                    seen.append(False)
            except TimeoutError:
                seen.append(True)
        return fake(command, stdin)

    submit_run(_spec(), MACHINE, lambda _g: runner, policy=POLICY, stamp='t0')
    assert seen, 'PLANTED CONTROL: the probe and the sbatch were both observed'
    assert all(seen), 'another submit could probe between this one probe and its sbatch'
    with locked(lock, wait=0):
        pass  # released after


def test_planted_control_the_old_login_flow_is_what_the_detector_refuses() -> None:
    """PLANTED: the scripts the login node used to run are exactly what the assertion above would catch."""
    spec = _spec()
    for script in (build_script(spec), collect_command(spec)):
        assert any(word in script for word in _BUILDING), 'the detector can say no'


def test_the_env_is_one_per_key_on_the_account_built_under_its_cache_lock() -> None:
    """v1 #1 61252: every run of one key REUSES ``envs/<key>``; its one build is held under :func:`cache_lock`."""
    spec = _spec()
    script = build_script(spec)
    key = spec.builds.env_key
    assert f'export E="$LAB_ROOT"/envs/{key} ' in script, 'the env lives under the account, keyed -- never in a tree'
    assert cache_lock('"$D"', fd=9) in script, 'one writer per env key'
    assert script.count('.lab-ci-installed') >= 2, 'a stamped env is reused: checked before and under the lock'
    assert cache_lock('C', fd=9) == 'exec 9> C.lock; flock 9', 'PLANTED CONTROL: the lock line the build must carry'


def test_the_prep_script_fetches_builds_and_collects_per_resource_on_the_compute_node() -> None:
    fake = FakeRunCluster()
    submit_run(_spec(), MACHINE, lambda _g: fake, policy=POLICY, stamp='t0')
    script = fake.prep
    assert script.startswith('#!/bin/bash\n#SBATCH --job-name=run-')
    for word in ('@@@ missing', 'cat-file', 'uv venv', 'uv sync --frozen', 'CARGO_TARGET_DIR', 'lab_ci_collect.py'):
        assert word in script
    assert '(win)' in script, 'one collection per declared resource marker'
    order = [script.index(f'"$P/{step}.sh"') for step in ('needs', 'fetch', 'built', 'collected', 'also-0')]
    assert order == sorted(order), 'probe, fetch, build, collect -- in that order'
    assert '< /dev/null' in script, 'no step reads the script it runs from'


def test_the_test_array_is_submitted_by_the_first_gather_after_the_prep_left_slurm() -> None:
    fake = FakeRunCluster()
    submit_run(_spec(), MACHINE, lambda _g: fake, policy=POLICY, stamp='t0')
    fake.queue_prep = 'RUNNING'
    assert _gather(fake) is None
    assert not fake.manifests, 'the prep still runs: no array'
    fake.queue_prep = ''
    assert _gather(fake) is None
    assert len(fake.manifests) == 1, 'round 0 planned from the collection'
    state = json.loads(fake.state)
    assert state['env'] == fake.env
    assert state['handed'] == {'tests/w.py::t': 'win'}, 'the per-resource collection hands its ids on'


def test_a_failed_prep_build_is_not_submitted_and_quotes_its_log() -> None:
    fake = FakeRunCluster(build_fails=True)
    submit_run(_spec(), MACHINE, lambda _g: fake, policy=POLICY, stamp='t0')
    with pytest.raises(RuntimeError, match=r'(?s)build for a{12} failed .*prep job 4242.*could not find `cargo`'):
        _gather(fake)
    assert fake.steps == ['needs', 'fetch', 'built'], 'the job stopped at the build'
    assert not fake.manifests


def test_read_prep_splits_one_read_into_its_steps() -> None:
    said = read_prep(lambda _c, _s: '@@@ prep-file needs\n@@@ prep-file fetch\nx\nhave\n', SHA, BASE)
    assert said == {'needs': '\n', 'fetch': 'x\nhave\n'}


def test_env_ready_and_prep_needed_read_the_keyed_stamps() -> None:
    stamped: set[str] = set()

    def run(command: str, _stdin: str | None) -> str:
        return 'yes\n' if any(f'/{key}/.lab-ci-installed' in command for key in stamped) else ''

    builds = _spec().builds
    assert not env_ready(run, 'k1')
    assert prep_needed(run, builds)
    stamped.add('k1')
    assert env_ready(run, 'k1')
    assert prep_needed(run, builds), 'the native build is not stamped yet'
    stamped.add('n1')
    assert not prep_needed(run, builds)


def _plan() -> Plan:
    return Plan(
        partitions=('shortq',), qos='q', account='acct', cpus=2, mem_mb=4096, gpus=0, minutes=60,
        shards=((0, 1),), throttle=1, free_slots=1, makespan_minutes=60, setup=('module load git',),
    )  # fmt: skip


def test_the_prep_asks_the_allocated_plans_partition_and_account() -> None:
    plan = _plan()
    script = prep_script(_spec(), plan, name='run-x')
    for directive in ('--partition=shortq', '--account=acct', '--qos=q', '--mem=4096M', '--time=60'):
        assert f'#SBATCH {directive}\n' in script
    assert 'module load git\n' in script


def _planted(root: Path, spec: RunSpec, live: str) -> tuple[str, str]:
    """Run the real submit line of *spec* in a shell whose queue holds *live*; the id it said and sbatch's arguments."""
    stubs = root / 'stubs'
    stubs.mkdir(exist_ok=True)
    asked = root / 'sbatch.argv'
    tools = {
        'squeue': f'for a in "$@"; do case " {live} " in *" $a "*) echo "$a" ;; esac; done',
        'sbatch': 'echo "$@" > "$LAB_ROOT/sbatch.argv"; echo "$NEXT;cluster"',
    }
    for name, body in tools.items():
        (stubs / name).write_text(f'#!/bin/sh\n{body}\n', encoding='utf-8', newline='\n')
        (stubs / name).chmod(0o755)
    (root / 'runs' / spec.sha / spec.part / 'prep').mkdir(parents=True, exist_ok=True)
    done = subprocess.run(
        [shutil.which('bash') or 'bash', '-c', f'export LAB_ROOT="$PWD" PATH="$PWD/stubs:$PATH"; {submit_line(spec)}'],
        cwd=root, capture_output=True, text=True, encoding='utf-8', check=True, env={**os.environ, 'NEXT': '902'},
    )  # fmt: skip
    return done.stdout.strip(), asked.read_text(encoding='utf-8').strip()


def test_a_prep_waits_behind_the_live_prep_that_builds_the_same_key(tmp_path: Path) -> None:
    """One key is never built on two nodes at once: a ``flock`` on the shared root does not stop another node.

    Measured 2026-12-22 (one commit's base and cargo preps, two nodes, one cargo target): each compiled everything and
    the first lost an rlib the second was replacing. ``afterany``: a first that failed leaves the second to build.
    PLANTED CONTROLS: a recorded prep no longer queued, and a key already stamped, hold nobody.
    """
    for where in ('envs', 'native'):
        (tmp_path / where).mkdir()
    spec = _spec()
    assert _planted(tmp_path, spec, live='') == ('902', '--parsable prep.sbatch'), 'the first prep of a key waits not'
    assert (tmp_path / 'native' / 'n1.prep').read_text(encoding='utf-8').strip() == '902'
    (tmp_path / 'envs' / 'k1.prep').write_text('901\n', encoding='utf-8')
    assert _planted(tmp_path, spec, live='901')[1] == '--parsable --dependency=afterany:901 prep.sbatch'
    assert _planted(tmp_path, spec, live='902')[1] == '--parsable --dependency=afterany:902 prep.sbatch', 'named once'
    assert _planted(tmp_path, spec, live='7')[1] == '--parsable prep.sbatch', 'an ended prep holds nobody'
    for built in ('envs/k1', 'native/n1'):
        (tmp_path / built).mkdir()
        (tmp_path / built / '.lab-ci-installed').touch()
    assert _planted(tmp_path, spec, live='902')[1] == '--parsable prep.sbatch', 'a built key needs no builder'


def test_two_env_keys_of_one_account_are_never_built_at_once(tmp_path: Path) -> None:
    """Uv compiles a git dependency inside the one cache's checkout, so ANY two env builds must not meet.

    Measured 2026-12-22: ``extern location for pyo3 does not exist`` under ``cache/uv/git-v2/checkouts/.../target``.
    PLANTED CONTROL: a prep whose env is stamped builds none, and waits for no other env's build.
    """
    first = _spec()
    other = dataclasses.replace(
        first, sha='b' * 40, builds=dataclasses.replace(first.builds, env_key='k2', native_key='n2')
    )
    assert _planted(tmp_path, first, live='') == ('902', '--parsable prep.sbatch')
    assert _planted(tmp_path, other, live='902')[1] == '--parsable --dependency=afterany:902 prep.sbatch'
    (tmp_path / 'envs' / 'k2').mkdir()
    (tmp_path / 'envs' / 'k2' / '.lab-ci-installed').touch()
    third = dataclasses.replace(other, builds=dataclasses.replace(other.builds, native_key='n3'))
    assert _planted(tmp_path, third, live='902')[1] == '--parsable prep.sbatch'


def test_an_artifacts_build_waits_for_the_job_that_builds_its_native_and_is_waited_for(tmp_path: Path) -> None:
    """Ada 2027-01-02: two commits' artifacts of one native key compiled one cargo target on two nodes at once.

    PLANTED CONTROL: a job that builds nothing waits for nobody and is recorded nowhere.
    """
    for where in ('envs', 'native', 'jobs/artifact-b'):
        (tmp_path / where).mkdir(parents=True)
    spec = _spec()
    assert _planted(tmp_path, spec, live='')[0] == '902'
    lines: list[str] = []

    def run(command: str, _stdin: str | None) -> str:
        lines.append(command)
        return '903\n'

    def submitted(native_key: str | None) -> str:
        assert prep_module._submitted('true', run, _plan(), 'artifact-b', native_key) == '903'
        done = subprocess.run(
            [shutil.which('bash') or 'bash', '-c', f'export LAB_ROOT="$PWD" PATH="$PWD/stubs:$PATH"; {lines[-1]}'],
            cwd=tmp_path, capture_output=True, text=True, encoding='utf-8', check=True,
            env={**os.environ, 'NEXT': '903'},
        )  # fmt: skip
        assert done.stdout.strip() == '903'
        return (tmp_path / 'sbatch.argv').read_text(encoding='utf-8').strip()

    _planted(tmp_path, spec, live='')
    stub = (tmp_path / 'stubs' / 'squeue').read_text(encoding='utf-8')
    (tmp_path / 'stubs' / 'squeue').write_text(stub.replace('case "  "', 'case " 902 "'), encoding='utf-8')
    for tool, body in (('flock', ':'), ('head', 'read -r one || true; echo "$one"')):
        (tmp_path / 'stubs' / tool).write_text(f'#!/bin/sh\n{body}\n', encoding='utf-8', newline='\n')
        (tmp_path / 'stubs' / tool).chmod(0o755)
    assert submitted(None) == '--parsable job.sbatch'
    assert (tmp_path / 'native' / 'n1.prep').read_text(encoding='utf-8').strip() == '902'
    assert submitted('n1') == '--parsable --dependency=afterany:902 job.sbatch'
    assert (tmp_path / 'native' / 'n1.prep').read_text(encoding='utf-8').strip() == '903'
    assert _planted(tmp_path, spec, live='903')[1] == '--parsable --dependency=afterany:903 prep.sbatch'


def test_a_state_whose_write_is_cut_leaves_the_last_whole_one(tmp_path: Path) -> None:
    """2026-12-31: a full disk cut two states at 8 MiB, and no tick could read either again."""
    lines: list[str] = []
    run_module.save_state(lambda command, _stdin: lines.append(command) or '', {'sha': SHA, 'platform': BASE})
    bash, env = shutil.which('bash') or 'bash', f'export LAB_ROOT="$PWD"; {lines[0]}'
    subprocess.run([bash, '-c', env], cwd=tmp_path, input='whole', text=True, encoding='utf-8', check=True)
    held = tmp_path / 'runs' / SHA / BASE / 'state.json'
    assert held.read_text(encoding='utf-8') == 'whole'
    full = env.replace('cat >', 'head -c 2 >', 1).replace('.new &&', '.new && false &&', 1)
    assert subprocess.run(
        [bash, '-c', full], cwd=tmp_path, input='next', text=True, encoding='utf-8', check=False
    ).returncode
    assert held.read_text(encoding='utf-8') == 'whole'


class _Login:
    """The account's login shell as the cron tick sees it: Slurm's queue and accounting, and the job files."""

    def __init__(
        self,
        *,
        queued: str = '',
        last: str = '',
        state: str = '',
        log: str | None = None,
        kit: str = 'kit1\n',
        pyproject: str = '',
    ) -> None:
        self.queued, self.last, self.state, self.log, self.kit = queued, last, state, log, kit
        self.pyproject = pyproject
        self.probe = FakeRunCluster()
        self.calls: list[tuple[str, str | None]] = []
        self.script = ''

    def __call__(self, command: str, stdin: str | None = None) -> str:  # noqa: C901, PLR0911 -- one answer per verb
        self.calls.append((command, stdin))
        if command.startswith('squeue -h --me -n '):
            return self.queued
        if command.endswith('/job 2>/dev/null || true'):
            return self.last
        if command.endswith('/kit 2>/dev/null || true'):
            return self.kit
        if command.endswith('/pyproject.toml 2>/dev/null || true'):
            return self.pyproject
        if command.endswith('/prep.sbatch 2>/dev/null || true'):
            return self.script
        if command.startswith('sacct '):
            return self.state
        if command.startswith('[ -f ') and 'tail -n' in command:
            return '' if self.log is None else f'{self.log}@@@ log\n'
        if command.endswith('prep.sbatch') and 'cat >' in command:
            self.script = stdin or ''
            return ''
        if 'sbatch --parsable' in command:
            return '777\n'
        if 'cat >' in command:
            return ''
        return self.probe(command, stdin)


def _env_prep(
    login: _Login, key: str = 'k' * 40, *, kit: str = 'kit1', retry: bool = False, machine: Machine = MACHINE
) -> str:
    return submit_env_prep(
        Path('/acct/repos/r'),
        key,
        python='python3',
        root='/acct',
        script='cd /kit && py -m x prep-build r',
        kit=kit,
        retry=retry,
        machine=machine,
        user='me',
        run=login,
    )


def test_env_prep_asks_only_this_logins_own_grants() -> None:
    """A research machine file reaches every research grant; another user's Slurm account is not this login's.

    Ada 2026-12-02: a research login's prep asked ``--account=uon-costed`` (another user's grant), refused by sbatch.
    """
    # the same Slurm account and a higher priority: only the user tells the two apart (its exclude marks it)
    other = dataclasses.replace(MACHINE.grants[0], user='someone-else', priority=9, exclude_nodes=('theirs',))
    login = _Login()
    _env_prep(login, machine=dataclasses.replace(MACHINE, grants=(other, *MACHINE.grants)))
    assert '#SBATCH --account=acct-free' in login.script
    assert 'theirs' not in login.script


def test_env_prep_submits_one_job_keyed_by_its_key() -> None:
    login = _Login()
    assert _env_prep(login) == 'submitted job 777'
    assert '#SBATCH --job-name=envprep-kkkkkkkkkkkk' in login.script
    assert '#SBATCH --ntasks=1' in login.script
    assert '#SBATCH --account=acct-free' in login.script
    assert '#SBATCH --output=/acct/jobs/envprep/kkkkkkkkkkkk/prep.log' in login.script
    assert login.script.rstrip().endswith('cd /kit && py -m x prep-build r')
    assert [c for c, _ in login.calls if 'sbatch ' in c] == [
        'cd /acct/jobs/envprep/kkkkkkkkkkkk && sbatch --parsable prep.sbatch'
    ]


def test_env_prep_sends_the_login_node_no_build_or_fetch() -> None:
    login = _Login()
    _env_prep(login)
    sent = [c for c, _ in login.calls]
    assert not [c for c in sent if any(word in c for word in (*_BUILDING, *_FETCHING))]
    assert not [c for c in sent if 'prep-build' in c], 'the script is shipped as text, never run on the login'


def test_planted_control_a_queued_key_is_never_submitted_twice() -> None:
    login = _Login(queued='555\n')
    assert _env_prep(login) == f'job 555 already queued for {"k" * 40}'
    assert not [c for c, _ in login.calls if 'sbatch' in c]


def test_a_failed_job_is_reported_with_its_log_tail_and_not_resubmitted() -> None:
    login = _Login(last='600\n', state='FAILED\n', log='uv: lock mismatch\nexit 2\n')
    said = _env_prep(login)
    assert said == 'job 600 failed: /acct/jobs/envprep/kkkkkkkkkkkk/prep.log: FAILED: uv: lock mismatch / exit 2'
    assert not [c for c, _ in login.calls if 'sbatch' in c]


_CARGO = 'env -u CARGO PYO3_BUILD_EXTENSION_MODULE="1" "cargo" "rustc" "--profile" "release" ' + '"--cfg" "x" ' * 60
_UV_NATIVE_FAILURE = '\n'.join(
    [
        '   Compiling native v0.1.0 (/src/native)',
        'error[E0425]: cannot find value `gain` in this scope',
        ' --> src/lib.rs:3:5',
        '  |',
        '3 |     gain * x',
        '  |     ^^^^ not found in this scope',
        '',
        'For more information about this error, try `rustc --explain E0425`.',
        'error: could not compile `native` (lib) due to 1 previous error',
        *['padding line'] * 40,
        'FAILED:',
        '  Caused by: Failed to build a native library through cargo',
        f'  Caused by: Cargo build finished with "exit status: 101": `{_CARGO}`',
        '',
    ]
)


def test_a_failed_native_build_names_the_compiler_error_and_its_location() -> None:
    """A uv build's 'Caused by' chain ends at the cargo command line; the rustc error above it is the cause."""
    said = _env_prep(_Login(last='600\n', state='FAILED\n', log=_UV_NATIVE_FAILURE))
    assert 'error[E0425]: cannot find value `gain` in this scope / --> src/lib.rs:3:5' in said
    assert '"rustc" "--profile"' not in said, 'never the command line'
    assert len(said) < 600


_UV_FRAMED_FAILURE = (
    '  x Failed to build `pkg @ file:///src`\n'
    '  |-> The build backend returned an error\n'
    '  `-> Call to `maturin.build_wheel` failed (exit status: 1)\n'
    '\n'
    '      [stderr]\n'
    '      |          Compiling pkg v0.1.0 (/src)\n'
    '      |            error[E0425]: cannot find value `gain` in this scope\n'
    '      |             --> src/lib.rs:3:5\n'
    '      |            error: could not compile `pkg` (lib) due to 1 previous error\n'
    + ''.join(f'      |          note: padding line {n}\n' for n in range(40))
    + 'FAILED:\n'
    '      |            Caused by: Failed to build a native library through cargo\n'
    '      |            Caused by: Cargo build finished with "exit status: 101": `env -u CARGO "cargo" "rustc" '
    '"--profile" "release" "--message-format" "json-render-diagnostics"`\n'
)


def test_a_compiler_error_inside_uv_frame_is_still_named() -> None:
    """Ada 2026-11-29: uv frames a native build's stderr with ``|``; the rustc error sat behind it, unmatched."""
    said = _env_prep(_Login(last='600\n', state='FAILED\n', log=_UV_FRAMED_FAILURE))
    assert 'error[E0425]: cannot find value `gain` in this scope / --> src/lib.rs:3:5' in said
    assert '"rustc" "--profile"' not in said, 'never the command line'


def test_planted_control_a_log_without_a_compiler_error_keeps_its_chain() -> None:
    log = 'FAILED:\n  Caused by: no lockfile\n  Caused by: uv exited 2\n'
    said = _env_prep(_Login(last='600\n', state='FAILED\n', log=log))
    assert said.endswith('FAILED: FAILED: / Caused by: no lockfile / Caused by: uv exited 2')


def test_a_failure_under_an_older_kit_is_resubmitted_once_naming_why() -> None:
    """Ada 2026-11-28: envprep jobs failed before the kit installed cargo, and nothing could ever retry them.

    PLANTED CONTROL: the same failure under the asking kit stays reported (the test above); here the kit moved.
    """
    login = _Login(last='600\n', state='FAILED\n', log='no cargo\n', kit='kit0\n')
    assert _env_prep(login) == 'job 600 failed under kit kit0, not kit1: submitted job 777'
    assert ('cat > /acct/jobs/envprep/kkkkkkkkkkkk/kit', 'kit1\n') in login.calls, 'the new job records its kit'
    login.kit, login.last = 'kit1\n', '777\n'
    assert _env_prep(login).startswith('job 777 failed: '), 'once: a failure under its own kit is reported'
    unrecorded = _Login(last='600\n', state='FAILED\n', log='no cargo\n', kit='')
    assert _env_prep(unrecorded) == 'job 600 failed under kit (unrecorded), not kit1: submitted job 777'


def test_a_job_killed_for_memory_is_resubmitted_with_twice_its_memory_up_to_a_bound() -> None:
    """Ada 2026-12-24: eight compilers peaked together past 16 GiB, and two accounts served nothing for hours.

    PLANTED CONTROL: past the bound the kill is reported, and any other failure never asks for more.
    """
    login = _Login()
    _env_prep(login)
    login.last, login.state, login.log = '777\n', 'OUT_OF_MEMORY\n', 'oom_kill\n'
    for at, asked in ((24, 48), (48, 96)):
        assert _env_prep(login) == f'job 777 killed for memory at {at} GiB: submitted job 777'
        assert f'#SBATCH --mem={asked * 1024}M\n' in login.script
    assert _env_prep(login).startswith('job 777 failed: '), 'no third doubling'
    login.state = 'FAILED\n'
    login.script = login.script.replace('98304M', '24576M')
    assert _env_prep(login).startswith('job 777 failed: ')


def test_the_retry_door_resubmits_over_a_failure_under_the_same_kit() -> None:
    login = _Login(last='600\n', state='FAILED\n', log='flaky\n')
    assert _env_prep(login, retry=True) == 'job 600 failed; retry asked: submitted job 777'
    assert _env_prep(_Login(), retry=True) == 'submitted job 777', 'nothing failed: a plain submit'


def test_a_failed_job_whose_log_was_removed_or_a_completed_one_is_resubmitted() -> None:
    assert _env_prep(_Login(last='600\n', state='FAILED\n')) == 'submitted job 777'
    assert _env_prep(_Login(last='600\n', state='COMPLETED\n', log='ok\n')) == 'submitted job 777'


def test_env_prep_refuses_a_broken_invocation() -> None:
    with pytest.raises(ValueError, match='needs a key and a script'):
        _env_prep(_Login(), key=' ')
    with pytest.raises(ValueError, match='needs the kit'):
        _env_prep(_Login(), kit=' ')


# THE PREP JOB'S ASK IS DECLARED ([tool.lab_commons.hpc] prep), never one test's cost. Ada 2026-11-28: two
# environment preps asked one test task's memory and were OOM-killed in a release `cargo rustc` (exit 101).


def _declaring(prep: str) -> str:
    return f'[tool.lab_commons.hpc]\nprep = {prep}\n'


def test_an_undeclared_env_prep_asks_the_family_default_not_a_test_tasks_cost() -> None:
    """PLANTED: the per-test cost (1 GiB, 1 CPU) is what the old prep asked; these assertions refuse it."""
    login = _Login()
    _env_prep(login)
    assert '#SBATCH --mem=24576M\n' in login.script
    assert '#SBATCH --cpus-per-task=8\n' in login.script


def test_the_env_prep_sbatch_carries_the_declared_mem_cpus_and_wall() -> None:
    login = _Login(pyproject=_declaring('{ mem = "20 GiB", cpus = 4, wall = "2 h" }'))
    assert _env_prep(login) == 'submitted job 777'
    assert '#SBATCH --mem=20480M\n' in login.script
    assert '#SBATCH --cpus-per-task=4\n' in login.script
    minutes = int(next(line for line in login.script.splitlines() if '--time=' in line).split('=')[1])
    assert minutes >= 120, 'the declared wall, never the 1 h default'


def test_an_env_prep_no_grant_can_hold_is_refused_by_name_before_sbatch() -> None:
    login = _Login(pyproject=_declaring('{ mem = "1 TiB" }'))  # the fake grant's ceiling is mem=360G
    with pytest.raises(PrepUnsatisfiable, match=r'\[tool.lab_commons.hpc\] prep = .*1024 GiB.*fits no grant'):
        _env_prep(login)
    assert not [c for c, _ in login.calls if 'sbatch' in c]


def test_the_run_prep_asks_its_declared_mem_and_the_default_when_undeclared() -> None:
    default, declared = FakeRunCluster(), FakeRunCluster()
    submit_run(_spec(), MACHINE, lambda _g: default, policy=POLICY, stamp='t0')
    submit_run(_spec(PrepAsk(mem_gb=20.0, cpus=2)), MACHINE, lambda _g: declared, policy=POLICY, stamp='t0')
    assert '#SBATCH --mem=24576M\n' in default.prep
    assert '#SBATCH --mem=20480M\n' in declared.prep
    assert '#SBATCH --cpus-per-task=2\n' in declared.prep


def test_a_run_prep_no_grant_can_hold_is_refused_before_sbatch() -> None:
    fake = FakeRunCluster()
    with pytest.raises(PrepUnsatisfiable, match='fits no grant'):
        submit_run(_spec(PrepAsk(cpus=512)), MACHINE, lambda _g: fake, policy=POLICY, stamp='t0')
    assert not [c for c, _ in fake.calls if 'sbatch' in c]


def test_the_prep_declaration_reads_quantities_and_refuses_a_bad_one() -> None:
    assert read_builds(_declaring('{ mem = "8 GiB", wall = "30 min" }')).prep == PrepAsk(mem_gb=8.0, seconds=1800)
    assert read_builds('').prep == PrepAsk()
    for bad in ('{ mem = 16 }', '{ mem = "16 s" }', '{ cpus = 0 }', '{ memory = "16 GiB" }', '"16 GiB"'):
        with pytest.raises(InvalidDeclaration, match='prep'):
            read_builds(_declaring(bad))


def test_a_failed_prep_leaves_no_run_to_adopt_so_a_retry_builds_afresh() -> None:
    """A run whose prep failed is no run: its state goes when the failure is said.

    Measured 2026-12-22 (one commit's cargo part, released for a failed env build): the retry found the old job id in
    ``state.json``, adopted that dead prep and read its failure again -- no retry could ever build.
    PLANTED CONTROL: want of room keeps the state, so the next gather plans round 0 on the finished prep.
    """
    failing = FakeRunCluster(build_fails=True)
    submit_run(_spec(), MACHINE, lambda _g: failing, policy=POLICY, stamp='t0')
    runners = {g.account: failing for g in MACHINE.grants}
    assert load_state(SHA, BASE, MACHINE, runners)[0]['prep_job']
    with pytest.raises(NotSubmitted, match='the build for'):
        _gather(failing)
    with pytest.raises(RuntimeError, match='was submitted on any grant'):
        load_state(SHA, BASE, MACHINE, runners)

    full = FakeRunCluster()
    submit_run(_spec(), MACHINE, lambda _g: full, policy=POLICY, stamp='t0')
    full.held = '@@@ queued\n' + 'free\n' * 100  # the QOS has no submit left
    with pytest.raises(NoRoom):
        _gather(full)
    assert load_state(SHA, BASE, MACHINE, {g.account: full for g in MACHINE.grants})[0]['prep_job']


class _Builds:
    """A login host that holds no artifact yet and runs one job through *states*; ``jobs`` counts the submissions."""

    def __init__(
        self,
        *states: str,
        log: str = '@@@ facts\nartifact=/r/artifacts/x.tar.gz\n',
        queued: str = '',
        native: bool = False,
    ) -> None:
        self.states, self.log, self.queued = list(states), log, queued
        self.probe = FakeRunCluster()
        self.sent: list[tuple[str, str | None]] = []
        self.jobs = 0
        self.native = native

    def __call__(self, command: str, stdin: str | None = None) -> str:
        self.sent.append((command, stdin))
        if command.startswith('squeue -h --me -n '):
            return self.queued
        if command.startswith('squeue -h -j '):
            return f'{self.states.pop(0)}\n'
        if ' job.sbatch)' in command:
            self.jobs += 1
            return '901\n'
        if command.startswith('cat ') and command.endswith('/job.sbatch 2>/dev/null || true'):
            return next((text for sent, text in reversed(self.sent) if text and sent.endswith('/job.sbatch')), '')
        if command.endswith('/job.log 2>/dev/null || true'):
            return self.log
        silent = 'A=' in command or 'cat >' in command
        stamped = self.native and '/native/' in command and not silent
        return '' if silent else 'yes' if stamped else self.probe(command, stdin)


def _artifact(login: _Builds, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(artifact, 'fetch', lambda *_a: None)
    monkeypatch.setattr(prep_module, '_sleep', lambda _s: None)
    return artifact.build_artifact(_spec(), login, MACHINE.grants[0])


def test_an_artifact_is_built_in_one_job_and_never_on_the_login_node(monkeypatch: pytest.MonkeyPatch) -> None:
    """2026-12-27: a consumer's case submission compiled its native extension over ssh, on the login node."""
    login = _Builds('PENDING', 'RUNNING', 'COMPLETED')
    assert _artifact(login, monkeypatch) == '/r/artifacts/x.tar.gz'
    assert login.jobs == 1
    ran = [command for command, _ in login.sent]
    assert not [command for command in ran if 'uv venv' in command or 'tar -czf' in command], 'the build is only sent'
    assert [text for command, text in login.sent if command.endswith('/job.sh') and 'uv venv' in (text or '')]
    head = next(text or '' for command, text in login.sent if command.endswith('/job.sbatch') and text)
    assert '#SBATCH --account=acct-free' in head
    assert f'#SBATCH --cpus-per-task={PrepAsk().cpus}' in head


def test_a_job_already_queued_for_the_artifact_is_joined(monkeypatch: pytest.MonkeyPatch) -> None:
    login = _Builds('RUNNING', 'COMPLETED', queued='900\n')
    assert _artifact(login, monkeypatch) == '/r/artifacts/x.tar.gz'
    assert login.jobs == 0


def test_a_shared_build_that_gave_no_facts_is_said_never_a_key_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """2026-12-31: a second caller of one commit joined its build and read a log with neither facts nor a failure.

    It raised ``KeyError: 'artifact'``. PLANTED CONTROL: the joined build that ends with its facts still returns them.
    """
    unfinished = _Builds('RUNNING', 'COMPLETED', queued='900\n', log='Compiling a crate v0.1\n')
    with pytest.raises(NotSubmitted, match=r'is not built yet: the shared job artifact-.* run the same command again'):
        _artifact(unfinished, monkeypatch)
    assert _artifact(_Builds('RUNNING', 'COMPLETED', queued='900\n'), monkeypatch) == '/r/artifacts/x.tar.gz'


def test_an_artifact_job_that_waits_or_dies_is_said_with_its_cause(monkeypatch: pytest.MonkeyPatch) -> None:
    waits = _Builds(*(['PENDING'] * 100))
    with pytest.raises(NotSubmitted, match='still waits for a node after 60 min'):
        _artifact(waits, monkeypatch)
    with pytest.raises(NotSubmitted, match='ended OUT_OF_MEMORY'):
        _artifact(_Builds(*(['OUT_OF_MEMORY'] * 3), log='error: rustc was killed\n'), monkeypatch)


def _asked(login: _Builds) -> list[str]:
    heads = [text or '' for command, text in login.sent if command.endswith('/job.sbatch') and text]
    return [line for head in heads for line in head.splitlines() if line.startswith('#SBATCH --mem=')]


def test_an_artifact_whose_native_stands_asks_a_packs_memory_and_still_grows(monkeypatch: pytest.MonkeyPatch) -> None:
    """2027-01-02: 64 GiB asked for a job that used 4.6 waited for the account's memory limit, and cases behind it."""
    packs = _Builds('COMPLETED', native=True)
    assert _artifact(packs, monkeypatch) == '/r/artifacts/x.tar.gz'
    assert _asked(packs) == ['#SBATCH --mem=16384M']
    grows = _Builds('OUT_OF_MEMORY', 'COMPLETED', native=True)
    assert _artifact(grows, monkeypatch) == '/r/artifacts/x.tar.gz'
    assert _asked(grows) == ['#SBATCH --mem=16384M', '#SBATCH --mem=32768M']


def test_an_artifact_job_killed_for_memory_asks_twice_as_much_up_to_a_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    """2026-12-30: an artifact build was killed at 64 GiB and every later ask of it was killed the same way.

    PLANTED CONTROL: a build that fails for another cause is submitted once.
    """
    grows = _Builds('RUNNING', 'OUT_OF_MEMORY', 'PENDING', 'COMPLETED')
    assert _artifact(grows, monkeypatch) == '/r/artifacts/x.tar.gz'
    declared = int(PrepAsk().mem_gb * 1024)
    assert _asked(grows) == [f'#SBATCH --mem={declared}M', f'#SBATCH --mem={2 * declared}M']

    dies = _Builds(*(['OUT_OF_MEMORY'] * 5), log='error: rustc was killed\n')
    with pytest.raises(NotSubmitted, match=r'ended OUT_OF_MEMORY at 96 GiB; .*rustc was killed'):
        _artifact(dies, monkeypatch)
    assert dies.jobs == 3, 'the declared ask, twice it and four times it'

    fails = _Builds('FAILED', 'COMPLETED')
    with pytest.raises(NotSubmitted, match='ended FAILED;'):
        _artifact(fails, monkeypatch)
    assert fails.jobs == 1


def test_an_artifact_job_never_asks_past_the_grants_ceiling(monkeypatch: pytest.MonkeyPatch) -> None:
    real = prep_module.refuse_unsatisfiable

    def refuse(ask: PrepAsk, snapshots: list) -> None:
        if ask.mem_gb > PrepAsk().mem_gb:
            msg = 'fits no grant ceiling'
            raise PrepUnsatisfiable(msg)
        real(ask, snapshots)

    monkeypatch.setattr(prep_module, 'refuse_unsatisfiable', refuse)
    login = _Builds('OUT_OF_MEMORY')
    with pytest.raises(
        NotSubmitted, match=r'ended OUT_OF_MEMORY at 24 GiB.*and twice that memory: fits no grant ceiling'
    ):
        _artifact(login, monkeypatch)
    assert login.jobs == 1
