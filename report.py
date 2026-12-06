"""Tổng hợp kết quả công cụ và xuất báo cáo kiểm toán."""

from __future__ import annotations

import base64
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from html import escape
from io import BytesIO
from pathlib import Path
from typing import Any

import pandas as pd
import plotly.graph_objects as go
from docxtpl import DocxTemplate, InlineImage
from docx.shared import Mm
from jinja2 import Environment, FileSystemLoader, select_autoescape

import db
from agent import run_tool
from analytics.assets import CATEGORY_LABELS_VI
from analytics.opportunities import summarize_opportunity_portfolio
from energy_baseline import BASELINE_DRIVER_LABELS
from llm_provider import GenerationConfig, create_client, generate_content, is_configured
from pdf_exporter import export_html_to_pdf
from project_config import load_project_config
from verification import verify_results

REPORT_TITLE = "Báo cáo kiểm toán năng lượng"
REPORT_TEMPLATE_DIR = Path(__file__).with_name("templates")
REPORT_DOCX_TEMPLATE = REPORT_TEMPLATE_DIR / "audit_report_template.docx"
REPORT_HTML_TEMPLATE = "audit_report_template.html"
FIXED_INTERPRETATION = (
    "Báo cáo tổng hợp các kết quả tính toán tất định từ dữ liệu đã xác nhận. "
    "Các hạng mục SEU được xếp theo mức tiêu thụ. Kế hoạch hành động ghi nhận các cơ hội đã được duyệt. "
    "Các ước tính cần được xem cùng giả định và giới hạn dữ liệu."
)


def _report_tool_run(
    name: str,
    args: dict[str, Any],
    store: dict[str, Any],
    previous_run: dict[str, Any] | None,
) -> dict[str, Any]:
    """Dùng kết quả đã ghi vết nếu công cụ và tham số khớp."""
    if previous_run and previous_run["tool"] == name and previous_run["args"] == args:
        result = previous_run["result"]
        if not isinstance(result, dict) or "error" not in result:
            return previous_run

    response = run_tool(name, args, store)
    if "run_id" not in response:
        raise ValueError(response.get("error", f"Không chạy được công cụ {name}."))
    run = db.get_run(response["run_id"], scope_id=store.get("run_scope_id", ""))
    if run is None:
        raise ValueError(f"Không đọc được nguồn của lần chạy {response['run_id']}.")
    return run


def build_report_data(store: dict[str, Any]) -> dict[str, Any]:
    """Gom dữ liệu chất lượng, SEU, EnPI và cơ hội từ các lần chạy công cụ."""
    if not store.get("mapping_confirmed"):
        raise ValueError("Cần xác nhận mapping trước khi tạo báo cáo.")
    df = store.get("clean_df", store.get("df"))
    if not isinstance(df, pd.DataFrame):
        raise TypeError("Không tìm thấy dữ liệu đã ánh xạ trong store.")

    config = store.get("config") or {}
    project_id = store.get("project_id")
    if not config and isinstance(project_id, str) and project_id.strip():
        try:
            config = load_project_config(project_id)
        except (KeyError, ValueError, sqlite3.Error, db.StorageError):
            config = {}

    equipment_assets: list[dict[str, Any]] = []
    if isinstance(project_id, str) and project_id.strip():
        try:
            equipment_assets = db.list_equipment_assets(project_id)
        except (db.StorageError, sqlite3.Error, ValueError):
            equipment_assets = []
    if not equipment_assets and isinstance(store.get("equipment_assets"), list):
        equipment_assets = [dict(item) for item in store["equipment_assets"] if isinstance(item, dict)]

    threshold = float(store.get("seu_threshold_value", config.get("seu_threshold", 0.8)))
    default_drivers = ["production_t", "cdd"]
    present_drivers = [column for column in default_drivers if column in df]
    available_drivers = [column for column in present_drivers if df[column].nunique() > 1] or present_drivers
    drivers = store.get("enpi_drivers") or available_drivers or default_drivers
    analysis_results = store.setdefault("analysis_results", {})
    specs: dict[str, tuple[str, dict[str, Any]]] = {
        "quality": ("data_quality", {}),
        "scope": ("dataset_summary", {}),
        "seu": ("seu_analysis", {"threshold": threshold}),
        "enpi": ("enpi", {"total_col": "kwh_total", "drivers": drivers}),
        "opportunities": ("list_opportunities", {}),
    }
    baseline_entry = analysis_results.get("energy_baseline")
    baseline_args = store.get("baseline_args") or (
        baseline_entry.get("args") if isinstance(baseline_entry, dict) else None
    )
    if isinstance(baseline_args, dict) and baseline_entry:
        specs["energy_baseline"] = ("energy_baseline", baseline_args)
    for optional_tool, spec_tool in (
        ("energy_balance", "energy_balance"),
        ("tariff_power_quality", "tariff_power_quality"),
        ("retrofit_isolation_mv", "retrofit_isolation_mv"),
    ):
        if cached := analysis_results.get(optional_tool):
            cached_args = cached.get("args") if isinstance(cached, dict) else None
            if spec_tool != "retrofit_isolation_mv" or isinstance(cached_args, dict):
                specs[optional_tool] = (
                    spec_tool,
                    cached_args if isinstance(cached_args, dict) else {},
                )
    if cached_util := analysis_results.get("equipment_utilization"):
        cached_util_args = cached_util.get("args") if isinstance(cached_util, dict) else None
        specs["equipment_utilization"] = (
            "analyze_equipment_utilization",
            cached_util_args if isinstance(cached_util_args, dict) else {},
        )
    elif equipment_assets:
        specs["equipment_utilization"] = ("analyze_equipment_utilization", {})
    previous_ids: dict[str, int | None] = {
        key: cached_run.get("run_id") if isinstance(cached_run := analysis_results.get(key), dict) else None
        for key in specs
    }
    previous_ids["quality"] = previous_ids["quality"] or store.get("quality_run_id")
    previous_ids["opportunities"] = previous_ids["opportunities"] or (
        store.get("opportunities_tool_response") or {}
    ).get("run_id")
    previous_runs = db.get_runs(
        (run_id for run_id in previous_ids.values() if run_id is not None),
        scope_id=store.get("run_scope_id", ""),
    )
    runs: dict[str, dict[str, Any]] = {}
    for key, (tool, args) in specs.items():
        prev_id = previous_ids[key]
        run = _report_tool_run(tool, args, store, previous_runs.get(prev_id) if prev_id is not None else None)
        runs[key] = run
        if key in ("quality", "scope") and "error" in run["result"]:
            raise ValueError(run["result"]["error"])
        # Kết quả trong bộ nhớ có thể giữ kiểu pandas cho giao diện.
        if previous_ids[key] != run["run_id"]:
            analysis_results[key] = {"run_id": run["run_id"], "result": run["result"]}

    quality_run = runs["quality"]
    store["quality_report"] = quality_run["result"]
    store["quality_run_id"] = quality_run["run_id"]
    if isinstance(store.get("clean_df"), pd.DataFrame):
        store["df"] = store["clean_df"]
    scope = runs["scope"]["result"]
    seu_result = runs["seu"]["result"]
    seu_items = [
        {
            "item": item,
            **{column: seu_result[column][item] for column in ("kwh", "share", "cum", "is_seu")},
        }
        for item in seu_result.get("kwh", {})
    ]
    enpi_result = runs["enpi"]["result"]
    opportunity_result = runs["opportunities"]["result"]
    opportunities = opportunity_result if isinstance(opportunity_result, list) else []
    decisions = db.latest_decisions(store.get("decision_scope_id", ""))
    action_plan = _build_action_plan_details(
        opportunities,
        decisions,
        opportunity_result.get("error") if isinstance(opportunity_result, dict) else None,
    )
    equipment_inventory = _build_equipment_inventory(
        equipment_assets,
        runs.get("equipment_utilization"),
    )
    mv_plan = _build_mv_plan(
        config,
        runs.get("energy_baseline"),
        runs.get("retrofit_isolation_mv"),
    )

    tool_runs = [
        {field: run[field] for field in ("run_id", "ts", "tool", "args", "result")}
        for run in runs.values()
    ]

    assumptions = [
        str(item["assumption"])
        for item in opportunities
        if item.get("assumption")
    ]
    assumptions.extend(
        [
            "Kết quả dựa trên giai đoạn dữ liệu lịch sử đã tải lên.",
            "Các giá trị tiết kiệm, phát thải, ROI và hoàn vốn là ước tính theo giả định của từng cơ hội.",
        ]
    )
    weather_source = store.get("weather_source")
    if weather_source == "open-meteo-archive":
        assumptions.append(
            "Nguồn dữ liệu thời tiết là Open-Meteo Historical Archive "
            "(source=open-meteo-archive); các giá trị được ghép với số liệu năng lượng theo ngày địa phương."
        )
    if config.get("emission_factor_kg_per_kwh") is None:
        assumptions.append("Các cơ hội tiết kiệm cần hệ số phát thải cấu hình để ước tính CO₂e tránh phát thải.")

    report_data = {
        "metadata": {
            "schema_version": 1,
            "generated_at_utc": datetime.now(UTC).isoformat(timespec="seconds"),
            "source_file": store.get("filename"),
            "source_sha256": store.get("upload_fingerprint"),
            "source_sheet": store.get("upload_sheet"),
            "project_id": store.get("project_id"),
            "project_name": store.get("project_name"),
            "date_start": scope.get("date_start"),
            "date_end": scope.get("date_end"),
            "rows": scope.get("rows"),
            "valid_timestamp_rows": scope.get("valid_timestamp_rows"),
            "total_kwh": scope.get("total_kwh"),
            "total_source": scope.get("total_source"),
            "energy_reconciliation": scope.get("energy_reconciliation"),
            "interval_quality": scope.get("interval_quality", {}),
            "dataset_run_id": runs["scope"]["run_id"],
            "column_mapping": store.get("confirmed_mapping", {}),
            "unit_conversion_factors": store.get("confirmed_unit_factors", {}),
            "weather_source": weather_source,
            "weather": store.get("weather_metadata") or ({"source": weather_source} if weather_source else None),
        },
        "executive_summary": {
            "data_quality": quality_run["result"],
            "quality_run_id": quality_run["run_id"],
        },
        "seu_analysis": {
            "items": seu_items,
            "threshold": threshold,
            "run_id": runs["seu"]["run_id"],
            "error": seu_result.get("error"),
        },
        "enpi_analysis": {
            "result": enpi_result,
            "run_id": runs["enpi"]["run_id"],
            "drivers": runs["enpi"]["args"]["drivers"],
            "error": enpi_result.get("error"),
        },
        "action_plan": action_plan,
        "equipment_inventory": equipment_inventory,
        "mv_plan": mv_plan,
        "assumptions_and_limitations": assumptions,
        "run_ids": [run["run_id"] for run in tool_runs],
        "tool_runs": tool_runs,
    }
    if audit := scope.get("reported_audit"):
        report_data["reported_audit"] = audit
    if baseline_run := runs.get("energy_baseline"):
        report_data["energy_baseline"] = {
            "run_id": baseline_run["run_id"],
            "args": baseline_run["args"],
            "result": baseline_run["result"],
        }
    for optional_tool in ("energy_balance", "tariff_power_quality", "retrofit_isolation_mv"):
        if optional_run := runs.get(optional_tool):
            report_data[optional_tool] = {
                "run_id": optional_run["run_id"],
                "args": optional_run["args"],
                "result": optional_run["result"],
            }
    return db._json_safe(report_data)


