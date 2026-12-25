"""TEST PROCESS -- a shared service refuses a test that does not declare it, whatever fixture was missed.

A fixture that replaces a service protects only the tests pytest runs with it. Measured 2026-12-25: test functions
called directly, without pytest, wrote 14 planted objects into the family's real store and started two vendor
programs. So the OWNER of a shared service asks :func:`require` before it writes to it or starts it: in a test
process the call is refused unless the running test declares the resource (:func:`declaring`, entered by the
consumer's autouse fixture with the test's resource markers).

A process is a test's when it has loaded ``pytest`` (every test module does, called directly or not) or was started
by one (``PYTEST_CURRENT_TEST`` and the declaration are both inherited). Production loads neither.
"""

from __future__ import annotations

import contextlib
import os
import sys
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Collection, Iterator

__all__ = ['DECLARED_ENV', 'UndeclaredInTest', 'declaring', 'inside', 'require']

#: The resources the running test declares, comma-separated: an environment variable, so its children inherit it.
DECLARED_ENV: Final = 'LAB_COMMONS_TEST_RESOURCES'
_CURRENT: Final = 'PYTEST_CURRENT_TEST'


class UndeclaredInTest(RuntimeError):
    """A test process reached for a shared service its test does not declare."""


def inside() -> bool:
    """Whether this process runs a test: it loaded ``pytest``, or a test started it."""
    return 'pytest' in sys.modules or _CURRENT in os.environ


@contextlib.contextmanager
def declaring(resources: Collection[str]) -> Iterator[None]:
    """The running test declares *resources*, for this process and the ones it starts, until the block ends."""
    before = os.environ.get(DECLARED_ENV)
    os.environ[DECLARED_ENV] = ','.join(sorted(resources))
    try:
        yield
    finally:
        if before is None:
            os.environ.pop(DECLARED_ENV, None)
        else:
            os.environ[DECLARED_ENV] = before


def require(resource: str, act: str) -> None:
    """Refuse *act* on *resource* in a test process whose test does not declare it; nothing outside one.

    Raises:
        UndeclaredInTest: naming the act, the resource and both doors.

    """
    if not inside() or resource in os.environ.get(DECLARED_ENV, '').split(','):
        return
    msg = (
        f'TEST-REACHES-A-SHARED-SERVICE: {act} needs {resource!r}, and the running test '
        f'({os.environ.get(_CURRENT, "called without pytest")}) does not declare it. Door: run the test through '
        f'`python -m dev_lab.dev.verify -- <path>`, whose fixtures replace the service; a test that needs the real '
        f'one carries the marker {resource!r}'
    )
    raise UndeclaredInTest(msg)
