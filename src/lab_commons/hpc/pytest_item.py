"""One remote-run item on a compute node: run a group of pytest node ids, STREAM each one's outcome.

STANDALONE AND STDLIB-ONLY ON PURPOSE. :mod:`lab_commons.hpc.run` ships this file's TEXT to the
cluster (``<root>/serve/bin/lab_ci_pytest_item.py``) and the array task imports it from there inside the tested
tree's own venv -- so the code that runs is the one this checkout wrote, whatever version of
``lab_commons`` the tested project happens to pin. It imports nothing from ``lab_commons``.

THE SAME FILE IS THE PYTEST PLUGIN. :func:`run` starts ``pytest -p lab_ci_pytest_item``; the hook below
appends one JSON line per test phase to the ROUND's stream file the moment pytest reports it, and
:func:`run` appends a closing ``done`` line (exit code, wall seconds, peak RSS). A shard Slurm kills for
time or memory therefore leaves every test it FINISHED on disk; an item without its ``done`` line is
UNFINISHED and is re-run, never assumed. Measured on a real cluster (a downstream run, 2026-10-09):
23 of 99 shards were killed at the wall limit, and the end-of-shard results file they never wrote took
13751 ids down with them as ``lost`` -- finished ones included.

THE ID IS PYTEST'S OWN ``nodeid``, NOT A JUNIT RE-MANGLING. The junit file this replaced was keyed on
``(classname, name)``, and pytest-xdist's ``--dist loadgroup`` appends ``@<group>`` to a grouped test's id
inside its workers -- measured on the same run: ``name="test_unknown_attribute_raises_attribute_error
@group_0"`` matched no collected id, and 8786 tests that RAN were recorded ``missing``. The run
asks for ``-n 0`` when xdist is installed (an item has one CPU; an xdist worker is a second interpreter
importing the whole tree again, per file, for nothing), and :func:`canonical` strips a suffix that still
arrives.

EACH TEST'S OWN PEAK. The kernel keeps one high-water mark a process, so a process of many tests taught its worst
test's memory to all of them. The plugin sets the mark back at each test's start (``/proc/self/clear_refs``) and writes
what it reached at the test's end; what stood before is on the start line, since the reset also lowers the peak
``wait4`` reports: :func:`read_stream` folds the process's peak from all of them.

ONE FILE PER ROUND, NOT TWO PER ITEM (``runs/*/streams`` measured 600-1000 files per sha, 2026-10-17; GPFS
counts files against a quota). Every item of a round appends to ``.lab-ci/<tag>.jsonl``, each line tagged
``"item": <index>`` and written by ONE ``O_APPEND`` write -- whole lines from many nodes interleave, they do
not tear. An attempt opens with ``{"item": i, "begin": ...}``, so a restarted item reads its last attempt
only (:func:`split_streams`); its id list goes to node-local scratch. OLD-SHAPE-READER: a round
submitted before the change (``.lab-ci/<tag>/<i>.jsonl``, one file per item) is upgraded one way -- its
manifest by :func:`run` (the new runner appends to the round file), what it already wrote by
:func:`tagged` (``@@@ <i>.jsonl`` sections) -- and nothing writes that shape any more.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import IO, Any, Final, Protocol, cast

if sys.platform != 'win32':
    import resource

__all__ = [
    'DECIDED',
    'IDS_ENV',
    'ITEM_ENV',
    'MANY_FILE_HEADER',
    'NOT_APPLICABLE_LINE',
    'NOT_APPLICABLE_MARKER',
    'STREAM_ENV',
    'TEMP_PREFIX',
    'badness',
    'canonical',
    'declared_resources',
    'entry_of',
    'item_argv',
    'judged',
    'pytest_collection_modifyitems',
    'pytest_configure',
    'pytest_runtest_logfinish',
    'pytest_runtest_logreport',
    'pytest_runtest_logstart',
    'read_stream',
    'run',
    'split_streams',
    'tagged',
]

#: The environment variable naming the round's stream file the plugin appends to.
STREAM_ENV = 'LAB_CI_STREAM'

#: The environment variable naming the item's index in its round -- every line it appends carries it.
ITEM_ENV = 'LAB_CI_ITEM'

#: The environment variable naming a JSON list of the node ids to keep -- selection is by id, not by argv.
IDS_ENV = 'LAB_CI_IDS'

#: The statuses that are a conclusion about the test: :class:`lab_commons.outcomes.Status`'s DECIDED family,
#: restated by token because this file imports nothing (``tests/test_hpc_pytest_mapping.py`` pins the two equal).
DECIDED: Final = frozenset({'ok', 'rejected', 'not_applicable'})

#: :data:`lab_commons.temp.TEMP_PREFIX`, restated for the same reason (``tests/test_hpc_pytest_mapping.py`` pins it).
TEMP_PREFIX: Final = 'dev-lab-'

#: The marker DECLARING that a test may not apply here: a skip of a test carrying it is ``not_applicable``.
NOT_APPLICABLE_MARKER: Final = 'not_applicable'

#: Its registration line (``markers`` ini value), so a run under --strict-markers knows it.
NOT_APPLICABLE_LINE: Final = f'{NOT_APPLICABLE_MARKER}(reason): a skip of this test is NOT_APPLICABLE'

#: The resource markers the tested repo declares (``[tool.lab_commons.tests] resources``,
#: :mod:`lab_commons.hpc.needsets`): a skip of a test carrying one is ``unavailable``. Bound at configure.
_RESOURCES: set[str] = set()

#: The longest text kept of a reason, an expected failure and a failure alike: what was compared or refused, never
#: the traceback -- a 3000-red run is triaged from the record. A skip or xfail without its reason is an unexplained
#: hole (measured 2026-10-10: 1127 empty skip reasons), a crash line alone names a place (2026-12-23: 45 of 227 reds
#: shared ONE assertion line), and at 300 an expected failure lost the cause its run met (2026-12-26).
_SAID_CHARS = 800

#: THE marker of a failure SUBJECT line (``failure-subject: <subject>``): a ratchet test names each concrete
#: subject of its red on one, and a failed phase's record keeps every such line, untruncated, after its crash
#: line -- so a merge can tell a NEW subject inside a test already red on the base. Declared here, the layer
#: that writes the record; ``dev_lab.dev.failprint`` imports it.
SUBJECT_PREFIX: Final = 'failure-subject: '

#: The crash text pytest-timeout writes; the strict-xpass prefix pytest writes.
_TIMEOUT: Final = 'Timeout >'
_STRICT_XPASS: Final = '[XPASS(strict)]'


class _Report(Protocol):
    """What the hook reads of pytest's ``TestReport`` -- pytest itself is not imported here."""

    nodeid: str
    when: str
    outcome: str
    duration: float
    longrepr: object
    #: The test's keywords: its markers' names among them.
    keywords: Mapping[str, object]
    #: The xfail's reason -- pytest sets it ONLY on an xfail's or xpass's report (:func:`_wasxfail`).
    wasxfail: object