def _stored_interpretation_sources(report_data: dict[str, Any]) -> dict[int, Any]:
    """Reload only the report's selected evidence runs from the database."""
    run_ids = []
    for run in report_data.get("tool_runs", []):
        if isinstance(run, dict) and type(run.get("run_id")) is int:
            run_ids.append(run["run_id"])
    if not run_ids:
        return {}
    stored = db.repository().get_runs(run_ids, readonly=True)
    return {
        run_id: run["result"]
        for run_id, run in stored.items()
        if "result" in run
        and not (isinstance(run["result"], dict) and "error" in run["result"])
    }


def _record_interpretation(
    report_data: dict[str, Any],
    interpretation: str,
    *,
    status: str,
    attempts: int,
    sources: dict[int, Any],
    verification: dict[str, Any] | None = None,
    reason: str | None = None,
) -> str:
    report_data["interpretation"] = interpretation
    report_data["interpretation_verification"] = {
        "status": status,
        "verified": bool(verification and verification.get("verified")),
        "attempts": attempts,
        "source_run_ids": sorted(sources),
        "details": verification,
        "reason": reason,
    }
    return interpretation


def generate_interpretation(report_data: dict[str, Any], *, preferred_model: str | None = None) -> str:
    """Generate and verify interpretation claims against persisted report tool runs."""
    if not is_configured():
        return _record_interpretation(
            report_data,
            FIXED_INTERPRETATION,
            status="not_generated",
            attempts=0,
            sources={},
            reason="Gemini chưa được cấu hình; dùng đoạn diễn giải cố định không có số liệu.",
        )

    seu = report_data.get("seu_analysis", {})
    enpi = report_data.get("enpi_analysis", {}).get("result", {})
    action_plan = report_data.get("action_plan", {})
    try:
        sources = _stored_interpretation_sources(report_data)
    except (db.StorageError, sqlite3.Error, OSError, ValueError, TypeError) as exc:
        return _record_interpretation(
            report_data,
            FIXED_INTERPRETATION,
            status="unverified",
            attempts=0,
            sources={},
            reason=f"Không đọc được run nguồn từ cơ sở dữ liệu: {exc}",
        )

    source_ids = sorted(sources)
    facts = {
        "run_ids": source_ids,
        "seu_available": bool(seu.get("items")),
        "enpi_intensity_available": enpi.get("kwh_per_ton") is not None,
        "enpi_regression_available": enpi.get("r2") is not None,
        "approved_opportunities": bool(action_plan.get("approved")),
        "pending_opportunities": bool(action_plan.get("waiting_for_approval")),
    }
    prompt = (
        "Chỉ dựa trên JSON được cung cấp. Không tính, suy đoán, khuyến nghị thêm, "
        "hoặc đưa số liệu vào diễn giải. Viết một đoạn tiếng Việt ngắn, định tính. "
        "Gắn trích dẫn [run_id: N] hợp lệ vào mỗi câu; chỉ dùng run_id trong danh sách.\n\n"
        + json.dumps(facts, ensure_ascii=False, allow_nan=False)
    )
    attempts = 0
    verification: dict[str, Any] | None = None
    interpretation = ""
    try:
        client = create_client()
        for repair in range(3):
            contents = prompt
            if repair:
                contents = (
                    "Sửa đoạn diễn giải dưới đây theo kết quả kiểm chứng. Loại bỏ số liệu sai hoặc "
                    "không có nguồn; không thêm con số mới. Chỉ dùng các run_id hợp lệ đã liệt kê. "
                    "Đặt [run_id: N] ở cuối mỗi câu. Trả về đúng một đoạn tiếng Việt.\n\n"
                    + json.dumps(
                        {
                            "previous_interpretation": interpretation,
                            "verification_issues": verification,
                            "valid_run_ids": source_ids,
                        },
                        ensure_ascii=False,
                        allow_nan=False,
                    )
                )
            response = generate_content(
                client,
                preferred_model=preferred_model,
                contents=contents,
                config=GenerationConfig(
                    system_instruction=(
                        "Bạn viết diễn giải cho báo cáo kiểm toán năng lượng. "
                        "Chỉ dùng dữ liệu và run_id được cung cấp; không tự tạo số liệu "
                        "hoặc nguồn. Trích dẫn là bắt buộc."
                    ),
                    max_output_tokens=600,
                ),
            )
            attempts += 1
            interpretation = (response.text or "").strip()
            verification = verify_results(interpretation, sources)
            if verification.get("verified"):
                return _record_interpretation(
                    report_data,
                    interpretation,
                    status="verified",
                    attempts=attempts,
                    sources=sources,
                    verification=verification,
                )
    except (RuntimeError, ValueError, db.StorageError, sqlite3.Error, OSError) as exc:
        return _record_interpretation(
            report_data,
            FIXED_INTERPRETATION,
            status="unverified",
            attempts=attempts,
            sources=sources,
            verification=verification,
            reason=f"Gemini không hoàn tất được diễn giải đã kiểm chứng: {exc}",
        )

    return _record_interpretation(
        report_data,
        interpretation or FIXED_INTERPRETATION,
        status="unverified",
        attempts=attempts,
        sources=sources,
        verification=verification,
        reason="Gemini chưa sửa được mọi số liệu hoặc trích dẫn sau 2 lần thử lại.",
    )


@dataclass
class _Table:
    headers: list[str]
    rows: list[list[str]]


_ReportBlock = str | list[str] | _Table


def _format_number(value: Any, decimals: int = 2) -> str:
    """Định dạng giá trị đo và giá trị thiếu."""
    if value is None:
        return "—"
    return f"{float(value):,.{decimals}f}"


def _format_percent(value: float | None) -> str:
    """Hiển thị tỷ trọng từ tỷ lệ đã tính."""
    return "—" if value is None else f"{value:.2%}"


def audit_summary_rows(audit: dict[str, Any]) -> list[tuple[str, float, int]]:
    """Tạo các dòng có đơn vị và số bản ghi dùng tính cho bảng kiểm toán."""
    labels = {
        "operating_hours": "Giờ vận hành (h)",
        "peak_demand_kw": "Công suất cực đại (kW)",
        "power_factor_mean": "Hệ số công suất trung bình",
        "steam_t": "Sản lượng hơi (tấn)",
        "energy_cost_vnd": "Chi phí năng lượng từ tệp (VNĐ)",
        "scope1_tco2e": "Scope 1 từ tệp (tCO₂e)",
        "scope2_tco2e": "Scope 2 từ tệp (tCO₂e)",
        "total_emissions_tco2e": "Tổng phát thải từ tệp (tCO₂e)",
    }
    rows = [
        (label, audit[field]["value"], audit[field]["rows"])
        for field, label in labels.items()
        if field in audit and audit[field].get("value") is not None
    ]
    for fuel, item in audit.get("boiler_fuel_kg_by_type", {}).items():
        if item.get("value") is not None:
            rows.append((f"Nhiên liệu lò hơi {fuel} (kg)", item["value"], item["rows"]))
    if eui := audit.get("building_eui"):
        rows.extend((
            ("Diện tích sàn (m²)", eui["floor_area_m2"], eui["paired_rows"]),
            ("Cường độ điện tòa nhà trong kỳ (kWh/m²)", eui["kwh_per_m2"], eui["paired_rows"]),
        ))
    if chiller := audit.get("chiller"):
        rows.extend((
            ("Tải lạnh chiller ghép với số điện (RTh)", chiller["cooling_load_rth"], chiller["paired_rows"]),
            ("Suất điện chiller (kW/RT)", chiller["kw_per_rt"], chiller["paired_rows"]),
            ("COP chiller", chiller["cop"], chiller["paired_rows"]),
        ))
    return rows


