"""Kiểm tra repository SQLite/PostgreSQL và ghi vết các công cụ."""

import json
import os
import sqlite3
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Event
from uuid import uuid4

import pandas as pd
import pytest

import db
from agent import run_tool
from scripts.verify_numbers import verify_answer


def test_sqlite_pragmas_on_each_connection(tmp_path):
    for readonly in (False, False, True):
        with closing(db._connect(tmp_path / "wal.db", readonly=readonly)) as conn:
            for pragma, value in (("journal_mode", "wal"), ("synchronous", 1), ("busy_timeout", 15000), ("foreign_keys", 1)):
                assert conn.execute(f"PRAGMA {pragma}").fetchone()[0] == value


def test_readers_see_committed_data_while_a_writer_waits():
    committed = db.log_run("seed", {}, {"total": 1})
    attempted = Event()

    def write():
        attempted.set()
        return db.log_run("next", {}, {"total": 2})

    with ThreadPoolExecutor(max_workers=1) as pool, closing(db._connect()) as writer:
        writer.execute("BEGIN IMMEDIATE")
        try:
            writer.execute("UPDATE runs SET result_json='{}' WHERE run_id=?", (committed,))
            pending = pool.submit(write)
            assert attempted.wait(timeout=5)
            assert db.get_run(committed)["result"] == {"total": 1}
            assert not pending.done()
        finally:
            writer.commit()
        assert db.get_run(pending.result(timeout=15))["result"] == {"total": 2}
    assert db.get_run(committed)["result"] == {}


@pytest.mark.parametrize("backend", ["sqlite", "postgresql"])
def test_repository_concurrent_artifacts_and_decisions(backend, tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'selected.db').as_posix()}"
    if backend == "postgresql":
        url = os.environ.get("TEST_POSTGRES_URL", "")
        if not url:
            pytest.skip("Chỉ chạy khi có PostgreSQL kiểm thử qua TEST_POSTGRES_URL")
    monkeypatch.setenv("DATABASE_URL", url)
    scope = uuid4().hex
    result = {"summary": {"total_kwh": 710}, "sankey": {"links": list(range(25000))}}

    def write(index):
        db.save_decision("chiller", str(index), scope)
        return db.log_run("energy", {"index": index}, result, scope_id=scope)

    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(write, range(8)))
    assert len(set(ids)) == 8
    assert not db.get_runs(ids, scope_id="wrong-scope")
    assert db.latest_decisions(scope) == {"chiller": db.list_decisions(scope)[-1]["status"]}
    restored = db.get_runs(ids, scope_id=scope)
    assert restored.keys() == set(ids)
    for row in restored.values():
        assert row["result"] == json.loads(row["result_json"]) == result
    repo = db.repository()
    with repo.connection() as conn:
        row = repo.execute(conn, """SELECT r.result_json, a.payload FROM runs r
            JOIN run_artifacts a ON a.run_id = r.run_id WHERE r.run_id = %s""", (ids[0],)).fetchone()
    manifest = json.loads(row["result_json"])
    assert manifest["summary"] == {"summary": {"total_kwh": 710}}
    assert manifest["artifact"] == f"run_artifacts/{ids[0]}"
    assert len(row["result_json"].encode()) < 1024
    assert manifest["compressed_bytes"] == len(row["payload"]) < manifest["raw_bytes"]
    assert json.loads(zlib.decompress(row["payload"])) == result
    assert verify_answer(f"710 kWh [run_id: {ids[0]}]")["verified"]
    small_id = db.log_run("kpi", {}, {"peak_kw": 8}, scope_id=scope)
    other_id = db.log_run("profile", {}, result, scope_id=scope + "-other")
    batch = db.get_runs([ids[0], small_id, other_id, ids[0]], scope_id=scope)
    assert {rid: row["result"] for rid, row in batch.items()} == {
        ids[0]: result, small_id: {"peak_kw": 8},
    }


