"""Đường cơ sở điện năng và chênh lệch chuẩn hóa theo ngày, giờ hoặc ca."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from itertools import combinations
from math import fsum, isfinite, sqrt
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import t

from project_config import (
    DEFAULT_METER_ACCURACY_PCT,
    config_number,
    load_project_config,
)
from tools import finite_readings, reporting_timestamps, resolve_measurement_rows

BASELINE_DRIVER_LABELS = {
    "production_t": "Sản lượng (tấn)",
    "cdd": "CDD",
    "hdd": "HDD",
    "operating_hours": "Giờ vận hành",
    "outdoor_humidity_pct": "Độ ẩm ngoài trời (%)",
    "floor_area_m2": "Diện tích sàn (m²)",
    "occupancy_people": "Số người",
    "occupancy_pct": "Tỷ lệ lấp đầy (%)",
}
BASELINE_DRIVERS = tuple(BASELINE_DRIVER_LABELS)
BASELINE_MODEL_TYPES = ("ols", "3pc", "3ph", "4p", "5p", "towt", "auto")
DEFAULT_HDD_BASE_TEMP_C = 18.0
MV_DEFAULTS: dict[str, Any] = {
    "hourly": {"max_cv_rmse_pct": 30.0, "max_abs_nmbe_pct": 10.0},
    "daily": {"max_cv_rmse_pct": 25.0, "max_abs_nmbe_pct": 10.0},
    "monthly": {"max_cv_rmse_pct": 15.0, "max_abs_nmbe_pct": 5.0},
    "max_p_value": 0.05,
    "max_vif": 5.0,
    "confidence_level": 0.90,
}
_TEMPERATURE_DRIVERS = ("cdd", "hdd")
_DAY = pd.Timedelta(days=1)
_HOUR = pd.Timedelta(hours=1)


@dataclass
class _Sampling:
    granularity: str
    per_day: int
    shifts: pd.Series | None = None  # thời lượng ca theo mốc bắt đầu trong ngày

    def durations(self, times: pd.DatetimeIndex) -> pd.TimedeltaIndex:
        if self.shifts is not None:
            return pd.TimedeltaIndex(self.shifts.loc[times - times.normalize()])
        return pd.TimedeltaIndex(np.full(len(times), (_DAY / self.per_day).to_timedelta64()))


def _sampling_schedule(
    recorded: pd.Series, baseline: tuple[date, date], reporting: tuple[date, date], granularity: str,
) -> _Sampling:
    if granularity in ("daily", "monthly"):
        return _Sampling(granularity, 1)
    days = recorded.dt.normalize()
    train = recorded[days.between(*map(pd.Timestamp, baseline))].drop_duplicates().sort_values()
    report = recorded[days.between(*map(pd.Timestamp, reporting))].drop_duplicates()
    if granularity == "hourly":
        selected = pd.concat([train, report])
        if (selected - selected.dt.floor("h")).nunique() > 1 or not train.diff().eq(_HOUR).any():
            raise ValueError("M&V theo giờ cần dữ liệu theo bước 1 giờ, cùng mốc phút, có thể thiếu khoảng đo.")
        if len(report) > 1 and report.dt.time.nunique() == 1:
            raise ValueError("Kỳ báo cáo chỉ có một mốc cố định mỗi ngày. Cần số đo kWh theo giờ.")
        return _Sampling(granularity, 24)

    starts = pd.TimedeltaIndex((train - train.dt.normalize()).unique()).sort_values()
    if len(starts) < 2 or not train.dt.normalize().duplicated().any():
        raise ValueError("Cần nhiều mốc bắt đầu ca trong cùng ngày của kỳ cơ sở.")
    ends = starts[1:].append(pd.TimedeltaIndex([starts[0] + _DAY]))
    durations = pd.Series(ends - starts, index=starts)
    if durations.min() < _HOUR or durations.max() <= _HOUR:
        raise ValueError("Cần số đo điện theo ca và các mốc bắt đầu ca lặp lại theo ngày.")
    if not (report - report.dt.normalize()).isin(starts).all():
        raise ValueError("Mốc bắt đầu ca kỳ báo cáo nằm ngoài lịch ca kỳ cơ sở.")
    return _Sampling(granularity, len(starts), durations)


@dataclass
class _Towt:
    slots: np.ndarray
    occupied: np.ndarray
    knots: dict[str, tuple[float, ...]]

    def schedule_note(self) -> str:
        note = (f"Mã giờ tuần tính từ 0 lúc 00:00 thứ Hai theo giờ địa phương. "
                f"Hệ số chặn dùng khung giờ tham chiếu {self.slots[0]}. ")
        if "occupied" in self.knots:
            return note + "Các mã giờ dùng đường nhiệt occupied gồm " + ", ".join(map(str, self.occupied)) + "."
        return note + "Các khung giờ dùng chung đường nhiệt."

    def features(self, sample: pd.DataFrame, drivers: list[str]) -> pd.DataFrame:
        """Dùng lịch và các điểm gãy đã khớp cho cả hai kỳ."""
        slots = _week_hours(sample.index)
        temp = sample["temp_c"].to_numpy()
        data = {col: sample[col].to_numpy() for col in drivers}
        # Khung giờ có mã nhỏ nhất trong mẫu là mức tham chiếu của hệ số chặn.
        data.update({f"week_hour_{slot:03d}": slots == slot for slot in self.slots[1:]})
        occupied = np.isin(slots, self.occupied)
        for regime, knots in self.knots.items():
            active = np.ones(len(temp), dtype=bool) if regime == "all" else (
                occupied if regime == "occupied" else ~occupied
            )
            data[f"{regime}_temp_c"] = np.where(active, temp, 0.)
            for knot in knots:
                data[f"{regime}_above_{knot:g}F"] = np.where(active, np.maximum(temp - (knot - 32) / 1.8, 0.), 0.)
        return pd.DataFrame(data, index=sample.index, dtype=float)


def _week_hours(index: pd.DatetimeIndex) -> np.ndarray:
    return (index.day_of_week * 24 + index.hour).to_numpy()


@dataclass
class _Fit:
    features: list[str]
    centers: np.ndarray
    scales: np.ndarray
    design: np.ndarray
    beta: np.ndarray
    residual: np.ndarray
    condition_number: float
    towt: _Towt | None = None

    @property
    def sse(self) -> float:
        return float(self.residual @ self.residual)

    def predict(self, features: pd.DataFrame) -> np.ndarray:
        x = features[self.features].to_numpy()
        return self.beta[0] + ((x - self.centers) / self.scales) @ self.beta[1:]


def _period_dates(start: str, end: str) -> tuple[date, date]:
    """Kiểm tra giới hạn đầu và cuối kỳ theo ngày ISO."""
    try:
        first = date.fromisoformat(start)
        last = date.fromisoformat(end)
    except (TypeError, ValueError) as exc:
        raise ValueError("Ngày bắt đầu và kết thúc phải có dạng YYYY-MM-DD hợp lệ.") from exc
    if first.isoformat() != start or last.isoformat() != end:
        raise ValueError("Ngày bắt đầu và kết thúc phải có dạng YYYY-MM-DD.")
    if first > last:
        raise ValueError("Ngày kết thúc kỳ phải từ ngày bắt đầu trở đi.")
    return first, last


def _interval_samples(
    source: pd.DataFrame,
    period: tuple[date, date],
    meters: list[str],
    drivers: list[str],
    schedule: _Sampling,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Ghép điện và biến điều chỉnh tại cùng mốc, chỉ lấy các khoảng đủ số đo."""
    first, last = period
    days = source["timestamp"].dt.normalize()
    sample = source.loc[days.between(pd.Timestamp(first), pd.Timestamp(last))].copy()
    unique_times = sample["timestamp"].drop_duplicates()
    if schedule.per_day == 1 and unique_times.dt.normalize().duplicated().any():
        raise ValueError(
            "Mô hình cần dữ liệu theo ngày. Có ngày chứa nhiều mốc đo riêng biệt."
        )

    sample.attrs.pop("measurement_interval_quality", None)
    observations, interval_quality = resolve_measurement_rows(sample)
    values = observations.loc[:, [*meters, *drivers]].apply(finite_readings)
    complete = values.drop(columns="temp_c", errors="ignore").ge(0).all(axis=1)
    if "temp_c" in drivers:
        complete &= values["temp_c"].between(-100, 70)
    if "operating_hours" in drivers:
        lengths = schedule.durations(pd.DatetimeIndex(observations["timestamp"])) / _HOUR
        complete &= values["operating_hours"].le(lengths)
    for driver, upper_bound in (("outdoor_humidity_pct", 100), ("occupancy_pct", 100)):
        if driver in drivers:
            complete &= values[driver].le(upper_bound)
    if "floor_area_m2" in drivers:
        complete &= values["floor_area_m2"].gt(0)
    totals = values.loc[:, meters].sum(axis=1, min_count=len(meters))
    complete &= np.isfinite(totals)
    matched = values.loc[complete, drivers].copy()
    matched["actual_kwh"] = totals.loc[complete].to_numpy()
    times = observations.loc[complete, "timestamp"]
    matched.index = pd.DatetimeIndex(times if schedule.per_day > 1 else times.dt.normalize(), name="timestamp")
    matched = matched.sort_index()

    expected = ((last - first).days + 1) * schedule.per_day
    observed = len(unique_times)
    eligible = len(matched)
    return matched, {
        "start_date": first.isoformat(),
        "end_date": last.isoformat(),
        "expected_rows": expected,
        "observed_rows": observed,
        "eligible_rows": eligible,
        "missing_rows": expected - observed,
        "incomplete_rows": observed - eligible,
        "coverage_pct": 100.0 * eligible / expected,
        **interval_quality,
    }


