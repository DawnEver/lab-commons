"""IS A VENDOR TOOL REALLY THERE -- several sources, one verdict, with its evidence.

A tool is PRESENT on a host only when all four agree:

1. its executable is FOUND -- the managed tool root first, where the install door puts it
   (:mod:`lab_commons.tools`), a declared path (an environment variable the tool's own docs name), a
   standard install directory, the registry or ``PATH``. A tool the family installs through the door is
   absent when found only outside the managed root, its refusal naming the door
   (:class:`~lab_commons.compute.toolchecks.Unmanaged`);
2. its VERSION reads (the executable's file version, an install's version file, its install path, its
   package metadata) and meets what the serving repo declares ONCE for the family, in its ``pyproject.toml``
   ``[tool.lab_commons.tools]``: a FLOOR (``<tool> = {floor = "<version>", reason = "<why>"}``; ``below``
   only with its stated ``incompatible``), or ONE RELEASE with the reason only it serves
   (``<tool> = {exact = "<version>", reason = "<why>"}``), which refuses an older reading with its upgrade
   door and a newer one too, so the declaration moves deliberately. No pin unless a reason requires it
   (user ruling 2026-10-17 -- record, don't pin); the family's FEMM is such a reason (2026-11-25: only the
   newest FEMM 5). A tool with no declaration is present at any version that reads, and the version read is
   RECORDED in every run record (:func:`measured`), beside where it was found
   (:func:`located`). An install that states no version is absent, its
   refusal naming the door (:class:`~lab_commons.compute.toolchecks.VersionUnreadable`);
3. a SMOKE check passes -- the install is there and whole, read without launching it
   (:data:`~lab_commons.compute.toolchecks.CHECKS`);
4. no real unit on that tool has failed on this host since that smoke (:func:`demote`).

Each step leaves :class:`Evidence` (source, value, time), and the host card shows it
(:mod:`dev_lab.dev.forgehosts`): the card is the probe's reading, never a declaration. Seat counts
are the one thing a person declares (:mod:`lab_commons.box.machine`), because no probe can read a license.

A reading is CACHED for :data:`TTL` in
``tool-presence.json`` beside the machine file, with the requirement it was taken against. :func:`refresh`
re-probes what is due -- older than the TTL, demoted since its smoke, or taken against another requirement
-- and ``forge serve`` calls it once per tick; :func:`cached` only reads, and a reading past its TTL is
absent, so a host nobody refreshes stops claiming. A reading that is MERELY stale -- every clause passed,
only its age failed -- is not evidence of absence, so a unit about to run calls :func:`renew`, which
re-probes it in place (one probe per process, however many station threads ask) and admits on a pass.
All readers of the OS are module functions behind
:class:`~lab_commons.compute.toolchecks.Check` (:mod:`lab_commons.compute.toolchecks`), so a test passes fakes.
"""

from __future__ import annotations

import json
import re
import threading
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

from lab_commons import home
from lab_commons.compute.durable import durable_text, read_table
from lab_commons.compute.toolchecks import CHECKS, Check, ProbeCrashed, Unmanaged, VersionUnreadable

__all__ = [
    'EXACT_SHAPE',
    'TTL',
    'Evidence',
    'Presence',
    'Requirement',
    'cached',
    'declared_versions',
    'demote',
    'located',
    'measured',
    'probe',
    'refresh',
    'renew',
    'stale',
    'version_key',
]

#: How long one probe's reading holds before :func:`refresh` runs it again and :func:`cached` reads it absent.
TTL: Final = timedelta(hours=6)

#: What a declaration looks like, quoted by the refusal of any other shape: a floor, or one release.
SHAPE: Final = 'femm = {floor = "5.0", reason = "<why no lower version serves>"}'
EXACT_SHAPE: Final = 'femm = {exact = "5.0.20261112", reason = "<why only this release serves>"}'


@dataclass(frozen=True)
class Evidence:
    """One reading: which source said it, what it said, and when (ISO 8601, UTC)."""

    source: str
    value: str
    time: str


@dataclass(frozen=True)
class Presence:
    """One tool on this host: the verdict and every reading it rests on, in probe order."""

    tool: str
    present: bool
    evidence: tuple[Evidence, ...] = ()

    def row(self) -> dict[str, Any]:
        """The card's form: ``{present, evidence: [{source, value, time}, ...]}``."""
        return {'present': self.present, 'evidence': [asdict(one) for one in self.evidence]}

    @classmethod
    def of_row(cls, tool: str, row: Mapping[str, Any]) -> Presence:
        """The inverse of :meth:`row`."""
        return cls(tool, bool(row['present']), tuple(Evidence(**one) for one in row.get('evidence', ())))

    @property
    def version(self) -> str | None:
        """The version the probe READ, when the tool is present -- the one source a record states."""
        read = [e.value for e in self.evidence if e.source.startswith('version: ')]
        return read[-1] if self.present and read else None

    @property
    def location(self) -> Path | None:
        """Where the probe FOUND the tool's executable, when the tool is present -- the one source of its path."""
        found = [e.value for e in self.evidence if e.source.startswith('find: ')]
        return Path(found[-1]) if self.present and found else None


