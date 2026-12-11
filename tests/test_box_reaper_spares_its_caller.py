"""The ledger's reaper never stops its own caller: a waiter reaping its own expired ticket is not an orphan to kill.

INCIDENT 2026-12-10 (forge-a1, restart counter 22662): ``dev-lab-supervise.service`` died of ``SIGKILL`` every ~11 s.
A systemd service's main process has parent 1 and leads its own session and group. Its supervision cycle queues
with ``queue_s=0`` (``SEAT_WAIT``), so by the first admission its own ticket is past its give-up; ``_reap`` found
that ticket's holder alive with parent 1 -- "orphaned" -- and ``kill_process_tree`` SIGKILLed the caller itself.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

from lab_commons.box import BOX_ENV

_PY = getattr(sys, '_base_executable', sys.executable)

#: A fake supervise: a session and group leader whose parent counts as dead (systemd's main process: parent 1),
#: holding its seat with no wait exactly as the supervision cycle does.
_SUPERVISE = textwrap.dedent("""
    from lab_commons.box import Capacity, NotAdmitted, hold
    from lab_commons.box import ledger
    from lab_commons.box.supply import Reading
    ledger.orphaned = lambda _pid, **_k: 'its parent 1 is dead'  # the systemd main process's fact
    cap = Capacity(cpu=4.0, mem_bytes=8 * 2**30, seats={'supervise_t': 1})
    seen = Reading(cores=4.0, idle_cores=4.0, total_bytes=8 * 2**30, available_bytes=8 * 2**30)
    try:
        with hold({'supervise_t': 1}, 60, 'supervision cycle', 0.0, key='supervise_t', capacity=cap,
                  read=lambda _p: seen):
            print('cycle ran', flush=True)
    except NotAdmitted as exc:
        print('skipped', exc, flush=True)
""")


def test_a_group_leader_whose_parent_is_init_survives_reaping_its_own_ticket(tmp_path: Path) -> None:
    env = {**os.environ, BOX_ENV: str(tmp_path / 'box.sqlite'), 'PYTHONPATH': os.pathsep.join(filter(None, sys.path))}
    done = subprocess.run(
        [_PY, '-c', _SUPERVISE], env=env, capture_output=True, text=True, timeout=120, start_new_session=True,
        check=False,
    )  # fmt: skip
    assert done.returncode == 0, f'the box killed its caller (returncode {done.returncode}): {done.stderr}'
    assert 'cycle ran' in done.stdout