def _baseline_report_blocks(baseline_run: dict[str, Any]) -> list[_ReportBlock]:
    """Trình bày đường cơ sở từ đúng kết quả đã lưu."""
    args = baseline_run["args"]
    result = baseline_run["result"]
    blocks: list[_ReportBlock] = [f"Lần tính đường cơ sở {baseline_run['run_id']}"]
    if "error" in result:
        blocks.append(result["error"])
        return blocks

    scope = ", ".join(result.get("meter_columns", [args["energy_col"]]))
    model = result["model"]
    unit = {"hourly": "giờ", "shift": "ca"}.get(args.get("granularity"), "ngày")
    drivers = ", ".join(
        "Nhiệt độ ngoài trời" if driver == "temp_c" else BASELINE_DRIVER_LABELS.get(driver, driver)
        for driver in model.get("drivers", args["drivers"])
    )
    blocks.append(f"Cột điện đo · {scope}. Biến hồi quy · {drivers}.")
    coverage_rows = [
        [
            label, period["start_date"], period["end_date"],
            _format_number(period["expected_rows"], 0),
            _format_number(period["eligible_rows"], 0),
            _format_number(period["coverage_pct"]),
        ]
        for label, period in (("Cơ sở", result["baseline"]), ("Báo cáo", result["reporting"]))
    ]
    blocks.append(_Table(
        ["Kỳ", "Bắt đầu", "Kết thúc", f"Số {unit}", f"{unit.title()} dùng", "Độ phủ (%)"], coverage_rows
    ))
    summary = result["summary"]
    blocks.append(_Table(
        ["Chỉ số", "Giá trị"],
        [
            [f"Điện đo trên các {unit} so sánh (kWh)", _format_number(summary["actual_kwh"])],
            ["Điện cơ sở đã chuẩn hóa (kWh)", _format_number(summary["expected_kwh"])],
            ["Chênh lệch ước tính (kWh)", _format_number(summary["savings_kwh"])],
            ["Chênh lệch ước tính (%)", _format_number(summary["savings_pct"])],
            ["R² trong mẫu", _format_number(model["r2"], 4)],
            ["R² hiệu chỉnh", _format_number(model["adjusted_r2"], 4)],
            ["CV(RMSE) (%)", _format_number(model["cvrmse_pct"])],
            ["NMBE (%)", _format_number(model["nmbe_pct"])],
        ],
    ))
    if check := result.get("ashrae14_check"):
        uncertainty = result["uncertainty"]
        status = "Đạt" if check["passed"] else "Không đạt"
        granularity = {"daily": "Ngày", "monthly": "Tháng", "hourly": "Giờ", "shift": "Ngày đủ ca"}[check["granularity"]]
        criterion = "Ngưỡng ngày của dự án" if check["granularity"] in ("daily", "shift") else "Ngưỡng ASHRAE 14 của dự án"
        blocks.append(_Table(
            ["Đánh giá M&V", "Giá trị"],
            [
                ["Mô hình đã chọn", model["method"]],
                [criterion, f"{status} · {granularity}"],
                ["CV(RMSE) dùng kiểm tra (%)", _format_number(check["cvrmse_pct"])],
                ["NMBE dùng kiểm tra (%)", _format_number(check["nmbe_pct"])],
                ["Điều chỉnh phi thường lệ (kWh)", _format_number(result["nra_total_kwh"])],
                [f"FSU theo {unit} ở 90% (%)", _format_number(uncertainty["fsu_90_pct"])],
                [f"FSU theo {unit} ở 95% (%)", _format_number(uncertainty["fsu_95_pct"])],
            ],
        ))
        if adjustments := result.get("non_routine_adjustments"):
            blocks.append(_Table(
                ["Từ ngày", "Đến ngày", "kWh/ngày", "Ngày áp dụng", "Lý do"],
                [
                    [entry["start_date"], entry["end_date"], _format_number(entry["delta_kwh_per_day"]),
                     str(entry["applied_days"]), entry["reason"]]
                    for entry in adjustments
                ],
            ))
    blocks.extend(result.get("assumptions", []))
    blocks.extend(result.get("warnings", []))
    return blocks


def _energy_balance_report_blocks(balance_run: dict[str, Any]) -> list[_ReportBlock]:
    """Tạo các khối tóm tắt cân bằng năng lượng GJ/TOE và hiệu suất thiết bị."""
    result = balance_run.get("result", {})
    blocks: list[_ReportBlock] = [f"Lần tính cân bằng năng lượng {balance_run.get('run_id', '—')}"]
    if not result.get("available"):
        blocks.append(result.get("reason") or "Chưa đủ dữ liệu cân bằng năng lượng.")
        return blocks

    summary = [
        (f"Năng lượng đầu vào {_format_number(result.get('total_input_gj'))} GJ "
         f"({_format_number(result.get('total_input_toe'), 3)} TOE)"),
        (f"Hiệu suất lò hơi {_format_number(result.get('boiler_efficiency_pct'))}% "
         f"({result.get('boiler_paired_rows', 0)} bản ghi ghép cặp)"),
        f"Chiller {_format_number(result.get('chiller_kw_per_rt'), 3)} kW/RT · "
        f"COP {_format_number(result.get('chiller_cop'))}"
        + (f" ({result['chiller_rating']})" if result.get("chiller_rating") else ""),
    ]
    blocks.append(summary)
    if rows := result.get("seu_breakdown"):
        blocks.append(
            _Table(
                ["Hạng mục", "GJ", "TOE", "Tỷ trọng (%)", "SEU"],
                [
                    [
                        str(row.get("use", "—")),
                        _format_number(row.get("gj")),
                        _format_number(row.get("toe"), 3),
                        _format_number(row.get("share_pct")),
                        "Có" if row.get("is_seu") else "Không",
                    ]
                    for row in rows
                ],
            )
        )
    outputs = [
        [label, _format_number(item.get("gj")), _format_number(item.get("toe"), 3)]
        for key, label in (("steam", "Hơi"), ("cooling", "Lạnh"))
        if (item := (result.get("outputs") or {}).get(key)) and item.get("rows")
    ]
    if outputs:
        blocks.append(_Table(["Đầu ra hữu ích", "GJ", "TOE"], outputs))
    for warning in result.get("warnings", []):
        blocks.append(f"Lưu ý: {warning}")
    return blocks


def _tariff_report_blocks(tariff_run: dict[str, Any]) -> list[_ReportBlock]:
    """Tạo các khối tóm tắt chi phí TOU, hệ số phụ tải và chất lượng điện."""
    result = tariff_run.get("result", {})
    blocks: list[_ReportBlock] = [f"Lần tính biểu giá & chất lượng điện {tariff_run.get('run_id', '—')}"]
    if not result.get("available"):
        blocks.append(result.get("reason") or "Chưa đủ dữ liệu biểu giá và chất lượng điện.")
        return blocks

    period_labels = {"peak": "Cao điểm", "normal": "Bình thường", "off_peak": "Thấp điểm"}
    summary = [
        (f"Chi phí TOU ước tính {_format_number(result.get('estimated_cost_vnd'), 0)} VNĐ "
         f"(cao điểm {_format_number(result.get('peak_share_pct'))}%)"),
        f"Tiết kiệm ước tính khi dịch tải {_format_number(result.get('shift_savings_vnd'), 0)} VNĐ",
        (f"Công suất đỉnh {_format_number(result.get('peak_demand_kw'))} kW · "
         f"Hệ số phụ tải {_format_number(result.get('load_factor'), 3)} · "
         f"cos φ trung bình {_format_number(result.get('mean_power_factor'), 3)}"),
    ]
    if result.get("pf_rows"):
        summary.append(
            f"cos φ dưới ngưỡng tại {result.get('low_pf_records', 0)} bản ghi · "
            f"Tiền phản kháng ước tính {_format_number(result.get('reactive_penalty_vnd'), 0)} VNĐ · "
            f"Dung lượng bù sơ bộ {_format_number(result.get('compensation_kvar'))} kVAr"
        )
    blocks.append(summary)
    if tou_rows := result.get("tou"):
        blocks.append(
            _Table(
                ["Khung giờ", "Bản ghi", "kWh", "VNĐ/kWh", "Chi phí ước tính (VNĐ)"],
                [
                    [
                        period_labels.get(row.get("period", ""), str(row.get("period", "—"))),
                        str(row.get("rows", 0)),
                        _format_number(row.get("kwh")),
                        _format_number(row.get("rate_vnd_per_kwh"), 0),
                        _format_number(row.get("cost_vnd"), 0),
                    ]
                    for row in tou_rows
                ],
            )
        )
    for warning in result.get("warnings", []):
        blocks.append(f"Lưu ý: {warning}")
    return blocks


