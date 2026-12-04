"""Kiểm tra gợi ý, cảnh báo đơn vị và áp dụng ánh xạ cột."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pandas as pd
import pytest

import mapping as mapping_module
from mapping import (
    CANONICAL_COLUMNS,
    apply_mapping,
    detect_unit_issues,
    find_mapping_template,
    load_mapping_template,
    save_mapping_template,
    suggest_mapping,
    validate_mapped_data,
)

DATA_DIR = Path(__file__).resolve().parents[1] / "data"
EXPECTED_MAPPINGS = {
    "sample_a": {
        "Ngày": "timestamp",
        "Sản lượng (tấn)": "production_t",
        "Nhiệt độ ngoài trời": "temp_c",
        "Điện sản xuất (kWh)": "kwh_production",
        "Điện chiller (kWh)": "kwh_chiller",
        "Điện khí nén (kWh)": "kwh_compressed_air",
        "Điện chiếu sáng (kWh)": "kwh_lighting",
    },
    "sample_b": {
        "date": "timestamp",
        "output_tons": "production_t",
        "ambient_C": "temp_c",
        "Prod_kWh": "kwh_production",
        "Chiller_kWh": "kwh_chiller",
        "AirComp_kWh": "kwh_compressed_air",
        "Light_kWh": "kwh_lighting",
    },
    "sample_c": {
        "date": "timestamp",
        "output_tons": "production_t",
        "ambient_C": "temp_c",
        "Prod_kWh": "kwh_production",
        "Chiller_kWh": "kwh_chiller",
        "AirComp_kWh": "kwh_compressed_air",
        "Light_kWh": "kwh_lighting",
        "Ghi chú": "unmapped",
    },
}


def _legacy_headers(name: str) -> pd.DataFrame:
    """Giữ ca hồi quy cho các biến thể tên cột của CSV phiên bản trước."""
    return pd.DataFrame({column: ["giá trị nguồn"] for column in EXPECTED_MAPPINGS[name]})


@pytest.mark.parametrize("sample_name", ["sample_a", "sample_b", "sample_c"])
def test_suggest_mapping_uses_mocked_gemini_with_only_column_names(
    sample_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Chỉ gửi tên cột khi gọi Gemini."""
    df = _legacy_headers(sample_name)
    expected = EXPECTED_MAPPINGS[sample_name]
    requests: list[dict[str, Any]] = []

    class FakeModels:
        def generate_content(self, **kwargs: Any) -> SimpleNamespace:
            requests.append(kwargs)
            return SimpleNamespace(text=json.dumps(expected, ensure_ascii=False))

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setenv("GEMINI_MODEL", "test-model")
    monkeypatch.setattr(mapping_module, "create_client", lambda: SimpleNamespace(models=FakeModels()))

    result = suggest_mapping(df)
    assert result == expected
    assert len(requests) == 1
    request = requests[0]
    assert request["model"] == "test-model"
    sent_data = json.loads(request["contents"].split("DATA_JSON:\n", maxsplit=1)[1])
    assert sent_data == {"column_names": df.columns.tolist()}
    assert request["config"].response_mime_type == "application/json"

    assert suggest_mapping(df, use_ai=False) == expected
    assert len(requests) == 1