def located(presence: Mapping[str, Presence]) -> dict[str, Path]:
    """``{tool: where it was found}`` over every present tool: the one door a consumer reads an install path through."""
    return {tool: one.location for tool, one in sorted(presence.items()) if one.location is not None}


def measured(presence: Mapping[str, Presence]) -> dict[str, str]:
    """``{tool: the version read}`` over every present tool: what a run record states it ran against."""
    return {tool: one.version for tool, one in sorted(presence.items()) if one.version is not None}


# --- the requirement -----------------------------------------------------------------------------------


def version_key(text: str) -> tuple[tuple[int, int | str], ...] | None:
    """A printed version's ordering key, over its first token carrying a digit (``FEMM 5.0 (b7)`` -> ``5.0``).

    Digit runs compare as numbers and letter runs as text, so ``25.2.01zp`` >= ``25.2`` and ``R2025b`` >
    ``R2024b``; no token with a digit is ``None`` (unordered).
    """
    token = next((t for t in re.split(r'[^\w.]+', text) if re.search(r'\d', t)), None)
    if token is None:
        return None
    runs = re.findall(r'\d+|[a-z]+', token.lower().removeprefix('v'))
    return tuple((1, int(run)) if run.isdigit() else (0, run) for run in runs)


@dataclass(frozen=True)
class Requirement:
    """A declared FLOOR with its reason; an upper bound (*below*) only with its stated *incompatible*.

    *exact*: the floor is the ONE release allowed -- an older and a newer reading are both refused.
    """

    floor: str
    reason: str
    below: str | None = None
    incompatible: str = ''
    exact: bool = False

    def refusal(self, read: str) -> str | None:
        """Why *read* misses this requirement, naming the bound, its reason and its door; ``None`` when it meets it."""
        version, floor = version_key(read), version_key(self.floor)
        if version is None or floor is None:
            bound = 'the one release' if self.exact else 'the floor'
            return f'unordered: {read!r} against {bound} {self.floor} ({self.reason})'
        if self.exact and version != floor:
            allowed = f'{self.floor}, the one release allowed ({self.reason})'
            if version < floor:
                return f'older than {allowed}: upgrade to {self.floor}'
            return f'newer than {allowed}: move the [tool.lab_commons.tools] declaration to it once it is measured'
        if version < floor:
            return f'below the floor {self.floor} ({self.reason})'
        below = version_key(self.below) if self.below is not None else None
        if below is not None and not version < below:
            return f'not below {self.below} ({self.incompatible})'
        return None

    def text(self) -> str:
        """One line naming the bounds: what a cached reading was taken against."""
        if self.exact:
            return f'=={self.floor}'
        return f'>={self.floor}' + (f',<{self.below}' if self.below is not None else '')


def _well_formed(row: object) -> bool:
    if not isinstance(row, dict) or not all(isinstance(value, str) for value in row.values()):
        return False
    if 'exact' in row:
        return set(row) == {'exact', 'reason'} and bool(row['exact']) and bool(row['reason'])
    if not set(row) <= {'floor', 'reason', 'below', 'incompatible'}:
        return False
    return (
        bool(row.get('floor')) and bool(row.get('reason')) and bool(row.get('below')) == bool(row.get('incompatible'))
    )


def declared_versions(root: Path) -> dict[str, Requirement]:
    """The serving repo's ``[tool.lab_commons.tools]``: ``{tool: its floor, or its one release}``.

    Raises:
        ValueError: a bare version string (a pin with no reason), a floor or one release without its
            reason, one release beside a floor or bound, or an upper bound without its stated incompatibility.

    """
    manifest = root / 'pyproject.toml'
    if not manifest.is_file():
        return {}
    table = tomllib.loads(manifest.read_text(encoding='utf-8')).get('tool', {}).get('lab_commons', {}).get('tools', {})
    if bad := sorted(name for name, row in table.items() if not _well_formed(row)):
        msg = (
            f'{manifest} [tool.lab_commons.tools]: {bad} must each be a floor with its reason, {SHAPE} '
            f'(`below` only with `incompatible`), or one release with the reason only it serves, {EXACT_SHAPE}; '
            'a bare version string would pin with no reason, and a tool needing no floor is not declared'
        )
        raise ValueError(msg)
    return {
        name: Requirement(row['exact'], row['reason'], exact=True)
        if 'exact' in row
        else Requirement(row['floor'], row['reason'], row.get('below'), row.get('incompatible', ''))
        for name, row in table.items()
    }


