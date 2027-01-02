"""What a remote run RUNS ON THE CLUSTER: the spec, the shell it sends, and the parsing of what comes back.

Every script here is a plain string handed to a :data:`lab_commons.hpc.cluster.Runner`; nothing in this module
runs anything except :func:`pack`, which only READS the caller's repository.
Paths are the account layout's (:mod:`lab_commons.hpc.layout`).
"""

from __future__ import annotations

import base64
import hashlib
import json
import shlex
import shutil
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import lab_commons.launch as _door
from lab_commons.hpc.builds import FULL, INCREMENTAL, ROOT_PLACEHOLDER, Builds, cargo_target
from lab_commons.hpc.cluster import EXIT_CLEANUP
from lab_commons.hpc.layout import (
    BIN,
    CACHES,
    COLLECT,
    ENVS,
    NATIVE,
    PACKS,
    REQUIRE_ROOT,
    ROOT,
    RUNS,
    UV_CACHE,
    run_tree,
)
from lab_commons.hpc.needsets import BASE, Vocabulary

__all__ = [
    'BUILD_FAILED',
    'COLLECT_MODULE',
    'ENTRY_MODULE',
    'ENV',
    'FULL',
    'INCREMENTAL',
    'ITEM_MODULE',
    'NEEDS',
    'PREPARE_LINE',
    'PREP_LOG',
    'TIME',
    'UV_CACHE_LOCK_FD',
    'RunSpec',
    'build_script',
    'cache_dir',
    'cache_lock',
    'collect_command',
    'facts',
    'fetch_script',
    'group_items',
    'keyed_build',
    'native_lines',
    'needs_script',
    'nothing_collected',
    'pack',
    'parse_collection_errors',
    'parse_entry_items',
    'parse_ids',
    'parse_times',
    'prepare_step',
    'submodules_script',
]

#: The item runner's name on the cluster -- unique, so it can shadow nothing in the tested project.
ITEM_MODULE: Final = 'lab_ci_pytest_item'

#: The runner of a part that declares its own entry (:mod:`lab_commons.hpc.entry_item`), by its shipped name.
ENTRY_MODULE: Final = 'lab_ci_entry_item'


def cache_dir(repo_url: str) -> str:
    """The bare cache of *repo_url*: ``<root>/cache/git/<owner>-<name>-<sha256(url)[:8]>.git``, one per repository.

    The readable part names the repository; the hash keeps two URLs apart that share it (another host). A
    cache's ``origin`` is *repo_url* and holds only its heads (:func:`fetch_script`), so a tree's repository
    identity is its own -- the retired shared ``cache.git`` mixed every repository's heads under one
    ``origin``.
    """
    parts = [p for p in repo_url.rstrip('/').removesuffix('.git').replace(':', '/').split('/') if p][-2:]
    slug = '-'.join(''.join(c if c.isalnum() or c in '._-' else '_' for c in p) for p in parts) or 'repo'
    return f'{CACHES}/{slug}-{hashlib.sha256(repo_url.encode()).hexdigest()[:8]}.git'


#: The line :func:`build_script` prints instead of the facts when the build failed.
BUILD_FAILED: Final = '@@@ build-failed'
#: The line naming the prepare step and its exit, in the build log, a refusal and an artifact's ``PREPARE`` record;
#: ``argv`` is the declared argv as :func:`shlex.join` spells it, ``code`` its exit code.
PREPARE_LINE: Final = '[prepare] {argv} -> exit {code}'

#: Where each preparation step's wall time is appended, relative to the tree (one line per step and run).
PREP_LOG: Final = '.lab-ci/prep.log'

#: The prefix of a ``<step>=<seconds>s`` timing line -- printed AND appended to :data:`PREP_LOG`.
TIME: Final = '@@@ time'

#: The fd of the uv cache's ONE lock (``$UV_CACHE_DIR.lock``): every install holds it shared, the prune exclusive
#: and non-blocking -- measured 2026-12-01 (ezxmw9), a concurrent prune removed another build's extraction temp
#: dir and then failed on one itself, failing two envs. Not 9: :func:`keyed_build`'s own lock is inherited.
UV_CACHE_LOCK_FD: Final = 6

#: Lines of the build log a refusal quotes.
_LOG_TAIL: Final = 40

#: What every run needs on the login node, whatever it installs.
NEEDS: Final = ('git', 'uv')

#: Hex digits of a full SHA-1 commit id.
_SHA_HEX: Final = 40


