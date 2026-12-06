"""Tiện ích xuất mẫu khảo sát Excel và nhập/chuẩn hóa danh mục thiết bị."""

from __future__ import annotations

import csv
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from io import BytesIO, TextIOWrapper
from pathlib import Path
from typing import Any

import openpyxl
from openpyxl.styles import Font, PatternFill
import pandas as pd
from pydantic import ValidationError

from analytics.utils import (
    _reading,
    reporting_timestamps,
    resolve_measurement_rows,
    total_kwh,
)
from schemas import EQUIPMENT_CATEGORIES, EquipmentAssetRecord

ASSET_EXPORT_COLUMNS: tuple[str, ...] = (
    "asset_code",
    "name",
    "category",
    "rated_power_kw",
    "rated_capacity",
    "capacity_unit",
    "has_vfd",
    "efficiency_rated",
    "operating_hours_yr",
    "install_year",
    "notes",
)
REQUIRED_ASSET_COLUMNS: tuple[str, ...] = (
    "asset_code",
    "name",
    "category",
    "rated_power_kw",
)
SAMPLE_ASSET_FILES: dict[str, str] = {
    "sample_a.csv": "sample_a_assets.csv",
    "sample_b.csv": "sample_b_assets.csv",
    "sample_c.csv": "sample_c_assets.csv",
    "sample_d_hourly.csv": "sample_d_assets.csv",
}
SAMPLE_ASSET_LABELS: dict[str, str] = {
    "sample_a_assets.csv": "Nhà máy sản xuất (sample_a_assets.csv)",
    "sample_b_assets.csv": "Tòa nhà thương mại (sample_b_assets.csv)",
    "sample_c_assets.csv": "Nhà máy kiểm tra chất lượng (sample_c_assets.csv)",
    "sample_d_assets.csv": "Nhà máy theo giờ (sample_d_assets.csv)",
}
CATEGORY_LABELS_VI: dict[str, str] = {
    "motor": "Động cơ / bơm / quạt công nghiệp",
    "chiller": "Hệ thống làm lạnh nước (Chiller)",
    "boiler": "Lò hơi / gia nhiệt",
    "compressor": "Máy nén khí",
    "hvac": "Điều hòa & thông gió (AHU / FCU / HVAC)",
    "lighting": "Hệ thống chiếu sáng",
    "other": "Thiết bị phụ trợ khác",
}

_TRUTHY_VFD = {"true", "1", "yes", "y", "có", "co", "x"}
_FALSY_VFD = {"false", "0", "no", "n", "không", "khong"}

_TEMPLATE_EXAMPLES: tuple[dict[str, Any], ...] = (
    {
        "asset_code": "CH-01",
        "name": "Chiller ly tâm số 1 (mẫu)",
        "category": "chiller",
        "rated_power_kw": 180.0,
        "rated_capacity": 350.0,
        "capacity_unit": "RT",
        "has_vfd": True,
        "efficiency_rated": 0.90,
        "operating_hours_yr": 4800.0,
        "install_year": 2021,
        "notes": "Ví dụ mẫu - sửa hoặc xóa trước khi nhập thực tế",
    },
    {
        "asset_code": "MTR-01",
        "name": "Bơm nước giải nhiệt số 1 (mẫu)",
        "category": "motor",
        "rated_power_kw": 22.0,
        "rated_capacity": 120.0,
        "capacity_unit": "m3/h",
        "has_vfd": False,
        "efficiency_rated": 0.88,
        "operating_hours_yr": 5200.0,
        "install_year": 2019,
        "notes": "Ví dụ mẫu - sửa hoặc xóa trước khi nhập thực tế",
    },
)


@dataclass(frozen=True)
class AssetImportError:
    """Lỗi xác thực ở một dòng trong tệp hoặc bảng danh mục thiết bị."""

    row_number: int
    asset_code: str | None
    message: str


@dataclass(frozen=True)
class AssetImportResult:
    """Kết quả chuẩn hóa danh mục thiết bị cùng danh sách lỗi theo dòng."""

    assets: list[EquipmentAssetRecord]
    errors: list[AssetImportError]
    total_rows: int


def suggest_sample_asset_filename(dataset_filename: str | None) -> str | None:
    """Gợi ý tệp danh mục thiết bị mẫu tương ứng với bộ dữ liệu đo đang mở."""
    if not dataset_filename:
        return None
    return SAMPLE_ASSET_FILES.get(Path(str(dataset_filename)).name)


