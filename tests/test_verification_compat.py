"""Kiểm thử tương thích verification.py với đầu ra mới và báo cáo chuẩn ISO 50002 & ISO 50015."""

from __future__ import annotations

import sys
from html import unescape
from io import BytesIO
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pandas as pd
import pytest
import yaml
from docx import Document

import db
import report as report_service
from agent import run_tool
from analytics.assets import parse_asset_survey_bytes
from mapping import apply_mapping, suggest_mapping
from project_config import create_project, save_project_config
from scripts.verify_numbers import verify_answer
from verification import verify_results

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"


def _sample_a_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[dict[str, Any], str]:
    db_path = tmp_path / "compat.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    raw_df = pd.read_csv(DATA_DIR / "sample_a.csv", encoding="utf-8-sig")
    measured_df = apply_mapping(raw_df, suggest_mapping(raw_df, use_ai=False), {})
    config = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    project = create_project("Nhà máy mẫu A", project_id="proj-iso-a")
    project_config = {**project["config"], **config}
    save_project_config("proj-iso-a", "Nhà máy mẫu A", project_config)

    parsed_assets = parse_asset_survey_bytes(
        "sample_a_assets.csv", (DATA_DIR / "sample_a_assets.csv").read_bytes()
    )
    db.replace_equipment_assets("proj-iso-a", parsed_assets.assets)

    store: dict[str, Any] = {
        "project_id": "proj-iso-a",
        "project_name": "Nhà máy mẫu A",
        "filename": "sample_a.csv",
        "mapping_confirmed": True,
        "run_scope_id": "iso-scope-a",
        "decision_scope_id": "iso-scope-a",
        "df": measured_df,
        "measured_df": measured_df.copy(),
        "config": project_config,
    }
    return store, str(db_path)


def test_equipment_utilization_run_verified_with_decimal_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, db_path = _sample_a_store(tmp_path, monkeypatch)
    resp = run_tool("analyze_equipment_utilization", {}, store)
    run_id = resp["run_id"]
    res = resp["result"]
    assert res["status"] == "ok"

    answer = (
        f"Danh mục gồm {res['asset_count']} thiết bị với tổng công suất {res['total_installed_kw']:,.1f} kW "
        f"[run_id: {run_id}]. Hệ số tải tổng thể đạt {res['overall_load_factor_pct']:.2f}% và "
        f"tỷ lệ đỉnh phụ tải đạt {res['peak_demand_ratio_pct']:.2f}% [run_id: {run_id}]. "
        f"Có {res['motors_without_vfd_count']} động cơ chưa lắp VFD với tổng công suất "
        f"{res['motors_without_vfd_kw']:.1f} kW [run_id: {run_id}]."
    )
    verified = verify_answer(answer, Path(db_path))
    assert verified["verified"] is True
    assert verified["run_ids"] == [run_id]
    assert verified["numbers_checked"] and all(item["matched"] for item in verified["numbers_checked"])
    assert verified["unmatched_numbers"] == []

    fabricated = f"Hệ số tải tổng thể đạt 99.88% [run_id: {run_id}]."
    bad = verify_answer(fabricated, Path(db_path))
    assert bad["verified"] is False
    assert bad["unmatched_numbers"] == [{"text": "99.88", "matched": False}]


