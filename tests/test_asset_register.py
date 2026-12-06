"""Kiểm tra dữ liệu thiết bị mẫu, xuất/nhập Excel/CSV và trang UI Thiết bị."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

import openpyxl
import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

import db
from agent import run_tool
from analytics.assets import (
    ASSET_EXPORT_COLUMNS,
    analyze_equipment_utilization,
    build_asset_survey_template_xlsx,
    parse_asset_survey_bytes,
    parse_asset_survey_dataframe,
    suggest_sample_asset_filename,
)
from mapping import apply_mapping, suggest_mapping
from project_config import create_project
from scripts.verify_numbers import verify_answer
import ui.pages.assets as assets_page

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"


@pytest.mark.parametrize(
    ("data_file", "asset_file", "peak_col"),
    [
        ("sample_a.csv", "sample_a_assets.csv", "Cong_suat_cuc_dai_kW"),
        ("sample_b.csv", "sample_b_assets.csv", "Cong_suat_cuc_dai_kW"),
        ("sample_c.csv", "sample_c_assets.csv", "Cong_suat_cuc_dai_kW"),
        ("sample_d_hourly.csv", "sample_d_assets.csv", "peak_demand_kw"),
    ],
)
def test_sample_asset_csvs_match_peak_demand_and_sanity_scenarios(
    data_file: str, asset_file: str, peak_col: str
) -> None:
    asset_path = DATA_DIR / asset_file
    assert asset_path.is_file()
    result = parse_asset_survey_bytes(asset_path.name, asset_path.read_bytes())
    assert result.errors == []
    assert len(result.assets) >= 6

    measured = pd.read_csv(DATA_DIR / data_file, encoding="utf-8-sig")
    p_max = float(measured[peak_col].max())
    total_installed_kw = sum(item.rated_power_kw for item in result.assets)
    # Tổng công suất lắp đặt lớn hơn hoặc xấp xỉ P_max với hệ số đồng thời hợp lý (0.75 - 1.0).
    assert total_installed_kw >= p_max
    assert 0.75 <= (p_max / total_installed_kw) <= 1.0

    # Tình huống sanity check: >=1 động cơ có VFD, >=1 thiết bị non tải, >=1 Chiller/Boiler đủ nameplate.
    assert any(item.category == "motor" and item.has_vfd for item in result.assets)
    assert any("non tải" in (item.notes or "").lower() for item in result.assets)
    assert any(
        item.category in ("chiller", "boiler")
        and item.rated_capacity is not None
        and item.capacity_unit is not None
        and item.efficiency_rated is not None
        and item.operating_hours_yr is not None
        and item.install_year is not None
        for item in result.assets
    )
    assert suggest_sample_asset_filename(data_file) == asset_file


def test_excel_template_round_trip_and_guide_sheet() -> None:
    payload = build_asset_survey_template_xlsx()
    workbook = openpyxl.load_workbook(BytesIO(payload))
    assert "Thiet_bi" in workbook.sheetnames
    assert "Huong_dan" in workbook.sheetnames

    headers = [cell.value for cell in workbook["Thiet_bi"][1]]
    assert tuple(headers) == ASSET_EXPORT_COLUMNS

    guide_text = "\n".join(
        str(cell.value)
        for row in workbook["Huong_dan"].iter_rows()
        for cell in row
        if cell.value is not None
    )
    assert "category" in guide_text
    assert "has_vfd" in guide_text
    assert "chiller" in guide_text

    parsed = parse_asset_survey_bytes("mau_khao_sat_thiet_bi.xlsx", payload)
    assert parsed.errors == []
    assert len(parsed.assets) == 2


def test_parse_asset_survey_handles_variants_and_reports_row_errors() -> None:
    csv_text = "\n".join(
        [
            "asset_code;name;category;rated_power_kw;rated_capacity;capacity_unit;has_vfd;efficiency_rated;operating_hours_yr;install_year;notes",
            "MTR-01;Bơm chính;MOTOR;15,5;80;m3/h;Có;0,90;4200;2021;Hợp lệ",
            ";Thiếu mã;motor;10;;;;;;;",
            "BAD-CAT;Sai nhóm;pump;10;;;;;;;",
            "BAD-EFF;Sai hiệu suất;chiller;50;;;TRUE;1.2;4000;2020;",
            "BAD-HRS;Sai giờ;motor;15;;;0;0.85;9000;2020;",
            "BAD-YR;Sai năm;boiler;25;;;Khong;0.85;3000;2020.5;",
            "MTR-01;Trùng mã;motor;20;;;;;;;",
        ]
    )
    result = parse_asset_survey_bytes("survey.csv", csv_text.encode("utf-8-sig"))
    assert len(result.assets) == 1
    assert result.assets[0].asset_code == "MTR-01"
    assert result.assets[0].rated_power_kw == 15.5
    assert result.assets[0].has_vfd is True
    assert result.assets[0].efficiency_rated == 0.90

    assert [err.row_number for err in result.errors] == [3, 4, 5, 6, 7, 8]
    assert result.errors[5].asset_code == "MTR-01"
    assert "Trùng mã thiết bị" in result.errors[5].message

    missing_cols = parse_asset_survey_dataframe(pd.DataFrame([{"asset_code": "A1"}]))
    assert missing_cols.assets == []
    assert len(missing_cols.errors) == 1
    assert "Thiếu cột bắt buộc" in missing_cols.errors[0].message


def test_assets_page_navigation_sample_load_and_save_preserves_measured_df(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "")
    assert callable(assets_page.render)

    app = AppTest.from_file(str(ROOT / "app.py"), default_timeout=30).run()
    # Nạp bộ dữ liệu mẫu sample_a và xác nhận mapping để có measured_df
    app.button(key="load_sample_dataset").click().run()
    store = app.session_state["store"]
    assert store["filename"] == "sample_a.csv"
    app.button(key=f"confirm_{store['upload_fingerprint']}").click().run()
    original_measured = app.session_state["store"]["measured_df"].copy()

    # Chuyển sang trang Thiết bị
    app.button(key="nav_7_Thiết bị").click().run()
    assert app.session_state["active_page"] == "Thiết bị"
    assert not app.exception

    project_id = app.session_state["store"]["project_id"]
    # Tự gợi ý đúng file sample_a_assets.csv
    assert app.selectbox(key=f"sample_asset_choice_{project_id}").value == "sample_a_assets.csv"

    # Nạp dữ liệu thiết bị mẫu xuống SQLite qua db.py
    app.button(key="load_sample_assets").click().run()
    assert not app.exception
    saved = db.list_equipment_assets(project_id)
    assert len(saved) == 11
    metric_values = [metric.value for metric in app.metric]
    assert metric_values == ["11", "1,520.0", "3"]

    # Bấm Lưu danh mục thiết bị từ st.data_editor
    app.button(key=f"save_equipment_assets_{project_id}").click().run()
    assert not app.exception
    assert len(db.list_equipment_assets(project_id)) == 11

    # Không làm thay đổi measured_df
    pd.testing.assert_frame_equal(app.session_state["store"]["measured_df"], original_measured)


def test_analyze_equipment_utilization_on_sample_a_and_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "utilization.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)

    raw_df = pd.read_csv(DATA_DIR / "sample_a.csv", encoding="utf-8-sig")
    measured_df = apply_mapping(raw_df, suggest_mapping(raw_df, use_ai=False), {})
    original_measured = measured_df.copy()

    create_project("Nhà máy A", project_id="proj-a")
    parsed_assets = parse_asset_survey_bytes(
        "sample_a_assets.csv", (DATA_DIR / "sample_a_assets.csv").read_bytes()
    )
    db.replace_equipment_assets("proj-a", parsed_assets.assets)

    store = {
        "project_id": "proj-a",
        "mapping_confirmed": True,
        "measured_df": measured_df,
        "clean_df": measured_df.iloc[0:0].copy(),
        "run_scope_id": "scope-a",
    }
    response = run_tool("analyze_equipment_utilization", {}, store)
    assert "error" not in response
    run_id = response["run_id"]
    result = response["result"]

    pd.testing.assert_frame_equal(measured_df, original_measured)
    assert result["status"] == "ok"
    assert result["power_source"] == "peak_demand_kw"
    assert result["asset_count"] == 11
    assert result["total_installed_kw"] == pytest.approx(1520.0)
    assert result["measured_avg_kw"] == pytest.approx(float(measured_df["peak_demand_kw"].mean()))
    assert result["measured_peak_kw"] == pytest.approx(float(measured_df["peak_demand_kw"].max()))
    assert result["measured_p95_kw"] == pytest.approx(float(measured_df["peak_demand_kw"].quantile(0.95)))
    assert result["overall_load_factor_pct"] == pytest.approx(
        (result["measured_avg_kw"] / 1520.0) * 100.0
    )
    assert result["peak_demand_ratio_pct"] == pytest.approx(
        (result["measured_peak_kw"] / 1520.0) * 100.0
    )
    assert result["flags"] == {"underloaded": False, "overloaded_risk": False}
    assert result["motors_without_vfd_count"] == 2
    assert result["motors_without_vfd_kw"] == pytest.approx(355.0)
    assert sum(row["share_pct"] for row in result["by_category"]) == pytest.approx(100.0)

    saved_run = db.get_run(run_id, scope_id="scope-a")
    assert saved_run is not None
    assert saved_run["result"] == result

    answer = (
        f"Nhà máy có {result['asset_count']} thiết bị với tổng công suất lắp đặt "
        f"{result['total_installed_kw']:,.1f} kW [run_id: {run_id}]. "
        f"Công suất đo trung bình {result['measured_avg_kw']:.2f} kW, đỉnh {result['measured_peak_kw']:.2f} kW, "
        f"P95 đạt {result['measured_p95_kw']:.2f} kW [run_id: {run_id}]. "
        f"Hệ số tải tổng thể {result['overall_load_factor_pct']:.2f}%, "
        f"tỷ lệ đỉnh phụ tải {result['peak_demand_ratio_pct']:.2f}% [run_id: {run_id}]. "
        f"Hiện có {result['motors_without_vfd_count']} động cơ chưa lắp VFD với tổng công suất "
        f"{result['motors_without_vfd_kw']:.1f} kW [run_id: {run_id}]."
    )
    verified = verify_answer(answer, db_path)
    assert verified["verified"] is True
    assert verified["unmatched_numbers"] == []

    bad_verified = verify_answer(
        f"Hệ số tải tổng thể 99.99% [run_id: {run_id}].", db_path
    )
    assert bad_verified["verified"] is False


def test_analyze_equipment_utilization_gates_empty_states_and_alert_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "flags.db")
    create_project("Dự án kiểm thử", project_id="proj-1")

    hourly_df = pd.DataFrame(
        {
            "timestamp": pd.to_datetime(["2026-01-01 00:00", "2026-01-01 01:00", "2026-01-01 02:00"]),
            "kwh_chiller": [20.0, 20.0, 20.0],
            "kwh_production": [10.0, 10.0, 78.0],
            "kwh_total": [30.0, 30.0, 98.0],
        }
    )

    # Cổng mapping_confirmed=True
    unconfirmed = run_tool(
        "analyze_equipment_utilization",
        {},
        {"project_id": "proj-1", "mapping_confirmed": False, "measured_df": hourly_df},
    )
    assert "error" in unconfirmed["result"]

    # Không dùng clean_df khi thiếu measured_df
    clean_only = run_tool(
        "analyze_equipment_utilization",
        {},
        {"project_id": "proj-1", "mapping_confirmed": True, "clean_df": hourly_df},
    )
    assert "error" in clean_only["result"]

    # Chưa có dữ liệu trong equipment_assets -> trả trạng thái rõ ràng không ném lỗi
    empty_resp = run_tool(
        "analyze_equipment_utilization",
        {},
        {"project_id": "proj-1", "mapping_confirmed": True, "measured_df": hourly_df},
    )
    assert empty_resp["result"]["status"] == "no_assets_registered"

    db.replace_equipment_assets(
        "proj-1",
        [
            {"asset_code": "CH-01", "name": "Chiller", "category": "chiller", "rated_power_kw": 50.0, "has_vfd": True},
            {"asset_code": "MTR-01", "name": "Motor", "category": "motor", "rated_power_kw": 50.0, "has_vfd": False},
        ],
    )

    # Không khớp bộ lọc
    no_match = run_tool(
        "analyze_equipment_utilization",
        {"asset_code": "MISSING"},
        {"project_id": "proj-1", "mapping_confirmed": True, "measured_df": hourly_df},
    )
    assert no_match["result"]["status"] == "no_matching_assets"

    # Không có peak_demand_kw -> suy ra từ kwh_total / 1h: avg=52.67 (<40%? no, 52.67%), peak=98 (98% > 95% -> overloaded_risk)
    facility = analyze_equipment_utilization(hourly_df, db.list_equipment_assets("proj-1"))
    assert facility["power_source"] == "kwh_total_per_hour"
    assert facility["flags"] == {"underloaded": False, "overloaded_risk": True}

    # Lọc theo category="chiller": kwh_chiller=20 kW trên 50 kW -> load factor 40%, test underloaded khi rated=60 kW
    underloaded = analyze_equipment_utilization(
        hourly_df,
        [{"asset_code": "CH-BIG", "name": "Chiller lớn", "category": "chiller", "rated_power_kw": 60.0}],
        category="chiller",
    )
    assert underloaded["measurement_scope"] == "category_submeter"
    assert underloaded["power_source"] == "kwh_chiller_per_hour"
    assert underloaded["overall_load_factor_pct"] == pytest.approx(20.0 / 60.0 * 100.0)
    assert underloaded["flags"]["underloaded"] is True
    assert underloaded["flags"]["overloaded_risk"] is False
