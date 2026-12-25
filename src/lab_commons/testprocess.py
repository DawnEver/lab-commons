"""TEST PROCESS -- a shared service refuses a test that does not declare it, whatever fixture was missed.

A fixture that replaces a service protects only the tests pytest runs with it. Measured 2026-12-25: test functions
called directly, without pytest, wrote 14 planted objects into the family's real store and started two vendor
programs. So the OWNER of a shared service asks :func:`require` before it writes to it or starts it: in a test
process the call is refused unless the running test declares the resource (:func:`declaring`, entered by the
consumer's autouse fixture with the test's resource markers).

A process is a test's when it has loaded ``pytest`` (every test module does, called directly or not) or was started
by a test (pytest's own ``PYTEST_CURRENT_TEST``, inherited: :class:`lab_commons.hostenv.Host`). Production is neither.
A declaration holds in its own process alone, so a process a test starts is refused.
"""

from __future__ import annotations

import contextlib
import sys
from contextvars import ContextVar
from typing import TYPE_CHECKING, Final

from lab_commons import hostenv

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator

__all__ = ['UndeclaredInTest', 'declaring', 'inside', 'require']

#: The resources the running test declares.
_DECLARED: Final[ContextVar[frozenset[str]]] = ContextVar('lab_commons_test_resources', default=frozenset())


class UndeclaredInTest(RuntimeError):
    """A test process reached for a shared service its test does not declare."""


def inside() -> bool:
    """Whether this process runs a test: it loaded ``pytest``, or a test started it."""
    return 'pytest' in sys.modules or bool(hostenv.context().current_test)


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