def _report_sections(
    report_data: dict[str, Any], interpretation: str
) -> list[tuple[str, list[_ReportBlock]]]:
    """Tạo các mục và bảng dùng chung cho bản Markdown và Word."""
    metadata = report_data.get("metadata", {})
    scope_rows = [
        ["Thời điểm tạo (UTC)", metadata.get("generated_at_utc") or "—"],
        ["Tệp nguồn", metadata.get("source_file") or "—"],
        ["Từ ngày", metadata.get("date_start") or "—"],
        ["Đến ngày", metadata.get("date_end") or "—"],
        ["Số dòng dữ liệu", _format_number(metadata.get("rows"), 0)],
        ["Dòng có thời gian hợp lệ", _format_number(metadata.get("valid_timestamp_rows"), 0)],
        ["Tổng điện năng sau xử lý (kWh)", _format_number(metadata.get("total_kwh"))],
    ]
    if metadata.get("source_sheet"):
        scope_rows.insert(2, ["Trang tính", metadata["source_sheet"]])
    if metadata.get("source_sha256"):
        scope_rows.append(["SHA-256 tệp nguồn", metadata["source_sha256"]])
    if metadata.get("total_source") == "metered_total":
        scope_rows.append(["Nguồn điện tổng", "Công tơ tổng trong tệp"])
    elif metadata.get("total_source") == "submeter_sum":
        scope_rows.append(["Nguồn điện tổng", "Tổng các phụ tải có số đo"])
    if reconciliation := metadata.get("energy_reconciliation"):
        scope_rows.extend((
            ["Dòng đối chiếu có đủ số liệu", str(reconciliation["paired_rows"])],
            ["Điện tổng trừ tổng phụ tải trên các dòng đối chiếu (kWh)",
             _format_number(reconciliation["residual_kwh"])],
        ))
    interval_quality = metadata.get("interval_quality", {})
    if interval_quality.get("duplicate_rows_removed"):
        scope_rows.append(["Dòng lặp đã bỏ", str(interval_quality["duplicate_rows_removed"])])
    if interval_quality.get("conflicting_timestamp_rows"):
        scope_rows.append(["Dòng có thời điểm mâu thuẫn", str(interval_quality["conflicting_timestamp_rows"])])

    summary = report_data["executive_summary"]
    quality_rows = [
        [
            column,
            str(values.get("removed", 0)),
            str(values.get("interpolated", 0)),
            str(values.get("missing", 0)),
        ]
        for column, values in summary.get("data_quality", {}).items()
    ]
    summary_blocks: list[_ReportBlock] = [
        interpretation,
        f"Lần kiểm tra chất lượng dữ liệu {summary.get('quality_run_id', '—')}",
        _Table(["Cột điện", "Giá trị bị loại", "Giá trị nội suy", "Còn thiếu"], quality_rows),
    ]
    verification = report_data.get("interpretation_verification", {})
    if verification:
        verification_labels = {
            "verified": "Đã kiểm chứng",
            "unverified": "Chưa kiểm chứng",
            "not_generated": "Không dùng Gemini",
        }
        label = verification_labels.get(verification.get("status"), "Chưa có trạng thái")
        reason = f" · {verification['reason']}" if verification.get("reason") else ""
        summary_blocks.insert(
            1,
            f"Kiểm chứng số liệu diễn giải: {label} · "
            f"{verification.get('attempts', 0)} lượt Gemini · "
            f"run_id: {', '.join(map(str, verification.get('source_run_ids', []))) or '—'}{reason}",
        )

    seu = report_data["seu_analysis"]
    seu_blocks: list[_ReportBlock] = [
        f"Lần tính SEU {seu.get('run_id', '—')} · Ngưỡng tích lũy {_format_percent(seu.get('threshold'))}",
        "Tỷ trọng dùng tổng điện của các phụ tải có số đo làm mẫu số.",
    ]
    if seu.get("error"):
        seu_blocks.append(seu["error"])
    else:
        seu_rows = [
            [
                item["item"],
                _format_number(item["kwh"]),
                _format_percent(item["share"]),
                _format_percent(item["cum"]),
                "Có" if item["is_seu"] else "Không",
            ]
            for item in seu.get("items", [])
        ]
        seu_blocks.append(_Table(["Hạng mục", "kWh", "Tỷ trọng", "Tích lũy", "SEU"], seu_rows))

    enpi_section = report_data["enpi_analysis"]
    enpi = enpi_section.get("result", {})
    enpi_blocks: list[_ReportBlock] = [f"Lần tính EnPI {enpi_section.get('run_id', '—')}"]
    if drivers := enpi_section.get("drivers"):
        labels = {"production_t": "Sản lượng (tấn)", "cdd": "CDD"}
        enpi_blocks.append("Biến hồi quy · " + ", ".join(labels.get(driver, driver) for driver in drivers))
    if enpi.get("error"):
        enpi_blocks.append(enpi["error"])
    else:
        metrics = [
            f"Suất tiêu hao tổng thể (kWh/tấn) {_format_number(enpi.get('kwh_per_ton'))}",
            f"R² {_format_number(enpi.get('r2'), 4)}",
        ]
        if enpi.get("intensity_rows") is not None:
            metrics.append(f"Số dòng tính suất tiêu hao {enpi['intensity_rows']}")
        if enpi.get("regression_rows") is not None:
            metrics.append(f"Số dòng đủ dữ liệu hồi quy {enpi['regression_rows']}")
        enpi_blocks.append(metrics)
        if enpi.get("regression_note"):
            enpi_blocks.append(enpi["regression_note"])
        coefficients = enpi.get("coefficients", {})
        if coefficients:
            enpi_blocks.append(
                _Table(
                    ["Hệ số hồi quy", "Giá trị"],
                    [[name, _format_number(value)] for name, value in coefficients.items()],
                )
            )
        enpi_blocks.append(
            _Table(
                ["Tháng", "kWh/tấn"],
                [
                    [month, _format_number(value)]
                    for month, value in enpi.get("monthly_kwh_per_ton", {}).items()
                ],
            )
        )

    action_plan_ctx = _resolved_action_plan_context(report_data)
    action_blocks: list[_ReportBlock] = []
    if action_plan_ctx.get("error"):
        action_blocks.append(action_plan_ctx["error"])
    else:
        approved_rows = [
            [
                item["name"],
                _format_number(item.get("saved_kwh")),
                _format_number(item.get("saved_vnd"), 0),
                _format_number(item.get("co2_tonnes")),
                _format_number(item.get("roi_pct")),
                _format_number(item.get("payback_months")),
            ]
            for item in action_plan_ctx.get("approved", [])
        ]
        action_blocks.extend(
            [
                "Cơ hội đã duyệt · Các giá trị trong bảng là ước tính theo giả định.",
                _Table(
                    ["Cơ hội", "kWh/năm", "VNĐ/năm", "tCO₂/năm", "ROI (%)", "Hoàn vốn (tháng)"],
                    approved_rows,
                ),
            ]
        )
        for tier in action_plan_ctx.get("tiers", []):
            if tier["items"]:
                action_blocks.append(f"{tier['label']} ({tier['description']})")
                action_blocks.append(
                    _Table(
                        ["Cơ hội", "Kiểm định", "CAPEX (VNĐ)", "kWh/năm", "VNĐ/năm", "Hoàn vốn (năm)", "Trạng thái", "Cảnh báo"],
                        [
                            [
                                item["name"],
                                item["sanity_status"],
                                item["capex_vnd"],
                                item["saved_kwh"],
                                item["saved_vnd"],
                                item["payback_years"],
                                item["status"],
                                item["warning_note"] or "—",
                            ]
                            for item in tier["items"]
                        ],
                    )
                )
        if action_plan_ctx.get("excluded_blocked"):
            action_blocks.append("Giải pháp đã loại trừ theo kiểm định kỹ thuật:")
            action_blocks.append(
                _Table(
                    ["Giải pháp bị loại trừ", "Mã quy tắc", "Lý do loại trừ"],
                    [
                        [item["name"], item["rule_ids_text"], item["reasons_text"]]
                        for item in action_plan_ctx["excluded_blocked"]
                    ],
                )
            )
        review_rows = [
            [item["name"], status]
            for key, status in (("waiting_for_approval", "Chờ duyệt"), ("rejected", "Đã từ chối"))
            for item in action_plan_ctx.get(key, [])
        ]
        if review_rows:
            action_blocks.append(_Table(["Cơ hội", "Trạng thái"], review_rows))

    equipment_ctx = _resolved_equipment_context(report_data)
    equipment_blocks: list[_ReportBlock] = []
    if equipment_ctx["available"]:
        equipment_blocks.append(
            f"Số thiết bị: {equipment_ctx['asset_count']} · Tổng công suất lắp đặt: "
            f"{equipment_ctx['total_installed_kw']} kW · Hệ số tải tổng thể: "
            f"{equipment_ctx['overall_load_factor_pct']}% · Động cơ chưa có VFD: "
            f"{equipment_ctx['motors_without_vfd_count']} ({equipment_ctx['motors_without_vfd_kw']} kW)."
        )
        equipment_blocks.append(
            _Table(
                ["Mã TB", "Tên thiết bị", "Nhóm", "Công suất (kW)", "VFD", "Giờ vận hành/năm", "Ghi chú"],
                [
                    [
                        row["asset_code"], row["name"], row["category"], row["rated_power_kw"],
                        row["has_vfd"], row["operating_hours_yr"], row["notes"],
                    ]
                    for row in equipment_ctx["rows"]
                ],
            )
        )
        equipment_blocks.extend(equipment_ctx["warnings"])
        if equipment_ctx["status_note"]:
            equipment_blocks.append(equipment_ctx["status_note"])
    else:
        equipment_blocks.append(equipment_ctx["status_note"])

    mv_ctx = _resolved_mv_context(report_data)
    mv_blocks: list[_ReportBlock] = [
        _Table(
            ["Thông số M&V (ISO 50015)", "Giá trị"],
            [
                ["Tùy chọn IPMVP", mv_ctx["ipmvp_label"]],
                ["Ranh giới đo kiểm", mv_ctx["measurement_boundary"]],
                ["Phương trình đường cơ sở", mv_ctx["baseline_equation"]],
                ["Biến dẫn động", mv_ctx["drivers_text"]],
                ["CV(RMSE) (%)", mv_ctx["cvrmse_pct"]],
                ["NMBE (%)", mv_ctx["nmbe_pct"]],
                ["FSU_model (%)", mv_ctx["fsu_model_pct"]],
                ["FSU_meter (%)", mv_ctx["fsu_meter_pct"]],
                ["FSU_total (%)", mv_ctx["fsu_total_pct"]],
                ["Cấp chính xác đồng hồ (%)", mv_ctx["meter_accuracy_pct"]],
                ["Tổng điều chỉnh phi thường lệ NRA (kWh)", mv_ctx["nra_total_kwh"]],
            ],
        )
    ]
    if mv_ctx["nra_rows"]:
        mv_blocks.append(
            _Table(
                ["Từ ngày", "Đến ngày", "kWh/ngày", "Số ngày", "Lý do NRA"],
                [
                    [r["start_date"], r["end_date"], r["delta_kwh_per_day"], r["applied_days"], r["reason"]]
                    for r in mv_ctx["nra_rows"]
                ],
            )
        )
    if mv_ctx["status_note"]:
        mv_blocks.append(mv_ctx["status_note"])

    run_rows = [
        [str(run["run_id"]), run["tool"], run.get("ts", "—")]
        for run in report_data.get("tool_runs", [])
    ]
    if not run_rows:
        run_rows = [[str(run_id), "—", "—"] for run_id in report_data["run_ids"]]
    sections: list[tuple[str, list[_ReportBlock]]] = [
        ("Phạm vi phân tích", [_Table(["Thông tin", "Giá trị"], scope_rows)]),
        ("Tóm tắt điều hành", summary_blocks),
        ("Hiện trạng Danh mục Thiết bị Chính (ISO 50002)", equipment_blocks),
        ("Phân tích SEU", seu_blocks),
        ("Chỉ số hiệu suất năng lượng (EnPI)", enpi_blocks),
        ("Kế hoạch hành động", action_blocks),
        ("Phụ lục Kế hoạch M&V (ISO 50015)", mv_blocks),
        ("Giả định và hạn chế", [report_data["assumptions_and_limitations"]]),
        ("Run IDs", [_Table(["run_id", "Công cụ", "Thời điểm (UTC)"], run_rows)]),
    ]
    if baseline_run := report_data.get("energy_baseline"):
        sections.insert(4, (
            "Đường cơ sở năng lượng và chênh lệch ước tính",
            _baseline_report_blocks(baseline_run),
        ))
    extra_sections: list[tuple[str, list[_ReportBlock]]] = []
    if balance_run := report_data.get("energy_balance"):
        extra_sections.append(("Cân bằng năng lượng (GJ/TOE) và hiệu suất", _energy_balance_report_blocks(balance_run)))
    if tariff_run := report_data.get("tariff_power_quality"):
        extra_sections.append(("Biểu giá TOU và chất lượng điện", _tariff_report_blocks(tariff_run)))
    for offset, section in enumerate(extra_sections):
        sections.insert(4 + offset, section)
    audit_rows = audit_summary_rows(report_data.get("reported_audit", {}))
    if audit_rows:
        sections.insert(2, ("Vận hành, nhiệt và phát thải", [
            "Chi phí và phát thải tổng hợp từ các giá trị đã khai báo trong tệp.",
            _Table(["Chỉ số", "Giá trị", "Dòng dùng tính"], [
                [name, _format_number(value, 3), str(count)] for name, value, count in audit_rows
            ]),
        ]))
    return sections


