"""Windows Job Object primitives: THE ONE HOME OF JOB OBJECT CODE IN THIS PACKAGE (stdlib ``ctypes`` only).

Two jobs are built from these: the launch door's OWNER job (:func:`own_tree`, every child of this process dies with
it) and the box's CLAIM job (:mod:`lab_commons.box._win`, a child sized to its claim). Both carry
``KILL_ON_JOB_CLOSE``: the kernel kills every process still in the job when its last handle closes, and the handle
closes when its holder dies for ANY reason -- a clean exit, a crash, ``TerminateProcess`` from a harness timeout.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from typing import Final

__all__ = [
    'EXTENDED_LIMIT',
    'LIMIT_BREAKAWAY_OK',
    'LIMIT_KILL_ON_JOB_CLOSE',
    'Basic',
    'Extended',
    'check',
    'kernel32',
    'own_tree',
    'set_info',
]

LIMIT_BREAKAWAY_OK: Final = 0x00000800
LIMIT_KILL_ON_JOB_CLOSE: Final = 0x00002000
EXTENDED_LIMIT: Final = 9


class Basic(ctypes.Structure):
    """``JOBOBJECT_BASIC_LIMIT_INFORMATION``."""

    _fields_ = (
        ('PerProcessUserTimeLimit', ctypes.c_int64),
        ('PerJobUserTimeLimit', ctypes.c_int64),
        ('LimitFlags', wintypes.DWORD),
        ('MinimumWorkingSetSize', ctypes.c_size_t),
        ('MaximumWorkingSetSize', ctypes.c_size_t),
        ('ActiveProcessLimit', wintypes.DWORD),
        ('Affinity', ctypes.c_size_t),
        ('PriorityClass', wintypes.DWORD),
        ('SchedulingClass', wintypes.DWORD),
    )


class Extended(ctypes.Structure):
    """``JOBOBJECT_EXTENDED_LIMIT_INFORMATION``."""

    _fields_ = (
        ('BasicLimitInformation', Basic),
        ('IoInfo', ctypes.c_uint64 * 6),
        ('ProcessMemoryLimit', ctypes.c_size_t),
        ('JobMemoryLimit', ctypes.c_size_t),
        ('PeakProcessMemoryUsed', ctypes.c_size_t),
        ('PeakJobMemoryUsed', ctypes.c_size_t),
    )


def kernel32() -> ctypes.WinDLL:
    """``kernel32`` with the handle-returning calls typed (a 64-bit handle is not an ``int``-sized default)."""
    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    return k32


def check(ok: object, what: str) -> None:
    """Raise the last Win32 error, naming *what* failed, when *ok* is false."""
    if not ok:
        raise OSError(ctypes.get_last_error(), f'{what} failed')


def set_info(k32: ctypes.WinDLL, job: int, info_class: int, info: ctypes.Structure, what: str) -> None:
    """``SetInformationJobObject`` on *job*, raising with *what* on failure."""
    check(k32.SetInformationJobObject(wintypes.HANDLE(job), info_class, ctypes.byref(info), ctypes.sizeof(info)), what)


def own_tree(*, breakaway: bool = True) -> int:
    """Put THIS process into a fresh ``KILL_ON_JOB_CLOSE`` job whose only handle it holds; the job's handle.

    Every child started afterwards -- by the door or by any other spawner, a grandchild too -- is born inside the job
    (membership is inherited atomically at creation, no window for an escape), and dies when this process does.
    ``BREAKAWAY_OK`` lets a child started with ``CREATE_BREAKAWAY_FROM_JOB`` (the door's ``outlive=True``) leave it.
    *breakaway* ``False`` withholds it: the tree door (``python -m lab_commons.launch``) owns a shell line whose MSYS
    or Cygwin shell starts EVERY child with that flag (MEASURED 2026-12-01, dev-lab #1222: both ``&``-forked runs of a
    ``bash -c`` line left a job that allowed it and outlived the door). The handle is not inheritable, so no child
    keeps the job alive. Nesting inside an outer job (a box claim, a test runner's job) is allowed by Windows 8
    and later.
    """
    k32 = kernel32()
    job = k32.CreateJobObjectW(None, None)
    check(job, 'launch: CreateJobObjectW')
    limits = Extended()
    limits.BasicLimitInformation.LimitFlags = LIMIT_KILL_ON_JOB_CLOSE | (LIMIT_BREAKAWAY_OK if breakaway else 0)
    set_info(k32, job, EXTENDED_LIMIT, limits, 'launch: owner job limits')
    check(
        k32.AssignProcessToJobObject(wintypes.HANDLE(job), wintypes.HANDLE(k32.GetCurrentProcess())),
        'launch: assign self to job',
    )
    return int(job)
