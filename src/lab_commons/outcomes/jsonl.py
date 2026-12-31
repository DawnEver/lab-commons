"""Read an append-only JSONL file whose writer may have been killed mid-append.

Every line the writer completes ends in a newline, written together with the line. So an
UNTERMINATED tail is the one signature a kill leaves: it is dropped and reported (``torn``), and
:attr:`JsonlRead.good_bytes` says where the next append must start. A terminated line that does not
parse has lines after it or was committed damaged -- that is not a crash signature, and reading past
it would present a record with a hole as whole, so it is refused with :class:`TornRecord`.

Several processes may append to one file: :func:`append_lines` writes what it is given in ONE write under an
exclusive OS lock, so two appends never interleave into a split line.
"""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Final

__all__ = ['JsonlRead', 'TornRecord', 'append_line', 'append_lines', 'read_jsonl']

#: The locked byte: far past any record's end, so the lock never covers data being read or written.
_FAR: Final = 2**31 - 2


class TornRecord(ValueError):
    """A line other than the unterminated tail is not a JSON object."""


@dataclass(frozen=True)
class JsonlRead:
    """The complete rows, the byte length they occupy, and whether a torn tail was dropped."""

    rows: tuple[dict[str, Any], ...]
    good_bytes: int
    torn: bool


def read_jsonl(path: Path) -> JsonlRead:
    """Every complete row of *path*; a missing file is empty. See the module docstring."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return JsonlRead((), 0, torn=False)
    end = data.rfind(b'\n') + 1
    rows = []
    for number, line in enumerate(data[:end].split(b'\n')[:-1], start=1):
        try:
            row = json.loads(line)
        except ValueError:
            row = None
        if not isinstance(row, dict):
            msg = f'{path}: line {number} is not a JSON object and is not the last line: {line[:80]!r}'
            raise TornRecord(msg)
        rows.append(row)
    return JsonlRead(tuple(rows), end, torn=end < len(data))


@contextlib.contextmanager
def _exclusive(path: Path) -> Iterator[BinaryIO]:
    """*path* opened for appending under an exclusive machine-wide lock, blocking until it is free."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as handle:
        if os.name == 'nt':
            import msvcrt  # noqa: PLC0415 -- the platform's own lock

            handle.seek(_FAR)
            while True:  # LK_LOCK gives up after ~10 s; keep waiting for the holder
                with contextlib.suppress(OSError):
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                    break
            try:
                yield handle
            finally:
                handle.seek(_FAR)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl  # noqa: PLC0415 -- the platform's own lock

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield handle
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def append_line(path: Path, line: bytes) -> None:
    """Append the newline-terminated *line*: :func:`append_lines` of one."""
    append_lines(path, (line,))


def append_lines(path: Path, lines: Sequence[bytes]) -> None:
    """Append the newline-terminated *lines* together, durably and atomically with respect to every other appender.

    Under the lock, a killed writer's unterminated tail is cut first; the lines are then ONE write, flushed
    and fsynced before the lock is released. The open, the lock and the sync are what an append costs, so lines
    that need not be on disk one by one go together. No line writes nothing.
    """
    for line in lines:
        if not line.endswith(b'\n') or b'\n' in line[:-1]:
            msg = f'each line appended is exactly one newline-terminated line, got {line[:80]!r}'
            raise ValueError(msg)
    if not lines:
        return
    with _exclusive(path) as handle:
        end = handle.seek(0, os.SEEK_END)
        if end:
            handle.seek(end - 1)
            if handle.read(1) != b'\n':
                handle.truncate(read_jsonl(path).good_bytes)
        handle.seek(0, os.SEEK_END)
        handle.write(b''.join(lines))
        handle.flush()
        os.fsync(handle.fileno())