def _document_text(value: str) -> str:
    """Làm phẳng dòng và bỏ ký tự điều khiển không hợp lệ trong Word."""
    xml_text = re.sub(r"[\x00-\x08\x0B\x0C\x0E-\x1F\uD800-\uDFFF\uFFFE\uFFFF]", "", value)
    return " ".join(xml_text.split())


def _markdown_text(value: str) -> str:
    """Giữ nội dung văn bản an toàn trong dòng và ô bảng Markdown."""
    return escape(_document_text(value), quote=False).replace("\\", "\\\\").replace("|", "\\|")


def _markdown_table(table: _Table) -> str:
    if not table.rows:
        return "Chưa có dữ liệu."

    rows = [table.headers, ["---"] * len(table.headers), *table.rows]
    return "\n".join("| " + " | ".join(map(_markdown_text, row)) + " |" for row in rows)


def render_markdown(report_data: dict[str, Any], interpretation: str) -> str:
    """Kết xuất báo cáo Markdown từ dữ liệu tổng hợp."""
    blocks = [f"# {REPORT_TITLE}"]
    for heading, section in _report_sections(report_data, interpretation):
        blocks.append(f"## {heading}")
        for block in section:
            if isinstance(block, _Table):
                blocks.append(_markdown_table(block))
            elif isinstance(block, list):
                blocks.append("\n".join(f"- {_markdown_text(line)}" for line in block))
            else:
                blocks.append(_markdown_text(block))
    return "\n\n".join(blocks) + "\n"


def _report_kpis(report_data: dict[str, Any]) -> list[dict[str, str]]:
    metadata = report_data.get("metadata", {})
    enpi = report_data.get("enpi_analysis", {}).get("result", {})
    return [
        {"label": "Tổng điện năng", "value": f"{_format_number(metadata.get('total_kwh'))} kWh"},
        {"label": "Số dòng", "value": _format_number(metadata.get("rows"), 0)},
        {"label": "EnPI", "value": f"{_format_number(enpi.get('kwh_per_ton'))} kWh/tấn"},
        {
            "label": "Ngưỡng SEU",
            "value": _format_percent(report_data.get("seu_analysis", {}).get("threshold")),
        },
    ]


_IPMVP_LABELS = {
    "option_a": "Option A — Đo thông số chính (Key Parameter Measurement)",
    "option_b": "Option B — Đo đếm cô lập thiết bị (Retrofit Isolation: All Parameters)",
    "option_c": "Option C — Toàn cơ sở (Whole Facility)",
}

_TIER_DEFINITIONS: tuple[tuple[str, str, str], ...] = (
    ("tier_1_no_cost", "Nhóm 1: Không tốn chi phí / Vận hành", "CAPEX = 0 VNĐ"),
    ("tier_2_low_cost", "Nhóm 2: Chi phí thấp", "CAPEX > 0 VNĐ và thời gian hoàn vốn < 1,5 năm"),
    ("tier_3_medium_long_term", "Nhóm 3: Đầu tư trung & dài hạn", "Thời gian hoàn vốn >= 1,5 năm"),
)


def _optional_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _format_baseline_equation(model: dict[str, Any]) -> str:
    coefficients = model.get("coefficients")
    if not isinstance(coefficients, dict) or not coefficients:
        return "Chưa xác định phương trình hồi quy."
    intercept = _optional_float(coefficients.get("intercept"))
    terms: list[str] = []
    if intercept is not None:
        terms.append(f"{intercept:,.2f}")
    for key, raw_coef in coefficients.items():
        if key == "intercept":
            continue
        coef = _optional_float(raw_coef)
        if coef is None:
            continue
        label = "Nhiệt độ ngoài trời" if key == "temp_c" else BASELINE_DRIVER_LABELS.get(key, key)
        sign = "+" if coef >= 0 else "-"
        terms.append(f"{sign} {abs(coef):,.4f} × {label}")
    equation = f"E_cơ_sở = {' '.join(terms)}" if terms else "Chưa xác định phương trình hồi quy."
    method = model.get("method")
    balance = model.get("balance_temp_c")
    extras: list[str] = []
    if method:
        extras.append(f"mô hình {method}")
    if isinstance(balance, dict) and balance:
        extras.append(f"nhiệt độ cân bằng {balance}")
    elif isinstance(balance, (int, float)) and not isinstance(balance, bool):
        extras.append(f"nhiệt độ cân bằng {balance:g}°C")
    return f"{equation} ({', '.join(extras)})" if extras else equation


def _build_equipment_inventory(
    equipment_assets: list[dict[str, Any]],
    util_run: dict[str, Any] | None,
) -> dict[str, Any]:
    util_result = util_run.get("result", {}) if isinstance(util_run, dict) else {}
    has_util_ok = isinstance(util_result, dict) and util_result.get("status") == "ok"
    total_installed = sum(float(item.get("rated_power_kw") or 0.0) for item in equipment_assets)
    assets = [
        {
            "asset_code": str(item.get("asset_code", "—")),
            "name": str(item.get("name", "—")),
            "category": str(item.get("category", "other")),
            "category_label": CATEGORY_LABELS_VI.get(
                str(item.get("category", "other")), str(item.get("category", "other"))
            ),
            "rated_power_kw": _optional_float(item.get("rated_power_kw")),
            "rated_capacity": _optional_float(item.get("rated_capacity")),
            "capacity_unit": item.get("capacity_unit"),
            "has_vfd": bool(item.get("has_vfd")),
            "efficiency_rated": _optional_float(item.get("efficiency_rated")),
            "operating_hours_yr": _optional_float(item.get("operating_hours_yr")),
            "install_year": item.get("install_year"),
            "notes": item.get("notes"),
        }
        for item in equipment_assets
    ]
    status_note: str | None = None
    if not assets:
        status_note = (
            "Dự án chưa nhập Danh mục Thiết bị Chính (equipment_assets). "
            "Mở trang Thiết bị để nạp dữ liệu mẫu hoặc nhập khảo sát hiện trường theo ISO 50002."
        )
    elif isinstance(util_result, dict) and util_result.get("error"):
        status_note = f"Chưa tính được đối chiếu phụ tải: {util_result['error']}"
    return {
        "available": bool(assets),
        "run_id": util_run.get("run_id") if isinstance(util_run, dict) else None,
        "asset_count": len(assets),
        "total_installed_kw": total_installed,
        "assets": assets,
        "utilization": util_result if has_util_ok else None,
        "status_note": status_note,
    }


