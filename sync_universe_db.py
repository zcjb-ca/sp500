#!/usr/bin/env python3
"""
Sync S&P 500 universe deltas into DB tables with minimal changes.

Delta source: DB state vs current CSV files
- sp500_ticker_start_end.csv
- sp500.csv

Default mode is dry-run. Use --apply to write changes.
"""

from __future__ import annotations

import argparse
import csv
import io
import os
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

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
class MetaChange:
    ticker: str
    status: str
    sector: str
    sector_source: str


def normalize_sector(sector: str) -> str:
    return SECTOR_ALIASES.get(sector, sector)


def parse_iso_date(value: str, field_name: str, row_num: int) -> str:
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"row {row_num}: invalid {field_name}={value!r}") from exc
    return value


def read_local_file(path: str) -> str:
    p = Path(path)
    try:
        return p.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ValueError(f"failed to read file {path}: {exc}") from exc


def parse_ranges_csv(content: str) -> List[MembershipRow]:
    rows: List[MembershipRow] = []
    seen_keys: Set[Tuple[str, str]] = set()

    reader = csv.DictReader(io.StringIO(content))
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


def parse_members_csv(content: str) -> Dict[str, str]:
    sectors: Dict[str, str] = {}

    reader = csv.DictReader(io.StringIO(content))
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


def open_ended_tickers(ranges: Iterable[MembershipRow]) -> Set[str]:
    by_ticker: Dict[str, List[MembershipRow]] = {}
    for r in ranges:
        by_ticker.setdefault(r.ticker, []).append(r)

    out: Set[str] = set()
    for ticker, spans in by_ticker.items():
        spans_sorted = sorted(spans, key=lambda x: x.start_date)
        open_count = sum(1 for s in spans_sorted if s.end_date is None)
        if open_count > 1:
            raise ValueError(f"ticker {ticker}: multiple open-ended ranges")
        if spans_sorted[-1].end_date is None:
            out.add(ticker)
        elif open_count == 1:
            raise ValueError(f"ticker {ticker}: open-ended range is not latest")
    return out


def latest_row_by_ticker(ranges: Iterable[MembershipRow]) -> Dict[str, MembershipRow]:
    by_ticker: Dict[str, List[MembershipRow]] = {}
    for r in ranges:
        by_ticker.setdefault(r.ticker, []).append(r)

    out: Dict[str, MembershipRow] = {}
    for ticker, spans in by_ticker.items():
        out[ticker] = sorted(spans, key=lambda x: x.start_date)[-1]
    return out


def validate_csv_consistency(ranges: List[MembershipRow], members: Dict[str, str]) -> Set[str]:
    open_set = open_ended_tickers(ranges)
    current = set(members.keys())

    members_not_open = sorted(current - open_set)
    open_not_members = sorted(open_set - current)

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

    return open_set


def ranges_map(rows: Iterable[MembershipRow]) -> Dict[Tuple[str, str], Optional[str]]:
    return {(r.ticker, r.start_date): r.end_date for r in rows}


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


def fetch_db_ranges(con: duckdb.DuckDBPyConnection) -> List[MembershipRow]:
    rows = con.execute(
        """
        SELECT ticker,
               CAST(start_date AS VARCHAR),
               COALESCE(CAST(end_date AS VARCHAR), '')
        FROM membership_ranges
        """
    ).fetchall()

    out: List[MembershipRow] = []
    seen: Set[Tuple[str, str]] = set()

    for i, (ticker_raw, start_raw, end_raw) in enumerate(rows, start=1):
        ticker = (ticker_raw or "").strip().upper()
        start_date = (start_raw or "").strip()
        end_str = (end_raw or "").strip()

        if not ticker:
            raise ValueError(f"db membership_ranges row {i}: empty ticker")
        if not start_date:
            raise ValueError(f"db membership_ranges row {i}: empty start_date")

        parse_iso_date(start_date, "start_date", i)

        end_date: Optional[str] = None
        if end_str:
            end_date = parse_iso_date(end_str, "end_date", i)
            if end_date < start_date:
                raise ValueError(
                    f"db membership_ranges row {i}: end_date {end_date} earlier than start_date {start_date}"
                )

        key = (ticker, start_date)
        if key in seen:
            raise ValueError(f"db membership_ranges duplicate key: {ticker},{start_date}")
        seen.add(key)

        out.append(MembershipRow(ticker=ticker, start_date=start_date, end_date=end_date))

    return out


def fetch_existing_meta(
    con: duckdb.DuckDBPyConnection, tickers: Set[str]
) -> Dict[str, Tuple[str, str, str]]:
    if not tickers:
        return {}
    placeholders = ",".join(["?"] * len(tickers))
    rows = con.execute(
        f"""
        SELECT ticker,
               status,
               COALESCE(sector, ''),
               COALESCE(sector_source, '')
        FROM ticker_meta
        WHERE ticker IN ({placeholders})
        """,
        sorted(tickers),
    ).fetchall()
    return {r[0]: (r[1], r[2], r[3]) for r in rows}