def _fit_linear(
    features: list[str], x: np.ndarray, y: np.ndarray, *, breakpoints: int = 0,
) -> _Fit:
    """Khớp các hệ số tuyến tính có hệ số chặn tại điểm gãy đã chọn."""
    n = len(y)
    parameters = len(features) + 1
    if n <= parameters + breakpoints:
        raise ValueError(
            f"Cần ít nhất {parameters + breakpoints + 1} khoảng đo hợp lệ trong kỳ cơ sở cho các biến đã chọn."
        )
    try:
        with np.errstate(over="raise", invalid="raise", divide="raise"):
            centers = x.mean(axis=0)
            scales = x.std(axis=0)
            if np.any(scales == 0):
                raise ValueError("Kỳ cơ sở có biến giữ nguyên. Chọn biến có độ biến thiên.")
            design = np.column_stack((np.ones(n), (x - centers) / scales))
            fit, _, rank, singular_values = np.linalg.lstsq(design, y, rcond=None)
            if rank != parameters:
                raise ValueError("Các biến kỳ cơ sở phụ thuộc tuyến tính. Hãy đổi bộ biến.")

            residual = y - design @ fit
            if not np.isfinite(residual @ residual):
                raise ValueError("Sai số mô hình vượt phạm vi tính toán.")
            condition_number = float(singular_values[0] / singular_values[-1])
    except (FloatingPointError, np.linalg.LinAlgError) as exc:
        raise ValueError("Không thể khớp mô hình với thang đo và các biến hiện tại.") from exc

    return _Fit(features, centers, scales, design, fit, residual, condition_number)


def _features(
    sample: pd.DataFrame, drivers: list[str], balance: Mapping[str, float],
) -> pd.DataFrame:
    features = sample[drivers].copy()
    if "heating" in balance:
        features["heating_degree_c"] = (balance["heating"] - sample["temp_c"]).clip(lower=0)
    if "cooling" in balance:
        features["cooling_degree_c"] = (sample["temp_c"] - balance["cooling"]).clip(lower=0)
    return features