#: Prints the tree venv's env record as two facts from ONE manifest reading, the fields of
#: :func:`lab_commons.envkey.env_record`: ``env`` (the key a base part is carried under) and ``resolved``
#: (every ``name==version`` it ran against, JSON). Spelled with ``env_manifest``/``env_key`` so a tree whose
#: resolved kit predates ``env_record`` still reports both. Single quotes only: it runs inside ``python -c "..."``.
_ENV_FACTS: Final = (
    'import json; from lab_commons import envkey as k; m = list(k.env_manifest()); '
    "print(k.env_key(m)); print('resolved=' + json.dumps(m))"
)

_GIT: Final = shutil.which('git') or 'git'

#: Enter the tree's environment (venv, source roots, native build) -- written by :func:`build_script`.
ENV: Final = '. .lab-ci/env.sh'
#: NO TWO TASKS OF AN ENTRY PART BUILD IN ONE CARGO TARGET. They share one tree, on several nodes at once, and cargo
#: guards a target with ``flock``, which on the cluster's shared filesystem stops no other node (measured on Ada
#: 2026-12-22): they overwrote each other's outputs, and every cargo part failed in another crate. A tool cache of the
#: tree, so what clears a finished tree's caches clears it; set by the account's script, so a tree of any kit has it.
#: A TASK'S TARGET GOES WITH THE TASK: no later task reads it, and kept until its whole run had ended the targets of
#: five runs filled an account in three hours, 776 to 1050 GB of a 1000 GB quota (Ada, 2026-12-31).
TASK_CARGO_TARGET: Final = (
    'export CARGO_TARGET_DIR="$PWD/output/cache/cargo/task-$SLURM_ARRAY_TASK_ID"; LAB_TASK_TARGET="$CARGO_TARGET_DIR"; '
    f'{EXIT_CLEANUP}="${{{EXIT_CLEANUP}:-:}}; rm -rf \\"\\$LAB_TASK_TARGET\\""'
)
#: AN ENTRY PART'S CARGO BUILDS CARRY NO DEBUG INFO. No verdict reads it: a panic names its file and line without it. It
#: is also what a build script hands the C compiler as ``-g``; on Ada one dependency's assembly failed in each dev
#: build and passed in the release build of the same tree (2026-12-22). A value the account sets itself stands.
TASK_CARGO_DEBUG: Final = (
    'export CARGO_PROFILE_DEV_DEBUG="${CARGO_PROFILE_DEV_DEBUG:-0}" '
    'CARGO_PROFILE_TEST_DEBUG="${CARGO_PROFILE_TEST_DEBUG:-0}"'
)

#: The collector's name on the cluster (:mod:`lab_commons.hpc.collect`).
COLLECT_MODULE: Final = 'lab_ci_collect'


@dataclass(frozen=True)
class RunSpec:
    """What to test and how to build it. Shell strings run on the cluster inside the tree.

    HOW TO BUILD is the commit's own declaration, read into :attr:`builds` (:func:`lab_commons.hpc.builds.builds_at`):
    the install command, the login-node needs and the env key over every input that builds the env. WHAT TO
    RUN is :attr:`part`, a need-set over the commit's :attr:`vocabulary` (:mod:`lab_commons.hpc.needsets`).
    """

    sha: str
    repo_url: str
    collect: str = ''
    select: str = ''
    vocabulary: Vocabulary = field(default_factory=Vocabulary)
    part: str = BASE
    python: str = ''
    pack_from: Path | None = None
    builds: Builds = field(default_factory=Builds)
    only: frozenset[str] | None = None
    #: ``module:function`` running ONE item of a part whose items are not pytest ids (``{'exit': code}``);
    #: :attr:`items` (``module:function``, ``items(tree, sha, collect)``, :attr:`collect` passed whole) lists them
    #: in the prep. Empty: pytest.
    entry: str = ''
    items: str = ''
    #: ``(marker, seconds)`` pairs: an id carrying *marker* whose learned time is over *seconds* is set aside, not run,
    #: and named in the record's ``awaiting`` (:func:`lab_commons.hpc.run.set_aside`). Empty sets nothing aside.
    awaiting: tuple[tuple[str, float], ...] = ()
    #: The most seconds any one test of this run may take, under its declared ceiling (:class:`ItemWall`): a round
    #: nobody asked the long tests of says it. ``None``: the declared ceiling alone.
    longest_s: int | None = None

    def __post_init__(self) -> None:
        """A run is bound to a full commit id, never to a branch name that moves under it."""
        if bool(self.entry) != bool(self.items):
            msg = f'a part declares entry and items together, got entry={self.entry!r} items={self.items!r}'
            raise ValueError(msg)
        if len(self.sha) != _SHA_HEX or any(c not in '0123456789abcdef' for c in self.sha):
            msg = f'a run needs the full 40-hex commit id, got {self.sha!r}'
            raise ValueError(msg)

    @property
    def scope(self) -> str:
        """Derived, never declared: :data:`INCREMENTAL` exactly when ``only`` narrows the ids."""
        return FULL if self.only is None else INCREMENTAL

    @property
    def timeout_s(self) -> int | None:
        """The pytest ``--timeout`` this run's scope declares; ``None`` keeps the tested repo's own default."""
        return self.builds.timeout_s.get(self.scope)

    @property
    def tree(self) -> str:
        """The worktree, as the remote shell spells it (:func:`lab_commons.hpc.layout.run_tree`)."""
        return run_tree(self.sha)