class _Crash(Protocol):
    message: str


class _Crashed(Protocol):
    """What is read of pytest's representation of a failure."""

    reprcrash: _Crash


def _wasxfail(report: _Report) -> str | None:
    """The report's xfail reason; ``None`` when pytest set none, its absence being an AttributeError."""
    try:
        return str(report.wasxfail or '')
    except AttributeError:
        return None


def declared_resources(pyproject: Path) -> frozenset[str]:
    """The resource markers *pyproject* declares; none when it is absent or declares none."""
    if not pyproject.is_file():
        return frozenset()
    table = tomllib.loads(pyproject.read_text(encoding='utf-8')).get('tool', {}).get('lab_commons', {})
    return frozenset(table.get('tests', {}).get('resources', []))


def _cell(
    status: str, kind: str = '', text: str = '', expected: str = '', why: str = '', *, lines: Collection[str] = ()
) -> dict[str, Any]:
    """A plain test cell (:class:`lab_commons.hpc.testcells.TestCell`'s plain form), spelled by token.

    The reason text is cut to :data:`_SAID_CHARS`; each of *lines* follows it on its own line, never cut.
    """
    plain: dict[str, Any] = {'status': status}
    if kind:
        plain['reason'] = {'kind': kind, 'text': '\n'.join([text[:_SAID_CHARS], *lines])}
    if expected:
        plain['expectation'] = {'status': expected, 'why': (why or 'xfail')[:_SAID_CHARS]}
    return plain


