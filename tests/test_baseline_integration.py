"""Kiểm tra đường cơ sở từ công cụ đến hồ sơ bằng chứng."""

import json
from io import BytesIO
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from docx import Document

import db
from agent import _model_result, run_tool
from report import build_report_data, render_docx, render_markdown, render_report_json

BASELINE_ARGS = {
    "baseline_start": "2026-01-01",
    "baseline_end": "2026-01-06",
    "reporting_start": "2026-01-07",
    "reporting_end": "2026-01-10",
    "energy_col": "kwh_total",
    "drivers": ["production_t"],
}


@pytest.mark.parametrize(("granularity", "model_type", "step"), [("hourly", "towt", 1), ("shift", "ols", 8)])
def test_interval_baseline_through_tool_storage_and_report(granularity, model_type, step):
    times = pd.date_range("2026-01-05", periods=28 * 24 // step, freq=f"{step}h")
    reporting = times >= "2026-01-26"
    temp = np.resize(np.linspace(10., 32., 17), len(times))
    production = np.arange(len(times)) % 7
    energy = 50. + 2 * production
    if model_type == "towt":
        energy = energy + times.hour.to_numpy() + 4 * np.maximum(temp - (75 - 32) / 1.8, 0.)
    df = pd.DataFrame({"timestamp": times, "production_t": production, "temp_c": temp,
                       "kwh_total": energy - 2 * reporting})
    args = {**BASELINE_ARGS, "baseline_start": "2026-01-05", "baseline_end": "2026-01-25",
            "reporting_start": "2026-01-26", "reporting_end": "2026-02-01",
            "drivers": [] if model_type == "towt" else ["production_t"],
            "granularity": granularity, "model_type": model_type}
    # Sản lượng theo chu kỳ bảy giờ là một phần của lịch tuần do TOWT học.
    store = {"df": df, "clean_df": df.assign(kwh_total=0), "measured_df": df, "mapping_confirmed": True,
             "run_scope_id": "interval-baseline", "config": {"tariff_vnd_per_kwh": 1}}
    response = run_tool("energy_baseline", args, store)
    result = response["result"]
    assert result["model"]["model_type"] == model_type
    assert result["reporting"]["eligible_rows"] == reporting.sum()
    assert result["summary"]["savings_kwh"] == pytest.approx(2 * reporting.sum())
    assert result["uncertainty"]["confidence_interval_kwh"] is not None
    assert db.get_run(response["run_id"], scope_id=store["run_scope_id"])["result"] == result
    store.update(baseline_args=args, analysis_results={"energy_baseline": response})
    evidence = build_report_data(store)
    assert evidence["energy_baseline"]["result"] == result
    markdown = render_markdown(evidence, "M&V")
    assert ("Ngày đủ ca" if granularity == "shift" else "TOWT") in markdown
    json.dumps(result, allow_nan=False)


@pytest.mark.parametrize("has_empty_total_meter", [False, True])
def test_baseline_uses_measured_data_and_persists_report_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, has_empty_total_meter: bool,
) -> None:
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "runs.db")
    measured = pd.DataFrame({
        "timestamp": pd.date_range("2026-01-01", periods=10),
        "production_t": [1, 2, 3, 4, 5, 6, 2, 3, 4, 5],
        "kwh_chiller": [102, 104, 106, 108, 110, 112, 94, 96, None, 100],
        "kwh_lighting": [20] * 10,
    })
    if has_empty_total_meter:
        measured["kwh_total"] = float("nan")
    store = {
        "df": measured,
        "mapping_confirmed": True,
        "run_scope_id": "baseline-test",
        "config": {"tariff_vnd_per_kwh": 2500},
    }
    run_tool("data_quality", {}, store)
    cleaned = store["clean_df"]
    assert cleaned.loc[8, "kwh_chiller"] == pytest.approx(98)
    store["df"] = cleaned  # Giao diện giữ bản sạch để hiển thị.

    response = run_tool("energy_baseline", BASELINE_ARGS, store)
    result = response["result"]
    assert result.get("error") is None
    assert result["meter_columns"] == ["kwh_chiller", "kwh_lighting"]
    assert result["reporting"]["eligible_rows"] == 3
    assert result["summary"]["expected_kwh"] == pytest.approx(380)
    assert result["summary"]["actual_kwh"] == pytest.approx(350)
    assert result["summary"]["savings_kwh"] == pytest.approx(30)
    assert _model_result("energy_baseline", result)["reporting"]["eligible_rows"] == 3
    assert "monthly" not in _model_result("energy_baseline", result)
    assert db.get_run(response["run_id"], scope_id="different-session") is None

    store["baseline_args"] = BASELINE_ARGS
    store["analysis_results"] = {"energy_baseline": response}
    report_data = build_report_data(store)
    assert report_data["metadata"]["total_source"] == "submeter_sum"
    assert report_data["enpi_analysis"]["result"]["intensity_rows"] == 10
    assert report_data["enpi_analysis"]["result"]["kwh_per_ton"] > 0
    assert report_data["energy_baseline"]["run_id"] == response["run_id"]
    assert response["run_id"] in report_data["run_ids"]
    assert "Chênh lệch ước tính (kWh) | 30.00" in render_markdown(report_data, "Tổng hợp.")
    document = Document(BytesIO(render_docx(report_data, "Tổng hợp.")))
    assert "Đường cơ sở năng lượng và chênh lệch ước tính" in [p.text for p in document.paragraphs]
    assert '"energy_baseline"' in render_report_json(report_data)


