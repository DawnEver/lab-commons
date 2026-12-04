"""A FULL ledger names its file, both volumes and the door (a downstream sync, 2026-12-04).

Measured 2026-12-04: ``dep --sync`` died on a bare ``sqlite3.OperationalError: database or disk is full`` while the
box showed 232 GB free; nothing said which database, which volume, or that SQLite's temp volume counts too.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from lab_commons.box import BOX_ENV
from lab_commons.box._store import LedgerFull, connect, immediate


def test_a_full_ledger_is_refused_naming_its_file_volumes_and_door(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """SQLITE_FULL, provoked by a page cap, refuses with the path, both free spaces and the door -- not a bare error."""
    ledger = tmp_path / 'box.sqlite'
    monkeypatch.setenv(BOX_ENV, str(ledger))
    with closing(connect()) as con:
        pages = con.execute('PRAGMA page_count').fetchone()[0]
        con.execute(f'PRAGMA max_page_count = {pages}')
        filler = 'CREATE TABLE filler AS SELECT zeroblob(1000000) AS x'
        with pytest.raises(LedgerFull) as refused, immediate(con):
            con.execute(filler)
    said = str(refused.value)
    assert str(ledger) in said
    assert said.count('free') >= 2  # the ledger's volume and the temp volume
    assert 'max_page_count' in said
    assert 'integrity_check' in said
    assert isinstance(refused.value.__cause__, Exception)


def test_another_operational_error_is_not_read_as_full_planted_control(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """PLANTED CONTROL: a syntax error stays what it is."""
    monkeypatch.setenv(BOX_ENV, str(tmp_path / 'box.sqlite'))
    with closing(connect()) as con, pytest.raises(sqlite3.OperationalError, match='syntax error'), immediate(con):
        con.execute('NOT SQL')