def cache_lock(cache: str, *, fd: int = 7) -> str:
    """The shell line holding *cache*'s writer lock (*fd*) until the script, or a ``exec <fd>>&-``, releases it.

    Every shared cache of the account takes it: a repository's git cache (fd 7) and each keyed build (fd 9,
    :func:`keyed_build`) -- the env every run of its key shares among them.
    """
    return f'exec {fd}> {cache}.lock; flock {fd}'


def fetch_script(spec: RunSpec) -> str:
    """Make the repository's cache hold the commit -- origin's heads (pruned), else a shipped pack named HERE.

    The cache is the repository's own (:func:`cache_dir`): ``origin`` is set to the spec's URL on every
    fetch, its heads land in ``refs/remotes/origin/*`` with ``--prune``, and it has no ``refs/heads`` of
    its own. Prints what git said, then have/missing.

    ONE WRITER PER CACHE (:func:`cache_lock`): every part of every sha fetches into the same cache, and two
    concurrent ``git fetch --prune`` collide on git's ref and config locks. v1 #442 measured half the prep jobs
    exiting 1 in 1-13 s: the heads fetch failed on a lock and, under ``set -e``, ended the step before the sha
    fetch, the pack or the verdict. A failed fetch now falls through; only the closing have/missing judges.
    """
    sha, url, cache = spec.sha, shlex.quote(spec.repo_url), cache_dir(spec.repo_url)
    return '\n'.join(
        [
            'set -eu',
            REQUIRE_ROOT,
            f'mkdir -p {RUNS}/{sha} {PACKS} {BIN} {CACHES}',
            cache_lock(cache),
            f'[ -d {cache} ] || git init -q --bare {cache}',
            f'git -C {cache} remote add origin {url} 2>/dev/null || git -C {cache} remote set-url origin {url}',
            f'have() {{ git -C {cache} cat-file -e {sha}^{{commit}} 2>/dev/null; }}',
            f'have || git -C {cache} fetch -q --prune origin "+refs/heads/*:refs/remotes/origin/*" || true',
            f'have || git -C {cache} fetch -q origin {sha} 2>/dev/null || true',
            f'P={PACKS}/{sha}.pack',
            (
                f'have || {{ [ -s "$P" ] && git -C {cache} index-pack --stdin < "$P" > /dev/null'
                f' && git -C {cache} update-ref refs/lab-ci/{sha} {sha}; }} || true'
            ),
            'if have; then echo have; else echo missing; fi',
        ]
    )