@pytest.mark.parametrize("sample_name", ["sample_a", "sample_b", "sample_c"])
def test_keyword_fallback_maps_sample_files_without_api_key(
    sample_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kiểm tra fallback từ khóa khi không có API key."""
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    assert suggest_mapping(_legacy_headers(sample_name)) == EXPECTED_MAPPINGS[sample_name]


def test_keyword_fallback_is_used_when_gemini_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Kiểm tra lỗi gọi Gemini chuyển sang ánh xạ từ khóa."""
    class FailingModels:
        def generate_content(self, **kwargs: Any) -> None:
            raise RuntimeError("mock Gemini failure")

    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(mapping_module, "create_client", lambda: SimpleNamespace(models=FailingModels()))

    assert suggest_mapping(_legacy_headers("sample_b")) == EXPECTED_MAPPINGS["sample_b"]


def test_warns_about_legacy_chiller_unit_scale() -> None:
    """Kiểm tra cột chiller MWh được phát hiện qua độ lớn số đo."""
    df = pd.DataFrame({"Chiller_kWh": [1.8], "Prod_kWh": [560], "Light_kWh": [420]})
    warnings = detect_unit_issues(df, suggest_mapping(df, use_ai=False))

    assert any(
        warning["column"] == "Chiller_kWh" and "đơn vị" in warning["warning"]
        for warning in warnings
    )


@pytest.mark.parametrize(("unit", "factor"), [("Wh", 0.001), ("MWh", 1000), ("GWh", 1_000_000)])
def test_declared_energy_unit_requires_correct_conversion(unit, factor):
    column = f"Chiller electricity {unit}"
    raw = pd.DataFrame({"Ngay": ["2026-01-01"], column: [1500]})
    mapping = suggest_mapping(raw, use_ai=False)
    assert mapping[column] == "kwh_chiller"
    issue, = detect_unit_issues(raw, mapping)
    assert (issue["unit"], issue["factor"]) == (unit, factor)
    with pytest.raises(ValueError, match=unit):
        apply_mapping(raw, mapping, {})
    assert apply_mapping(raw, mapping, {column: factor}).loc[0, "kwh_chiller"] == 1500 * factor


def test_apply_mapping_renames_scales_drops_noise_and_adds_cdd() -> None:
    """Kiểm tra chuẩn hóa tên cột, hệ số đã xác nhận và cột CDD."""
    df = pd.DataFrame({
        "date": ["2025-01-01"], "output_tons": [20], "ambient_C": [27.5],
        "Chiller_kWh": [2.1], "Prod_kWh": [700], "AirComp_kWh": [150],
        "Light_kWh": [90], "Ghi chú": ["Dữ liệu nhập"],
    })
    source_chiller = df["Chiller_kWh"].iloc[0]

    result = apply_mapping(
        df,
        EXPECTED_MAPPINGS["sample_c"],
        {"Chiller_kWh": 1000.0},
    )

    assert result.columns.tolist() == [
        "timestamp", "production_t", "temp_c", "kwh_production", "kwh_chiller",
        "kwh_compressed_air", "kwh_lighting", "cdd",
    ]
    assert "Ghi chú" not in result.columns
    assert result["kwh_chiller"].iloc[0] == source_chiller * 1000
    assert result["cdd"].iloc[0] == max(df["ambient_C"].iloc[0] - 24, 0)


def test_validate_mapped_data_reports_missing_analysis_inputs() -> None:
    """Thiếu ngày hoặc cột điện được báo trước khi xác nhận dataset."""
    no_timestamp = pd.DataFrame({"kwh_lighting": [100.0]})
    no_energy = pd.DataFrame({"timestamp": ["2025-01-01"], "production_t": [1.0]})

    assert "Cần ánh xạ một cột sang timestamp." in validate_mapped_data(no_timestamp)
    assert any("ít nhất một cột điện" in error for error in validate_mapped_data(no_energy))
    empty_errors = validate_mapped_data(pd.DataFrame())
    assert empty_errors[0] == "File không có dòng dữ liệu sau khi áp dụng mapping."
    assert any("timestamp" in error for error in empty_errors)


def test_apply_mapping_normalizes_local_calendar_and_finite_readings() -> None:
    raw = pd.DataFrame(
        {
            "date": ["2025-01-31T20:00:00Z", "02/02/2025 09:30", 45700, pd.Timestamp("2025-02-04")],
            "Chiller (kW h)": ["30", "Inf", "60", "40"],
        }
    )
    mapped = apply_mapping(raw, suggest_mapping(raw, use_ai=False), {})

    assert mapped.loc[0, "timestamp"] == pd.Timestamp("2025-02-01 03:00")
    assert mapped.loc[1, "timestamp"] == pd.Timestamp("2025-02-02 09:30")
    assert pd.isna(mapped.loc[2, "timestamp"])
    assert mapped.loc[3, "timestamp"] == pd.Timestamp("2025-02-04")
    assert mapped.loc[0, "kwh_chiller"] == 30.0
    assert pd.isna(mapped.loc[1, "kwh_chiller"])
    assert validate_mapped_data(mapped) == []
    assert validate_mapped_data(mapped.iloc[[1, 2]])


def test_mapping_distinguishes_energy_and_power_units() -> None:
    power = pd.DataFrame({"Chiller (kW)": [2]})
    assert suggest_mapping(power, use_ai=False) == {"Chiller (kW)": "unmapped"}
    with pytest.raises(ValueError, match="công suất"):
        apply_mapping(power, {"Chiller (kW)": "kwh_chiller"}, {})

    energy = pd.DataFrame({"Chiller (MWh)": [2]})
    mapping = suggest_mapping(energy, use_ai=False)
    with pytest.raises(ValueError, match="MWh"):
        apply_mapping(energy, mapping, {})
    with pytest.raises(ValueError, match="hữu hạn"):
        apply_mapping(energy, mapping, {"Chiller (MWh)": float("inf")})
    assert apply_mapping(energy, mapping, {"Chiller (MWh)": 1000}).loc[0, "kwh_chiller"] == 2000


@pytest.mark.parametrize("sample", ["sample_a", "sample_b", "sample_c"])
def test_enriched_sample_preserves_every_source_column(sample: str) -> None:
    """Các CSV mới ánh xạ đủ cột và giữ riêng tổng kWh với phụ tải."""
    raw = pd.read_csv(DATA_DIR / f"{sample}.csv", encoding="utf-8-sig")
    mapping = suggest_mapping(raw, use_ai=False)
    assert set(mapping.values()).issubset(CANONICAL_COLUMNS)
    assert len(mapping) == len(set(mapping.values())) == 31
    mapped = apply_mapping(raw, mapping, {})
    assert all(target in mapped.columns for target in mapping.values())
    assert mapping["Tong_dien_tieu_thu_kWh"] == "kwh_total"
    assert mapping["Cong_suat_cuc_dai_kW"] == "peak_demand_kw"
    assert validate_mapped_data(mapped) == []


def test_extended_mapping_keeps_context_and_validates_optional_values() -> None:
    raw = pd.DataFrame({
        "Ngay": ["2025-01-01", "2025-01-02", "2025-01-03"],
        "Loai_co_so": ["Nhà máy", "Toa_nha", "Bối cảnh chưa phân loại"],
        "Khung_gio": ["Cao điểm", "Bình thường", "Thap_diem"],
        "Trang_thai_van_hanh": ["Hoạt động", "Bảo trì", "Lễ tết"],
        "So_gio_van_hanh": [12, 24, 27],
        "So_nguoi_hoac_ty_le_lap_day_pct": [234, 84, 115],
        "Don_vi_lap_day": ["người", "%", "Pct"],
        "Nhiet_do_ngoai_troi_C": [-4, 28, 19],
        "Do_am_ngoai_troi_pct": ["72%", 100, -1],
        "He_so_cong_suat_cos_phi": [0.91, 1, 1.1],
        "Tong_dien_tieu_thu_kWh": [700, 860, 910],
        "Cong_suat_cuc_dai_kW": [88, 97, 110],
        "Loai_nhien_lieu": ["Khí tự nhiên", "Dien_luoi", "LPG"],
        "Phat_thai_CO2_Scope1_tCO2e": [0.22, 0, 0.15],
        "Ghi_chu_bat_thuong": ["Bảo trì tuần", None, "Tăng đột biến"],
    })
    result = apply_mapping(raw, suggest_mapping(raw, use_ai=False), {})

    assert result["facility_type"].tolist() == ["Nha_may", "Toa_nha", "Bối cảnh chưa phân loại"]
    assert result["tariff_period"].tolist() == ["Cao_diem", "Binh_thuong", "Thap_diem"]
    assert result["operating_status"].tolist() == ["Hoat_dong", "Bao_tri", "Le_tet"]
    assert result["fuel_type"].tolist() == ["Khi_tu_nhien", "Dien_luoi", "LPG"]
    assert result.loc[0, "occupancy_people"] == 234
    assert result.loc[1, "occupancy_pct"] == 84
    assert pd.isna(result.loc[2, "occupancy_pct"])
    assert result.loc[2, "occupancy_value"] == 115
    assert result.loc[0, "temp_c"] == -4
    assert result.loc[0, "outdoor_humidity_pct"] == 72
    assert result.loc[1, "scope1_tco2e"] == 0
    assert result.loc[2, "peak_demand_kw"] == 110
    assert result.loc[2, "anomaly_note"] == "Tăng đột biến"
    assert result.attrs["mapping_issues"] == {
        "facility_type": 1, "operating_hours": 1, "outdoor_humidity_pct": 1,
        "occupancy_pct": 1, "power_factor": 1,
    }


def test_does_not_infer_people_or_percent_from_facility_type() -> None:
    raw = pd.DataFrame({
        "Loai_co_so": ["Nha_may", "Toa_nha"],
        "So_nguoi_hoac_ty_le_lap_day_pct": [42, 88],
    })
    mapped = apply_mapping(raw, suggest_mapping(raw, use_ai=False), {})
    assert mapped["occupancy_value"].tolist() == [42, 88]
    assert "occupancy_pct" not in mapped.columns
    assert "occupancy_people" not in mapped.columns


def test_measured_total_alone_passes_validation_and_peak_require_kw() -> None:
    raw = pd.DataFrame({"Ngày": ["2025-12-01"], "Tổng điện (kWh)": [650], "Peak demand (kW)": [42]})
    mapping = suggest_mapping(raw, use_ai=False)
    assert mapping == {
        "Ngày": "timestamp", "Tổng điện (kWh)": "kwh_total", "Peak demand (kW)": "peak_demand_kw",
    }
    assert validate_mapped_data(apply_mapping(raw, mapping, {})) == []
    with pytest.raises(ValueError, match="công suất cực đại theo kW"):
        apply_mapping(raw, {"Tổng điện (kWh)": "peak_demand_kw"}, {})


@pytest.mark.parametrize("bad_factor", [True, None, "abc"])
def test_apply_mapping_rejects_non_numeric_and_boolean_unit_factors(bad_factor: Any) -> None:
    """Hệ số quy đổi đơn vị phải là số hữu hạn dương, từ chối bool hoặc None."""
    raw = pd.DataFrame({"Ngày": ["2025-12-01"], "Chiller (kWh)": [100]})
    mapping = {"Ngày": "timestamp", "Chiller (kWh)": "kwh_chiller"}
    with pytest.raises(ValueError, match="hữu hạn dương"):
        apply_mapping(raw, mapping, {"Chiller (kWh)": bad_factor})


def test_haystack_industrial_columns_map_and_apply_cleanly() -> None:
    """Nhận diện các biến vận hành công nghiệp theo Project Haystack và chuẩn hóa giá trị."""
    raw = pd.DataFrame({
        "Ngay": ["2026-03-01", "2026-03-02"],
        "Tong_dien_tieu_thu_kWh": [1200.0, 1300.0],
        "CHW Leaving Temp (C)": [-2.5, 6.8],
        "Nhiệt độ nước lạnh hồi (°C)": [12.1, 12.5],
        "CHW Flow (m3/h)": [85.0, 90.0],
        "Compressed Air Pressure (bar)": [6.8, 7.1],
        "Steam Flow (tph)": [4.2, 4.5],
        "Steam Pressure (bar)": [8.5, 8.7],
        "VFD Freq (Hz)": [42.5, 48.0],
        "Elec Current Phase A (A)": [110.0, 115.0],
        "Dong_dien_pha_B_A": [108.0, 112.0],
        "Current L3 (A)": [109.0, 114.0],
        "Voltage Phase A (V)": [220.0, 221.0],
        "Dien_ap_pha_B_V": [219.0, 220.0],
        "Voltage L3 (V)": [221.0, 222.0],
        "Reactive Power Phase A (kVAR)": [15.0, -4.0],
        "Cong_suat_phan_khang_pha_B_kVAR": [14.0, 16.0],
        "Reactive Power L3 (kVAR)": [13.5, 15.5],
    })
    suggested = suggest_mapping(raw, use_ai=False)
    assert suggested == {
        "Ngay": "timestamp",
        "Tong_dien_tieu_thu_kWh": "kwh_total",
        "CHW Leaving Temp (C)": "chw_supply_temp_c",
        "Nhiệt độ nước lạnh hồi (°C)": "chw_return_temp_c",
        "CHW Flow (m3/h)": "chw_flow_m3h",
        "Compressed Air Pressure (bar)": "compressed_air_pressure_bar",
        "Steam Flow (tph)": "steam_flow_tph",
        "Steam Pressure (bar)": "steam_pressure_bar",
        "VFD Freq (Hz)": "vfd_freq_hz",
        "Elec Current Phase A (A)": "current_phase_a_a",
        "Dong_dien_pha_B_A": "current_phase_b_a",
        "Current L3 (A)": "current_phase_c_a",
        "Voltage Phase A (V)": "voltage_phase_a_v",
        "Dien_ap_pha_B_V": "voltage_phase_b_v",
        "Voltage L3 (V)": "voltage_phase_c_v",
        "Reactive Power Phase A (kVAR)": "reactive_power_phase_a_kvar",
        "Cong_suat_phan_khang_pha_B_kVAR": "reactive_power_phase_b_kvar",
        "Reactive Power L3 (kVAR)": "reactive_power_phase_c_kvar",
    }
    mapped = apply_mapping(raw, suggested, {})
    assert mapped["chw_supply_temp_c"].tolist() == [-2.5, 6.8]
    assert mapped["reactive_power_phase_a_kvar"].tolist() == [15.0, -4.0]
    assert mapped["vfd_freq_hz"].tolist() == [42.5, 48.0]
    assert validate_mapped_data(mapped) == []


def test_detect_unit_issues_ignores_first_ten_percent_holiday_rows_and_uses_p50_p75() -> None:
    """10% dòng đầu là nghỉ lễ/giờ bằng 0 không gây cảnh báo giả, nhưng vẫn phát hiện Wh và MWh theo P50/P75."""
    n = 100
    holiday = 10
    status = ["Le_tet"] * holiday + ["Hoat_dong"] * (n - holiday)
    op_hours = [0.0] * holiday + [16.0] * (n - holiday)

    # 10% dòng đầu có tải chờ rất nhỏ (0.2 kWh), nhưng 90% dòng vận hành là 400-500 kWh.
    chiller_ok = [0.2] * holiday + [400.0 + (i % 5) * 25.0 for i in range(n - holiday)]
    prod_kwh = [500.0] * holiday + [800.0 + (i % 4) * 30.0 for i in range(n - holiday)]
    light_kwh = [300.0] * holiday + [350.0 + (i % 3) * 20.0 for i in range(n - holiday)]
    df_ok = pd.DataFrame({
        "Trang_thai_van_hanh": status,
        "So_gio_van_hanh": op_hours,
        "Chiller_kWh": chiller_ok,
        "Prod_kWh": prod_kwh,
        "Light_kWh": light_kwh,
    })
    mapping_ok = suggest_mapping(df_ok, use_ai=False)
    assert detect_unit_issues(df_ok, mapping_ok) == []

    # Cột ghi bằng MWh khi hoạt động (0.4 - 0.5 MWh) dù kỳ nghỉ không có lỗi lệch lớn.
    df_mwh = df_ok.copy()
    df_mwh["Chiller_kWh"] = [0.2] * holiday + [0.42 + (i % 5) * 0.02 for i in range(n - holiday)]
    mwh_issues = detect_unit_issues(df_mwh, mapping_ok)
    assert len(mwh_issues) == 1
    assert (mwh_issues[0]["column"], mwh_issues[0]["unit"], mwh_issues[0]["factor"]) == ("Chiller_kWh", "MWh", 1000.0)
    assert "P50" in mwh_issues[0]["warning"] and "P75" in mwh_issues[0]["warning"]

    # Cột ghi bằng Wh khi hoạt động (400,000 - 500,000 Wh), còn kỳ nghỉ là 200 Wh.
    df_wh = df_ok.copy()
    df_wh["Chiller_kWh"] = [200.0] * holiday + [420_000.0 + (i % 5) * 20_000.0 for i in range(n - holiday)]
    wh_issues = detect_unit_issues(df_wh, mapping_ok)
    assert len(wh_issues) == 1
    assert (wh_issues[0]["column"], wh_issues[0]["unit"], wh_issues[0]["factor"]) == ("Chiller_kWh", "Wh", 0.001)


def test_mapping_template_save_load_and_priority_over_keyword_and_gemini(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Lưu template theo nhà máy và tự động áp dụng trước khi gọi từ khóa hay Gemini."""
    template_df = pd.DataFrame({
        "Col_Time": ["2026-01-01"],
        "Col_Main": [1500.0],
        "Col_Custom_Aux": [1.8],
        "Col_CHW_Out": [7.2],
    })
    custom_mapping = {
        "Col_Time": "timestamp",
        "Col_Main": "kwh_total",
        "Col_Custom_Aux": "kwh_other",
        "Col_CHW_Out": "chw_supply_temp_c",
    }
    template_id = save_mapping_template(
        "Nhà máy Alpha",
        template_df,
        custom_mapping,
        unit_factors={"Col_Custom_Aux": 1000.0},
    )
    assert template_id > 0

    # Đọc lại theo tên nhà máy.
    loaded = load_mapping_template("Nhà máy Alpha", template_df)
    assert loaded is not None
    assert loaded["mapping"] == custom_mapping
    assert loaded["unit_factors"] == {"Col_Custom_Aux": 1000.0}

    # Upload file mới có cấu trúc cột giống (đổi thứ tự cột) -> tự áp dụng template trước _keyword_mapping và Gemini.
    reordered_df = template_df[["Col_CHW_Out", "Col_Custom_Aux", "Col_Main", "Col_Time"]].copy()

    def fail_keyword(*_args: Any, **_kwargs: Any) -> dict[str, str]:
        raise AssertionError("Không được gọi _keyword_mapping khi template đã khớp toàn bộ cột.")

    def fail_gemini(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Không được gọi Gemini khi template đã khớp toàn bộ cột.")

    with monkeypatch.context() as scoped_patch:
        scoped_patch.setenv("GEMINI_API_KEY", "test-key")
        scoped_patch.setattr(mapping_module, "_keyword_mapping", fail_keyword)
        scoped_patch.setattr(mapping_module, "create_client", fail_gemini)

        suggested = suggest_mapping(reordered_df, use_ai=True, customer_name="Nhà máy Alpha")
        assert suggested == {col: custom_mapping[col] for col in reordered_df.columns}

    # Tự động khớp không cần truyền customer_name khi file mới có thêm 1 cột mới (tương đồng 4/5 = 0.8).
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    extended_df = reordered_df.assign(Steam_Flow_tph=[3.5])
    matched = find_mapping_template(extended_df)
    assert matched is not None and matched["customer_name"] == "Nhà máy Alpha"
    suggested_ext = suggest_mapping(extended_df, use_ai=False)
    assert suggested_ext["Col_Custom_Aux"] == "kwh_other"
    assert suggested_ext["Steam_Flow_tph"] == "steam_flow_tph"

    # Không rò rỉ sang khách hàng khác nếu chỉ định tên khác.
    assert load_mapping_template("Nhà máy Beta", template_df) is None
