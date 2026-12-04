"""Tổng hợp chỉ số, thời tiết và so sánh kỳ."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from math import isfinite

import duckdb
import numpy as np
import pandas as pd

from project_config import config_number

from .utils import (
    KW_PER_REFRIGERATION_TON,
    TOTAL_METER,
    _AUDIT_METRICS,
    _batches,
    _normalized_intervals,
    _query_batches,
    _query_row,
    _reading,
    _resolved_total_columns,
    _energy_readings,
    _factory_rows,
    _optional_number,
    _row_energy_total,
    _total_source,
    finite_readings,
    reporting_timestamps,
    resolve_measurement_rows,
    submeter_columns,
    total_meter_columns,
)
from .tariff_pq import (
    _row_prices,
    _tariff_weights,
)


def _analysis_batches(
    rows: pd.DataFrame, meters: list[str], boundary: Sequence[str], *,
    dates: tuple[pd.Timestamp, pd.Timestamp] | None = None,
    summary: bool = False, audit: bool = False, tariff=None,
) -> Iterator[pd.DataFrame]:
    """Chuẩn hóa riêng cột cần thiết trong từng lô đã đối chiếu mốc đo."""
    markers = {
        col: pd.to_datetime(keys, format="ISO8601")
        for col, keys in rows.attrs.get("interpolated_intervals", {}).items()
        if summary and col in meters and keys
    }
    for part in _batches(rows):
        if "timestamp" in part:
            ts = part["timestamp"]
            valid = ts.notna() if dates is None else ts.ge(dates[0]) & ts.lt(dates[1])
            part = part.loc[valid]
        energy = _energy_readings(part, meters)
        data = energy.set_axis([f"m{i}" for i in range(len(meters))], axis=1)
        data["ts"] = part.get("timestamp", pd.NaT)
        selected = energy[list(boundary)]
        data["total"] = _row_energy_total(selected)
        data["complete"] = _row_energy_total(selected, require_complete=True)
        data["production"] = _reading(part, "production_t")
        data["temp"] = finite_readings(part["temp_c"]) if "temp_c" in part else np.nan
        if summary:
            data["factory"] = _factory_rows(part)
            data["humidity"] = _valid_humidities(part["outdoor_humidity_pct"]) if "outdoor_humidity_pct" in part else np.nan
            if isinstance(tariff, Mapping):
                data["rate"] = _row_prices(_tariff_weights(part), tariff)
            for i, col in enumerate(meters):
                data[f"filled{i}"] = (energy[col].notna() & data["ts"].isin(markers[col])
                                       if col in markers else False)
        if audit:
            for col in {col for col, _ in _AUDIT_METRICS.values()} & set(part):
                data[col] = _reading(part, col)
            if "boiler_fuel_kg" in part:
                data["fuel_kg"] = _reading(part, "boiler_fuel_kg")
                labels = part.get("fuel_type", pd.Series(pd.NA, index=part.index, dtype="string"))
                data["fuel"] = labels.astype("string").str.strip().replace("", pd.NA).fillna("Chưa ghi loại")
            if {"facility_type", "floor_area_m2"} <= set(part):
                data["building"] = part["facility_type"].eq("Toa_nha").fillna(False)
                data["area"] = _reading(part, "floor_area_m2")
            if "cooling_load_rth" in part:
                data["cooling"] = _reading(part, "cooling_load_rth")
        yield data


def _audit_result(
    conn: duckdb.DuckDBPyConnection, source: pd.DataFrame, meters: list[str], boundary: Sequence[str],
) -> dict:
    reconciliation = None
    if TOTAL_METER in boundary and (subs := submeter_columns(meters)):
        # Phép cộng SQL chỉ có giá trị khi đủ tất cả công tơ con.
        subtotal = " + ".join(f"m{meters.index(col)}" for col in subs)
        reconciliation = _query_row(conn, f"""
            SELECT count(*) AS paired_rows, sum(total) AS metered_total_kwh,
                   sum(submeters) AS submeter_kwh, sum(total) - sum(submeters) AS residual_kwh
            FROM (SELECT total, {subtotal} AS submeters FROM readings)
            WHERE total IS NOT NULL AND submeters IS NOT NULL
        """)
    audit = {}
    result = {"energy_reconciliation": reconciliation, "reported_audit": audit}
    if "timestamp" not in source:
        return result
    aggregates = []
    for metric, (col, operator) in _AUDIT_METRICS.items():
        if col in source:
            valid = " FILTER (WHERE power_factor <= 1)" if col == "power_factor" else ""
            aggregates.extend([f"{operator}({col}){valid} AS {metric}", f"count({col}){valid} AS {metric}_n"])
    stats = _query_row(conn, "SELECT " + ", ".join(["count(*) AS n", *aggregates]) + " FROM readings")
    for metric in _AUDIT_METRICS:
        if metric in stats:
            audit[metric] = {"value": stats[metric], "rows": stats[f"{metric}_n"]}
    if "boiler_fuel_kg" in source:
        fuels = conn.execute("""
            SELECT fuel, sum(fuel_kg), count(*) FROM readings
            WHERE fuel_kg IS NOT NULL GROUP BY fuel ORDER BY fuel
        """).fetchall()
        audit["boiler_fuel_kg_by_type"] = {fuel: {"value": kg, "rows": n} for fuel, kg, n in fuels}
    if {"facility_type", "floor_area_m2"} <= set(source):
        building, smallest, area, count, kwh = conn.execute("""
            SELECT bool_and(building), min(area) FILTER (WHERE area > 0), max(area),
                   count(complete) FILTER (WHERE area > 0), sum(complete) FILTER (WHERE area > 0)
            FROM readings
        """).fetchone()
        if building and count and smallest == area:
            audit["building_eui"] = {"floor_area_m2": area, "paired_rows": count, "kwh": kwh, "kwh_per_m2": kwh / area}
    if "kwh_chiller" in meters and "cooling_load_rth" in source:
        chiller = f"m{meters.index('kwh_chiller')}"
        count, kwh, cooling = conn.execute(f"""
            SELECT count(*), sum({chiller}), sum(cooling) FROM readings WHERE {chiller} > 0 AND cooling > 0
        """).fetchone()
        if count:
            audit["chiller"] = {"paired_rows": count, "electricity_kwh": kwh, "cooling_load_rth": cooling,
                                "kw_per_rt": kwh / cooling, "cop": KW_PER_REFRIGERATION_TON * cooling / kwh}
    if audit:
        audit["valid_timestamp_rows"] = stats["n"]
    return result


def _source_audit(df, meters, boundary, dates=None):
    rows, _ = _normalized_intervals(df)
    with _query_batches(_analysis_batches(rows, meters, boundary, dates=dates, audit=True)) as conn:
        return _audit_result(conn, rows, meters, boundary)


def _energy_coverage(df: pd.DataFrame, energy: pd.DataFrame) -> dict:
    """Đếm riêng số đo được giữ, ô nội suy và ô trống trong kỳ đang xem."""
    filled = df.attrs.get("interpolated_intervals", {})
    intervals = (reporting_timestamps(df["timestamp"]) if "timestamp" in df
                 else pd.Series(range(len(df)), index=df.index))
    coverage = {}
    for column, valid in energy.notna().items():
        markers = filled.get(column, ())
        if markers and "timestamp" in df:
            markers = pd.to_datetime(markers, format="ISO8601")
        interpolated = int((intervals.isin(markers) & valid).sum())
        available = int(valid.sum())
        coverage[column] = {"measured": available - interpolated, "interpolated": interpolated,
                            "missing": len(df) - available}
    return coverage


def dataset_summary(
    df: pd.DataFrame, kwh_cols: Sequence[str], *, audit_df: pd.DataFrame | None = None,
) -> dict[str, object]:
    """Tóm tắt metadata và các chỉ số có sẵn trong dataset."""
    intervals, quality = resolve_measurement_rows(df)
    valid_timestamps = pd.Series(dtype="datetime64[ns]")
    observed = intervals
    if "timestamp" in intervals.columns:
        timestamps = reporting_timestamps(intervals["timestamp"])
        valid_timestamps = timestamps.dropna()
        observed = intervals.loc[timestamps.notna()]
    energy = _energy_readings(observed, kwh_cols)
    energy_totals = energy.sum(min_count=1)
    total_columns = total_meter_columns(intervals, kwh_cols)
    row_total = _row_energy_total(energy[total_columns])
    production_readings = (
        finite_readings(observed["production_t"])
        if "production_t" in observed.columns
        else pd.Series(float("nan"), index=observed.index)
    )
    production = production_readings.where(production_readings.ge(0)).sum(min_count=1)
    temperature = (
        finite_readings(observed["temp_c"]).mean()
        if "temp_c" in observed.columns
        else float("nan")
    )

    return {
        "rows": len(df),
        "columns": [str(column) for column in df.columns],
        "missing_values_by_column": {
            str(column): int(count) for column, count in df.isna().sum().items()
        },
        "date_start": valid_timestamps.min().date().isoformat() if len(valid_timestamps) else None,
        "date_end": valid_timestamps.max().date().isoformat() if len(valid_timestamps) else None,
        "valid_timestamp_rows": len(valid_timestamps),
        "interval_quality": quality,
        "energy_rows_by_column": energy.count().to_dict(),
        "energy_coverage_by_column": _energy_coverage(observed, energy),
        "energy_kwh_by_column": {
            str(column): float(value) if pd.notna(value) else None
            for column, value in energy_totals.items()
        },
        "total_kwh": _optional_number(row_total.sum(min_count=1)),
        "total_source": _total_source(total_columns),
        "total_energy_rows": int(row_total.count()),
        **_source_audit(audit_df if audit_df is not None and "timestamp" in audit_df else observed,
                        list(energy.columns), total_columns),
        "production_tons": float(production) if pd.notna(production) else None,
        "average_temp_c": float(temperature) if pd.notna(temperature) else None,
    }


def _valid_temperatures(values: pd.Series) -> pd.Series:
    """Chuẩn hóa nhiệt độ ngoài trời (°C) trong phạm vi vật lý."""
    temps = finite_readings(values)
    return temps.where(temps.between(-100, 70))


def _valid_humidities(values: pd.Series) -> pd.Series:
    """Chuẩn hóa độ ẩm tương đối (%) trong phạm vi 0–100."""
    humidity = finite_readings(values)
    return humidity.where(humidity.between(0, 100))


def degree_days_summary(
    df: pd.DataFrame,
    *,
    cdd_base_temp_c: float = 24.0,
    hdd_base_temp_c: float = 18.0,
) -> dict[str, object]:
    """Tính tổng hợp nhiệt độ, độ ẩm và ngày độ CDD/HDD theo ngày lịch."""
    cdd_base = config_number(cdd_base_temp_c, "cdd_base_temp_c")
    hdd_base = config_number(hdd_base_temp_c, "hdd_base_temp_c")
    total_days = (
        int(reporting_timestamps(df["timestamp"]).dropna().dt.normalize().nunique())
        if "timestamp" in df.columns
        else len(df)
    )
    empty_result: dict[str, object] = {
        "cdd_base_temp_c": cdd_base,
        "hdd_base_temp_c": hdd_base,
        "total_days": total_days,
        "temp_days": 0,
        "average_temp_c": None,
        "min_temp_c": None,
        "max_temp_c": None,
        "cdd_total": None,
        "hdd_total": None,
        "average_humidity_pct": None,
    }
    if df.empty or "temp_c" not in df.columns:
        return empty_result

    temps = _valid_temperatures(df["temp_c"])
    if "timestamp" in df.columns:
        days = reporting_timestamps(df["timestamp"]).dt.normalize()
        valid_mask = days.notna() & temps.notna()
        daily_temp = temps.loc[valid_mask].groupby(days.loc[valid_mask]).mean()
    else:
        daily_temp = temps.dropna()

    humidity_mean: float | None = None
    if "outdoor_humidity_pct" in df.columns:
        humidities = _valid_humidities(df["outdoor_humidity_pct"])
        if "timestamp" in df.columns:
            days = reporting_timestamps(df["timestamp"]).dt.normalize()
            valid_h = days.notna() & humidities.notna()
            daily_h = humidities.loc[valid_h].groupby(days.loc[valid_h]).mean()
        else:
            daily_h = humidities.dropna()
        if not daily_h.empty:
            humidity_mean = float(daily_h.mean())

    if daily_temp.empty:
        return {**empty_result, "average_humidity_pct": humidity_mean}

    cdd_series = (daily_temp - cdd_base).clip(lower=0.0)
    hdd_series = (hdd_base - daily_temp).clip(lower=0.0)
    return {
        "cdd_base_temp_c": cdd_base,
        "hdd_base_temp_c": hdd_base,
        "total_days": total_days,
        "temp_days": len(daily_temp),
        "average_temp_c": float(daily_temp.mean()),
        "min_temp_c": float(daily_temp.min()),
        "max_temp_c": float(daily_temp.max()),
        "cdd_total": float(cdd_series.sum()),
        "hdd_total": float(hdd_series.sum()),
        "average_humidity_pct": humidity_mean,
    }


def _linear_correlation(x: np.ndarray, y: np.ndarray) -> tuple[float | None, float | None, float | None]:
    """Tính hệ số tương quan Pearson r, R² và độ dốc OLS cho cặp chuỗi ngày."""
    if len(x) < 3:
        return None, None, None
    x_centered = x - x.mean()
    y_centered = y - y.mean()
    ss_x = float(x_centered @ x_centered)
    ss_y = float(y_centered @ y_centered)
    if ss_x <= 0 or ss_y <= 0:
        return None, None, None
    slope = float((x_centered @ y_centered) / ss_x)
    r = float((x_centered @ y_centered) / np.sqrt(ss_x * ss_y))
    r = max(-1.0, min(1.0, r))
    return r, r * r, slope


def weather_sensitivity_analysis(
    df: pd.DataFrame,
    kwh_cols: Sequence[str],
    *,
    cdd_base_temp_c: float = 24.0,
    hdd_base_temp_c: float = 18.0,
) -> dict[str, object]:
    """Đánh giá mức độ phụ thuộc thời tiết và gợi ý mô hình đường cơ sở ASHRAE 14."""
    cdd_base = config_number(cdd_base_temp_c, "cdd_base_temp_c")
    hdd_base = config_number(hdd_base_temp_c, "hdd_base_temp_c")
    resolved, _ = resolve_measurement_rows(df)
    summary = degree_days_summary(
        resolved, cdd_base_temp_c=cdd_base, hdd_base_temp_c=hdd_base
    )
    base_result: dict[str, object] = {
        **summary,
        "paired_days": 0,
        "r_temp": None,
        "r2_temp": None,
        "slope_kwh_per_c": None,
        "r_cdd": None,
        "r2_cdd": None,
        "slope_kwh_per_cdd": None,
        "r_hdd": None,
        "r2_hdd": None,
        "slope_kwh_per_hdd": None,
        "chiller_r_temp": None,
        "chiller_r2_temp": None,
        "regime": "insufficient_data",
        "recommended_baseline_model": "ols",
        "daily_points": [],
    }
    if resolved.empty or "timestamp" not in resolved.columns or "temp_c" not in resolved.columns:
        return base_result
    meters = [col for col in kwh_cols if col in resolved.columns]
    if not meters:
        return base_result

    days = reporting_timestamps(resolved["timestamp"]).dt.normalize()
    total_cols = total_meter_columns(resolved, meters)
    energy = _energy_readings(resolved, meters)
    daily_kwh = _row_energy_total(energy[total_cols]).groupby(days).sum(min_count=1)
    daily_temp = _valid_temperatures(resolved["temp_c"]).groupby(days).mean()

    paired = pd.DataFrame({"kwh_total": daily_kwh, "temp_c": daily_temp}).dropna()
    paired = paired.loc[paired["kwh_total"].ge(0)]
    if "kwh_chiller" in energy.columns:
        paired["kwh_chiller"] = energy["kwh_chiller"].groupby(days).sum(min_count=1).reindex(paired.index)

    if paired.empty:
        return base_result

    paired["cdd"] = (paired["temp_c"] - cdd_base).clip(lower=0.0)
    paired["hdd"] = (hdd_base - paired["temp_c"]).clip(lower=0.0)
    paired = paired.sort_index()

    y_kwh = paired["kwh_total"].to_numpy(dtype=float)
    x_temp = paired["temp_c"].to_numpy(dtype=float)
    x_cdd = paired["cdd"].to_numpy(dtype=float)
    x_hdd = paired["hdd"].to_numpy(dtype=float)

    r_temp, r2_temp, slope_temp = _linear_correlation(x_temp, y_kwh)
    r_cdd, r2_cdd, slope_cdd = _linear_correlation(x_cdd, y_kwh)
    r_hdd, r2_hdd, slope_hdd = _linear_correlation(x_hdd, y_kwh)

    chiller_r: float | None = None
    chiller_r2: float | None = None
    if "kwh_chiller" in paired.columns:
        chiller_valid = paired[["temp_c", "kwh_chiller"]].dropna()
        chiller_r, chiller_r2, _ = _linear_correlation(
            chiller_valid["temp_c"].to_numpy(dtype=float),
            chiller_valid["kwh_chiller"].to_numpy(dtype=float),
        )

    regime = "insufficient_data"
    recommended = "ols"
    if len(paired) >= 7:
        cool_signal = (r2_cdd or 0.0) if (slope_cdd or 0.0) > 0 else 0.0
        heat_signal = (r2_hdd or 0.0) if (slope_hdd or 0.0) > 0 else 0.0
        temp_signal = r2_temp or 0.0
        if cool_signal >= 0.2 and heat_signal >= 0.2:
            regime = "dual_thermal"
            recommended = "5p"
        elif cool_signal >= 0.2 or (temp_signal >= 0.2 and (slope_temp or 0.0) > 0):
            regime = "cooling_dominated"
            recommended = "3pc"
        elif heat_signal >= 0.2 or (temp_signal >= 0.2 and (slope_temp or 0.0) < 0):
            regime = "heating_dominated"
            recommended = "3ph"
        else:
            regime = "weather_independent"
            recommended = "ols"

    daily_points = [
        {
            "date": idx.date().isoformat(),
            "temp_c": float(row["temp_c"]),
            "kwh_total": float(row["kwh_total"]),
            "cdd": float(row["cdd"]),
            "hdd": float(row["hdd"]),
        }
        for idx, row in paired.iterrows()
    ]

    return {
        **summary,
        "paired_days": len(paired),
        "r_temp": r_temp,
        "r2_temp": r2_temp,
        "slope_kwh_per_c": slope_temp,
        "r_cdd": r_cdd,
        "r2_cdd": r2_cdd,
        "slope_kwh_per_cdd": slope_cdd,
        "r_hdd": r_hdd,
        "r2_hdd": r2_hdd,
        "slope_kwh_per_hdd": slope_hdd,
        "chiller_r_temp": chiller_r,
        "chiller_r2_temp": chiller_r2,
        "regime": regime,
        "recommended_baseline_model": recommended,
        "daily_points": daily_points,
    }


def merge_historical_weather(
    df: pd.DataFrame,
    daily_records: Sequence[object],
    *,
    cdd_base_temp_c: float = 24.0,
    overwrite_existing: bool = False,
) -> tuple[pd.DataFrame, dict[str, int]]:
    """Ghép nhiệt độ và độ ẩm lịch sử theo ngày vào bản sao DataFrame và tính lại CDD."""
    if "timestamp" not in df.columns:
        raise ValueError("Cần cột timestamp để ghép dữ liệu thời tiết theo ngày.")
    cdd_base = config_number(cdd_base_temp_c, "cdd_base_temp_c")

    temp_by_day: dict[object, float] = {}
    humidity_by_day: dict[object, float] = {}
    for record in daily_records:
        if isinstance(record, Mapping):
            raw_day = record.get("day") or record.get("date")
            temp_val = record.get("temp_mean_c")
            humidity_val = record.get("humidity_pct")
        else:
            raw_day = getattr(record, "day", None)
            temp_val = getattr(record, "temp_mean_c", None)
            humidity_val = getattr(record, "humidity_pct", None)
        if raw_day is None:
            continue
        day_key = pd.Timestamp(raw_day).date()
        if temp_val is not None and isfinite(float(temp_val)):
            temp_by_day[day_key] = float(temp_val)
        if humidity_val is not None and isfinite(float(humidity_val)):
            humidity_by_day[day_key] = float(humidity_val)

    updated = df.copy()
    row_days = reporting_timestamps(updated["timestamp"]).dt.normalize().dt.date
    mapped_temp = row_days.map(temp_by_day)
    mapped_humidity = row_days.map(humidity_by_day)

    if "temp_c" in updated.columns and not overwrite_existing:
        existing_temp = _valid_temperatures(updated["temp_c"])
        fill_temp_mask = existing_temp.isna() & mapped_temp.notna()
        updated["temp_c"] = existing_temp.fillna(mapped_temp)
    else:
        fill_temp_mask = mapped_temp.notna()
        updated["temp_c"] = mapped_temp.astype(float)

    if mapped_humidity.notna().any():
        if "outdoor_humidity_pct" in updated.columns and not overwrite_existing:
            existing_h = _valid_humidities(updated["outdoor_humidity_pct"])
            fill_h_mask = existing_h.isna() & mapped_humidity.notna()
            updated["outdoor_humidity_pct"] = existing_h.fillna(mapped_humidity)
        else:
            fill_h_mask = mapped_humidity.notna()
            updated["outdoor_humidity_pct"] = mapped_humidity.astype(float)
    else:
        fill_h_mask = pd.Series(False, index=updated.index)

    updated["cdd"] = (updated["temp_c"] - cdd_base).clip(lower=0.0)
    matched_days = int(row_days[fill_temp_mask].nunique())
    return updated, {
        "matched_days": matched_days,
        "filled_temp_rows": int(fill_temp_mask.sum()),
        "filled_humidity_rows": int(fill_h_mask.sum()),
        "total_rows": len(updated),
    }


def dashboard_analysis(
    df: pd.DataFrame,
    level: str,
    kwh_cols: Sequence[str],
    start_date: str,
    end_date: str,
    tariff_vnd_per_kwh: float | Mapping[str, float] | None,
    *,
    audit_df: pd.DataFrame | None = None,
    cdd_base_temp_c: float = 24.0,
    hdd_base_temp_c: float = 18.0,
) -> dict[str, object]:
    """Tổng hợp biểu đồ và KPI cho khoảng ngày đã chọn."""
    start = pd.Timestamp(start_date)
    end = pd.Timestamp(end_date)
    if start > end:
        raise ValueError("start_date phải trước hoặc bằng end_date.")

    rows, quality = _normalized_intervals(df)
    meters = list(dict.fromkeys(kwh_cols))
    boundary = _resolved_total_columns(rows, meters)
    dates = (start, end + pd.Timedelta(days=1))
    own_audit = audit_df is None or "timestamp" not in audit_df or audit_df is df
    batches = _analysis_batches(rows, meters, boundary, dates=dates, summary=True,
                                tariff=tariff_vnd_per_kwh, audit=own_audit)
    with _query_batches(batches) as conn:
        aggregated = _aggregate_periods(conn, level, meters, rows["timestamp"].dtype)
        audit = _audit_result(conn, rows, meters, boundary) if own_audit else {}
        stats = _dashboard_totals(conn, meters, tariff_vnd_per_kwh)
        weather = _dashboard_weather(conn, cdd_base_temp_c, hdd_base_temp_c, "temp_c" in rows)
    if not own_audit:
        audit = _source_audit(audit_df, meters, boundary, dates)
    return {
        "aggregated": aggregated,
        "summary": {
            "start_date": start.date().isoformat(), "end_date": end.date().isoformat(),
            "interval_quality": quality, "total_source": _total_source(boundary),
            **stats, **audit, **weather,
        },
    }


def _dashboard_totals(conn, meters, tariff):
    fields = ["count(*) AS rows", "sum(total) AS total_kwh", "count(total) AS total_energy_rows",
              "sum(production) AS production_tons",
              "sum(complete) FILTER (WHERE paired) / nullif(sum(production) FILTER (WHERE paired), 0) AS kwh_per_ton",
              "count(*) FILTER (WHERE paired) AS intensity_rows"]
    for i in range(len(meters)):
        fields.extend([f"count(m{i}) AS n{i}", f"sum(m{i}) AS kwh{i}", f"count(*) FILTER (WHERE filled{i}) AS f{i}"])
    if isinstance(tariff, Mapping):
        fields.extend(["sum(complete * rate) AS cost", "sum(complete) AS priced_energy",
                       "count(*) FILTER (WHERE total > 0 AND (complete IS NULL OR rate IS NULL)) AS unpriced"])
    stats = _query_row(conn, "SELECT " + ", ".join(fields) +
                       " FROM (SELECT *, factory AND complete IS NOT NULL AND production IS NOT NULL AS paired FROM readings)")
    if isinstance(tariff, Mapping):
        cost, kwh, unpriced = (stats.pop(key) for key in ("cost", "priced_energy", "unpriced"))
        price = (cost or 0.) / kwh if kwh and not unpriced else None
        if unpriced:
            cost = None
    else:
        price = float(tariff) if tariff is not None else None
        cost = stats["total_kwh"] * price if stats["total_kwh"] is not None and price is not None else None
    counts, coverage, totals = {}, {}, {}
    for i, meter in enumerate(meters):
        counts[meter] = valid = stats.pop(f"n{i}")
        filled = stats.pop(f"f{i}")
        coverage[meter] = {"measured": valid - filled, "interpolated": filled, "missing": stats["rows"] - valid}
        totals[meter] = stats.pop(f"kwh{i}")
    return {**stats, "tariff_vnd_per_kwh": price, "estimated_cost_vnd": cost,
            "energy_rows_by_column": counts, "energy_coverage_by_column": coverage, "energy_kwh_by_column": totals}


def _dashboard_weather(conn, cdd_base_temp_c, hdd_base_temp_c, has_temperature):
    cdd = config_number(cdd_base_temp_c, "cdd_base_temp_c")
    hdd = config_number(hdd_base_temp_c, "hdd_base_temp_c")
    stats = _query_row(conn, """
        WITH daily AS (
            SELECT ts::DATE, avg(temp) FILTER (WHERE temp BETWEEN -100 AND 70) AS t, avg(humidity) AS h
            FROM readings GROUP BY ts::DATE
        )
        SELECT avg(t) AS average_temp_c, min(t) AS min_temp_c, max(t) AS max_temp_c,
               sum(greatest(t - ?, 0)) FILTER (WHERE t IS NOT NULL) AS cdd_total,
               sum(greatest(? - t, 0)) FILTER (WHERE t IS NOT NULL) AS hdd_total, avg(h) AS average_humidity_pct
        FROM daily
    """, [cdd, hdd])
    if not has_temperature:
        stats["average_humidity_pct"] = None
    return {**stats, "cdd_base_temp_c": cdd, "hdd_base_temp_c": hdd}


def _aggregate_periods(conn, level, meters, timestamp_dtype):
    if level not in ("day", "week", "month"):
        raise ValueError("level phải là 'day', 'week' hoặc 'month'.")
    names = list(dict.fromkeys([*meters, TOTAL_METER]))
    sums = ["sum(total)" if col == TOTAL_METER else f"sum(m{meters.index(col)})" for col in names]
    result = conn.execute(f"""
        SELECT date_trunc(?, ts), {", ".join(sums)}, avg(temp), sum(production)
        FROM readings GROUP BY 1 ORDER BY 1
    """, [level]).df()
    if result.empty:
        return pd.DataFrame(columns=["timestamp", *submeter_columns(meters), TOTAL_METER, "temp_c", "production_t"])
    result.columns = ["timestamp", *names, "temp_c", "production_t"]
    # floor("D") giữ đơn vị đầu vào; Period.start_time của tuần/tháng trả về µs.
    result["timestamp"] = result["timestamp"].astype(timestamp_dtype if level == "day" else "datetime64[us]")
    return result


def aggregate_consumption(
    df: pd.DataFrame, level: str, kwh_cols: Sequence[str], *, total_columns: Sequence[str] | None = None,
) -> pd.DataFrame:
    """Gom điện, nhiệt độ và sản lượng theo ngày, tuần hoặc tháng."""
    rows, _ = _normalized_intervals(df)
    meters = list(dict.fromkeys(kwh_cols))
    boundary = _resolved_total_columns(rows, meters) if total_columns is None else total_columns
    with _query_batches(_analysis_batches(rows, meters, boundary)) as conn:
        return _aggregate_periods(conn, level, meters, rows["timestamp"].dtype)


def compare_periods(
    df: pd.DataFrame, month_a: str, month_b: str, kwh_cols: Sequence[str]
) -> dict[str, object]:
    """So sánh tháng B với tháng A theo điện, nhiệt độ và sản lượng."""
    df, quality = resolve_measurement_rows(df)
    days = reporting_timestamps(df["timestamp"]).dt.normalize()
    months = days.dt.strftime("%Y-%m")
    meters = list(dict.fromkeys(kwh_cols))
    readings = df.reindex(columns=[*meters, "production_t", "temp_c"]).apply(finite_readings)
    nonnegative = [*meters, "production_t"]
    readings[nonnegative] = readings[nonnegative].where(readings[nonnegative].ge(0))
    grouped = readings.groupby(months)
    pair = [month_a, month_b]
    totals = grouped[[*meters, "production_t"]].sum(min_count=1).reindex(pair)
    total_columns = total_meter_columns(df, meters)
    total_energy = _row_energy_total(readings[total_columns]).groupby(months).sum(min_count=1).reindex(pair)
    temperature = grouped["temp_c"].mean().reindex(pair)
    differences = totals.iloc[1] - totals.iloc[0]
    kwh_differences = differences.loc[meters]
    submeter_changes = kwh_differences.loc[submeter_columns(meters)]
    positive_kwh_changes = submeter_changes[submeter_changes.gt(0)]
    temperature_difference = temperature.iloc[1] - temperature.iloc[0]
    production_difference = differences["production_t"]
    row_counts = grouped.size().reindex(pair, fill_value=0)
    day_counts = days.groupby(months).nunique().reindex(pair, fill_value=0)
    meter_rows = grouped[meters].count().reindex(pair, fill_value=0)
    daily_energy = readings[meters].groupby(days).sum(min_count=1)
    by_month = daily_energy.groupby(daily_energy.index.strftime("%Y-%m"))
    meter_days = by_month.count().reindex(pair, fill_value=0)
    daily_means = by_month.mean().reindex(pair)
    daily_differences = daily_means.iloc[1] - daily_means.iloc[0]

    coverage = {
        label: {
            "calendar_days": pd.Period(month, freq="M").days_in_month,
            "recorded_days": int(day_counts.iloc[index]),
            "meter_days": meter_days.iloc[index].to_dict(),
            "meter_rows": meter_rows.iloc[index].to_dict(),
        }
        for index, (label, month) in enumerate(zip(("month_a", "month_b"), pair))
    }

    return {
        "month_a": month_a,
        "month_b": month_b,
        "rows_month_a": int(row_counts.iloc[0]),
        "rows_month_b": int(row_counts.iloc[1]),
        "coverage": coverage,
        "interval_quality": quality,
        "total_source": _total_source(total_columns),
        "total_kwh_difference": _optional_number(total_energy.iloc[1] - total_energy.iloc[0]),
        "kwh_differences": {
            str(column): float(value) if pd.notna(value) else None
            for column, value in kwh_differences.items()
        },
        "mean_daily_kwh_differences": {
            str(column): float(value) if pd.notna(value) else None
            for column, value in daily_differences.items()
        },
        "temperature_difference_c": (
            float(temperature_difference) if pd.notna(temperature_difference) else None
        ),
        "production_difference_t": float(production_difference) if pd.notna(production_difference) else None,
        "main_driver": str(positive_kwh_changes.idxmax()) if not positive_kwh_changes.empty else None,
        "comparison_note": (
            "Chênh lệch dựa trên điện quan sát trong hai kỳ. Bình quân ngày của mỗi hạng mục dùng "
            "các ngày có ít nhất một số đo hợp lệ. Để đánh giá nguyên nhân, cần đối chiếu độ phủ "
            "khoảng đo, sản lượng, thời tiết và điều kiện vận hành."
        ),
    }