# --- the verdict ---------------------------------------------------------------------------------------


#: How a tool's declared install home is read: ``tool -> home`` or ``None`` (:func:`declared_home`).
Homes = Callable[[str], Path | None]


def declared_home(tool: str) -> Path | None:
    """The install home this machine declares for *tool* (hosts-config ``[dev.vendors.<vendor>] home``), else ``None``.

    The ONE source of where a user-installed tool lives (:func:`lab_commons.tools.vendor.tool_home`); imported at
    call time because :mod:`lab_commons.tools` itself reads this module.
    """
    from lab_commons.tools.vendor import tool_home  # noqa: PLC0415 -- tools imports compute: resolved at call time

    return tool_home(tool)


def _find(tool: str, check: Check, home: Path | None, at: str) -> tuple[str, Path] | Evidence:
    """Step 1: under the declared *home* when the check reads one (no fallback masking a wrong home), else find."""
    if home is not None and check.within is not None:
        found = check.within(home)
        if found is None:
            looked = f' (looked for {" or ".join(check.home_layout)})' if check.home_layout else ''
            door = (
                f'correct [dev.vendors] home for {tool} in hosts-config to a directory holding '
                f'{"one of them" if looked else "it"}, then re-render the machine file'
            )
            return Evidence('find: declared home', f'nothing under the declared home {home}{looked}: {door}', at)
        return found
    try:
        found = check.find()
    except Unmanaged as refused:
        return Evidence('find', str(refused), at)
    return found if found is not None else Evidence('find', check.absent, at)


def probe(
    tool: str, check: Check, declared: Requirement | None, *, now: datetime, home: Path | None = None
) -> Presence:
    """Steps 1-3 for one tool, stopping at the first that fails; every reading becomes evidence.

    *home*: the install home this machine declares for *tool* (:func:`declared_home`); a check that reads one
    (``within``) looks there and only there.
    """
    at = now.isoformat()
    found = _find(tool, check, home, at)
    if isinstance(found, Evidence):
        return Presence(tool, present=False, evidence=(found,))
    source, path = found
    seen = [Evidence(f'find: {source}', str(path), at)]
    try:
        version = check.version(path)
    except VersionUnreadable as refused:
        return Presence(tool, present=False, evidence=(*seen, Evidence('version', str(refused), at)))
    if version is None:
        return Presence(tool, present=False, evidence=(*seen, Evidence('version', 'unreadable', at)))
    seen.append(Evidence(f'version: {version[0]}', version[1], at))
    if declared is not None and (why := declared.refusal(version[1])):
        return Presence(tool, present=False, evidence=(*seen, Evidence('version', why, at)))
    passed, detail = check.smoke(path)
    return Presence(
        tool, present=passed, evidence=(*seen, Evidence('smoke', f'{"passed" if passed else "FAILED"}: {detail}', at))
    )


def _state(path: Path | None) -> Path:
    return path or home.part('state') / 'tool-presence.json'


def _load(path: Path) -> dict[str, Any]:
    return read_table(path)


def _save(path: Path, state: Mapping[str, Any]) -> None:
    durable_text(path, json.dumps(state, indent=1))


def _required(requirement: Requirement | None) -> str:
    return requirement.text() if requirement is not None else 'any'


def _home(check: Check, home: Path | None) -> str | None:
    """The declared home a reading of *check* is taken under, as stored; ``None`` when the check reads none."""
    return str(home) if home is not None and check.within is not None else None


def _current(entry: Mapping[str, Any], required: str, home: str | None, now: datetime, ttl: timedelta) -> bool:
    """A reading still holds: inside its TTL, taken against today's requirement and declared home, no unit failed since.

    An entry with no ``required`` was written when a declaration was an exact pin; upgraded on read it is
    due, so the next refresh re-probes it against its floor (OLD-SHAPE-READER).
    """
    probed = datetime.fromisoformat(entry['probed'])
    failed = entry.get('failed')
    fresh = now - probed < ttl and entry.get('required') == required and entry.get('home') == home
    return fresh and (failed is None or datetime.fromisoformat(failed) < probed)


def _verdict(tool: str, entry: Mapping[str, Any], now: datetime, ttl: timedelta) -> Presence:
    one = Presence.of_row(tool, entry)
    if entry.get('failed') and datetime.fromisoformat(entry['failed']) >= datetime.fromisoformat(entry['probed']):
        return Presence(
            tool, present=False, evidence=(*one.evidence, Evidence('failure', entry.get('why', ''), entry['failed']))
        )
    if now - datetime.fromisoformat(entry['probed']) >= ttl:
        return Presence(
            tool, present=False, evidence=(*one.evidence, Evidence('ttl', f'older than {ttl}', now.isoformat()))
        )
    return one