def assets_to_dataframe(
    assets: Sequence[EquipmentAssetRecord | Mapping[str, Any]],
) -> pd.DataFrame:
    """Chuyển danh sách thiết bị sang DataFrame có schema cột chuẩn để hiển thị hoặc xuất."""
    rows: list[dict[str, Any]] = []
    for item in assets:
        data = item.model_dump() if isinstance(item, EquipmentAssetRecord) else dict(item)
        rows.append({col: data.get(col) for col in ASSET_EXPORT_COLUMNS})

    if not rows:
        return pd.DataFrame(
            {
                "asset_code": pd.Series(dtype="object"),
                "name": pd.Series(dtype="object"),
                "category": pd.Series(dtype="object"),
                "rated_power_kw": pd.Series(dtype="float64"),
                "rated_capacity": pd.Series(dtype="float64"),
                "capacity_unit": pd.Series(dtype="object"),
                "has_vfd": pd.Series(dtype="bool"),
                "efficiency_rated": pd.Series(dtype="float64"),
                "operating_hours_yr": pd.Series(dtype="float64"),
                "install_year": pd.Series(dtype="float64"),
                "notes": pd.Series(dtype="object"),
            }
        )

    frame = pd.DataFrame(rows, columns=list(ASSET_EXPORT_COLUMNS))
    frame["has_vfd"] = frame["has_vfd"].fillna(False).astype(bool)
    for col in ("rated_power_kw", "rated_capacity", "efficiency_rated", "operating_hours_yr", "install_year"):
        frame[col] = pd.to_numeric(frame[col], errors="coerce")
    return frame


def build_asset_survey_template_xlsx(
    assets: Sequence[EquipmentAssetRecord | Mapping[str, Any]] | None = None,
) -> bytes:
    """Tạo file Excel (.xlsx) mẫu khảo sát hiện trường kèm sheet hướng dẫn nhập liệu."""
    rows = list(_TEMPLATE_EXAMPLES) if assets is None else list(assets)
    assets_df = assets_to_dataframe(rows)

    guide_rows = [
        ("asset_code", "Bắt buộc", "Mã thiết bị duy nhất trong dự án (VD: CH-01, MTR-01)."),
        ("name", "Bắt buộc", "Tên mô tả thiết bị hiện trường."),
        ("category", "Bắt buộc", f"Giá trị hợp lệ: {', '.join(EQUIPMENT_CATEGORIES)}."),
        ("rated_power_kw", "Bắt buộc", "Công suất điện định mức (kW), số dương > 0."),
        ("rated_capacity", "Tùy chọn", "Công suất/năng lực đầu ra theo nameplate (>= 0)."),
        ("capacity_unit", "Tùy chọn", "Đơn vị của rated_capacity (VD: RT, m3/min, tấn hơi/h, m3/h, CMH, m2)."),
        ("has_vfd", "Tùy chọn", "Có gắn biến tần không: TRUE/FALSE, 1/0 hoặc Có/Không (mặc định FALSE)."),
        ("efficiency_rated", "Tùy chọn", "Hiệu suất định mức dạng thập phân trong (0, 1.0] (VD: 0.90 cho 90%)."),
        ("operating_hours_yr", "Tùy chọn", "Số giờ vận hành mỗi năm từ 0 đến 8784."),
        ("install_year", "Tùy chọn", "Năm lắp đặt dạng số nguyên từ 1900 đến 2100."),
        ("notes", "Tùy chọn", "Ghi chú khảo sát thực tế (tình trạng non tải, van tiết lưu, bảo trì...)."),
    ]
    guide_df = pd.DataFrame(guide_rows, columns=["Cột dữ liệu", "Mức độ", "Đơn vị & quy tắc hợp lệ"])
    category_df = pd.DataFrame(
        [(code, CATEGORY_LABELS_VI[code]) for code in EQUIPMENT_CATEGORIES],
        columns=["Mã category", "Ý nghĩa"],
    )

    output = BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        assets_df.to_excel(writer, sheet_name="Thiet_bi", index=False)
        guide_df.to_excel(writer, sheet_name="Huong_dan", index=False, startrow=0)
        category_df.to_excel(
            writer,
            sheet_name="Huong_dan",
            index=False,
            startrow=len(guide_df) + 3,
        )

        workbook = writer.book
        _style_sheet(workbook["Thiet_bi"], min_width=16)
        _style_sheet(workbook["Huong_dan"], min_width=20)
    return output.getvalue()


