#!/usr/bin/env python3
"""
Sync S&P 500 universe CSV snapshots into DB tables:
- membership_ranges
- ticker_meta

Default mode is dry-run. Use --apply to write changes.
"""

from __future__ import annotations

import argparse
import csv
import os
from dataclasses import dataclass
from datetime import date
from typing import Dict, List, Optional, Set, Tuple

import duckdb

RANGES_DEFAULT = "sp500_ticker_start_end.csv"
MEMBERS_DEFAULT = "sp500.csv"
SUMMARY_DEFAULT = "SYNC_SUMMARY.txt"

SECTOR_ALIASES = {
    "Information Technology": "Technology",
    "Health Care": "Healthcare",
    "Consumer Cyclical": "Consumer Discretionary",
    "Financial Services": "Financials",
    "Basic Materials": "Materials",
    "Consumer Defensive": "Consumer Staples",
}


@dataclass(frozen=True)
class MembershipRow:
    ticker: str
    start_date: str
    end_date: Optional[str]


@dataclass(frozen=True)
class MetaRow:
    ticker: str
    sector: str
    sector_source: str
    status: str


def normalize_sector(sector: str) -> str:
    return SECTOR_ALIASES.get(sector, sector)


def parse_iso_date(value: str, field_name: str, row_num: int) -> str:
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"row {row_num}: invalid {field_name}={value!r}") from exc
    return value