def build_meta_changes(
    candidate_tickers: Set[str],
    csv_current_set: Set[str],
    current_added: Set[str],
    csv_members: Dict[str, str],
    existing: Dict[str, Tuple[str, str, str]],
) -> List[MetaChange]:
    out: List[MetaChange] = []
    for ticker in sorted(candidate_tickers):
        target_status = "active" if ticker in csv_current_set else "removed"

        # sector updates only for newly-added current members
        sector = ""
        source = ""
        if ticker in current_added:
            sector = csv_members.get(ticker, "")
            source = "csv" if sector else ""

        prev = existing.get(ticker)
        if prev is None:
            out.append(
                MetaChange(
                    ticker=ticker,
                    status=target_status,
                    sector=sector,
                    sector_source=source,
                )
            )
            continue

        prev_status, prev_sector, prev_source = prev

        needs_status = prev_status != target_status
        needs_sector = ticker in current_added and (
            prev_sector != sector or prev_source != source
        )

        if needs_status or needs_sector:
            out.append(
                MetaChange(
                    ticker=ticker,
                    status=target_status,
                    sector=sector,
                    sector_source=source,
                )
            )

    return out


def apply_changes(
    con: duckdb.DuckDBPyConnection,
    upsert_ranges: List[MembershipRow],
    delete_ranges: List[Tuple[str, str]],
    meta_changes: List[MetaChange],
) -> None:
    con.execute("BEGIN TRANSACTION")
    try:
        if upsert_ranges:
            con.executemany(
                """
                INSERT INTO membership_ranges (ticker, start_date, end_date, source, updated_at)
                VALUES (?, CAST(? AS DATE), CAST(? AS DATE), 'github_csv', current_timestamp)
                ON CONFLICT (ticker, start_date) DO UPDATE SET
                    end_date   = EXCLUDED.end_date,
                    source     = EXCLUDED.source,
                    updated_at = EXCLUDED.updated_at
                """,
                [(r.ticker, r.start_date, r.end_date) for r in upsert_ranges],
            )

        if delete_ranges:
            con.executemany(
                "DELETE FROM membership_ranges WHERE ticker = ? AND start_date = CAST(? AS DATE)",
                delete_ranges,
            )

        if meta_changes:
            con.executemany(
                """
                INSERT INTO ticker_meta (ticker, sector, sector_source, status, updated_at)
                VALUES (?, ?, ?, ?, current_timestamp)
                ON CONFLICT (ticker) DO UPDATE SET
                    status = EXCLUDED.status,
                    sector = CASE
                               WHEN EXCLUDED.sector = '' THEN ticker_meta.sector
                               ELSE EXCLUDED.sector
                             END,
                    sector_source = CASE
                                      WHEN EXCLUDED.sector = '' THEN ticker_meta.sector_source
                                      ELSE EXCLUDED.sector_source
                                    END,
                    updated_at = EXCLUDED.updated_at
                """,
                [(m.ticker, m.sector, m.sector_source, m.status) for m in meta_changes],
            )

        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Sync universe CSV deltas into DB")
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

    csv_ranges = parse_ranges_csv(read_local_file(args.ranges_csv))
    csv_members = parse_members_csv(read_local_file(args.members_csv))
    csv_current_set = validate_csv_consistency(csv_ranges, csv_members)

    csv_map = ranges_map(csv_ranges)
    csv_latest = latest_row_by_ticker(csv_ranges)

    con = duckdb.connect(args.db_path)
    try:
        db_ranges = fetch_db_ranges(con)
        db_map = ranges_map(db_ranges)
        db_current_set = open_ended_tickers(db_ranges)

        current_added = csv_current_set - db_current_set
        current_removed = db_current_set - csv_current_set

        upsert_by_key: Dict[Tuple[str, str], MembershipRow] = {}

        # Keep end_date aligned for keys that already exist in DB.
        # This captures actual corrections without backfilling all missing history rows.
        for ticker, start_date in sorted(set(csv_map.keys()) & set(db_map.keys())):
            csv_end = csv_map[(ticker, start_date)]
            db_end = db_map[(ticker, start_date)]
            if csv_end != db_end:
                upsert_by_key[(ticker, start_date)] = MembershipRow(ticker, start_date, csv_end)

        # For true current membership changes, ensure the latest CSV range is reflected.
        for ticker in sorted(current_added | current_removed):
            latest = csv_latest.get(ticker)
            if latest is None:
                continue
            key = (latest.ticker, latest.start_date)
            if db_map.get(key) != latest.end_date:
                upsert_by_key[key] = latest

        upsert_ranges = list(upsert_by_key.values())

        # No broad historical deletion; keep minimal touch set.
        delete_ranges: List[Tuple[str, str]] = []

        # Only update ticker_meta for current delta tickers.
        candidate_tickers = set(current_added | current_removed)

        existing = fetch_existing_meta(con, candidate_tickers)
        meta_changes = build_meta_changes(
            candidate_tickers,
            csv_current_set,
            current_added,
            csv_members,
            existing,
        )

        summary_lines = [
            "S&P 500 Universe Minimal Sync",
            "source: db-vs-current-csv",
            f"mode: {'apply' if args.apply else 'dry-run'}",
            f"membership upserts: {len(upsert_ranges)}",
            f"membership deletes: {len(delete_ranges)}",
            f"status/sector updates: {len(meta_changes)}",
            f"current additions: {len(current_added)}",
            f"current removals: {len(current_removed)}",
            f"added tickers: {fmt_tickers(current_added)}",
            f"removed tickers: {fmt_tickers(current_removed)}",
        ]

        if args.apply:
            apply_changes(con, upsert_ranges, delete_ranges, meta_changes)
            summary_lines.append("status: success")
        else:
            summary_lines.append("status: dry-run only, no DB write")

        write_summary(args.summary_out, summary_lines)
        print("\n".join(summary_lines))
        print(f"summary file: {args.summary_out}")
    finally:
        con.close()


if __name__ == "__main__":
    main()
