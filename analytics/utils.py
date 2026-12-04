"""Tiện ích số học, chuẩn hóa và chọn ranh giới đo."""

from __future__ import annotations

import ast
import re
import unicodedata
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from math import isfinite
from operator import add, mul, sub, truediv
from tempfile import TemporaryDirectory

import duckdb
import numpy as np
import pandas as pd


REPORTING_TIMEZONE = "Asia/Ho_Chi_Minh"


def _batches(rows: pd.DataFrame) -> Iterator[pd.DataFrame]:
    """Chia số đo thành lô, kể cả một lô rỗng để giữ đúng schema."""
    size = 32_768
    for start in range(0, max(1, len(rows)), size):
        yield rows.iloc[start:start + size]


@contextmanager
def _query_batches(frames: Iterable[pd.DataFrame]) -> Iterator[duckdb.DuckDBPyConnection]:
    """Nạp từng lô vào bảng tạm riêng cho phép DuckDB ghi tràn ra đĩa."""
    with TemporaryDirectory() as temp:
        config = {"memory_limit": "192MB", "threads": 2, "temp_directory": temp,
                  "preserve_insertion_order": False}
        with duckdb.connect(config=config) as conn:
            for index, frame in enumerate(frames):
                conn.register("batch", frame)
                command = "CREATE TEMP TABLE readings AS" if index == 0 else "INSERT INTO readings"
                conn.execute(f"{command} SELECT * FROM batch")
                conn.unregister("batch")
            yield conn


def _normalized_intervals(df: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, int]]:
    """Đọc mốc giờ một lần, đối chiếu các bản ghi trùng trên toàn bộ tệp."""
    if "timestamp" in df:
        if not pd.api.types.is_datetime64_any_dtype(df["timestamp"]):
            dates = pd.concat(reporting_timestamps(part["timestamp"]) for part in _batches(df))
            df = df.assign(timestamp=dates)
        elif isinstance(df["timestamp"].dtype, pd.DatetimeTZDtype):
            df = df.assign(timestamp=reporting_timestamps(df["timestamp"]))
    return resolve_measurement_rows(df)


def math_eval(expression: str) -> int | float:
    """Tính biểu thức số học hữu hạn từ các hằng số và bốn phép toán cơ bản."""
    operations = {ast.Add: add, ast.Sub: sub, ast.Mult: mul, ast.Div: truediv}

    def calculate(node: ast.expr) -> int | float:
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            value = node.value
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            value = calculate(node.operand)
            if isinstance(node.op, ast.USub):
                value = -value
        elif isinstance(node, ast.BinOp) and type(node.op) in operations:
            value = operations[type(node.op)](calculate(node.left), calculate(node.right))
        else:
            raise ValueError("Chỉ hỗ trợ số và các phép cộng, trừ, nhân, chia.")
        if not isfinite(value):
            raise ValueError("Kết quả phép tính phải hữu hạn.")
        return value

    if len(expression) > 256:
        raise ValueError("Biểu thức quá dài.")
    try:
        root = ast.parse(expression.strip(), mode="eval")
    except SyntaxError as exc:
        raise ValueError("Sai cú pháp biểu thức số học.") from exc
    return calculate(root.body)


TOTAL_METER = "kwh_total"
KW_PER_REFRIGERATION_TON = 3.51685284
GJ_PER_KWH = 0.0036
GJ_PER_TOE = 41.868
FUEL_TYPES = ("biomass", "coal", "do_oil", "fo_oil", "lpg", "cng")
_FUEL_NAMES = {
    **{name.replace("_", " "): name for name in FUEL_TYPES},
    "than da": "coal", "do": "do_oil", "fo": "fo_oil", "khi tu nhien": "cng",
}
_AUDIT_METRICS = {
    "energy_cost_vnd": ("energy_cost_vnd", "sum"),
    "peak_demand_kw": ("peak_demand_kw", "max"),
    "power_factor_mean": ("power_factor", "mean"),
    "scope1_tco2e": ("scope1_tco2e", "sum"),
    "scope2_tco2e": ("scope2_tco2e", "sum"),
    "total_emissions_tco2e": ("total_emissions_tco2e", "sum"),
    "steam_t": ("steam_t", "sum"),
    "operating_hours": ("operating_hours", "sum"),
}
_CONTEXT_COLUMNS = {"facility_type", "tariff_period", "operating_status", "fuel_type", "occupancy_unit"}
_MEASUREMENT_COLUMNS = {
    "tariff_peak_fraction",
    "production_t", "temp_c", "cdd", "floor_area_m2", "occupancy_value", "occupancy_people",
    "occupancy_pct", "outdoor_humidity_pct", "boiler_fuel_kg", "cooling_load_rth",
    "chw_supply_temp_c", "chw_return_temp_c", "chw_flow_m3h",
    "compressed_air_pressure_bar", "steam_flow_tph", "steam_pressure_bar", "vfd_freq_hz",
    "current_phase_a_a", "current_phase_b_a", "current_phase_c_a",
    "voltage_phase_a_v", "voltage_phase_b_v", "voltage_phase_c_v",
    "reactive_power_kvar", "reactive_power_phase_a_kvar",
    "reactive_power_phase_b_kvar", "reactive_power_phase_c_kvar",
    "sec_eui_kwh_per_unit", "baseline_kwh_per_unit", "grid_emission_factor_kgco2e_per_kwh",
    *(source for source, _ in _AUDIT_METRICS.values()),
}