def _temperature_knots(temp: np.ndarray) -> tuple[float, ...]:
    """Giữ các điểm gãy °F của LBNL có ít nhất 20 quan sát mỗi đoạn."""
    fahrenheit = temp * 1.8 + 32
    lower = -np.inf
    knots = []
    for knot in (40, 55, 65, 75, 90):
        if np.count_nonzero((fahrenheit >= lower) & (fahrenheit < knot)) >= 20 and np.count_nonzero(fahrenheit > knot) >= 20:
            knots.append(knot)
            lower = knot
    return tuple(knots)


def _towt_fit(sample: pd.DataFrame, drivers: list[str]) -> _Fit:
    """Khớp hiệu ứng giờ trong tuần và đường nhiệt liên tục trên riêng kỳ cơ sở."""
    temp = sample["temp_c"].to_numpy()
    if len(np.unique(temp)) < 2:
        raise ValueError("TOWT cần nhiệt độ biến thiên trong kỳ cơ sở.")
    y = sample["actual_kwh"].to_numpy()
    hours = _week_hours(sample.index)
    slots, inverse = np.unique(hours, return_inverse=True)
    # Quy tắc LBNL: hồi quy thời tiết dự đoán thấp hơn thực đo ở >65% lần quan sát.
    weather = np.column_stack((np.ones(len(temp)), np.minimum(temp - 10., 0.), np.maximum(temp - (65 - 32) / 1.8, 0.)))
    residual = y - weather @ np.linalg.lstsq(weather, y, rcond=None)[0]
    occupied = slots[np.bincount(inverse, weights=residual > 0) / np.bincount(inverse) > .65]
    active = np.isin(hours, occupied)
    candidates = []
    if active.any() and not active.all() and all(np.ptp(t) > 0 for t in (temp[active], temp[~active])):
        candidates.append({"occupied": _temperature_knots(temp[active]), "unoccupied": _temperature_knots(temp[~active])})
    pooled = _temperature_knots(temp)
    if pooled:
        candidates.append({"all": pooled})
    candidates.append({"all": ()})
    # Nếu không tách được các hệ số theo chế độ hoặc theo đoạn, thử đường nhiệt đơn giản hơn.
    fit_error = None
    for knots in candidates:
        spec = _Towt(slots, occupied, knots)
        x = spec.features(sample, drivers)
        try:
            fit = _fit_linear(list(x), x.to_numpy(), y)
        except ValueError as exc:
            fit_error = exc
            continue
        fit.towt = spec
        return fit
    raise ValueError(f"Không thể khớp lịch tuần và nhiệt độ trong kỳ cơ sở. {fit_error}") from fit_error


def _physical_slopes(fit: _Fit) -> bool:
    thermal = {*_TEMPERATURE_DRIVERS, "heating_degree_c", "cooling_degree_c"}
    return all(value >= 0 for name, value in zip(fit.features, fit.beta[1:]) if name in thermal)


def _change_point_fit(
    sample: pd.DataFrame, drivers: list[str], model_type: str,
) -> tuple[_Fit, dict[str, float]]:
    temperature = sample["temp_c"].to_numpy()
    if not len(temperature):
        raise ValueError("Kỳ cơ sở chưa có khoảng đo đủ số liệu nhiệt độ cho Change-Point.")
    lower, upper = np.quantile(temperature, [0.1, 0.9])
    first = int(np.ceil(lower * 2))
    last = int(np.floor(upper * 2))
    grid = [half_degree / 2 for half_degree in range(first, last + 1)]
    observed = np.unique(temperature)
    if len(observed) < 3:
        raise ValueError("Kỳ cơ sở cần nhiều mức nhiệt độ khác nhau để tính Change-Point.")
    # Mỗi nhánh hoạt động cần ít nhất hai mức nhiệt đo khác nhau.
    heating = {point: np.maximum(point - temperature, 0) for point in grid if point > observed[1]}
    cooling = {point: np.maximum(temperature - point, 0) for point in grid if point < observed[-2]}
    hinges = {"heating": heating, "cooling": cooling}
    if model_type == "5p":
        balances = (
            {"heating": h, "cooling": c}
            for h, c in combinations(grid, 2)
            if h in heating and c in cooling and observed.searchsorted(h) < observed.searchsorted(c, side="right")
        )
    else:
        modes = {"3pc": ["cooling"], "3ph": ["heating"], "4p": ["heating", "cooling"]}[model_type]
        balances = (
            {mode: point for mode in modes} for point in grid
            if all(point in hinges[mode] for mode in modes)
        )
    best = None
    best_sse = float("inf")
    y = sample["actual_kwh"].to_numpy()
    other_values = sample[drivers].to_numpy()
    for balance in balances:
        features = [*drivers, *(f"{mode}_degree_c" for mode in balance)]
        x = np.column_stack([other_values, *(hinges[mode][point] for mode, point in balance.items())])
        try:
            fit = _fit_linear(features, x, y, breakpoints=len(set(balance.values())))
        except ValueError:
            continue
        sse = fit.sse
        if sse < best_sse and _physical_slopes(fit):
            best, best_sse = (fit, balance), sse
    if best is None:
        raise ValueError(f"Không đủ dữ liệu hoặc không tìm được mô hình {model_type.upper()} phù hợp vật lý.")
    return best


def _fit_metrics(y: np.ndarray, residual: np.ndarray, dof: int) -> tuple[float | None, float | None]:
    mean = float(y.mean()) if len(y) else 0.0
    if dof <= 0 or mean <= 0:
        return None, None
    rmse = np.linalg.norm(residual) / sqrt(dof)
    return float(100 * (rmse / mean)), float(100 * (residual.mean() / mean) * (len(y) / dof))