def _build_mv_plan(
    config: dict[str, Any],
    baseline_run: dict[str, Any] | None,
    retrofit_run: dict[str, Any] | None,
) -> dict[str, Any]:
    baseline_result = baseline_run.get("result", {}) if isinstance(baseline_run, dict) else {}
    baseline_args = baseline_run.get("args", {}) if isinstance(baseline_run, dict) else {}
    retrofit_result = retrofit_run.get("result", {}) if isinstance(retrofit_run, dict) else {}
    has_baseline = isinstance(baseline_result, dict) and "model" in baseline_result and "error" not in baseline_result
    has_retrofit = isinstance(retrofit_result, dict) and "uncertainty" in retrofit_result and "error" not in retrofit_result

    configured_option = str(config.get("mv_option") or "option_c").strip().lower()
    if has_retrofit and (configured_option in ("option_a", "option_b") or not has_baseline):
        active_option = str(retrofit_result.get("ipmvp_option") or configured_option)
    else:
        active_option = configured_option if configured_option in _IPMVP_LABELS else "option_c"

    meter_accuracy_pct = _optional_float(config.get("meter_accuracy_pct"))
    if meter_accuracy_pct is None:
        meter_accuracy_pct = 1.0

    if active_option in ("option_a", "option_b") and has_retrofit:
        unc = retrofit_result.get("uncertainty", {})
        meter_accuracy_pct = _optional_float(unc.get("meter_accuracy_pct")) or meter_accuracy_pct
        if active_option == "option_a":
            equip = retrofit_result.get("equipment_name") or "Thiết bị đo thông số chính"
            hours = retrofit_result.get("stipulated_hours_yr")
            boundary = f"Cô lập thiết bị: {equip} · Giờ vận hành cố định: {_format_number(hours, 0)} giờ/năm"
            equation = (
                f"Tiết kiệm = ({_format_number(retrofit_result.get('baseline_power_kw'))} - "
                f"{_format_number(retrofit_result.get('post_power_kw'))}) kW × {_format_number(hours, 0)} giờ/năm"
            )
        else:
            b_period = retrofit_result.get("baseline", {})
            r_period = retrofit_result.get("reporting", {})
            boundary = (
                f"Công tơ nhánh: {retrofit_result.get('energy_col', '—')} · "
                f"Cơ sở {b_period.get('start_date', '—')} → {b_period.get('end_date', '—')} · "
                f"Báo cáo {r_period.get('start_date', '—')} → {r_period.get('end_date', '—')}"
            )
            equation = "Đo đếm trực tiếp trước/sau cải tạo quy đổi tương đương thời lượng (IPMVP Option B)."
        return {
            "ipmvp_option": active_option,
            "ipmvp_label": _IPMVP_LABELS.get(active_option, active_option.upper()),
            "has_mv_results": True,
            "run_id": retrofit_run.get("run_id") if isinstance(retrofit_run, dict) else None,
            "measurement_boundary": boundary,
            "baseline_equation": equation,
            "drivers": [],
            "meter_accuracy_pct": meter_accuracy_pct,
            "validation_metrics": {
                "cvrmse_pct": None,
                "nmbe_pct": None,
                "r2": None,
                "adjusted_r2": None,
                "ashrae_passed": None,
                "fsu_model_pct": _optional_float(unc.get("fsu_sample_pct")),
                "fsu_meter_pct": _optional_float(unc.get("fsu_meter_pct")),
                "fsu_total_pct": _optional_float(unc.get("fsu_total_pct")),
                "confidence_level_pct": (_optional_float(unc.get("confidence_level")) or 0.90) * 100.0,
                "statistically_significant_savings": None,
            },
            "nra_total_kwh": 0.0,
            "non_routine_adjustments": [],
            "status_note": None,
        }

    if has_baseline:
        model = baseline_result.get("model", {})
        check = baseline_result.get("ashrae14_check") or {}
        unc = baseline_result.get("uncertainty") or {}
        meter_accuracy_pct = _optional_float(unc.get("meter_accuracy_pct")) or meter_accuracy_pct
        b_period = baseline_result.get("baseline", {})
        r_period = baseline_result.get("reporting", {})
        meters = ", ".join(baseline_result.get("meter_columns") or [str(baseline_args.get("energy_col", "kwh_total"))])
        granularity = baseline_args.get("granularity") or check.get("granularity") or "daily"
        boundary = (
            f"Công tơ: {meters} ({granularity}) · "
            f"Kỳ cơ sở: {b_period.get('start_date', '—')} → {b_period.get('end_date', '—')} · "
            f"Kỳ báo cáo: {r_period.get('start_date', '—')} → {r_period.get('end_date', '—')}"
        )
        drivers = [
            "Nhiệt độ ngoài trời" if d == "temp_c" else BASELINE_DRIVER_LABELS.get(d, d)
            for d in model.get("drivers", baseline_args.get("drivers", []))
        ]
        fsu_model = _optional_float(unc.get("fsu_model_pct"))
        if fsu_model is None:
            fsu_model = _optional_float(unc.get("fsu_90_pct"))
        fsu_total = _optional_float(unc.get("fsu_total_pct"))
        if fsu_total is None:
            fsu_total = _optional_float(unc.get("fsu_total_90_pct"))
        return {
            "ipmvp_option": "option_c",
            "ipmvp_label": _IPMVP_LABELS["option_c"],
            "has_mv_results": True,
            "run_id": baseline_run.get("run_id") if isinstance(baseline_run, dict) else None,
            "measurement_boundary": boundary,
            "baseline_equation": _format_baseline_equation(model),
            "drivers": drivers,
            "meter_accuracy_pct": meter_accuracy_pct,
            "validation_metrics": {
                "cvrmse_pct": _optional_float(check.get("cvrmse_pct") if check else model.get("cvrmse_pct")),
                "nmbe_pct": _optional_float(check.get("nmbe_pct") if check else model.get("nmbe_pct")),
                "r2": _optional_float(model.get("r2")),
                "adjusted_r2": _optional_float(model.get("adjusted_r2")),
                "ashrae_passed": check.get("passed") if check else None,
                "fsu_model_pct": fsu_model,
                "fsu_meter_pct": _optional_float(unc.get("fsu_meter_pct")),
                "fsu_total_pct": fsu_total,
                "confidence_level_pct": (_optional_float(unc.get("confidence_level")) or 0.90) * 100.0,
                "statistically_significant_savings": baseline_result.get("statistically_significant_savings"),
            },
            "nra_total_kwh": _optional_float(baseline_result.get("nra_total_kwh")),
            "non_routine_adjustments": list(baseline_result.get("non_routine_adjustments") or []),
            "status_note": None,
        }

    return {
        "ipmvp_option": active_option,
        "ipmvp_label": _IPMVP_LABELS.get(active_option, active_option.upper()),
        "has_mv_results": False,
        "run_id": None,
        "measurement_boundary": "Chưa chạy phân tích đường cơ sở / M&V cho kỳ báo cáo.",
        "baseline_equation": "Chưa có phương trình đường cơ sở.",
        "drivers": [],
        "meter_accuracy_pct": meter_accuracy_pct,
        "validation_metrics": {
            "cvrmse_pct": None,
            "nmbe_pct": None,
            "r2": None,
            "adjusted_r2": None,
            "ashrae_passed": None,
            "fsu_model_pct": None,
            "fsu_meter_pct": None,
            "fsu_total_pct": None,
            "confidence_level_pct": 90.0,
            "statistically_significant_savings": None,
        },
        "nra_total_kwh": None,
        "non_routine_adjustments": [],
        "status_note": (
            "Chưa có kết quả M&V (Option A/B/C) trong phiên hiện tại. "
            "Hãy chạy Đường cơ sở năng lượng (Option C) hoặc Đo kiểm cô lập (Option A/B) trước khi xuất phụ lục đầy đủ."
        ),
    }


def _classify_ecm_tier(capex_vnd: float | None, payback_years: float | None) -> tuple[str, str]:
    capex = 0.0 if capex_vnd is None else capex_vnd
    if capex == 0.0:
        return _TIER_DEFINITIONS[0][0], _TIER_DEFINITIONS[0][1]
    if payback_years is not None and payback_years < 1.5:
        return _TIER_DEFINITIONS[1][0], _TIER_DEFINITIONS[1][1]
    return _TIER_DEFINITIONS[2][0], _TIER_DEFINITIONS[2][1]


def _build_action_plan_details(
    opportunities: list[dict[str, Any]],
    decisions: dict[str, str],
    error: str | None,
) -> dict[str, Any]:
    approved: list[dict[str, Any]] = []
    waiting: list[dict[str, str]] = []
    rejected: list[dict[str, str]] = []
    recommended: list[dict[str, Any]] = []
    excluded_blocked: list[dict[str, Any]] = []
    tier_buckets: dict[str, list[dict[str, Any]]] = {key: [] for key, _, _ in _TIER_DEFINITIONS}

    for item in opportunities:
        name = str(item.get("name", ""))
        sanity_status = str(item.get("sanity_status", "PASS")).upper()
        flags = [f for f in (item.get("sanity_flags") or ()) if isinstance(f, dict)]
        if sanity_status == "BLOCKED":
            excluded_blocked.append(
                {
                    "name": name,
                    "rule_ids": [str(f.get("rule_id", "SANITY")) for f in flags],
                    "reasons": [str(f.get("message", "Không đạt kiểm định kỹ thuật.")) for f in flags],
                    "capex_vnd": _optional_float(item.get("capex_vnd")),
                    "saved_kwh": _optional_float(item.get("saved_kwh")),
                    "saved_vnd": _optional_float(item.get("saved_vnd")),
                }
            )
            continue

        decision = decisions.get(name, "")
        if decision.casefold() == "approve":
            approved.append({**item, "status": "Approve"})
            decision_label = "Đã duyệt"
        elif decision.casefold() == "reject":
            rejected.append({"name": name, "status": "Reject"})
            decision_label = "Đã từ chối"
        else:
            waiting.append({"name": name, "status": "chờ duyệt"})
            decision_label = "Chờ duyệt"

        capex_vnd = _optional_float(item.get("capex_vnd"))
        payback_months = _optional_float(item.get("payback_months"))
        payback_years = (
            payback_months / 12.0
            if payback_months is not None
            else _optional_float(item.get("simple_payback_years"))
        )
        tier_key, tier_label = _classify_ecm_tier(capex_vnd, payback_years)
        warning_messages = [
            f"[{f.get('rule_id', 'SANITY')}] {f.get('message', '')}".strip()
            for f in flags
            if str(f.get("status", "")).upper() == "WARNING"
        ]
        enriched = {
            **item,
            "sanity_status": sanity_status,
            "sanity_warnings": warning_messages,
            "payback_years": payback_years,
            "tier_key": tier_key,
            "tier_label": tier_label,
            "decision_status": decision_label,
        }
        recommended.append(enriched)
        tier_buckets[tier_key].append(enriched)

    portfolio_summary = summarize_opportunity_portfolio(opportunities) if opportunities else {
        "recommended_saved_kwh": 0.0,
        "recommended_saved_vnd": 0.0,
        "recommended_npv_vnd": None,
        "pass_count": 0,
        "warning_count": 0,
        "blocked_count": 0,
        "excluded_blocked_names": [],
        "portfolio_sanity_flags": [],
        "portfolio_sanity_status": "PASS",
    }
    tiers = [
        {
            "key": key,
            "label": label,
            "description": desc,
            "items": tier_buckets[key],
        }
        for key, label, desc in _TIER_DEFINITIONS
    ]
    return {
        "approved": approved,
        "waiting_for_approval": waiting,
        "rejected": rejected,
        "recommended": recommended,
        "tiers": tiers,
        "excluded_blocked": excluded_blocked,
        "portfolio_sanity_flags": portfolio_summary.get("portfolio_sanity_flags", []),
        "summary": portfolio_summary,
        "error": error,
    }


def _resolved_equipment_context(report_data: dict[str, Any]) -> dict[str, Any]:
    inv = report_data.get("equipment_inventory")
    if not isinstance(inv, dict):
        return {
            "available": False,
            "run_id": "—",
            "asset_count": "0",
            "total_installed_kw": "0.00",
            "overall_load_factor_pct": "—",
            "peak_demand_ratio_pct": "—",
            "motors_without_vfd_count": "0",
            "motors_without_vfd_kw": "0.00",
            "underloaded": False,
            "overloaded_risk": False,
            "warnings": [],
            "status_note": (
                "Dự án chưa nhập Danh mục Thiết bị Chính (equipment_assets). "
                "Mở trang Thiết bị để nạp hoặc nhập dữ liệu thiết bị theo ISO 50002."
            ),
            "rows": [],
        }
    raw_util = inv.get("utilization")
    util: dict[str, Any] = raw_util if isinstance(raw_util, dict) else {}
    raw_flags = util.get("flags")
    flags: dict[str, Any] = raw_flags if isinstance(raw_flags, dict) else {}
    rows = [
        {
            "asset_code": _document_text(str(item.get("asset_code", "—"))),
            "name": _document_text(str(item.get("name", "—"))),
            "category": _document_text(str(item.get("category_label") or item.get("category", "—"))),
            "rated_power_kw": _format_number(item.get("rated_power_kw"), 1),
            "rated_capacity": (
                f"{_format_number(item.get('rated_capacity'), 1)} {item.get('capacity_unit') or ''}".strip()
                if item.get("rated_capacity") is not None
                else "—"
            ),
            "has_vfd": "Có" if item.get("has_vfd") else "Không",
            "operating_hours_yr": _format_number(item.get("operating_hours_yr"), 0),
            "notes": _document_text(str(item.get("notes") or "—")),
        }
        for item in inv.get("assets", [])
    ]
    return {
        "available": bool(inv.get("available")),
        "run_id": str(inv["run_id"]) if inv.get("run_id") is not None else "—",
        "asset_count": _format_number(inv.get("asset_count", len(rows)), 0),
        "total_installed_kw": _format_number(inv.get("total_installed_kw"), 1),
        "overall_load_factor_pct": _format_number(util.get("overall_load_factor_pct")),
        "peak_demand_ratio_pct": _format_number(util.get("peak_demand_ratio_pct")),
        "motors_without_vfd_count": str(util.get("motors_without_vfd_count", 0)),
        "motors_without_vfd_kw": _format_number(util.get("motors_without_vfd_kw"), 1),
        "underloaded": bool(flags.get("underloaded")),
        "overloaded_risk": bool(flags.get("overloaded_risk")),
        "warnings": [_document_text(str(w)) for w in (util.get("warnings") or [])],
        "status_note": _document_text(str(inv.get("status_note"))) if inv.get("status_note") else "",
        "rows": rows,
    }


