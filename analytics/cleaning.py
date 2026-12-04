"""Làm sạch chuỗi số đo năng lượng."""

from __future__ import annotations

from collections.abc import Sequence
from numbers import Integral

import numpy as np
import pandas as pd

from .utils import (
    TOTAL_METER,
    finite_readings,
    normalize_label,
    reporting_timestamps,
    resolve_measurement_rows,
)


_RUNNING = {"hoat dong", "dang chay", "chay", "running", "on", "active", "in operation"}
_STOPPED = {"nghi", "nghi tuan", "bao tri", "le tet", "tat", "dung", "off", "idle",
            "rest", "stopped", "shutdown", "maintenance"}
_STARTING = {"khoi dong", "startup", "start up", "starting"}


def _operating_state(rows: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
    """Trạng thái rõ ràng được ưu tiên, dùng số giờ khi thiếu nhãn."""
    state = np.full(len(rows), -1, dtype=np.int8)
    starting = np.zeros(len(rows), dtype=bool)
    if "operating_hours" in rows:
        hours = finite_readings(rows["operating_hours"])
        state[hours.eq(0)] = 0
        state[hours.gt(0)] = 1
    if "operating_status" in rows:
        labels = rows["operating_status"].astype("category").map(normalize_label, na_action="ignore")
        starting = labels.isin(_STARTING).to_numpy(copy=True)
        state[labels.isin(_RUNNING) | starting] = 1
        state[labels.isin(_STOPPED)] = 0
    return state, starting


def _hampel(values: np.ndarray, segments: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Cửa sổ tâm 31 số đo, MAD tính quanh chính trung vị của từng cửa sổ."""
    radius = 15
    width = 2 * radius + 1
    outliers = np.zeros(len(values), dtype=np.int8)
    supported = np.zeros(len(values), dtype=bool)
    if len(values) < 4:
        return outliers, supported
    windows = np.lib.stride_tricks.sliding_window_view
    samples = windows(np.pad(values, radius, constant_values=np.nan), width)
    groups = windows(np.pad(segments, radius, mode="edge"), width)
    for start in range(0, len(values), 8192):
        chunk = slice(start, start + 8192)
        local = np.where(groups[chunk] == segments[chunk, None], samples[chunk], np.nan)
        valid = np.isfinite(values[chunk]) & (np.isfinite(local).sum(axis=1) >= 4)
        supported[chunk] = valid
        if valid.any():
            neighbors = local[valid]
            center = np.nanmedian(neighbors, axis=1)
            mad = np.nanmedian(np.abs(neighbors - center[:, None]), axis=1)
            delta = values[chunk][valid] - center
            threshold = np.maximum(3 * 1.4826 * mad, np.spacing(center))
            outliers[start + np.flatnonzero(valid)] = np.where(np.abs(delta) > threshold, np.sign(delta), 0)
    return outliers, supported


def _interval_markers(ids: pd.Series, positions: pd.Index) -> tuple:
    values = ids.loc[positions]
    if pd.api.types.is_datetime64_any_dtype(values):
        return tuple(stamp.isoformat() for stamp in values)
    return tuple(values)


def clean(
    df: pd.DataFrame, kwh_cols: Sequence[str], max_interp_gap: int = 3,
) -> tuple[pd.DataFrame, dict[str, dict[str, int]]]:
    """Lọc Hampel theo chế độ vận hành. Chỉ nội suy trọn khoảng ngắn có đủ hai đầu."""
    if isinstance(max_interp_gap, bool) or not isinstance(max_interp_gap, Integral) or max_interp_gap < 0:
        raise ValueError("max_interp_gap phải là số nguyên không âm.")
    intervals_df, _ = resolve_measurement_rows(df)
    clean_df = intervals_df.copy(deep=True)
    report: dict[str, dict[str, int]] = {}
    order = pd.RangeIndex(len(clean_df))
    segments = None
    interval_ids = pd.Series(order)
    if "timestamp" in clean_df.columns:
        dates = reporting_timestamps(clean_df["timestamp"]).reset_index(drop=True)
        interval_ids = dates
        ordered_dates = dates.dropna().sort_values(kind="stable")
        order = ordered_dates.index
        intervals = ordered_dates.diff()
        cadence = intervals[intervals > pd.Timedelta(0)].mode()
        if len(cadence) == 1:
            segments = intervals.ne(cadence.iloc[0]).cumsum()
        else:
            segments = pd.Series(range(len(order)), index=order)

    block = segments.to_numpy() if segments is not None else np.zeros(len(order), dtype=int)
    state, starting = _operating_state(clean_df.iloc[order])
    # Chỉ bảo vệ đỉnh dương lúc khởi động, vẫn kiểm tra các số đo khác trong ca.
    starting[1:] |= (state[1:] == 1) & (state[:-1] == 0) & (block[1:] == block[:-1])
    filled = dict(clean_df.attrs.get("interpolated_intervals", {}))
    high_idle = dict(clean_df.attrs.get("high_idle_load_intervals", {}))
    cooling = None
    if "cooling_load_rth" in clean_df and "kwh_chiller" in kwh_cols:
        load = finite_readings(clean_df["cooling_load_rth"]).iloc[order]
        cooling = load.where(load.gt(0)).to_numpy()
    for column in kwh_cols:
        raw = clean_df[column]
        values = finite_readings(raw).reset_index(drop=True)
        invalid = (raw.notna().to_numpy() & values.isna()) | values.lt(0)
        ordered = values.mask(invalid).iloc[order].to_numpy()
        normal_efficiency = None
        if column == "kwh_chiller" and cooling is not None:
            # So sánh kWh/RTh giữa các mốc có tải lạnh, kể cả ngoài ca nhà máy.
            abnormal_ratio, paired = _hampel(ordered / cooling, block)
            normal_efficiency = paired & (abnormal_ratio == 0)
        for mode in np.unique(state):
            positions = np.flatnonzero(state == mode)
            readings = ordered[positions]
            direction, supported = _hampel(readings, block[positions])
            if mode == 0:
                # Khi ít mẫu nghỉ, chỉ dùng bằng chứng tải cao từ các mốc lân cận.
                if not supported.all():
                    mixed_flags, _ = _hampel(ordered, block)
                    direction[~supported] = np.maximum(0, mixed_flags[positions[~supported]])
                idle_positions = order[positions[direction > 0]]
                if len(idle_positions):
                    markers = _interval_markers(interval_ids, idle_positions)
                    high_idle[column] = tuple(dict.fromkeys((*high_idle.get(column, ()), *markers)))
            if mode == 1:
                direction[starting[positions] & (direction > 0)] = 0
            if normal_efficiency is not None:
                direction[normal_efficiency[positions]] = 0
            invalid.iloc[order[positions[direction != 0]]] = True

        values = values.mask(invalid)
        interpolated_count = 0
        if column != TOTAL_METER and max_interp_gap:
            ordered_values = values.iloc[order]
            missing_before = ordered_values.isna()
            runs = ordered_values.notna().cumsum()
            short_gaps = missing_before & missing_before.groupby(runs).transform("sum").le(max_interp_gap)
            if segments is not None:
                anchors = segments.where(~missing_before)
                short_gaps &= anchors.ffill().eq(anchors.bfill())
            interpolated = ordered_values.interpolate(limit_area="inside").where(short_gaps)
            values.iloc[order] = ordered_values.fillna(interpolated).to_numpy()
            interpolated_count = int(interpolated.notna().sum())
            if interpolated_count:
                newly_filled = _interval_markers(interval_ids, interpolated.dropna().index)
                filled[column] = tuple(dict.fromkeys((*filled.get(column, ()), *newly_filled)))
        clean_df[column] = values.to_numpy()
        report[column] = {
            "removed": int(invalid.sum()),
            "interpolated": interpolated_count,
            "missing": int(values.isna().sum()),
        }

    clean_df.attrs["interpolated_intervals"] = filled
    if high_idle:
        clean_df.attrs["high_idle_load_intervals"] = high_idle
    return clean_df, report
