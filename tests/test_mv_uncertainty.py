"""Kiểm chứng công thức bất định FSU_total cho IPMVP Option A, Option B và Option C."""

from __future__ import annotations

from math import sqrt
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from scipy.stats import t

import db
from agent import run_tool
from analytics.retrofit_isolation import evaluate_ipmvp_option_a, evaluate_ipmvp_option_b
from energy_baseline import normalized_baseline
from project_config import create_project, load_config, validate_config
from scripts.verify_numbers import verify_answer


def test_project_config_mv_defaults_and_validation() -> None:
    cfg = load_config()
    assert cfg["mv_option"] == "option_c"
    assert cfg["meter_accuracy_pct"] == 1.0
    assert cfg["stipulated_hours_yr"] is None

    # Cấu hình dự án cũ thiếu trường M&V mới vẫn nạp bình thường với giá trị mặc định.
    legacy = validate_config({"tariff_vnd_per_kwh": 2500})
    assert legacy["mv_option"] == "option_c"
    assert legacy["meter_accuracy_pct"] == 1.0
    assert legacy["stipulated_hours_yr"] is None

    for bad in (
        {"mv_option": "option_d"},
        {"meter_accuracy_pct": -0.1},
        {"meter_accuracy_pct": 20.1},
        {"stipulated_hours_yr": 8785},
    ):
        with pytest.raises(ValueError):
            validate_config(bad)


def test_option_c_fsu_total_combines_model_and_meter_uncertainty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "mv_opt_c.db")
    project = create_project("Dự án kiểm chứng FSU", project_id="proj-mv-c")
    cfg = dict(project["config"])
    cfg["meter_accuracy_pct"] = 2.0
    db.save_project_config("proj-mv-c", project["name"], cfg)

    n, m = 20, 5
    production = np.tile([1.0, 2.0, 3.0, 4.0], 7)[: n + m]
    residual = np.tile([2.0, -2.0, -2.0, 2.0], 5)
    energy = 100.0 + 5.0 * production
    energy[:n] += residual
    energy[n:] -= 50.0
    df = pd.DataFrame(
        {
            "timestamp": pd.date_range("2026-01-01", periods=n + m, freq="D"),
            "production_t": production,
            "kwh_total": energy,
        }
    )

    result = normalized_baseline(
        df,
        ["kwh_total"],
        baseline_start="2026-01-01",
        baseline_end="2026-01-20",
        reporting_start="2026-01-21",
        reporting_end="2026-01-25",
        drivers=["production_t"],
        project_id="proj-mv-c",
    )
    unc = result["uncertainty"]
    expected_kwh = result["summary"]["expected_kwh"]
    actual_kwh = result["summary"]["actual_kwh"]
    savings_kwh = result["summary"]["savings_kwh"]

    expected_fsu_meter = 2.0 * sqrt(expected_kwh**2 + actual_kwh**2) / abs(savings_kwh)
    assert unc["meter_accuracy_pct"] == 2.0
    assert unc["fsu_meter_pct"] == pytest.approx(expected_fsu_meter)
    assert unc["fsu_model_90_pct"] == pytest.approx(unc["fsu_90_pct"])
    assert unc["fsu_model_95_pct"] == pytest.approx(unc["fsu_95_pct"])
    assert unc["fsu_model_pct"] == pytest.approx(unc["fsu_90_pct"])
    assert unc["fsu_total_90_pct"] == pytest.approx(
        sqrt(unc["fsu_model_90_pct"] ** 2 + expected_fsu_meter**2)
    )
    assert unc["fsu_total_95_pct"] == pytest.approx(
        sqrt(unc["fsu_model_95_pct"] ** 2 + expected_fsu_meter**2)
    )
    assert unc["fsu_total_pct"] == pytest.approx(unc["fsu_total_90_pct"])

    # Khi meter_accuracy_pct = 0 thì fsu_total == fsu_model
    zero_meter = normalized_baseline(
        df,
        ["kwh_total"],
        baseline_start="2026-01-01",
        baseline_end="2026-01-20",
        reporting_start="2026-01-21",
        reporting_end="2026-01-25",
        drivers=["production_t"],
        meter_accuracy_pct=0.0,
    )
    assert zero_meter["uncertainty"]["fsu_meter_pct"] == 0.0
    assert zero_meter["uncertainty"]["fsu_total_pct"] == pytest.approx(
        zero_meter["uncertainty"]["fsu_model_pct"]
    )


