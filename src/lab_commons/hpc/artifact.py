"""A commit's ARTIFACT: ONE file per sha that a job at that commit runs from, never a checkout.

A job needs a runnable thing, not the repository: its env, the commit's ``source_roots`` and the paths it
declares it reads (``[tool.lab_commons.hpc] artifact_paths``, e.g. the cases a campaign evaluates). A test
run legitimately needs the whole tree and keeps ``<root>/runs/<sha>/tree`` (:mod:`lab_commons.hpc.tree`); a job
gets ``<root>/artifacts/<sha>.<suffix>`` and nothing else. Measured 2026-10-17 on Ada: a
tree plus an unpacked env per sha cost ~46 k files against a 2 M file quota.

THE FORMAT IS A DECLARED CHOICE (:data:`FORMATS`, ``[job] artifact``), because which one a cluster can run
is a fact of its compute nodes:

* ``tarball`` -- one gzip tar, unpacked into node-local ``$TMPDIR`` at task start (node scratch is outside the
  home's file quota). Needs only ``tar`` on the node.
* ``image`` -- an Apptainer/Singularity image. REFUSED BY NAME, for good (user ruling 2026-10-19, HPC phase 6
  closed): ``uv sync --frozen`` from the committed lock already makes the env reproducible, and Ada offers
  only singularity 3.8.5 as a module, so an image buys nothing a tarball does not and costs a second build.

THE BUILD LEAVES ONE FILE. It runs in ONE Slurm job of the grant (:func:`lab_commons.hpc.prep.in_job`, asking the
repo's ``prep``), never on the login node, in a scratch directory under ``$TMPDIR`` that is removed when it ends:
the commit is exported there (``git archive``, never a worktree) WITH every submodule at
the commit it pins (a path dependency may point into one), its env built there
with uv's cache there too (no resident build cache), the declared ``prepare`` steps run in it (a generated package
the commit ignores, :func:`lab_commons.hpc.shell.prepare_step`), and the members packed. Only a native build stays
keyed in ``<root>/native/<key>`` (with its ``cargo-target``), as for a test run: a Rust rebuild costs minutes,
and retention removes it once unreferenced. An artifact that exists is reused as is: a commit's artifact is
a function of the commit and its declaration.

Inside the artifact: ``env/`` (the venv), ``tree/<path>`` for every source root and declared path,
``native/`` when declared, ``PREPARE`` (:data:`PREPARE_RECORD`, only when ``prepare`` is declared), and
``activate.sh``, which exports the env relative to ``$ART`` -- the one place the artifact says how it is entered.
A job's task unpacks it, sources that file and runs in ``$ART/tree`` (:func:`enter_lines`), so a relative
``cases/...`` resolves as in a checkout.

THE TREE IS ATTESTED. ``MANIFEST`` lists the sha256 of every file under ``tree/`` (:data:`WRITE_MANIFEST`), its own
digest a fact of the build (``manifest=``). A task refuses an artifact whose tree does not match it, naming the
files, before it runs anything (:func:`enter_lines`); a build reuses an existing artifact only if it matches
(:func:`reuse_lines`), else remakes it -- so the data a job reads is the committed subtree at its sha.
"""

from __future__ import annotations

import shlex
from dataclasses import replace
from typing import TYPE_CHECKING, Final

from lab_commons.hpc.cluster import EXIT_CLEANUP, Runner
from lab_commons.hpc.layout import ARTIFACTS, REQUIRE_ROOT, UV_CACHE
from lab_commons.hpc.prep import JobUnfinished, PrepUnsatisfiable, in_job, native_ready
from lab_commons.hpc.shell import (
    BUILD_FAILED,
    RunSpec,
    cache_dir,
    export_submodules_script,
    facts,
    native_lines,
    prepare_step,
)
from lab_commons.hpc.tree import NotSubmitted, fetch

if TYPE_CHECKING:
    from lab_commons.hpc.builds import Builds, PrepAsk
    from lab_commons.hpc.grants import Grant

__all__ = [
    'DROP_GIT',
    'FORMATS',
    'IMAGE',
    'PREPARE_RECORD',
    'TARBALL',
    'ArtifactRefused',
    'artifact_path',
    'artifact_script',
    'build_artifact',
    'enter_lines',
    'require',
]

TARBALL: Final = 'tarball'
IMAGE: Final = 'image'

