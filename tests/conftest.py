"""Every test reserves on a box of its own: the box ledger file is under the test's ``tmp_path``.

A test that falls through to the default root shares the HOST's live seats (a sibling's verdict, a
stranger's directory on a cluster node) and its result then depends on who else is on the box. A
test that means the default root says so with ``monkeypatch.delenv``. The machine config and the
machine home are the test's own for the same reason: a finished run LEARNS into the home's state
(:mod:`lab_commons.compute.learned`), and a shared table made one test's peaks another's plan.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Final

import pytest

from lab_commons.box import BOX_ENV, CPU_ENV, INSIDE_ENV
from lab_commons.box.devices import Devices
from lab_commons.config import CONFIG_ENV, config_path
from lab_commons.headroom import Floor
from lab_commons.hostenv import HOME_ENV

#: The machine file this session would read before any test isolates it, for a test that reads the LIVE family.
_LIVE_MACHINE_FILE: Final = config_path()


@pytest.fixture
def live_machine_file(monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the machine file back at the one this session started with (the test keeps its own box and home)."""
    monkeypatch.setenv(CONFIG_ENV, str(_LIVE_MACHINE_FILE))
    return _LIVE_MACHINE_FILE


@pytest.fixture(autouse=True)
def _a_box_of_its_own(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(BOX_ENV, str(tmp_path / 'lab-commons-box' / 'box.sqlite'))
    # The machine file lives beside tmp_path, never in it: a test that lists its tmp_path sees only its own files.
    monkeypatch.setenv(CONFIG_ENV, str(tmp_path_factory.mktemp('lab-commons-machine') / 'config.toml'))
    monkeypatch.setenv(HOME_ENV, str(tmp_path / 'machine-home'))
    monkeypatch.delenv(INSIDE_ENV, raising=False)  # the verify running these tests is boxed; a test is not
    monkeypatch.delenv(CPU_ENV, raising=False)


@pytest.fixture(autouse=True)
def _a_box_without_devices(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test is decided by the GPUs or NPUs of the host it runs on: a device test builds its own reading."""
    monkeypatch.setattr('lab_commons.box.demand.read_devices', Devices)
    monkeypatch.setattr('lab_commons.box.supply.read_devices', Devices)


@pytest.fixture(autouse=True)
def _a_box_without_a_disk_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test is decided by the free space of the host it runs on: a disk test plants its own floor and volume.

    A process the test starts (``subprocess``, a spawned ``multiprocessing`` worker) never sees the monkeypatch,
    so the test's own machine file -- the one :data:`CONFIG_ENV` names, inherited by every child -- declares
    the smallest floor too. Without it a child on a hosted runner with under 50 GiB free was refused at once.
    """
    monkeypatch.setattr('lab_commons.box.ledger.free_floor', lambda: Floor(bytes=0))
    machine = Path(os.environ[CONFIG_ENV])
    machine.write_text('[storage]\nfree_floor = "1 B"\n', encoding='utf-8')


#: Git and Git Credential Manager never ask a person: a fake forge host once popped a GCM dialog on a
#: workstation. ``credential.interactive=never`` rides as command-level config, so it survives a test's
#: own ``GIT_CONFIG_GLOBAL``. It rides in ``GIT_CONFIG_PARAMETERS`` (what ``git -c`` itself exports), never
#: the numbered ``GIT_CONFIG_COUNT`` set: a test that plants its own numbered set would otherwise have its
#: ``KEY_0`` completed by ours (``git-env-repair``'s poison arm went quietly harmless).
#: No askpass is set: git consults askpass BEFORE ``GIT_TERMINAL_PROMPT``,
#: and an ``echo`` askpass would ANSWER a prompt with a fake credential instead of refusing it.
NO_PROMPT: Final = {
    'GIT_TERMINAL_PROMPT': '0',
    'GCM_INTERACTIVE': 'never',
    'GIT_CONFIG_PARAMETERS': "'credential.interactive'='never'",
}
ASKPASS: Final = ('GIT_ASKPASS', 'SSH_ASKPASS')


@pytest.fixture(autouse=True)
def _git_never_prompts(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in NO_PROMPT.items():
        monkeypatch.setenv(name, value)
    for name in ASKPASS:
        monkeypatch.delenv(name, raising=False)
