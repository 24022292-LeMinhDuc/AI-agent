"""Kiểm thử bộ quy tắc kiểm định logic vật lý tất định (Engineering Sanity Rules Engine)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

import agent
import db
from analytics.opportunities import (
    evaluate_ecm_portfolio,
    list_opportunities,
    summarize_opportunity_portfolio,
)
from analytics.sanity_rules import (
    SanityCheckResult,
    SanityStatus,
    evaluate_ecm_sanity_rules,
)
from schemas import ListOpportunities
import ui.pages.opportunities as opportunities_page

ROOT = Path(__file__).resolve().parents[1]


def test_sanity_dataclasses_and_enum_contract() -> None:
    check = SanityCheckResult(
        rule_id="RULE_TEST",
        status=SanityStatus.WARNING,
        message="Cảnh báo kiểm thử",
        evidence={"value": 96.0},
    )
    assert SanityStatus.PASS.value == "PASS"
    assert SanityStatus.WARNING.value == "WARNING"
    assert SanityStatus.BLOCKED.value == "BLOCKED"
    assert check.to_dict() == {
        "rule_id": "RULE_TEST",
        "status": "WARNING",
        "message": "Cảnh báo kiểm thử",
        "evidence": {"value": 96.0},
    }


@pytest.mark.parametrize(
    ("mean_pf", "penalty_vnd", "expected_status"),
    [
        (0.94, 5_000_000.0, SanityStatus.PASS),
        (0.95, 5_000_000.0, SanityStatus.BLOCKED),
        (0.94, 0.0, SanityStatus.BLOCKED),
    ],
)
def test_rule_pf_capacitor_boundaries(
    mean_pf: float,
    penalty_vnd: float,
    expected_status: SanityStatus,
) -> None:
    ecm = {
        "name": "Bù công suất phản kháng",
        "method": "power_factor_penalty",
        "applies_to": "kwh_total",
        "mean_power_factor": None,
        "saved_kwh": 0.0,
        "saved_vnd": penalty_vnd,
    }
    report = evaluate_ecm_sanity_rules(
        [ecm],
        {
            "mean_power_factor": mean_pf,
            "reactive_penalty_vnd": penalty_vnd,
            "total_baseline_kwh": 100_000.0,
        },
    )
    assert report.item_statuses == [expected_status]
    if expected_status == SanityStatus.BLOCKED:
        assert [flag.rule_id for flag in report.item_flags[0]] == ["RULE_PF_CAPACITOR"]
    else:
        assert report.item_flags[0] == []


@pytest.mark.parametrize(
    ("has_vfd", "load_factor_pct", "expected_status"),
    [
        (True, 50.0, SanityStatus.BLOCKED),
        (False, 84.0, SanityStatus.PASS),
        (False, 85.0, SanityStatus.PASS),
        (False, 86.0, SanityStatus.WARNING),
    ],
)
def test_rule_vfd_eligibility_boundaries_by_asset_code(
    has_vfd: bool,
    load_factor_pct: float,
    expected_status: SanityStatus,
) -> None:
    ecm = {
        "name": "Lắp biến tần cho bơm giải nhiệt",
        "asset_code": "MTR-01",
        "category": "motor",
        "saved_kwh": 10_000.0,
    }
    context = {
        "equipment_assets": [
            {
                "asset_code": "MTR-01",
                "name": "Bơm giải nhiệt 1",
                "category": "motor",
                "rated_power_kw": 55.0,
                "has_vfd": has_vfd,
            }
        ],
        "load_factor_by_asset": {"MTR-01": load_factor_pct},
        "total_baseline_kwh": 200_000.0,
    }
    report = evaluate_ecm_sanity_rules([ecm], context)
    assert report.item_statuses == [expected_status]
    if expected_status == SanityStatus.PASS:
        assert report.item_flags[0] == []
    else:
        assert [flag.rule_id for flag in report.item_flags[0]] == ["RULE_VFD_ELIGIBILITY"]
        assert report.item_flags[0][0].status == expected_status


def test_rule_vfd_eligibility_by_category_mixed_and_all_equipped() -> None:
    ecm = {
        "name": "Lắp biến tần động cơ sản xuất",
        "applies_to": "kwh_production",
        "saved_kwh": 12_000.0,
    }
    all_vfd_assets = [
        {"asset_code": "M-1", "category": "motor", "rated_power_kw": 30.0, "has_vfd": True},
        {"asset_code": "M-2", "category": "motor", "rated_power_kw": 45.0, "has_vfd": True},
    ]
    blocked_report = evaluate_ecm_sanity_rules(
        [ecm], {"equipment_assets": all_vfd_assets, "total_baseline_kwh": 200_000.0}
    )
    assert blocked_report.item_statuses == [SanityStatus.BLOCKED]
    assert blocked_report.item_flags[0][0].rule_id == "RULE_VFD_ELIGIBILITY"

    mixed_vfd_assets = [
        {"asset_code": "M-1", "category": "motor", "rated_power_kw": 30.0, "has_vfd": True},
        {"asset_code": "M-2", "category": "motor", "rated_power_kw": 45.0, "has_vfd": False},
    ]
    mixed_report = evaluate_ecm_sanity_rules(
        [ecm],
        {
            "equipment_assets": mixed_vfd_assets,
            "load_factor_by_category": {"motor": 70.0},
            "total_baseline_kwh": 200_000.0,
        },
    )
    assert mixed_report.item_statuses == [SanityStatus.WARNING]
    assert mixed_report.item_flags[0][0].rule_id == "RULE_VFD_ELIGIBILITY"


@pytest.mark.parametrize(
    ("boiler_eff", "condensing", "expected_status"),
    [
        (94.0, False, SanityStatus.PASS),
        (95.0, False, SanityStatus.PASS),
        (96.0, False, SanityStatus.WARNING),
        (96.0, True, SanityStatus.PASS),
    ],
)
def test_rule_thermodynamic_bounds_boiler(
    boiler_eff: float,
    condensing: bool,
    expected_status: SanityStatus,
) -> None:
    ecm = {
        "name": "Thu hồi nhiệt khói thải lò hơi",
        "category": "boiler",
        "is_condensing_boiler": condensing,
        "saved_kwh": 15_000.0,
    }
    report = evaluate_ecm_sanity_rules(
        [ecm],
        {"boiler_efficiency_pct": boiler_eff, "total_baseline_kwh": 200_000.0},
    )
    assert report.item_statuses == [expected_status]
    if expected_status == SanityStatus.WARNING:
        assert [flag.rule_id for flag in report.item_flags[0]] == ["RULE_THERMODYNAMIC_BOUNDS"]
    else:
        assert report.item_flags[0] == []


@pytest.mark.parametrize(
    ("kw_per_rt", "expected_status"),
    [
        (0.46, SanityStatus.PASS),
        (0.45, SanityStatus.PASS),
        (0.44, SanityStatus.WARNING),
    ],
)
def test_rule_thermodynamic_bounds_chiller(
    kw_per_rt: float,
    expected_status: SanityStatus,
) -> None:
    ecm = {
        "name": "Tối ưu hệ thống chiller",
        "applies_to": "kwh_chiller",
        "saved_kwh": 15_000.0,
    }
    report = evaluate_ecm_sanity_rules(
        [ecm],
        {"chiller_kw_per_rt": kw_per_rt, "total_baseline_kwh": 200_000.0},
    )
    assert report.item_statuses == [expected_status]
    if expected_status == SanityStatus.WARNING:
        assert [flag.rule_id for flag in report.item_flags[0]] == ["RULE_THERMODYNAMIC_BOUNDS"]
    else:
        assert report.item_flags[0] == []


@pytest.mark.parametrize(
    ("saved_a", "saved_b", "blocked_saved", "expect_warning"),
    [
        (20_000.0, 19_000.0, 0.0, False),  # 39% -> PASS
        (20_000.0, 20_000.0, 0.0, False),  # 40% -> PASS
        (21_000.0, 20_000.0, 0.0, True),   # 41% -> WARNING
        (20_000.0, 19_000.0, 50_000.0, False),  # 39% hợp lệ + 50% BLOCKED -> không đếm trùng
    ],
)
def test_rule_interactive_effects_boundaries_and_blocked_exclusion(
    saved_a: float,
    saved_b: float,
    blocked_saved: float,
    expect_warning: bool,
) -> None:
    ecms: list[dict[str, Any]] = [
        {"name": "Cải tạo chiếu sáng LED", "saved_kwh": saved_a},
        {"name": "Giảm rò rỉ khí nén", "saved_kwh": saved_b},
    ]
    assets: list[dict[str, Any]] = []
    if blocked_saved > 0:
        ecms.append(
            {
                "name": "Lắp biến tần bơm chính",
                "asset_code": "PUMP-01",
                "saved_kwh": blocked_saved,
            }
        )
        assets.append(
            {
                "asset_code": "PUMP-01",
                "name": "Bơm chính",
                "category": "motor",
                "rated_power_kw": 75.0,
                "has_vfd": True,
            }
        )

    report = evaluate_ecm_sanity_rules(
        ecms,
        {"total_baseline_kwh": 100_000.0, "equipment_assets": assets},
    )
    assert report.non_blocked_saved_kwh == pytest.approx(saved_a + saved_b)
    if expect_warning:
        assert [flag.rule_id for flag in report.portfolio_flags] == ["RULE_INTERACTIVE_EFFECTS"]
        assert report.portfolio_flags[0].status == SanityStatus.WARNING
        assert report.portfolio_status == SanityStatus.WARNING
    else:
        assert report.portfolio_flags == []


def test_opportunities_integration_attaches_flags_and_excludes_blocked_from_totals() -> None:
    df = pd.DataFrame(
        {
            "timestamp": pd.date_range("2026-01-01", periods=2, freq="D"),
            "tariff_period": ["normal", "normal"],
            "kwh_total": [1000.0, 1000.0],
            "kwh_chiller": [400.0, 400.0],
            "cooling_load_rth": [1000.0, 1000.0],  # 0.40 kW/RT < 0.45 -> WARNING
            "kwh_lighting": [100.0, 100.0],
            "power_factor": [0.96, 0.96],  # >= 0.95 -> BLOCKED
        }
    )
    ecms = [
        {
            "name": "Tối ưu hệ thống chiller",
            "applies_to": "kwh_chiller",
            "method": "assumed",
            "saving_pct": 0.15,
            "capex_vnd": 100_000_000,
        },
        {
            "name": "Nâng cấp chiếu sáng LED",
            "applies_to": "kwh_lighting",
            "method": "assumed",
            "saving_pct": 0.20,
            "capex_vnd": 20_000_000,
        },
        {
            "name": "Bù công suất phản kháng",
            "applies_to": "kwh_total",
            "method": "power_factor_penalty",
            "capex_vnd": 30_000_000,
        },
    ]

    items = list_opportunities(df, ecms, tariff=2000.0, emission_factor=0.5)
    by_name = {item["name"]: item for item in items}

    assert by_name["Tối ưu hệ thống chiller"]["sanity_status"] == "WARNING"
    assert by_name["Tối ưu hệ thống chiller"]["sanity_flags"][0]["rule_id"] == "RULE_THERMODYNAMIC_BOUNDS"
    assert by_name["Nâng cấp chiếu sáng LED"]["sanity_status"] == "PASS"
    assert by_name["Nâng cấp chiếu sáng LED"]["sanity_flags"] == []
    assert by_name["Bù công suất phản kháng"]["sanity_status"] == "BLOCKED"
    assert by_name["Bù công suất phản kháng"]["sanity_flags"][0]["rule_id"] == "RULE_PF_CAPACITOR"

    # Thêm giá trị để kiểm chứng loại trừ BLOCKED khỏi tổng tiết kiệm và NPV khuyến nghị
    by_name["Tối ưu hệ thống chiller"]["npv_vnd"] = 250_000_000.0
    by_name["Nâng cấp chiếu sáng LED"]["npv_vnd"] = 50_000_000.0
    by_name["Bù công suất phản kháng"]["saved_kwh"] = 999_999.0
    by_name["Bù công suất phản kháng"]["saved_vnd"] = 888_888_000.0
    by_name["Bù công suất phản kháng"]["npv_vnd"] = 777_000_000.0

    summary = summarize_opportunity_portfolio(items)
    expected_kwh = by_name["Tối ưu hệ thống chiller"]["saved_kwh"] + by_name["Nâng cấp chiếu sáng LED"]["saved_kwh"]
    expected_vnd = by_name["Tối ưu hệ thống chiller"]["saved_vnd"] + by_name["Nâng cấp chiếu sáng LED"]["saved_vnd"]
    assert summary["pass_count"] == 1
    assert summary["warning_count"] == 1
    assert summary["blocked_count"] == 1
    assert summary["excluded_blocked_names"] == ["Bù công suất phản kháng"]
    assert summary["recommended_saved_kwh"] == pytest.approx(expected_kwh)
    assert summary["recommended_saved_vnd"] == pytest.approx(expected_vnd)
    assert summary["recommended_npv_vnd"] == pytest.approx(300_000_000.0)
    assert summary["portfolio_sanity_flags"] == []


def test_list_opportunities_and_summarize_avoid_false_interactive_warning_when_total_meter_larger() -> None:
    df = pd.DataFrame(
        {
            "timestamp": pd.date_range("2026-01-01", periods=2, freq="D"),
            "kwh_total": [1000.0, 1000.0],
            "kwh_chiller": [100.0, 100.0],
        }
    )
    portfolio = evaluate_ecm_portfolio(
        df,
        [
            {
                "name": "Tối ưu điều khiển chiller",
                "applies_to": "kwh_chiller",
                "method": "assumed",
                "saving_pct": 0.45,
                "capex_vnd": 50_000_000,
            }
        ],
        tariff=2000.0,
        emission_factor=None,
    )
    # 45% của nhánh chiller chỉ bằng 4.5% tổng điện cơ sở -> không cảnh báo RULE_INTERACTIVE_EFFECTS
    assert portfolio["portfolio_sanity_flags"] == []
    assert portfolio["opportunities"][0]["portfolio_sanity_flags"] == []


def test_agent_prompt_schema_and_run_tool_enforce_sanity_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "sanity.db")
    assert "BLOCKED" in agent.SYSTEM_PROMPT
    assert "WARNING" in agent.SYSTEM_PROMPT
    assert "sanity_status" in agent.SYSTEM_PROMPT
    assert "BLOCKED" in (ListOpportunities.__doc__ or "")

    store = {
        "mapping_confirmed": True,
        "run_scope_id": "sanity-scope",
        "df": pd.DataFrame(
            {
                "timestamp": pd.date_range("2026-01-01", periods=2, freq="D"),
                "tariff_period": ["normal", "normal"],
                "kwh_total": [1000.0, 1000.0],
                "power_factor": [0.96, 0.96],
            }
        ),
        "config": {
            "tariff_vnd_per_kwh": 2000.0,
            "emission_factor_kg_per_kwh": 0.5,
            "opportunities": [
                {
                    "name": "Bù công suất phản kháng",
                    "applies_to": "kwh_total",
                    "method": "power_factor_penalty",
                    "capex_vnd": 20_000_000,
                }
            ],
        },
    }
    response = agent.run_tool("list_opportunities", {}, store)
    assert "run_id" in response
    item = response["result"][0]
    assert item["sanity_status"] == "BLOCKED"
    assert item["sanity_flags"][0]["rule_id"] == "RULE_PF_CAPACITOR"


def test_opportunities_ui_renders_badges_and_blocks_blocked_approve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "ui_sanity.db")
    monkeypatch.setenv("GEMINI_API_KEY", "")
    assert callable(opportunities_page.render)

    app = AppTest.from_file(str(ROOT / "app.py"), default_timeout=30).run()
    app.button(key="load_sample_dataset").click().run()
    store = app.session_state["store"]
    app.button(key=f"confirm_{store['upload_fingerprint']}").click().run()

    # Nạp sẵn kết quả có đủ PASS, WARNING, BLOCKED và cảnh báo danh mục
    store["opportunities_tool_response"] = {
        "run_id": 999,
        "result": [
            {
                "name": "Chiếu sáng LED",
                "applies_to": "kwh_lighting",
                "base_kwh_annual": 100_000.0,
                "saved_kwh": 15_000.0,
                "saved_vnd": 30_000_000.0,
                "co2_tonnes": 9.8,
                "estimation_method": "assumed",
                "roi_pct": 150.0,
                "payback_months": 8.0,
                "assumption": "Giả định LED",
                "sanity_status": "PASS",
                "sanity_flags": [],
                "portfolio_sanity_flags": [
                    {
                        "rule_id": "RULE_INTERACTIVE_EFFECTS",
                        "status": "WARNING",
                        "message": "Tổng tiết kiệm cộng dồn (41.0%) vượt ngưỡng 40%.",
                        "evidence": {},
                    }
                ],
            },
            {
                "name": "Tối ưu chiller",
                "applies_to": "kwh_chiller",
                "base_kwh_annual": 200_000.0,
                "saved_kwh": 30_000.0,
                "saved_vnd": 60_000_000.0,
                "co2_tonnes": 19.6,
                "estimation_method": "assumed",
                "roi_pct": 60.0,
                "payback_months": 20.0,
                "assumption": "Giả định Chiller",
                "sanity_status": "WARNING",
                "sanity_flags": [
                    {
                        "rule_id": "RULE_THERMODYNAMIC_BOUNDS",
                        "status": "WARNING",
                        "message": "Suất tiêu hao Chiller 0.440 kW/RT (< 0.45 kW/RT).",
                        "evidence": {},
                    }
                ],
                "portfolio_sanity_flags": [
                    {
                        "rule_id": "RULE_INTERACTIVE_EFFECTS",
                        "status": "WARNING",
                        "message": "Tổng tiết kiệm cộng dồn (41.0%) vượt ngưỡng 40%.",
                        "evidence": {},
                    }
                ],
            },
            {
                "name": "Bù công suất phản kháng",
                "applies_to": "kwh_total",
                "base_kwh_annual": 500_000.0,
                "saved_kwh": 0.0,
                "saved_vnd": 0.0,
                "co2_tonnes": 0.0,
                "estimation_method": "measured",
                "roi_pct": 0.0,
                "payback_months": None,
                "assumption": "Bù cos phi",
                "sanity_status": "BLOCKED",
                "sanity_flags": [
                    {
                        "rule_id": "RULE_PF_CAPACITOR",
                        "status": "BLOCKED",
                        "message": "Hệ số công suất trung bình đạt 0.950 (>= 0.95).",
                        "evidence": {},
                    }
                ],
                "portfolio_sanity_flags": [
                    {
                        "rule_id": "RULE_INTERACTIVE_EFFECTS",
                        "status": "WARNING",
                        "message": "Tổng tiết kiệm cộng dồn (41.0%) vượt ngưỡng 40%.",
                        "evidence": {},
                    }
                ],
            },
        ],
    }

    app.button(key="nav_4_Cơ hội").click().run()
    assert not app.exception
    assert app.session_state["active_page"] == "Cơ hội"
    assert [metric.value for metric in app.metric] == ["45,000.00", "90,000,000", "1 / 1 / 1"]
    assert any("RULE_INTERACTIVE_EFFECTS" in w.value for w in app.warning)
    assert any("RULE_THERMODYNAMIC_BOUNDS" in w.value for w in app.warning)
    assert any("RULE_PF_CAPACITOR" in e.value for e in app.error)
    assert app.button(key="approve_opportunity_0").disabled is False
    assert app.button(key="approve_opportunity_1").disabled is False
    assert app.button(key="approve_opportunity_2").disabled is True