@pytest.mark.parametrize("payload", [None, b"invalid zlib", zlib.compress(b"invalid json")])
def test_missing_or_corrupt_artifact_reports_run_id(payload):
    run_id = db.log_run("profile", {}, {"series": [100] * 20000})
    with closing(db._connect()) as conn, conn:
        if payload is None:
            conn.execute("DELETE FROM run_artifacts WHERE run_id=?", (run_id,))
        else:
            conn.execute("UPDATE run_artifacts SET payload=? WHERE run_id=?", (payload, run_id))
    with pytest.raises(db.StorageError, match=rf"run {run_id}\b"):
        db.get_run(run_id)


def test_threshold_uses_utf8_bytes_and_handles_top_level_arrays():
    for size, codec in [(db.ARTIFACT_THRESHOLD, "json"), (db.ARTIFACT_THRESHOLD + 1, "zlib")]:
        # Dấu ngoặc và dấu nháy chiếm bốn byte.
        value = ["é" * ((size - 4) // 2) + "x" * ((size - 4) % 2)]
        rid = db.log_run("series", {}, value)
        with closing(db._connect()) as conn:
            row = conn.execute("SELECT result_codec FROM runs WHERE run_id=?", (rid,)).fetchone()
            assert row[0] == codec
        assert db.get_run(rid)["result"] == value


def test_long_summary_field_leaves_room_for_kpis():
    result = {"summary": {"notes": "x" * 52000, "total_kwh": 37, "peak_kw": 8}}
    run_id = db.log_run("profile", {}, result)
    with closing(db._connect()) as conn:
        row = conn.execute("SELECT result_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
    assert json.loads(row[0])["summary"] == {"summary": {"total_kwh": 37, "peak_kw": 8}}
    assert db.get_run(run_id)["result"] == result


def test_readonly_legacy_scopes_match_migration(tmp_path):
    path = tmp_path / "legacy.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE runs (run_id INTEGER PRIMARY KEY, ts TEXT, tool TEXT, args_json TEXT, result_json TEXT)")
        conn.execute("INSERT INTO runs VALUES (1, '', 'legacy', '{}', '42')")
    repo = db.RunRepository(sqlite_path=path)
    assert repo.get_runs([1], "", readonly=True)[1]["result"] == 42
    assert repo.get_runs([1], "plant", readonly=True) == {}
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0


def test_v1_history_is_readable_before_and_after_upgrade(tmp_path, monkeypatch):
    path = tmp_path / "v1.db"
    monkeypatch.setattr(db, "DB_PATH", path)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("""CREATE TABLE runs (run_id INTEGER PRIMARY KEY, ts TEXT, tool TEXT,
                        args_json TEXT, result_json TEXT, scope_id TEXT NOT NULL DEFAULT '')""")
        conn.execute("INSERT INTO runs VALUES (7, '', 'old', '{}', ?, 'plant')", ('{"total_kwh": 42}',))
        conn.execute("PRAGMA user_version = 1")
    assert verify_answer("42 kWh [run_id: 7]", path)["verified"]
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    assert db.get_run(7, scope_id="plant")["result"] == {"total_kwh": 42}
    assert db.get_run(7, scope_id="other") is None
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION


def test_failed_artifact_write_rolls_back_run():
    with closing(db._connect()) as conn, conn:
        conn.execute("""CREATE TRIGGER reject_artifact BEFORE INSERT ON run_artifacts
                        BEGIN SELECT RAISE(ABORT, 'write failed'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        db.log_run("test", {}, {"series": [10] * 25000})
    with closing(db._connect()) as conn:
        assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0


def test_database_logs_runs_and_decisions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Kiểm tra lưu, đọc lần chạy và ghi quyết định."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "runs.db")

    run_id = db.log_run("data_quality", {}, {"kwh_lighting": {"removed": 0}})
    run = db.get_run(run_id)
    db.save_decision("Tối ưu chiller", "Approve")
    decisions = db.list_decisions()

    assert run is not None
    assert run["run_id"] == run_id
    assert run["tool"] == "data_quality"
    assert run["args"] == {}
    assert run["result"] == {"kwh_lighting": {"removed": 0}}
    assert decisions[0]["opportunity_name"] == "Tối ưu chiller"
    assert decisions[0]["status"] == "Approve"
    assert decisions[0]["ts"]


def test_decisions_are_isolated_by_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Quyết định của session khác không xuất hiện trong scope hiện tại."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "runs.db")

    db.save_decision("Chiller", "Approve", scope_id="session-a")
    db.save_decision("Chiller", "Reject", scope_id="session-b")
    db.save_decision("Chiller", "Reject", scope_id="session-a")
    db.save_decision("Lighting", "Approve", scope_id="session-a")

    assert db.list_decisions("session-a")[0]["status"] == "Approve"
    assert db.list_decisions("session-b")[0]["status"] == "Reject"
    assert db.latest_decisions("session-a") == {"Chiller": "Reject", "Lighting": "Approve"}
    assert db.latest_decisions("session-b") == {"Chiller": "Reject"}
    assert db.latest_decisions("unknown") == {}


def test_existing_database_is_migrated_once_with_parallel_writers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nâng cấp cơ sở dữ liệu cũ đồng thời và giữ nguyên lịch sử."""
    db_path = tmp_path / "runs.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    with closing(sqlite3.connect(db_path)) as connection, connection:
        connection.execute(
            "CREATE TABLE runs (run_id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, "
            "tool TEXT NOT NULL, args_json TEXT NOT NULL, result_json TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO runs (ts, tool, args_json, result_json) VALUES (?, ?, ?, ?)",
            ("2025-01-01T00:00:00+00:00", "legacy", "{}", '{"ok": true}'),
        )
        connection.execute(
            "CREATE TABLE decisions (opportunity_name TEXT NOT NULL, status TEXT NOT NULL, ts TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO decisions VALUES (?, ?, ?)",
            ("Legacy", "Approve", "2025-01-01T00:00:00+00:00"),
        )

    def log_scoped_run(scope_id: str) -> int:
        return db.log_run("new", {}, {"ok": True}, scope_id=scope_id)

    scopes = [f"scope-{number}" for number in range(8)]
    with ThreadPoolExecutor(max_workers=len(scopes)) as workers:
        new_runs = list(workers.map(log_scoped_run, scopes))

    assert db.get_run(1)["result"] == {"ok": True}
    assert db.get_run(1, scope_id=scopes[0]) is None
    assert db.get_runs([1, *new_runs, new_runs[0]], scope_id=scopes[0]).keys() == {new_runs[0]}
    assert db.get_runs(new_runs).keys() == set(new_runs)
    with closing(sqlite3.connect(db_path)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION

    db.save_decision("New", "Reject", scope_id="scope-a")
    assert db.list_decisions()[0]["opportunity_name"] == "Legacy"
    assert db.list_decisions("scope-a")[0]["opportunity_name"] == "New"


def test_valid_tool_call_returns_run_id_and_is_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Kiểm tra tham số hợp lệ chạy công cụ và tạo bản ghi."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "runs.db")
    store = {
        "df": pd.DataFrame({"kwh_lighting": [100.0, 110.0]}),
        "config": {
            "tariff_vnd_per_kwh": 2_500,
            "emission_factor_kg_per_kwh": None,
            "opportunities": [
                {
                    "name": "LED",
                    "applies_to": "kwh_lighting",
                    "saving_pct": 0.12,
                    "capex_vnd": 30_000_000,
                }
            ]
        },
    }

    response = run_tool("data_quality", {}, store)
    saved_run = db.get_run(response["run_id"])

    assert response["run_id"]
    assert response["result"]["kwh_lighting"] == {
        "removed": 0,
        "interpolated": 0,
        "missing": 0,
    }
    assert saved_run is not None
    assert saved_run["tool"] == "data_quality"
    assert saved_run["result"] == response["result"]

    opportunities = run_tool("list_opportunities", {}, store)
    assert opportunities["result"][0]["assumption"].startswith("GIẢ ĐỊNH - cần kiểm chứng")


def test_dashboard_and_dataset_tools_use_confirmed_server_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dashboard và AI metadata dùng chung dataset, ghi run_id truy vết."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "runs.db")
    store = {
        "mapping_confirmed": True,
        "df": pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2025-01-01", "2025-01-02", "2025-02-01"]),
                "production_t": [10.0, 12.0, 15.0],
                "temp_c": [20.0, 21.0, 25.0],
                "kwh_production": [100.0, 120.0, 150.0],
                "kwh_chiller": [50.0, 60.0, 80.0],
            }
        ),
        "config": {"tariff_vnd_per_kwh": 2_000},
    }

    summary = run_tool("dataset_summary", {}, store)
    dashboard = run_tool(
        "dashboard_data",
        {"level": "day", "start_date": "2025-01-02", "end_date": "2025-01-02"},
        store,
    )

    assert summary["result"]["total_kwh"] == 560.0
    assert summary["result"]["date_start"] == "2025-01-01"
    assert dashboard["run_id"]
    assert len(dashboard["result"]["aggregated"]) == 1
    assert dashboard["result"]["summary"]["total_kwh"] == 180.0
    assert dashboard["result"]["summary"]["estimated_cost_vnd"] == 360_000.0


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("data_quality", {"unexpected": True}),
        ("seu_analysis", {"threshold": "0.8"}),
        (
            "compare_periods",
            {"month_a": "2025-1", "month_b": "2025-02"},
        ),
    ],
)
def test_invalid_tool_arguments_are_rejected_without_new_run(
    name: str,
    args: dict[str, object],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Kiểm tra args thừa, sai kiểu và sai định dạng không được ghi."""
    db_path = tmp_path / "runs.db"
    monkeypatch.setattr(db, "DB_PATH", db_path)
    initial_run_id = db.log_run("seed", {}, {"ok": True})
    store = {"df": object(), "config": {}}

    response = run_tool(name, args, store)

    assert "error" in response
    with sqlite3.connect(db_path) as connection:
        run_count = connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    assert run_count == 1
    assert db.get_run(initial_run_id) is not None


def test_v2_database_upgrades_with_mapping_templates_and_upserts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "v2.db"
    monkeypatch.setattr(db, "DB_PATH", path)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("""CREATE TABLE runs (run_id INTEGER PRIMARY KEY, ts TEXT, tool TEXT,
                        args_json TEXT, result_json TEXT, scope_id TEXT NOT NULL DEFAULT '',
                        result_codec TEXT NOT NULL DEFAULT 'json')""")
        conn.execute("""CREATE TABLE decisions (opportunity_name TEXT NOT NULL, status TEXT NOT NULL,
                        ts TEXT NOT NULL, scope_id TEXT NOT NULL DEFAULT '')""")
        conn.execute("CREATE TABLE run_artifacts (run_id INTEGER PRIMARY KEY, payload BLOB NOT NULL)")
        conn.execute("INSERT INTO runs VALUES (3, '', 'legacy_v2', '{}', '{\"ok\": true}', 'site', 'json')")
        conn.execute("PRAGMA user_version = 2")

    assert db.list_mapping_templates() == []
    tid = db.save_mapping_template("Nhà máy B", ["Ngay", "Dien_kWh"], {"Ngay": "timestamp", "Dien_kWh": "kwh_total"})
    tid_updated = db.save_mapping_template("Nhà máy B", ["Dien_kWh", "Ngay"], {"Ngay": "timestamp", "Dien_kWh": "kwh_chiller"}, {"Dien_kWh": 1000.0})
    assert tid_updated == tid
    templates = db.list_mapping_templates("nha may b")
    assert len(templates) == 1
    assert templates[0]["mapping"]["Dien_kWh"] == "kwh_chiller"
    assert templates[0]["unit_factors"] == {"Dien_kWh": 1000.0}
    assert db.get_run(3, scope_id="site")["result"] == {"ok": True}
    assert db.delete_mapping_template(tid) is True
    assert db.list_mapping_templates() == []
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