#: The shell twin of :func:`cache_dir` for a URL only the tree knows (a submodule's), plus the URL resolver and
#: the pinning both a checkout (:data:`_SUBMODULE_CHECKOUT`) and an export (:data:`_SUBMODULE_EXPORT`) share.
#: ``lc_cache`` must name what ``cache_dir`` names.
_SUBMODULE_FUNCTIONS: Final = r"""lc_cache() { local s=${1%/}; s=${s%.git}; s=${s//:/\/}
  local n=${s##*/}; s=${s%/*}; local o=${s##*/}
  printf '%s/%s-%s-%s.git\n' "CACHES" "$(printf %s "$o" | tr -c 'A-Za-z0-9._-' _)" \
    "$(printf %s "$n" | tr -c 'A-Za-z0-9._-' _)" "$(printf %s "$1" | sha256sum | cut -c1-8)"; }
lc_url() { local b=${1%/} u=$2
  case $u in ./*|../*) ;; *) echo "$u"; return;; esac
  while :; do case $u in ./*) u=${u#./};; ../*) u=${u#../}; b=${b%/*};; *) break;; esac; done
  echo "$b/$u"; }
lc_has() { git -C "$1" rev-parse -q --verify "$2^{commit}" > /dev/null; }
lc_pin() { local url=$1 sha=$2 path=$3 c
  c=$(lc_cache "$url")
  [ -d "$c" ] || git init -q --bare "$c"
  git -C "$c" remote add origin "$url" 2>/dev/null || git -C "$c" remote set-url origin "$url"
  lc_has "$c" "$sha" || git -C "$c" fetch -q --prune origin '+refs/heads/*:refs/remotes/origin/*' || true
  lc_has "$c" "$sha" || git -C "$c" fetch -q origin "$sha" 2>/dev/null || true
  lc_has "$c" "$sha" || { echo "BUILD_FAILED submodule $path at $sha is not in $url"; return 1; }
  git -C "$c" update-ref "refs/lab-ci/$sha" "$sha"
  echo "$c"; }
lc_each() { local dir=$1 parent=$2 repo=$3 rev=$4 key path name url sha
  [ -f "$dir/.gitmodules" ] || return 0
  while read -r key path; do
    name=${key#submodule.}; name=${name%.path}
    url=$(lc_url "$parent" "$(git config -f "$dir/.gitmodules" --get "submodule.$name.url")")
    sha=$(git -C "$repo" ls-tree "$rev" -- "$path" | awk '$2 == "commit" {print $3}')
    [ -n "$sha" ] || continue
    echo "$sha $url $path"
  done < <(git config -f "$dir/.gitmodules" --get-regexp '^submodule\..*\.path$' || true); }""".replace(
    'CACHES', CACHES.replace('"', '')
).replace('BUILD_FAILED', BUILD_FAILED)
_SUBMODULE_CHECKOUT: Final = r"""lc_subs() { local dir=$1 parent=$2 path url sha c rows
  rows=$(lc_each "$dir" "$parent" "$dir" HEAD) || return 1
  while read -r sha url path; do
    [ -n "$sha" ] || continue
    c=$(lc_pin "$url" "$sha" "$path") || { echo "$c"; return 1; }
    if [ -e "$dir/$path/.git" ]; then git -C "$dir/$path" checkout -q --detach "$sha"
    else rmdir "$dir/$path" 2>/dev/null || true; git -C "$c" worktree add -q --detach "$dir/$path" "$sha"; fi
    lc_subs "$dir/$path" "$url" || return 1
  done <<< "$rows"; }"""
_SUBMODULE_EXPORT: Final = r"""lc_export() { local dir=$1 parent=$2 repo=$3 rev=$4 path url sha c rows
  rows=$(lc_each "$dir" "$parent" "$repo" "$rev") || return 1
  while read -r sha url path; do
    [ -n "$sha" ] || continue
    c=$(lc_pin "$url" "$sha" "$path") || { echo "$c"; return 1; }
    mkdir -p "$dir/$path" && git -C "$c" archive "$sha" | tar -x -C "$dir/$path"
    lc_export "$dir/$path" "$url" "$c" "$sha" || return 1
  done <<< "$rows"; }"""


def submodules_script(repo_url: str) -> list[str]:
    """Check out every submodule the tree's commit records, recursively, each a worktree of ITS OWN bare cache.

    A commit's tree INCLUDES its submodules at their pinned commits: without them a test reading a submodule's
    data fails as if the code were broken, and an install with a path dependency into one cannot build at all.
    Each submodule's URL comes from the commit's ``.gitmodules``, a relative one resolved against its parent's
    URL as git resolves it; its objects live in the account's git cache under the name :func:`cache_dir` gives that URL
    (fetched over the same ``origin`` credentials as the repository's own), its pinned commit is held by a
    ``refs/lab-ci/<sha>`` ref, and its checkout is a detached worktree at its path -- nothing is written into
    another repository's cache, and a reused tree is re-pointed, never re-cloned. A pinned commit no fetch
    reaches prints :data:`BUILD_FAILED` and stops the build.
    """
    return [_SUBMODULE_FUNCTIONS, _SUBMODULE_CHECKOUT, f'lc_subs "$PWD" {shlex.quote(repo_url)} || exit 0']


def export_submodules_script(repo_url: str, cache: str, sha: str) -> list[str]:
    """Export every submodule *sha* pins into the ``git archive`` of it in ``$PWD``, recursively, before an install.

    ``git archive`` leaves a submodule's path empty, so a path dependency into one cannot build. Each submodule
    is fetched into its own cache exactly as :func:`submodules_script` does and archived at the commit its
    parent's tree records (read from the parent's CACHE, the export holds no ``.git``). :data:`BUILD_FAILED`
    stops the build when a pinned commit is unreachable.
    """
    return [
        _SUBMODULE_FUNCTIONS,
        _SUBMODULE_EXPORT,
        f'lc_export "$PWD" {shlex.quote(repo_url)} {cache} {sha} || exit 0',
    ]


