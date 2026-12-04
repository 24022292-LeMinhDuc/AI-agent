"""Biểu giá theo thời gian và chất lượng điện năng."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from math import isfinite

import numpy as np
import pandas as pd

from .utils import (
    _batches,
    _normalized_intervals,
    _query_batches,
    _query_row,
    _resolved_total_columns,
    _row_energy_total,
    _energy_readings,
    _total_source,
    _audit_warnings,
    _availability,
    _reading,
    finite_readings,
    normalize_label,
)


_PERIOD_NAMES = {
    "cao diem": "peak", "peak": "peak", "binh thuong": "normal", "normal": "normal",
    "thap diem": "off_peak", "off peak": "off_peak",
}


def _tariff_weights(df: pd.DataFrame) -> pd.DataFrame:
    """Tỷ phần điện theo giá. Cột tùy chọn tách khoảng giao giữa bình thường và cao điểm."""
    labels = df.get("tariff_period", pd.Series(index=df.index, dtype="string"))
    periods = labels.astype("category").map(normalize_label, na_action="ignore").map(_PERIOD_NAMES)
    weights = pd.DataFrame({p: periods.eq(p).astype(float) for p in ("peak", "normal", "off_peak")})
    if "tariff_peak_fraction" in df:
        share = finite_readings(df["tariff_peak_fraction"])
        split = periods.isin(["normal", "peak"])
        weights.loc[split, "peak"] = share[split]
        weights.loc[split, "normal"] = 1 - share[split]
        valid = share.between(0, 1) & (split | share.eq(0))
        weights.loc[~valid] = np.nan
    return weights.where(periods.notna(), axis=0)


def _valid_rate(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value) or value < 0:
        return None
    return float(value)


def _row_prices(weights: pd.DataFrame, tariff) -> pd.Series:
    if isinstance(tariff, Mapping):
        prices = pd.Series({period: _valid_rate(tariff.get(period)) for period in weights}, dtype=float)
        missing = weights.loc[:, prices.isna()].gt(0).any(axis=1)
        return weights.mul(prices).sum(axis=1, min_count=1).mask(missing)
    rates = pd.Series(tariff, index=weights.index, dtype="float64")
    rates = finite_readings(rates)
    return rates.where(rates.ge(0))


def _weighted_price(kwh: pd.Series, rates: pd.Series) -> float | None:
    """Đơn giá bình quân chỉ dùng khi mọi kWh dương đều có giá."""
    if (kwh.gt(0) & rates.isna()).any() or kwh.sum() <= 0:
        return None
    return float((kwh * rates).sum() / kwh.sum())


_PERIODS = ("peak", "normal", "off_peak")


def _tariff_batches(
    rows: pd.DataFrame, boundary: Sequence[str], tariff, target: float,
) -> Iterator[pd.DataFrame]:
    for part in _batches(rows):
        if "timestamp" in part:
            part = part.loc[part["timestamp"].notna()]
        total = _row_energy_total(_energy_readings(part, boundary), require_complete=True)
        weights = _tariff_weights(part)
        data = weights.copy(deep=False)
        data["ts"] = part.get("timestamp", pd.NaT)
        data["total"] = total
        data["cost"] = total * _row_prices(weights, tariff)
        data["reported"] = _reading(part, "energy_cost_vnd")
        data["demand"] = _reading(part, "peak_demand_kw")
        pf = _reading(part, "power_factor")
        data["pf"] = pf.where(pf.gt(0) & pf.le(1))
        data["low"] = data["pf"].lt(target)
        low_pf = data["pf"].where(data["low"])
        data["surcharge"] = data["cost"] * (target / low_pf - 1)
        data["kvar"] = data["demand"] * (np.tan(np.arccos(low_pf)) - np.tan(np.arccos(target)))
        data["unknown_pf"] = data["pf"].isna() & total.ne(0)
        yield data


def _tariff_summary(conn):
    return _query_row(conn, """
        SELECT count(*) AS n, count(ts) AS dates, count(total) AS energy_rows, sum(total) AS energy,
               count(*) FILTER (WHERE total IS NOT NULL AND peak IS NOT NULL) AS classified,
               coalesce(sum(total) FILTER (WHERE peak IS NULL), 0) AS unclassified_kwh,
               count(*) FILTER (WHERE total > 0 AND cost IS NULL) AS unpriced,
               count(cost) AS priced_rows, sum(cost) AS priced_cost_vnd, sum(reported) AS reported_cost_vnd,
               sum(cost - reported) AS cost_difference_vnd, count(cost - reported) AS cost_paired_rows,
               max(demand) AS peak_demand_kw, count(demand) AS demand_rows,
               CAST(min(ts) FILTER (WHERE demand = (SELECT max(demand) FROM readings)) AS VARCHAR) AS peak_time,
               bool_and(ts = date_trunc('day', ts)) AS midnight,
               count(pf) AS pf_rows, avg(pf) AS mean_power_factor, count(*) FILTER (WHERE low) AS low_n,
               count(DISTINCT ts::DATE) FILTER (WHERE low) AS low_days,
               count(*) FILTER (WHERE unknown_pf) AS unknown_pf_n,
               sum(surcharge) AS penalty, count(surcharge) AS penalty_priced_rows, max(kvar) AS kvar
        FROM readings
    """)


def _tou_by_month(conn, tariff, has_known):
    sums = ", ".join(f"sum(total * {p}) FILTER (WHERE {p} > 0) AS {p}, "
                     f"count(total) FILTER (WHERE {p} > 0) AS {p}_n" for p in _PERIODS)
    monthly = conn.execute(f"""
        SELECT coalesce(strftime(ts, '%Y-%m'), 'Toàn bộ') AS month, {sums}, max(demand) AS demand
        FROM readings GROUP BY month ORDER BY month
    """).df()
    profile = [{"month": row["month"], "period": p, "kwh": row[p]}
               for row in monthly.to_dict("records") for p in _PERIODS]
    breakdown = []
    for p in _PERIODS:
        rate = _valid_rate(tariff.get(p) if isinstance(tariff, Mapping) else tariff)
        kwh = float(monthly[p].sum()) if has_known else None
        breakdown.append({"period": p, "rows": int(monthly[f"{p}_n"].sum()), "kwh": kwh,
                          "rate_vnd_per_kwh": rate, "cost_vnd": kwh * rate if kwh is not None and rate is not None else None})
    peaks = monthly.loc[monthly["month"].ne("Toàn bộ"), "demand"].dropna()
    return breakdown, profile, float(peaks.sum()) if len(peaks) else None


def _power_factor_alerts(conn):
    result = conn.execute("""
        SELECT coalesce(strftime(ts, '%Y-%m-%d'), 'Chưa có ngày') AS day,
               count(*) FILTER (WHERE low) AS records, min(pf) FILTER (WHERE low) AS min_pf,
               max(kvar) AS compensation_kvar,
               CASE WHEN NOT bool_or(unknown_pf OR (low AND cost IS NULL)) THEN sum(surcharge) END AS penalty_vnd
        FROM readings GROUP BY day HAVING count(*) FILTER (WHERE low) > 0 ORDER BY day
    """)
    columns = [field[0] for field in result.description]
    return [dict(zip(columns, row, strict=True)) for row in result.fetchall()]


def tariff_and_power_quality_analysis(df: pd.DataFrame, config: Mapping) -> dict:
    """Phân tích điện năng theo nhãn TOU và chất lượng điện trên cùng khoảng đo."""
    policy = config.get("power_factor_penalty", {})
    target = float(policy.get("min_pf", .90))
    demand_rate = float(policy.get("demand_charge_vnd_per_kw", 0))
    if not 0 < target <= 1 or not isfinite(demand_rate) or demand_rate < 0:
        raise ValueError("Ngưỡng cos φ phải trong (0, 1] và đơn giá công suất phải không âm, hữu hạn.")
    rows, quality = _normalized_intervals(df)
    if "timestamp" in rows:
        quality["invalid_timestamp_rows"] = int(rows["timestamp"].isna().sum())
    boundary = _resolved_total_columns(rows, [col for col in rows if str(col).startswith("kwh_")])
    tariff = config.get("tariff_vnd_per_kwh")
    with _query_batches(_tariff_batches(rows, boundary, tariff, target)) as conn:
        stats = _tariff_summary(conn)
        known = bool(stats["classified"])
        breakdown, profile, monthly_peaks = _tou_by_month(conn, tariff, known)
        alerts = _power_factor_alerts(conn)

    energy, peak = stats["energy"], stats["peak_demand_kw"]
    peak_kwh = breakdown[0]["kwh"]
    peak_share = 100 * peak_kwh / energy if known and energy and not stats["unclassified_kwh"] else None
    peak_rate, off_rate = breakdown[0]["rate_vnd_per_kwh"], breakdown[2]["rate_vnd_per_kwh"]
    shift = None
    if peak_share is not None and peak_rate is not None and off_rate is not None:
        shift = .10 * peak_kwh * max(0., peak_rate - off_rate)

    load_factor = hours = None
    load_reason = "Cần kWh và đỉnh kW đủ trên các khoảng đo đều, liên tiếp, tối đa một ngày mỗi khoảng."
    warnings = _audit_warnings(quality)
    n = stats["n"]
    if n >= 2 and peak and stats["dates"] == stats["energy_rows"] == stats["demand_rows"] == n:
        times = rows["timestamp"].dropna()
        if not times.is_monotonic_increasing:
            times = times.sort_values()
        intervals = times.diff().iloc[1:]
        step = intervals.iloc[0] / pd.Timedelta(hours=1)
        if 0 < step <= 24 and intervals.eq(intervals.iloc[0]).all():
            hours = float(step * n)
            load_factor = energy / (hours * peak)
            if load_factor > 1 + 1e-9:
                load_factor = None
                load_reason = "Công suất trung bình từ kWh vượt đỉnh kW. Kiểm tra đơn vị, khoảng đo và ranh giới điện."
                warnings.append(load_reason)

    if known and stats["dates"] == n and stats["midnight"]:
        peak_share = shift = None
        warnings.append("Dữ liệu chỉ có nhãn giá theo ngày. Chi phí được ước tính theo nhãn; "
                        "cần kWh theo từng khung giờ để đánh giá tỷ trọng cao điểm và dịch tải.")

    has_pf = bool(stats["pf_rows"])
    incomplete_pf = stats["unknown_pf_n"] > 0 or stats["penalty_priced_rows"] != stats["low_n"]
    penalty = (stats["penalty"] or 0.) if has_pf and not incomplete_pf else None
    sections = {
        "tou": _availability(known, "Cần kWh và nhãn khung giờ hợp lệ trên cùng khoảng đo."),
        "demand": _availability(peak is not None, "Thiếu số đo công suất đỉnh kW hợp lệ."),
        "load_factor": _availability(load_factor is not None, load_reason),
        "power_factor": _availability(has_pf, "Cần cos φ đo được trong khoảng (0, 1]."),
    }
    if known and stats["unpriced"]:
        warnings.append("Có kWh chưa xác định đơn giá. Bảng chi phí chỉ phản ánh các khoảng đã ghép được giá.")
    if 0 < stats["energy_rows"] < n:
        warnings.append("Có khoảng thiếu điện năng tại ranh giới đo. Kết quả TOU dùng các khoảng đủ điện.")
    if has_pf and incomplete_pf:
        warnings.append("Chưa đủ cos φ hoặc tiền điện theo khoảng để ước tính tiền phạt cả kỳ.")
    available = known or peak is not None or has_pf or stats["reported_cost_vnd"] is not None or stats["priced_cost_vnd"] is not None
    return {
        **_availability(available, " ".join(warnings) or "Cần số đo có khung giá, chi phí, công suất đỉnh hoặc cos φ hợp lệ."),
        "electricity_source": _total_source(boundary), "tou": breakdown, "tou_profile": profile,
        "peak_share_pct": peak_share, "shift_savings_vnd": shift, "shift_fraction": .10,
        "estimated_cost_vnd": None if stats["unpriced"] else stats["priced_cost_vnd"],
        **{key: stats[key] for key in ("priced_cost_vnd", "reported_cost_vnd", "cost_difference_vnd",
           "cost_paired_rows", "unclassified_kwh", "energy_rows", "priced_rows", "peak_demand_kw",
           "mean_power_factor", "pf_rows", "penalty_priced_rows")},
        "peak_timestamp": pd.Timestamp(stats["peak_time"]).isoformat() if stats["peak_time"] else None,
        "load_factor": load_factor, "period_hours": hours, "min_pf": target,
        "low_pf_records": stats["low_n"] if has_pf else None,
        "low_pf_days": stats["low_days"] if has_pf and stats["dates"] else None,
        "reactive_penalty_vnd": penalty,
        "compensation_kvar": stats["kvar"] if stats["low_n"] or not has_pf else 0.,
        "demand_charge_vnd": monthly_peaks * demand_rate if monthly_peaks is not None else None,
        "demand_charge_vnd_per_kw": demand_rate, "pf_alerts": alerts,
        "interval_quality": quality, "warnings": warnings, "sections": sections,
    }