def test_baseline_rejects_invalid_schema_without_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "runs.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    bad_args = {**BASELINE_ARGS, "drivers": ["cdd", "cdd"]}

    response = run_tool("energy_baseline", bad_args, {"mapping_confirmed": True})

    assert "drivers" in response["error"]
    assert not db_path.exists()


def test_baseline_records_mv_settings_and_adjustments_as_strict_json(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "runs.db")
    dates = pd.date_range("2026-01-01", periods=10)
    measured = pd.DataFrame({
        "timestamp": dates, "production_t": [1, 2, 3, 4, 5, 6, 2, 3, 4, 5],
        "kwh_total": [102, 104, 106, 108, 110, 112, 94, 96, 98, 100],
    })
    adjustment = {
        "start_date": "2026-01-07", "end_date": "2026-01-08",
        "delta_kwh_per_day": 2, "reason": "Bổ sung tải",
    }
    args = {**BASELINE_ARGS, "model_type": "auto", "non_routine_adjustments": [adjustment]}
    scope = "mv-test"
    store = {
        "df": measured, "mapping_confirmed": True, "run_scope_id": scope,
        "config": {"mv_standards": {"confidence_level": 0.8, "daily": {"max_cv_rmse_pct": 20}}},
    }
    response = run_tool("energy_baseline", args, store)
    run = db.get_run(response["run_id"], scope_id=scope)
    result = run["result"]
    assert run["args"] == args
    assert result == response["result"]
    assert result["ashrae14_check"]["max_cv_rmse_pct"] == 20
    assert result["uncertainty"]["confidence_level"] == 0.8
    assert result["nra_total_kwh"] == 4
    assert result["summary"]["savings_kwh"] == pytest.approx(44)
    assert result["cusum_series"][-1]["cusum_kwh"] == pytest.approx(-44)
    json.dumps(result, allow_nan=False)
    model_result = _model_result("energy_baseline", result)
    assert model_result["nra_total_kwh"] == 4
    assert "cusum_series" not in model_result and "non_routine_adjustments" not in model_result


def test_baseline_rejects_additional_nra_properties_without_logging(tmp_path, monkeypatch):
    db_path = tmp_path / "runs.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    args = {**BASELINE_ARGS, "non_routine_adjustments": [{
        "start_date": "2026-01-07", "end_date": "2026-01-08",
        "delta_kwh_per_day": 2, "reason": "Bổ sung tải", "approved": True,
    }]}
    response = run_tool("energy_baseline", args, {"mapping_confirmed": True})
    assert "non_routine_adjustments.0" in response["error"]
    assert not db_path.exists()


@pytest.mark.parametrize("granularity", ["daily", "shift", "monthly"])
def test_baseline_rejects_towt_for_non_hourly_granularity_without_logging(tmp_path, monkeypatch, granularity):
    db_path = tmp_path / "runs.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    args = {**BASELINE_ARGS, "drivers": [], "model_type": "towt", "granularity": granularity}
    response = run_tool("energy_baseline", args, {"mapping_confirmed": True})
    assert "TOWT" in response["error"]
    assert not db_path.exists()


