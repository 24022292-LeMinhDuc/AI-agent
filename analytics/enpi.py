"""Hồi quy và suất tiêu hao năng lượng."""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np
import pandas as pd

from .utils import (
    _factory_rows,
    finite_readings,
    reporting_timestamps,
    resolve_measurement_rows,
)


def enpi_regression(
    df: pd.DataFrame, total_col: str, drivers: Sequence[str]
) -> dict[str, object]:
    """Hồi quy EnPI và tính suất tiêu hao tổng thể, theo tháng."""
    required_columns = list(dict.fromkeys([total_col, *drivers, "production_t"]))
    if total_col not in df.columns:
        raise ValueError(f"Không tìm thấy cột điện {total_col}.")
    df, _ = resolve_measurement_rows(df)
    numeric_data = df.reindex(columns=required_columns).apply(finite_readings)
    timestamps = reporting_timestamps(df["timestamp"])
    valid_energy = timestamps.notna() & numeric_data[total_col].ge(0)
    matched_rows = valid_energy & numeric_data["production_t"].ge(0) & _factory_rows(df)
    matched = numeric_data.loc[matched_rows, [total_col, "production_t"]]
    production_total = matched["production_t"].sum()
    kwh_per_ton = (
        float(matched[total_col].sum() / production_total) if production_total > 0 else None
    )
    months = timestamps.loc[matched_rows].dt.strftime("%Y-%m").rename("month")
    monthly_totals = matched.groupby(months).sum()
    monthly_production = monthly_totals["production_t"]
    monthly_kwh_per_ton = monthly_totals[total_col].div(monthly_production.where(monthly_production.gt(0)))
    monthly_kwh_per_ton.name = "kwh_per_ton"

    driver_labels = list(drivers)
    regression_rows = valid_energy & numeric_data[driver_labels].ge(0).all(axis=1)
    regression_data = numeric_data.loc[regression_rows]
    coefficients, r2, note = _fit_enpi(regression_data, total_col, driver_labels)

    return {
        "coefficients": coefficients,
        "r2": r2,
        "kwh_per_ton": kwh_per_ton,
        "monthly_kwh_per_ton": monthly_kwh_per_ton,
        "regression_rows": int(regression_rows.sum()),
        "intensity_rows": int(matched_rows.sum()),
        "regression_note": note,
    }


def _fit_enpi(
    data: pd.DataFrame, total_col: str, drivers: list[str]
) -> tuple[dict[str, float], float | None, str | None]:
    """Ước lượng OLS, kiểm tra bậc tự do và tính độc lập của biến."""
    parameter_count = 1 + len(drivers)
    if len(data) <= parameter_count:
        return {}, None, f"Cần ít nhất {parameter_count + 1} dòng có đủ điện và biến hồi quy."

    y = data[total_col].to_numpy()
    driver_values = data[drivers].to_numpy()
    centers = driver_values.mean(axis=0)
    scales = driver_values.std(axis=0)
    if np.any(scales == 0):
        return {}, None, "Có biến hồi quy giữ nguyên trong toàn bộ dữ liệu hợp lệ."

    # Chuẩn hóa để kiểm tra hạng không phụ thuộc vào thang đo của các biến.
    design = np.column_stack((np.ones(len(y)), (driver_values - centers) / scales))
    fitted, _, rank, _ = np.linalg.lstsq(design, y, rcond=None)
    if rank != parameter_count:
        return {}, None, "Các biến hồi quy phụ thuộc tuyến tính."

    slopes = fitted[1:] / scales
    coefficients = {
        "intercept": float(fitted[0] - centers @ slopes),
        **dict(zip(drivers, map(float, slopes))),
    }
    total_sum = float(np.sum((y - y.mean()) ** 2))
    if total_sum == 0:
        return coefficients, None, "R² không xác định vì mức điện giữ nguyên."
    residual_sum = float(np.sum((y - design @ fitted) ** 2))
    return coefficients, 1.0 - residual_sum / total_sum, None