def reporting_timestamps(values: pd.Series) -> pd.Series:
    """Đọc ngày ISO hoặc ngày/tháng/năm theo lịch địa phương Việt Nam."""
    if isinstance(values.dtype, pd.DatetimeTZDtype):
        return values.dt.tz_convert(REPORTING_TIMEZONE).dt.tz_localize(None)
    if pd.api.types.is_datetime64_any_dtype(values):
        return values

    dates = values.astype("string").str.strip()
    dates = dates.str.replace(
        r"^(\d{1,2})/(\d{1,2})/(\d{4})(?=$|[ T])",
        lambda match: f"{match[3]}-{match[2]:0>2}-{match[1]:0>2}",
        regex=True,
    )
    parsed = pd.to_datetime(dates, format="ISO8601", errors="coerce", utc=True)
    with_offset = dates.str.contains(
        r"[Tt ]\d.+(?:[Zz]|[+-]\d{2}(?::?\d{2})?)$", regex=True, na=False
    )
    return parsed.dt.tz_localize(None).mask(
        with_offset, parsed.dt.tz_convert(REPORTING_TIMEZONE).dt.tz_localize(None)
    )


def finite_readings(values: pd.Series) -> pd.Series:
    """Chuẩn hóa số hữu hạn, chuyển số không đọc được thành ô thiếu."""
    numeric = pd.to_numeric(values, errors="coerce").astype(float)
    return numeric.where(np.isfinite(numeric))


def normalize_label(value: object) -> str:
    text = str(value).lower().replace("đ", "d")
    decomposed = unicodedata.normalize("NFD", text)
    without_marks = "".join(char for char in decomposed if unicodedata.category(char) != "Mn")
    return re.sub(r"[^a-z0-9]+", " ", without_marks).strip()


def resolve_measurement_rows(df: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, int]]:
    """Giữ một bản sao giống nhau và loại các dòng xung đột cùng mốc đo."""
    quality = dict.fromkeys(
        ("duplicate_rows_removed", "conflicting_timestamp_rows", "conflicting_timestamps"), 0
    )
    quality.update(df.attrs.get("measurement_interval_quality", {}))
    if "timestamp" not in df.columns:
        return df, quality

    timestamps = reporting_timestamps(df["timestamp"]).reset_index(drop=True)
    repeated = timestamps.notna() & timestamps.duplicated(keep=False)
    if not repeated.any():
        return df, quality

    positions = timestamps.index[repeated]
    measurement_cols = [
        column for column in df.columns
        if str(column).startswith("kwh_") or column in _MEASUREMENT_COLUMNS
    ]
    repeated_rows = df.iloc[positions]
    measurements = repeated_rows.loc[:, measurement_cols].apply(finite_readings)
    measurements = measurements.set_axis(positions)
    for column in _CONTEXT_COLUMNS.intersection(df.columns):
        measurements[column] = repeated_rows[column].astype("string").str.strip().to_numpy()
    measurements["timestamp"] = timestamps.loc[positions]
    redundant = measurements.duplicated()
    distinct_timestamps = measurements.loc[~redundant, "timestamp"]
    conflicted_dates = distinct_timestamps.loc[distinct_timestamps.duplicated()].unique()
    conflicted = measurements["timestamp"].isin(conflicted_dates)

    keep = np.ones(len(df), dtype=bool)
    keep[positions] = ~(redundant | conflicted).to_numpy()
    resolved = df.iloc[keep]
    quality["duplicate_rows_removed"] += int((redundant & ~conflicted).sum())
    quality["conflicting_timestamp_rows"] += int(conflicted.sum())
    quality["conflicting_timestamps"] += len(conflicted_dates)
    resolved.attrs["measurement_interval_quality"] = quality.copy()
    return resolved, quality