def test_hourly_auto_towt_with_mv_override_and_shift_nra_render_reports(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "runs.db")
    times = pd.date_range("2026-01-05", periods=24 * 35, freq="h")
    rng = np.random.default_rng(101)
    temp = np.tile([12., 16., 20., 24., 28., 32., 18., 22.], len(times) // 8)
    rng.shuffle(temp)
    production = (rng.integers(1, 7, size=len(times))).astype(float)
    slot = (24 * times.day_of_week + times.hour).to_numpy()
    active = (slot < 120) & (times.hour >= 7) & (times.hour < 19)
    energy = (
        45.0 + 2.5 * production + 90.0 * active
        + np.where(active, 4.0, 1.0) * np.maximum(temp - (75 - 32) / 1.8, 0.0)
    )
    reporting = times >= "2026-02-02"
    df = pd.DataFrame({
        "timestamp": times,
        "production_t": production,
        "temp_c": temp,
        "kwh_total": energy - 3.0 * reporting,
    })
    args = {
        **BASELINE_ARGS,
        "baseline_start": "2026-01-05",
        "baseline_end": "2026-02-01",
        "reporting_start": "2026-02-02",
        "reporting_end": "2026-02-08",
        "drivers": ["production_t"],
        "model_type": "auto",
        "granularity": "hourly",
    }
    store = {
        "df": df,
        "measured_df": df,
        "mapping_confirmed": True,
        "run_scope_id": "hourly-auto",
        "config": {"tariff_vnd_per_kwh": 2000, "mv_standards": {"hourly": {"max_cv_rmse_pct": 28}}},
    }
    response = run_tool("energy_baseline", args, store)
    result = response["result"]
    assert result["model"]["model_type"] == "towt"
    assert result["model"]["requested_model_type"] == "auto"
    assert result["ashrae14_check"]["max_cv_rmse_pct"] == 28
    assert result["ashrae14_check"]["passed"] is True
    assert result["summary"]["savings_kwh"] == pytest.approx(3.0 * reporting.sum())
    model_result = _model_result("energy_baseline", result)
    assert model_result["model"]["model_type"] == "towt"
    assert "cusum_series" not in model_result

    store.update(baseline_args=args, analysis_results={"energy_baseline": response})
    evidence = build_report_data(store)
    markdown = render_markdown(evidence, "Tóm tắt M&V.")
    assert "FSU theo giờ" in markdown
    assert "TOWT" in markdown
    document = Document(BytesIO(render_docx(evidence, "Tóm tắt M&V.")))
    document_text = "\n".join(
        [paragraph.text for paragraph in document.paragraphs]
        + [cell.text for table in document.tables for row in table.rows for cell in row.cells]
    )
    assert "FSU theo giờ" in document_text
    assert '"energy_baseline"' in render_report_json(evidence)

    shift_times = pd.date_range("2026-03-01 06:00", periods=18 * 3, freq="8h")
    shift_prod = (np.arange(len(shift_times)) % 5).astype(float)
    shift_reporting = shift_times >= "2026-03-16"
    shift_df = pd.DataFrame({
        "timestamp": shift_times,
        "production_t": shift_prod,
        "kwh_total": 40.0 + 3.0 * shift_prod - 2.0 * shift_reporting,
    })
    shift_args = {
        **BASELINE_ARGS,
        "baseline_start": "2026-03-01",
        "baseline_end": "2026-03-15",
        "reporting_start": "2026-03-16",
        "reporting_end": "2026-03-18",
        "granularity": "shift",
        "model_type": "ols",
        "non_routine_adjustments": [
            {"start_date": "2026-03-17", "end_date": "2026-03-17", "delta_kwh_per_day": 12.0, "reason": "Thêm tải ca"}
        ],
    }
    shift_store = {
        "df": shift_df,
        "measured_df": shift_df,
        "mapping_confirmed": True,
        "run_scope_id": "shift-nra",
        "config": {"tariff_vnd_per_kwh": 2000},
    }
    shift_resp = run_tool("energy_baseline", shift_args, shift_store)
    shift_result = shift_resp["result"]
    assert shift_result["ashrae14_check"]["granularity"] == "shift"
    assert shift_result["nra_total_kwh"] == pytest.approx(12.0)
    assert shift_result["summary"]["savings_kwh"] == pytest.approx(2.0 * shift_reporting.sum() + 12.0)
    shift_store.update(baseline_args=shift_args, analysis_results={"energy_baseline": shift_resp})
    shift_evidence = build_report_data(shift_store)
    shift_md = render_markdown(shift_evidence, "M&V ca.")
    assert "Ngày đủ ca" in shift_md and "FSU theo ca" in shift_md and "Thêm tải ca" in shift_md
    shift_doc = Document(BytesIO(render_docx(shift_evidence, "M&V ca.")))
    shift_text = "\n".join(
        [paragraph.text for paragraph in shift_doc.paragraphs]
        + [cell.text for table in shift_doc.tables for row in table.rows for cell in row.cells]
    )
    assert "FSU theo ca" in shift_text
