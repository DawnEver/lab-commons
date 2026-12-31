"""TEST PROCESS -- a shared service refuses a test that does not declare it, whatever fixture was missed.

A fixture that replaces a service protects only the tests pytest runs with it. Measured 2026-12-25: test functions
called directly, without pytest, wrote 14 planted objects into the family's real store and started two vendor
programs. So the OWNER of a shared service asks :func:`require` before it writes to it or starts it: in a test
process the call is refused unless the running test declares the resource (:func:`declaring`, entered by the
consumer's autouse fixture with the test's resource markers).

A process is a test's when it has loaded a test module (:data:`_TEST_FILE`, run by pytest or called by hand) or was
started by a test (pytest's own ``PYTEST_CURRENT_TEST``, inherited: :class:`lab_commons.hostenv.Host`). Production is
neither. ``pytest`` itself says nothing: scipy 1.18 loads it through ``numpy.testing``, and an upload of a production
command was refused as a test's (2026-12-31).
A declaration holds in its own process alone, so a process a test starts is refused.
"""

from __future__ import annotations

import contextlib
import re
import sys
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Final

from lab_commons import hostenv

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator

__all__ = ['UndeclaredInTest', 'declaring', 'inside', 'require']

#: The file name of a test module, or of the ``conftest.py`` pytest loads before any.
_TEST_FILE: Final = re.compile(r'(?:test_.*|.*_test|conftest)\.py')
#: The resources the running test declares.
_DECLARED: Final[ContextVar[frozenset[str]]] = ContextVar('lab_commons_test_resources', default=frozenset())


class UndeclaredInTest(RuntimeError):
    """A test process reached for a shared service its test does not declare."""


def inside() -> bool:
    """Whether this process runs a test: it loaded a test module, or a test started it."""
    if hostenv.context().current_test:
        return True
    files = (getattr(module, '__file__', None) for module in tuple(sys.modules.values()))
    return any(isinstance(file, str) and _TEST_FILE.fullmatch(Path(file).name) for file in files)


@contextlib.contextmanager
def declaring(resources: Collection[str]) -> Iterator[None]:
    """The running test declares *resources* until the block ends."""
    token = _DECLARED.set(frozenset(resources))
    try:
        yield
    finally:
        _DECLARED.reset(token)


def require(resource: str, act: str) -> None:
    """Refuse *act* on *resource* in a test process whose test does not declare it; nothing outside one.

    Raises:
        UndeclaredInTest: naming the act, the resource and both doors.

    """
    if not inside() or resource in _DECLARED.get():
        return
    msg = (
        f'TEST-REACHES-A-SHARED-SERVICE: {act} needs {resource!r}, and the running test '
        f'({hostenv.context().current_test or "called without pytest"}) does not declare it. Door: run it through '
        f'`python -m dev_lab.dev.verify -- <path>`, whose fixtures replace the service; a test that needs the real '
        f'one carries the marker {resource!r}'
    )
    raise UndeclaredInTest(msg)