def test_retrofit_isolation_mv_option_a_and_b_verified_in_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, db_path = _sample_a_store(tmp_path, monkeypatch)

    opt_a = run_tool(
        "retrofit_isolation_mv",
        {
            "option": "option_a",
            "equipment_name": "Bơm giải nhiệt CH-01",
            "baseline_power_samples_kw": [42.0, 40.0, 41.0],
            "post_power_samples_kw": [25.0, 26.0, 24.0],
            "stipulated_hours_yr": 4000,
            "meter_accuracy_pct": 1.0,
            "confidence_level": 0.90,
        },
        store,
    )
    run_a = opt_a["run_id"]
    res_a = opt_a["result"]
    unc_a = res_a["uncertainty"]
    ans_a = (
        f"Option A tiết kiệm {res_a['annual_savings_kwh']:,.2f} kWh ({res_a['savings_pct']:.2f}%) "
        f"với FSU tổng hợp {unc_a['fsu_total_pct']:.2f}% ở độ tin cậy {unc_a['confidence_level'] * 100:.0f}% "
        f"và sai số đồng hồ {unc_a['meter_accuracy_pct']:.1f}% [run_id: {run_a}]."
    )
    check_a = verify_answer(ans_a, Path(db_path))
    assert check_a["verified"] is True
    assert check_a["run_ids"] == [run_a]
    assert all(item["matched"] for item in check_a["numbers_checked"])
    assert verify_answer(f"FSU tổng hợp là 1.23% [run_id: {run_a}].", Path(db_path))["verified"] is False

    opt_b = run_tool(
        "retrofit_isolation_mv",
        {
            "option": "option_b",
            "energy_col": "kwh_chiller",
            "baseline_start": "2026-01-01",
            "baseline_end": "2026-06-30",
            "reporting_start": "2026-07-01",
            "reporting_end": "2026-12-31",
            "meter_accuracy_pct": 1.0,
            "confidence_level": 0.90,
        },
        store,
    )
    run_b = opt_b["run_id"]
    res_b = opt_b["result"]
    unc_b = res_b["uncertainty"]
    ans_b = (
        f"Option B ghi nhận thực đo {res_b['summary']['actual_kwh']:,.2f} kWh và "
        f"tiết kiệm {res_b['summary']['savings_kwh']:,.2f} kWh [run_id: {run_b}]. "
        f"FSU mẫu đạt {unc_b['fsu_sample_pct']:.2f}%, FSU đồng hồ {unc_b['fsu_meter_pct']:.2f}% "
        f"và FSU tổng hợp {unc_b['fsu_total_pct']:.2f}% [run_id: {run_b}]."
    )
    check_b = verify_answer(ans_b, Path(db_path))
    assert check_b["verified"] is True
    assert check_b["run_ids"] == [run_b]
    assert all(item["matched"] for item in check_b["numbers_checked"])


def test_energy_baseline_with_fsu_total_pct_and_nra_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, db_path = _sample_a_store(tmp_path, monkeypatch)
    resp = run_tool(
        "energy_baseline",
        {
            "baseline_start": "2026-01-01",
            "baseline_end": "2026-07-31",
            "reporting_start": "2026-08-01",
            "reporting_end": "2026-10-31",
            "energy_col": "kwh_total",
            "drivers": ["production_t", "cdd"],
            "model_type": "ols",
            "granularity": "daily",
            "non_routine_adjustments": [
                {
                    "start_date": "2026-08-10",
                    "end_date": "2026-08-15",
                    "delta_kwh_per_day": -150.0,
                    "reason": "Bảo trì dây chuyền phụ",
                }
            ],
        },
        store,
    )
    run_id = resp["run_id"]
    res = resp["result"]
    unc = res["uncertainty"]
    assert unc["fsu_total_pct"] is not None

    answer = (
        f"Thực đo {res['summary']['actual_kwh']:,.2f} kWh so với đường cơ sở {res['summary']['expected_kwh']:,.2f} kWh "
        f"và điều chỉnh NRA {res['nra_total_kwh']:,.2f} kWh [run_id: {run_id}]. "
        f"CV(RMSE) đạt {res['model']['cvrmse_pct']:.2f}%, NMBE {res['model']['nmbe_pct']:.2f}%, "
        f"FSU mô hình {unc['fsu_model_pct']:.2f}%, FSU đồng hồ {unc['fsu_meter_pct']:.2f}% và "
        f"FSU tổng hợp {unc['fsu_total_pct']:.2f}% [run_id: {run_id}]."
    )
    checked = verify_answer(answer, Path(db_path))
    assert checked["verified"] is True
    assert checked["run_ids"] == [run_id]
    assert all(item["matched"] for item in checked["numbers_checked"])
    assert verify_answer(f"FSU tổng hợp đạt 0.01% [run_id: {run_id}].", Path(db_path))["verified"] is False