def test_option_a_hand_calculated_scalar_and_sample_uncertainty() -> None:
    # Bộ số giải tay 1 (đo điểm): P_base=40 kW, P_post=30 kW, H=2000 h/yr, acc=1.5%
    # -> Tiết kiệm = 20,000 kWh (25%). Tam giác 3-4-5: sqrt(40^2+30^2)=50 -> fsu_meter = 1.5*50/10 = 7.5%
    scalar_res = evaluate_ipmvp_option_a(
        40.0,
        30.0,
        2000.0,
        meter_accuracy_pct=1.5,
        confidence_level=0.90,
        equipment_name="Bơm tuần hoàn",
    )
    assert scalar_res["annual_savings_kwh"] == pytest.approx(20_000.0)
    assert scalar_res["savings_pct"] == pytest.approx(25.0)
    assert scalar_res["uncertainty"]["fsu_sample_pct"] == pytest.approx(0.0)
    assert scalar_res["uncertainty"]["fsu_meter_pct"] == pytest.approx(7.5)
    assert scalar_res["uncertainty"]["fsu_total_pct"] == pytest.approx(7.5)
    assert scalar_res["uncertainty"]["uncertainty_kwh"] == pytest.approx(1500.0)
    assert scalar_res["uncertainty"]["confidence_interval_kwh"] == pytest.approx(
        {"lower": 18_500.0, "upper": 21_500.0}
    )

    # Bộ số giải tay 2 (mẫu đo ngắn hạn): baseline=[38, 40, 42], post=[30, 30, 30], confidence=0.95
    sample_res = evaluate_ipmvp_option_a(
        [38.0, 40.0, 42.0],
        [30.0, 30.0, 30.0],
        2000.0,
        meter_accuracy_pct=1.5,
        confidence_level=0.95,
    )
    se_kw = 2.0 / sqrt(3.0)
    t_95 = float(t.ppf(0.975, 2))
    expected_u_sample = t_95 * se_kw * 2000.0
    expected_fsu_sample = 100.0 * expected_u_sample / 20_000.0
    assert sample_res["annual_savings_kwh"] == pytest.approx(20_000.0)
    assert sample_res["uncertainty"]["degrees_of_freedom"] == pytest.approx(2.0)
    assert sample_res["uncertainty"]["fsu_sample_95_pct"] == pytest.approx(expected_fsu_sample)
    assert sample_res["uncertainty"]["fsu_meter_pct"] == pytest.approx(7.5)
    assert sample_res["uncertainty"]["fsu_total_95_pct"] == pytest.approx(
        sqrt(expected_fsu_sample**2 + 7.5**2)
    )


