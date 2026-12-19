#!/usr/bin/env python3
"""Normalize monthly HN parquet for the build.

Keeps open-index/hacker-news through 2026-08-21 and appends adhikasp/hackernews
from 2026-08-22 00:00:00 UTC onward. adhikasp stores naive UTC+7 timestamps,
boolean deleted/dead flags, and string item types; this script converts those
to the open-index schema the extractor already reads.
"""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta
from pathlib import Path
import shutil

import duckdb

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / 'data/raw'
OPEN_INDEX_DIR = RAW / 'open-index'
ADHIKASP_DIR = RAW / 'adhikasp'

OPEN_INDEX_LAST_MONTH = '2026-08'
ADHIKASP_START = datetime(2026, 8, 22, 0, 0, 0)
DEFAULT_END = date(2026, 12, 18)
ADHIKASP_UTC_OFFSET = timedelta(hours=7)
ITEM_TYPES = {'story': 1, 'comment': 2, 'poll': 3, 'pollopt': 4, 'job': 5}


def utc_from_adhikasp(naive_time):
    """Convert an adhikasp naive UTC+7 timestamp to naive UTC."""
    if naive_time is None:
        return None
    if isinstance(naive_time, datetime):
        value = naive_time.replace(tzinfo=None)
    else:
        value = datetime.fromisoformat(str(naive_time).replace('Z', ''))
    return value - ADHIKASP_UTC_OFFSET


def flag_int(value):
    """adhikasp stores deleted/dead as booleans, with null meaning false."""
    return 1 if value is True else 0


def month_range(start_month, end_month):
    year, month = map(int, start_month.split('-'))
    end_year, end_month_n = map(int, end_month.split('-'))
    while (year, month) <= (end_year, end_month_n):
        yield f'{year}-{month:02d}'
        month += 1
        if month == 13:
            year, month = year + 1, 1


def next_month(ym):
    year, month = map(int, ym.split('-'))
    month += 1
    if month == 13:
        year, month = year + 1, 1
    return f'{year}-{month:02d}'


def adhikasp_months_needed(end):
    """Month files covering UTC [2026-08-22, end], including the +7h partition spill."""
    last = f'{end.year}-{end.month:02d}'
    months = list(month_range('2026-08', last))
    # A UTC timestamp late in the last included day can sit in the next UTC+7 month file.
    spill = next_month(last)
    months.append(spill)
    return months


def connect():
    conn = duckdb.connect()
    conn.execute("SET TimeZone='UTC'")
    return conn


def copy_sql(conn, sql, dest):
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    temp = dest.with_suffix(dest.suffix + '.tmp')
    conn.execute(f"COPY ({sql}) TO '{temp}' (FORMAT PARQUET)")
    temp.replace(dest)


def parquet_list(paths):
    files = [str(Path(p)) for p in paths]
    if not files:
        raise FileNotFoundError('No parquet files to read')
    if len(files) == 1:
        return f"read_parquet('{files[0]}')"
    listed = ', '.join(f"'{path}'" for path in files)
    return f'read_parquet([{listed}])'


def converted_adhikasp_sql(paths):
    source = parquet_list(paths)
    type_sql = 'CASE type ' + ' '.join(
        f"WHEN '{name}' THEN {code}" for name, code in ITEM_TYPES.items()
    ) + ' ELSE 0 END'
    return f'''
        SELECT
          CAST(id AS BIGINT) AS id,
          CAST(coalesce(deleted, FALSE) AS UTINYINT) AS deleted,
          CAST({type_sql} AS TINYINT) AS type,
          "by",
          (time - INTERVAL 7 HOUR) AS time,
          text,
          CAST(coalesce(dead, FALSE) AS UTINYINT) AS dead
        FROM {source}
    '''


def existing_adhikasp_files(directory, months):
    found = []
    missing = []
    for month in months:
        path = Path(directory) / f'{month}.parquet'
        if path.is_file() and path.stat().st_size:
            found.append(path)
        else:
            missing.append(month)
    return found, missing


def stage_open_index(open_index_dir, raw_dir, last_month=OPEN_INDEX_LAST_MONTH):
    open_index_dir, raw_dir = Path(open_index_dir), Path(raw_dir)
    staged = []
    for source in sorted(open_index_dir.glob('????-??.parquet')):
        if source.stem > last_month:
            continue
        target = raw_dir / source.name
        if source.resolve() != target.resolve():
            shutil.copy2(source, target)
        staged.append(source.stem)
    if last_month not in staged:
        raise FileNotFoundError(f'Missing open-index month {last_month} in {open_index_dir}')
    return staged


