"""Kiểm tra nâng cấp schema DB lên Asset Register, CRUD và validation Pydantic."""

from __future__ import annotations

import math
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest
from pydantic import ValidationError

import db
from schemas import EQUIPMENT_CATEGORIES, EquipmentAssetRecord


def _create_v5_database(path: Path) -> None:
    """Tạo file SQLite mẫu ở SCHEMA_VERSION = 5 với dữ liệu sẵn có."""
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            """CREATE TABLE runs (
                run_id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT NOT NULL,
                tool TEXT NOT NULL,
                args_json TEXT NOT NULL,
                result_json TEXT NOT NULL,
                scope_id TEXT NOT NULL DEFAULT '',
                result_codec TEXT NOT NULL DEFAULT 'json'
            )"""
        )
        conn.execute(
            """CREATE TABLE decisions (
                opportunity_name TEXT NOT NULL,
                status TEXT NOT NULL,
                ts TEXT NOT NULL,
                scope_id TEXT NOT NULL DEFAULT ''
            )"""
        )
        conn.execute(
            "CREATE INDEX decisions_scope_name ON decisions (scope_id, opportunity_name)"
        )
        conn.execute(
            """CREATE TABLE run_artifacts (
                run_id INTEGER PRIMARY KEY REFERENCES runs(run_id) ON DELETE CASCADE,
                payload BLOB NOT NULL
            )"""
        )
        conn.execute(
            """CREATE TABLE mapping_templates (
                template_id INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_name TEXT NOT NULL,
                columns_signature TEXT NOT NULL,
                mapping_json TEXT NOT NULL,
                unit_factors_json TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL,
                UNIQUE (customer_name, columns_signature)
            )"""
        )
        conn.execute(
            """CREATE TABLE facility_memory (
                facility_id TEXT NOT NULL,
                "key" TEXT NOT NULL,
                content TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (facility_id, "key")
            )"""
        )
        conn.execute(
            """CREATE TABLE project_configs (
                project_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                config_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )"""
        )
        conn.execute(
            "INSERT INTO runs (run_id, ts, tool, args_json, result_json, scope_id, result_codec) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                10,
                "2026-01-15T08:00:00+00:00",
                "energy_balance",
                "{}",
                '{"total_kwh": 125000.0}',
                "plant-v5",
                "json",
            ),
        )
        conn.execute(
            "INSERT INTO decisions (opportunity_name, status, ts, scope_id) VALUES (?, ?, ?, ?)",
            ("Lắp biến tần bơm nước lạnh", "Approve", "2026-01-15T09:00:00+00:00", "plant-v5"),
        )
        conn.execute(
            "INSERT INTO project_configs (project_id, name, config_json, updated_at) VALUES (?, ?, ?, ?)",
            ("proj-v5", "Nhà máy mẫu v5", '{"tariff_vnd_per_kwh": 2200}', "2026-01-15T08:00:00+00:00"),
        )
        conn.execute("PRAGMA user_version = 5")