def _style_sheet(worksheet: openpyxl.worksheet.worksheet.Worksheet, *, min_width: int) -> None:
    header_font = Font(bold=True, color="102C2D")
    header_fill = PatternFill(start_color="E6F4EF", end_color="E6F4EF", fill_type="solid")
    for cell in worksheet[1]:
        cell.font = header_font
        cell.fill = header_fill
    for column_cells in worksheet.columns:
        max_len = max(
            (len(str(cell.value)) for cell in column_cells if cell.value is not None),
            default=min_width,
        )
        col_letter = openpyxl.utils.get_column_letter(column_cells[0].column)
        worksheet.column_dimensions[col_letter].width = min(max(max_len + 3, min_width), 56)


def _is_missing(value: Any) -> bool:
    if value is None:
        return True
    try:
        missing = pd.isna(value)
    except TypeError:
        return False
    if isinstance(missing, bool):
        return missing
    return False


def _clean_text(value: Any) -> str | None:
    if _is_missing(value):
        return None
    text = str(value).strip()
    return text or None


def _parse_float(value: Any, field_name: str, *, required: bool) -> float | None:
    if _is_missing(value):
        if required:
            raise ValueError(f"{field_name} không được để trống.")
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field_name} phải là số thực, không dùng kiểu boolean.")
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            if required:
                raise ValueError(f"{field_name} không được để trống.")
            return None
        if "," in text and "." not in text:
            text = text.replace(",", ".")
        try:
            number = float(text)
        except ValueError as exc:
            raise ValueError(f"{field_name} không phải số hợp lệ: '{value}'.") from exc
    else:
        raise ValueError(f"{field_name} không phải số hợp lệ.")
    if not math.isfinite(number):
        raise ValueError(f"{field_name} phải là số hữu hạn.")
    return number


def _parse_int(value: Any, field_name: str) -> int | None:
    if _is_missing(value):
        return None
    if isinstance(value, bool):
        raise ValueError(f"{field_name} phải là số nguyên.")
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError(f"{field_name} phải là số nguyên.")
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = float(text)
        except ValueError as exc:
            raise ValueError(f"{field_name} không phải số nguyên hợp lệ: '{value}'.") from exc
        if not math.isfinite(number) or not number.is_integer():
            raise ValueError(f"{field_name} phải là số nguyên.")
        return int(number)
    raise ValueError(f"{field_name} phải là số nguyên.")


def _parse_bool(value: Any, field_name: str) -> bool:
    if _is_missing(value):
        return False
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if math.isfinite(float(value)) and float(value) in (0.0, 1.0):
            return bool(int(value))
        raise ValueError(f"{field_name} chỉ nhận 0/1 hoặc TRUE/FALSE.")
    text = str(value).strip().lower()
    if not text:
        return False
    if text in _TRUTHY_VFD:
        return True
    if text in _FALSY_VFD:
        return False
    raise ValueError(f"{field_name} không hợp lệ: '{value}' (dùng TRUE/FALSE, 1/0 hoặc Có/Không).")


def _format_validation_error(exc: ValidationError) -> str:
    messages: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(part) for part in err.get("loc", ()))
        msg = err.get("msg", "Giá trị không hợp lệ")
        messages.append(f"{loc}: {msg}" if loc else msg)
    return "; ".join(messages)


