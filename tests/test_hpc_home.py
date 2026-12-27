"""The cluster home as facts: the quota read off Ada's real output, the thresholds, the managed roots, the census.

Fixtures are MEASURED on Ada 2026-11-06 (``tests/_hpc_fixtures/ada-*``): ``mmlsquota -Y`` exits 19 there while
printing the right row -- and on 2026-12-07 exited 19 ("File system not found") beside a row a guard misread as
over quota, so a non-zero exit is a FAILED read (user ruling 2026-12-07) and the home's ``df`` is read instead.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Final

import pytest

from lab_commons.hpc import home
from lab_commons.hpc.home import MANAGED, QUOTA, STRAY_FILES, Consumer, Thresholds

FIXTURES: Final = Path(__file__).parent / '_hpc_fixtures'


def _fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding='utf-8')


def test_ada_mmlsquota_y_is_read_against_the_soft_quota_that_binds() -> None:
    """3,032,158 files of a 4,000,000 soft quota (4,040,000 hard): the soft one binds once grace is out."""
    text = f'@@@ fs dss2fs01\n{_fixture("ada-mmlsquota-Y-2026-11-06.txt")}@@@ quota-w\n'
    usage = home.parse_usage(text).usage
    assert usage is not None
    assert (usage.files, usage.files_limit) == (3_032_158, 4_000_000)
    assert usage.used == 115_084_416 * 1024
    assert usage.limit == 1_048_576_000 * 1024
    assert usage.binding() == 'files'
    assert usage.fraction() == pytest.approx(3_032_158 / 4_000_000)


def test_the_human_mmlsquota_is_the_fallback_and_agrees_with_the_y_form() -> None:
    usage = home.parse_usage(f'@@@ fs dss2fs01\n{_fixture("ada-mmlsquota-2026-11-06.txt")}@@@ quota-w\n').usage
    assert usage is not None
    assert (usage.files, usage.files_limit) == (3_055_042, 4_000_000)


def test_linux_quota_is_the_last_reader_and_nothing_answering_is_none_never_zero() -> None:
    linux = '@@@ fs /dev/sda1\n@@@ quota-w\nDisk quotas for user u\n  /dev/sda1  100  1000  2000  10  50  60\n'
    usage = home.parse_usage(linux).usage
    assert usage is not None
    assert (usage.used, usage.files, usage.files_limit) == (100 * 1024, 10, 50)
    assert home.parse_usage('@@@ fs x\n@@@ quota-w\n').usage is None


def test_a_y_row_on_the_home_filesystem_wins_over_another() -> None:
    header, row = _fixture('ada-mmlsquota-Y-2026-11-06.txt').splitlines()
    other = row.replace('dss2fs01', 'scratchfs').replace(':3032158:', ':1:')
    usage = home.parse_usage(f'@@@ fs /dev/dss2fs01\n{header}\n{other}\n{row}\n@@@ quota-w\n').usage
    assert usage is not None
    assert usage.files == 3_032_158, 'the home filesystem row, not the first row'


#: ``df -Pk`` then ``df -Pi`` of the home, as :data:`home.QUOTA_SCRIPT` prints them (160 GB of 1000, 305 k of 2 M).
DF: Final = (
    '@@@ df\n'
    'Filesystem 1024-blocks Used Available Capacity Mounted on\n'
    'dss2fs01 1048576000 167981875 880594125 17% /gpfs01/home\n'
    'Filesystem Inodes IUsed IFree IUse% Mounted on\n'
    'dss2fs01 2000000 305722 1694278 16% /gpfs01/home\n'
    '@@@ df exit 0\n'
)


def test_a_failed_mmlsquota_falls_back_to_the_homes_df_never_its_rows() -> None:
    """Ada 2026-12-07: exit 19 "File system not found" beside a row; the read is df's, not the row's."""
    full = _fixture('ada-mmlsquota-Y-2026-11-06.txt').replace(':3032158:', ':4040000:')
    text = f'@@@ fs dss2fs01\n{full}@@@ mmlsquota exit 19\n@@@ quota-w\n@@@ quota-w exit 1\n{DF}'
    reading = home.parse_usage(text)
    assert reading.source == 'df'
    assert reading.usage is not None
    assert (reading.usage.files, reading.usage.files_limit) == (305_722, 2_000_000)
    assert reading.usage.used == 167_981_875 * 1024
    assert reading.usage.fraction() < QUOTA.soft


def test_an_unparsable_mmlsquota_at_exit_zero_also_falls_back_to_df() -> None:
    reading = home.parse_usage(f'@@@ fs dss2fs01\ngarbage\n@@@ mmlsquota exit 0\n@@@ quota-w\n{DF}')
    assert reading.source == 'df'


def test_every_read_failing_is_unmeasured_naming_each_exit() -> None:
    text = (
        '@@@ fs dss2fs01\nNo such device\n@@@ mmlsquota exit 19\n@@@ quota-w\n@@@ quota-w exit 1\n'
        '@@@ df\n@@@ df exit 2\n'
    )
    reading = home.parse_usage(text)
    assert reading.usage is None
    assert reading.cause == 'unmeasured: mmlsquota exit 19, quota -w exit 1, df exit 2'


def test_the_quota_script_records_each_readers_exit_and_reads_df() -> None:
    for marker in ('@@@ mmlsquota exit', '@@@ quota-w exit', '@@@ df exit', 'df -Pk', 'df -Pi'):
        assert marker in home.QUOTA_SCRIPT


def test_the_thresholds_are_one_declaration_and_ordered() -> None:
    assert 0 < QUOTA.soft < QUOTA.hard < 1
    with pytest.raises(ValueError, match='soft < hard'):
        Thresholds(soft=0.9, hard=0.8)


def test_the_census_is_capped_per_directory_and_stops_counting() -> None:
    text = f'{home.CENSUS_PREFIX}ab\t51\n{home.CENSUS_PREFIX}ci\t51\n{home.CENSUS_PREFIX}u70\t185\nnoise\n'
    found = home.parse_census(text, cap=51)
    assert [c.name for c in found] == ['u70', 'ab', 'ci']
    assert found[1] == Consumer('ab', 51, capped=True)
    assert found[1].text() == '~/ab: >= 51 files'
    assert 'head -n 51' in home.census_script(51), 'the walk stops at the cap: a full du took > 280 s on Ada'


def test_a_stray_is_an_unowned_directory_past_the_limit_and_a_managed_root_never_is() -> None:
    """Planted control: an unowned directory AT the limit is not a stray; one file more is."""
    consumers = [
        Consumer('ab', 11, capped=True),
        Consumer('at-limit', 10, capped=False),
        Consumer('.cache', 11, capped=True),
        Consumer('src', 11, capped=True),
    ]
    assert [c.name for c in home.strays(consumers, managed=('src',), limit=10)] == ['ab']
    assert [c.name for c in home.strays(consumers, limit=10)] == ['ab', 'src'], 'a deploy root is passed by its owner'
    assert '.cache' in MANAGED
    assert 'ci' not in MANAGED, 'the retired ~/ci tree is a stray: the layout lives under the declared root'
    assert STRAY_FILES > 23_000, 'one worktree of a large repository is not yet a stray'


def test_a_stray_names_its_rule_and_both_doors() -> None:
    (line,) = home.stray_text([Consumer('ab', 50_001, capped=True)])
    assert line.startswith('STRAY-HOME-TREE: ~/ab: >= 50001 files')
    assert 'tree acquire' in line
    assert 'clean --root <home> ab' in line


@pytest.mark.skipif(shutil.which('bash') is None, reason='the quota script is bash')
@pytest.mark.parametrize(('named', 'source'), [(0, 'mmlsquota'), (19, 'df')])
def test_the_quota_is_asked_of_the_homes_own_filesystem(tmp_path: Path, named: int, source: str) -> None:
    """Ada 2026-12-27: asked for every filesystem ``mmlsquota`` exited 19 beside its row; asked for the home's, 0."""
    row = tmp_path / 'row.txt'
    row.write_text(_fixture('ada-mmlsquota-Y-2026-11-06.txt'), encoding='utf-8', newline='\n')
    stubs = {
        'df': "echo 'Filesystem 1024-blocks Used Available Capacity Mounted on'; echo 'dss2fs01 900 9 891 1% /home'",
        'quota': 'exit 1',
        'mmlsquota': f'cat "$ROWS"; case "$*" in *" dss2fs01") exit {named};; esac; exit 19',
    }
    for name, body in stubs.items():
        stub = tmp_path / name
        stub.write_text(f'#!/usr/bin/env bash\n{body}\n', encoding='utf-8', newline='\n')
        stub.chmod(0o755)
    done = subprocess.run(
        [shutil.which('bash') or 'bash', '-c', f'export PATH="$PWD:$PATH"; {home.QUOTA_SCRIPT}'],
        cwd=tmp_path, env={**os.environ, 'ROWS': 'row.txt'}, capture_output=True, text=True, check=True,
    )  # fmt: skip
    reading = home.parse_usage(done.stdout)
    assert reading.source == source, done.stdout
    if source == 'mmlsquota':
        assert reading.usage is not None
        assert reading.usage.limit == 1_048_576_000 * 1024, "the account's own quota, never the filesystem's size"