def _model_diagnostics(
    sample: pd.DataFrame, fit: _Fit, drivers: list[str], model_type: str, balance: dict[str, float],
    hdd_base: float,
) -> dict[str, Any]:
    n = len(sample)
    dof = n - len(fit.beta) - len(set(balance.values()))
    y = sample["actual_kwh"].to_numpy()
    centered = y - y.mean()
    sst = float(centered @ centered)
    r2 = 1.0 - fit.sse / sst if sst > 0 and np.ptp(y) > 0 else None
    cvrmse, nmbe = _fit_metrics(y, fit.residual, dof)
    slopes = fit.beta[1:] / fit.scales
    intercept = fit.beta[0] - fit.centers @ slopes
    range_columns = [*drivers, "temp_c"] if balance else drivers
    model = {
        "method": model_type.upper(),
        "model_type": model_type,
        "drivers": range_columns,
        "training_rows": n,
        "degrees_of_freedom": dof,
        "coefficients": {"intercept": float(intercept), **dict(zip(fit.features, map(float, slopes)))},
        "driver_ranges": {
            driver: {"min": float(sample[driver].min()), "max": float(sample[driver].max())}
            for driver in range_columns
        },
        "r2": r2,
        "adjusted_r2": 1.0 - (1.0 - r2) * (n - 1) / dof if r2 is not None else None,
        "cvrmse_pct": cvrmse,
        "nmbe_pct": nmbe,
        "condition_number": fit.condition_number,
        "balance_temp_c": balance if model_type == "5p" else next(iter(balance.values()), None),
        "hdd_base_temp_c": hdd_base if "hdd" in drivers else None,
    }
    return model


def _coefficient_tests(fit: _Fit, coefficients: dict[str, float], max_p: float) -> list[dict[str, Any]]:
    n, linear_parameters = fit.design.shape
    dof = n - linear_parameters
    inverse = np.linalg.pinv(fit.design)
    # Chuyển hiệp phương sai từ hệ tọa độ chuẩn hóa về đơn vị của biến gốc.
    unscaled_slopes = inverse[1:] / fit.scales[:, None]
    intercept = inverse[0] - fit.centers @ unscaled_slopes
    standard_errors = sqrt(fit.sse / dof) * np.linalg.norm(
        np.vstack((intercept, unscaled_slopes)), axis=1
    )
    vifs = [None, *(max(1.0, float(value)) for value in n * np.sum(inverse[1:] ** 2, axis=1))]
    rows = []
    for (name, coef), error, vif in zip(coefficients.items(), standard_errors, vifs):
        statistic = float(coef / error) if error > 0 else None
        if statistic is None or not isfinite(statistic):
            p_value = 0.0 if coef != 0 else None
            statistic = None
        else:
            p_value = float(2 * t.sf(abs(statistic), dof))
        rows.append({
            "feature": name, "coef": coef, "std_err": float(error), "t_stat": statistic,
            "p_value": p_value, "vif": vif, "significant": p_value is not None and p_value <= max_p,
        })
    return rows


def _standard_limits(overrides: Mapping[str, Any] | None, granularity: str) -> dict[str, float]:
    if granularity == "shift":
        granularity = "daily"  # Kiểm định trên tổng của các ngày đủ ca.
    if granularity not in ("hourly", "daily", "monthly"):
        raise ValueError("Độ phân giải kiểm định phải là hourly, shift, daily hoặc monthly.")
    if overrides is None:
        overrides = {}
    if not isinstance(overrides, Mapping) or not isinstance(overrides.get(granularity, {}), Mapping):
        raise TypeError(f"Cấu hình 'mv_standards.{granularity}' cần là một bảng.")
    defaults: dict[str, float] = {
        **MV_DEFAULTS[granularity],
        **{name: MV_DEFAULTS[name] for name in ("max_p_value", "max_vif", "confidence_level")},
    }
    provided = {**overrides, **overrides.get(granularity, {})}
    limits = {name: config_number(provided.get(name, default), f"mv_standards.{name}") for name, default in defaults.items()}
    if (
        any(not isfinite(value) or value <= 0 for value in limits.values())
        or limits["max_p_value"] > 1 or limits["confidence_level"] >= 1
    ):
        raise ValueError("Ngưỡng M&V phải hữu hạn và nằm trong phạm vi hợp lệ.")
    return limits


def _ashrae_check(
    sample: pd.DataFrame, fit: _Fit, model: dict[str, Any], coefficients: list[dict[str, Any]],
    schedule: _Sampling, limits: dict[str, float],
) -> dict[str, Any]:
    granularity = schedule.granularity
    y = sample["actual_kwh"].to_numpy()
    residual = fit.residual
    parameters = len(y) - model["degrees_of_freedom"]
    if granularity in ("monthly", "shift"):
        periods = sample.index.to_period("M" if granularity == "monthly" else "D")
        groups = pd.DataFrame({"actual": y, "residual": residual}, index=periods).groupby(level=0)
        counts = groups.size()
        complete = counts.eq(counts.index.days_in_month if granularity == "monthly" else schedule.per_day)
        y, residual = groups.sum().loc[complete].to_numpy().T
    cvrmse, nmbe = _fit_metrics(y, residual, len(y) - parameters)
    cv_pass = cvrmse is not None and cvrmse <= limits["max_cv_rmse_pct"]
    nmbe_pass = nmbe is not None and abs(nmbe) <= limits["max_abs_nmbe_pct"]
    drivers = [row for row in coefficients if row["feature"] != "intercept"]
    return {
        "passed": cv_pass and nmbe_pass, "granularity": granularity,
        "cv_rmse_pass": cv_pass, "nmbe_pass": nmbe_pass,
        "vif_warnings": [row["feature"] for row in drivers if row["vif"] > limits["max_vif"]],
        "insignificant_drivers": [row["feature"] for row in drivers if not row["significant"]],
        "observations": len(y), "cvrmse_pct": cvrmse, "nmbe_pct": nmbe,
        "max_cv_rmse_pct": limits["max_cv_rmse_pct"], "max_abs_nmbe_pct": limits["max_abs_nmbe_pct"],
        "max_vif": limits["max_vif"], "max_p_value": limits["max_p_value"],
    }