def judged(report: _Report, resources: Collection[str]) -> dict[str, Any] | None:
    """THE PYTEST MAPPING: one phase report's plain test cell; ``None`` when the phase decides nothing.

    passed call -> ``ok``; failed call -> ``rejected``/assertion; failed setup or teardown -> ``error``; a
    ``Timeout >`` failure (pytest-timeout) -> ``timeout``; xfail / xpass -> ``rejected`` / ``ok`` under an
    expectation of ``rejected``. A SKIP is mapped by the MARKER that declares it: a declared resource
    marker (*resources*) -> ``unavailable``, ``not_applicable`` -> ``not_applicable``; a skip with
    neither is REFUSED by name -- ``rejected``/xfail_not_skip (XFAIL-NOT-SKIP: a known failure carries
    its residual, a skip carries nothing). A passing setup or teardown says nothing.
    """
    if report.outcome == 'skipped':
        return _skipped(report, resources)
    if report.outcome == 'failed':
        return _failed(report)
    if report.when != 'call':
        return None
    why = _wasxfail(report)
    if why is not None:  # a non-strict xpass
        return _cell('ok', expected='rejected', why=why)
    return _cell('ok')


def _skipped(report: _Report, resources: Collection[str]) -> dict[str, Any]:
    """A skipped phase: an xfail, or a skip mapped by the marker declaring it (:func:`judged`)."""
    if _xfailed(report):
        why = _wasxfail(report) or ''
        cell = _cell('rejected', 'expected', why or _why(report.longrepr), 'rejected', why)
        if raised := _raised(report.longrepr):
            cell['expectation']['raised'] = raised
        return cell
    reason = _skip_reason(report)
    if any(name in report.keywords for name in resources):
        return _cell('unavailable', 'resource', reason)
    if NOT_APPLICABLE_MARKER in report.keywords:
        return _cell('not_applicable', 'not_applicable', reason)
    refused = (
        f'XFAIL-NOT-SKIP: a skip with no resource marker and no not_applicable(...) is refused: {reason}; '
        'door: declare the resource marker the skip waits on, mark it @pytest.mark.not_applicable(<reason>) '
        'when the case cannot apply, or branch on the capability instead of skipping '
        '(docs-src/dev/migrate.md, dev-lab)'
    )
    return _cell('rejected', 'xfail_not_skip', refused)


def _failed(report: _Report) -> dict[str, Any]:
    """A failed phase: a timeout, a strict xpass, a failed call, or a setup/teardown error (:func:`judged`)."""
    text = str(report.longrepr or '')
    lines = [*_said(text), *subject_lines_of(text)]
    if _TIMEOUT in text:
        return _cell('timeout', 'timeout', _why(report.longrepr), lines=lines)
    if text.startswith(_STRICT_XPASS):
        return _cell('ok', expected='rejected', why=text.removeprefix(_STRICT_XPASS).strip())
    if report.when == 'call':
        return _cell('rejected', 'assertion', _why(report.longrepr), lines=lines)
    return _cell('error', report.when, _why(report.longrepr), lines=lines)


def subject_lines_of(text: str) -> list[str]:
    """Every distinct :data:`SUBJECT_PREFIX` line of *text*, in order, pytest's ``E`` gutter stripped."""
    found: dict[str, None] = {}
    marker = SUBJECT_PREFIX.strip()
    for line in text.splitlines():
        bare = line.strip().removeprefix('E ').strip()
        if bare.startswith(marker) and (subject := bare.removeprefix(marker).strip()):
            found[f'{SUBJECT_PREFIX}{subject}'] = None
    return list(found)


def _said(text: str) -> list[str]:
    """The error's words above the reason (:func:`_why`) as ONE line, without pytest's ``E`` gutter and the subjects."""
    marker = SUBJECT_PREFIX.strip()
    words = [line[1:].strip() for line in text.rstrip().splitlines()[:-1] if line.startswith('E ')]
    said = ' | '.join(word for word in words if word and not word.startswith(marker))
    return [said[:_SAID_CHARS]] if said else []


def badness(plain: Mapping[str, Any]) -> int:
    """0 for a DECIDED miss, 1 for no answer, 2 for an answer as declared -- the worst phase is the test's."""
    status = str(plain['status'])
    if status not in DECIDED:
        return 1
    expected = (plain.get('expectation') or {}).get('status', 'ok')
    return 2 if status in (expected, 'not_applicable') else 0


