"""Kiểm tra đường cơ sở điện năng chuẩn hóa với dữ liệu biết trước."""

from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from energy_baseline import normalized_baseline


def test_hourly_coverage_adjustments_and_serial_correlation():
    times = pd.date_range("2026-12-30 00:30", periods=96, freq="1h")
    production = np.arange(96) % 8
    energy = 60 + 2. * production
    energy[:48] += np.sin(np.arange(48) * 0.45)
    energy[48:] -= 5
    source = pd.DataFrame({"timestamp": times, "production_t": production, "kwh_total": energy})
    source = source.drop(index=[10, 65])
    source.loc[72, "kwh_total"] = np.nan
    source.loc[74, "production_t"] = 1000
    # Một dòng trùng nhau và hai số đọc khác nhau cho cùng một giờ.
    source = pd.concat([source, source.loc[[0]], source.loc[[75]].assign(kwh_total=3)], ignore_index=True)
    result = normalized_baseline(
        source, ["kwh_total"], drivers=["production_t"], granularity="hourly",
        baseline_start="2026-12-30", baseline_end="2026-12-31",
        reporting_start="2027-01-01", reporting_end="2027-01-02",
        non_routine_adjustments=[{"start_date": "2027-01-01", "end_date": "2027-01-02",
                                  "delta_kwh_per_day": 24., "reason": "Tải phụ"}],
    )
    assert result["baseline"]["eligible_rows"] == 47
    assert result["baseline"]["duplicate_rows_removed"] == 1
    coverage = result["reporting"]
    assert coverage["expected_rows"] == 48 and coverage["observed_rows"] == 47
    assert coverage["eligible_rows"] == 44 and coverage["out_of_range_rows"] == 1
    assert result["nra_total_kwh"] == 44 and result["non_routine_adjustments"][0]["applied_days"] == 2
    assert result["ashrae14_check"]["observations"] == 47
    series = result["cusum_series"]
    assert len(series) == 44 and series[-1]["date"] == times[-1].isoformat()
    assert all(row["nra_kwh"] == 1 for row in series)
    assert series[-1]["cusum_kwh"] == pytest.approx(-result["summary"]["savings_kwh"])
    assert result["summary"]["expected_kwh"] == pytest.approx(sum(row["expected_kwh"] for row in series))
    assert result["summary"]["actual_kwh"] == pytest.approx(sum(row["actual_kwh"] for row in series))
    coefficients = result["model"]["coefficients"]
    residuals = energy[:48] - (coefficients["intercept"] + coefficients["production_t"] * production[:48])
    pairs = np.delete(np.arange(47), [9, 10])
    assert result["uncertainty"]["rho"] == pytest.approx(np.corrcoef(residuals[pairs], residuals[pairs + 1])[0, 1])
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("freq", ["30min", "2h", "1D"])
def test_hourly_mode_rejects_other_meter_resolutions(freq):
    times = pd.date_range("2027-01-01", "2027-01-04", freq=freq)
    source = pd.DataFrame({"timestamp": times, "production_t": times.hour, "kwh_total": 50 + times.hour})
    with pytest.raises(ValueError, match="bước 1 giờ"):
        normalized_baseline(source, ["kwh_total"], drivers=["production_t"], granularity="hourly",
                            baseline_start="2027-01-01", baseline_end="2027-01-02",
                            reporting_start="2027-01-03", reporting_end="2027-01-04")