def _uncertainty(
    sample: pd.DataFrame, fit: _Fit, summary: dict[str, float | None], reporting_rows: int,
    confidence: float, schedule: _Sampling, meter_accuracy_pct: float = DEFAULT_METER_ACCURACY_PCT,
) -> dict[str, Any]:
    """Ước lượng bất định mô hình theo ASHRAE 14-2023 Phụ lục B và gộp sai số đồng hồ đo."""
    adjacent = sample.index[1:] - sample.index[:-1] == schedule.durations(sample.index[:-1])
    before, after = fit.residual[:-1][adjacent], fit.residual[1:][adjacent]
    mean_y = float(sample["actual_kwh"].mean())
    rho = None
    if (len(before) >= 3 and np.ptp(before) > 0 and np.ptp(after) > 0
            and np.max(np.abs(fit.residual)) > 32 * np.finfo(float).eps * mean_y):
        rho = float(np.clip(np.corrcoef(before, after)[0, 1], -1.0, 1.0))
    # Không giảm độ bất định khi mẫu cho thấy tự tương quan âm.
    positive_rho = max(0.0, rho or 0.0)
    n_effective = len(sample) * (1 - positive_rho) / (1 + positive_rho)
    # Theo Phụ lục B, giữ điểm gãy cố định khi tính độ bất định.
    dof = n_effective - len(fit.beta)
    savings = summary["savings_kwh"]
    expected = summary["expected_kwh"]
    actual = summary["actual_kwh"]
    meter_acc = float(meter_accuracy_pct)
    result: dict[str, Any] = {
        "rho": rho, "n_effective": n_effective, "degrees_of_freedom": dof,
        "reporting_observations": reporting_rows, "confidence_level": confidence,
        "meter_accuracy_pct": meter_acc,
        "fsu_90_pct": None, "fsu_95_pct": None,
        "fsu_model_90_pct": None, "fsu_model_95_pct": None,
        "fsu_model_pct": None, "fsu_meter_pct": None,
        "fsu_total_90_pct": None, "fsu_total_95_pct": None, "fsu_total_pct": None,
        "confidence_interval_kwh": None, "total_confidence_interval_kwh": None,
    }
    if dof <= 0 or expected is None or expected <= 0 or actual is None or savings is None or mean_y <= 0:
        return result

    tol = 32 * np.finfo(float).eps * max(expected, actual)
    has_nonzero_savings = abs(savings) > tol
    u_meter_kwh = (meter_acc / 100.0) * sqrt(expected**2 + actual**2)
    fsu_meter: float | None = None
    if has_nonzero_savings and isfinite(u_meter_kwh):
        candidate_meter = 100.0 * (u_meter_kwh / abs(savings))
        if isfinite(candidate_meter):
            fsu_meter = candidate_meter
            result["fsu_meter_pct"] = fsu_meter

    mse = fit.sse / dof
    factor = 1.26 * ((expected / reporting_rows) / mean_y) * sqrt(
        mse * (1 + 2 / n_effective) * reporting_rows
    )
    for level, model_key, legacy_key, total_key in (
        (0.90, "fsu_model_90_pct", "fsu_90_pct", "fsu_total_90_pct"),
        (0.95, "fsu_model_95_pct", "fsu_95_pct", "fsu_total_95_pct"),
    ):
        uncertainty = float(t.ppf((1 + level) / 2, dof)) * factor
        if not isfinite(uncertainty) or not has_nonzero_savings:
            continue
        fsu_model = 100.0 * (uncertainty / abs(savings))
        if isfinite(fsu_model):
            result[legacy_key] = fsu_model
            result[model_key] = fsu_model
            if fsu_meter is not None:
                fsu_total = sqrt(fsu_model**2 + fsu_meter**2)
                if isfinite(fsu_total):
                    result[total_key] = fsu_total

    uncertainty_conf = float(t.ppf((1 + confidence) / 2, dof)) * factor
    if isfinite(uncertainty_conf):
        lower, upper = savings - uncertainty_conf, savings + uncertainty_conf
        if isfinite(lower) and isfinite(upper):
            result["confidence_interval_kwh"] = {"lower": lower, "upper": upper}
        total_uncertainty = sqrt(uncertainty_conf**2 + u_meter_kwh**2)
        if isfinite(total_uncertainty):
            t_lower, t_upper = savings - total_uncertainty, savings + total_uncertainty
            if isfinite(t_lower) and isfinite(t_upper):
                result["total_confidence_interval_kwh"] = {"lower": t_lower, "upper": t_upper}
        if has_nonzero_savings:
            fsu_model_conf = 100.0 * (uncertainty_conf / abs(savings))
            if isfinite(fsu_model_conf):
                result["fsu_model_pct"] = fsu_model_conf
                if fsu_meter is not None:
                    fsu_total_conf = sqrt(fsu_model_conf**2 + fsu_meter**2)
                    if isfinite(fsu_total_conf):
                        result["fsu_total_pct"] = fsu_total_conf
    return result