class _Item(Protocol):
    nodeid: str


class _Config(Protocol):
    hook: Any


def pytest_collection_modifyitems(config: _Config, items: list[_Item]) -> None:
    """Keep only the item's ids -- the FILES go on the command line, this hook picks the ids out of them.

    The ids are NOT passed as arguments: pytest cannot parse every id it prints
    back (a ``::`` or an escaped non-ASCII character inside a parameter), and one it cannot parse aborts the
    whole file with ``no tests ran``.
    """
    source = os.environ.get(IDS_ENV)
    if not source:
        return
    keep = set(json.loads(Path(source).read_text(encoding='utf-8')))
    chosen = [item for item in items if item.nodeid in keep]
    dropped = [item for item in items if item.nodeid not in keep]
    if dropped:
        config.hook.pytest_deselected(items=dropped)
    items[:] = chosen


def _xfailed(report: _Report) -> bool:
    """A skip carries pytest's ``(path, line, reason)`` tuple; an xfail carries the failure it expected."""
    return report.outcome == 'skipped' and not isinstance(report.longrepr, tuple)


def _raised(longrepr: object) -> str:
    """The class of the failure pytest represents, its module left off; ``''`` for a repr that names none."""
    try:
        said = str(cast('_Crashed', longrepr).reprcrash.message)
    except AttributeError:
        return ''
    name = said.split(':', 1)[0].strip().rsplit('.', 1)[-1]
    return name if name.isidentifier() else ''


def _why(longrepr: object) -> str:
    """The crash line of a failed phase: the repr's last non-empty line (pytest ends it ``path:line: Error``)."""
    lines = [line.strip() for line in str(longrepr).splitlines() if line.strip()]
    return lines[-1][:_SAID_CHARS] if lines else ''


def _skip_reason(report: _Report) -> str:
    """A skip's own reason, out of pytest's ``(path, line, reason)``."""
    longrepr = report.longrepr
    return str(longrepr[-1]).removeprefix('Skipped: ') if isinstance(longrepr, tuple) else str(longrepr or '')


#: The stream this process appends to, BOUND ONCE when the plugin loads -- the RUN's, never a test's.
#: Read per append until 2026-10-12, when two tests that set ``LAB_CI_STREAM`` themselves sent their own
#: outcomes to their own stream and the cluster run recorded them ``missing``.
_TARGET: Final = os.environ.get(STREAM_ENV)
_ITEM: Final = os.environ.get(ITEM_ENV)


