from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sqlite3
import stat
from typing import Iterable

from .analyzer import Report, add_entry
from .parser import LogEntry, parse_line

SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT,
    ip TEXT NOT NULL,
    host TEXT NOT NULL,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    status INTEGER NOT NULL,
    body_bytes INTEGER NOT NULL,
    auth_prefix TEXT NOT NULL,
    request_time REAL,
    upstream_response_time REAL,
    raw TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_entries_ts ON entries(ts);
CREATE INDEX IF NOT EXISTS idx_entries_ip ON entries(ip);
CREATE INDEX IF NOT EXISTS idx_entries_status ON entries(status);
CREATE INDEX IF NOT EXISTS idx_entries_host ON entries(host);
CREATE TABLE IF NOT EXISTS ingest_sources (
    source TEXT PRIMARY KEY,
    device INTEGER NOT NULL,
    inode INTEGER NOT NULL,
    byte_offset INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);
"""

MIGRATIONS = {
    "model": "ALTER TABLE entries ADD COLUMN model TEXT NOT NULL DEFAULT '-'",
    "prompt_tokens": "ALTER TABLE entries ADD COLUMN prompt_tokens INTEGER NOT NULL DEFAULT 0",
    "completion_tokens": "ALTER TABLE entries ADD COLUMN completion_tokens INTEGER NOT NULL DEFAULT 0",
    "total_tokens": "ALTER TABLE entries ADD COLUMN total_tokens INTEGER NOT NULL DEFAULT 0",
    "cost_usd": "ALTER TABLE entries ADD COLUMN cost_usd REAL NOT NULL DEFAULT 0",
}


def connect(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(entries)").fetchall()}
    with conn:
        for column, sql in MIGRATIONS.items():
            if column not in columns:
                conn.execute(sql)


def _insert_batch(conn: sqlite3.Connection, rows: list[tuple], source_state: tuple | None = None) -> None:
    """Insert a batch and optionally save its source offset in one transaction."""
    with conn:
        if rows:
            conn.executemany(
                """
                INSERT INTO entries (
                    ts, ip, host, method, path, status, body_bytes, auth_prefix,
                    request_time, upstream_response_time, model, prompt_tokens,
                    completion_tokens, total_tokens, cost_usd, raw
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
        if source_state is not None:
            conn.execute(
                """
                INSERT INTO ingest_sources (source, device, inode, byte_offset, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(source) DO UPDATE SET
                    device = excluded.device,
                    inode = excluded.inode,
                    byte_offset = excluded.byte_offset,
                    updated_at = excluded.updated_at
                """,
                source_state,
            )


def ingest_lines(lines: Iterable[str], db_path: str | Path, batch_size: int = 1000) -> dict:
    conn = connect(db_path)
    parsed = 0
    failed = 0
    inserted = 0
    rows: list[tuple] = []

    def flush() -> None:
        nonlocal inserted, rows
        if not rows:
            return
        _insert_batch(conn, rows)
        inserted += len(rows)
        rows = []

    try:
        for line in lines:
            entry = parse_line(line)
            if not entry:
                failed += 1
                continue
            parsed += 1
            rows.append(_entry_to_row(entry))
            if len(rows) >= batch_size:
                flush()
    finally:
        flush()
        conn.close()

    return {"parsed": parsed, "failed": failed, "inserted": inserted}


def ingest_file(
    path: str | Path,
    db_path: str | Path,
    batch_size: int = 1000,
    max_line_length: int = 1024 * 1024,
) -> dict:
    """Resume a regular file import using a transactional byte-offset checkpoint.

    Only complete newline-terminated lines are consumed. A changed inode or a
    truncated file resets the offset to zero while preserving existing history.
    """
    if batch_size <= 0:
        raise ValueError("batch_size must be greater than 0")
    if max_line_length <= 0:
        raise ValueError("max_line_length must be greater than 0")

    source = str(Path(path).resolve())
    parsed = 0
    failed = 0
    inserted = 0
    rows: list[tuple] = []

    with Path(source).open("rb") as handle:
        file_stat = os.fstat(handle.fileno())
        if not stat.S_ISREG(file_stat.st_mode):
            raise ValueError("resumable ingest requires a regular file")

        conn = connect(db_path)
        try:
            previous = conn.execute(
                "SELECT device, inode, byte_offset FROM ingest_sources WHERE source = ?",
                (source,),
            ).fetchone()
            start_offset = 0
            reset = False
            if previous is not None:
                same_file = previous["device"] == file_stat.st_dev and previous["inode"] == file_stat.st_ino
                if same_file and 0 <= previous["byte_offset"] <= file_stat.st_size:
                    start_offset = previous["byte_offset"]
                else:
                    reset = True

            end_offset = start_offset
            handle.seek(start_offset)

            def flush(offset: int) -> None:
                nonlocal inserted, rows
                state = (
                    source,
                    file_stat.st_dev,
                    file_stat.st_ino,
                    offset,
                    datetime.now(timezone.utc).isoformat(),
                )
                _insert_batch(conn, rows, state)
                inserted += len(rows)
                rows = []

            while True:
                line_start = handle.tell()
                raw_line = handle.readline(max_line_length + 1)
                if not raw_line:
                    break

                too_long = len(raw_line) > max_line_length
                while too_long and not raw_line.endswith(b"\n"):
                    chunk = handle.readline(max_line_length + 1)
                    if not chunk:
                        break
                    raw_line = chunk

                if not raw_line.endswith(b"\n"):
                    # Keep a partial final line for the next invocation.
                    end_offset = line_start
                    break

                end_offset = handle.tell()
                if too_long:
                    failed += 1
                else:
                    entry = parse_line(raw_line.decode("utf-8", errors="replace"))
                    if entry:
                        parsed += 1
                        rows.append(_entry_to_row(entry))
                    else:
                        failed += 1

                if len(rows) >= batch_size:
                    flush(end_offset)

            # Advance past invalid lines too, even when there are no rows to insert.
            flush(end_offset)
        finally:
            conn.close()

    return {
        "parsed": parsed,
        "failed": failed,
        "inserted": inserted,
        "source": source,
        "start_offset": start_offset,
        "offset": end_offset,
        "reset": reset,
    }


def _entry_to_row(entry: LogEntry) -> tuple:
    return (
        entry.time.isoformat() if entry.time else None,
        entry.ip,
        entry.host,
        entry.method,
        entry.path,
        entry.status,
        entry.body_bytes,
        entry.auth_prefix,
        entry.request_time,
        entry.upstream_response_time,
        entry.model,
        entry.prompt_tokens,
        entry.completion_tokens,
        entry.total_tokens,
        entry.cost_usd,
        entry.raw,
    )


def report_from_db(db_path: str | Path, limit: int | None = None) -> Report:
    conn = connect(db_path)
    sql = "SELECT * FROM entries ORDER BY id"
    params: tuple = ()
    if limit is not None:
        sql += " DESC LIMIT ?"
        params = (limit,)
    rows = conn.execute(sql, params).fetchall()
    conn.close()

    report = Report(total=len(rows))
    # If newest rows were fetched DESC, make time range and output deterministic.
    for row in reversed(rows) if limit is not None else rows:
        entry = LogEntry(
            ip=row["ip"],
            time=_parse_iso(row["ts"]),
            method=row["method"],
            path=row["path"],
            protocol="-",
            status=row["status"],
            body_bytes=row["body_bytes"],
            host=row["host"],
            auth_prefix=row["auth_prefix"],
            request_time=row["request_time"],
            upstream_response_time=row["upstream_response_time"],
            model=row["model"],
            prompt_tokens=row["prompt_tokens"],
            completion_tokens=row["completion_tokens"],
            total_tokens=row["total_tokens"],
            cost_usd=row["cost_usd"],
            raw=row["raw"],
        )
        add_entry(report, entry)
    return report


def _parse_iso(value: str | None):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def hourly_counts(db_path: str | Path, limit: int | None = None) -> list[dict]:
    conn = connect(db_path)
    source = "entries"
    params: tuple[int, ...] = ()
    if limit is not None:
        source = "(SELECT * FROM entries ORDER BY id DESC LIMIT ?)"
        params = (limit,)
    if source not in ("entries", "(SELECT * FROM entries ORDER BY id DESC LIMIT ?)"):
        raise ValueError(f"invalid query source: {source!r}")
    rows = conn.execute(
        f"""
        SELECT substr(ts, 1, 13) AS hour, COUNT(*) AS requests,
               SUM(CASE WHEN status BETWEEN 200 AND 299 THEN 1 ELSE 0 END) AS ok,
               SUM(CASE WHEN status BETWEEN 400 AND 499 THEN 1 ELSE 0 END) AS client_errors,
               SUM(CASE WHEN status BETWEEN 500 AND 599 THEN 1 ELSE 0 END) AS server_errors
        FROM {source}
        WHERE ts IS NOT NULL
        GROUP BY hour
        ORDER BY hour
        """,
        params,
    ).fetchall()
    conn.close()
    return [dict(row) for row in rows]


def prune_db(db_path: str | Path, keep_days: int, now: str | datetime | None = None) -> dict:
    if keep_days <= 0:
        raise ValueError("keep_days must be greater than 0")
    current = _parse_now(now)
    cutoff = current - timedelta(days=keep_days)
    cutoff_text = cutoff.isoformat()
    conn = connect(db_path)
    with conn:
        cursor = conn.execute("DELETE FROM entries WHERE ts IS NOT NULL AND ts < ?", (cutoff_text,))
    deleted = cursor.rowcount if cursor.rowcount is not None else 0
    remaining = conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
    conn.close()
    return {"deleted": deleted, "remaining": remaining, "cutoff": cutoff_text}


def _parse_now(value: str | datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
