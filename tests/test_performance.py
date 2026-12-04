"""Opt-in performance ceilings for the large-data analysis paths.

Run with ``pytest -m slow tests/test_performance.py``. The one-minute input
contains 500,000 observations; baseline M&V first rolls it up to daily meter
readings because ``normalized_baseline`` deliberately accepts daily, hourly,
or shift-aligned samples rather than arbitrary one-minute intervals.
"""

from __future__ import annotations

import time
import tracemalloc

import numpy as np
import pandas as pd
import pytest

from energy_baseline import normalized_baseline
from tools import (
    clean,
    dashboard_analysis,
    seu_pareto,
    tariff_and_power_quality_analysis,
)


ROWS = 500_000
KWH_COLS = ["kwh_chiller", "kwh_compressed_air", "kwh_lighting"]
MIB = 1024 * 1024
TIME_LIMIT_SECONDS = {
    "clean": 180.0,
    "dashboard_analysis": 150.0,
    "seu_pareto": 120.0,
    "tariff_and_power_quality_analysis": 180.0,
    "normalized_baseline_pipeline": 120.0,
}
# tracemalloc tracks Python/NumPy allocations visible to Python's allocator;
# native allocations made inside DuckDB are not fully represented here.
PEAK_RAM_LIMIT_MIB = {
    "clean": 1536.0,
    "dashboard_analysis": 1536.0,
    "seu_pareto": 1024.0,
    "tariff_and_power_quality_analysis": 1536.0,
    "normalized_baseline_pipeline": 1024.0,
}
TARIFF = {"peak": 3000.0, "normal": 1800.0, "off_peak": 1100.0}


@pytest.fixture(scope="module")
def minute_data() -> pd.DataFrame:
    """Return reproducible one-minute telemetry spanning almost one year."""
    rng = np.random.default_rng(20261204)
    timestamp = pd.date_range("2025-01-01", periods=ROWS, freq="min")
    minute_of_day = np.arange(ROWS, dtype=np.int32) % (24 * 60)
    day_of_year = np.arange(ROWS, dtype=np.int32) // (24 * 60)
    temperature = 26.0 + 5.0 * np.sin(2 * np.pi * day_of_year / 365)
    temperature += rng.normal(0, 0.4, ROWS)

    production = 0.18 + 0.06 * (minute_of_day < 22 * 60)
    production += rng.normal(0, 0.01, ROWS)
    chiller = 2.1 + np.maximum(temperature - 22, 0) * 0.10 + rng.normal(0, 0.04, ROWS)
    compressed_air = 0.75 + 0.12 * (minute_of_day < 22 * 60) + rng.normal(0, 0.025, ROWS)
    lighting = 0.32 + 0.08 * (minute_of_day < 22 * 60) + rng.normal(0, 0.01, ROWS)
    chiller = np.maximum(chiller, 0.01)
    compressed_air = np.maximum(compressed_air, 0.01)
    lighting = np.maximum(lighting, 0.01)
    operating = np.where(minute_of_day < 22 * 60, 1.0, 0.0)
    tariff_period = np.select(
        [minute_of_day < 6 * 60, (minute_of_day >= 17 * 60) & (minute_of_day < 21 * 60)],
        ["off_peak", "peak"],
        default="normal",
    )

    frame = pd.DataFrame(
        {
            "timestamp": timestamp,
            "kwh_chiller": chiller,
            "kwh_compressed_air": compressed_air,
            "kwh_lighting": lighting,
            "kwh_total": chiller + compressed_air + lighting,
            "production_t": np.maximum(production, 0.01),
            "temp_c": temperature,
            "humidity_pct": 58.0 + 15.0 * np.sin(2 * np.pi * day_of_year / 365),
            "operating_hours": operating,
            "tariff_period": pd.Categorical(
                tariff_period, categories=["peak", "normal", "off_peak"]
            ),
            "peak_demand_kw": 190.0 + rng.normal(0, 4, ROWS),
            "power_factor": np.clip(0.92 + rng.normal(0, 0.025, ROWS), 0.82, 0.99),
        }
    )
    assert len(frame) == ROWS
    return frame


def _benchmark_limited(benchmark, operation, name: str) -> None:
    measurements: dict[str, float] = {}

    def measured_operation():
        tracemalloc.start()
        started = time.perf_counter()
        try:
            result = operation()
            elapsed = time.perf_counter() - started
            _, peak_bytes = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        measurements["seconds"] = elapsed
        measurements["peak_mib"] = peak_bytes / MIB
        assert result is not None, f"{name} returned no result"
        assert elapsed <= TIME_LIMIT_SECONDS[name], (
            f"{name} took {elapsed:.1f}s; limit is {TIME_LIMIT_SECONDS[name]:.1f}s"
        )
        assert measurements["peak_mib"] <= PEAK_RAM_LIMIT_MIB[name], (
            f"{name} traced {measurements['peak_mib']:.1f} MiB; "
            f"limit is {PEAK_RAM_LIMIT_MIB[name]:.1f} MiB"
        )
        return result

    benchmark.pedantic(
        measured_operation,
        iterations=1,
        rounds=1,
        warmup_rounds=0,
    )
    assert set(measurements) == {"seconds", "peak_mib"}


@pytest.mark.slow
def test_clean_large_dataset_performance(minute_data, benchmark):
    _benchmark_limited(
        benchmark,
        lambda: clean(minute_data, KWH_COLS),
        "clean",
    )


@pytest.mark.slow
def test_dashboard_analysis_large_dataset_performance(minute_data, benchmark):
    start = minute_data["timestamp"].min().date().isoformat()
    end = minute_data["timestamp"].max().date().isoformat()
    _benchmark_limited(
        benchmark,
        lambda: dashboard_analysis(
            minute_data, "day", KWH_COLS, start, end, TARIFF
        ),
        "dashboard_analysis",
    )


@pytest.mark.slow
def test_seu_pareto_large_dataset_performance(minute_data, benchmark):
    _benchmark_limited(
        benchmark,
        lambda: seu_pareto(minute_data, KWH_COLS, 0.8),
        "seu_pareto",
    )


@pytest.mark.slow
def test_tariff_and_power_quality_large_dataset_performance(minute_data, benchmark):
    config = {
        "tariff_vnd_per_kwh": TARIFF,
        "power_factor_penalty": {
            "min_pf": 0.9,
            "demand_charge_vnd_per_kw": 120_000.0,
        },
    }
    _benchmark_limited(
        benchmark,
        lambda: tariff_and_power_quality_analysis(minute_data, config),
        "tariff_and_power_quality_analysis",
    )


@pytest.mark.slow
def test_normalized_baseline_large_dataset_performance(minute_data, benchmark):
    first_day = minute_data["timestamp"].min().date().isoformat()
    last_day = minute_data["timestamp"].max().date().isoformat()
    reporting_start = "2025-10-01"

    def run_baseline_pipeline():
        # Roll one-minute meter reads into the daily intervals accepted by M&V.
        daily = minute_data.copy()
        daily["timestamp"] = daily["timestamp"].dt.normalize()
        aggregations = {column: "sum" for column in [*KWH_COLS, "production_t"]}
        aggregations["temp_c"] = "mean"
        daily = daily.groupby("timestamp", as_index=False).agg(aggregations)
        return normalized_baseline(
            daily,
            KWH_COLS,
            baseline_start=first_day,
            baseline_end="2025-09-30",
            reporting_start=reporting_start,
            reporting_end=last_day,
            drivers=["production_t"],
            granularity="daily",
        )

    _benchmark_limited(
        benchmark,
        run_baseline_pipeline,
        "normalized_baseline_pipeline",
    )
