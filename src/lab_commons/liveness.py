"""Whether a recorded pid is STILL the process that was recorded.

THE TWO INCIDENTS THIS MODULE SITS BETWEEN, one day apart, pointing in OPPOSITE directions. Both
were real, both were measured, and any liveness test that adopts either one wholesale re-opens the
other.

* **2026-09-02 -- pid reuse.** consumer-a's ``scripts/gate/lock.py`` was written as an
  argument AGAINST recording a pid at all: a dead holder's pid was recycled by an unrelated ``cmd``
  process, the recorded number answered ALIVE, and every gate on the box was refused by a holder
  that had exited. Its remedy was a kernel byte-range lock, which the OS drops however the process
  ends and which therefore has no stale state to be wrong about.
* **2026-09-03 -- a job outliving its driver.** ``lab_commons.resources`` recorded ``os.getpid()``,
  the PYTHON CLIENT's id. A client gave up, its ``finally`` released the seat, and the vendor
  executable ran on for another hour with six live processes still eating the box. Its remedy was
  :class:`~lab_commons.dimensions.JobHandle` -- move the claim onto the JOB, which means recording a
  pid that is NOT this interpreter's. A kernel fd lock structurally cannot express that: the fd
  dies with the interpreter.

So the record must name a pid, and a pid is not an identity. THE DISCRIMINATOR IS THE CREATION
TIME. ``GetProcessTimes`` gives a process's creation FILETIME, which the OS never recycles with the
number: a pid whose creation stamp differs from the recorded one is a DIFFERENT process, whatever
the process table says about the number. That is the kernel fact ``lock.py`` was defending,
expressed as one record field and one comparison, and it leaves the outliving-exe case working.

THE UNKNOWN DIRECTION IS "STILL HELD", everywhere, and it is the same conservative direction
:func:`lab_commons.proc.descendants` already takes with the same stamp. A stamp that cannot be read
-- off Windows, or on a process this user may not open -- CANNOT DISPROVE the identity, so it does
not. Freeing a seat wrongly is the over-subscription the whole mechanism exists to prevent; refusing
one wrongly costs a wait. Only a stamp that is READ and DISAGREES is evidence, and only that frees
a seat.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping

from lab_commons.proc import _creation_time, _process_rows, pid_alive

__all__ = ['CreationClock', 'Lineage', 'creation_stamp', 'gone_from', 'lineage', 'orphaned', 'still_the_same_process']

#: A process's ancestors, nearest first, each as ``(pid, creation stamp)``: plain data a later look refutes.
Lineage = tuple[tuple[int, int | None], ...]

#: ``{pid: (image, parent pid)}``, one snapshot of the process table (:func:`lab_commons.proc._process_rows`).
Rows = Mapping[int, tuple[str, int]]

#: The ancestors :func:`lineage` records at most: a chain deeper than this is a cycle a recycled pid forged.
_DEEPEST = 64

#: Reads a pid's creation stamp, or ``None`` when it cannot. Injected wherever the comparison is
#: driven, so pid REUSE can be planted and the REAL guard called on a box that will not recycle a
#: pid to order -- and so the property is testable off Windows, where no stamp exists to compare.
CreationClock = Callable[[int], int | None]


def creation_stamp(pid: int) -> int | None:
    """*pid*'s creation FILETIME, or ``None`` when this box cannot say.

    The default :data:`CreationClock`. It is a thin name over
    :func:`lab_commons.proc._creation_time` rather than a second reader: ONE syscall wrapper, used
    both to refute a parent edge in :func:`~lab_commons.proc.descendants` and to refute an identity
    here, because two readers of one kernel fact drift on the first fix applied to either.
    """
    return _creation_time(pid)


def still_the_same_process(
    pid: int,
    created: int | None,
    *,
    alive: Callable[[int], bool] = pid_alive,
    clock: CreationClock = creation_stamp,
) -> bool:
    """Is *pid* running AND still the process whose creation stamp was *created*?

    Three answers, and the middle one is the whole point:

    * the pid is not in the process table -- gone, whatever else is true;
    * the pid is there and a stamp READ NOW DISAGREES with *created* -- a different process wearing
      a recycled number, which is the 2026-09-02 incident and is reported GONE;
    * anything else -- alive. That covers a record written before this field existed
      (``created is None``), a box whose stamps cannot be read (``clock`` returns ``None``), and the
      ordinary agreeing case. All three are "cannot disprove", and cannot-disprove is HELD.

    Args:
        pid: the operating-system process id the record names.
        created: the creation stamp recorded BESIDE that pid, or ``None`` if none was.
        alive: the process-table probe. Injected for the same reason as *clock*.
        clock: reads the stamp of the pid AS IT IS NOW, for comparison against *created*.

    Returns:
        ``True`` when the recorded job must still be treated as holding whatever it held.

    """
    if not alive(pid):
        return False
    if created is None:
        return True
    now = clock(pid)
    return now is None or now == created


def _younger(parent: int | None, child: int | None) -> bool:
    """Whether a parent stamp READ later than its child's: the recorded parent's number names another process now."""
    return parent is not None and child is not None and parent > child


def orphaned(pid: int, *, rows: Rows | None = None, clock: CreationClock = creation_stamp) -> str | None:
    """Why *pid*'s parent no longer exists -- dead, init, or a recycled number -- or ``None`` while it lives.

    A child cannot predate its parent, so a parent stamp later than the child's is a different process wearing the
    number (the dev-lab #1222 incident: ``stoprun`` was handed such a pid). An unreadable table or stamp proves
    nothing and answers ``None``.
    """
    rows = _process_rows() if rows is None else rows
    if rows is None or pid not in rows:
        return None
    ppid = rows[pid][1]
    if ppid <= 1 or ppid not in rows:
        return f'its parent {ppid} is dead'
    if _younger(clock(ppid), clock(pid)):
        return f'its parent {ppid} is a recycled pid'
    return None


def lineage(pid: int, *, rows: Rows | None = None, clock: CreationClock = creation_stamp) -> Lineage:
    """*pid*'s ancestors now, nearest first, up to the first whose parent is gone, recycled or unreadable.

    Each ancestor is recorded as (pid, creation stamp) and judged later by both. One whose stamp cannot be read
    (a service such as ``WmiPrvSE.exe`` that an unprivileged caller cannot open) cannot be judged by identity:
    ``pid_alive`` cannot open it either and would call it gone, refusing every wait (WS5, 2026-12-04), so the
    walk ends below it.

    Recorded when a process starts to wait, so :func:`gone_from` can later tell that a process which started it
    has ended: its tree lost its root, and nobody awaits what it was waiting to run.
    """
    rows = _process_rows() if rows is None else rows
    chain: list[tuple[int, int | None]] = []
    child, stamp = pid, clock(pid)
    while rows is not None and child in rows and len(chain) < _DEEPEST:
        parent = rows[child][1]
        if parent <= 1 or parent not in rows or any(parent == seen for seen, _ in chain):
            break
        born = clock(parent)
        if born is None or _younger(born, stamp):
            break
        chain.append((parent, born))
        child, stamp = parent, born
    return tuple(chain)


def gone_from(
    line: Lineage, *, alive: Callable[[int], bool] = pid_alive, clock: CreationClock = creation_stamp
) -> int | None:
    """The nearest ancestor of *line* that is no longer the process recorded, or ``None`` while all are."""
    return next((pid for pid, born in line if not still_the_same_process(pid, born, alive=alive, clock=clock)), None)