def needs_script(spec: RunSpec) -> str:
    """Print ``@@@ missing <command>`` for each prerequisite the login node lacks: :data:`NEEDS` and the declared needs.

    Checked BEFORE anything is fetched or built, so a grant without ``cargo`` is named up front instead of
    being discovered by a failed build -- or, as measured 2026-10-09, by 276 dead shards.
    """
    wanted = ' '.join(shlex.quote(c) for c in dict.fromkeys((*NEEDS, *spec.builds.needs)))
    return f'for c in {wanted}; do command -v "$c" > /dev/null 2>&1 || echo "@@@ missing $c"; done; true'


def keyed_build(directory: str, log: str, build: str) -> list[str]:
    """Shell lines building *directory* once with *build* (its own ``bash -e``), under a lock, log kept at *log*."""
    return [
        f'D={directory}; L={log}',
        'if [ ! -f "$D/.lab-ci-installed" ]; then',
        '  mkdir -p "$D" "$(dirname "$L")"',
        '  ' + cache_lock('"$D"', fd=9),
        '  if [ ! -f "$D/.lab-ci-installed" ]; then',
        f'    if ! bash -eo pipefail -c {shlex.quote(build)} > "$L" 2>&1; then',
        f'      echo "{BUILD_FAILED} log=$L"; tail -n {_LOG_TAIL} "$L"; exit 0',
        '    fi',
        '    touch "$D/.lab-ci-installed"',
        '  fi',
        '  exec 9>&-',
        'fi',
    ]


_ACTIVATE: Final = 'export VIRTUAL_ENV="$E" PATH="$E/bin:$PATH" UV_PROJECT_ENVIRONMENT="$E"'


def native_lines(builds: Builds, check_log: str) -> list[str]:
    """Shell lines building (or REUSING) the native at ``$N`` for the tree in the cwd, then GATING it on its stamp.

    ``$E`` names the env it links against. The build and the declared stamp run once per native key
    (:func:`keyed_build`); the declared check runs every time, in this tree, its output kept at *check_log*: a
    native missing its stamp or stamped for other inputs prints :data:`BUILD_FAILED` with the cause and the door,
    so no part runs on it (user ruling D196 A, :mod:`lab_commons.hpc.builds`).
    """
    native = f'{NATIVE}/{builds.native_key}'
    cargo = f'export CARGO_TARGET_DIR={ROOT}/{cargo_target(builds.native_key)}\nmkdir -p "$CARGO_TARGET_DIR"'
    cargo += '\nexec 8> "$CARGO_TARGET_DIR.lock"; flock 8'
    # the uv cache held SHARED, as the env build holds it: the native build's PEP 517 temp dirs live in that cache for
    # its whole cargo build, and a prune (exclusive, non-blocking) must not run under them (measured 2026-12-19)
    cache = f'exec {UV_CACHE_LOCK_FD}> "$UV_CACHE_DIR.lock"; flock -s {UV_CACHE_LOCK_FD}'
    build = '\n'.join(
        filter(None, [_ACTIVATE, 'export LAB_CI_NATIVE="$N"', cache, cargo, builds.native_build, builds.native_stamp])
    )
    lines = [f'export N={native}', *keyed_build('"$N"', f'{native}.log', build)]
    if builds.native_check:
        check = shlex.quote(f'{_ACTIVATE}\nexport LAB_CI_NATIVE="$N"\n{builds.native_check}')
        cause = (
            f'is unstamped or stamped for other inputs than this tree (declared check: {builds.native_check}; output '
            f'{check_log}). Door: another commit with the same key built it, so name the file that key leaves out in '
            '[tool.lab_commons.hpc] native = { inputs = [...] }, and this commit builds its own; if it was never '
            'stamped, fix the declared stamp. Never remove the directory: runs of the other commit read it'
        )
        lines += [
            f'mkdir -p "$(dirname {check_log})"',
            f'if ! bash -eo pipefail -c {check} > {check_log} 2>&1; then',
            f'  echo "{BUILD_FAILED} native $N "{shlex.quote(cause)}; tail -n {_LOG_TAIL} {check_log}; exit 0',
            'fi',
        ]
    return lines


def _timed(step: str, lines: list[str]) -> list[str]:
    """*lines* then a :data:`TIME` line for *step*, printed and appended to :data:`PREP_LOG` (cwd: the tree)."""
    return [
        f'T_{step}=$(date +%s)',
        *lines,
        f'echo "{TIME} {step}=$(( $(date +%s) - T_{step} ))s" | tee -a {PREP_LOG}',
    ]