def _apply_adjustments(paired: pd.DataFrame, adjustments: list[dict] | None, schedule: _Sampling) -> list[dict[str, Any]]:
    paired["nra_kwh"] = 0.0
    if adjustments is not None and not isinstance(adjustments, list):
        raise ValueError("NRA phải là một danh sách.")
    applied = []
    days = paired.index.normalize()
    for adjustment in adjustments or []:
        if not isinstance(adjustment, dict) or set(adjustment) != {
            "start_date", "end_date", "delta_kwh_per_day", "reason",
        }:
            raise ValueError("Mỗi NRA cần có ngày đầu, ngày cuối, kWh/ngày có dấu và lý do.")
        first, last = _period_dates(adjustment["start_date"], adjustment["end_date"])
        reason, delta = adjustment["reason"], adjustment["delta_kwh_per_day"]
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("Mỗi NRA cần có lý do.")
        if isinstance(delta, bool) or not isinstance(delta, (int, float)) or not isfinite(delta):
            raise ValueError("Điều chỉnh NRA phải là số kWh/ngày hữu hạn.")
        delta = float(delta)
        applies = (days >= pd.Timestamp(first)) & (days <= pd.Timestamp(last))
        if schedule.shifts is None:
            paired.loc[applies, "nra_kwh"] += delta / schedule.per_day
            applied_days = days[applies].nunique()
        else:
            # Một ca đêm có thể chỉ giao một phần với các ngày của NRA.
            end = paired.index + schedule.durations(paired.index)
            left = np.maximum(paired.index, pd.Timestamp(first))
            right = np.minimum(end, pd.Timestamp(last) + _DAY)
            overlap = np.maximum((right - left) / _DAY, 0.)
            paired["nra_kwh"] += delta * overlap
            used = overlap > 0
            first_days = pd.DatetimeIndex(left[used]).normalize()
            last_days = (pd.DatetimeIndex(right[used]) - pd.Timedelta(nanoseconds=1)).normalize()
            applied_days = first_days.union(last_days).nunique()
        applied.append({**adjustment, "delta_kwh_per_day": delta, "reason": reason.strip(),
                        "applied_days": applied_days})
    if not np.isfinite(paired["nra_kwh"]).all():
        raise ValueError("Điều chỉnh NRA vượt phạm vi tính toán.")
    return applied


def _totals(paired: pd.DataFrame) -> dict[str, float | None]:
    """Tổng hợp thực đo và tham chiếu trên cùng các ngày hợp lệ."""
    if paired.empty:
        return dict.fromkeys(("actual_kwh", "expected_kwh", "savings_kwh", "savings_pct"))

    try:
        actual = fsum(paired["actual_kwh"])
        expected = fsum(paired["expected_kwh"])
        adjusted = fsum((expected, fsum(paired["nra_kwh"])))
        savings = fsum((expected, fsum(paired["nra_kwh"]), -actual))
        percentage = 100.0 * (savings / adjusted) if adjusted > 0 else None
        if percentage is not None and not isfinite(percentage):
            raise OverflowError
    except OverflowError as exc:
        raise ValueError("Kết quả điện năng vượt phạm vi số. Hãy kiểm tra đơn vị đầu vào.") from exc
    return {
        "actual_kwh": actual,
        "expected_kwh": expected,
        "savings_kwh": savings,
        "savings_pct": percentage,
    }


def _auto_fit(
    sample: pd.DataFrame, drivers: list[str], linear_drivers: list[str],
    *, hourly: bool,
) -> tuple[_Fit, str, dict[str, float]]:
    candidates: list[tuple[_Fit, str, dict[str, float]]] = []
    y = sample["actual_kwh"].to_numpy()
    for model_type in BASELINE_MODEL_TYPES[:-1]:
        try:
            if model_type == "ols":
                balance: dict[str, float] = {}
                fit = _fit_linear(drivers, sample[drivers].to_numpy(), y)
            elif model_type == "towt":
                if not hourly:
                    continue
                fit, balance = _towt_fit(sample, linear_drivers), {}
            else:
                fit, balance = _change_point_fit(sample, linear_drivers, model_type)
        except ValueError:
            continue
        if _physical_slopes(fit):
            candidates.append((fit, model_type, balance))
    if not candidates:
        raise ValueError("Không tìm được mô hình EnB tự động phù hợp với kỳ cơ sở.")
    # Cùng y và cùng mẫu, CV(RMSE) xếp hạng theo sai số hiệu chỉnh bậc tự do.
    tolerance = 32 * np.finfo(float).eps * np.max(np.abs(y))

    def score(candidate: tuple[_Fit, str, dict[str, float]]) -> tuple[float, int]:
        fit, _, balance = candidate
        parameters = len(fit.beta) + len(set(balance.values()))
        rmse = sqrt(fit.sse / (len(y) - parameters))
        return (0.0 if rmse <= tolerance else rmse, parameters)

    return min(candidates, key=score)