def test_v5_database_migrates_preserving_runs_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "legacy_v5.db"
    _create_v5_database(db_path)
    monkeypatch.setattr(db, "DB_PATH", db_path)

    # Đọc trước khi nâng cấp không làm hỏng dữ liệu cũ và trả về danh sách rỗng.
    assert db.list_equipment_assets("proj-v5") == []
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 5

    # Kết nối ghi kích hoạt migration lên SCHEMA_VERSION mới.
    with closing(db._connect(db_path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        # Gọi lại lần nữa để bảo đảm tính lũy đẳng.
        db._ensure_schema(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION

        columns = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(equipment_assets)").fetchall()
        }
        assert columns == {
            "id",
            "project_id",
            "asset_code",
            "name",
            "category",
            "rated_power_kw",
            "rated_capacity",
            "capacity_unit",
            "has_vfd",
            "efficiency_rated",
            "operating_hours_yr",
            "install_year",
            "notes",
            "created_at",
            "updated_at",
        }
        indexes = {
            row["name"]
            for row in conn.execute("PRAGMA index_list(equipment_assets)").fetchall()
        }
        assert "equipment_assets_project" in indexes

    assert db.SCHEMA_VERSION == 6
    saved_run = db.get_run(10, scope_id="plant-v5")
    assert saved_run is not None
    assert saved_run["tool"] == "energy_balance"
    assert saved_run["result"] == {"total_kwh": 125000.0}
    assert db.latest_decisions("plant-v5") == {"Lắp biến tần bơm nước lạnh": "Approve"}
    assert db.get_project("proj-v5")["name"] == "Nhà máy mẫu v5"


def test_equipment_assets_crud_lifecycle_and_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "assets.db")

    first = EquipmentAssetRecord(
        asset_code=" CH-01 ",
        name="Chiller trung tâm 1",
        category="chiller",
        rated_power_kw=180.0,
        rated_capacity=350.0,
        capacity_unit="RT",
        has_vfd=True,
        efficiency_rated=0.88,
        operating_hours_yr=4800.0,
        install_year=2020,
        notes="Chạy nền",
    )
    second = {
        "asset_code": "MTR-01",
        "name": "Bơm nước giải nhiệt",
        "category": "motor",
        "rated_power_kw": 22,
        "has_vfd": False,
    }

    inserted = db.upsert_equipment_assets("proj-a", [first, second])
    assert len(inserted) == 2
    assert inserted[0]["asset_code"] == "CH-01"
    assert inserted[0]["has_vfd"] is True
    assert inserted[1]["asset_code"] == "MTR-01"
    assert inserted[1]["has_vfd"] is False
    chiller_id = inserted[0]["id"]
    chiller_created_at = inserted[0]["created_at"]

    # Cô lập giữa các project_id
    other_inserted = db.upsert_equipment_assets(
        "proj-b",
        [
            {
                "asset_code": "CH-01",
                "name": "Chiller dự án B",
                "category": "chiller",
                "rated_power_kw": 90.0,
            }
        ],
    )
    assert len(other_inserted) == 1
    assert other_inserted[0]["project_id"] == "proj-b"

    # Upsert cập nhật giữ nguyên id và created_at, tăng updated_at
    time.sleep(0.01)
    updated = db.upsert_equipment_assets(
        "proj-a",
        [
            {
                "asset_code": "CH-01",
                "name": "Chiller trung tâm 1 (đã hiệu chỉnh)",
                "category": "chiller",
                "rated_power_kw": 185.0,
                "has_vfd": True,
                "efficiency_rated": 0.9,
            }
        ],
    )
    assert updated[0]["id"] == chiller_id
    assert updated[0]["created_at"] == chiller_created_at
    assert updated[0]["updated_at"] != chiller_created_at
    assert updated[0]["rated_power_kw"] == 185.0
    assert updated[0]["name"] == "Chiller trung tâm 1 (đã hiệu chỉnh)"

    listed_a = db.list_equipment_assets("proj-a")
    assert [item["asset_code"] for item in listed_a] == ["CH-01", "MTR-01"]
    assert all(EquipmentAssetRecord.model_validate(item) for item in listed_a)

    # Không thể xóa thiết bị của dự án khác
    assert db.delete_equipment_asset("proj-b", chiller_id) is False
    assert db.delete_equipment_asset("proj-a", chiller_id) is True
    assert db.delete_equipment_asset("proj-a", chiller_id) is False
    assert [item["asset_code"] for item in db.list_equipment_assets("proj-a")] == ["MTR-01"]

    # replace_equipment_assets giữ nguyên dữ liệu khi đầu vào lỗi
    with pytest.raises(ValidationError):
        db.replace_equipment_assets(
            "proj-a",
            [{"asset_code": "BAD", "name": "Lỗi", "category": "motor", "rated_power_kw": -5.0}],
        )
    assert [item["asset_code"] for item in db.list_equipment_assets("proj-a")] == ["MTR-01"]

    # replace_equipment_assets từ chối trùng asset_code trong cùng danh sách
    with pytest.raises(ValueError, match="Trùng mã thiết bị"):
        db.replace_equipment_assets(
            "proj-a",
            [
                {"asset_code": "DUP", "name": "A", "category": "motor", "rated_power_kw": 5.0},
                {"asset_code": "DUP", "name": "B", "category": "motor", "rated_power_kw": 6.0},
            ],
        )
    assert [item["asset_code"] for item in db.list_equipment_assets("proj-a")] == ["MTR-01"]

    # replace_equipment_assets thay thế toàn bộ cho đúng dự án và không ảnh hưởng dự án khác
    replaced = db.replace_equipment_assets(
        "proj-a",
        [
            {"asset_code": "BLR-01", "name": "Lò hơi", "category": "boiler", "rated_power_kw": 45.0},
            {"asset_code": "AC-01", "name": "Máy nén khí", "category": "compressor", "rated_power_kw": 75.0},
        ],
    )
    assert [item["asset_code"] for item in replaced] == ["BLR-01", "AC-01"]
    assert [item["asset_code"] for item in db.list_equipment_assets("proj-a")] == ["AC-01", "BLR-01"]
    assert [item["asset_code"] for item in db.list_equipment_assets("proj-b")] == ["CH-01"]

    # Thay thế bằng danh sách rỗng sẽ xóa sạch danh mục của dự án đó
    assert db.replace_equipment_assets("proj-a", []) == []
    assert db.list_equipment_assets("proj-a") == []
    assert len(db.list_equipment_assets("proj-b")) == 1


def test_equipment_assets_unique_constraint_enforced_in_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "unique.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)

    with closing(db._connect(db_path)) as conn:
        with conn:
            conn.execute(
                """INSERT INTO equipment_assets (
                    project_id, asset_code, name, category, rated_power_kw, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                ("proj-1", "PUMP-01", "Bơm 1", "motor", 15.0, "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
            )
        # Cùng asset_code nhưng khác project_id vẫn hợp lệ
        with conn:
            conn.execute(
                """INSERT INTO equipment_assets (
                    project_id, asset_code, name, category, rated_power_kw, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                ("proj-2", "PUMP-01", "Bơm 1 dự án 2", "motor", 15.0, "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
            )
        # Trùng (project_id, asset_code) phải bị SQLite từ chối
        with pytest.raises(sqlite3.IntegrityError):
            with conn:
                conn.execute(
                    """INSERT INTO equipment_assets (
                        project_id, asset_code, name, category, rated_power_kw, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    ("proj-1", "PUMP-01", "Bơm trùng", "motor", 18.0, "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
                )


def test_equipment_asset_record_validation() -> None:
    for idx, category in enumerate(EQUIPMENT_CATEGORIES):
        record = EquipmentAssetRecord(
            asset_code=f"EQ-{idx}",
            name=f"Thiết bị {idx}",
            category=category,  # type: ignore[arg-type]
            rated_power_kw=10,
            efficiency_rated=1.0,
            operating_hours_yr=8784.0 if idx % 2 == 0 else 0.0,
        )
        assert record.rated_power_kw == 10.0

    invalid_cases = [
        {"asset_code": "A1", "name": "M", "category": "motor", "rated_power_kw": 0.0},
        {"asset_code": "A1", "name": "M", "category": "motor", "rated_power_kw": -1.0},
        {"asset_code": "A1", "name": "M", "category": "motor", "rated_power_kw": "10"},
        {"asset_code": "A1", "name": "M", "category": "motor", "rated_power_kw": True},
        {"asset_code": "A1", "name": "M", "category": "motor", "rated_power_kw": math.nan},
        {"asset_code": "A1", "name": "M", "category": "pump", "rated_power_kw": 10.0},
        {"asset_code": "A1", "name": "M", "category": "motor", "rated_power_kw": 10.0, "has_vfd": 1},
        {"asset_code": "A1", "name": "M", "category": "motor", "rated_power_kw": 10.0, "efficiency_rated": 0.0},
        {"asset_code": "A1", "name": "M", "category": "motor", "rated_power_kw": 10.0, "efficiency_rated": 1.01},
        {"asset_code": "A1", "name": "M", "category": "motor", "rated_power_kw": 10.0, "operating_hours_yr": -0.1},
        {"asset_code": "A1", "name": "M", "category": "motor", "rated_power_kw": 10.0, "operating_hours_yr": 8784.1},
        {"asset_code": "   ", "name": "M", "category": "motor", "rated_power_kw": 10.0},
        {"asset_code": "A1", "name": "M", "category": "motor", "rated_power_kw": 10.0, "extra_field": 1},
    ]
    for payload in invalid_cases:
        with pytest.raises(ValidationError):
            EquipmentAssetRecord.model_validate(payload)