def parse_times(text: str) -> dict[str, int]:
    """``{step: seconds}`` from the :data:`TIME` lines of *text*."""
    times: dict[str, int] = {}
    for line in text.splitlines():
        if line.startswith(f'{TIME} ') and '=' in line:
            step, _, seconds = line[len(TIME) + 1 :].partition('=')
            times[step.strip()] = int(seconds.strip().rstrip('s'))
    return times


def build_script(spec: RunSpec) -> str:
    """Add the tree, build (or REUSE) its venv and native build, write its ``.lab-ci/env.sh``. Prints the facts.

    It runs inside the prep job (:mod:`lab_commons.hpc.prep`), on a compute node, never the login node. Declared inputs
    (:mod:`lab_commons.hpc.builds`) put the venv in ``<root>/envs/<key>`` and the native build in
    ``<root>/native/<key>``, each built once per key under a ``flock``; the tree's ``source_roots`` reach
    them through ``PYTHONPATH``. A FAILED BUILD STOPS THE
    RUN: each build runs in its own ``bash -e``, its output is kept in a log next to what it builds
    (``<root>/envs/<key>.log`` beside the env), and a non-zero exit -- or no ``bin/python``
    after it -- prints :data:`BUILD_FAILED` and the log's tail instead of the facts. Measured 2026-10-09:
    shards were submitted with no venv in their tree and all 276 died on ``.venv/bin/activate``.

    Every env build shares ``UV_CACHE_DIR`` (:data:`UV_CACHE`) and HARDLINKS from it (``UV_LINK_MODE``, declared
    rather than left to uv's platform default): one inode per installed file across every env key, which is what
    the account's FILE quota counts (:mod:`dev_lab.dev.retentionplan`). A native
    build's ``CARGO_TARGET_DIR`` is its native key's own (:func:`lab_commons.hpc.builds.cargo_target`, under
    its own ``flock``): a target shared across different native inputs reuses stale artifacts.
    Each step's wall time is a :data:`TIME` line (:data:`PREP_LOG`).

    THE TREE IS MARKED IN FLIGHT FIRST (``touch .lab-ci``): retention keeps a tree touched within its
    ``min_age_hours`` (:mod:`dev_lab.dev.retentionplan`), and a re-run reusing an old tree touched nothing --
    measured 2026-11-11, it was removed under ``uv sync``, whose log ended ``Current directory does not exist``.
    """
    cache, tree, builds = cache_dir(spec.repo_url), run_tree(spec.sha), spec.builds
    python = f' --python {shlex.quote(spec.python)}' if spec.python else ''
    if not builds.env_key or not builds.install:
        msg = 'a build needs the declared install and its env key (lab_commons.hpc.builds.builds_at)'
        raise ValueError(msg)
    env, env_log = f'{ENVS}/{builds.env_key}', f'{ENVS}/{builds.env_key}.log'
    lines = [
        'set -eo pipefail',
        # parts of one sha share its tree: the second waits for the first's add instead of failing on it
        f'{cache_lock(cache)}; [ -d {tree} ] || git -C {cache} worktree add -q --detach {tree} {spec.sha}; exec 7>&-',
        f'cd {tree}',
        *submodules_script(spec.repo_url),
        'mkdir -p .lab-ci && touch .lab-ci',  # a REUSED tree reads as being built: retention keeps an active tree
        f'export E={env} UV_CACHE_DIR={UV_CACHE} UV_LINK_MODE=hardlink',
        *_timed(
            'env',
            keyed_build(
                '"$E"',
                env_log,
                '\n'.join(
                    [
                        f'exec {UV_CACHE_LOCK_FD}> "$UV_CACHE_DIR.lock"; flock -s {UV_CACHE_LOCK_FD}',
                        f'uv venv -q --allow-existing{python} "$E"',
                        _ACTIVATE,
                        builds.install,
                    ]
                ),
            ),
        ),
        f'[ -x "$E/bin/python" ] || {{ echo "{BUILD_FAILED} no bin/python in $E after the build"; exit 0; }}',
    ]
    path = [f'{tree}/{root}' for root in builds.source_roots]
    if builds.native_key:
        lines += _timed('native', native_lines(builds, '.lab-ci/native-check.log'))
        path.append(f'{NATIVE}/{builds.native_key}')
    pythonpath = ':'.join([*path, BIN]).replace(ROOT, ROOT.replace('"', ''))
    prepare = prepare_step(builds, tree='"$PWD"', pythonpath=pythonpath, log='.lab-ci/prepare', record=None)
    lines += _timed('prepare', prepare) if prepare else []
    lines += [
        'printf \'export VIRTUAL_ENV="%s" PATH="%s/bin:$PATH"\\n\' "$E" "$E" > .lab-ci/env.sh',
        f'echo "export PYTHONPATH=\\"{pythonpath}\\${{PYTHONPATH:+:\\$PYTHONPATH}}\\"" >> .lab-ci/env.sh',
        'echo "@@@ facts"',
        'echo "platform=$(uname -s | tr A-Z a-z)-$(uname -m)/glibc$(getconf GNU_LIBC_VERSION | cut -d" " -f2)"',
        f'echo "python=$({ENV} && python -c "import platform; print(platform.python_version())")"',
        f'echo "env=$({ENV} && python -c "{_ENV_FACTS}" 2>/dev/null)"',
    ]
    return '\n'.join(lines)


