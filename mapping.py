"""Gợi ý ánh xạ cột và chuẩn hóa bảng dữ liệu."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import TypedDict

import jsonschema
import pandas as pd

import db
from llm_provider import GenerationConfig, create_client, generate_content, is_configured
from project_config import config_number
from tools import finite_readings, reporting_timestamps
from tools import normalize_label as _normalize_text

_SCHEMA_HEADERS = {
    "Ngay": "timestamp",
    "Loai_co_so": "facility_type",
    "Khung_gio": "tariff_period",
    "Trang_thai_van_hanh": "operating_status",
    "So_gio_van_hanh": "operating_hours",
    "San_luong_tan": "production_t",
    "Dien_tich_san_m2": "floor_area_m2",
    "So_nguoi_hoac_ty_le_lap_day_pct": "occupancy_value",
    "Don_vi_lap_day": "occupancy_unit",
    "Nhiet_do_ngoai_troi_C": "temp_c",
    "Do_am_ngoai_troi_pct": "outdoor_humidity_pct",
    "Dien_san_xuat_kWh": "kwh_production",
    "Dien_chiller_kWh": "kwh_chiller",
    "Dien_khi_nen_kWh": "kwh_compressed_air",
    "Dien_chieu_sang_kWh": "kwh_lighting",
    "Dien_phu_tro_khac_kWh": "kwh_other",
    "Tong_dien_tieu_thu_kWh": "kwh_total",
    "He_so_cong_suat_cos_phi": "power_factor",
    "Cong_suat_cuc_dai_kW": "peak_demand_kw",
    "Nhien_lieu_lo_hoi_kg": "boiler_fuel_kg",
    "Loai_nhien_lieu": "fuel_type",
    "San_luong_hoi_tan": "steam_t",
    "Tai_lanh_chiller_RTh": "cooling_load_rth",
    "SEC_hoac_EUI_kWh_don_vi": "sec_eui_kwh_per_unit",
    "EnB_chuan_kWh_don_vi": "baseline_kwh_per_unit",
    "Chi_phi_nang_luong_VND": "energy_cost_vnd",
    "He_so_phat_thai_dien_kgCO2_kWh": "grid_emission_factor_kgco2e_per_kwh",
    "Phat_thai_CO2_Scope1_tCO2e": "scope1_tco2e",
    "Phat_thai_CO2_Scope2_tCO2e": "scope2_tco2e",
    "Tong_phat_thai_CO2_tCO2e": "total_emissions_tco2e",
    "Ghi_chu_bat_thuong": "anomaly_note",
    "Nhiet_do_nuoc_lanh_cap_C": "chw_supply_temp_c",
    "Nhiet_do_nuoc_lanh_hoi_C": "chw_return_temp_c",
    "Luu_luong_nuoc_lanh_m3h": "chw_flow_m3h",
    "Ap_suat_khi_nen_bar": "compressed_air_pressure_bar",
    "Luu_luong_hoi_tph": "steam_flow_tph",
    "Ap_suat_hoi_bar": "steam_pressure_bar",
    "Tan_so_bien_tan_Hz": "vfd_freq_hz",
    "Dong_dien_pha_A_A": "current_phase_a_a",
    "Dong_dien_pha_B_A": "current_phase_b_a",
    "Dong_dien_pha_C_A": "current_phase_c_a",
    "Dien_ap_pha_A_V": "voltage_phase_a_v",
    "Dien_ap_pha_B_V": "voltage_phase_b_v",
    "Dien_ap_pha_C_V": "voltage_phase_c_v",
    "Cong_suat_phan_khang_kVAR": "reactive_power_kvar",
    "Cong_suat_phan_khang_pha_A_kVAR": "reactive_power_phase_a_kvar",
    "Cong_suat_phan_khang_pha_B_kVAR": "reactive_power_phase_b_kvar",
    "Cong_suat_phan_khang_pha_C_kVAR": "reactive_power_phase_c_kvar",
}
CANONICAL_COLUMNS = (*_SCHEMA_HEADERS.values(), "occupancy_people", "occupancy_pct", "tariff_peak_fraction")
_INACTIVE_OPERATING_STATUSES = {
    "nghi", "nghi tuan", "nghi le", "bao tri", "le tet", "dung may",
    "ngung hoat dong", "off", "idle", "holiday", "maintenance",
    "shutdown", "stopped", "stop", "inactive", "closed",
}
UNMAPPED = "unmapped"
_CATEGORIES = {
    "facility_type": ("Nha_may", "Toa_nha"),
    "tariff_period": ("Cao_diem", "Binh_thuong", "Thap_diem"),
    "operating_status": ("Hoat_dong", "Nghi_tuan", "Bao_tri", "Le_tet"),
    "occupancy_unit": ("Nguoi", "Pct"),
    "fuel_type": ("Dien_luoi", "Than_da", "Biomass", "DO", "FO", "LPG", "Khi_tu_nhien"),
}
_BOUNDED_FIELDS = {
    "operating_hours": 24,
    "outdoor_humidity_pct": 100,
    "occupancy_pct": 100,
    "power_factor": 1,
    "tariff_peak_fraction": 1,
}


_KWH_FACTORS = {"Wh": 0.001, "kWh": 1.0, "MWh": 1000.0, "GWh": 1_000_000.0}
_ENERGY_UNITS = {unit.lower() for unit in _KWH_FACTORS}


class UnitIssue(TypedDict):
    column: str
    canonical: str
    warning: str
    unit: str
    factor: float


def _unit_words(normalized_name: str) -> set[str]:
    """Nhận diện cách ghi như kWh, kW h và kW-hour."""
    normalized_name = re.sub(r"\b([kmg]?w)\s+(?:h|hours?)\b", r"\1h", normalized_name)
    return set(normalized_name.split())


_HEADER_LOOKUP = {
    _normalize_text(header): target for header, target in _SCHEMA_HEADERS.items()
}
_HEADER_LOOKUP.update({_normalize_text(column): column for column in CANONICAL_COLUMNS})
_HEADER_LOOKUP.update({
    "so nguoi": "occupancy_people",
    "so nguoi hien dien": "occupancy_people",
    "occupant count": "occupancy_people",
    "occupancy count": "occupancy_people",
    "ty le lap day pct": "occupancy_pct",
    "occupancy rate pct": "occupancy_pct",
    "relative humidity pct": "outdoor_humidity_pct",
    "chw supply temp": "chw_supply_temp_c",
    "chws temp": "chw_supply_temp_c",
    "chw leaving temp": "chw_supply_temp_c",
    "chilled water supply temp": "chw_supply_temp_c",
    "chw return temp": "chw_return_temp_c",
    "chwr temp": "chw_return_temp_c",
    "chw entering temp": "chw_return_temp_c",
    "chilled water return temp": "chw_return_temp_c",
    "chw flow": "chw_flow_m3h",
    "chilled water flow": "chw_flow_m3h",
    "compressed air pressure": "compressed_air_pressure_bar",
    "air header pressure": "compressed_air_pressure_bar",
    "steam flow": "steam_flow_tph",
    "boiler steam flow": "steam_flow_tph",
    "steam pressure": "steam_pressure_bar",
    "boiler steam pressure": "steam_pressure_bar",
    "vfd freq": "vfd_freq_hz",
    "vfd frequency": "vfd_freq_hz",
    "vsd frequency": "vfd_freq_hz",
    "inverter frequency": "vfd_freq_hz",
    "current phase a": "current_phase_a_a",
    "current phase b": "current_phase_b_a",
    "current phase c": "current_phase_c_a",
    "elec current phase a": "current_phase_a_a",
    "elec current phase b": "current_phase_b_a",
    "elec current phase c": "current_phase_c_a",
    "voltage phase a": "voltage_phase_a_v",
    "voltage phase b": "voltage_phase_b_v",
    "voltage phase c": "voltage_phase_c_v",
    "elec volt phase a": "voltage_phase_a_v",
    "elec volt phase b": "voltage_phase_b_v",
    "elec volt phase c": "voltage_phase_c_v",
    "reactive power": "reactive_power_kvar",
    "elec reactive power": "reactive_power_kvar",
    "reactive power phase a": "reactive_power_phase_a_kvar",
    "reactive power phase b": "reactive_power_phase_b_kvar",
    "reactive power phase c": "reactive_power_phase_c_kvar",
    "elec reactive power phase a": "reactive_power_phase_a_kvar",
    "elec reactive power phase b": "reactive_power_phase_b_kvar",
    "elec reactive power phase c": "reactive_power_phase_c_kvar",
})
_CATEGORY_LOOKUP = {
    column: {_normalize_text(value): value for value in values}
    for column, values in _CATEGORIES.items()
}
_CATEGORY_LOOKUP["tariff_period"].update({"peak": "Cao_diem", "normal": "Binh_thuong", "off peak": "Thap_diem"})
_CATEGORY_LOOKUP["fuel_type"].update({
    "coal": "Than_da", "do oil": "DO", "fo oil": "FO", "cng": "Khi_tu_nhien",
})
_CATEGORY_LOOKUP["occupancy_unit"].update({
    "people": "Nguoi", "persons": "Nguoi",
    "percent": "Pct", "phan tram": "Pct",
})


def _extract_phase(normalized: str) -> str | None:
    """Nhận diện pha A/B/C hoặc L1/L2/L3 trong tên cột điện."""
    match = re.search(r"\b(?:phase|pha)\s*([abc])\b|\bl([123])\b|\b[ivq]([abc])\b", normalized)
    if not match:
        return None
    if match.group(1):
        return match.group(1)
    if match.group(2):
        return {"1": "a", "2": "b", "3": "c"}[match.group(2)]
    return match.group(3)


def _industrial_keyword_target(normalized: str, words: set[str]) -> str | None:
    """Nhận diện biến vận hành công nghiệp và điện theo pha theo quy ước Project Haystack."""
    phase = _extract_phase(normalized)
    if words & {"kvar", "var", "mvar"} or "reactive" in words or "phan khang" in normalized:
        return f"reactive_power_phase_{phase}_kvar" if phase else "reactive_power_kvar"
    if phase and (words & {"current", "amp", "amps", "ampere", "ia", "ib", "ic"} or "dong dien" in normalized):
        return f"current_phase_{phase}_a"
    if phase and (words & {"volt", "volts", "voltage", "v", "va", "vb", "vc"} or "dien ap" in normalized):
        return f"voltage_phase_{phase}_v"
    if words & {"chw", "chws", "chwr"} or "chilled water" in normalized or "nuoc lanh" in normalized:
        if words & {"temp", "temperature", "chws", "chwr"} or "nhiet do" in normalized:
            if words & {"supply", "leaving", "cap", "out", "chws"}:
                return "chw_supply_temp_c"
            if words & {"return", "entering", "hoi", "in", "chwr"}:
                return "chw_return_temp_c"
        if words & {"flow", "m3h", "gpm", "lps"} or "luu luong" in normalized:
            return "chw_flow_m3h"
    if (
        "compressed air" in normalized
        or "khi nen" in normalized
        or bool(words & {"aircomp", "compressedair", "air"})
    ) and (words & {"pressure", "press", "bar", "psi", "kpa", "mpa"} or "ap suat" in normalized):
        return "compressed_air_pressure_bar"
    if words & {"steam", "hoi"}:
        if words & {"flow", "tph", "kgh"} or "luu luong" in normalized:
            return "steam_flow_tph"
        if words & {"pressure", "press", "bar", "psi", "kpa", "mpa"} or "ap suat" in normalized:
            return "steam_pressure_bar"
    if words & {"vfd", "vsd", "inverter", "hz"} or (
        words & {"freq", "frequency"} and (words & {"vfd", "vsd", "motor", "pump", "fan", "chiller", "hz"} or "bien tan" in normalized)
    ) or ("tan so" in normalized and "bien tan" in normalized):
        return "vfd_freq_hz"
    return None


def _keyword_mapping(columns: Sequence[object]) -> dict[str, str]:
    """Ánh xạ cột bằng từ khóa tiếng Việt và tiếng Anh."""
    mapping: dict[str, str] = {}
    for source in columns:
        name = str(source)
        normalized = _normalize_text(name)
        words = _unit_words(normalized)
        target = UNMAPPED

        if normalized in _HEADER_LOOKUP:
            mapping[name] = _HEADER_LOOKUP[normalized]
            continue
        if "%" in name and normalized in {"ty le lap day", "occupancy rate"}:
            mapping[name] = "occupancy_pct"
            continue
        if industrial_target := _industrial_keyword_target(normalized, words):
            mapping[name] = industrial_target
            continue
        if words & {"kw", "mw", "gw", "w"}:
            if "kw" in words and ("cuc dai" in normalized or "peak demand" in normalized):
                target = "peak_demand_kw"
            mapping[name] = target
            continue
        if words & {"date", "datetime", "timestamp", "time", "ngay"} or "thoi gian" in normalized:
            target = "timestamp"
        elif "do am" in normalized or "relative humidity" in normalized:
            target = "outdoor_humidity_pct"
        elif words & {"temp", "temperature", "ambient"} or "nhiet do" in normalized:
            target = "temp_c"
        else:
            is_energy = bool(words & (_ENERGY_UNITS | {"electric", "electricity", "dien", "power"}))
            if is_energy and words & {"total", "tong"}:
                target = "kwh_total"
            elif is_energy and ("phu tro" in normalized or words & {"auxiliary", "other"}):
                target = "kwh_other"
            elif is_energy and words & {"chiller", "chilling"}:
                target = "kwh_chiller"
            elif is_energy and (
                "aircomp" in words
                or "compressedair" in words
                or (
                    "air" in words
                    and bool(words & {"compressed", "compressor", "comp"})
                )
                or "khi nen" in normalized
            ):
                target = "kwh_compressed_air"
            elif is_energy and (
                words & {"light", "lighting", "illumination"}
                or "chieu sang" in normalized
            ):
                target = "kwh_lighting"
            elif is_energy and (
                words & {"prod", "production"}
                or "san xuat" in normalized
            ):
                target = "kwh_production"
            elif words & {"output", "tons", "ton", "production"} or "san luong" in normalized:
                target = "production_t"

        mapping[name] = target
    return mapping


def _column_names(source: pd.DataFrame | Sequence[object]) -> list[str]:
    columns = source.columns if isinstance(source, pd.DataFrame) else source
    return [str(column) for column in columns]


def save_mapping_template(
    customer_name: str,
    source: pd.DataFrame | Sequence[object],
    mapping: Mapping[str, str],
    unit_factors: Mapping[str, float] | None = None,
) -> int:
    """Lưu mapping template theo tên khách hàng/nhà máy vào SQLite."""
    columns = _column_names(source)
    allowed_targets = {*CANONICAL_COLUMNS, UNMAPPED}
    clean_mapping: dict[str, str] = {}
    for column in columns:
        target = str(mapping.get(column, UNMAPPED))
        if target not in allowed_targets:
            raise ValueError(f"Tên cột chuẩn không hợp lệ trong template: {target}")
        clean_mapping[column] = target
    clean_factors = {
        str(col): config_number(factor, f"unit_factor.{col}")
        for col, factor in (unit_factors or {}).items()
        if str(col) in clean_mapping
    }
    return db.save_mapping_template(customer_name, columns, clean_mapping, clean_factors)


def find_mapping_template(
    source: pd.DataFrame | Sequence[object],
    *,
    customer_name: str | None = None,
    min_similarity: float = 0.6,
) -> dict[str, object] | None:
    """Tìm template đã lưu có cấu trúc cột tương đồng nhất."""
    columns = _column_names(source)
    current_norm = {key for col in columns if (key := _normalize_text(col))}
    if not current_norm:
        return None
    templates = db.list_mapping_templates(customer_name=customer_name)
    if not templates:
        return None

    best_score: tuple[float, int] = (-1.0, -1)
    best_match: dict[str, object] | None = None
    allowed_targets = {*CANONICAL_COLUMNS, UNMAPPED}

    for template in templates:
        tmpl_norm = {str(item) for item in template["columns_signature"] if str(item)}
        union = current_norm | tmpl_norm
        if not union:
            continue
        overlap = len(current_norm & tmpl_norm)
        similarity = overlap / len(union)
        if similarity < min_similarity or overlap < min(2, len(current_norm)):
            continue
        score = (similarity, overlap)
        if score <= best_score:
            continue

        raw_mapping: dict[str, str] = template["mapping"]
        norm_mapping = {
            norm: target
            for src, target in raw_mapping.items()
            if (norm := _normalize_text(src)) and target in allowed_targets
        }
        projected_mapping: dict[str, str] = {}
        for col in columns:
            if col in raw_mapping and raw_mapping[col] in allowed_targets:
                projected_mapping[col] = raw_mapping[col]
            elif (norm := _normalize_text(col)) in norm_mapping:
                projected_mapping[col] = norm_mapping[norm]
        if not projected_mapping:
            continue

        raw_factors: dict[str, float] = template.get("unit_factors", {})
        norm_factors = {
            norm: float(factor)
            for src, factor in raw_factors.items()
            if (norm := _normalize_text(src))
        }
        projected_factors: dict[str, float] = {}
        for col in columns:
            if col in raw_factors:
                projected_factors[col] = float(raw_factors[col])
            elif (norm := _normalize_text(col)) in norm_factors:
                projected_factors[col] = norm_factors[norm]

        best_score = score
        best_match = {
            "template_id": template["template_id"],
            "customer_name": template["customer_name"],
            "similarity": similarity,
            "matched_columns": len(projected_mapping),
            "mapping": projected_mapping,
            "unit_factors": projected_factors,
            "updated_at": template["updated_at"],
        }
    return best_match


def load_mapping_template(
    customer_name: str,
    source: pd.DataFrame | Sequence[object] | None = None,
    *,
    min_similarity: float = 0.6,
) -> dict[str, object] | None:
    """Nạp template mapping đã lưu theo khách hàng/nhà máy."""
    if source is not None:
        return find_mapping_template(
            source, customer_name=customer_name, min_similarity=min_similarity
        )
    templates = db.list_mapping_templates(customer_name=customer_name)
    return templates[0] if templates else None


def _suggest_with_gemini(columns: Sequence[str], preferred_model: str | None) -> dict[str, str] | None:
    """Đề xuất ánh xạ từ Gemini cho danh sách cột được cung cấp."""
    if not is_configured():
        return None
    input_payload = {"column_names": list(columns)}
    prompt = (
        "Ánh xạ từng cột nguồn vào đúng một tên chuẩn tương ứng. "
        "Chỉ trả về một đối tượng JSON thuần, không markdown hay giải thích. "
        "Điện tổng theo kWh là kwh_total, tách khỏi công tơ phụ. Công suất cực đại theo kW "
        "là peak_demand_kw. Các cột W/kW/MW khác không phải kWh. Tuyệt đối không suy đoán "
        "đơn vị người hoặc phần trăm nếu nhãn cột gộp cả hai. "
        f"Giá trị chỉ được thuộc danh sách {list(CANONICAL_COLUMNS) + [UNMAPPED]}.\n"
        "DATA_JSON:\n"
        + json.dumps(input_payload, ensure_ascii=False, default=str)
    )
    schema = {
        "type": "object",
        "properties": {
            column: {"type": "string", "enum": [*CANONICAL_COLUMNS, UNMAPPED]}
            for column in columns
        },
        "required": list(columns),
        "additionalProperties": False,
    }
    try:
        response = generate_content(
            create_client(),
            preferred_model=preferred_model,
            contents=prompt,
            config=GenerationConfig(
                max_output_tokens=1200,
                response_mime_type="application/json",
                response_json_schema=schema,
            ),
        )
        response_text = response.text or ""
        suggested = json.loads(response_text)
        jsonschema.validate(instance=suggested, schema=schema)
        return {
            column: _HEADER_LOOKUP.get(_normalize_text(column), suggested[column])
            for column in columns
        }
    except (RuntimeError, ValueError, TypeError, jsonschema.ValidationError):
        return None


def suggest_mapping(
    df: pd.DataFrame,
    *,
    use_ai: bool = True,
    preferred_model: str | None = None,
    customer_name: str | None = None,
    use_templates: bool = True,
) -> dict[str, str]:
    """Ưu tiên áp dụng template đã lưu, sau đó dùng Gemini hoặc từ khóa."""
    columns = _column_names(df)
    template_mapping: dict[str, str] = {}
    if use_templates and (matched := find_mapping_template(columns, customer_name=customer_name)):
        template_mapping = dict(matched["mapping"])  # type: ignore[arg-type]

    remaining = [column for column in columns if column not in template_mapping]
    if not remaining:
        return {column: template_mapping[column] for column in columns}

    fallback = _keyword_mapping(remaining)
    resolved = (_suggest_with_gemini(remaining, preferred_model) if use_ai else None) or fallback
    return {
        column: template_mapping[column] if column in template_mapping else resolved[column]
        for column in columns
    }


def _active_operating_mask(df: pd.DataFrame, mapping: Mapping[str, str]) -> pd.Series:
    """Lọc các bản ghi thiết bị đang hoạt động, loại giờ bằng 0 và trạng thái nghỉ/bảo trì."""
    mask = pd.Series(True, index=df.index)
    for source, target in mapping.items():
        if source not in df.columns:
            continue
        if target == "operating_hours":
            hours = finite_readings(df[source])
            mask &= hours.isna() | hours.gt(0)
        elif target == "operating_status":
            status_norm = df[source].map(_normalize_text, na_action="ignore")
            is_inactive = status_norm.isin(_INACTIVE_OPERATING_STATUSES).fillna(False)
            mask &= ~is_inactive
    return mask


def detect_unit_issues(
    df: pd.DataFrame, mapping: Mapping[str, str]
) -> list[UnitIssue]:
    """Đề xuất đúng hệ số cho đơn vị ghi trong tên cột hoặc P50/P75 khi thiết bị đang hoạt động."""
    electrical_columns = [
        (source, target)
        for source, target in mapping.items()
        if target.startswith("kwh_") and source in df.columns
    ]
    operating_mask = _active_operating_mask(df, mapping)
    percentiles: dict[str, tuple[float, float]] = {}
    for source, _ in electrical_columns:
        values = finite_readings(df[source])
        active_values = values[operating_mask & values.gt(0)]
        if not active_values.empty:
            percentiles[source] = (
                float(active_values.quantile(0.50)),
                float(active_values.quantile(0.75)),
            )

    warnings: list[UnitIssue] = []
    for source, target in electrical_columns:
        words = _unit_words(_normalize_text(source))
        reasons: list[str] = []
        declared_unit = next((unit for unit in _KWH_FACTORS if unit != "kWh" and unit.lower() in words), None)
        if declared_unit:
            reasons.append(f"tên cột có đơn vị {declared_unit}")

        inferred_unit: str | None = None
        current_stats = percentiles.get(source)
        if current_stats is not None:
            p50, p75 = current_stats
            all_submeters = [
                (other_source, stats) for other_source, stats in percentiles.items()
                if mapping[other_source] != "kwh_total"
            ]
            other_submeters = [
                stats for other_source, stats in all_submeters if other_source != source
            ]
            if target != "kwh_total":
                if len(all_submeters) >= 3:
                    reference_stats = [stats for _, stats in all_submeters]
                elif other_submeters:
                    reference_stats = other_submeters
                else:
                    reference_stats = [
                        stats for other_source, stats in percentiles.items()
                        if other_source != source and mapping[other_source] == "kwh_total"
                    ]
                if reference_stats:
                    ref_p50 = float(pd.Series([stats[0] for stats in reference_stats]).median())
                    ref_p75 = float(pd.Series([stats[1] for stats in reference_stats]).median())
                    if p50 > 0 and p75 > 0 and ref_p50 / p50 >= 100 and ref_p75 / p75 >= 100:
                        inferred_unit = "MWh"
                        reasons.append("P50 và P75 khi thiết bị hoạt động thấp hơn các cột điện khác ít nhất 100 lần")
                    elif (
                        (len(all_submeters) >= 3 or (len(other_submeters) == 1 and mapping.get(source) != "kwh_total" and any(mapping[s] == "kwh_total" for s in percentiles)))
                        and ref_p50 > 0 and ref_p75 > 0 and p50 / ref_p50 >= 100 and p75 / ref_p75 >= 100
                    ):
                        inferred_unit = "Wh"
                        reasons.append("P50 và P75 khi thiết bị hoạt động cao hơn các cột điện khác ít nhất 100 lần")
            elif other_submeters:
                med_p50 = float(pd.Series([stats[0] for stats in other_submeters]).median())
                med_p75 = float(pd.Series([stats[1] for stats in other_submeters]).median())
                sum_p50 = float(sum(stats[0] for stats in other_submeters))
                sum_p75 = float(sum(stats[1] for stats in other_submeters))
                min_sub_p50 = min(stats[0] for stats in other_submeters)
                max_sub_p50 = max(stats[0] for stats in other_submeters)
                if p50 > 0 and p75 > 0 and med_p50 / p50 >= 100 and med_p75 / p75 >= 100:
                    inferred_unit = "MWh"
                    reasons.append("P50 và P75 khi thiết bị hoạt động thấp hơn các phụ tải ít nhất 100 lần")
                elif min_sub_p50 > 0 and max_sub_p50 / min_sub_p50 < 100 and sum_p50 > 0 and sum_p75 > 0 and p50 / sum_p50 >= 100 and p75 / sum_p75 >= 100:
                    inferred_unit = "Wh"
                    reasons.append("P50 và P75 khi thiết bị hoạt động cao hơn tổng các phụ tải ít nhất 100 lần")

        if reasons:
            resolved_unit = declared_unit or inferred_unit or "MWh"
            warnings.append(
                {
                    "column": str(source),
                    "canonical": target,
                    "unit": resolved_unit,
                    "factor": _KWH_FACTORS[resolved_unit],
                    "warning": ". ".join(reasons)
                    + ". Hãy kiểm tra đơn vị trước khi xác nhận.",
                }
            )
    return warnings


def validate_mapped_data(df: pd.DataFrame) -> list[str]:
    """Kiểm tra cột tối thiểu để phân tích lịch sử năng lượng."""
    errors: list[str] = []
    valid_dates = pd.Series(False, index=df.index)
    if "timestamp" not in df.columns:
        errors.append("Cần ánh xạ một cột sang timestamp.")
    else:
        valid_dates = reporting_timestamps(df["timestamp"]).notna()
        if not valid_dates.any():
            errors.append("Không tìm thấy giá trị thời gian hợp lệ trong timestamp.")

    kwh_columns = [column for column in df.columns if str(column).startswith("kwh_")]
    audit_columns = {"boiler_fuel_kg", "steam_t", "cooling_load_rth", "peak_demand_kw", "power_factor", "energy_cost_vnd"}
    measurements = [*kwh_columns, *audit_columns.intersection(df.columns)]
    if not measurements:
        errors.append("Cần ánh xạ ít nhất một cột điện kWh, nhiên liệu, hơi, tải lạnh, công suất, cos φ hoặc chi phí.")
    elif not any((valid_dates & finite_readings(df[column]).ge(0)).any() for column in measurements):
        errors.append("Cần ít nhất một số đo năng lượng hoặc vận hành hợp lệ đi kèm thời gian.")
    if df.empty:
        errors.insert(0, "File không có dòng dữ liệu sau khi áp dụng mapping.")
    return errors


def _normalize_category(text: pd.Series, column: str) -> tuple[pd.Series, int]:
    """Chuẩn hóa mục nhận diện được và giữ nhãn khác để đối chiếu."""
    value = text.replace("%", "Pct") if column == "occupancy_unit" else text
    known = value.map(_normalize_text, na_action="ignore").map(_CATEGORY_LOOKUP[column])
    return known.fillna(text).astype("string"), int((text.notna() & known.isna()).sum())


def _derive_occupancy(df: pd.DataFrame, issues: dict[str, int]) -> None:
    """Chỉ tạo biến số người hoặc phần trăm khi có đơn vị khai báo."""
    if not {"occupancy_value", "occupancy_unit"}.issubset(df.columns):
        return

    for column, unit in (("occupancy_people", "Nguoi"), ("occupancy_pct", "Pct")):
        has_unit = df["occupancy_unit"].eq(unit).fillna(False)
        if not has_unit.any():
            continue
        values = df["occupancy_value"].where(has_unit)
        if unit == "Pct":
            count = int(values.gt(100).sum())
            if count:
                issues[column] = issues.get(column, 0) + count
            values = values.where(values.le(100))
        df[column] = df[column].combine_first(values) if column in df else values


def apply_mapping(
    df: pd.DataFrame,
    mapping: Mapping[str, str],
    unit_factors: Mapping[str, float] | None,
    *,
    cdd_base_temp_c: float | None = None,
) -> pd.DataFrame:
    """Đổi tên, áp dụng hệ số đã xác nhận và tính CDD."""
    if df.columns.has_duplicates:
        raise ValueError("Tên cột nguồn phải duy nhất để áp dụng ánh xạ.")
    factors = unit_factors or {}
    renamed: dict[object, str] = {}
    selected_columns: list[object] = []
    seen_targets: set[str] = set()

    for source in df.columns:
        target = mapping.get(str(source), UNMAPPED)
        if target == UNMAPPED:
            continue
        if target not in CANONICAL_COLUMNS:
            raise ValueError(f"Tên cột chuẩn không hợp lệ: {target}")
        if target in seen_targets:
            raise ValueError(f"Nhiều cột nguồn cùng ánh xạ vào {target}.")
        renamed[source] = target
        selected_columns.append(source)
        seen_targets.add(target)

    result = df.loc[:, selected_columns].copy().rename(columns=renamed)
    issues: dict[str, int] = {}
    for source, target in renamed.items():
        raw = result[target]
        if target == "timestamp":
            result[target] = reporting_timestamps(raw)
            continue
        text = raw.astype("string").str.strip().replace("", pd.NA)
        if target == "anomaly_note":
            result[target] = text
            continue
        if target in _CATEGORIES:
            result[target], count = _normalize_category(text, target)
            if count:
                issues[target] = count
            continue
        if target.startswith("kwh_"):
            words = _unit_words(_normalize_text(source))
            if words & {"kw", "mw", "gw", "w"}:
                raise ValueError(f"Cột {source} chứa công suất. Hãy cung cấp điện năng theo từng khoảng đo (kWh hoặc MWh).")
            if len(words & _ENERGY_UNITS) > 1:
                raise ValueError(f"Cột {source} ghi nhiều đơn vị điện năng. Hãy xác định một đơn vị nguồn.")
            raw_factor = factors.get(str(source), factors.get(target, 1.0))
            try:
                factor = config_number(raw_factor, f"unit_factor.{source}")
            except ValueError as exc:
                raise ValueError(f"Hệ số quy đổi của cột {source} phải là số hữu hạn dương.") from exc
            if factor <= 0:
                raise ValueError(f"Hệ số quy đổi của cột {source} phải là số hữu hạn dương.")
            for unit, expected in _KWH_FACTORS.items():
                if unit != "kWh" and unit.lower() in words and factor != expected:
                    raise ValueError(f"Cần xác nhận đổi cột {source} từ {unit} sang kWh (×{expected:g}).")
            result[target] = finite_readings(finite_readings(raw) * factor)
            continue

        if target == "peak_demand_kw":
            units = _unit_words(_normalize_text(source))
            if units & {"wh", "kwh", "mwh", "gwh", "w", "mw", "gw"}:
                raise ValueError(f"Cột {source} phải biểu diễn công suất cực đại theo kW.")
        if target in {"outdoor_humidity_pct", "occupancy_pct"}:
            raw = text.str.removesuffix("%")
        values = finite_readings(raw)
        if target in _BOUNDED_FIELDS:
            values = values.where(values.between(0, _BOUNDED_FIELDS[target]))
        elif not (target == "temp_c" or target.endswith("_temp_c") or target.startswith("reactive_power")):
            values = values.where(values.ge(0))
        result[target] = values
        count = int((text.notna() & values.isna()).sum())
        if count:
            issues[target] = count

    _derive_occupancy(result, issues)

    ordered_columns = [column for column in CANONICAL_COLUMNS if column in result.columns]
    result = result.loc[:, ordered_columns]
    if "temp_c" in result.columns:
        base_temp = 24.0 if cdd_base_temp_c is None else config_number(
            cdd_base_temp_c, "cdd_base_temp_c"
        )
        temperature = result["temp_c"]
        result["cdd"] = (temperature - base_temp).clip(lower=0)
    if issues:
        result.attrs["mapping_issues"] = issues
    return result
