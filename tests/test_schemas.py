"""Kiểm tra hợp đồng JSON, Pydantic, lời gọi công cụ và khai báo Gemini."""

import json
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest
from google.genai import types
from jsonschema import Draft202012Validator

import db
from agent import run_tool
from energy_baseline import BASELINE_DRIVERS, BASELINE_MODEL_TYPES
from schemas import SCHEMAS, TOOL_MODELS, TOOLS, NonRoutineAdjustment
from tools import FUEL_TYPES

ROOT = Path(__file__).resolve().parents[1]


def test_app_imports_in_a_clean_process():
    result = subprocess.run(
        [sys.executable, "-c", "import app"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_registry_matches_sdk_and_existing_mapping_access():
    assert len(TOOLS) == len(SCHEMAS) == len(TOOL_MODELS) == 14
    for declaration in TOOLS:
        name = declaration["name"]
        assert isinstance(declaration, types.FunctionDeclaration)
        assert declaration.name == name and declaration["description"]
        assert declaration["input_schema"] is SCHEMAS[name]
        Draft202012Validator.check_schema(SCHEMAS[name])
        wire = declaration.model_dump(mode="json", by_alias=True, exclude_none=True)
        assert wire["parametersJsonSchema"] == declaration.parameters_json_schema
        assert "$ref" not in json.dumps(wire)
    assert SCHEMAS["energy_balance"]["properties"]["fuel_type"]["enum"] == list(
        FUEL_TYPES
    )
    fields = SCHEMAS["energy_baseline"]["properties"]
    assert fields["drivers"]["items"]["enum"] == list(BASELINE_DRIVERS)
    assert fields["model_type"]["enum"] == list(BASELINE_MODEL_TYPES)


def test_all_parameters_have_descriptions_and_executable_examples():
    for model in [*TOOL_MODELS.values(), NonRoutineAdjustment]:
        properties = model.model_json_schema()["properties"]
        for field in properties.values():
            assert field["description"].strip() and field["examples"]
        sample = {key: field["examples"][0] for key, field in properties.items()}
        model.model_validate(sample)
        Draft202012Validator(model.model_json_schema()).validate(sample)


@pytest.mark.parametrize(
    ("name", "args"),
    [
        (
            "dashboard_data",
            {"level": "day", "start_date": "2025-02-29", "end_date": "2025-03-01"},
        ),
        (
            "dashboard_data",
            {"level": "day", "start_date": "2026-03-05", "end_date": "2026-03-04"},
        ),
        ("seu_analysis", {"threshold": True}),
        ("seu_analysis", {"threshold": 1.01}),
        ("energy_balance", {"fuel_type": None}),
        ("analyze_equipment_utilization", {"category": "pump"}),
        ("analyze_equipment_utilization", {"asset_code": "   "}),
        ("retrofit_isolation_mv", {"option": "option_a"}),
        ("retrofit_isolation_mv", {"option": "option_b", "energy_col": "kwh_chiller"}),
        ("audit_overview", {"scope_id": "other"}),
        ("math_eval", {"expression": "unknown + 2"}),
    ],
)
def test_invalid_tool_args_are_rejected_before_logging(name, args):
    assert "error" in run_tool(name, args, {})
    assert not db.DB_PATH.exists()


@pytest.mark.parametrize(
    "changes",
    [
        {"drivers": []},
        {"drivers": ["cdd", "cdd"]},
        {"baseline_end": "2026-08-01"},
        {
            "non_routine_adjustments": [
                {
                    "start_date": "2026-08-05",
                    "end_date": "2026-08-01",
                    "delta_kwh_per_day": 1,
                    "reason": "Bảo trì",
                }
            ]
        },
    ],
)
def test_enb_rejects_cross_field_errors(changes):
    args = {
        "baseline_start": "2026-01-01",
        "baseline_end": "2026-07-31",
        "reporting_start": "2026-08-01",
        "reporting_end": "2026-09-30",
        "energy_col": "kwh_total",
        "drivers": ["cdd"],
        **changes,
    }
    assert "error" in run_tool("energy_baseline", args, {})
    assert not db.DB_PATH.exists()


def test_new_tools_produce_scoped_results():
    store = {
        "run_scope_id": "sample",
        "mapping_confirmed": True,
        "df": pd.DataFrame(
            {"timestamp": pd.to_datetime(["2026-01-01"]), "kwh_total": [100]}
        ),
    }
    audit = run_tool("audit_overview", {}, store)
    assert audit["result"]["total_kwh"] == 100
    assert "reported_audit" in audit["result"]
    assert "dataset_summary" in audit["result"]
    assert "data_quality" in audit["result"]
    assert "seu_analysis" in audit["result"]
    math = run_tool("math_eval", {"expression": "(120 - 100) / 100 * 100"}, store)
    assert math["result"] == {"value": 20}
    for record in (audit, math):
        assert (
            db.get_run(record["run_id"], scope_id="sample")["result"]
            == record["result"]
        )
    for expression in ("1 / 0", "2 ** 5", "2 // 1", ". + 2"):
        assert (
            "error"
            in run_tool("math_eval", {"expression": expression}, store)["result"]
        )