def prepare_step(builds: Builds, *, tree: str, pythonpath: str, log: str, record: str | None) -> list[str]:
    """Run each declared ``prepare`` argv in order (:mod:`lab_commons.hpc.builds`) in *tree*, as its parts or job will.

    The ONE renderer of ``prepare``, for a job artifact's tree and a forge run's tree alike: ``python`` as ``argv[0]``
    is ``$E/bin/python``, never a ``PATH`` lookup; ``{root}`` is *tree*; each element one quoted word, so no shell
    reads the argv; *pythonpath* heads ``PYTHONPATH``. The step is NAMED WITH ITS EXIT (:data:`PREPARE_LINE`), so a
    later "no module named ..." is told from a step that never ran: on success the line is printed (and written to
    *record* when given); a non-zero exit prints it after :data:`BUILD_FAILED` with its stderr tail (``<log>.err``)
    and stops the build. Measured 2026-12-19: a forge run tree never ran it, so a gitignored generated package was
    absent from every consumer ``tests/base`` (``No module named <consumer>.contracts.generated``).
    """
    lines: list[str] = []
    for at, argv in enumerate(builds.prepare):
        lines += _prepare_argv(
            argv, tree=tree, pythonpath=pythonpath, log=f'{log}-{at + 1}' if at else log, record=record
        )
    return lines


def _prepare_argv(argv: Sequence[str], *, tree: str, pythonpath: str, log: str, record: str | None) -> list[str]:
    head, *rest = argv
    words = [
        '"$E/bin/python"' if head == 'python' else _prepare_word(head, tree),
        *(_prepare_word(a, tree) for a in rest),
    ]
    env = f'export VIRTUAL_ENV="$E" PATH="$E/bin:$PATH" PYTHONPATH="{pythonpath}${{PYTHONPATH:+:$PYTHONPATH}}"'
    declared = shlex.join(argv)
    failed = '"$rc"'.join(map(shlex.quote, PREPARE_LINE.format(argv=declared, code='\0').split('\0')))
    ran = shlex.quote(PREPARE_LINE.format(argv=declared, code=0))
    return [
        'rc=0',
        f'(cd {tree} && {env} && exec {" ".join(words)}) > {log}.log 2> {log}.err || rc=$?',
        'if [ "$rc" -ne 0 ]; then',
        f'  echo "{BUILD_FAILED}" {failed}"; its stderr tail:"; tail -n {_LOG_TAIL} {log}.err; exit 0',
        'fi',
        f"printf '%s\\n' {ran}" + (f' | tee -a {record}' if record else ''),
    ]


def _prepare_word(arg: str, tree: str) -> str:
    """One shell word for ``prepare`` element *arg*: shell-quoted, its ``{root}`` the shell expression *tree*."""
    return tree.join(shlex.quote(piece) if piece else '' for piece in arg.split(ROOT_PLACEHOLDER))


def collect_command(spec: RunSpec, *, also: str = '') -> str:
    """Collect in the tree; ONE ``-m`` joins ``select`` and the marker expression *also*.

    A part with an entry collects through its ``items`` callable instead, handed ``collect`` as one shell word
    (:mod:`lab_commons.hpc.entry_item`).

    One expression, because pytest keeps only the last ``-m`` -- a second one would silently drop the first.
    When ``collect`` is paths only, a tree collected before answers from its cache
    (:mod:`lab_commons.hpc.collect`); any option in it falls back to one plain ``pytest --collect-only``.
    """
    head = f'cd {run_tree(spec.sha)} && {ENV} && '
    if spec.entry:
        body = f'python {BIN}/{ENTRY_MODULE}.py {shlex.quote(spec.items)} {spec.sha} {shlex.quote(spec.collect)}'
        return head + '; '.join(_timed('collect', [f'{{ {body}; }}']))
    parts = [f'({spec.select})'] if spec.select else []
    if also:
        parts.append(f'({also})')
    select = f' -m {shlex.quote(" and ".join(parts))}' if parts else ''
    if any(token.startswith('-') for token in shlex.split(spec.collect)):
        body = (
            f'python -m pytest --collect-only -q -p no:cacheprovider --color=no'
            f' --continue-on-collection-errors{select} {spec.collect}'
        ).rstrip() + ' || true'
    else:
        seed = shlex.quote(f'{spec.builds.env_key}:{spec.builds.native_key}:{spec.python}')
        body = (
            f'{{ python {BIN}/{COLLECT_MODULE}.py --cache {COLLECT} --key {seed}{select}'
            f' --out .lab-ci/collected.txt -- {spec.collect} || true; }}; cat .lab-ci/collected.txt'
        )
    return head + '; '.join(_timed('collect', [f'{{ {body}; }}']))