def test_option_b_time_series_integration_and_tool_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "mv_opt_b.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    project = create_project("Dự án Option B", project_id="proj-mv-b")

    # 48 giờ cơ sở (100, 102 luân phiên -> mean=101 kWh/h) và 24 giờ báo cáo (79, 81 luân phiên -> mean=80 kWh/h)
    base_times = pd.date_range("2026-11-01 00:00", periods=48, freq="1h")
    rep_times = pd.date_range("2026-11-03 00:00", periods=24, freq="1h")
    base_vals = np.tile([100.0, 102.0], 24)
    rep_vals = np.tile([79.0, 81.0], 12)
    measured_df = pd.DataFrame(
        {
            "timestamp": base_times.append(rep_times),
            "kwh_chiller": np.concatenate([base_vals, rep_vals]),
        }
    )
    original_df = measured_df.copy()

    direct = evaluate_ipmvp_option_b(
        measured_df,
        "kwh_chiller",
        baseline_start="2026-11-01",
        baseline_end="2026-11-02",
        reporting_start="2026-11-03",
        reporting_end="2026-11-03",
        meter_accuracy_pct=1.0,
        confidence_level=0.95,
    )
    pd.testing.assert_frame_equal(measured_df, original_df)

    # Quy đổi cùng chu kỳ 24h: expected = 101 * 24 = 2424 kWh, actual = 80 * 24 = 1920 kWh, savings = 504 kWh
    assert direct["summary"]["expected_kwh"] == pytest.approx(2424.0)
    assert direct["summary"]["actual_kwh"] == pytest.approx(1920.0)
    assert direct["summary"]["savings_kwh"] == pytest.approx(504.0)
    assert direct["summary"]["savings_pct"] == pytest.approx(504.0 / 2424.0 * 100.0)

    s_base = float(np.std(base_vals, ddof=1))
    s_rep = float(np.std(rep_vals, ddof=1))
    var_b = (s_base**2) / 48.0
    var_r = (s_rep**2) / 24.0
    dof = ((var_b + var_r) ** 2) / ((var_b**2 / 47.0) + (var_r**2 / 23.0))
    se_savings = 24.0 * sqrt(var_b + var_r)
    u_sample_95 = float(t.ppf(0.975, dof)) * se_savings
    fsu_sample_95 = 100.0 * u_sample_95 / 504.0
    fsu_meter = 1.0 * sqrt(2424.0**2 + 1920.0**2) / 504.0

    unc = direct["uncertainty"]
    assert unc["degrees_of_freedom"] == pytest.approx(dof)
    assert unc["fsu_sample_95_pct"] == pytest.approx(fsu_sample_95)
    assert unc["fsu_meter_pct"] == pytest.approx(fsu_meter)
    assert unc["fsu_total_95_pct"] == pytest.approx(sqrt(fsu_sample_95**2 + fsu_meter**2))
    assert unc["fsu_total_pct"] == pytest.approx(unc["fsu_total_95_pct"])

    # Gọi qua công cụ AI retrofit_isolation_mv và đối chiếu verification.py
    store = {
        "project_id": project["project_id"],
        "mapping_confirmed": True,
        "measured_df": measured_df,
        "run_scope_id": "scope-mv-b",
    }
    tool_resp = run_tool(
        "retrofit_isolation_mv",
        {
            "option": "option_b",
            "energy_col": "kwh_chiller",
            "baseline_start": "2026-11-01",
            "baseline_end": "2026-11-02",
            "reporting_start": "2026-11-03",
            "reporting_end": "2026-11-03",
            "meter_accuracy_pct": 1.0,
            "confidence_level": 0.95,
        },
        store,
    )
    assert "error" not in tool_resp
    run_id = tool_resp["run_id"]
    res = tool_resp["result"]
    answer = (
        f"Theo Option B trên cột kwh_chiller, tiết kiệm đạt {res['summary']['savings_kwh']:.1f} kWh "
        f"({res['summary']['savings_pct']:.2f}%) [run_id: {run_id}]. "
        f"Độ bất định tổng hợp FSU là {res['uncertainty']['fsu_total_95_pct']:.2f}% "
        f"tại độ tin cậy 95% [run_id: {run_id}]."
    )
    assert verify_answer(answer, db_path)["verified"] is True

    # Kiểm tra Option A qua tool
    opt_a_resp = run_tool(
        "retrofit_isolation_mv",
        {
            "option": "option_a",
            "baseline_power_kw": 40.0,
            "post_power_kw": 30.0,
            "stipulated_hours_yr": 2000.0,
            "meter_accuracy_pct": 1.5,
        },
        {"project_id": project["project_id"]},
    )
    assert "error" not in opt_a_resp
    assert opt_a_resp["result"]["annual_savings_kwh"] == pytest.approx(20_000.0)
    assert opt_a_resp["result"]["uncertainty"]["fsu_total_pct"] == pytest.approx(7.5)