def _energy_readings(df: pd.DataFrame, kwh_cols: Sequence[str]) -> pd.DataFrame:
    """Lấy số đo năng lượng hữu hạn, có thời gian hợp lệ nếu đã ánh xạ."""
    energy = df.loc[:, list(dict.fromkeys(kwh_cols))].apply(finite_readings)
    energy = energy.where(energy.ge(0))
    if "timestamp" in df.columns:
        energy = energy.where(reporting_timestamps(df["timestamp"]).notna(), axis=0)
    return energy


def submeter_columns(kwh_cols: Sequence[str]) -> list[str]:
    """Chọn cột phụ tải cho biểu đồ thành phần và Pareto."""
    return [column for column in dict.fromkeys(kwh_cols) if column != TOTAL_METER]


def total_meter_columns(df: pd.DataFrame, kwh_cols: Sequence[str]) -> list[str]:
    """Chọn cùng một ranh giới điện tổng cho toàn bộ dữ liệu."""
    if TOTAL_METER in kwh_cols and TOTAL_METER in df:
        intervals, _ = resolve_measurement_rows(df)
        return _resolved_total_columns(intervals, kwh_cols)
    return submeter_columns(kwh_cols)


def _resolved_total_columns(rows: pd.DataFrame, meters: Sequence[str]) -> list[str]:
    if TOTAL_METER in meters and TOTAL_METER in rows:
        for part in _batches(rows):
            if _energy_readings(part, [TOTAL_METER])[TOTAL_METER].notna().any():
                return [TOTAL_METER]
    return submeter_columns(meters)


def _query_row(conn: duckdb.DuckDBPyConnection, query: str, params: Sequence = ()) -> dict:
    result = conn.execute(query, params)
    return dict(zip((field[0] for field in result.description), result.fetchone(), strict=True))


def _total_source(kwh_cols: Sequence[str]) -> str | None:
    """Xác định phạm vi số điện tổng."""
    if TOTAL_METER in kwh_cols:
        return "metered_total"
    return "submeter_sum" if len(kwh_cols) else None


def _row_energy_total(energy: pd.DataFrame, *, require_complete: bool = False) -> pd.Series:
    """Ưu tiên công tơ tổng cho toàn kỳ, kể cả khi thiếu số đo ở vài dòng."""
    if TOTAL_METER in energy.columns:
        return energy[TOTAL_METER]
    min_count = max(1, len(energy.columns)) if require_complete else 1
    return energy.sum(axis=1, min_count=min_count).rename(TOTAL_METER)


def _optional_number(value: float) -> float | None:
    return float(value) if pd.notna(value) and isfinite(value) else None


def _factory_rows(df: pd.DataFrame) -> pd.Series:
    """Dùng suất tiêu hao theo tấn cho phạm vi có sản xuất."""
    if "facility_type" not in df:
        return pd.Series(True, index=df.index)
    return df["facility_type"].eq("Nha_may").fillna(False)


def total_kwh(
    df: pd.DataFrame, kwh_cols: Sequence[str], *, require_complete: bool = False
) -> pd.Series:
    """Lấy số đo tổng hoặc cộng các phụ tải trên từng dòng."""
    columns = total_meter_columns(df, kwh_cols)
    return _row_energy_total(_energy_readings(df, columns), require_complete=require_complete)


def _audit_readings(df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame, pd.Series, str | None, dict]:
    rows, quality = resolve_measurement_rows(df)
    if "timestamp" in rows:
        dates = reporting_timestamps(rows["timestamp"])
        quality["invalid_timestamp_rows"] = int(dates.isna().sum())
        rows = rows.assign(timestamp=dates).dropna(subset=["timestamp"])
    rows = rows.reset_index(drop=True)
    meters = [column for column in rows if str(column).startswith("kwh_")]
    energy = _energy_readings(rows, meters)
    boundary = total_meter_columns(rows, meters)
    total = (_row_energy_total(energy[boundary], require_complete=True) if boundary
             else pd.Series(float("nan"), index=rows.index))
    return rows, energy, total, _total_source(boundary), quality


def _reading(df: pd.DataFrame, column: str) -> pd.Series:
    values = finite_readings(df[column]) if column in df else pd.Series(float("nan"), index=df.index)
    return values.where(values.ge(0))


def _availability(available: bool, reason: str) -> dict:
    return {"available": bool(available), "reason": None if available else reason}


def _audit_warnings(quality: Mapping) -> list[str]:
    warnings = []
    if quality["conflicting_timestamp_rows"]:
        warnings.append(f"Đã loại {quality['conflicting_timestamp_rows']} dòng xung đột tại cùng mốc đo. "
                        "Cần mốc riêng cho các khoảng đo thuộc khung giá khác nhau.")
    if quality.get("invalid_timestamp_rows"):
        warnings.append(f"Đã loại {quality['invalid_timestamp_rows']} dòng thiếu thời gian hợp lệ.")
    return warnings
