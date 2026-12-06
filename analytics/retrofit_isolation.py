"""Đánh giá tiết kiệm năng lượng cấp thiết bị theo IPMVP Option A và Option B."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from math import fsum, isfinite, sqrt
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import t

from analytics.utils import finite_readings, reporting_timestamps, resolve_measurement_rows
from project_config import DEFAULT_METER_ACCURACY_PCT, config_number


def _validate_meter_accuracy(meter_accuracy_pct: float) -> float:
    value = config_number(meter_accuracy_pct, "meter_accuracy_pct")
    if not 0.0 <= value <= 20.0:
        raise ValueError("Sai số đồng hồ 'meter_accuracy_pct' phải từ 0 đến 20 (%).")
    return value


def _validate_confidence(confidence_level: float) -> float:
    value = config_number(confidence_level, "confidence_level")
    if not 0.0 < value < 1.0:
        raise ValueError("Mức tin cậy 'confidence_level' phải nằm trong khoảng (0, 1).")
    return value


def _welch_dof(var_a: float, n_a: int, var_b: float, n_b: int) -> float | None:
    if var_a > 0.0 and var_b > 0.0:
        num = (var_a + var_b) ** 2
        den = (var_a**2 / (n_a - 1)) + (var_b**2 / (n_b - 1))
        return float(num / den)
    if var_a > 0.0:
        return float(n_a - 1)
    if var_b > 0.0:
        return float(n_b - 1)
    if n_a + n_b > 2:
        return float(n_a + n_b - 2)
    return None


def _combine_fsu_uncertainty(
    *,
    savings_kwh: float,
    baseline_kwh: float,
    reporting_kwh: float,
    se_savings_kwh: float,
    dof: float | None,
    meter_accuracy_pct: float,
    confidence_level: float,
) -> dict[str, Any]:
    """Gộp độ bất định mẫu đo (t-statistic) và sai số đồng hồ đo thành FSU_total."""
    u_meter_kwh = (meter_accuracy_pct / 100.0) * sqrt(baseline_kwh**2 + reporting_kwh**2)
    nonzero_savings = abs(savings_kwh) > 32 * np.finfo(float).eps * max(
        baseline_kwh, reporting_kwh, 1.0
    )
    fsu_meter_pct = (
        100.0 * (u_meter_kwh / abs(savings_kwh)) if nonzero_savings and isfinite(u_meter_kwh) else None
    )

    def _sample_uncertainty(level: float) -> float:
        if se_savings_kwh == 0.0:
            return 0.0
        if dof is None or dof <= 0.0:
            return float("nan")
        return float(t.ppf((1.0 + level) / 2.0, dof)) * se_savings_kwh

    u_sample_90 = _sample_uncertainty(0.90)
    u_sample_95 = _sample_uncertainty(0.95)
    u_sample_conf = _sample_uncertainty(confidence_level)

    def _to_fsu(u_kwh: float) -> float | None:
        if not nonzero_savings or not isfinite(u_kwh):
            return None
        return 100.0 * (u_kwh / abs(savings_kwh))

    fsu_sample_90 = _to_fsu(u_sample_90)
    fsu_sample_95 = _to_fsu(u_sample_95)
    fsu_sample_conf = _to_fsu(u_sample_conf)

    def _total_fsu(fsu_sample: float | None) -> float | None:
        if fsu_sample is None or fsu_meter_pct is None:
            return None
        return sqrt(fsu_sample**2 + fsu_meter_pct**2)

    u_total_conf = (
        sqrt(u_sample_conf**2 + u_meter_kwh**2)
        if isfinite(u_sample_conf) and isfinite(u_meter_kwh)
        else None
    )
    ci = (
        {"lower": savings_kwh - u_total_conf, "upper": savings_kwh + u_total_conf}
        if u_total_conf is not None and isfinite(u_total_conf)
        else None
    )
    return {
        "degrees_of_freedom": dof,
        "confidence_level": confidence_level,
        "meter_accuracy_pct": meter_accuracy_pct,
        "fsu_sample_pct": fsu_sample_conf,
        "fsu_sample_90_pct": fsu_sample_90,
        "fsu_sample_95_pct": fsu_sample_95,
        "fsu_meter_pct": fsu_meter_pct,
        "fsu_total_pct": _total_fsu(fsu_sample_conf),
        "fsu_total_90_pct": _total_fsu(fsu_sample_90),
        "fsu_total_95_pct": _total_fsu(fsu_sample_95),
        "uncertainty_kwh": u_total_conf,
        "confidence_interval_kwh": ci,
    }


def _power_sample_stats(value: float | Sequence[float], label: str) -> tuple[float, float, float, int]:
    if isinstance(value, (str, bytes)):
        raise ValueError(f"'{label}' phải là số thực hoặc danh sách mẫu đo kW.")
    if isinstance(value, Sequence) or isinstance(value, np.ndarray):
        items = list(value)
        if not items:
            raise ValueError(f"Danh sách mẫu đo '{label}' không được rỗng.")
        numbers = np.array([config_number(item, label) for item in items], dtype=float)
        if np.any(numbers < 0):
            raise ValueError(f"Mẫu công suất '{label}' phải không âm.")
        mean_kw = float(numbers.mean())
        if len(numbers) >= 2:
            std_kw = float(numbers.std(ddof=1))
            se_kw = std_kw / sqrt(len(numbers))
        else:
            std_kw = 0.0
            se_kw = 0.0
        return mean_kw, std_kw, se_kw, len(numbers)

    scalar = config_number(value, label)
    if scalar < 0:
        raise ValueError(f"Công suất '{label}' phải không âm.")
    return scalar, 0.0, 0.0, 1


def evaluate_ipmvp_option_a(
    baseline_power_kw: float | Sequence[float],
    post_power_kw: float | Sequence[float],
    stipulated_hours_yr: float,
    *,
    meter_accuracy_pct: float = DEFAULT_METER_ACCURACY_PCT,
    confidence_level: float = 0.90,
    equipment_name: str | None = None,
) -> dict[str, Any]:
    """IPMVP Option A: Đo kiểm thông số chính trước/sau cải tạo với giờ vận hành cố định."""
    hours = config_number(stipulated_hours_yr, "stipulated_hours_yr")
    if not 0.0 < hours <= 8784.0:
        raise ValueError("Số giờ vận hành cố định 'stipulated_hours_yr' phải trong (0, 8784].")
    meter_acc = _validate_meter_accuracy(meter_accuracy_pct)
    confidence = _validate_confidence(confidence_level)

    base_kw, base_std, base_se, base_n = _power_sample_stats(baseline_power_kw, "baseline_power_kw")
    post_kw, post_std, post_se, post_n = _power_sample_stats(post_power_kw, "post_power_kw")
    if base_kw <= 0.0 and post_kw <= 0.0:
        raise ValueError("Ít nhất công suất trước hoặc sau cải tạo phải lớn hơn 0 kW.")

    power_reduction_kw = base_kw - post_kw
    baseline_annual_kwh = base_kw * hours
    post_annual_kwh = post_kw * hours
    annual_savings_kwh = power_reduction_kw * hours
    savings_pct = (100.0 * annual_savings_kwh / baseline_annual_kwh) if baseline_annual_kwh > 0 else None

    se_savings_kwh = sqrt(base_se**2 + post_se**2) * hours
    dof = _welch_dof(base_se**2, base_n, post_se**2, post_n) if se_savings_kwh > 0 else None
    uncertainty = _combine_fsu_uncertainty(
        savings_kwh=annual_savings_kwh,
        baseline_kwh=baseline_annual_kwh,
        reporting_kwh=post_annual_kwh,
        se_savings_kwh=se_savings_kwh,
        dof=dof,
        meter_accuracy_pct=meter_acc,
        confidence_level=confidence,
    )

    return {
        "ipmvp_option": "option_a",
        "equipment_name": equipment_name.strip() if isinstance(equipment_name, str) and equipment_name.strip() else None,
        "baseline_power_kw": base_kw,
        "post_power_kw": post_kw,
        "power_reduction_kw": power_reduction_kw,
        "baseline_sample_count": base_n,
        "baseline_sample_std_kw": base_std,
        "post_sample_count": post_n,
        "post_sample_std_kw": post_std,
        "stipulated_hours_yr": hours,
        "baseline_annual_kwh": baseline_annual_kwh,
        "post_annual_kwh": post_annual_kwh,
        "annual_savings_kwh": annual_savings_kwh,
        "savings_pct": savings_pct,
        "uncertainty": uncertainty,
    }


def _parse_iso_period(start: str, end: str) -> tuple[date, date]:
    try:
        first = date.fromisoformat(start)
        last = date.fromisoformat(end)
    except (TypeError, ValueError) as exc:
        raise ValueError("Ngày bắt đầu và kết thúc phải có dạng YYYY-MM-DD hợp lệ.") from exc
    if first > last:
        raise ValueError("Ngày kết thúc kỳ phải từ ngày bắt đầu trở đi.")
    return first, last


def _infer_step_hours(timestamps: pd.Series) -> float:
    ordered = timestamps.sort_values()
    diffs = ordered.diff().dropna()
    positive = diffs[diffs > pd.Timedelta(0)]
    if positive.empty:
        raise ValueError("Cần ít nhất hai mốc thời gian khác nhau để xác định bước đo.")
    step_hours = float(positive.median().total_seconds() / 3600.0)
    if not 0.0 < step_hours <= 744.0:
        raise ValueError("Bước thời gian đo vượt phạm vi hợp lệ (0 < bước <= 744 giờ).")
    return step_hours


def _extract_period_energy(
    rows: pd.DataFrame,
    energy_col: str,
    period: tuple[date, date],
    *,
    is_power_col: bool,
) -> tuple[np.ndarray, float]:
    first, last = period
    days = rows["timestamp"].dt.normalize()
    subset = rows.loc[days.between(pd.Timestamp(first), pd.Timestamp(last))]
    values = finite_readings(subset[energy_col])
    valid = values.ge(0) & subset["timestamp"].notna()
    clean_times = subset.loc[valid, "timestamp"]
    clean_vals = values.loc[valid].to_numpy(dtype=float)
    if len(clean_vals) < 2:
        raise ValueError(
            f"Kỳ {first.isoformat()} đến {last.isoformat()} cần ít nhất 2 bản ghi hợp lệ cho '{energy_col}'."
        )
    step_hours = _infer_step_hours(clean_times)
    energy_kwh = clean_vals * step_hours if is_power_col else clean_vals
    return energy_kwh, step_hours


def evaluate_ipmvp_option_b(
    measured_df: pd.DataFrame,
    energy_col: str,
    *,
    baseline_start: str,
    baseline_end: str,
    reporting_start: str,
    reporting_end: str,
    meter_accuracy_pct: float = DEFAULT_METER_ACCURACY_PCT,
    confidence_level: float = 0.90,
) -> dict[str, Any]:
    """IPMVP Option B: Đo đếm trực tiếp chuỗi thời gian của thiết bị trước và sau cải tạo."""
    if not isinstance(measured_df, pd.DataFrame):
        raise ValueError("measured_df phải là pandas DataFrame hợp lệ.")
    if "timestamp" not in measured_df.columns:
        raise ValueError("Dữ liệu đo Option B cần cột 'timestamp'.")
    if energy_col not in measured_df.columns:
        raise ValueError(f"Không tìm thấy cột đo '{energy_col}' trong dữ liệu đo.")

    baseline_period = _parse_iso_period(baseline_start, baseline_end)
    reporting_period = _parse_iso_period(reporting_start, reporting_end)
    if baseline_period[1] >= reporting_period[0]:
        raise ValueError("Kỳ cơ sở phải kết thúc trước ngày bắt đầu kỳ báo cáo.")
    meter_acc = _validate_meter_accuracy(meter_accuracy_pct)
    confidence = _validate_confidence(confidence_level)

    resolved, _ = resolve_measurement_rows(measured_df)
    timestamps = reporting_timestamps(resolved["timestamp"])
    valid_rows = resolved.assign(timestamp=timestamps).dropna(subset=["timestamp"])

    is_power_col = not str(energy_col).startswith("kwh_")
    base_kwh, base_step_h = _extract_period_energy(
        valid_rows, energy_col, baseline_period, is_power_col=is_power_col
    )
    rep_kwh, rep_step_h = _extract_period_energy(
        valid_rows, energy_col, reporting_period, is_power_col=is_power_col
    )

    n_base, n_rep = len(base_kwh), len(rep_kwh)
    base_raw_kwh = fsum(base_kwh)
    rep_total_kwh = fsum(rep_kwh)

    # Quy đổi năng lượng kỳ cơ sở sang cùng tổng thời lượng với kỳ báo cáo.
    base_hours_total = n_base * base_step_h
    rep_hours_total = n_rep * rep_step_h
    duration_scale = rep_hours_total / base_hours_total
    base_equivalent_kwh = base_raw_kwh * duration_scale
    savings_kwh = base_equivalent_kwh - rep_total_kwh
    savings_pct = (100.0 * savings_kwh / base_equivalent_kwh) if base_equivalent_kwh > 0 else None

    # Quy đổi mẫu cơ sở về cùng bước giờ báo cáo để tính sai số chuẩn Welch t-test.
    scaled_base = base_kwh * (rep_step_h / base_step_h)
    base_mean = float(scaled_base.mean())
    rep_mean = float(rep_kwh.mean())
    base_std = float(scaled_base.std(ddof=1))
    rep_std = float(rep_kwh.std(ddof=1))
    var_base_mean = (base_std**2) / n_base
    var_rep_mean = (rep_std**2) / n_rep
    se_savings_kwh = n_rep * sqrt(var_base_mean + var_rep_mean)
    dof = _welch_dof(var_base_mean, n_base, var_rep_mean, n_rep)

    uncertainty = _combine_fsu_uncertainty(
        savings_kwh=savings_kwh,
        baseline_kwh=base_equivalent_kwh,
        reporting_kwh=rep_total_kwh,
        se_savings_kwh=se_savings_kwh,
        dof=dof,
        meter_accuracy_pct=meter_acc,
        confidence_level=confidence,
    )

    return {
        "ipmvp_option": "option_b",
        "energy_col": energy_col,
        "baseline": {
            "start_date": baseline_period[0].isoformat(),
            "end_date": baseline_period[1].isoformat(),
            "observations": n_base,
            "step_hours": base_step_h,
            "raw_kwh": base_raw_kwh,
            "equivalent_kwh": base_equivalent_kwh,
            "mean_interval_kwh": base_mean,
            "std_interval_kwh": base_std,
        },
        "reporting": {
            "start_date": reporting_period[0].isoformat(),
            "end_date": reporting_period[1].isoformat(),
            "observations": n_rep,
            "step_hours": rep_step_h,
            "actual_kwh": rep_total_kwh,
            "mean_interval_kwh": rep_mean,
            "std_interval_kwh": rep_std,
        },
        "summary": {
            "expected_kwh": base_equivalent_kwh,
            "actual_kwh": rep_total_kwh,
            "savings_kwh": savings_kwh,
            "savings_pct": savings_pct,
        },
        "uncertainty": uncertainty,
    }