def _write(target: str, item: int, entry: dict[str, Any]) -> None:
    """Append *entry* tagged with *item* as ONE write: lines of a round's items interleave whole."""
    line = (json.dumps({'item': item, **entry}) + '\n').encode('utf-8')
    # os.open, not pathlib: a test that fakes os.name makes Path() spell a Windows path on the cluster
    fd = os.open(target, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


def _append(entry: dict[str, Any]) -> None:
    if _TARGET and _ITEM is not None:
        _write(_TARGET, int(_ITEM), entry)


class _Configured(Protocol):
    """What :func:`pytest_configure` reads of pytest's ``Config``."""

    rootpath: Path

    def addinivalue_line(self, name: str, line: str) -> None:
        """Append *line* to the ini value *name*."""


def pytest_configure(config: _Configured) -> None:
    """Register ``not_applicable`` and bind the tested repo's declared resource markers."""
    config.addinivalue_line('markers', NOT_APPLICABLE_LINE)
    _RESOURCES.update(declared_resources(Path(config.rootpath) / 'pyproject.toml'))


class _Marker(Protocol):
    args: tuple[object, ...]
    kwargs: Mapping[str, object]


class _Marked(Protocol):
    nodeid: str

    def get_closest_marker(self, name: str) -> _Marker | None:
        """The nearest marker named *name*, or ``None``."""


class _Collected(Protocol):
    items: list[_Marked]


def declared_timeout(item: _Marked) -> float | None:
    """The seconds a test's own ``@pytest.mark.timeout`` declares; ``None`` when it declares none."""
    marker = item.get_closest_marker('timeout')
    if marker is None:
        return None
    value = marker.args[0] if marker.args else marker.kwargs.get('timeout')
    return float(value) if isinstance(value, int | float) and value > 0 else None


def pytest_collection_finish(session: _Collected) -> None:
    """Append the DECLARED timeouts of the selected ids -- possibly none: the line also marks the launch over.

    The outer wall never cuts a test below its own timeout, and no wall runs before this line (:class:`_Watch`).
    """
    _append({'declared': {item.nodeid: s for item in session.items if (s := declared_timeout(item)) is not None}})


#: Where Linux gives this process's memory; ``5`` written to ``clear_refs`` sets the mark (``VmHWM``) back to now.
_STATUS: Final = '/proc/self/status'
_CLEAR_REFS: Final = '/proc/self/clear_refs'


class _Mark:
    """The process's memory mark, a test at a time; every read is ``None`` where the OS cannot set it back."""

    def __init__(self) -> None:
        self.kept = False
        self.children = 0

    def start(self) -> float | None:
        """Set the mark back; the MB it stood at."""
        before = _mark_mb()
        self.kept = before is not None and _set_mark_back()
        self.children = _children()[0]
        return before if self.kept else None

    def end(self) -> float | None:
        """The MB reached since :meth:`start`: this process's, or its largest child's when one ended meanwhile.

        The children's mark cannot be set back, so a test that starts a program is held to the largest so far.
        """
        own = _mark_mb() if self.kept else None
        ended, largest = _children()
        return own if own is None or ended == self.children else max(own, largest)


def _mark_mb() -> float | None:
    """``VmHWM`` of this process in MB; read by ``os.open``, which no test that fakes ``open`` or ``os.name`` bends."""
    try:
        fd = os.open(_STATUS, os.O_RDONLY)
    except OSError:
        return None
    try:
        text = os.read(fd, 1 << 16).decode('ascii', 'replace')
    finally:
        os.close(fd)
    line = next((one for one in text.splitlines() if one.startswith('VmHWM:')), None)
    return None if line is None else round(int(line.split()[1]) / 1024, 1)


def _set_mark_back() -> bool:
    try:
        fd = os.open(_CLEAR_REFS, os.O_WRONLY)
    except OSError:
        return False
    try:
        os.write(fd, b'5')
    except OSError:
        return False
    finally:
        os.close(fd)
    return True


def _children() -> tuple[int, float]:
    """``(page faults, largest peak in MB)`` of the children that ended: the faults grow with each one."""
    if sys.platform == 'win32':
        return 0, 0.0
    used = resource.getrusage(resource.RUSAGE_CHILDREN)
    return used.ru_minflt + used.ru_majflt, round(used.ru_maxrss / 1024, 1)


_MARK: Final = _Mark()


def pytest_runtest_logstart(nodeid: str) -> None:
    """Append a START line before the test's setup, so an exit before its outcome still names the id it hit."""
    before = _MARK.start()
    _append({'start': nodeid} if before is None else {'start': nodeid, 'before_mb': before})


def pytest_runtest_logfinish(nodeid: str) -> None:
    """Append what the test's own phases reached in memory, where the OS says (:class:`_Mark`)."""
    if (peak := _MARK.end()) is not None:
        _append({'end': nodeid, 'peak_mb': peak})


def entry_of(report: _Report, resources: Collection[str] = ()) -> dict[str, Any] | None:
    """The stream line one phase report contributes -- its id, seconds and plain test cell; ``None`` for nothing."""
    plain = judged(report, resources)
    if plain is None:
        return None
    return {'id': report.nodeid, 's': round(report.duration, 3), **plain}


def pytest_runtest_logreport(report: _Report) -> None:
    """Append this phase's cell to the stream at once, so a kill a moment later keeps it."""
    if (entry := entry_of(report, _RESOURCES)) is not None:
        _append(entry)


def canonical(node: str, expected: set[str]) -> str:
    """*node* as collected: an xdist ``@<group>`` suffix is dropped when what precedes it is an expected id."""
    if node in expected:
        return node
    head, at, _ = node.rpartition('@')
    return head if at and head in expected else node


#: How bad each word of a RETIRED stream line (``{"id", "outcome": "passed"|..., "why"}``) was -- a round in
#: flight across the change; :func:`lab_commons.hpc.records.fold` upgrades its words into cells.
_RETIRED_BADNESS: Final = {'failed': 0, 'error': 1}


def _line_badness(line: Mapping[str, Any]) -> int:
    if 'status' in line:
        return badness(line)
    return _RETIRED_BADNESS.get(str(line['outcome']), 2)


def _reached(line: Mapping[str, Any], peaks: dict[str, float], expected: set[str]) -> None:
    """Take a test's own peak from its end line; under ``''`` the most the process held outside any test."""
    if 'end' in line:
        peaks[canonical(line['end'], expected)] = float(line['peak_mb'])
    elif 'before_mb' in line:
        peaks[''] = max(peaks[''], float(line['before_mb']))


def read_stream(text: str, node_ids: list[str]) -> dict[str, Any]:
    """Fold one item's stream into ``{cells, seconds, peaks, done, started}``.

    ``cells`` holds only the ids the stream reports, each its worst phase's line (:func:`badness`; the first
    of equals): a plain test cell, or -- OLD-SHAPE-READER, a round in flight across the change -- a
    retired ``{"outcome", "why"}`` line. ``seconds`` sums their phases; ``peaks`` is the MB each ended test reached
    itself, where its node could say; ``done`` is the closing record, its peak never under a test's, or
    ``None`` when the item never closed -- then every id it did not report is still owed a run. ``started`` is
    the last id the plugin STARTED -- the one in flight if the process exited before its cell.
    """
    expected = set(node_ids)
    cells: dict[str, dict[str, Any]] = {}
    seconds: dict[str, float] = {}
    peaks: dict[str, float] = {'': 0.0}
    done = None
    started = None
    for raw in text.splitlines():
        try:
            line = json.loads(raw)
        except json.JSONDecodeError:
            continue  # the half-written last line of a killed task
        if 'done' in line:
            done = line
            continue
        if 'start' in line:
            started = canonical(line['start'], expected)
        _reached(line, peaks, expected)
        if 'id' not in line:  # a ``declared`` line feeds the wall, not the cells
            continue
        node = canonical(line['id'], expected)
        if node not in expected:
            continue
        plain = {k: v for k, v in line.items() if k not in ('id', 's', 'item')}
        if node not in cells or _line_badness(plain) < _line_badness(cells[node]):
            cells[node] = plain
        if 's' in line:  # a wall kill's cell carries none: the bound it hit is no measurement of the test
            seconds[node] = round(seconds.get(node, 0.0) + float(line['s']), 3)
    if done is not None and done.get('peak_mb') is not None:
        done = {**done, 'peak_mb': max(float(done['peak_mb']), *peaks.values())}
    peaks = {node: mb for node, mb in peaks.items() if node in expected}
    return {'cells': cells, 'seconds': seconds, 'peaks': peaks, 'done': done, 'started': started}


#: The header of one item's section in the retired many-file listing (one ``<i>.jsonl`` per item).
MANY_FILE_HEADER: Final = '@@@ '


def tagged(text: str) -> list[dict[str, Any]]:
    """*text*'s stream lines as tagged entries, the retired ``@@@ <i>.jsonl`` sections upgraded on the way.

    A line that is no JSON object -- the half-written last line of a killed task -- is dropped.
    """
    entries: list[dict[str, Any]] = []
    section: int | None = None
    for raw in text.splitlines():
        if raw.startswith(MANY_FILE_HEADER) and raw.endswith('.jsonl'):
            section = int(raw[len(MANY_FILE_HEADER) : -len('.jsonl')])
            continue
        try:
            line = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(line, dict):
            continue
        if 'item' not in line and 'round' not in line:
            if section is None:
                continue
            line = {'item': section, **line}
        entries.append(line)
    return entries


def split_streams(text: str, tag: str) -> dict[int, str]:
    """Each item's stream of round *tag* out of one round's *text*: its last attempt's lines.

    A ``{"round": ...}`` header (a kept file, :func:`lab_commons.hpc.records.kept_text`) naming another round
    makes what follows it no stream of this one.
    """
    streams: dict[int, list[str]] = {}
    ours = True
    for line in tagged(text):
        if 'round' in line:
            ours = line['round'] == tag
        elif ours and 'begin' in line:
            streams[int(line['item'])] = []
        elif ours:
            streams.setdefault(int(line['item']), []).append(json.dumps(line))
    return {index: '\n'.join(lines) for index, lines in streams.items()}


def _poll(proc: subprocess.Popen[bytes]) -> tuple[int, float | None] | None:
    """Exit code and peak RSS in MB once the child has exited (``wait4`` where the OS has it), else ``None``."""
    if sys.platform == 'win32':
        rc = proc.poll()
        return None if rc is None else (rc, None)
    pid, status, usage = os.wait4(proc.pid, os.WNOHANG)
    if pid == 0:
        return None
    proc.returncode = os.waitstatus_to_exitcode(status)
    return proc.returncode, round(usage.ru_maxrss / 1024, 1)  # Linux reports KiB


def _launch(argv: list[str], env: dict[str, str], out: IO[bytes]) -> subprocess.Popen[bytes]:
    """Start pytest as the leader of its own process group, so a kill takes every child it spawned."""
    group = {} if sys.platform == 'win32' else {'start_new_session': True}
    return subprocess.Popen(argv, stdout=out, stderr=subprocess.STDOUT, env=env, **group)


def _kill_tree(proc: subprocess.Popen[bytes]) -> None:
    """Kill *proc* and every process under it; one already gone is no error."""
    if sys.platform == 'win32':
        taskkill = ['taskkill', '/F', '/T', '/PID', str(proc.pid)]
        subprocess.run(taskkill, capture_output=True, check=False)
    else:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()


#: Seconds between two looks at the stream while a test runs: the slack a wall kill lands within.
_POLL_S: Final = 0.5


class _Watch:
    """THE PER-TEST WALL, enforced from outside pytest: reads this item's new stream lines as they land.

    The clock of a test starts at its START line and runs until the next one, so a hung teardown is the
    test's own. THE LAUNCH (interpreter start, imports, collection) IS NO TEST'S TIME, and no wall runs over it:
    a wall is a test's measured duration, and the timeouts the tests declare are unknown until collection
    ends -- measured 2026-11-04 on a loaded workstation, pytest took 4-7 s to collect one file, so every
    wall test's item was killed at launch (a 1 s wall cut a test declaring 30 s before its ``declared`` line
    could raise it). From that line until the first START the clock is the launch's, bounded by the largest
    wall of the ids still owed; a hung import is left to the scheduler's own limit. pytest-timeout cannot do
    this: it lives inside the interpreter a C loop holds (measured on Ada: 20 h at 100% CPU, a verdict held
    4 h under a 21 h Slurm limit).
    """

    def __init__(self, target: str, index: int, ids: list[str], walls: Mapping[str, float]) -> None:
        self.target, self.index, self.expected, self.walls = target, index, set(ids), dict(walls)
        self.offset = os.stat(target).st_size  # noqa: PTH116 -- os, not pathlib: see _write
        self.reported: set[str] = set()
        self.inflight: str | None = None
        self.collected = False
        self.since = time.monotonic()

    def launched(self) -> None:
        self.inflight, self.collected, self.since = None, False, time.monotonic()

    def _read(self) -> None:
        fd = os.open(self.target, os.O_RDONLY)
        try:
            os.lseek(fd, self.offset, os.SEEK_SET)
            chunk = b''
            while block := os.read(fd, 1 << 16):
                chunk += block
        finally:
            os.close(fd)
        whole = chunk[: chunk.rfind(b'\n') + 1]  # a line still being written waits for the next look
        self.offset += len(whole)
        for raw in whole.decode('utf-8', 'replace').splitlines():
            try:
                line = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(line, dict) or line.get('item') != self.index:
                continue
            if 'declared' in line:  # a test's own timeout raises its wall, never lowers it
                for node, seconds in line['declared'].items():
                    key = canonical(node, self.expected)
                    self.walls[key] = max(float(self.walls.get(key, 0.0)), float(seconds))
                self.collected, self.since = True, time.monotonic()
            elif 'start' in line:
                self.inflight, self.since = canonical(line['start'], self.expected), time.monotonic()
            elif 'id' in line:
                self.reported.add(canonical(line['id'], self.expected))

    def overdue(self, owed: list[str]) -> tuple[list[str], float] | None:
        """The ids a kill now names, and the bound they passed; ``None`` while every clock is within its wall."""
        self._read()
        if not self.collected:
            return None
        if self.inflight is not None and self.inflight in self.walls:
            culprits, bound = [self.inflight], float(self.walls[self.inflight])
        else:
            culprits = [n for n in owed if n not in self.reported]
            bound = max((float(self.walls[n]) for n in culprits if n in self.walls), default=0.0)
        if not bound or time.monotonic() - self.since <= bound:
            return None
        return culprits, bound


def _timed_out(target: str, index: int, node: str, bound: float) -> None:
    """Record *node* as a TIMEOUT cell, its reason naming the bound -- and no seconds (:func:`read_stream`).

    ``bound_s`` is what the test is now known to take at least (:func:`lab_commons.hpc.records.fold`).
    """
    reason = f'timeout after {bound:g}s (per-test wall; process tree killed)'
    cell = {'id': node, 'status': 'timeout', 'reason': {'kind': 'timeout', 'text': reason}, 'bound_s': bound}
    _write(target, index, cell)


def _supervise(
    item: dict[str, Any], ids: list[str], target: str, index: int, *, env: dict[str, str], out: IO[bytes]
) -> tuple[int, float | None]:
    """Run *ids*; a test past its wall is killed with its process tree, recorded, and the rest run on."""
    walls: Mapping[str, float] = item.get('walls') or {}
    watch = _Watch(target, index, ids, walls)
    owed, rc, peak = list(ids), 0, None
    while owed:
        files = list(dict.fromkeys(node.split('::', maxsplit=1)[0] for node in owed))
        Path(env[IDS_ENV]).write_text(json.dumps(owed), encoding='utf-8')
        proc = _launch(item_argv(item, files), env, out)
        watch.launched()
        while (ended := _poll(proc)) is None:
            if walls and (hit := watch.overdue(owed)) is not None:
                _kill_tree(proc)
                culprits, bound = hit
                for node in culprits:
                    _timed_out(target, index, node, bound)
                watch.overdue([])  # take in what the killed run wrote before it died
                owed = [n for n in owed if n not in watch.reported and n not in culprits]
                ended = (1, None)  # a test failed -- pytest's own code, not a signal Slurm sent
                break
            time.sleep(_POLL_S)
        else:
            owed = []
        rc = ended[0]
        peak = ended[1] if peak is None else max(peak, ended[1] or 0.0)
    return rc, peak


def item_argv(item: dict[str, Any], files: list[str]) -> list[str]:
    """The pytest command for *item*: this file as the plugin, serial, and ``--timeout`` when its scope declares one."""
    serial = ['-n', '0'] if importlib.util.find_spec('xdist') else []
    ceiling = ['--timeout', str(item['timeout_s'])] if item.get('timeout_s') else []
    plugin = Path(__file__).stem
    return [sys.executable, '-m', 'pytest', '-p', 'no:cacheprovider', '-p', plugin, '-q', *serial, *ceiling, *files]


def _upgraded(item: dict[str, Any]) -> tuple[Path, int]:
    """The round file and index of *item*; a manifest of the retired ``<tag>/<i>.jsonl`` shape, upgraded."""
    stream = Path(item['stream'])
    if 'item' in item:
        return stream, int(item['item'])
    return stream.parent.with_suffix('.jsonl'), int(stream.stem)


def run(item: dict[str, Any]) -> dict[str, Any]:
    """Run ``item['ids']`` streaming to its round's file; the folded stream plus the output's tail."""
    ids = list(item['ids'])
    stream, index = _upgraded(item)
    stream.parent.mkdir(parents=True, exist_ok=True)
    target = str(stream.resolve())
    _write(target, index, {'begin': time.time()})
    start = time.monotonic()
    with (  # node-local, never GPFS
        tempfile.TemporaryDirectory(prefix=TEMP_PREFIX) as scratch,
        tempfile.TemporaryFile(prefix=TEMP_PREFIX) as out,
    ):
        chosen = Path(scratch) / 'ids.json'
        env = {**os.environ, STREAM_ENV: target, ITEM_ENV: str(index), IDS_ENV: str(chosen)}
        rc, peak = _supervise(item, ids, target, index, env=env, out=out)
        out.seek(0)
        tail = out.read().decode('utf-8', 'replace').strip().splitlines()[-20:]
    _write(target, index, {'done': rc, 'wall': round(time.monotonic() - start, 3), 'peak_mb': peak})
    mine = split_streams(stream.read_text(encoding='utf-8'), '').get(index, '')
    return {**read_stream(mine, ids), 'tail': '\n'.join(tail)}