#: Each artifact format and why it is refused; an empty reason means it is built.
FORMATS: Final[dict[str, str]] = {
    TARBALL: '',
    IMAGE: (
        'an image artifact is not built (HPC phase 6 closed, 2026-10-19): uv sync --frozen from the committed '
        'lock already makes the env reproducible, and Ada offers only singularity 3.8.5 as a module '
        '(dev-lab docs-src/dev/hpc.md, artifacts); use artifact = "tarball"'
    ),
}

#: Each format's file suffix.
_SUFFIX: Final = {TARBALL: 'tar.gz'}

#: Lines of the build log a refusal quotes.
_LOG_TAIL: Final = 40

#: The file at an artifact's top a declared ``prepare`` leaves: one ``PREPARE_LINE`` with code 0 and a newline per
#: step, in order. Absent means the commit declared no ``prepare``.
PREPARE_RECORD: Final = 'PREPARE'


#: Run in the pack: a data checkout a ``prepare`` step made brings its ``.git``, history and remote URLs no job reads.
DROP_GIT: Final = 'find tree -name .git -prune -exec rm -rf {} +'


class ArtifactRefused(ValueError):
    """The declared artifact format is unknown, or cannot be built yet; the message names why."""


def require(fmt: str) -> None:
    """Refuse *fmt* when it is not a format, or one :data:`FORMATS` refuses."""
    if fmt not in FORMATS:
        msg = f'artifact = {fmt!r} is not a format; the formats are {", ".join(sorted(FORMATS))}'
        raise ArtifactRefused(msg)
    if FORMATS[fmt]:
        raise ArtifactRefused(FORMATS[fmt])


def artifact_path(sha: str, fmt: str = TARBALL) -> str:
    """The one file of *sha*'s artifact, under the account layout's artifacts (:mod:`lab_commons.hpc.layout`)."""
    require(fmt)
    return f'{ARTIFACTS}/{sha}.{_SUFFIX[fmt]}'


def artifact_script(spec: RunSpec, fmt: str = TARBALL) -> str:
    """Build *spec*'s artifact into its one file unless it exists; print ``@@@ facts`` with ``artifact=``."""
    target, builds, cache = artifact_path(spec.sha, fmt), spec.builds, cache_dir(spec.repo_url)
    if not builds.install:
        msg = 'an artifact needs the declared install (lab_commons.hpc.builds.builds_at)'
        raise ValueError(msg)
    python = f' --python {shlex.quote(spec.python)}' if spec.python else ''
    members = ' '.join(
        shlex.quote(p.rstrip('/')) for p in dict.fromkeys((*builds.source_roots, *builds.artifact_paths))
    )
    path = _pythonpath(builds, '$ART/tree', '$ART/native')
    install = '\n'.join([
        f'uv venv -q{python} "$E"',
        'export VIRTUAL_ENV="$E" PATH="$E/bin:$PATH" UV_PROJECT_ENVIRONMENT="$E"',
        builds.install,
    ])  # fmt: skip
    lines = [
        'set -eo pipefail',
        REQUIRE_ROOT,
        f'A={target}',
        *reuse_lines(),
        'if [ ! -s "$A" ]; then',
        f'  mkdir -p {ARTIFACTS}',
        '  S=$(mktemp -d "${TMPDIR:-/tmp}/lab-ci-artifact.XXXXXX"); trap \'rm -rf "$S"\' EXIT',
        f'  mkdir -p "$S/tree" "$S/pack/tree" && git -C {cache} archive {spec.sha} | tar -x -C "$S/tree"',
        '  cd "$S/tree"',
        *export_submodules_script(spec.repo_url, cache, spec.sha),
        f'  export E="$S/pack/env" UV_CACHE_DIR={UV_CACHE} UV_LINK_MODE=copy',
        f'  if ! bash -eo pipefail -c {shlex.quote(install)} > "$S/build.log" 2>&1; then',
        f'    echo "{BUILD_FAILED} env"; tail -n {_LOG_TAIL} "$S/build.log"; exit 0',
        '  fi',
        f'  [ -x "$E/bin/python" ] || {{ echo "{BUILD_FAILED} no bin/python in the env"; exit 0; }}',
    ]
    if builds.native_key:
        lines += [f'  {line}' for line in native_lines(builds, '"$S/native-check.log"')]
        lines += ['  cp -a "$N" "$S/pack/native"']
    pythonpath = _pythonpath(builds, '$S/tree', '$N')
    record = f'"$S/pack/{PREPARE_RECORD}"'
    lines += [
        f'  {line}'
        for line in prepare_step(builds, tree='"$S/tree"', pythonpath=pythonpath, log='"$S/prepare"', record=record)
    ]
    lines += [
        f'  for p in {members}; do mkdir -p "$S/pack/tree/$(dirname "$p")"; cp -a "$S/tree/$p" "$S/pack/tree/$p"; done',
        f'  (cd "$S/pack" && {DROP_GIT})',
        (
            '  printf \'%s\\n\' \'export VIRTUAL_ENV="$ART/env" PATH="$ART/env/bin:$PATH" '
            f'PYTHONPATH="{path}${{PYTHONPATH:+:$PYTHONPATH}}"\' > "$S/pack/activate.sh"'
        ),
        f'  (cd "$S/pack" && {WRITE_MANIFEST})',
        *(f'  {line}' for line in STORE_PACK),
        'fi',
        *_FACT_LINES,
    ]
    return '\n'.join(lines)