def normalized_baseline(
    df: pd.DataFrame,
    kwh_cols: Sequence[str],
    *,
    baseline_start: str,
    baseline_end: str,
    reporting_start: str,
    reporting_end: str,
    drivers: Sequence[str],
    model_type: str = "ols",
    non_routine_adjustments: list[dict] | None = None,
    granularity: str = "daily",
    hdd_base_temp_c: float = DEFAULT_HDD_BASE_TEMP_C,
    mv_standards: Mapping[str, Any] | None = None,
    meter_accuracy_pct: float | None = None,
    project_id: str | None = None,
) -> dict[str, Any]:
    """So sánh điện từng khoảng đo với đường cơ sở chuẩn hóa tại điều kiện kỳ báo cáo."""
    if project_id:
        project_config = load_project_config(project_id)
        hdd_base_temp_c = project_config.get("hdd_base_temp_c", hdd_base_temp_c)
        mv_standards = project_config.get("mv_standards", mv_standards)
        if meter_accuracy_pct is None:
            meter_accuracy_pct = project_config.get("meter_accuracy_pct", DEFAULT_METER_ACCURACY_PCT)
    if meter_accuracy_pct is None:
        meter_accuracy_pct = DEFAULT_METER_ACCURACY_PCT
    meter_accuracy_val = config_number(meter_accuracy_pct, "meter_accuracy_pct")
    if not 0.0 <= meter_accuracy_val <= 20.0:
        raise ValueError("Cấu hình 'meter_accuracy_pct' phải từ 0 đến 20 (%).")
    baseline_period = _period_dates(baseline_start, baseline_end)
    reporting_period = _period_dates(reporting_start, reporting_end)
    if baseline_period[1] >= reporting_period[0]:
        raise ValueError("Kỳ cơ sở phải kết thúc trước ngày bắt đầu kỳ báo cáo.")
    if model_type not in BASELINE_MODEL_TYPES:
        raise ValueError("Loại mô hình EnB không được hỗ trợ.")
    limits = _standard_limits(mv_standards, granularity)
    hourly = granularity == "hourly"
    if model_type == "towt" and not hourly:
        raise ValueError("TOWT cần dữ liệu kWh theo giờ (hourly).")
    unit = {"hourly": "giờ", "shift": "ca"}.get(granularity, "ngày")

    meter_cols = list(kwh_cols)
    driver_cols = list(drivers)
    if not meter_cols or len(set(meter_cols)) != len(meter_cols):
        raise ValueError("Chọn ít nhất một cột điện năng, mỗi cột xuất hiện một lần.")
    if (
        (model_type == "ols" and not driver_cols)
        or len(set(driver_cols)) != len(driver_cols)
        or not set(driver_cols).issubset(BASELINE_DRIVERS)
    ):
        raise ValueError("Chọn ít nhất một biến điều chỉnh EnB được hỗ trợ, mỗi biến xuất hiện một lần.")
    if df.columns.has_duplicates:
        raise ValueError("Tên cột phải duy nhất để xác định số đo của từng hạng mục.")
    linear_drivers = [driver for driver in driver_cols if driver not in _TEMPERATURE_DRIVERS]
    training_drivers = driver_cols
    if model_type not in ("ols", "auto"):
        training_drivers = [*linear_drivers, "temp_c"]
    elif model_type == "auto" and not driver_cols:
        training_drivers = driver_cols = ["temp_c"]

    needed = {"timestamp", *meter_cols, *training_drivers}
    if "hdd" in needed:
        needed = (needed - {"hdd"}) | {"temp_c"}
    missing_columns = needed.difference(df.columns)
    if missing_columns:
        raise ValueError(f"Thiếu cột cho đường cơ sở: {', '.join(sorted(missing_columns))}.")

    source = df.assign(timestamp=reporting_timestamps(df["timestamp"]))
    if "hdd" in training_drivers:
        hdd_base_temp_c = config_number(hdd_base_temp_c, "hdd_base_temp_c")
        temperature = finite_readings(source["temp_c"])
        source["hdd"] = (hdd_base_temp_c - temperature.where(temperature.between(-100, 70))).clip(lower=0)
    recorded = source["timestamp"].dropna()
    if recorded.empty:
        raise ValueError("Cần mốc thời gian có số đo để chọn kỳ phân tích.")
    if baseline_period[0] < recorded.min().date() or reporting_period[1] > recorded.max().date():
        raise ValueError("Hai kỳ phải nằm trong phạm vi ngày của dữ liệu nguồn.")
    schedule = _sampling_schedule(recorded, baseline_period, reporting_period, granularity)
    baseline_sample, baseline_coverage = _interval_samples(
        source, baseline_period, meter_cols, training_drivers, schedule
    )
    balance: dict[str, float] = {}
    selected_model = model_type
    if model_type == "ols":
        fit = _fit_linear(
            driver_cols, baseline_sample[driver_cols].to_numpy(), baseline_sample["actual_kwh"].to_numpy()
        )
    elif model_type == "auto":
        if "temp_c" in source:
            common_drivers = list(dict.fromkeys([*training_drivers, "temp_c"]))
            common_sample, common_coverage = _interval_samples(source, baseline_period, meter_cols, common_drivers, schedule)
            try:
                fit, selected_model, balance = _auto_fit(common_sample, driver_cols, linear_drivers, hourly=hourly)
            except ValueError:
                if training_drivers == common_drivers:
                    raise
            else:
                baseline_sample, baseline_coverage = common_sample, common_coverage
        if selected_model == "auto":
            fit = _fit_linear(
                driver_cols, baseline_sample[driver_cols].to_numpy(), baseline_sample["actual_kwh"].to_numpy()
            )
            if not _physical_slopes(fit):
                raise ValueError("Không tìm được mô hình EnB tự động có hệ số nhiệt phù hợp vật lý.")
            selected_model = "ols"
    elif model_type == "towt":
        fit = _towt_fit(baseline_sample, linear_drivers)
    else:
        fit, balance = _change_point_fit(baseline_sample, linear_drivers, model_type)

    fitted_drivers = [*linear_drivers, "temp_c"] if fit.towt is not None else (linear_drivers if balance else driver_cols)
    model = _model_diagnostics(baseline_sample, fit, fitted_drivers, selected_model, balance, hdd_base_temp_c)
    model["requested_model_type"] = model_type
    coefficients = _coefficient_tests(fit, model["coefficients"], limits["max_p_value"])
    ashrae_check = _ashrae_check(baseline_sample, fit, model, coefficients, schedule, limits)

    range_columns = model["drivers"]
    reporting_sample, reporting_coverage = _interval_samples(
        source, reporting_period, meter_cols, range_columns, schedule
    )

    reporting_drivers = reporting_sample[range_columns]
    within_range = reporting_drivers.ge(baseline_sample[range_columns].min()).all(axis=1)
    within_range &= reporting_drivers.le(baseline_sample[range_columns].max()).all(axis=1)
    if fit.towt is not None:
        within_range &= np.isin(_week_hours(reporting_sample.index), fit.towt.slots)
    eligible = reporting_sample.loc[within_range].copy()
    with np.errstate(over="ignore", invalid="ignore"):
        features = (fit.towt.features(eligible, linear_drivers) if fit.towt is not None
                    else _features(eligible, fitted_drivers, balance))
        expected = fit.predict(features)
    finite = np.isfinite(expected)
    # Triệt sai số dấu quanh 0 do phép khớp và phép nhân ma trận.
    rounding_tol = 32 * np.finfo(float).eps * baseline_sample["actual_kwh"].max()
    negative = finite & (expected < -rounding_tol)
    valid = finite & ~negative
    paired = eligible.loc[valid].copy()
    paired["expected_kwh"] = np.maximum(expected[valid], 0.0)
    applied_nra = _apply_adjustments(paired, non_routine_adjustments, schedule)
    reporting_coverage.update(
        eligible_rows=len(paired),
        coverage_pct=100.0 * len(paired) / reporting_coverage["expected_rows"],
        out_of_range_rows=int((~within_range).sum()),
        negative_prediction_rows=int(negative.sum()),
        invalid_prediction_rows=int((~finite).sum()),
    )

    months = pd.period_range(*reporting_period, freq="M")
    groups = dict(tuple(paired.groupby(paired.index.to_period("M"))))
    empty = paired.iloc[:0]
    monthly = []
    for month in months:
        measured = groups.get(month, empty)
        monthly.append({
            "month": str(month), "eligible_rows": len(measured), **_totals(measured),
            "nra_total_kwh": fsum(measured["nra_kwh"]),
        })
    summary = _totals(paired)
    uncertainty = _uncertainty(
        baseline_sample,
        fit,
        summary,
        len(paired),
        limits["confidence_level"],
        schedule,
        meter_accuracy_pct=meter_accuracy_val,
    )
    fsu_90 = uncertainty["fsu_90_pct"]
    savings_kwh = summary["savings_kwh"]
    significant_savings = (
        fsu_90 is not None and fsu_90 < 50 and savings_kwh is not None and savings_kwh > 0
    )
    differences = paired["actual_kwh"] - paired["expected_kwh"] - paired["nra_kwh"]
    if granularity == "shift":
        differences = differences.groupby(paired.index.normalize()).sum()
    cusum = differences.cumsum()
    if not np.isfinite(cusum).all():
        raise ValueError("CUSUM vượt phạm vi tính toán.")

    warnings = []
    if baseline_coverage["eligible_rows"] < baseline_coverage["expected_rows"]:
        warnings.append(f"Kỳ cơ sở thiếu {unit} hoặc thiếu số đo hợp lệ. Cần xem lại tính đại diện.")
    if reporting_coverage["eligible_rows"] < reporting_coverage["expected_rows"]:
        warnings.append(f"Kết quả kỳ báo cáo chỉ gồm các {unit} đủ điều kiện trong bảng độ phủ.")
    if reporting_coverage["out_of_range_rows"]:
        warnings.append(f"Đã loại {unit} có biến liên quan ngoài khoảng quan sát của kỳ cơ sở.")
    if reporting_coverage["negative_prediction_rows"] or reporting_coverage["invalid_prediction_rows"]:
        warnings.append(f"Đã loại {unit} có điện tham chiếu âm hoặc vượt phạm vi tính toán.")
    if model["r2"] is None:
        warnings.append("Điện kỳ cơ sở không biến thiên, nên R² không xác định.")
    invalid_timestamp_rows = int(source["timestamp"].isna().sum())
    if invalid_timestamp_rows:
        warnings.append("Có bản ghi không đọc được thời gian và không thể xếp vào kỳ phân tích.")
    if any(not adjustment["applied_days"] for adjustment in applied_nra):
        warnings.append("Có NRA không giao với ngày đủ điều kiện của kỳ báo cáo.")
    if (paired["nra_kwh"] < -paired["expected_kwh"]).any():
        warnings.append(f"Có {unit} điện tham chiếu sau NRA âm. Cần xác minh lại điều chỉnh.")

    if hourly:
        series = [
            {"date": stamp.isoformat(), "actual_kwh": float(row.actual_kwh),
             "expected_kwh": float(row.expected_kwh), "nra_kwh": float(row.nra_kwh),
             "hourly_diff_kwh": float(diff), "cusum_kwh": float(total)}
            for stamp, row, diff, total in zip(paired.index, paired.itertuples(), differences, cusum)
        ]
    else:
        series = [
            {"date": stamp.date().isoformat(), "daily_diff_kwh": float(diff), "cusum_kwh": float(total)}
            for stamp, diff, total in zip(differences.index, differences, cusum)
        ]

    return {
        "meter_columns": meter_cols,
        "invalid_timestamp_rows": invalid_timestamp_rows,
        "baseline": baseline_coverage,
        "reporting": reporting_coverage,
        "model": model,
        "coefficients": coefficients,
        "ashrae14_check": ashrae_check,
        "uncertainty": uncertainty,
        "statistically_significant_savings": significant_savings,
        "nra_total_kwh": fsum(paired["nra_kwh"]),
        "non_routine_adjustments": applied_nra,
        "cusum_series": series,
        "summary": summary,
        "monthly": monthly,
        "warnings": warnings,
        "assumptions": [
            f"Mỗi dòng đủ điều kiện là một {unit} đo và ranh giới đo giống nhau ở hai kỳ.",
            *(["Mốc đo là đầu ca theo lịch lặp hằng ngày của kỳ cơ sở. Kiểm định dùng tổng của ngày đủ ca "
               "và ngưỡng ngày của dự án. CUSUM gộp theo ngày bắt đầu ca."] if granularity == "shift" else []),
            *(["TOWT dùng giờ địa phương trong tuần và hồi quy nhiệt độ tuyến tính từng đoạn "
               "với trọng số bằng nhau cho các quan sát kỳ cơ sở.", fit.towt.schedule_note()]
              if fit.towt is not None else []),
            "Điện tham chiếu lấy từ mô hình kỳ cơ sở với biến liên quan đo tại kỳ báo cáo.",
            {"hourly": "Mỗi giờ đủ dữ liệu nhận 1/24 mức NRA theo ngày. Các NRA trùng kỳ được cộng dồn.",
             "shift": "NRA được phân bổ theo số giờ của mỗi ca đủ dữ liệu giao với ngày áp dụng."
             }.get(granularity, "NRA có dấu, cộng dồn khi trùng ngày và áp dụng trên các ngày báo cáo đủ dữ liệu."),
            (f"FSU theo {unit} phản ánh bất định mô hình. Điểm gãy được giữ cố định khi tính FSU. "
             "FSU tổng hợp kết hợp bất định mô hình và sai số cấp chính xác đồng hồ đo theo quy tắc bình phương tổng."),
            "Kỳ cơ sở cần đại diện cho các chế độ vận hành và mùa liên quan.",
            ("Kết quả phản ánh chênh lệch theo mô hình. Cần đánh giá thay đổi vận hành và "
             "ranh giới đo để xác nhận tiết kiệm của một giải pháp."),
        ],
    }