def parse_ids(text: str) -> list[str]:
    """Node ids from ``pytest --collect-only -q`` -- the lines that carry ``::``, in collection order."""
    return [line.strip() for line in text.splitlines() if '::' in line and not line.startswith((' ', 'ERROR '))]


def parse_entry_items(text: str) -> dict[str, dict[str, Any]]:
    """``{node: item}`` from an entry collection's ``@@@ item <json>`` lines, in collection order."""
    head = '@@@ item '
    items = [json.loads(line[len(head) :]) for line in text.splitlines() if line.startswith(head)]
    for item in items:
        if not isinstance(item, dict) or 'node' not in item:
            msg = (
                f"an entry part's collected item names no 'node': {item!r} -- the part's `items` callable must give"
                ' each item its node id (lab_commons.hpc.entry_item); fix it there and push'
            )
            raise ValueError(msg)
    return {str(item['node']): item for item in items}


def parse_collection_errors(text: str) -> list[str]:
    """Files (or node ids) that failed to COLLECT -- pytest's ``ERROR <path>[ - reason]`` summary lines.

    A file that cannot be imported on this platform is a result for that file, never a reason to abort the
    whole tree: it is recorded as ``error`` and every other file still runs.
    """
    return [line[len('ERROR ') :].split(' - ', 1)[0].strip() for line in text.splitlines() if line.startswith('ERROR ')]


def group_items(ids: Sequence[str]) -> list[list[str]]:
    """One item per test file, in first-seen order."""
    files: dict[str, list[str]] = {}
    for node in ids:
        files.setdefault(node.split('::')[0], []).append(node)
    return list(files.values())


def facts(text: str) -> dict[str, str]:
    """``key=value`` lines after ``@@@ facts``."""
    _, _, tail = text.partition('@@@ facts')
    return dict(line.split('=', 1) for line in tail.splitlines() if '=' in line)


def pack(repo: Path, sha: str) -> str:
    """A pack of *sha*'s objects minus what the repo's remote-tracking refs already hold, base64 for a text stdin.

    READ-ONLY, and that is the point: ``git bundle`` takes NAMED refs only, so the bundle this replaced
    wrote a temporary ``refs/lab-ci/<sha>`` into the caller's checkout. ``pack-objects --revs --stdout``
    takes the commit and the exclusions on stdin and writes nothing; the CLUSTER indexes the pack into its
    cache and names the ref there (:func:`fetch_script`).
    """
    git = [_GIT, '-C', str(repo)]
    remotes = _door.run(
        [*git, 'for-each-ref', '--format=%(objectname)', 'refs/remotes'],
        capture_output=True,
        text=True,
        encoding='utf-8',
        check=True,
    ).stdout.split()
    revs = '\n'.join([sha, *(f'^{oid}' for oid in remotes)]) + '\n'
    done = _door.run(
        [*git, 'pack-objects', '--revs', '--stdout', '-q'], input=revs.encode('ascii'), capture_output=True, check=True
    )
    return base64.b64encode(done.stdout).decode('ascii')


#: How many lines of the collector's own output an empty-collection refusal quotes.
_COLLECT_TAIL: Final = 25


def nothing_collected(tree: str, collect: str, collected: str) -> str:
    """The refusal for a collection that yielded no id, CARRYING the collector's own last lines.

    An empty collection is almost always a failed one -- an import error in a conftest or a package the
    install did not provide -- and a refusal that only says "nothing collected" hides the one line that
    names the cause.
    """
    said = [line for line in collected.splitlines() if line.strip()][-_COLLECT_TAIL:]
    quoted = '\n'.join(f'  | {line}' for line in said) or '  | (the collector printed nothing)'
    return (
        f'no test was collected in {tree} with {collect!r} -- an empty run is not a pass. '
        f'The collector said:\n{quoted}\n'
        f"Remedy: fix the error above; an ImportError usually means the commit's "
        f'[tool.lab_commons.hpc] install does not install what the tests import.'
    )