@pytest.mark.parametrize("requested", ["towt", "auto"])
def test_hourly_towt_recovers_weekly_schedule_and_temperature_response(requested):
    times = pd.date_range("2026-01-05", periods=24 * 35, freq="h")
    slot = (24 * times.day_of_week + times.hour).to_numpy()
    rng = np.random.default_rng(772)
    temp = np.tile([10., 14., 17., 20., 23., 26., 29., 32.], len(times) // 8)
    rng.shuffle(temp)
    active = (slot < 120) & (times.hour >= 7) & (times.hour < 19)
    expected = 40 + slot % 7 + 100 * active + np.where(active, 4., 1.) * np.maximum(temp - (75 - 32) / 1.8, 0.)
    n = 24 * 28
    measured = expected.copy()
    measured[n:] -= 5
    df = pd.DataFrame({"timestamp": times, "kwh_total": measured, "temp_c": temp})
    # Một khung giờ có dữ liệu báo cáo nhưng chưa có số đo hợp lệ trong kỳ cơ sở.
    df.loc[(slot == 9) & (np.arange(len(times)) < n), "kwh_total"] = np.nan
    result = _fit_periods(df, n, drivers=[], model_type=requested, granularity="hourly")
    model = result["model"]
    assert model["model_type"] == "towt" and model["requested_model_type"] == requested
    assert model["drivers"] == ["temp_c"]
    assert len([key for key in model["coefficients"] if key.startswith("week_hour_")]) == 166
    assert any("above_75F" in key for key in model["coefficients"])
    check = result["ashrae14_check"]
    assert check["passed"] and (check["max_cv_rmse_pct"], check["max_abs_nmbe_pct"]) == (30, 10)
    assert check["observations"] == n - 4
    keep = slot[n:] != 9
    assert result["reporting"]["out_of_range_rows"] == 1
    assert [r["expected_kwh"] for r in result["cusum_series"]] == pytest.approx(expected[n:][keep])
    assert result["summary"]["savings_kwh"] == pytest.approx(167 * 5)
    assert result["uncertainty"]["confidence_level"] == .90
    assert result["uncertainty"]["confidence_interval_kwh"]["lower"] == pytest.approx(167 * 5)
    json.dumps(result, allow_nan=False)


def test_shift_uses_measured_intervals_daily_limits_and_calendar_overlap_for_nra():
    dates = pd.date_range("2026-03-01", periods=18)
    times = pd.DatetimeIndex([day + pd.Timedelta(hours=h) for day in dates for h in (6, 14, 23)])
    hours = np.tile([8., 9., 7.], len(dates))
    production = np.arange(len(times)) % 5
    energy = 30 + 2. * production + 3. * hours
    energy[times.day > 15] -= 4
    df = pd.DataFrame({"timestamp": times, "production_t": production, "operating_hours": hours, "kwh_total": energy})
    df.loc[7, "operating_hours"] = 10  # Ca 14:00 chỉ dài 9 giờ.
    df = df.loc[~((times.day == 17) & (times.hour == 14))].sample(frac=1, random_state=31)
    result = normalized_baseline(
        df, ["kwh_total"], baseline_start="2026-03-01", baseline_end="2026-03-15",
        reporting_start="2026-03-16", reporting_end="2026-03-18",
        drivers=["production_t", "operating_hours"], granularity="shift",
        mv_standards={"daily": {"max_cv_rmse_pct": 22}},
        non_routine_adjustments=[{"start_date": "2026-03-17", "end_date": "2026-03-17",
                                  "delta_kwh_per_day": 24., "reason": "Thêm phụ tải"}],
    )
    assert result["baseline"]["incomplete_rows"] == 1
    assert result["baseline"]["eligible_rows"] == 44
    assert result["reporting"]["expected_rows"] == 9 and result["reporting"]["eligible_rows"] == 8
    check = result["ashrae14_check"]
    assert check["granularity"] == "shift" and check["observations"] == 14 and check["max_cv_rmse_pct"] == 22
    assert check["passed"] and result["uncertainty"]["reporting_observations"] == 8
    assert result["non_routine_adjustments"][0]["applied_days"] == 1
    assert result["nra_total_kwh"] == pytest.approx(24 - 9)
    assert result["summary"]["savings_kwh"] == pytest.approx(8 * 4 + 15)
    assert len(result["cusum_series"]) == 3 and result["cusum_series"][-1]["cusum_kwh"] == pytest.approx(-47)
    json.dumps(result, allow_nan=False)


def test_shift_rejects_change_to_baseline_schedule():
    times = pd.date_range("2026-01-01", periods=18, freq="8h").to_series().reset_index(drop=True)
    times.iloc[-1] += pd.Timedelta(hours=1)
    df = pd.DataFrame({"timestamp": times, "production_t": range(18), "kwh_total": range(18)})
    with pytest.raises(ValueError, match="lịch ca kỳ cơ sở"):
        _fit_periods(df, 12, drivers=["production_t"], granularity="shift")


def test_shift_uncertainty_uses_only_adjacent_valid_shifts():
    times = pd.date_range("2026-02-01 06:00", periods=48, freq="8h")
    index = np.arange(len(times))
    production = index % 5
    energy = 80. + 2 * production + np.sin(index * .8)
    df = pd.DataFrame({"timestamp": times, "production_t": production, "kwh_total": energy})
    df.loc[11, "kwh_total"] = np.nan
    result = _fit_periods(df, 36, drivers=["production_t"], granularity="shift")
    coefficients = result["model"]["coefficients"]
    residual = energy[:36] - coefficients["intercept"] - coefficients["production_t"] * production[:36]
    pairs = np.delete(np.arange(35), [10, 11])
    interval = result["uncertainty"]["confidence_interval_kwh"]
    assert result["uncertainty"]["rho"] == pytest.approx(np.corrcoef(residual[pairs], residual[pairs + 1])[0, 1])
    assert interval["lower"] < result["summary"]["savings_kwh"] < interval["upper"]
    complete_days = np.arange(12) != 3
    daily_errors = residual.reshape(12, 3).sum(axis=1)[complete_days]
    daily_actual = energy[:36].reshape(12, 3).sum(axis=1)[complete_days]
    expected_cv = 100 * np.sqrt(daily_errors @ daily_errors / (11 - 2)) / daily_actual.mean()
    assert result["ashrae14_check"]["cvrmse_pct"] == pytest.approx(expected_cv)


def test_towt_collapses_unidentifiable_temperature_bins():
    times = pd.date_range("2026-01-05", periods=28 * 24, freq="h")
    temp = np.where((np.arange(len(times)) // 168) % 2, 30., 20.)
    df = pd.DataFrame({"timestamp": times, "temp_c": temp, "kwh_total": 40 + times.hour + temp})
    result = _fit_periods(df, 21 * 24, drivers=[], model_type="towt", granularity="hourly")
    assert result["model"]["coefficients"]["all_temp_c"] == pytest.approx(1.)
    assert result["summary"]["savings_kwh"] == pytest.approx(0., abs=1e-8)


@pytest.mark.parametrize("granularity", ["daily", "shift", "monthly"])
def test_towt_rejects_non_hourly_granularity(granularity: str) -> None:
    times = pd.date_range("2026-01-01", periods=10, freq="D")
    df = pd.DataFrame({"timestamp": times, "temp_c": np.linspace(15, 30, 10), "kwh_total": 100.0})
    with pytest.raises(ValueError, match="TOWT"):
        _fit_periods(df, 7, drivers=[], model_type="towt", granularity=granularity)


def test_hourly_towt_supports_additional_operating_drivers() -> None:
    times = pd.date_range("2026-01-05", periods=24 * 35, freq="h")
    rng = np.random.default_rng(19)
    temp = np.tile([12., 16., 20., 24., 28., 32., 18., 22.], len(times) // 8)
    rng.shuffle(temp)
    production = (rng.integers(1, 7, size=len(times))).astype(float)
    slot = (24 * times.day_of_week + times.hour).to_numpy()
    active = (slot < 120) & (times.hour >= 7) & (times.hour < 19)
    expected = (
        50. + 3. * production + 80. * active
        + np.where(active, 4., 1.) * np.maximum(temp - (75 - 32) / 1.8, 0.)
    )
    n = 24 * 28
    measured = expected.copy()
    measured[n:] -= 4.0
    df = pd.DataFrame({"timestamp": times, "production_t": production, "temp_c": temp, "kwh_total": measured})
    result = _fit_periods(df, n, drivers=["production_t"], model_type="towt", granularity="hourly")
    model = result["model"]
    assert model["model_type"] == "towt"
    assert model["drivers"] == ["production_t", "temp_c"]
    assert model["coefficients"]["production_t"] == pytest.approx(3.0)
    assert result["summary"]["savings_kwh"] == pytest.approx(4.0 * 7 * 24)
    assert result["ashrae14_check"]["passed"] is True


@pytest.mark.parametrize(
    ("noise", "overrides", "passes"),
    [
        (26.5, None, True),
        (32.0, None, False),
        (26.5, {"hourly": {"max_cv_rmse_pct": 25.0}}, False),
    ],
)
def test_hourly_ashrae_check_applies_hourly_thresholds_and_overrides(
    noise: float, overrides: dict | None, passes: bool,
) -> None:
    times = pd.date_range("2026-01-01", periods=96, freq="h")
    production = np.tile([1.0, 2.0, 3.0, 4.0], 24)
    residual = noise * np.tile([1.0, -1.0, -1.0, 1.0], 24)
    source = pd.DataFrame({
        "timestamp": times,
        "production_t": production,
        "kwh_total": 90.0 + 4.0 * production + residual,
    })
    result = _fit_periods(source, 72, drivers=["production_t"], granularity="hourly", mv_standards=overrides)
    check = result["ashrae14_check"]
    assert check["granularity"] == "hourly"
    assert check["max_cv_rmse_pct"] == (25.0 if overrides else 30.0)
    assert check["max_abs_nmbe_pct"] == 10.0
    assert check["passed"] is passes
    assert check["cv_rmse_pass"] is passes
    assert check["nmbe_pass"] is True


def test_auto_mode_uses_towt_only_at_hourly_and_falls_back_without_temp() -> None:
    times = pd.date_range("2026-01-05", periods=24 * 28, freq="h")
    production = (np.arange(len(times)) % 6).astype(float)
    no_temp = pd.DataFrame({
        "timestamp": times,
        "production_t": production,
        "kwh_total": 50.0 + 3.0 * production,
    })
    hourly_fallback = _fit_periods(no_temp, 21 * 24, drivers=["production_t"], model_type="auto", granularity="hourly")
    assert hourly_fallback["model"]["model_type"] == "ols"

    daily_times = pd.date_range("2026-01-05", periods=35, freq="D")
    daily_temp = np.tile([16.0, 18.0, 22.0, 26.0, 30.0], 7)
    daily_prod = (np.arange(len(daily_times)) % 5 + 1).astype(float)
    daily_df = pd.DataFrame({
        "timestamp": daily_times,
        "production_t": daily_prod,
        "temp_c": daily_temp,
        "kwh_total": 100.0 + 4.0 * daily_prod + 2.0 * np.maximum(daily_temp - 22.0, 0.0),
    })
    daily_auto = _fit_periods(daily_df, 28, drivers=["production_t"], model_type="auto", granularity="daily")
    assert daily_auto["model"]["model_type"] == "3pc"


@pytest.mark.parametrize(
    ("freq", "periods", "train_rows", "expected_msg"),
    [
        ("1h", 72, 48, "lặp lại theo ngày"),
        ("1D", 14, 10, "nhiều mốc bắt đầu ca"),
    ],
)
def test_shift_rejects_hourly_or_single_daily_timestamps(
    freq: str, periods: int, train_rows: int, expected_msg: str,
) -> None:
    times = pd.date_range("2026-01-01", periods=periods, freq=freq)
    df = pd.DataFrame({"timestamp": times, "production_t": np.arange(periods) % 4, "kwh_total": 50.0 + np.arange(periods)})
    with pytest.raises(ValueError, match=expected_msg):
        _fit_periods(df, train_rows, drivers=["production_t"], granularity="shift")


def test_hourly_drops_rows_exceeding_one_operating_hour() -> None:
    times = pd.date_range("2026-01-01", periods=72, freq="h")
    hours = np.where(np.arange(72) % 2 == 0, 0.75, 0.25)
    hours[4] = 1.5
    df = pd.DataFrame({
        "timestamp": times,
        "operating_hours": hours,
        "kwh_total": 20.0 + 10.0 * hours,
    })
    result = _fit_periods(df, 48, drivers=["operating_hours"], granularity="hourly")
    assert result["baseline"]["incomplete_rows"] == 1
    assert result["baseline"]["eligible_rows"] == 47


def test_normalizes_energy_to_reporting_conditions_and_compares_same_days() -> None:
    """Các điều kiện hai kỳ khác nhau vẫn thu được chênh lệch biết trước."""
    production = np.array([5, 3, 4, 5, 7, 6, 5, 6, 3], dtype=float)
    cooling = np.array([0, 1, 3, 2, 4, 1, 2, 3, 0], dtype=float)
    electricity = 30 + 2 * production + 4 * cooling
    saved_kwh = np.array([0, 0, 0, 0, 0, 0, 6, 6, 6], dtype=float)
    original = pd.DataFrame(
        {
            "timestamp": pd.date_range("2025-01-26", periods=len(electricity)),
            "production_t": production,
            "cdd": cooling,
            "kwh_production": electricity * 0.75 - saved_kwh,
            "kwh_chiller": electricity * 0.25,
        }
    )

    result = normalized_baseline(
        original,
        ["kwh_production", "kwh_chiller"],
        baseline_start="2025-01-26",
        baseline_end="2025-01-31",
        reporting_start="2025-02-01",
        reporting_end="2025-02-03",
        drivers=["production_t", "cdd"],
    )

    assert result["model"]["coefficients"] == pytest.approx(
        {"intercept": 30, "production_t": 2, "cdd": 4}
    )
    assert result["model"]["r2"] == pytest.approx(1)
    assert result["model"]["adjusted_r2"] == pytest.approx(1)
    assert result["reporting"]["eligible_rows"] == 3
    assert result["reporting"]["coverage_pct"] == 100
    expected = electricity[6:].sum()
    assert result["summary"] == pytest.approx(
        {
            "actual_kwh": expected - 18,
            "expected_kwh": expected,
            "savings_kwh": 18,
            "savings_pct": 100 * 18 / expected,
        }
    )
    assert result["monthly"][0]["savings_kwh"] == pytest.approx(18)
    assert result["warnings"] == []
    assert "actual_kwh" not in original
    json.dumps(result, allow_nan=False)


def test_uses_residual_degrees_of_freedom_for_fit_diagnostics() -> None:
    """SSE 12, mean 17 và SST 82 cho số liệu nhiễu trực giao với biến giải thích."""
    production = np.array([1, 2, 3, 4, 5, 6, 4], dtype=float)
    residual = np.array([1, -2, 1, 1, -2, 1, 0], dtype=float)
    source = pd.DataFrame(
        {
            "timestamp": pd.date_range("2025-01-01", periods=len(production)),
            "production_t": production,
            "kwh_production": 10 + 2 * production + residual,
        }
    )

    result = normalized_baseline(
        source,
        ["kwh_production"],
        baseline_start="2025-01-01",
        baseline_end="2025-01-06",
        reporting_start="2025-01-07",
        reporting_end="2025-01-07",
        drivers=["production_t"],
    )

    model = result["model"]
    assert model["degrees_of_freedom"] == 4
    assert model["r2"] == pytest.approx(1 - 12 / 82)
    assert model["adjusted_r2"] == pytest.approx(1 - (12 / 82) * 5 / 4)
    assert model["cvrmse_pct"] == pytest.approx(np.sqrt(12 / 4) / 17 * 100)
    assert model["nmbe_pct"] == pytest.approx(0, abs=1e-10)
    assert result["summary"]["savings_kwh"] == pytest.approx(0, abs=1e-10)


def test_drops_incomplete_and_conflicting_measurements_before_modeling() -> None:
    dates = [
        "2025-01-01", "2025-01-02", "2025-01-02", "2025-01-03", "2025-01-03",
        "2025-01-05", "2025-02-02", "2025-02-03", "2025-02-04", "invalid",
    ]
    source = pd.DataFrame(
        {
            "timestamp": dates,
            "production_t": [1, 2, 2, 3, 3, 4, 3, 4, 3, 3],
            "kwh_production": [11, 12, 12, 13, 99, 14, 10, 5, 5, 8],
            "kwh_chiller": [1, 2, 2, 3, 3, 4, 2, None, -1, 2],
        }
    )

    result = normalized_baseline(
        source,
        ["kwh_production", "kwh_chiller"],
        baseline_start="2025-01-01",
        baseline_end="2025-01-05",
        reporting_start="2025-02-01",
        reporting_end="2025-02-04",
        drivers=["production_t"],
    )

    baseline = result["baseline"]
    reporting = result["reporting"]
    assert baseline["expected_rows"] == 5
    assert baseline["observed_rows"] == 4
    assert baseline["eligible_rows"] == 3
    assert baseline["duplicate_rows_removed"] == 1
    assert baseline["conflicting_timestamp_rows"] == 2
    assert baseline["missing_rows"] == baseline["incomplete_rows"] == 1
    assert result["invalid_timestamp_rows"] == 1
    assert reporting["expected_rows"] == 4
    assert reporting["observed_rows"] == 3
    assert reporting["incomplete_rows"] == 2
    assert reporting["eligible_rows"] == 1
    assert reporting["coverage_pct"] == 25
    assert result["summary"]["actual_kwh"] == 12
    assert result["summary"]["expected_kwh"] == pytest.approx(16)


def test_excludes_unseen_drivers_and_negative_predictions() -> None:
    source = pd.DataFrame(
        {
            "timestamp": [*pd.date_range("2025-01-01", periods=8), pd.Timestamp("2025-02-03")],
            "production_t": [0, 1, 2, 3, 4, 0, 5, 2, None],
            "kwh_production": [0, 0, 0, 0, 100, 8, 15, 26, None],
        }
    )

    result = normalized_baseline(
        source,
        ["kwh_production"],
        baseline_start="2025-01-01",
        baseline_end="2025-01-05",
        reporting_start="2025-01-06",
        reporting_end="2025-02-03",
        drivers=["production_t"],
    )

    assert result["reporting"]["eligible_rows"] == 1
    assert result["reporting"]["out_of_range_rows"] == 1
    assert result["reporting"]["negative_prediction_rows"] == 1
    assert result["summary"]["expected_kwh"] == pytest.approx(20)
    assert result["summary"]["savings_kwh"] == pytest.approx(-6)
    assert result["monthly"][1]["month"] == "2025-02"
    assert result["monthly"][1]["eligible_rows"] == 0
    assert result["monthly"][1]["actual_kwh"] is None


def test_keeps_no_comparable_day_distinct_from_zero_energy() -> None:
    source = pd.DataFrame(
        {
            "timestamp": pd.date_range("2025-01-01", periods=5),
            "production_t": [1, 2, 3, 2, 8],
            "kwh_production": [0, 0, 0, 2, 50],
        }
    )
    kwargs = {
        "baseline_start": "2025-01-01",
        "baseline_end": "2025-01-03",
        "drivers": ["production_t"],
    }

    zero = normalized_baseline(
        source, ["kwh_production"], reporting_start="2025-01-04", reporting_end="2025-01-04",
        **kwargs,
    )
    empty = normalized_baseline(
        source, ["kwh_production"], reporting_start="2025-01-05", reporting_end="2025-01-05",
        **kwargs,
    )

    assert zero["model"]["r2"] is None
    assert zero["model"]["cvrmse_pct"] is None
    assert zero["summary"] == {
        "actual_kwh": 2.0, "expected_kwh": 0.0, "savings_kwh": -2.0, "savings_pct": None,
    }
    assert empty["reporting"]["eligible_rows"] == 0
    assert all(value is None for value in empty["summary"].values())


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("rank", "phụ thuộc tuyến tính"),
        ("samples", "ít nhất 4 khoảng đo hợp lệ"),
        ("constant", "có biến giữ nguyên"),
        ("overlap", "kết thúc trước ngày bắt đầu"),
        ("calendar", "YYYY-MM-DD hợp lệ"),
        ("outside", "phạm vi ngày của dữ liệu nguồn"),
        ("subdaily", "nhiều mốc đo riêng biệt"),
    ],
)
def test_rejects_unsuitable_periods_or_models(change: str, expected: str) -> None:
    source = pd.DataFrame(
        {
            "timestamp": list(pd.date_range("2025-01-01", periods=7).astype(str)),
            "production_t": [1, 2, 3, 4, 5, 4, 3],
            "cdd": [1, 2, 1, 2, 3, 2, 1],
            "kwh_production": [11, 12, 13, 14, 15, 13, 13],
        }
    )
    args = {
        "baseline_start": "2025-01-01",
        "baseline_end": "2025-01-05",
        "reporting_start": "2025-01-06",
        "reporting_end": "2025-01-07",
        "drivers": ["production_t", "cdd"],
    }
    if change == "rank":
        source["cdd"] = source["production_t"] * 2
    elif change == "samples":
        args["baseline_end"] = "2025-01-03"
    elif change == "constant":
        source["cdd"] = 0
    elif change == "overlap":
        args["reporting_start"] = "2025-01-05"
    elif change == "calendar":
        args["reporting_end"] = "2025-02-30"
    elif change == "outside":
        args["reporting_end"] = "2030-01-01"
    elif change == "subdaily":
        source.loc[5, "timestamp"] = "2025-01-07T01:00:00+07:00"

    with pytest.raises(ValueError, match=expected):
        normalized_baseline(source, ["kwh_production"], **args)


def _fit_periods(source: pd.DataFrame, n: int, **kwargs) -> dict:
    dates = source["timestamp"].dt.strftime("%Y-%m-%d")
    return normalized_baseline(
        source, ["kwh_total"],
        baseline_start=dates.iloc[0], baseline_end=dates.iloc[n - 1],
        reporting_start=dates.iloc[n], reporting_end=dates.iloc[-1],
        **kwargs,
    )


@pytest.mark.parametrize(
    ("model_type", "heating_base", "cooling_base"),
    [("3pc", None, 22), ("3ph", 19, None), ("4p", 20, 20), ("5p", 18, 24), ("auto", None, 22)],
)
def test_change_points_recover_known_breaks_and_operating_driver(
    model_type: str, heating_base: float | None, cooling_base: float | None,
) -> None:
    temp = np.tile(np.arange(10., 31., 0.5), 3)
    hours = 8 + np.arange(len(temp)) % 5
    energy = 50 + 2 * hours.astype(float)
    if heating_base is not None:
        energy += 3 * np.maximum(heating_base - temp, 0)
    if cooling_base is not None:
        energy += 4 * np.maximum(temp - cooling_base, 0)
    energy[84:] -= 10
    source = pd.DataFrame({
        "timestamp": pd.date_range("2025-01-01", periods=len(temp)),
        "temp_c": temp, "operating_hours": hours, "kwh_total": energy,
    })
    result = _fit_periods(source, 84, drivers=["operating_hours"], model_type=model_type)
    model = result["model"]
    assert model["model_type"] == ("3pc" if model_type == "auto" else model_type)
    expected_break = {"heating": 18, "cooling": 24} if model_type == "5p" else (
        cooling_base if cooling_base is not None else heating_base
    )
    assert model["balance_temp_c"] == expected_break
    assert model["coefficients"]["operating_hours"] == pytest.approx(2)
    assert result["summary"]["savings_kwh"] == pytest.approx(420)
    assert result["ashrae14_check"]["passed"]
    json.dumps(result, allow_nan=False)


def test_hdd_uses_configurable_base_and_accepts_negative_outdoor_temperatures() -> None:
    temp = np.array([-5, 0, 3, 10, 15, 18, 20, 0, 10, 18])
    energy = 40 + 7 * np.maximum(16 - temp, 0)
    source = pd.DataFrame({
        "timestamp": pd.date_range("2025-01-01", periods=len(temp)),
        "temp_c": temp, "kwh_total": energy,
    })
    result = _fit_periods(source, 7, drivers=["hdd"], hdd_base_temp_c=16)
    assert result["model"]["coefficients"]["hdd"] == pytest.approx(7)
    assert result["reporting"]["eligible_rows"] == 3
    assert result["model"]["hdd_base_temp_c"] == 16


def test_vif_of_correlated_drivers_matches_inverse_correlation() -> None:
    production = np.arange(1., 41.)
    hours = 6 + production / 4 + np.sin(production) / 4
    energy = 80 + 3 * production + 2 * hours + np.cos(production)
    source = pd.DataFrame({
        "timestamp": pd.date_range("2025-01-01", periods=len(production)),
        "production_t": production, "operating_hours": hours, "kwh_total": energy,
    })
    result = _fit_periods(source, 35, drivers=["production_t", "operating_hours"])
    expected = 1 / (1 - np.corrcoef(production[:35], hours[:35])[0, 1] ** 2)
    rows = {row["feature"]: row for row in result["coefficients"]}
    assert rows["intercept"]["vif"] is None
    for name in ("production_t", "operating_hours"):
        assert rows[name]["vif"] == pytest.approx(expected)
        assert rows[name]["p_value"] is not None
    assert result["ashrae14_check"]["vif_warnings"] == ["production_t", "operating_hours"]


def test_nra_and_cusum_use_only_matched_days_and_preserve_sign() -> None:
    source = pd.DataFrame({
        "timestamp": pd.date_range("2025-01-01", periods=10),
        "production_t": [1, 2, 3, 4, 5, 6, 2, 3, 4, 10],
        "kwh_total": [102, 104, 106, 108, 110, 112, 99, 100, 103, 110],
    })
    adjustments = [
        {"start_date": "2025-01-06", "end_date": "2025-01-10", "delta_kwh_per_day": 3, "reason": "Add load"},
        {"start_date": "2025-01-08", "end_date": "2025-01-08", "delta_kwh_per_day": -2, "reason": "Remove load"},
    ]
    result = _fit_periods(source, 6, drivers=["production_t"], non_routine_adjustments=adjustments)
    assert result["nra_total_kwh"] == 7
    assert result["summary"]["expected_kwh"] == pytest.approx(318)
    assert result["summary"]["savings_kwh"] == pytest.approx(23)
    assert result["summary"]["savings_pct"] == pytest.approx(100 * 23 / 325)
    assert result["monthly"][0]["nra_total_kwh"] == 7
    assert [point["date"] for point in result["cusum_series"]] == ["2025-01-07", "2025-01-08", "2025-01-09"]
    assert [point["daily_diff_kwh"] for point in result["cusum_series"]] == pytest.approx([-8, -7, -8])
    assert [point["cusum_kwh"] for point in result["cusum_series"]] == pytest.approx([-8, -15, -23])


@pytest.mark.parametrize(("noise", "passes"), [(1, True), (40, False)])
def test_ashrae_daily_check_applies_configured_cv_rmse_threshold(noise: float, passes: bool) -> None:
    production = np.tile([1, 2, 3, 4], 6)
    residual = noise * np.tile([1, -1, -1, 1], 6)
    source = pd.DataFrame({
        "timestamp": pd.date_range("2025-01-01", periods=len(production)),
        "production_t": production, "kwh_total": 60 + 3 * production + residual,
    })
    result = _fit_periods(source, 20, drivers=["production_t"])
    check = result["ashrae14_check"]
    assert check["passed"] is passes
    assert check["cv_rmse_pass"] is passes
    assert check["nmbe_pass"] is True
    assert check["granularity"] == "daily"


def test_monthly_check_uses_only_full_baseline_months() -> None:
    dates = pd.date_range("2025-01-02", "2025-06-05")
    production = np.arange(len(dates)) % 7 + 1
    source = pd.DataFrame({
        "timestamp": dates, "production_t": production, "kwh_total": 120 + production * 4,
    })
    n = int((dates < "2025-06-01").sum())
    result = _fit_periods(source, n, drivers=["production_t"], granularity="monthly")
    check = result["ashrae14_check"]
    assert check["granularity"] == "monthly"
    assert check["observations"] == 4
    assert check["max_cv_rmse_pct"] == 15
    assert check["max_abs_nmbe_pct"] == 5
    assert check["passed"] is True


@pytest.mark.parametrize(("daily_savings", "significant"), [(15, True), (1, False)])
def test_fsu_matches_annex_b_with_serial_correlation(daily_savings: float, significant: bool) -> None:
    from scipy.stats import t

    n, m = 60, 10
    production = np.tile(np.arange(1., 11.), 7)
    energy = 90 + 3 * production
    energy[:n] += 4 * np.sin(np.arange(n) * 0.7)
    energy[n:] -= daily_savings
    source = pd.DataFrame({
        "timestamp": pd.date_range("2025-01-01", periods=n + m),
        "production_t": production, "kwh_total": energy,
    })
    result = _fit_periods(source, n, drivers=["production_t"])
    fitted = result["model"]["coefficients"]
    fit = fitted["intercept"] + fitted["production_t"] * production[:n]
    residual = energy[:n] - fit
    rho = np.corrcoef(residual[1:], residual[:-1])[0, 1]
    assert rho > 0.5
    n_effective = n * (1 - rho) / (1 + rho)
    dof = n_effective - 2
    mse = np.sum(residual ** 2) / dof
    summary = result["summary"]
    scale = 1.26 * (summary["expected_kwh"] / m / energy[:n].mean()) * np.sqrt(mse * (1 + 2 / n_effective) * m)
    uncertainty = result["uncertainty"]
    assert uncertainty["rho"] == pytest.approx(rho)
    assert uncertainty["n_effective"] == pytest.approx(n_effective)
    for level in (90, 95):
        half_width = t.ppf((1 + level / 100) / 2, dof) * scale
        assert uncertainty[f"fsu_{level}_pct"] == pytest.approx(100 * half_width / summary["savings_kwh"])
    assert result["statistically_significant_savings"] is significant