def _resolved_mv_context(report_data: dict[str, Any]) -> dict[str, Any]:
    raw_mv = report_data.get("mv_plan")
    if not isinstance(raw_mv, dict) or (
        not raw_mv.get("has_mv_results")
        and (report_data.get("energy_baseline") or report_data.get("retrofit_isolation_mv"))
    ):
        raw_mv = _build_mv_plan(
            {},
            report_data.get("energy_baseline"),
            report_data.get("retrofit_isolation_mv"),
        )
    metrics = raw_mv.get("validation_metrics") or {}
    ashrae_passed = metrics.get("ashrae_passed")
    if ashrae_passed is True:
        ashrae_status = "Đạt chuẩn ASHRAE 14 / dự án"
    elif ashrae_passed is False:
        ashrae_status = "Không đạt ngưỡng kiểm định"
    else:
        ashrae_status = "—"
    sig = metrics.get("statistically_significant_savings")
    sig_text = "Có ý nghĩa thống kê" if sig is True else ("Chưa đạt ý nghĩa thống kê" if sig is False else "—")
    nra_rows = [
        {
            "start_date": str(entry.get("start_date", "—")),
            "end_date": str(entry.get("end_date", "—")),
            "delta_kwh_per_day": _format_number(entry.get("delta_kwh_per_day")),
            "applied_days": str(entry.get("applied_days", 0)),
            "reason": _document_text(str(entry.get("reason", "—"))),
        }
        for entry in (raw_mv.get("non_routine_adjustments") or [])
    ]
    return {
        "ipmvp_option": str(raw_mv.get("ipmvp_option", "option_c")),
        "ipmvp_label": _document_text(str(raw_mv.get("ipmvp_label", _IPMVP_LABELS["option_c"]))),
        "has_mv_results": bool(raw_mv.get("has_mv_results")),
        "run_id": str(raw_mv["run_id"]) if raw_mv.get("run_id") is not None else "—",
        "measurement_boundary": _document_text(str(raw_mv.get("measurement_boundary", "—"))),
        "baseline_equation": _document_text(str(raw_mv.get("baseline_equation", "—"))),
        "drivers_text": ", ".join(map(_document_text, raw_mv.get("drivers") or [])) or "—",
        "meter_accuracy_pct": _format_number(raw_mv.get("meter_accuracy_pct")),
        "cvrmse_pct": _format_number(metrics.get("cvrmse_pct")),
        "nmbe_pct": _format_number(metrics.get("nmbe_pct")),
        "r2": _format_number(metrics.get("r2"), 4),
        "adjusted_r2": _format_number(metrics.get("adjusted_r2"), 4),
        "ashrae_status": ashrae_status,
        "fsu_model_pct": _format_number(metrics.get("fsu_model_pct")),
        "fsu_meter_pct": _format_number(metrics.get("fsu_meter_pct")),
        "fsu_total_pct": _format_number(metrics.get("fsu_total_pct")),
        "confidence_level_pct": _format_number(metrics.get("confidence_level_pct"), 0),
        "significant_savings": sig_text,
        "nra_total_kwh": _format_number(raw_mv.get("nra_total_kwh")),
        "nra_rows": nra_rows,
        "status_note": _document_text(str(raw_mv.get("status_note"))) if raw_mv.get("status_note") else "",
    }


def _format_ecm_row(item: dict[str, Any], status_text: str) -> dict[str, str]:
    capex_val = _optional_float(item.get("capex_vnd"))
    payback_years = _optional_float(item.get("payback_years"))
    if payback_years is None:
        pb_months = _optional_float(item.get("payback_months"))
        payback_years = pb_months / 12.0 if pb_months is not None else _optional_float(item.get("simple_payback_years"))
    tier_key = str(item.get("tier_key") or "")
    tier_label = str(item.get("tier_label") or "")
    if not tier_label:
        tier_key, tier_label = _classify_ecm_tier(capex_val, payback_years)
    flags = [f for f in (item.get("sanity_flags") or ()) if isinstance(f, dict)]
    warnings = list(item.get("sanity_warnings") or [])
    if not warnings:
        warnings = [
            f"[{f.get('rule_id', 'SANITY')}] {f.get('message', '')}".strip()
            for f in flags
            if str(f.get("status", "")).upper() == "WARNING"
        ]
    return {
        "name": _document_text(str(item.get("name", "—"))),
        "method": _document_text(str(item.get("estimation_method", item.get("method", "—")))),
        "sanity_status": str(item.get("sanity_status", "PASS")).upper(),
        "warning_note": _document_text(" · ".join(warnings)) if warnings else "",
        "tier_key": tier_key,
        "tier_label": _document_text(tier_label),
        "capex_vnd": _format_number(capex_val, 0),
        "saved_kwh": _format_number(item.get("saved_kwh")),
        "saved_vnd": _format_number(item.get("saved_vnd"), 0),
        "co2_tonnes": _format_number(item.get("co2_tonnes")),
        "payback_years": _format_number(payback_years, 2),
        "status": status_text,
        "assumption": _document_text(str(item.get("assumption", ""))),
    }


def _resolved_action_plan_context(report_data: dict[str, Any]) -> dict[str, Any]:
    plan = report_data.get("action_plan", {})
    status_by_name = {
        str(item.get("name")): "Đã duyệt"
        for item in plan.get("approved", [])
    }
    status_by_name.update({str(item.get("name")): "Chờ duyệt" for item in plan.get("waiting_for_approval", [])})
    status_by_name.update({str(item.get("name")): "Đã từ chối" for item in plan.get("rejected", [])})

    raw_source: list[dict[str, Any]] = next(
        (
            run.get("result")
            for run in report_data.get("tool_runs", [])
            if run.get("tool") == "list_opportunities" and isinstance(run.get("result"), list)
        ),
        [],
    )
    if plan.get("recommended") is not None or plan.get("excluded_blocked") is not None:
        recommended = [
            _format_ecm_row(item, status_by_name.get(str(item.get("name")), "Chờ duyệt"))
            for item in plan.get("recommended", [])
        ]
        tiers = [
            {
                "key": tier["key"],
                "label": _document_text(str(tier["label"])),
                "description": _document_text(str(tier["description"])),
                "items": [
                    _format_ecm_row(item, status_by_name.get(str(item.get("name")), "Chờ duyệt"))
                    for item in tier.get("items", [])
                ],
            }
            for tier in plan.get("tiers", [])
        ]
        excluded_blocked = [
            {
                "name": _document_text(str(item.get("name", "—"))),
                "rule_ids_text": ", ".join(item.get("rule_ids") or ()) or "SANITY",
                "reasons_text": _document_text(" ".join(item.get("reasons") or ())) or "Bị loại trừ theo kiểm định kỹ thuật.",
            }
            for item in plan.get("excluded_blocked", [])
        ]
        portfolio_flags = [
            {
                "rule_id": str(f.get("rule_id", "PORTFOLIO")),
                "message": _document_text(str(f.get("message", ""))),
            }
            for f in (plan.get("portfolio_sanity_flags") or ())
            if isinstance(f, dict)
        ]
        summary = plan.get("summary") or {}
    else:
        rebuilt = _build_action_plan_details(
            list(raw_source),
            {
                name: ("Approve" if st == "Đã duyệt" else "Reject" if st == "Đã từ chối" else "")
                for name, st in status_by_name.items()
            },
            plan.get("error"),
        )
        recommended = [
            _format_ecm_row(item, status_by_name.get(str(item.get("name")), "Chờ duyệt"))
            for item in rebuilt["recommended"]
        ]
        tiers = [
            {
                "key": tier["key"],
                "label": _document_text(str(tier["label"])),
                "description": _document_text(str(tier["description"])),
                "items": [
                    _format_ecm_row(item, status_by_name.get(str(item.get("name")), "Chờ duyệt"))
                    for item in tier["items"]
                ],
            }
            for tier in rebuilt["tiers"]
        ]
        excluded_blocked = [
            {
                "name": _document_text(str(item.get("name", "—"))),
                "rule_ids_text": ", ".join(item.get("rule_ids") or ()) or "SANITY",
                "reasons_text": _document_text(" ".join(item.get("reasons") or ())) or "Bị loại trừ theo kiểm định kỹ thuật.",
            }
            for item in rebuilt["excluded_blocked"]
        ]
        portfolio_flags = [
            {
                "rule_id": str(f.get("rule_id", "PORTFOLIO")),
                "message": _document_text(str(f.get("message", ""))),
            }
            for f in rebuilt["portfolio_sanity_flags"]
            if isinstance(f, dict)
        ]
        summary = rebuilt["summary"]

    return {
        "approved": plan.get("approved", []),
        "waiting_for_approval": plan.get("waiting_for_approval", []),
        "rejected": plan.get("rejected", []),
        "error": plan.get("error"),
        "recommended": recommended,
        "tiers": tiers,
        "excluded_blocked": excluded_blocked,
        "portfolio_sanity_flags": portfolio_flags,
        "summary": {
            "pass_count": str(summary.get("pass_count", 0)),
            "warning_count": str(summary.get("warning_count", 0)),
            "blocked_count": str(summary.get("blocked_count", 0)),
            "recommended_saved_kwh": _format_number(summary.get("recommended_saved_kwh")),
            "recommended_saved_vnd": _format_number(summary.get("recommended_saved_vnd"), 0),
        },
    }


def _report_opportunities(report_data: dict[str, Any]) -> list[dict[str, str]]:
    return _resolved_action_plan_context(report_data)["recommended"]


def _report_seu_rows(report_data: dict[str, Any]) -> list[dict[str, str]]:
    return [
        {
            "item": _document_text(str(item.get("item", "—"))),
            "kwh": _format_number(item.get("kwh")),
            "share": _format_percent(item.get("share")),
            "cumulative": _format_percent(item.get("cum")),
            "is_seu": "Có" if item.get("is_seu") else "Không",
        }
        for item in report_data.get("seu_analysis", {}).get("items", [])
    ]