#: Write the pack ``$S/pack`` to a file of this job's own and give it the name ``$A`` whole, unless another build did
#: so first. Two builds of one commit shared ``$A.part`` (2026-12-31, Ada): one lost the file it was to rename, and the
#: tarball both had written into unpacked nowhere.
STORE_PACK: Final = (
    'P="$A.${SLURM_JOB_ID:-$$}.part"; trap \'rm -rf "$S" "$P"\' EXIT',
    'tar -czf "$P" -C "$S/pack" .',
    'mv -n "$P" "$A" || [ -s "$A" ]',
)

#: What a standing ``$A`` says of itself, read back by :func:`~lab_commons.hpc.shell.facts`.
_FACT_LINES: Final = (
    'echo "@@@ facts"',
    'echo "artifact=$A"',
    'echo "manifest=$(tar -xzOf "$A" ./MANIFEST | sha256sum | cut -d" " -f1)"',
)


def _standing_script(sha: str, fmt: str) -> str:
    """The facts of *sha*'s artifact when it stands and matches its manifest; else nothing, and it is gone."""
    lines = [REQUIRE_ROOT, f'A={artifact_path(sha, fmt)}', *reuse_lines(), 'if [ -s "$A" ]; then', *_FACT_LINES, 'fi']
    return '\n'.join(lines)


def _pythonpath(builds: Builds, tree: str, native: str) -> str:
    """The source roots under *tree*, then *native* when the commit has one: the head of the job's ``PYTHONPATH``."""
    return ':'.join(
        [f'{tree}/{root.rstrip("/")}' for root in builds.source_roots] + ([native] if builds.native_key else [])
    )


#: The memory an artifact's job asks when its native stands: it installs an environment and packs it. Measured 4.6 GiB
#: (2027-01-02), where the declared 64 GiB, a whole native compile's, waited hours for an account's memory limit.
PACK_MEM_GB: Final = 16.0


def _ask(spec: RunSpec, run: Runner) -> PrepAsk:
    """What *spec*'s artifact job asks: the declared build's, or :data:`PACK_MEM_GB` when nothing is to compile."""
    declared = spec.builds.prep
    if not native_ready(run, spec.builds.native_key):
        return declared
    return replace(declared, mem_gb=min(declared.mem_gb, PACK_MEM_GB))


def build_artifact(spec: RunSpec, run: Runner, grant: Grant, fmt: str = TARBALL) -> str:
    """Make *spec*'s commit's artifact exist on *grant*'s home; the path of its one file.

    The login node fetches the commit and looks whether the artifact stands; a missing one is built in a job of *grant*
    this waits for. Two callers of one commit share that job.

    Raises:
        NotSubmitted: a missing need, an unfetchable commit, or a build that failed or still waits for a node -- no
            job of the caller's own was submitted.

    """
    fetch(spec, run, grant.name)
    built = run(_standing_script(spec.sha, fmt), None)
    if '@@@ facts' not in built:
        try:
            built = in_job(
                artifact_script(spec, fmt),
                run,
                grant,
                name=f'artifact-{spec.sha[:12]}',
                ask=_ask(spec, run),
                native_key=spec.builds.native_key,
            )
        except (JobUnfinished, PrepUnsatisfiable) as why:
            msg = f'the artifact for {spec.sha[:12]} is not built: {why}'
            raise NotSubmitted(msg) from why
    if BUILD_FAILED in built:
        tail = built.split(BUILD_FAILED, 1)[1].strip()
        msg = f'the artifact for {spec.sha[:12]} failed to build on {grant.name}; {tail}'
        raise NotSubmitted(msg)
    if '@@@ facts' not in built:
        last = built.strip().splitlines()[-1:] or ['(empty)']
        msg = (
            f'the artifact for {spec.sha[:12]} is not built yet: the shared job artifact-{spec.sha[:12]} on '
            f'{grant.name} gave neither its facts nor {BUILD_FAILED} (last line: {last[0]}); run the same command '
            'again once that job ends'
        )
        raise NotSubmitted(msg)
    return facts(built)['artifact']