def merge_august(conn, open_index_aug, adhikasp_paths, dest, end):
    converted = converted_adhikasp_sql(adhikasp_paths)
    end_exclusive = datetime.combine(end + timedelta(days=1), datetime.min.time())
    sql = f'''
        WITH open_index AS (
          SELECT id, deleted, type, "by", time::TIMESTAMP AS time, text, dead
          FROM read_parquet('{open_index_aug}')
        ),
        adhikasp AS (
          SELECT * FROM ({converted})
          WHERE time >= TIMESTAMP '{ADHIKASP_START.isoformat(sep=' ')}'
            AND time < TIMESTAMP '2026-09-01 00:00:00'
            AND time < TIMESTAMP '{end_exclusive.isoformat(sep=' ')}'
        )
        SELECT * FROM open_index
        UNION ALL BY NAME
        SELECT * FROM adhikasp
        WHERE id NOT IN (SELECT id FROM open_index)
        QUALIFY row_number() OVER (PARTITION BY id ORDER BY time, id) = 1
    '''
    copy_sql(conn, sql, dest)


def write_adhikasp_month(conn, adhikasp_paths, dest, month, end, exclude_paths=()):
    year, month_n = map(int, month.split('-'))
    start = datetime(year, month_n, 1)
    if month_n == 12:
        stop = datetime(year + 1, 1, 1)
    else:
        stop = datetime(year, month_n + 1, 1)
    end_exclusive = datetime.combine(end + timedelta(days=1), datetime.min.time())
    converted = converted_adhikasp_sql(adhikasp_paths)
    exclude_sql = ''
    existing = [Path(path) for path in exclude_paths if Path(path).is_file()]
    if existing:
        exclude_sql = f"AND id NOT IN (SELECT id FROM {parquet_list(existing)})"
    sql = f'''
        SELECT * FROM ({converted})
        WHERE time >= TIMESTAMP '{start.isoformat(sep=' ')}'
          AND time < TIMESTAMP '{stop.isoformat(sep=' ')}'
          AND time >= TIMESTAMP '{ADHIKASP_START.isoformat(sep=' ')}'
          AND time < TIMESTAMP '{end_exclusive.isoformat(sep=' ')}'
          {exclude_sql}
        QUALIFY row_number() OVER (PARTITION BY id ORDER BY time, id) = 1
    '''
    copy_sql(conn, sql, dest)


def ingest(open_index_dir=OPEN_INDEX_DIR, adhikasp_dir=ADHIKASP_DIR, raw_dir=RAW,
           end=DEFAULT_END):
    raw_dir = Path(raw_dir)
    raw_dir.mkdir(parents=True, exist_ok=True)
    staged = stage_open_index(open_index_dir, raw_dir)
    needed = adhikasp_months_needed(end)
    adhikasp_paths, missing = existing_adhikasp_files(adhikasp_dir, needed)
    required_missing = [month for month in missing if month <= f'{end.year}-{end.month:02d}']
    if required_missing:
        raise FileNotFoundError(
            'Missing adhikasp months: ' + ', '.join(required_missing)
        )
    conn = connect()
    try:
        merge_august(
            conn,
            Path(open_index_dir) / f'{OPEN_INDEX_LAST_MONTH}.parquet',
            adhikasp_paths,
            raw_dir / f'{OPEN_INDEX_LAST_MONTH}.parquet',
            end,
        )
        last_month = f'{end.year}-{end.month:02d}'
        written = [OPEN_INDEX_LAST_MONTH]
        for month in month_range('2026-09', last_month):
            write_adhikasp_month(
                conn, adhikasp_paths, raw_dir / f'{month}.parquet', month, end,
                exclude_paths=[raw_dir / f'{prev}.parquet' for prev in written],
            )
            written.append(month)
    finally:
        conn.close()
    return {'open_index_months': staged, 'written_months': written, 'end': end.isoformat()}


def parse_end(value):
    return date.fromisoformat(value)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--end', default=DEFAULT_END.isoformat(),
                        help='Inclusive UTC end date (default: 2026-12-18)')
    parser.add_argument('--open-index-dir', type=Path, default=OPEN_INDEX_DIR)
    parser.add_argument('--adhikasp-dir', type=Path, default=ADHIKASP_DIR)
    parser.add_argument('--raw-dir', type=Path, default=RAW)
    args = parser.parse_args()
    try:
        result = ingest(args.open_index_dir, args.adhikasp_dir, args.raw_dir, parse_end(args.end))
    except (FileNotFoundError, duckdb.Error, OSError, ValueError) as error:
        parser.exit(1, f'Ingest failed: {error}\n')
    print(
        f'Normalized {len(result["open_index_months"])} open-index months and '
        f'wrote {", ".join(result["written_months"])} through {result["end"]}',
        flush=True,
    )


if __name__ == '__main__':
    main()
