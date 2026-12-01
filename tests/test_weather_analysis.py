"""Kiểm tra tính toán ngày độ, độ nhạy nhiệt và ghép thời tiết lịch sử."""

from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd
import pytest

import weather_panel
from tools import (
    dashboard_analysis,
    degree_days_summary,
    merge_historical_weather,
    weather_sensitivity_analysis,
)
from weather_api import DailyWeatherReading


def test_degree_days_summary_aggregates_subdaily_readings_by_calendar_day() -> None:
    """Dữ liệu nhiều mốc trong một ngày chỉ đóng góp một giá trị ngày độ."""
    df = pd.DataFrame({
        "timestamp": [
            "2026-01-01 08:00",
            "2026-01-01 16:00",
            "2026-01-02 08:00",
            "2026-01-02 16:00",
            "2026-01-03 12:00",
        ],
        "temp_c": [25.0, 29.0, 15.0, 17.0, 999.0],
        "outdoor_humidity_pct": [70.0, 80.0, 60.0, 65.0, -5.0],
    })

    summary = degree_days_summary(df, cdd_base_temp_c=24.0, hdd_base_temp_c=18.0)

    # Ngày 1: TB = 27°C => CDD=3, HDD=0; Ngày 2: TB = 16°C => CDD=0, HDD=2; Ngày 3 không hợp lệ.
    assert summary["total_days"] == 3
    assert summary["temp_days"] == 2
    assert summary["average_temp_c"] == pytest.approx(21.5)
    assert summary["min_temp_c"] == pytest.approx(16.0)
    assert summary["max_temp_c"] == pytest.approx(27.0)
    assert summary["cdd_total"] == pytest.approx(3.0)
    assert summary["hdd_total"] == pytest.approx(2.0)
    assert summary["average_humidity_pct"] == pytest.approx(68.75)


def test_weather_sensitivity_recommends_matching_ashrae_regime() -> None:
    dates = pd.date_range("2026-01-01", periods=14)
    temps_cool = np.array([20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31, 32, 33], dtype=float)
    cooling_kwh = 500 + 40 * np.maximum(temps_cool - 24.0, 0.0)
    cool_df = pd.DataFrame({"timestamp": dates, "temp_c": temps_cool, "kwh_total": cooling_kwh})
    cool_res = weather_sensitivity_analysis(cool_df, ["kwh_total"], cdd_base_temp_c=24.0, hdd_base_temp_c=18.0)
    assert cool_res["regime"] == "cooling_dominated"
    assert cool_res["recommended_baseline_model"] == "3pc"
    assert cool_res["r2_cdd"] == pytest.approx(1.0)

    temps_heat = np.array([8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21], dtype=float)
    heating_kwh = 300 + 30 * np.maximum(18.0 - temps_heat, 0.0)
    heat_df = pd.DataFrame({"timestamp": dates, "temp_c": temps_heat, "kwh_total": heating_kwh})
    heat_res = weather_sensitivity_analysis(heat_df, ["kwh_total"], cdd_base_temp_c=24.0, hdd_base_temp_c=18.0)
    assert heat_res["regime"] == "heating_dominated"
    assert heat_res["recommended_baseline_model"] == "3ph"

    flat_kwh = np.array([400, 405, 398, 402, 401, 399, 403, 400, 404, 397, 402, 401, 399, 400], dtype=float)
    flat_df = pd.DataFrame({"timestamp": dates, "temp_c": temps_cool, "kwh_total": flat_kwh})
    flat_res = weather_sensitivity_analysis(flat_df, ["kwh_total"])
    assert flat_res["regime"] == "weather_independent"
    assert flat_res["recommended_baseline_model"] == "ols"


def test_merge_historical_weather_preserves_existing_measurements_by_default() -> None:
    source = pd.DataFrame({
        "timestamp": ["2026-06-01", "2026-06-02", "2026-06-03"],
        "kwh_total": [1000.0, 1100.0, 1200.0],
        "temp_c": [29.0, None, 31.0],
    })
    daily = [
        DailyWeatherReading(date(2026, 6, 1), 26.0, 23.0, 29.0, 70.0),
        DailyWeatherReading(date(2026, 6, 2), 28.0, 24.0, 32.0, 75.0),
        DailyWeatherReading(date(2026, 6, 3), 27.0, 24.0, 30.0, 72.0),
    ]

    merged, stats = merge_historical_weather(source, daily, cdd_base_temp_c=24.0, overwrite_existing=False)
    assert source["temp_c"].tolist()[:1] == [29.0]
    assert pd.isna(source.loc[1, "temp_c"])
    assert merged["temp_c"].tolist() == [29.0, 28.0, 31.0]
    assert merged["cdd"].tolist() == [5.0, 4.0, 7.0]
    assert merged["outdoor_humidity_pct"].tolist() == [70.0, 75.0, 72.0]
    assert stats == {
        "matched_days": 1,
        "filled_temp_rows": 1,
        "filled_humidity_rows": 3,
        "total_rows": 3,
    }

    overwritten, stats_over = merge_historical_weather(
        source, daily, cdd_base_temp_c=24.0, overwrite_existing=True
    )
    assert overwritten["temp_c"].tolist() == [26.0, 28.0, 27.0]
    assert stats_over["matched_days"] == 3


def test_dashboard_analysis_includes_degree_days_and_store_helper() -> None:
    df = pd.DataFrame({
        "timestamp": pd.date_range("2026-07-01", periods=3),
        "kwh_total": [1000.0, 1200.0, 1100.0],
        "temp_c": [26.0, 28.0, 17.0],
        "outdoor_humidity_pct": [70.0, 74.0, 66.0],
    })
    result = dashboard_analysis(
        df, "day", ["kwh_total"], "2026-07-01", "2026-07-03", None,
        cdd_base_temp_c=24.0, hdd_base_temp_c=18.0,
    )
    summary = result["summary"]
    assert summary["cdd_total"] == pytest.approx(6.0)
    assert summary["hdd_total"] == pytest.approx(1.0)
    assert summary["min_temp_c"] == pytest.approx(17.0)
    assert summary["max_temp_c"] == pytest.approx(28.0)
    assert summary["average_humidity_pct"] == pytest.approx(70.0)

    store = {
        "df": df.copy(),
        "measured_df": df.copy(),
        "config": {"cdd_base_temp_c": 24.0, "hdd_base_temp_c": 18.0},
        "_derived_cache": {"old": 1},
        "analysis_results": {"dashboard": {}},
    }
    weather_panel._apply_weather_to_store(store, cdd_base=25.0, hdd_base=19.0)
    assert store["config"]["cdd_base_temp_c"] == 25.0
    assert store["df"]["cdd"].tolist() == [1.0, 3.0, 0.0]
    assert "_derived_cache" not in store
    assert "analysis_results" not in store