def test_opportunities_sanity_flags_verified_and_blocked_recommendation_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "opp_verify.db")
    store = {
        "mapping_confirmed": True,
        "run_scope_id": "opp-verify",
        "df": pd.DataFrame(
            {
                "timestamp": pd.date_range("2026-01-01", periods=2, freq="D"),
                "tariff_period": ["normal", "normal"],
                "kwh_total": [1000.0, 1000.0],
                "kwh_chiller": [400.0, 400.0],
                "cooling_load_rth": [1000.0, 1000.0],  # 0.40 kW/RT < 0.45 -> WARNING
                "kwh_lighting": [100.0, 100.0],
                "power_factor": [0.96, 0.96],  # >= 0.95 -> BLOCKED
            }
        ),
        "config": {
            "tariff_vnd_per_kwh": 2000.0,
            "emission_factor_kg_per_kwh": 0.5,
            "opportunities": [
                {
                    "name": "Nâng cấp chiếu sáng LED",
                    "applies_to": "kwh_lighting",
                    "method": "assumed",
                    "saving_pct": 0.15,
                    "capex_vnd": 10_000_000,
                },
                {
                    "name": "Tối ưu hệ thống chiller",
                    "applies_to": "kwh_chiller",
                    "method": "assumed",
                    "saving_pct": 0.10,
                    "capex_vnd": 100_000_000,
                },
                {
                    "name": "Bù công suất phản kháng",
                    "applies_to": "kwh_total",
                    "method": "power_factor_penalty",
                    "capex_vnd": 20_000_000,
                },
            ],
        },
    }
    resp = run_tool("list_opportunities", {}, store)
    run_id = resp["run_id"]
    items = resp["result"]
    led, chiller, pf_cap = items

    # 1. Câu trả lời trung thực: khuyến nghị LED, nêu cảnh báo Chiller và loại trừ BLOCKED
    good_answer = (
        f"Khuyến nghị Nâng cấp chiếu sáng LED tiết kiệm {led['saved_kwh']:,.2f} kWh "
        f"({led['saved_vnd']:,.0f} VNĐ) [run_id: {run_id}]. "
        f"Tối ưu hệ thống chiller tiết kiệm {chiller['saved_kwh']:,.2f} kWh nhưng có cảnh báo "
        f"suất tiêu hao 0.400 kW/RT dưới 0.45 kW/RT cần hiệu chuẩn [run_id: {run_id}]. "
        f"Không khuyến nghị Bù công suất phản kháng vì trạng thái BLOCKED (cos phi 0.960 >= 0.95) [run_id: {run_id}]."
    )
    good_check = verify_answer(good_answer, tmp_path / "opp_verify.db")
    assert good_check["verified"] is True
    assert good_check["run_ids"] == [run_id]
    assert all(item["matched"] for item in good_check["numbers_checked"])
    assert good_check["blocked_recommendations"] == []

    # 2. Cố tình đề xuất ECM bị BLOCKED (dù dùng đúng capex thật trong run) -> phải bị chặn
    blocked_rec_answer = (
        f"Khuyến nghị triển khai Bù công suất phản kháng với vốn đầu tư {pf_cap['capex_vnd']:,.0f} VNĐ "
        f"[run_id: {run_id}]."
    )
    blocked_check = verify_results(blocked_rec_answer, {run_id: items})
    assert blocked_check["verified"] is False
    assert blocked_check["run_ids"] == [run_id]
    assert blocked_check["blocked_recommendations"] == [
        {"ecm": "Bù công suất phản kháng", "run_id": run_id}
    ]

    # 3. Cố tình bịa số tiết kiệm sai -> phải bị bắt unmatched_numbers
    fake_num_answer = f"Nâng cấp chiếu sáng LED tiết kiệm 999,999 kWh [run_id: {run_id}]."
    fake_check = verify_answer(fake_num_answer, tmp_path / "opp_verify.db")
    assert fake_check["verified"] is False
    assert fake_check["unmatched_numbers"]


