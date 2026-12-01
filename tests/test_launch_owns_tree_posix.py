"""THE PARENT OWNS THE TREE, POSIX half: a terminated parent kills the process group its door child leads.

The planting helpers are :mod:`test_launch_owns_tree`'s; this file is the Linux part's (``SIGTERM`` is caught there,
a ``SIGKILL`` cannot be and is the reaper's).
"""

from __future__ import annotations

import os
import signal
from pathlib import Path

import pytest
from test_launch_owns_tree import _alive_after, _plant, _stop

pytestmark = pytest.mark.linux


def test_a_parent_terminated_kills_its_group(tmp_path: Path) -> None:
    parent, tree = _plant(tmp_path, 'own')
    os.kill(parent.pid, signal.SIGTERM)
    survivors = _alive_after(tree)
    _stop(parent, survivors)
    assert survivors == [], f'children outlived a terminated parent: {survivors}'