def parse_asset_survey_dataframe(
    df: pd.DataFrame, *, row_offset: int = 2
) -> AssetImportResult:
    """Chuẩn hóa và kiểm tra từng dòng của DataFrame danh mục thiết bị."""
    normalized_columns = {str(col).strip(): col for col in df.columns}
    missing_cols = [col for col in REQUIRED_ASSET_COLUMNS if col not in normalized_columns]
    if missing_cols:
        return AssetImportResult(
            assets=[],
            errors=[
                AssetImportError(
                    row_number=1,
                    asset_code=None,
                    message=f"Thiếu cột bắt buộc: {', '.join(missing_cols)}.",
                )
            ],
            total_rows=0,
        )

    assets: list[EquipmentAssetRecord] = []
    errors: list[AssetImportError] = []
    seen_codes: set[str] = set()
    non_empty_rows = 0

    for idx, (_, row) in enumerate(df.iterrows()):
        row_values = {
            col: row[normalized_columns[col]]
            for col in ASSET_EXPORT_COLUMNS
            if col in normalized_columns
        }
        if all(_clean_text(val) is None and (not isinstance(val, bool)) for val in row_values.values()):
            continue

        non_empty_rows += 1
        row_number = idx + row_offset
        asset_code_raw = _clean_text(row_values.get("asset_code"))
        try:
            payload: dict[str, Any] = {
                "asset_code": asset_code_raw or "",
                "name": _clean_text(row_values.get("name")) or "",
                "category": (_clean_text(row_values.get("category")) or "").lower(),
                "rated_power_kw": _parse_float(
                    row_values.get("rated_power_kw"), "rated_power_kw", required=True
                ),
                "rated_capacity": _parse_float(
                    row_values.get("rated_capacity"), "rated_capacity", required=False
                ),
                "capacity_unit": _clean_text(row_values.get("capacity_unit")),
                "has_vfd": _parse_bool(row_values.get("has_vfd"), "has_vfd"),
                "efficiency_rated": _parse_float(
                    row_values.get("efficiency_rated"), "efficiency_rated", required=False
                ),
                "operating_hours_yr": _parse_float(
                    row_values.get("operating_hours_yr"), "operating_hours_yr", required=False
                ),
                "install_year": _parse_int(row_values.get("install_year"), "install_year"),
                "notes": _clean_text(row_values.get("notes")),
            }
            record = EquipmentAssetRecord.model_validate(payload)
            if record.asset_code in seen_codes:
                raise ValueError(f"Trùng mã thiết bị '{record.asset_code}' trong danh sách.")
            seen_codes.add(record.asset_code)
            assets.append(record)
        except ValidationError as exc:
            errors.append(
                AssetImportError(
                    row_number=row_number,
                    asset_code=asset_code_raw,
                    message=_format_validation_error(exc),
                )
            )
        except ValueError as exc:
            errors.append(
                AssetImportError(
                    row_number=row_number,
                    asset_code=asset_code_raw,
                    message=str(exc),
                )
            )

    return AssetImportResult(assets=assets, errors=errors, total_rows=non_empty_rows)


def _read_survey_bytes(
    filename: str, content: bytes, *, sheet_name: str | int | None = None
) -> pd.DataFrame:
    suffix = Path(filename).suffix.lower()
    if suffix == ".csv":
        encoding = "utf-16" if content.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        sample = TextIOWrapper(BytesIO(content), encoding=encoding)
        with sample:
            header = next((line for line in sample if line.strip()), "")
        try:
            delimiter = csv.Sniffer().sniff(header, delimiters=",;\t").delimiter
        except csv.Error:
            delimiter = ","
        return pd.read_csv(
            BytesIO(content),
            encoding=encoding,
            sep=delimiter,
            decimal="," if delimiter == ";" else ".",
        )
    if suffix == ".xlsx":
        with pd.ExcelFile(BytesIO(content), engine="openpyxl") as workbook:
            target_sheet: str | int = 0
            if sheet_name is not None:
                target_sheet = sheet_name
            elif "Thiet_bi" in workbook.sheet_names:
                target_sheet = "Thiet_bi"
            return pd.read_excel(workbook, sheet_name=target_sheet)
    raise ValueError("Chỉ hỗ trợ tệp CSV hoặc XLSX.")


def parse_asset_survey_bytes(
    filename: str, content: bytes, *, sheet_name: str | int | None = None
) -> AssetImportResult:
    """Đọc tệp CSV/XLSX tải lên và trả về danh sách thiết bị hợp lệ cùng lỗi từng dòng."""
    frame = _read_survey_bytes(filename, content, sheet_name=sheet_name)
    return parse_asset_survey_dataframe(frame, row_offset=2)


UNDERLOADED_THRESHOLD_PCT = 40.0
OVERLOADED_RISK_THRESHOLD_PCT = 95.0
_CATEGORY_SUBMETERS: dict[str, str] = {
    "chiller": "kwh_chiller",
    "compressor": "kwh_compressed_air",
    "lighting": "kwh_lighting",
}


