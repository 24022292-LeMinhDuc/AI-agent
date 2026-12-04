from __future__ import annotations

from fastapi.testclient import TestClient

import api.main as api
import db
from api.runtime import datasets


def test_upload_validate_and_execute_tool_with_scope_id(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "api-runs.db")
    datasets.clear()
    client = TestClient(api.app)
    payload = (
        "Date,Energy kWh\n"
        "2025-01-01,10\n"
        "2025-01-02,12\n"
        "2025-01-03,11\n"
    )

    uploaded = client.post(
        "/data/upload?scope_id=api-scope",
        files={"file": ("readings.csv", payload, "text/csv")},
    )
    assert uploaded.status_code == 200
    assert uploaded.json()["rows"] == 3
    assert uploaded.json()["scope_id"] == "api-scope"

    validated = client.post(
        "/data/validate",
        json={
            "scope_id": "api-scope",
            "mapping": {"Date": "timestamp", "Energy kWh": "kwh_total"},
        },
    )
    assert validated.status_code == 200
    assert validated.json()["valid"] is True

    result = client.post(
        "/tools/dataset_summary",
        json={"scope_id": "api-scope", "args": {}},
    )
    assert result.status_code == 200
    assert result.json()["run_id"] > 0
    assert result.json()["result"]["rows"] == 3
    assert client.get("/tools").status_code == 200
    datasets.clear()
