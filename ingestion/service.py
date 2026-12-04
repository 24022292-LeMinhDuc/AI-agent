"""Normalize webhook/MQTT rows and write daily Parquet or Timescale batches."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

import pandas as pd

import mapping


class RecordSink(Protocol):
    def write(self, scope_id: str, frame: pd.DataFrame) -> int: ...


class ParquetPartitionSink:
    """Write immutable daily files beneath ``scope_id/date=YYYY-MM-DD``."""

    def __init__(self, root: str | Path = "data/ingested") -> None:
        self.root = Path(root)

    def write(self, scope_id: str, frame: pd.DataFrame) -> int:
        safe_scope = _safe_partition(scope_id)
        if "timestamp" not in frame:
            raise ValueError("Mapped ingestion records require a timestamp column.")
        timestamps = pd.to_datetime(frame["timestamp"], errors="coerce")
        if timestamps.isna().any():
            raise ValueError("Ingestion records contain invalid timestamps.")
        payload = frame.copy()
        payload["timestamp"] = timestamps
        payload["scope_id"] = safe_scope
        payload["_partition_day"] = timestamps.dt.strftime("%Y-%m-%d")
        written = 0
        for day, group in payload.groupby("_partition_day", sort=True):
            target_dir = self.root / f"scope_id={safe_scope}" / f"date={day}"
            target_dir.mkdir(parents=True, exist_ok=True)
            destination = target_dir / f"part-{uuid4().hex}.parquet"
            temporary = destination.with_suffix(".parquet.tmp")
            group = group.drop(columns="_partition_day")
            group.to_parquet(temporary, index=False, engine="pyarrow")
            os.replace(temporary, destination)
            written += len(group)
        return written


class TimescaleDBSink:
    """PostgreSQL/TimescaleDB writer storing canonical rows as JSONB payloads."""

    def __init__(self, dsn: str, table: str = "ve_measurements") -> None:
        if not dsn.strip():
            raise ValueError("TimescaleDB DSN is required.")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table):
            raise ValueError("TimescaleDB table must be a simple SQL identifier.")
        self.dsn = dsn
        self.table = table

    def write(self, scope_id: str, frame: pd.DataFrame) -> int:
        import psycopg
        from psycopg import sql

        safe_scope = _safe_partition(scope_id)
        if "timestamp" not in frame:
            raise ValueError("Mapped ingestion records require a timestamp column.")
        table = sql.Identifier(self.table)
        rows = [
            (safe_scope, pd.Timestamp(row["timestamp"]).to_pydatetime(), json.dumps(
                {key: _json_value(value) for key, value in row.items() if key != "timestamp"},
                ensure_ascii=False,
            ))
            for row in frame.to_dict(orient="records")
        ]
        with psycopg.connect(self.dsn) as connection:
            connection.execute(sql.SQL(
                "CREATE TABLE IF NOT EXISTS {} (scope_id TEXT NOT NULL, timestamp TIMESTAMPTZ NOT NULL, "
                "payload JSONB NOT NULL, PRIMARY KEY(scope_id, timestamp))"
            ).format(table))
            connection.executemany(sql.SQL(
                "INSERT INTO {} (scope_id, timestamp, payload) VALUES (%s, %s, %s::jsonb) "
                "ON CONFLICT (scope_id, timestamp) DO UPDATE SET payload = EXCLUDED.payload"
            ).format(table), rows)
        return len(rows)


class IngestionService:
    def __init__(self, sink: RecordSink | None = None) -> None:
        self.sink = sink or ParquetPartitionSink()

    def ingest(
        self,
        *,
        scope_id: str,
        records: list[dict[str, Any]],
        column_mapping: dict[str, str],
        unit_factors: dict[str, float] | None = None,
    ) -> dict[str, Any]:
        scope = _safe_partition(scope_id)
        if not records:
            raise ValueError("At least one telemetry record is required.")
        source = pd.DataFrame.from_records(records)
        mapped = mapping.apply_mapping(source, column_mapping, unit_factors)
        issues = mapping.validate_mapped_data(mapped)
        if issues:
            raise ValueError(" ".join(issues))
        count = self.sink.write(scope, mapped)
        return {
            "scope_id": scope,
            "rows_received": len(source),
            "rows_written": count,
            "columns": list(mapped.columns),
            "partition": "daily",
        }


def _safe_partition(scope_id: str) -> str:
    scope = str(scope_id).strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", scope) or scope in {".", ".."}:
        raise ValueError("scope_id contains characters that cannot be used as a partition key.")
    return scope


def _json_value(value: Any) -> Any:
    if pd.isna(value):
        return None
    if isinstance(value, (pd.Timestamp,)):
        return value.isoformat()
    if hasattr(value, "item"):
        return value.item()
    return value