def _normalize_asset_dict(item: EquipmentAssetRecord | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(item, EquipmentAssetRecord):
        return item.model_dump()
    if isinstance(item, Mapping):
        return dict(item)
    raise TypeError("Mỗi bản ghi thiết bị phải là EquipmentAssetRecord hoặc Mapping.")


def _infer_interval_hours(rows: pd.DataFrame) -> float | None:
    if "timestamp" not in rows.columns:
        return None
    times = reporting_timestamps(rows["timestamp"]).dropna().sort_values()
    if len(times) < 2:
        return None
    diffs = times.diff().dropna()
    positive = diffs[diffs > pd.Timedelta(0)]
    if positive.empty:
        return None
    step_hours = float(positive.median().total_seconds() / 3600.0)
    if 0 < step_hours <= 744.0:
        return step_hours
    return None


def _extract_power_series(
    rows: pd.DataFrame, *, category: str | None, asset_code: str | None
) -> tuple[pd.Series, str, str]:
    if asset_code is None and category in _CATEGORY_SUBMETERS:
        submeter = _CATEGORY_SUBMETERS[category]
        if submeter in rows.columns:
            step_hours = _infer_interval_hours(rows)
            if step_hours is not None:
                energy = _reading(rows, submeter).dropna()
                if not energy.empty:
                    return energy / step_hours, f"{submeter}_per_hour", "category_submeter"

    if "peak_demand_kw" in rows.columns:
        demand = _reading(rows, "peak_demand_kw").dropna()
        if not demand.empty:
            return demand, "peak_demand_kw", "facility_total"

    step_hours = _infer_interval_hours(rows)
    kwh_cols = [str(col) for col in rows.columns if str(col).startswith("kwh_")]
    if step_hours is not None and kwh_cols:
        total_energy = total_kwh(rows, kwh_cols, require_complete=False).dropna()
        total_energy = total_energy.where(total_energy.ge(0)).dropna()
        if not total_energy.empty:
            return total_energy / step_hours, "kwh_total_per_hour", "facility_total"

    raise ValueError(
        "Không tìm thấy cột công suất thực đo (peak_demand_kw) hoặc điện năng theo bước thời gian hợp lệ."
    )


def analyze_equipment_utilization(
    measured_df: pd.DataFrame,
    equipment_assets: Sequence[EquipmentAssetRecord | Mapping[str, Any]],
    *,
    category: str | None = None,
    asset_code: str | None = None,
) -> dict[str, Any]:
    """Đối chiếu công suất thiết kế (Nameplate) với dữ liệu đo thực tế (không sửa measured_df)."""
    if not isinstance(measured_df, pd.DataFrame):
        raise ValueError("measured_df phải là pandas DataFrame hợp lệ.")

    normalized_category = category.strip().lower() if isinstance(category, str) and category.strip() else None
    normalized_code = asset_code.strip() if isinstance(asset_code, str) and asset_code.strip() else None

    all_assets = [_normalize_asset_dict(item) for item in equipment_assets]
    if not all_assets:
        return {
            "status": "no_assets_registered",
            "message": "Dự án hiện tại chưa có thiết bị nào trong Danh mục Thiết bị Hiện trường (equipment_assets).",
            "guidance": (
                "Mở trang Thiết bị để nạp bộ thiết bị mẫu, tải lên tệp Excel/CSV khảo sát "
                "hoặc nhập trực tiếp và lưu danh mục trước khi phân tích."
            ),
            "filters": {"category": normalized_category, "asset_code": normalized_code},
            "asset_count": 0,
            "total_installed_kw": 0.0,
        }

    matched_assets = [
        item
        for item in all_assets
        if (normalized_category is None or str(item.get("category", "")).lower() == normalized_category)
        and (normalized_code is None or str(item.get("asset_code", "")).strip() == normalized_code)
    ]
    if not matched_assets:
        return {
            "status": "no_matching_assets",
            "message": "Không có thiết bị nào khớp với bộ lọc đã chọn trong danh mục dự án.",
            "guidance": "Kiểm tra lại category hoặc asset_code trong trang Thiết bị.",
            "filters": {"category": normalized_category, "asset_code": normalized_code},
            "asset_count": 0,
            "total_installed_kw": 0.0,
        }

    rows, _ = resolve_measurement_rows(measured_df)
    power_series, power_source, measurement_scope = _extract_power_series(
        rows, category=normalized_category, asset_code=normalized_code
    )

    total_installed_kw = sum(float(item["rated_power_kw"]) for item in matched_assets)
    if total_installed_kw <= 0:
        raise ValueError("Tổng công suất lắp đặt phải lớn hơn 0.")

    measured_avg_kw = float(power_series.mean())
    measured_peak_kw = float(power_series.max())
    measured_p95_kw = float(power_series.quantile(0.95))

    overall_load_factor_pct = (measured_avg_kw / total_installed_kw) * 100.0
    peak_demand_ratio_pct = (measured_peak_kw / total_installed_kw) * 100.0
    underloaded = overall_load_factor_pct < UNDERLOADED_THRESHOLD_PCT
    overloaded_risk = peak_demand_ratio_pct > OVERLOADED_RISK_THRESHOLD_PCT

    by_category_map: dict[str, dict[str, Any]] = {}
    vfd_equipped_count = 0
    vfd_equipped_kw = 0.0
    motors_without_vfd: list[dict[str, Any]] = []

    for item in matched_assets:
        cat = str(item["category"])
        rated_kw = float(item["rated_power_kw"])
        has_vfd = bool(item.get("has_vfd"))
        bucket = by_category_map.setdefault(
            cat,
            {"category": cat, "count": 0, "installed_kw": 0.0, "vfd_count": 0, "vfd_kw": 0.0},
        )
        bucket["count"] += 1
        bucket["installed_kw"] += rated_kw
        if has_vfd:
            bucket["vfd_count"] += 1
            bucket["vfd_kw"] += rated_kw
            vfd_equipped_count += 1
            vfd_equipped_kw += rated_kw
        elif cat == "motor":
            motors_without_vfd.append(
                {
                    "asset_code": str(item["asset_code"]),
                    "name": str(item["name"]),
                    "rated_power_kw": rated_kw,
                    "operating_hours_yr": item.get("operating_hours_yr"),
                    "notes": item.get("notes"),
                }
            )

    by_category = sorted(
        (
            {
                **bucket,
                "share_pct": (bucket["installed_kw"] / total_installed_kw) * 100.0,
            }
            for bucket in by_category_map.values()
        ),
        key=lambda row: (-row["installed_kw"], row["category"]),
    )

    motors_without_vfd_count = len(motors_without_vfd)
    motors_without_vfd_kw = sum(float(item["rated_power_kw"]) for item in motors_without_vfd)

    warnings: list[str] = []
    if measurement_scope == "facility_total" and (normalized_category or normalized_code):
        warnings.append(
            "Không có công tơ nhánh riêng cho bộ lọc này; đang đối chiếu với công suất tổng toàn cơ sở."
        )
    if underloaded:
        warnings.append(
            f"Hệ số tải tổng thể ({overall_load_factor_pct:.2f}%) thấp hơn ngưỡng {UNDERLOADED_THRESHOLD_PCT:.0f}% (dấu hiệu non tải)."
        )
    if overloaded_risk:
        warnings.append(
            f"Đỉnh phụ tải ({peak_demand_ratio_pct:.2f}%) vượt ngưỡng {OVERLOADED_RISK_THRESHOLD_PCT:.0f}% tổng công suất lắp đặt."
        )

    return {
        "status": "ok",
        "measurement_scope": measurement_scope,
        "power_source": power_source,
        "observations_count": int(len(power_series)),
        "filters": {"category": normalized_category, "asset_code": normalized_code},
        "asset_count": len(matched_assets),
        "total_installed_kw": total_installed_kw,
        "by_category": by_category,
        "measured_avg_kw": measured_avg_kw,
        "measured_peak_kw": measured_peak_kw,
        "measured_p95_kw": measured_p95_kw,
        "overall_load_factor_pct": overall_load_factor_pct,
        "peak_demand_ratio_pct": peak_demand_ratio_pct,
        "flags": {
            "underloaded": underloaded,
            "overloaded_risk": overloaded_risk,
        },
        "thresholds": {
            "underloaded_pct": UNDERLOADED_THRESHOLD_PCT,
            "overloaded_risk_pct": OVERLOADED_RISK_THRESHOLD_PCT,
        },
        "vfd_equipped_count": vfd_equipped_count,
        "vfd_equipped_kw": vfd_equipped_kw,
        "motors_without_vfd_count": motors_without_vfd_count,
        "motors_without_vfd_kw": motors_without_vfd_kw,
        "motors_without_vfd": motors_without_vfd,
        "warnings": warnings,
    }