def _detail_sections(report_data: dict[str, Any], interpretation: str) -> list[dict[str, Any]]:
    omitted = {
        "Phạm vi phân tích", "Tóm tắt điều hành", "Hiện trạng Danh mục Thiết bị Chính (ISO 50002)",
        "Phân tích SEU", "Kế hoạch hành động", "Phụ lục Kế hoạch M&V (ISO 50015)",
        "Giả định và hạn chế", "Run IDs",
    }
    sections = []
    for heading, blocks in _report_sections(report_data, interpretation):
        if heading in omitted:
            continue
        paragraphs: list[str] = []
        for block in blocks:
            if isinstance(block, _Table):
                paragraphs.extend(
                    " · ".join(map(_document_text, row)) for row in [block.headers, *block.rows]
                )
            elif isinstance(block, list):
                paragraphs.extend(_document_text(str(item)) for item in block)
            else:
                paragraphs.append(_document_text(str(block)))
        sections.append({"heading": heading, "paragraphs": paragraphs})
    return sections


def _report_template_context(
    report_data: dict[str, Any], interpretation: str, *, store: dict[str, Any] | None = None
) -> dict[str, Any]:
    metadata = report_data.get("metadata", {})
    verification = report_data.get("interpretation_verification", {})
    verification_labels = {
        "verified": "Đã kiểm chứng",
        "unverified": "Chưa kiểm chứng",
        "not_generated": "Không dùng Gemini",
    }
    logo: Any = ""
    logo_path = (store or {}).get("report_logo_path")
    if logo_path:
        path = Path(str(logo_path))
        if path.is_file():
            template = DocxTemplate(str(REPORT_DOCX_TEMPLATE))
            logo = InlineImage(template, str(path), width=Mm(32))
        else:
            template = None
    else:
        template = None

    action_ctx = _resolved_action_plan_context(report_data)
    equipment_ctx = _resolved_equipment_context(report_data)
    mv_ctx = _resolved_mv_context(report_data)
    context = {
        "title": REPORT_TITLE,
        "project_name": _document_text(str(metadata.get("project_name") or "Dự án")),
        "project_id": _document_text(str(metadata.get("project_id") or "—")),
        "date_start": _document_text(str(metadata.get("date_start") or "—")),
        "date_end": _document_text(str(metadata.get("date_end") or "—")),
        "generated_at": _document_text(str(metadata.get("generated_at_utc") or "—")),
        "source_file": _document_text(str(metadata.get("source_file") or "—")),
        "source_sheet": _document_text(str(metadata.get("source_sheet") or "—")),
        "source_sha256": _document_text(str(metadata.get("source_sha256") or "—")),
        "interpretation": _document_text(interpretation),
        "verification_status": verification_labels.get(verification.get("status"), "Chưa có trạng thái"),
        "verification_attempts": str(verification.get("attempts", 0)),
        "verification_run_ids": ", ".join(map(str, verification.get("source_run_ids", []))) or "—",
        "verification_reason": _document_text(str(verification.get("reason") or "")),
        "kpis": _report_kpis(report_data),
        "seu_rows": _report_seu_rows(report_data),
        "opportunities": action_ctx["recommended"],
        "opportunity_tiers": action_ctx["tiers"],
        "excluded_opportunities": action_ctx["excluded_blocked"],
        "portfolio_sanity_flags": action_ctx["portfolio_sanity_flags"],
        "action_plan_summary": action_ctx["summary"],
        "equipment_summary": equipment_ctx,
        "equipment_rows": equipment_ctx["rows"],
        "mv_plan": mv_ctx,
        "assumptions": [
            _document_text(str(item)) for item in report_data.get("assumptions_and_limitations", [])
        ],
        "details": _detail_sections(report_data, interpretation),
        "run_ids": [str(run_id) for run_id in report_data.get("run_ids", [])],
        "logo": logo,
    }
    if template is not None:
        context["_template"] = template
    return context


def render_docx(
    report_data: dict[str, Any], interpretation: str, store: dict[str, Any] | None = None
) -> bytes:
    """Render the editable Word template with docxtpl and report context."""
    context = _report_template_context(report_data, interpretation, store=store)
    template = context.pop("_template", None) or DocxTemplate(str(REPORT_DOCX_TEMPLATE))
    template.render(context, autoescape=True)
    template.core_properties.title = REPORT_TITLE
    template.core_properties.language = "vi-VN"
    generated_at_utc = report_data.get("metadata", {}).get("generated_at_utc")
    if generated_at_utc:
        generated_at = datetime.fromisoformat(generated_at_utc)
        template.core_properties.created = generated_at
        template.core_properties.modified = generated_at
    buffer = BytesIO()
    template.save(buffer)
    return buffer.getvalue()


def _report_plotly_figures(report_data: dict[str, Any], store: dict[str, Any]) -> dict[str, go.Figure]:
    figures: dict[str, go.Figure] = {}
    seu_items = report_data.get("seu_analysis", {}).get("items", [])
    if seu_items:
        from plotly.subplots import make_subplots

        figure = make_subplots(specs=[[{"secondary_y": True}]])
        names = [str(item.get("item", "—")) for item in seu_items]
        figure.add_bar(x=names, y=[item.get("kwh", 0) for item in seu_items], name="Điện năng (kWh)")
        figure.add_scatter(
            x=names,
            y=[100 * float(item.get("cum", 0)) for item in seu_items],
            name="Tích lũy (%)",
            mode="lines+markers",
            secondary_y=True,
        )
        figure.update_yaxes(title_text="kWh", secondary_y=False)
        figure.update_yaxes(title_text="Tích lũy (%)", range=[0, 100], secondary_y=True)
        figure.update_layout(title="Pareto SEU", template="plotly_white", legend_orientation="h")
        figures["seu"] = figure

    balance = report_data.get("energy_balance", {}).get("result", {})
    breakdown = balance.get("seu_breakdown", []) if balance.get("available") else []
    if breakdown:
        figure = go.Figure(
            go.Bar(
                x=[str(item.get("use", "—")) for item in breakdown],
                y=[item.get("gj", 0) for item in breakdown],
                marker_color="#148a79",
            )
        )
        figure.update_layout(title="Cân bằng năng lượng theo hạng mục", yaxis_title="GJ", template="plotly_white")
        figures["energy_balance"] = figure

    baseline = report_data.get("energy_baseline", {}).get("result", {})
    if not baseline:
        baseline = store.get("analysis_results", {}).get("energy_baseline", {}).get("result", {})
    baseline_summary = baseline.get("summary", {}) if "error" not in baseline else {}
    if baseline_summary.get("actual_kwh") is not None and baseline_summary.get("expected_kwh") is not None:
        figure = go.Figure(
            go.Bar(
                x=["Điện đo", "Đường cơ sở chuẩn hóa"],
                y=[baseline_summary["actual_kwh"], baseline_summary["expected_kwh"]],
                marker_color=["#148a79", "#e89b3c"],
            )
        )
        figure.update_layout(title="M&V · điện đo và đường cơ sở", yaxis_title="kWh", template="plotly_white")
        figures["baseline"] = figure
    return figures


def _plotly_svg_data_uri(figure: go.Figure) -> str:
    try:
        svg = figure.to_image(format="svg", width=1200, height=620, scale=1)
    except Exception as exc:
        raise RuntimeError(
            "Không thể kết xuất biểu đồ bằng Kaleido. Cài Chrome/Chromium và thử xuất PDF lại."
        ) from exc
    return "data:image/svg+xml;base64," + base64.b64encode(svg).decode("ascii")


def _html_sections(report_data: dict[str, Any], interpretation: str) -> list[dict[str, Any]]:
    sections = []
    for heading, blocks in _report_sections(report_data, interpretation):
        rendered_blocks = []
        for block in blocks:
            if isinstance(block, _Table):
                rendered_blocks.append({"kind": "table", "headers": block.headers, "rows": block.rows})
            elif isinstance(block, list):
                rendered_blocks.append({"kind": "list", "items": block})
            else:
                rendered_blocks.append({"kind": "text", "text": str(block)})
        sections.append({"heading": heading, "blocks": rendered_blocks})
    return sections


def render_pdf(report_data: dict[str, Any], store: dict[str, Any]) -> bytes:
    """Render the printable report as a PDF."""
    html = render_html(report_data, store)
    return export_html_to_pdf(html, base_url=str(REPORT_TEMPLATE_DIR))


def render_html(report_data: dict[str, Any], store: dict[str, Any]) -> str:
    """Render the printable HTML report with embedded Plotly SVG charts."""
    figures = _report_plotly_figures(report_data, store)
    charts = {name: _plotly_svg_data_uri(figure) for name, figure in figures.items()}
    interpretation = str(report_data.get("interpretation", FIXED_INTERPRETATION))
    environment = Environment(
        loader=FileSystemLoader(REPORT_TEMPLATE_DIR),
        autoescape=select_autoescape(("html", "xml")),
    )
    action_ctx = _resolved_action_plan_context(report_data)
    equipment_ctx = _resolved_equipment_context(report_data)
    mv_ctx = _resolved_mv_context(report_data)
    html = environment.get_template(REPORT_HTML_TEMPLATE).render(
        title=REPORT_TITLE,
        metadata=report_data.get("metadata", {}),
        kpis=_report_kpis(report_data),
        seu_rows=_report_seu_rows(report_data),
        opportunities=action_ctx["recommended"],
        opportunity_tiers=action_ctx["tiers"],
        excluded_opportunities=action_ctx["excluded_blocked"],
        portfolio_sanity_flags=action_ctx["portfolio_sanity_flags"],
        action_plan_summary=action_ctx["summary"],
        equipment_summary=equipment_ctx,
        equipment_rows=equipment_ctx["rows"],
        mv_plan=mv_ctx,
        assumptions=report_data.get("assumptions_and_limitations", []),
        interpretation=interpretation,
        interpretation_verification=report_data.get("interpretation_verification", {}),
        charts=charts,
        sections=_html_sections(report_data, interpretation),
    )
    return html


def render_report_json(report_data: dict[str, Any]) -> str:
    """Xuất dữ liệu báo cáo và các bản ghi đối chiếu theo JSON."""
    return json.dumps(report_data, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
