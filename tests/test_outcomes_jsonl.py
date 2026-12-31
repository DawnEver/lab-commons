"""A0.6: the JSONL reader tolerates a torn LAST line and refuses a torn middle line."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from lab_commons.outcomes import TornRecord, read_jsonl
from lab_commons.outcomes.jsonl import append_line, append_lines


def test_a_missing_file_is_empty(tmp_path: Path) -> None:
    read = read_jsonl(tmp_path / 'absent.jsonl')
    assert (read.rows, read.good_bytes, read.torn) == ((), 0, False)


def test_complete_lines_are_read_in_order(tmp_path: Path) -> None:
    path = tmp_path / 'r.jsonl'
    path.write_bytes(b'{"a":1}\n{"a":2}\n')
    read = read_jsonl(path)
    assert read.rows == ({'a': 1}, {'a': 2})
    assert read.good_bytes == path.stat().st_size
    assert not read.torn


def test_planted_control_a_torn_last_line_is_tolerated(tmp_path: Path) -> None:
    """A writer killed mid-append leaves an unterminated tail; everything before it stands."""
    path = tmp_path / 'r.jsonl'
    path.write_bytes(b'{"a":1}\n{"a":2}\n{"a":')
    read = read_jsonl(path)
    assert read.rows == ({'a': 1}, {'a': 2})
    assert read.good_bytes == len(b'{"a":1}\n{"a":2}\n')
    assert read.torn


def test_an_unterminated_tail_is_torn_even_when_it_parses(tmp_path: Path) -> None:
    """The writer writes a line and its newline together: no newline means the append did not finish."""
    path = tmp_path / 'r.jsonl'
    path.write_bytes(b'{"a":1}\n{"a":2}')
    read = read_jsonl(path)
    assert read.rows == ({'a': 1},)
    assert read.torn


def test_planted_control_a_torn_middle_line_is_refused(tmp_path: Path) -> None:
    """A damaged line with lines after it is not a crash signature; reading past it would lie."""
    path = tmp_path / 'r.jsonl'
    path.write_bytes(b'{"a":1}\n{"a":\n{"a":3}\n')
    with pytest.raises(TornRecord, match='line 2'):
        read_jsonl(path)


def test_a_line_that_is_not_an_object_is_refused(tmp_path: Path) -> None:
    path = tmp_path / 'r.jsonl'
    path.write_bytes(b'[1, 2]\n')
    with pytest.raises(TornRecord, match='line 1'):
        read_jsonl(path)


_WRITER = r"""
import sys
from pathlib import Path
from lab_commons.outcomes.jsonl import append_line
path, tag, count = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])
for n in range(count):
    append_line(path, ('{"tag":"%s","n":%d,"pad":"%s"}\n' % (tag, n, 'x' * 4000)).encode())
"""


def test_concurrent_appenders_never_split_a_line(tmp_path: Path) -> None:
    """Two processes appending many large lines to one file: every line parses, none is lost."""
    path = tmp_path / 'shared.jsonl'
    count = 300
    writers = [subprocess.Popen([sys.executable, '-c', _WRITER, str(path), tag, str(count)]) for tag in ('a', 'b')]
    assert [writer.wait(timeout=300) for writer in writers] == [0, 0]
    read = read_jsonl(path)
    assert not read.torn
    assert sorted((row['tag'], row['n']) for row in read.rows) == sorted(
        (tag, n) for tag in ('a', 'b') for n in range(count)
    )


def test_append_line_cuts_a_killed_writers_tail(tmp_path: Path) -> None:
    path = tmp_path / 'r.jsonl'
    path.write_bytes(b'{"a":1}\n{"a":')
    append_line(path, b'{"a":2}\n')
    assert path.read_bytes() == b'{"a":1}\n{"a":2}\n'


def test_append_line_refuses_anything_but_one_terminated_line(tmp_path: Path) -> None:
    for bad in (b'{"a":1}', b'{"a":1}\n{"a":2}\n'):
        with pytest.raises(ValueError, match='exactly one newline-terminated line'):
            append_line(tmp_path / 'r.jsonl', bad)


def test_lines_appended_together_stand_in_order_after_a_killed_writers_tail(tmp_path: Path) -> None:
    path = tmp_path / 'r.jsonl'
    path.write_bytes(b'{"a":1}\n{"a":')
    append_lines(path, (b'{"a":2}\n', b'{"a":3}\n'))
    append_lines(path, ())
    assert path.read_bytes() == b'{"a":1}\n{"a":2}\n{"a":3}\n'


def test_a_bad_line_among_several_writes_none_of_them(tmp_path: Path) -> None:
    path = tmp_path / 'r.jsonl'
    with pytest.raises(ValueError, match='exactly one newline-terminated line'):
        append_lines(path, (b'{"a":1}\n', b'{"a":2}'))
    assert not path.exists()
