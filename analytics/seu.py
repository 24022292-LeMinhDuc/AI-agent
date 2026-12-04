"""Xếp hạng các phụ tải sử dụng năng lượng đáng kể."""

from __future__ import annotations

from collections.abc import Sequence

import duckdb
import numpy as np
import pandas as pd

from .utils import (
    _batches,
    _normalized_intervals,
    finite_readings,
    submeter_columns,
)


def _meter_totals(rows: pd.DataFrame, meters: list[str]) -> pd.Series:
    names = [f"m{i}" for i in range(len(meters))]
    sums = ", ".join(f"sum(CASE WHEN isfinite({m}::DOUBLE) AND {m}::DOUBLE >= 0 THEN {m}::DOUBLE END)" for m in names)
    query = f"SELECT {sums} FROM batch"
    if "timestamp" in rows:
        query += " WHERE ts IS NOT NULL"
    dtypes = (rows[m].dtype for m in meters)
    native = [isinstance(dtype, np.dtype) and dtype.kind in "biuf" and dtype.itemsize <= 8
              for dtype in dtypes]
    # Các cột số sẵn có được DuckDB quét trực tiếp. Chỉ ép kiểu theo lô khi cần.
    partial = np.zeros(len(meters))
    observed = np.zeros(len(meters), dtype=bool)
    with duckdb.connect(config={"threads": 2}) as conn:
        for part in ((rows,) if all(native) else _batches(rows)):
            data = {name: part[col] if numeric else finite_readings(part[col])
                    for name, col, numeric in zip(names, meters, native, strict=True)}
            if "timestamp" in part:
                data["ts"] = part["timestamp"]
            conn.register("batch", pd.DataFrame(data, copy=False))
            row, = conn.execute(query).fetchall()
            values = np.asarray(row, dtype=float)
            observed |= ~np.isnan(values)
            partial += np.nan_to_num(values, nan=0., posinf=np.inf)
            conn.unregister("batch")
    return pd.Series(np.where(observed, partial, np.nan), index=meters)


def seu_pareto(
    df: pd.DataFrame, kwh_cols: Sequence[str], threshold: float
) -> pd.DataFrame:
    """Tính Pareto tiêu thụ và đánh dấu các hạng mục SEU."""
    if not 0 <= threshold <= 1:
        raise ValueError("Ngưỡng SEU phải nằm trong khoảng từ 0 đến 1.")
    meters = submeter_columns(kwh_cols)
    totals = pd.Series(index=meters, dtype=float)
    if meters:
        df, _ = _normalized_intervals(df)
        totals = _meter_totals(df, meters)
    totals = totals.sort_values(ascending=False, kind="stable")
    grand_total = float(totals.sum())

    shares = totals / grand_total if grand_total > 0 else totals * 0.0

    result = pd.DataFrame({"kwh": totals, "share": shares})
    result["cum"] = result["share"].cumsum()
    cumulative_before = result["cum"].shift(1, fill_value=0.0)
    result["is_seu"] = totals.gt(0) & cumulative_before.lt(threshold)
    if not result.empty and grand_total > 0:
        result.iloc[0, result.columns.get_loc("is_seu")] = True
    result.index.name = "item"
    return result
