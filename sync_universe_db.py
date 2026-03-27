#!/usr/bin/env python3
"""
Generate minimal SQL diff for universe updates (2 CSV -> 2 tables).

- sp500_ticker_start_end.csv -> membership_ranges
- sp500.csv                  -> ticker_meta

This script only reads DB state and writes a SQL file; it never executes DML.
"""

from __future__ import annotations

import argparse
import csv
import io
import os
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple

import duckdb

RANGES_DEFAULT = "sp500_ticker_start_end.csv"
MEMBERS_DEFAULT = "sp500.csv"
SQL_OUT_DIR_DEFAULT = "sql"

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


def ranges_map(rows: Iterable[MembershipRow]) -> Dict[Tuple[str, str], Optional[str]]:
    return {(r.ticker, r.start_date): r.end_date for r in rows}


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
    return {ticker: sorted(spans, key=lambda x: x.start_date)[-1] for ticker, spans in by_ticker.items()}


def validate_csv_consistency(ranges: List[MembershipRow], members: Dict[str, str]) -> Set[str]:
    open_set = open_ended_tickers(ranges)
    current_set = set(members.keys())

    members_not_open = sorted(current_set - open_set)
    open_not_members = sorted(open_set - current_set)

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


def build_added_meta_changes(
    current_added: Set[str],
    csv_members: Dict[str, str],
    existing: Dict[str, Tuple[str, str, str]],
) -> List[MetaChange]:
    out: List[MetaChange] = []
    for ticker in sorted(current_added):
        target_status = "active"
        sector = csv_members.get(ticker, "")
        source = "csv" if sector else ""
        prev = existing.get(ticker)
        if prev is None:
            out.append(MetaChange(ticker=ticker, status=target_status, sector=sector, sector_source=source))
            continue

        prev_status, _prev_sector, _prev_source = prev
        needs_status = prev_status != "active"
        if needs_status:
            out.append(
                MetaChange(
                    ticker=ticker,
                    status=target_status,
                    sector=sector,
                    sector_source=source,
                )
            )
    return out


def sql_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def sql_date_or_null(value: Optional[str]) -> str:
    if value is None:
        return "NULL"
    return f"CAST({sql_quote(value)} AS DATE)"


def render_membership_sql(upsert_ranges: List[MembershipRow]) -> List[str]:
    lines: List[str] = []
    if not upsert_ranges:
        lines.append("-- membership_ranges: no changes")
        return lines

    values = []
    for row in sorted(upsert_ranges, key=lambda r: (r.ticker, r.start_date)):
        values.append(
            "  ("
            + ", ".join(
                [
                    sql_quote(row.ticker),
                    f"CAST({sql_quote(row.start_date)} AS DATE)",
                    sql_date_or_null(row.end_date),
                    sql_quote("github_csv"),
                    "current_timestamp",
                ]
            )
            + ")"
        )

    lines.extend(
        [
            "-- membership_ranges upserts",
            "INSERT INTO membership_ranges (ticker, start_date, end_date, source, updated_at)",
            "VALUES",
            ",\n".join(values),
            "ON CONFLICT (ticker, start_date) DO UPDATE SET",
            "  end_date   = EXCLUDED.end_date,",
            "  updated_at = EXCLUDED.updated_at",
            "WHERE membership_ranges.end_date IS DISTINCT FROM EXCLUDED.end_date;",
        ]
    )
    return lines


def render_meta_sql(
    removed_tickers: Set[str],
    added_meta_changes: List[MetaChange],
) -> List[str]:
    lines: List[str] = []
    has_removed = bool(removed_tickers)
    has_added = bool(added_meta_changes)
    if not has_removed and not has_added:
        lines.append("-- ticker_meta: no changes")
        return lines

    if has_removed:
        removed_list = ", ".join(sql_quote(t) for t in sorted(removed_tickers))
        lines.extend(
            [
                "-- ticker_meta removed (status only)",
                "UPDATE ticker_meta",
                "SET status = 'removed',",
                "    updated_at = current_timestamp",
                f"WHERE ticker IN ({removed_list})",
                "  AND status IS DISTINCT FROM 'removed';",
            ]
        )

    if has_added:
        if has_removed:
            lines.append("")
        values = []
        for row in sorted(added_meta_changes, key=lambda r: r.ticker):
            values.append(
                "  ("
                + ", ".join(
                    [
                        sql_quote(row.ticker),
                        sql_quote(row.sector),
                        sql_quote(row.sector_source),
                        sql_quote(row.status),
                        "current_timestamp",
                    ]
                )
                + ")"
            )

        lines.extend(
            [
                "-- ticker_meta added (insert full row if missing; existing rows update status only)",
                "INSERT INTO ticker_meta (ticker, sector, sector_source, status, updated_at)",
                "VALUES",
                ",\n".join(values),
                "ON CONFLICT (ticker) DO UPDATE SET",
                "  status = EXCLUDED.status,",
                "  updated_at = EXCLUDED.updated_at;",
            ]
        )
    return lines