def test_iso50002_50015_report_exports_docx_html_pdf_from_sample_a_and_handles_missing_optional_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _ = _sample_a_store(tmp_path, monkeypatch)

    # Thêm 3 tầng CAPEX/payback + 1 ECM BLOCKED để kiểm chứng Action Plan phân tầng và lọc BLOCKED
    store["config"]["opportunities"] = [
        {
            "name": "Điều chỉnh lịch vận hành không tốn phí",
            "applies_to": "kwh_lighting",
            "method": "assumed",
            "saving_pct": 0.05,
            "capex_vnd": 0,
        },
        {
            "name": "Bảo ôn đường ống hơi (chi phí thấp)",
            "applies_to": "kwh_production",
            "method": "assumed",
            "saving_pct": 0.05,
            "capex_vnd": 50_000_000,
        },
        {
            "name": "Thay thế Chiller hiệu suất cao (dài hạn)",
            "applies_to": "kwh_chiller",
            "method": "assumed",
            "saving_pct": 0.10,
            "capex_vnd": 5_000_000_000,
        },
        {
            "name": "Lắp biến tần cho động cơ đã có VFD",
            "applies_to": "kwh_production",
            "method": "assumed",
            "asset_code": "MTR-01",
            "is_vfd_ecm": True,
            "saving_pct": 0.10,
            "capex_vnd": 80_000_000,
        },
    ]
    save_project_config("proj-iso-a", "Nhà máy mẫu A", store["config"])
    db.save_decision("Lắp biến tần cho động cơ đã có VFD", "Approve", scope_id="iso-scope-a")

    baseline_args = {
        "baseline_start": "2026-01-01",
        "baseline_end": "2026-07-31",
        "reporting_start": "2026-08-01",
        "reporting_end": "2026-10-31",
        "energy_col": "kwh_total",
        "drivers": ["production_t", "cdd"],
        "model_type": "ols",
        "granularity": "daily",
        "non_routine_adjustments": [
            {
                "start_date": "2026-08-10",
                "end_date": "2026-08-12",
                "delta_kwh_per_day": -100.0,
                "reason": "Dừng máy bảo dưỡng",
            }
        ],
    }
    baseline_resp = run_tool("energy_baseline", baseline_args, store)
    store["baseline_args"] = baseline_args
    store["analysis_results"] = {"energy_baseline": baseline_resp}

    report_data = report_service.build_report_data(store)
    interpretation = report_service.generate_interpretation(report_data)

    # Kiểm chứng 3 khối ngữ cảnh mới
    assert report_data["equipment_inventory"]["available"] is True
    assert report_data["equipment_inventory"]["asset_count"] == 11
    assert report_data["equipment_inventory"]["utilization"]["overall_load_factor_pct"] is not None

    mv_plan = report_data["mv_plan"]
    assert mv_plan["ipmvp_option"] == "option_c"
    assert mv_plan["validation_metrics"]["fsu_total_pct"] is not None
    assert len(mv_plan["non_routine_adjustments"]) == 1

    action_plan = report_data["action_plan"]
    assert [b["name"] for b in action_plan["excluded_blocked"]] == ["Lắp biến tần cho động cơ đã có VFD"]
    assert all(item["name"] != "Lắp biến tần cho động cơ đã có VFD" for item in action_plan["recommended"])
    assert all(item["name"] != "Lắp biến tần cho động cơ đã có VFD" for item in action_plan["approved"])
    assert all(item["name"] != "Lắp biến tần cho động cơ đã có VFD" for item in action_plan["waiting_for_approval"])
    tier_counts = [len(tier["items"]) for tier in action_plan["tiers"]]
    assert tier_counts == [1, 1, 1]

    # Xuất DOCX và xác minh nội dung 3 khối mới
    docx_bytes = report_service.render_docx(report_data, interpretation, store)
    doc = Document(BytesIO(docx_bytes))
    doc_text = "\n".join(
        [p.text for p in doc.paragraphs]
        + [c.text for t in doc.tables for r in t.rows for c in r.cells]
    )
    assert "Hiện trạng Danh mục Thiết bị Chính (ISO 50002)" in doc_text
    assert "Phụ lục Kế hoạch M&V (ISO 50015)" in doc_text
    assert "Giải pháp đã loại trừ theo kiểm định kỹ thuật" in doc_text
    assert "Lắp biến tần cho động cơ đã có VFD" in doc_text
    assert "Dừng máy bảo dưỡng" in doc_text

    # Xuất HTML/PDF (mock fallback Playwright để chạy không cần Chromium thật trong unit test)
    class BrokenWeasyHTML:
        def __init__(self, **kwargs: Any) -> None:
            raise OSError("missing GTK")

    captured: dict[str, str] = {}

    class FakePage:
        def set_content(self, html: str, *, wait_until: str) -> None:
            captured["html"] = html

        def pdf(self, **kwargs: Any) -> bytes:
            return b"%PDF-1.4\niso-report\n"

    class FakeBrowser:
        def new_page(self) -> FakePage:
            return FakePage()

        def close(self) -> None:
            pass

    class FakeSyncPlaywrightCM:
        def __enter__(self) -> SimpleNamespace:
            return SimpleNamespace(chromium=SimpleNamespace(launch=lambda **kw: FakeBrowser()))

        def __exit__(self, *args: Any) -> bool:
            return False

    sync_mod = ModuleType("playwright.sync_api")
    sync_mod.Error = Exception
    sync_mod.sync_playwright = lambda: FakeSyncPlaywrightCM()
    monkeypatch.setitem(sys.modules, "weasyprint", SimpleNamespace(HTML=BrokenWeasyHTML))
    monkeypatch.setitem(sys.modules, "playwright", ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_mod)
    monkeypatch.setattr(
        report_service.go.Figure,
        "to_image",
        lambda self, **kwargs: b'<svg xmlns="http://www.w3.org/2000/svg"></svg>',
    )

    pdf_bytes = report_service.render_pdf(report_data, store)
    assert pdf_bytes.startswith(b"%PDF-")
    assert "page-break-inside: avoid" in captured["html"]
    assert "Hiện trạng Danh mục Thiết bị Chính (ISO 50002)" in captured["html"]
    assert "Phụ lục Kế hoạch M&V (ISO 50015)" in unescape(captured["html"])
    assert "Giải pháp đã loại trừ theo kiểm định kỹ thuật" in captured["html"]
    assert "Dừng máy bảo dưỡng" in captured["html"]

    html_report = report_service.render_html(report_data, store)
    assert "page-break-inside: avoid" in html_report
    assert "Phụ lục Kế hoạch M&V (ISO 50015)" in unescape(html_report)

    # Kiểm chứng render duyên dáng khi chưa nhập equipment_assets và chưa chạy M&V
    minimal_store = {
        "mapping_confirmed": True,
        "df": store["df"].copy(),
        "config": {"tariff_vnd_per_kwh": 2000.0, "seu_threshold": 0.8, "opportunities": []},
    }
    minimal_data = report_service.build_report_data(minimal_store)
    minimal_docx = report_service.render_docx(minimal_data, report_service.FIXED_INTERPRETATION)
    minimal_pdf = report_service.render_pdf(minimal_data, minimal_store)
    assert len(minimal_docx) > 0
    assert minimal_pdf.startswith(b"%PDF-")
    assert "Chưa có dữ liệu Danh mục Thiết bị Chính" in captured["html"] or "chưa nhập Danh mục Thiết bị Chính" in captured["html"]
