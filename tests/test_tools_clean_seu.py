"""Kiểm tra làm sạch số đo và phân tích SEU."""

import numpy as np
import pandas as pd
import pytest
from pandas.testing import assert_frame_equal

from tools import clean, seu_pareto


def test_clean_drops_sensor_errors_and_only_fills_short_gaps() -> None:
    """Kiểm tra số âm, nội suy ngắn và giữ nguyên khoảng trống dài."""
    original = pd.DataFrame(
        {
            "kwh_chiller": [100.0, -999.0, 300.0, np.nan, np.nan, np.nan, np.nan, 200.0],
            "kwh_lighting": [10.0, 10.0, 10.0, 10.0, 10.0, 10.0, 10.0, 10.0],
        }
    )
    original_copy = original.copy(deep=True)

    cleaned, report = clean(original, ["kwh_chiller", "kwh_lighting"])

    assert_frame_equal(original, original_copy)
    assert cleaned.loc[1, "kwh_chiller"] == 200.0
    assert cleaned.loc[3:6, "kwh_chiller"].isna().all()
    assert report["kwh_chiller"] == {
        "removed": 1,
        "interpolated": 1,
        "missing": 4,
    }
    assert report["kwh_lighting"] == {
        "removed": 0,
        "interpolated": 0,
        "missing": 0,
    }


def test_hampel_detects_edge_spike_with_zero_mad() -> None:
    """Số đo cuối chuỗi lệch khỏi cửa sổ cục bộ có MAD bằng 0."""
    df = pd.DataFrame({"kwh_equipment": [10.0] * 100 + [1000.0]})

    cleaned, report = clean(df, ["kwh_equipment"])

    assert pd.isna(cleaned.loc[100, "kwh_equipment"])
    assert report["kwh_equipment"] == {
        "removed": 1,
        "interpolated": 0,
        "missing": 1,
    }


def test_seu_pareto_shares_and_includes_item_crossing_threshold() -> None:
    """Kiểm tra tỷ trọng, thứ tự Pareto và quy tắc SEU vượt ngưỡng."""
    df = pd.DataFrame(
        {
            "kwh_chiller": [70.0],
            "kwh_production": [20.0],
            "kwh_lighting": [10.0],
        }
    )

    result = seu_pareto(df, ["kwh_chiller", "kwh_production", "kwh_lighting"], 0.8)

    assert result.index.tolist() == ["kwh_chiller", "kwh_production", "kwh_lighting"]
    assert np.isclose(result["share"].sum(), 1.0)
    assert result["is_seu"].tolist() == [True, True, False]
    assert np.isclose(result.loc["kwh_production", "cum"], 0.9)


def test_clean_interpolates_in_timestamp_order_and_respects_discontinuities() -> None:
    df = pd.DataFrame(
        {
            "timestamp": ["2025-01-03", "2025-01-01", "2025-01-02", "2025-01-04", "2025-02-04"],
            "kwh_chiller": [30, 10, float("inf"), None, 90],
        }
    )

    cleaned, report = clean(df, ["kwh_chiller"])

    assert cleaned["timestamp"].equals(df["timestamp"])
    assert cleaned.loc[2, "kwh_chiller"] == 20
    assert pd.isna(cleaned.loc[3, "kwh_chiller"])
    assert report["kwh_chiller"] == {"removed": 1, "interpolated": 1, "missing": 1}


def test_seu_keeps_unknown_and_zero_readings_distinct() -> None:
    df = pd.DataFrame({"kwh_chiller": [None], "kwh_lighting": [0.0]})

    result = seu_pareto(df, ["kwh_chiller", "kwh_lighting"], 0.8)

    assert not result["is_seu"].any()
    assert result.loc["kwh_lighting", "kwh"] == 0
    assert pd.isna(result.loc["kwh_chiller", "kwh"])


@pytest.mark.parametrize("context", ["operating_status", "operating_hours"])
def test_hampel_distinguishes_startup_idle_and_mid_shift_spikes(context):
    dates = pd.date_range("2026-01-01", periods=90, freq="h")
    off = np.arange(90) < 45
    data = pd.DataFrame({"timestamp": dates, "kwh_motor": np.where(off, 2., 40.),
                         context: np.where(off, "Nghỉ tuần", "Hoạt động") if context == "operating_status"
                         else np.where(off, 0., 1.)})
    data.loc[[20, 45, 61], "kwh_motor"] = [35., 180., 250.]
    shuffled = data.sample(frac=1, random_state=12)
    cleaned, report = clean(shuffled, ["kwh_motor"], max_interp_gap=0)
    assert cleaned.index.equals(shuffled.index)
    assert cleaned.loc[45, "kwh_motor"] == 180.
    assert cleaned.loc[[20, 61], "kwh_motor"].isna().all()
    assert report["kwh_motor"] == {"removed": 2, "interpolated": 0, "missing": 2}
    assert cleaned.attrs["high_idle_load_intervals"]["kwh_motor"] == (dates[20].isoformat(),)


def test_hampel_tracks_local_load_level():
    values = [10.] * 60 + [1000.] * 60
    values[30] = 20.
    cleaned, report = clean(pd.DataFrame({"kwh_motor": values}), ["kwh_motor"])
    assert report["kwh_motor"]["removed"] == 1
    assert cleaned["kwh_motor"].tolist() == [10.] * 60 + [1000.] * 60


@pytest.mark.parametrize(("limit", "filled"), [(0, 0), (2, 0), (3, 3), (4, 7)])
def test_interpolation_fills_only_whole_bounded_gaps(limit, filled):
    values = [None, 10, None, None, None, 14, None, None, None, None, 19, None]
    df = pd.DataFrame({"kwh_motor": values, "kwh_total": values})
    cleaned, report = clean(df, list(df), max_interp_gap=limit)
    assert report["kwh_motor"]["interpolated"] == filled
    assert cleaned["kwh_motor"].iloc[[0, -1]].isna().all()
    assert cleaned["kwh_motor"].iloc[6:10].isna().all() == (limit < 4)
    assert cleaned["kwh_total"].isna().equals(df["kwh_total"].isna())


@pytest.mark.parametrize("limit", [-1, 1.5, True])
def test_clean_rejects_invalid_gap_limit(limit):
    with pytest.raises(ValueError, match="max_interp_gap"):
        clean(pd.DataFrame(), [], max_interp_gap=limit)