def render_sql_file(
    upsert_ranges: List[MembershipRow],
    removed_tickers: Set[str],
    added_meta_changes: List[MetaChange],
    current_added: Set[str],
    current_removed: Set[str],
) -> str:
    now = datetime.now(timezone.utc).isoformat()
    lines: List[str] = [
        f"-- generated_at_utc: {now}",
        "-- mode: generate-sql-only",
        f"-- current_additions: {len(current_added)}",
        f"-- current_removals: {len(current_removed)}",
        f"-- added_tickers: {', '.join(sorted(current_added)) if current_added else '-'}",
        f"-- removed_tickers: {', '.join(sorted(current_removed)) if current_removed else '-'}",
        "",
        "BEGIN TRANSACTION;",
        "",
    ]

    lines.extend(render_membership_sql(upsert_ranges))
    lines.append("")
    lines.extend(
        render_meta_sql(
            removed_tickers=removed_tickers,
            added_meta_changes=added_meta_changes,
        )
    )
    lines.extend(["", "COMMIT;", ""])
    return "\n".join(lines)


def write_text_file(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def fmt_tickers(items: Set[str]) -> str:
    if not items:
        return "-"
    return ", ".join(sorted(items))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate universe SQL diff from CSV vs DB")
    parser.add_argument("--ranges-csv", default=RANGES_DEFAULT)
    parser.add_argument("--members-csv", default=MEMBERS_DEFAULT)
    parser.add_argument("--sql-out", default="")
    parser.add_argument("--db-path", default=os.getenv("DB_PATH", ""))
    return parser.parse_args()


def resolve_sql_out(user_arg: str) -> Path:
    if user_arg:
        return Path(user_arg)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    return Path(SQL_OUT_DIR_DEFAULT) / f"universe_diff_{ts}.sql"


def main() -> None:
    args = parse_args()
    if not args.db_path:
        raise SystemExit("DB path is required (pass --db-path or set DB_PATH)")

    csv_ranges = parse_ranges_csv(read_local_file(args.ranges_csv))
    csv_members = parse_members_csv(read_local_file(args.members_csv))
    csv_current_set = validate_csv_consistency(csv_ranges, csv_members)

    csv_latest = latest_row_by_ticker(csv_ranges)

    con = duckdb.connect(args.db_path)
    try:
        db_ranges = fetch_db_ranges(con)
        db_map = ranges_map(db_ranges)
        db_current_set = open_ended_tickers(db_ranges)

        current_added = csv_current_set - db_current_set
        current_removed = db_current_set - csv_current_set
        delta_tickers = set(current_added | current_removed)

        # membership_ranges minimal updates for current delta tickers only
        upsert_by_key: Dict[Tuple[str, str], MembershipRow] = {}
        for ticker in sorted(delta_tickers):
            latest = csv_latest.get(ticker)
            if latest is None:
                continue
            key = (latest.ticker, latest.start_date)
            if key not in db_map or db_map[key] != latest.end_date:
                upsert_by_key[key] = latest
        upsert_ranges = list(upsert_by_key.values())

        # ticker_meta minimal updates for current delta tickers only
        existing = fetch_existing_meta(con, delta_tickers)
        added_meta_changes = build_added_meta_changes(
            current_added=current_added,
            csv_members=csv_members,
            existing=existing,
        )
    finally:
        con.close()

    sql_path = resolve_sql_out(args.sql_out)
    sql_content = render_sql_file(
        upsert_ranges=upsert_ranges,
        removed_tickers=current_removed,
        added_meta_changes=added_meta_changes,
        current_added=current_added,
        current_removed=current_removed,
    )
    write_text_file(sql_path, sql_content)

    output_lines = [
        "S&P 500 Universe SQL Diff",
        "mode: generate-sql-only",
        f"sql_out: {sql_path}",
        f"added tickers: {fmt_tickers(current_added)}",
        f"removed tickers: {fmt_tickers(current_removed)}",
        "status: success (sql generated, no db write)",
    ]
    print("\n".join(output_lines))


if __name__ == "__main__":
    main()
