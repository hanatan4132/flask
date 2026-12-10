"""SQLite storage for the latest phone-uploaded funding-rate snapshot."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from pathlib import Path
from typing import Any


def _database_path() -> str:
    # Set RATES_DB_PATH to a mounted disk path if the Render service has one.
    path = os.environ.get("RATES_DB_PATH") or os.path.join(
        tempfile.gettempdir(), "funding_rates.sqlite3"
    )
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    return path


def _connect() -> sqlite3.Connection:
    connection = sqlite3.connect(_database_path(), timeout=20)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout=20000")
    return connection


def initialize_database() -> None:
    with _connect() as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute(
            "CREATE TABLE IF NOT EXISTS rates ("
            "symbol TEXT PRIMARY KEY COLLATE NOCASE, payload TEXT NOT NULL)"
        )
        connection.execute(
            "CREATE TABLE IF NOT EXISTS app_state ("
            "state_key TEXT PRIMARY KEY, value_json TEXT NOT NULL)"
        )


def replace_snapshot(
    rates: list[dict[str, Any]], updated_at: Any, exchange_stats: dict[str, Any]
) -> int:
    """Atomically replace the current dataset after a phone upload."""
    if not isinstance(rates, list):
        raise ValueError("data 必須是陣列")
    normalized: dict[str, str] = {}
    for row in rates:
        if not isinstance(row, dict):
            continue
        symbol = str(row.get("symbol", "")).strip().upper()
        if not symbol:
            continue
        saved_row = dict(row)
        saved_row["symbol"] = symbol
        normalized[symbol] = json.dumps(saved_row, ensure_ascii=False, separators=(",", ":"))

    state = {
        "updated_at": updated_at if updated_at is not None else "?",
        "status": "updated",
        "exchange_stats": exchange_stats if isinstance(exchange_stats, dict) else {},
    }
    with _connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("DELETE FROM rates")
        connection.executemany(
            "INSERT INTO rates(symbol, payload) VALUES (?, ?)", normalized.items()
        )
        connection.executemany(
            "INSERT INTO app_state(state_key, value_json) VALUES (?, ?) "
            "ON CONFLICT(state_key) DO UPDATE SET value_json=excluded.value_json",
            [(key, json.dumps(value, ensure_ascii=False)) for key, value in state.items()],
        )
    return len(normalized)


def get_snapshot() -> dict[str, Any]:
    with _connect() as connection:
        rows = connection.execute("SELECT payload FROM rates ORDER BY symbol").fetchall()
        state_rows = connection.execute(
            "SELECT state_key, value_json FROM app_state"
        ).fetchall()
    state = {row["state_key"]: json.loads(row["value_json"]) for row in state_rows}
    data = [json.loads(row["payload"]) for row in rows]
    return {
        "count": len(data),
        "data": data,
        "updated_at": state.get("updated_at", "尚未收到資料"),
        "status": state.get("status", "waiting"),
        "exchange_stats": state.get("exchange_stats", {}),
    }


def get_symbol(symbol: str) -> dict[str, Any] | None:
    wanted = symbol.strip().upper()
    with _connect() as connection:
        row = connection.execute(
            "SELECT payload FROM rates WHERE symbol = ? COLLATE NOCASE", (wanted,)
        ).fetchone()
    return json.loads(row["payload"]) if row else None


def get_updated_at() -> Any:
    with _connect() as connection:
        row = connection.execute(
            "SELECT value_json FROM app_state WHERE state_key='updated_at'"
        ).fetchone()
    return json.loads(row[0]) if row else "尚未收到資料"


def _rate_values(row: dict[str, Any], exchange: str | None = None) -> list[tuple[str, float]]:
    output = []
    prefix = f"{exchange.lower()}_" if exchange else ""
    for key, value in row.items():
        if not key.endswith("_rate") or (prefix and not key.lower().startswith(prefix)):
            continue
        try:
            output.append((key[:-5], float(value)))
        except (TypeError, ValueError):
            continue
    return output


def query_all_symbols(
    symbol_search: str = "",
    exchange: str = "",
    rate_sign: str = "any",
    sort_by: str = "spread",
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    """Search and rank the full database, returning one bounded page of rows."""
    try:
        limit = min(50, max(1, int(limit)))
        offset = max(0, int(offset))
    except (TypeError, ValueError):
        raise ValueError("limit 和 offset 必須是整數")
    if rate_sign not in {"any", "positive", "negative"}:
        raise ValueError("rate_sign 必須是 any、positive 或 negative")
    if sort_by not in {"spread", "highest_rate", "lowest_rate", "symbol"}:
        raise ValueError("sort_by 不支援；可用 spread、highest_rate、lowest_rate、symbol")

    with _connect() as connection:
        records = connection.execute("SELECT payload FROM rates").fetchall()
        updated_row = connection.execute(
            "SELECT value_json FROM app_state WHERE state_key='updated_at'"
        ).fetchone()
    updated_at = json.loads(updated_row[0]) if updated_row else "尚未收到資料"
    search = (symbol_search or "").strip().upper()
    exchange = (exchange or "").strip().lower()
    matches = []
    for record in records:
        row = json.loads(record["payload"])
        if search and search not in str(row.get("symbol", "")).upper():
            continue
        rates = _rate_values(row, exchange or None)
        if exchange and not rates:
            continue
        if rate_sign == "positive" and not any(value > 0 for _, value in rates):
            continue
        if rate_sign == "negative" and not any(value < 0 for _, value in rates):
            continue
        values = [value for _, value in rates]
        matches.append({
            "symbol": row.get("symbol", ""),
            "rates": [
                {"exchange": name, "funding_rate": value,
                 "settlement_time": row.get(f"{name}_time")}
                for name, value in rates
            ],
            "highest_rate": max(values) if values else None,
            "lowest_rate": min(values) if values else None,
            "spread": max(values) - min(values) if values else None,
        })

    if sort_by == "symbol":
        matches.sort(key=lambda item: item["symbol"])
    elif sort_by == "lowest_rate":
        matches.sort(key=lambda item: item[sort_by] if item[sort_by] is not None else float("inf"))
    else:
        matches.sort(
            key=lambda item: item[sort_by] if item[sort_by] is not None else float("-inf"),
            reverse=sort_by != "lowest_rate",
        )
    total = len(matches)
    page = matches[offset:offset + limit]
    return {
        "updated_at": updated_at,
        "total_matches": total,
        "offset": offset,
        "limit": limit,
        "has_more": offset + len(page) < total,
        "sort_by": sort_by,
        "results": page,
    }