def load_ranges(path: str) -> List[MembershipRow]:
    rows: List[MembershipRow] = []
    seen_keys: Set[Tuple[str, str]] = set()

    with open(path, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        required = {"ticker", "start_date", "end_date"}
        if not reader.fieldnames or not required.issubset(set(reader.fieldnames)):
            raise ValueError(
                f"ranges CSV missing required headers {required}, got {reader.fieldnames}"
            )

        for i, raw in enumerate(reader, start=2):
            ticker = (raw.get("ticker") or "").strip().upper()
            start_date = (raw.get("start_date") or "").strip()
            end_raw = (raw.get("end_date") or "").strip()

            if not ticker:
                raise ValueError(f"row {i}: empty ticker")
            if not start_date:
                raise ValueError(f"row {i}: empty start_date")

            start_date = parse_iso_date(start_date, "start_date", i)
            end_date: Optional[str] = None
            if end_raw:
                end_date = parse_iso_date(end_raw, "end_date", i)
                if end_date < start_date:
                    raise ValueError(
                        f"row {i}: end_date {end_date} earlier than start_date {start_date}"
                    )

            key = (ticker, start_date)
            if key in seen_keys:
                raise ValueError(f"duplicate (ticker,start_date): {ticker},{start_date}")
            seen_keys.add(key)
            rows.append(MembershipRow(ticker=ticker, start_date=start_date, end_date=end_date))

    if not rows:
        raise ValueError("ranges CSV is empty")

    return rows


def load_members(path: str) -> Dict[str, str]:
    sectors: Dict[str, str] = {}

    with open(path, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        required = {"Symbol", "GICS Sector"}
        if not reader.fieldnames or not required.issubset(set(reader.fieldnames)):
            raise ValueError(
                f"members CSV missing required headers {required}, got {reader.fieldnames}"
            )

        for i, raw in enumerate(reader, start=2):
            symbol = (raw.get("Symbol") or "").strip().upper()
            sector = normalize_sector((raw.get("GICS Sector") or "").strip())
            if not symbol:
                continue
            if symbol in sectors:
                raise ValueError(f"row {i}: duplicate Symbol {symbol}")
            sectors[symbol] = sector

    if not sectors:
        raise ValueError("members CSV has no symbols")

    return sectors


def validate_consistency(
    ranges: List[MembershipRow], members: Dict[str, str]
) -> Tuple[Set[str], Set[str]]:
    by_ticker: Dict[str, List[MembershipRow]] = {}
    for r in ranges:
        by_ticker.setdefault(r.ticker, []).append(r)

    open_ended: Set[str] = set()
    for ticker, spans in by_ticker.items():
        spans_sorted = sorted(spans, key=lambda x: x.start_date)
        open_count = sum(1 for s in spans_sorted if s.end_date is None)
        if open_count > 1:
            raise ValueError(f"ticker {ticker}: multiple open-ended ranges")

        if spans_sorted[-1].end_date is None:
            open_ended.add(ticker)
        elif open_count == 1:
            raise ValueError(f"ticker {ticker}: open-ended range is not latest")

    current = set(members.keys())
    members_not_open = sorted(current - open_ended)
    open_not_members = sorted(open_ended - current)

    if members_not_open or open_not_members:
        lines = ["CSV consistency check failed:"]
        if members_not_open:
            lines.append(
                "in sp500.csv but not open-ended in start_end: "
                + ", ".join(members_not_open)
            )
        if open_not_members:
            lines.append(
                "open-ended in start_end but missing in sp500.csv: "
                + ", ".join(open_not_members)
            )
        raise ValueError("\n".join(lines))

    return set(by_ticker.keys()), current


def build_expected_meta(
    universe_tickers: Set[str], current_tickers: Set[str], members: Dict[str, str]
) -> List[MetaRow]:
    metas: List[MetaRow] = []
    for ticker in sorted(universe_tickers):
        if ticker in current_tickers:
            sector = members.get(ticker, "")
            metas.append(
                MetaRow(
                    ticker=ticker,
                    sector=sector,
                    sector_source="csv" if sector else "",
                    status="active",
                )
            )
        else:
            metas.append(
                MetaRow(ticker=ticker, sector="", sector_source="", status="removed")
            )
    return metas


def fmt_tickers(items: Set[str], limit: int = 20) -> str:
    if not items:
        return "-"
    arr = sorted(items)
    if len(arr) <= limit:
        return ", ".join(arr)
    return ", ".join(arr[:limit]) + f" ... (+{len(arr)-limit})"


def write_summary(path: str, lines: List[str]) -> None:
    content = "\n".join(lines).rstrip() + "\n"
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
    except OSError as exc:
        print(f"warning: failed to write summary file {path}: {exc}")


def fetch_db_active_tickers(con: duckdb.DuckDBPyConnection) -> Set[str]:
    rows = con.execute("SELECT ticker FROM ticker_meta WHERE status = 'active'").fetchall()
    return {r[0] for r in rows}


def apply_sync(
    con: duckdb.DuckDBPyConnection,
    expected_ranges: List[MembershipRow],
    expected_meta: List[MetaRow],
    expected_current: Set[str],
) -> Tuple[int, int, int]:
    con.execute("BEGIN TRANSACTION")
    try:
        con.execute(
            """
            CREATE TEMP TABLE expected_ranges_tmp (
                ticker VARCHAR,
                start_date VARCHAR,
                end_date VARCHAR,
                source VARCHAR
            )
            """
        )
        con.executemany(
            "INSERT INTO expected_ranges_tmp VALUES (?, ?, ?, ?)",
            [(r.ticker, r.start_date, r.end_date, "github_csv") for r in expected_ranges],
        )

        con.execute(
            """
            INSERT INTO membership_ranges (ticker, start_date, end_date, source, updated_at)
            SELECT ticker, CAST(start_date AS DATE), CAST(end_date AS DATE), source, current_timestamp
            FROM expected_ranges_tmp
            ON CONFLICT (ticker, start_date) DO UPDATE SET
                end_date   = EXCLUDED.end_date,
                source     = EXCLUDED.source,
                updated_at = EXCLUDED.updated_at
            """
        )

        stale_delete_count = con.execute(
            """
            SELECT COUNT(*)
            FROM membership_ranges mr
            WHERE mr.source = 'github_csv'
              AND NOT EXISTS (
                  SELECT 1
                  FROM expected_ranges_tmp e
                  WHERE e.ticker = mr.ticker
                    AND CAST(mr.start_date AS VARCHAR) = e.start_date
              )
            """
        ).fetchone()[0]

        con.execute(
            """
            DELETE FROM membership_ranges mr
            WHERE mr.source = 'github_csv'
              AND NOT EXISTS (
                  SELECT 1
                  FROM expected_ranges_tmp e
                  WHERE e.ticker = mr.ticker
                    AND CAST(mr.start_date AS VARCHAR) = e.start_date
              )
            """
        )

        con.execute(
            """
            CREATE TEMP TABLE expected_meta_tmp (
                ticker VARCHAR,
                sector VARCHAR,
                sector_source VARCHAR,
                status VARCHAR
            )
            """
        )
        con.executemany(
            "INSERT INTO expected_meta_tmp VALUES (?, ?, ?, ?)",
            [(m.ticker, m.sector, m.sector_source, m.status) for m in expected_meta],
        )

        con.execute(
            """
            INSERT INTO ticker_meta (ticker, sector, sector_source, status, updated_at)
            SELECT ticker, sector, sector_source, status, current_timestamp
            FROM expected_meta_tmp
            ON CONFLICT (ticker) DO UPDATE SET
                status        = EXCLUDED.status,
                sector        = COALESCE(NULLIF(EXCLUDED.sector, ''), ticker_meta.sector),
                sector_source = CASE
                                  WHEN EXCLUDED.sector = '' THEN ticker_meta.sector_source
                                  ELSE EXCLUDED.sector_source
                                END,
                updated_at    = EXCLUDED.updated_at
            """
        )

        db_open = {
            r[0]
            for r in con.execute(
                """
                SELECT ticker
                FROM membership_ranges
                WHERE source = 'github_csv' AND end_date IS NULL
                """
            ).fetchall()
        }
        if db_open != expected_current:
            only_db = sorted(db_open - expected_current)
            only_expected = sorted(expected_current - db_open)
            raise ValueError(
                "post-check failed: open-ended mismatch; "
                f"only_db={only_db[:10]} only_expected={only_expected[:10]}"
            )

        con.execute("COMMIT")
        return len(expected_ranges), stale_delete_count, len(expected_meta)
    except Exception:
        con.execute("ROLLBACK")
        raise


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Sync universe CSVs into DB")
    parser.add_argument("--ranges-csv", default=RANGES_DEFAULT)
    parser.add_argument("--members-csv", default=MEMBERS_DEFAULT)
    parser.add_argument("--summary-out", default=SUMMARY_DEFAULT)
    parser.add_argument("--db-path", default=os.getenv("DB_PATH", ""))
    parser.add_argument("--apply", action="store_true", help="write DB changes")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if not args.db_path:
        raise SystemExit("DB path is required (pass --db-path or set DB_PATH)")

    ranges = load_ranges(args.ranges_csv)
    members = load_members(args.members_csv)
    universe_tickers, current_tickers = validate_consistency(ranges, members)
    expected_meta = build_expected_meta(universe_tickers, current_tickers, members)

    sha = os.getenv("GITHUB_SHA", "")
    short_sha = sha[:7] if sha else "local"

    print(f"connect DB: {args.db_path}")
    con = duckdb.connect(args.db_path)

    try:
        before_active = fetch_db_active_tickers(con)
        added = current_tickers - before_active
        removed = before_active - current_tickers

        summary_lines = [
            "S&P 500 Universe Sync",
            f"commit: {short_sha}",
            f"mode: {'apply' if args.apply else 'dry-run'}",
            f"ranges rows: {len(ranges)}",
            f"universe tickers: {len(universe_tickers)}",
            f"current active tickers (CSV): {len(current_tickers)}",
            f"active additions vs DB: {len(added)}",
            f"active removals vs DB: {len(removed)}",
            f"added: {fmt_tickers(added)}",
            f"removed: {fmt_tickers(removed)}",
        ]

        if args.apply:
            snapshot_rows, stale_deleted, meta_rows = apply_sync(
                con, ranges, expected_meta, current_tickers
            )
            summary_lines.extend(
                [
                    "apply result:",
                    f"- membership_ranges snapshot rows: {snapshot_rows}",
                    f"- membership_ranges deleted stale rows: {stale_deleted}",
                    f"- ticker_meta snapshot rows: {meta_rows}",
                    "status: success",
                ]
            )
        else:
            summary_lines.append("status: dry-run only, no DB write")

        write_summary(args.summary_out, summary_lines)
        print("\n".join(summary_lines))
        print(f"summary file: {args.summary_out}")
    finally:
        con.close()


if __name__ == "__main__":
    main()
