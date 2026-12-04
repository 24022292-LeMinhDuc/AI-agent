from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from ingestion.service import IngestionService, ParquetPartitionSink, TimescaleDBSink


def test_webhook_ingestion_maps_and_writes_one_file_per_date(tmp_path: Path):
    service = IngestionService(ParquetPartitionSink(tmp_path))
    result = service.ingest(
        scope_id="plant-a",
        records=[
            {"Date": "2025-01-01T00:00:00Z", "Energy kWh": 10.0},
            {"Date": "2025-01-01T00:01:00Z", "Energy kWh": 10.5},
            {"Date": "2025-01-02T00:00:00Z", "Energy kWh": 11.0},
        ],
        column_mapping={"Date": "timestamp", "Energy kWh": "kwh_total"},
    )

    assert result["rows_written"] == 3
    assert result["columns"] == ["timestamp", "kwh_total"]
    partitions = sorted(tmp_path.glob("scope_id=plant-a/date=*/part-*.parquet"))
    assert len(partitions) == 2
    restored = pd.concat([pd.read_parquet(path) for path in partitions], ignore_index=True)
    assert set(restored["scope_id"]) == {"plant-a"}
    assert sorted(restored["kwh_total"]) == [10.0, 10.5, 11.0]


def test_ingestion_rejects_bad_timestamps_and_unsafe_scope(tmp_path: Path):
    service = IngestionService(ParquetPartitionSink(tmp_path))
    with pytest.raises(ValueError, match="timestamp"):
        service.ingest(
            scope_id="plant-a",
            records=[{"Date": "not-a-date", "Energy kWh": 2}],
            column_mapping={"Date": "timestamp", "Energy kWh": "kwh_total"},
        )
    with pytest.raises(ValueError, match="scope_id"):
        service.ingest(
            scope_id="../outside",
            records=[{"Date": "2025-01-01", "Energy kWh": 2}],
            column_mapping={"Date": "timestamp", "Energy kWh": "kwh_total"},
        )


def test_timescale_adapter_requires_a_valid_connection_string():
    with pytest.raises(ValueError, match="DSN"):
        TimescaleDBSink("")