def cached(
    *,
    checks: Mapping[str, Check] = CHECKS,
    state: Path | None = None,
    now: datetime | None = None,
    ttl: timedelta = TTL,
) -> dict[str, Presence]:
    """Every checked tool's last reading, read only: never probed is absent, and so is stale or demoted."""
    now = now or datetime.now(UTC)
    stored = _load(_state(state))
    return {
        tool: _verdict(tool, stored[tool], now, ttl)
        if tool in stored
        else Presence(tool, present=False, evidence=(Evidence('probe', 'never run on this host', now.isoformat()),))
        for tool in checks
    }


def refresh(
    versions: Mapping[str, Requirement],
    *,
    checks: Mapping[str, Check] = CHECKS,
    state: Path | None = None,
    now: datetime | None = None,
    ttl: timedelta = TTL,
    homes: Homes = declared_home,
) -> dict[str, Presence]:
    """Re-probe every tool whose reading is due against *versions*; then :func:`cached`.

    Due: missing, stale, demoted, or taken against another requirement or declared home (*homes*) than now.
    """
    now = now or datetime.now(UTC)
    path = _state(state)
    stored = _load(path)
    required = {tool: _required(versions.get(tool)) for tool in checks}
    where = {tool: homes(tool) if checks[tool].within is not None else None for tool in checks}
    held = {tool: _home(checks[tool], where[tool]) for tool in checks}
    due = [
        tool
        for tool in checks
        if tool not in stored or not _current(stored[tool], required[tool], held[tool], now, ttl)
    ]
    for tool in due:
        try:
            row = probe(tool, checks[tool], versions.get(tool), now=now, home=where[tool]).row()
        except ProbeCrashed:
            stored.pop(tool, None)  # the probe measured nothing: no reading, re-probed on the next refresh
            continue
        stored[tool] = {**row, 'probed': now.isoformat(), 'required': required[tool], 'home': held[tool]}
    if due:
        _save(path, stored)
    return cached(checks=checks, state=path, now=now, ttl=ttl)


#: One re-probe at a time in this process: a caller that waited re-reads the state the prober wrote.
_RENEWING: Final = threading.Lock()


def _requirement(required: str) -> Requirement | None:
    """The inverse of :meth:`Requirement.text` (``any``: none); a stored bound carries no reason, so it says so."""
    if required.startswith('=='):
        return Requirement(required.removeprefix('=='), 'as cached', exact=True)
    if not required.startswith('>='):
        return None
    floor, _, below = required.removeprefix('>=').partition(',<')
    return Requirement(floor, 'as cached', below or None, 'as cached' if below else '')


def stale(one: Presence) -> bool:
    """Absent ONLY because the reading aged past its TTL: every clause it records passed."""
    return not one.present and bool(one.evidence) and one.evidence[-1].source == 'ttl'


def renew(
    tool: str,
    *,
    checks: Mapping[str, Check] = CHECKS,
    state: Path | None = None,
    now: datetime | None = None,
    ttl: timedelta = TTL,
    homes: Homes = declared_home,
) -> Presence:
    """*tool*'s reading, re-probed in place when merely stale (:func:`stale`) or taken under another declared home.

    Re-probed against its stored floor and today's declared home (*homes*); a failed, demoted or never-taken
    reading under today's home is returned as it is: retaking those is :func:`refresh`'s.
    """
    path = _state(state)
    with _RENEWING:
        at = now or datetime.now(UTC)
        one = cached(checks={tool: checks[tool]}, state=path, now=at, ttl=ttl)[tool]
        stored = _load(path)
        if tool not in stored:
            return one
        home = homes(tool) if checks[tool].within is not None else None
        moved = stored[tool].get('home') != _home(checks[tool], home)
        if not moved and (not stale(one) or not stored[tool].get('present')):
            return one
        required = stored[tool].get('required', 'any')
        try:
            row = probe(tool, checks[tool], _requirement(required), now=at, home=home).row()
        except ProbeCrashed:
            return one  # the probe measured nothing: the stale reading stands, re-probed next time
        stored[tool] = {**row, 'probed': at.isoformat(), 'required': required, 'home': _home(checks[tool], home)}
        _save(path, stored)
        return cached(checks={tool: checks[tool]}, state=path, now=at, ttl=ttl)[tool]


def demote(tools: Sequence[str], why: str, *, state: Path | None = None, now: datetime | None = None) -> None:
    """A real unit on *tools* failed here: each is absent until :func:`refresh` sees its smoke pass again."""
    path = _state(state)
    stored = _load(path)
    at = (now or datetime.now(UTC)).isoformat()
    hit = [tool for tool in tools if tool in stored]
    for tool in hit:
        stored[tool] = {**stored[tool], 'failed': at, 'why': why}
    if hit:
        _save(path, stored)