#: Run in a pack directory: ``MANIFEST`` lists the sha256 of every file under ``tree/`` (sorted, ``./``-relative).
WRITE_MANIFEST: Final = '(cd tree && find . -type f -print0 | LC_ALL=C sort -z | xargs -0 -r sha256sum) > MANIFEST'
_ART: Final = '"$ART"'
_V: Final = '"$V"'


def check_manifest(where: str) -> str:
    """Shell true when the unpacked pack at *where* matches its ``MANIFEST``; what differs is left in ``$bad``."""
    return f'bad=$(cd {where}/tree 2>&1 && sha256sum -c --quiet ../MANIFEST 2>&1) && [ -s {where}/MANIFEST ]'


def reuse_lines() -> tuple[str, ...]:
    """Keep an existing ``$A`` only if its tree matches its MANIFEST; else remove it, so the build remakes it."""
    return (
        'if [ -s "$A" ]; then',
        '  V=$(mktemp -d "${TMPDIR:-/tmp}/lab-ci-verify.XXXXXX")',
        f'  if ! {{ tar -xzf "$A" -C "$V" ./MANIFEST ./tree 2>/dev/null && {check_manifest(_V)}; }}',
        '  then echo "artifact $A does not match its MANIFEST, rebuilding: $bad" >&2; rm -f "$A"; fi',
        '  rm -rf "$V"',
        'fi',
    )


def enter_lines(sha: str, fmt: str = TARBALL, python: str = 'python') -> tuple[str, ...]:
    """The task-script lines that unpack *sha*'s artifact into node-local scratch and enter it.

    The env's *python* is resolved to its ABSOLUTE path into ``$LAB_PYTHON`` right after ``activate.sh``, before
    the job's own ``setup`` runs: a ``module load`` there can put another Python first on ``PATH`` (v1 #705, job
    8671525: EasyBuild's 3.11, "No module named lab_commons" in every shard). A missing one fails fast, by name.

    An artifact that does not unpack is said with tar's first words and what its volume has free, in Slurm's own log
    too: the task's log lies on that same volume, and on a full one only tar's last line got through (2026-12-27).
    Its words are read to their end: a reader that stops after two lines ends the script itself under ``pipefail``,
    before it says anything (measured 2026-12-29: 14 of 14 tasks of one node ended within 7 s, every log empty).

    The scratch's removal JOINS the task script's exit cleanup (:data:`~lab_commons.hpc.cluster.EXIT_CLEANUP`)
    instead of setting a trap: a trap here would replace the one that keeps a failed task's tail.
    """
    return (
        'ART="${TMPDIR:-/tmp}/lab-artifact-${SLURM_JOB_ID}"',
        f'{EXIT_CLEANUP}="${{{EXIT_CLEANUP}:-:}}; rm -rf \\"\\$ART\\""',
        f'bad=$(mkdir -p "$ART" 2>&1 && tar -xzf {artifact_path(sha, fmt)} -C "$ART" 2>&1) || {{',
        f'  said="artifact {sha} did not unpack into $ART: $(printf %s "$bad" | sed -n 1,2p | tr "\\n" " ")"',
        '  free() { df "$1" "${ART%/*}" 2>&1 | tail -n 1 || true; }',
        '  said="$said-- that volume: $(free -hP); its inodes: $(free -iP)"',
        '  echo "$said" >> "${SLURM_LOG:-/dev/null}"; echo "$said" >&2 || true; exit 3',
        '}',
        f'{check_manifest(_ART)} || {{ echo "artifact {sha} does not match its MANIFEST: $bad" >&2; exit 3; }}',
        '. "$ART/activate.sh"',
        (
            f'LAB_PYTHON="$(command -v {shlex.quote(python)})" || {{ echo "{python} is not on the artifact env\'s '
            'PATH after activate.sh: set [job] python to the env\'s interpreter name" >&2; exit 3; }'
        ),
        'cd "$ART/tree"',
    )
