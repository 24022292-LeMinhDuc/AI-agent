"""Repository lưu lịch sử chạy công cụ và quyết định trong SQLite hoặc PostgreSQL."""

from __future__ import annotations

import json
import math
import os
import sqlite3
import time
from uuid import uuid4
import zlib
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

import numpy as np
import pandas as pd
import psycopg
from psycopg.rows import dict_row

from analytics.utils import normalize_label

if TYPE_CHECKING:
    from schemas import EquipmentAssetRecord

DB_PATH = Path(__file__).with_name("runs.db")
SCHEMA_VERSION = 6
ARTIFACT_THRESHOLD = 50 * 1024


class StorageError(RuntimeError):
    """Không đọc hoặc ghi được dữ liệu của repository."""


def _json_safe(value: Any) -> Any:
    """Chuyển kết quả pandas và NumPy sang kiểu JSON."""
    if value is None or value is pd.NA or value is pd.NaT:
        return None
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, pd.DataFrame):
        return _json_safe(value.to_dict())
    if isinstance(value, pd.Series):
        return _json_safe(value.to_dict())
    if isinstance(value, np.ndarray):
        return _json_safe(value.tolist())
    if isinstance(value, np.generic):
        return _json_safe(value.item())
    if isinstance(value, (datetime, date, pd.Timestamp)):
        return value.isoformat()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _ensure_schema(connection: sqlite3.Connection) -> None:
    """Nâng cấp cấu trúc trong một giao dịch, giữ lại lịch sử cũ."""
    if connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION:
        return

    with connection:
        connection.execute("BEGIN IMMEDIATE")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version == SCHEMA_VERSION:
            return
        if version not in (0, 1, 2, 3, 4, 5):
            raise sqlite3.NotSupportedError(
                f"Phiên bản SQLite của ứng dụng không được hỗ trợ: {version}."
            )
        if version < 2:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    tool TEXT NOT NULL,
                    args_json TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    scope_id TEXT NOT NULL DEFAULT ''
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS decisions (
                    opportunity_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    ts TEXT NOT NULL,
                    scope_id TEXT NOT NULL DEFAULT ''
                )
                """
            )
            for table in ("runs", "decisions"):
                columns = {
                    row["name"] for row in connection.execute(f"PRAGMA table_info({table})")
                }
                if "scope_id" not in columns:
                    connection.execute(
                        f"ALTER TABLE {table} ADD COLUMN scope_id TEXT NOT NULL DEFAULT ''"
                    )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS decisions_scope_name ON decisions (scope_id, opportunity_name)"
            )
            run_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(runs)")
            }
            if "result_codec" not in run_columns:
                connection.execute(
                    "ALTER TABLE runs ADD COLUMN result_codec TEXT NOT NULL DEFAULT 'json'"
                )
            connection.execute("""
                CREATE TABLE IF NOT EXISTS run_artifacts (
                    run_id INTEGER PRIMARY KEY REFERENCES runs(run_id) ON DELETE CASCADE,
                    payload BLOB NOT NULL
                )
            """)
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS mapping_templates (
                template_id INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_name TEXT NOT NULL,
                columns_signature TEXT NOT NULL,
                mapping_json TEXT NOT NULL,
                unit_factors_json TEXT NOT NULL DEFAULT '{}',
                updated_at TEXT NOT NULL,
                UNIQUE (customer_name, columns_signature)
            )
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS mapping_templates_customer ON mapping_templates (customer_name)"
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS facility_memory (
                facility_id TEXT NOT NULL,
                "key" TEXT NOT NULL,
                content TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (facility_id, "key")
            )"""
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS facility_memory_recent ON facility_memory (facility_id, updated_at)"
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS project_configs (
                project_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                config_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS equipment_assets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_id TEXT NOT NULL,
                asset_code TEXT NOT NULL,
                name TEXT NOT NULL,
                category TEXT NOT NULL CHECK (
                    category IN ('motor', 'chiller', 'boiler', 'compressor', 'hvac', 'lighting', 'other')
                ),
                rated_power_kw REAL NOT NULL CHECK (rated_power_kw > 0),
                rated_capacity REAL CHECK (rated_capacity IS NULL OR rated_capacity >= 0),
                capacity_unit TEXT,
                has_vfd INTEGER NOT NULL DEFAULT 0 CHECK (has_vfd IN (0, 1)),
                efficiency_rated REAL CHECK (
                    efficiency_rated IS NULL OR (efficiency_rated > 0 AND efficiency_rated <= 1.0)
                ),
                operating_hours_yr REAL CHECK (
                    operating_hours_yr IS NULL OR (operating_hours_yr >= 0 AND operating_hours_yr <= 8784)
                ),
                install_year INTEGER CHECK (
                    install_year IS NULL OR (install_year >= 1900 AND install_year <= 2100)
                ),
                notes TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE (project_id, asset_code)
            )"""
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS equipment_assets_project ON equipment_assets (project_id)"
        )
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _connect(path: Path | None = None, *, readonly: bool = False) -> sqlite3.Connection:
    """Mở SQLite trên đĩa. Chỉ kết nối ghi được phép nâng phiên bản schema."""
    path = DB_PATH if path is None else path
    if readonly:
        connection = sqlite3.connect(
            path.resolve().as_uri() + "?mode=ro", uri=True, timeout=15
        )
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(path, timeout=15)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA busy_timeout=15000")
        connection.execute("PRAGMA foreign_keys=ON")
        if not readonly:
            # Khi nhiều tiến trình cùng chuyển một file mới sang WAL, SQLite
            # có thể trả SQLITE_BUSY ngay cả trước khi busy_timeout có hiệu lực.
            deadline = time.monotonic() + 15
            while True:
                try:
                    mode = connection.execute("PRAGMA journal_mode=WAL").fetchone()[0]
                    if mode != "wal":
                        raise StorageError("Không bật được WAL cho SQLite.")
                    break
                except sqlite3.OperationalError as exc:
                    if (
                        getattr(exc, "sqlite_errorcode", 0) & 255 != sqlite3.SQLITE_BUSY
                        or time.monotonic() >= deadline
                    ):
                        raise
                    time.sleep(0.05)
        connection.execute("PRAGMA synchronous=NORMAL")
        if not readonly:
            _ensure_schema(connection)
    except Exception:
        connection.close()
        raise
    return connection


def _ensure_postgres_schema(conn: psycopg.Connection[dict[str, Any]]) -> None:
    """Khởi tạo bảng một lần, kể cả khi nhiều tiến trình khởi động đồng thời."""

    def _create_mapping_templates_pg() -> None:
        conn.execute("""CREATE TABLE IF NOT EXISTS mapping_templates (
            template_id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            customer_name TEXT NOT NULL,
            columns_signature TEXT NOT NULL,
            mapping_json TEXT NOT NULL,
            unit_factors_json TEXT NOT NULL DEFAULT '{}',
            updated_at TEXT NOT NULL,
            UNIQUE (customer_name, columns_signature)
        )""")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS mapping_templates_customer ON mapping_templates(customer_name)"
        )

    def _create_facility_memory_pg() -> None:
        conn.execute("""CREATE TABLE IF NOT EXISTS facility_memory (
            facility_id TEXT NOT NULL,
            "key" TEXT NOT NULL,
            content TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (facility_id, "key")
        )""")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS facility_memory_recent ON facility_memory(facility_id, updated_at)"
        )

    def _create_project_configs_pg() -> None:
        conn.execute("""CREATE TABLE IF NOT EXISTS project_configs (
            project_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            config_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""")

    def _create_equipment_assets_pg() -> None:
        conn.execute("""CREATE TABLE IF NOT EXISTS equipment_assets (
            id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
            project_id TEXT NOT NULL,
            asset_code TEXT NOT NULL,
            name TEXT NOT NULL,
            category TEXT NOT NULL CHECK (
                category IN ('motor', 'chiller', 'boiler', 'compressor', 'hvac', 'lighting', 'other')
            ),
            rated_power_kw DOUBLE PRECISION NOT NULL CHECK (rated_power_kw > 0),
            rated_capacity DOUBLE PRECISION CHECK (rated_capacity IS NULL OR rated_capacity >= 0),
            capacity_unit TEXT,
            has_vfd INTEGER NOT NULL DEFAULT 0 CHECK (has_vfd IN (0, 1)),
            efficiency_rated DOUBLE PRECISION CHECK (
                efficiency_rated IS NULL OR (efficiency_rated > 0 AND efficiency_rated <= 1.0)
            ),
            operating_hours_yr DOUBLE PRECISION CHECK (
                operating_hours_yr IS NULL OR (operating_hours_yr >= 0 AND operating_hours_yr <= 8784)
            ),
            install_year INTEGER CHECK (
                install_year IS NULL OR (install_year >= 1900 AND install_year <= 2100)
            ),
            notes TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (project_id, asset_code)
        )""")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS equipment_assets_project ON equipment_assets(project_id)"
        )

    def check_version() -> int | None:
        row = conn.execute("SELECT version FROM energy_schema_version").fetchone()
        if row is None:
            return None
        version = int(row["version"])
        if version not in (2, 3, 4, 5, SCHEMA_VERSION):
            raise StorageError(
                f"Phiên bản schema PostgreSQL chưa được hỗ trợ: {version}."
            )
        return version

    exists = conn.execute(
        "SELECT to_regclass('energy_schema_version') IS NOT NULL AS present"
    ).fetchone()
    if exists and exists["present"] and check_version() == SCHEMA_VERSION:
        return
    # Khóa theo ứng dụng, chỉ dùng trong giao dịch khởi tạo schema.
    conn.execute("SELECT pg_advisory_xact_lock(1685241951, 1024)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS energy_schema_version (version INTEGER NOT NULL)"
    )
    version = check_version()
    if version == SCHEMA_VERSION:
        return
    if version in (2, 3, 4, 5):
        if version == 2:
            _create_mapping_templates_pg()
        if version in (2, 3):
            _create_facility_memory_pg()
        if version in (2, 3, 4):
            _create_project_configs_pg()
        _create_equipment_assets_pg()
        conn.execute("UPDATE energy_schema_version SET version = %s", (SCHEMA_VERSION,))
        return
    conn.execute("""CREATE TABLE runs (
        run_id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, ts TEXT NOT NULL,
        tool TEXT NOT NULL, args_json TEXT NOT NULL, result_json TEXT NOT NULL,
        scope_id TEXT NOT NULL DEFAULT '', result_codec TEXT NOT NULL DEFAULT 'json'
    )""")
    conn.execute("""CREATE TABLE decisions (
        decision_id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
        opportunity_name TEXT NOT NULL, status TEXT NOT NULL, ts TEXT NOT NULL, scope_id TEXT NOT NULL DEFAULT ''
    )""")
    conn.execute(
        "CREATE INDEX decisions_scope_name ON decisions(scope_id, opportunity_name)"
    )
    conn.execute("""CREATE TABLE run_artifacts (
        run_id BIGINT PRIMARY KEY REFERENCES runs(run_id) ON DELETE CASCADE, payload BYTEA NOT NULL
    )""")
    _create_mapping_templates_pg()
    _create_facility_memory_pg()
    _create_project_configs_pg()
    _create_equipment_assets_pg()
    conn.execute("INSERT INTO energy_schema_version VALUES (%s)", (SCHEMA_VERSION,))


def _kpi_summary(result: Any) -> dict:
    """Giữ KPI nhỏ trong manifest. Chuỗi số đo đầy đủ nằm trong artifact."""
    summary: dict = {}
    if not isinstance(result, dict):
        return summary
    budget = 8192
    for key in dict.fromkeys(["summary", "kpis", "totals", *result]):
        if key not in result:
            continue
        value = result[key]
        if isinstance(value, dict) and key in ("summary", "kpis", "totals"):
            remaining = budget - len(json.dumps({key: {}}, ensure_ascii=False).encode("utf-8"))
            kept = {}
            for name, metric in value.items():
                if isinstance(metric, (dict, list)) or (isinstance(metric, str) and len(metric) > remaining):
                    continue
                size = len(json.dumps({name: metric}, ensure_ascii=False).encode("utf-8"))
                if size <= remaining:
                    kept[name] = metric
                    remaining -= size
            value = kept
        elif isinstance(value, (list, dict)) or (isinstance(value, str) and len(value) > budget):
            continue
        size = len(json.dumps({key: value}, ensure_ascii=False).encode("utf-8"))
        if size <= budget:
            summary[key] = value
            budget -= size
    return summary


class RunRepository:
    """Dùng một giao dịch cho mỗi thao tác và một kết nối riêng cho mỗi caller."""

    def __init__(self, url: str = "", *, sqlite_path: Path | None = None):
        self.postgres = url.startswith(("postgresql://", "postgres://"))
        self.url = url
        self.path = sqlite_path or DB_PATH
        if url.startswith("sqlite:///"):
            location = unquote(url[len("sqlite:///") :])
            if not location or location == ":memory:" or "?" in url or "#" in url:
                raise StorageError("DATABASE_URL SQLite cần trỏ tới một file trên đĩa.")
            self.path = Path(location)
        elif url and not self.postgres:
            raise StorageError("DATABASE_URL cần dùng sqlite:/// hoặc postgresql://.")

    @contextmanager
    def connection(self, *, readonly: bool = False) -> Iterator[Any]:
        if self.postgres:
            try:
                with psycopg.connect(
                    self.url, row_factory=dict_row, connect_timeout=15
                ) as conn:
                    conn.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
                    if readonly:
                        conn.execute("SET TRANSACTION READ ONLY")
                    else:
                        _ensure_postgres_schema(conn)
                    yield conn
            except psycopg.Error as exc:
                raise StorageError(
                    "Không thể truy cập kho PostgreSQL. Kiểm tra kết nối và quyền truy cập."
                ) from exc
        else:
            with (
                closing(_connect(self.path, readonly=readonly)) as sqlite_conn,
                sqlite_conn,
            ):
                yield sqlite_conn

    def execute(self, conn: Any, sql: str, params: tuple = ()) -> Any:
        # Chỉ chuyển placeholder của SQL tĩnh. Giá trị luôn do driver bind.
        return conn.execute(sql if self.postgres else sql.replace("%s", "?"), params)

    def log_run(
        self, tool: str, args: dict[str, Any], result: Any, scope_id: str
    ) -> int:
        args_json = json.dumps(_json_safe(args), ensure_ascii=False, allow_nan=False)
        safe = _json_safe(result)
        raw = json.dumps(
            safe, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
        compressed = zlib.compress(raw) if len(raw) > ARTIFACT_THRESHOLD else None
        summary = _kpi_summary(safe) if compressed is not None else {}
        with self.connection() as conn:
            row = self.execute(
                conn,
                """INSERT INTO runs (ts, tool, args_json, result_json, scope_id, result_codec)
                VALUES (%s, %s, %s, %s, %s, %s) RETURNING run_id""",
                (
                    datetime.now(UTC).isoformat(),
                    tool,
                    args_json,
                    raw.decode() if compressed is None else "{}",
                    scope_id,
                    "json" if compressed is None else "zlib",
                ),
            ).fetchone()
            run_id = row["run_id"]
            if compressed is not None:
                manifest = {
                    "artifact": f"run_artifacts/{run_id}",
                    "codec": "zlib",
                    "raw_bytes": len(raw),
                    "compressed_bytes": len(compressed),
                    "summary": summary,
                }
                self.execute(
                    conn,
                    "INSERT INTO run_artifacts(run_id, payload) VALUES (%s, %s)",
                    (run_id, compressed),
                )
                self.execute(
                    conn,
                    "UPDATE runs SET result_json = %s WHERE run_id = %s",
                    (json.dumps(manifest, ensure_ascii=False), run_id),
                )
        return run_id

    def get_runs(
        self,
        run_ids: Iterable[int],
        scope_id: str | None = None,
        *,
        readonly: bool = False,
    ) -> dict[int, dict[str, Any]]:
        ids = tuple(dict.fromkeys(run_ids))
        results: dict[int, dict[str, Any]] = {}
        if not ids:
            return results
        with self.connection(readonly=readonly) as conn:
            legacy = (
                readonly
                and not self.postgres
                and conn.execute("PRAGMA user_version").fetchone()[0] < 2
            )
            scope_column = "r.scope_id"
            if legacy and scope_id is not None:
                columns = {row["name"] for row in conn.execute("PRAGMA table_info(runs)")}
                if "scope_id" not in columns:
                    # Khi nâng cấp schema cũ, các bản ghi này nhận scope rỗng.
                    scope_column = "''"
            fields = (
                "'json' AS result_codec, NULL AS payload"
                if legacy
                else "r.result_codec, a.payload"
            )
            join = "" if legacy else " LEFT JOIN run_artifacts a ON a.run_id = r.run_id"
            for offset in range(0, len(ids), 500):
                batch = ids[offset : offset + 500]
                params: tuple = batch
                placeholders = ", ".join(["%s"] * len(batch))
                sql = (
                    f"SELECT r.run_id, r.ts, r.tool, r.args_json, r.result_json, {fields} FROM runs r{join} "
                    f"WHERE r.run_id IN ({placeholders})"
                )
                if scope_id is not None:
                    sql += f" AND {scope_column} = %s"
                    params += (scope_id,)
                for row in self.execute(conn, sql, params):
                    record = dict(row)
                    codec, payload = record.pop("result_codec"), record.pop("payload")
                    if codec == "zlib" and payload is not None:
                        try:
                            record["result_json"] = zlib.decompress(payload).decode(
                                "utf-8"
                            )
                        except (zlib.error, UnicodeError) as exc:
                            raise StorageError(
                                f"Artifact của run {record['run_id']} bị hỏng."
                            ) from exc
                    elif codec != "json":
                        raise StorageError(
                            f"Không thể đọc artifact của run {record['run_id']}."
                        )
                    try:
                        record["result"] = json.loads(record["result_json"])
                    except json.JSONDecodeError as exc:
                        raise StorageError(
                            f"Kết quả lưu trữ của run {record['run_id']} không phải JSON hợp lệ."
                        ) from exc
                    record["args"] = json.loads(record["args_json"])
                    results[record["run_id"]] = record
        return results

    def save_decision(self, name: str, status: str, scope_id: str) -> None:
        with self.connection() as conn:
            self.execute(
                conn,
                "INSERT INTO decisions (opportunity_name, status, ts, scope_id) VALUES (%s, %s, %s, %s)",
                (name, status, datetime.now(UTC).isoformat(), scope_id),
            )

    def save_facility_memory(self, facility_id: str, key: str, content: str) -> None:
        """Create or update one confirmed memory item for a facility."""
        facility = str(facility_id).strip()
        memory_key = str(key).strip()
        note = str(content).strip()
        if not facility or len(facility) > 200:
            raise ValueError("facility_id must contain 1 to 200 characters.")
        if not memory_key or len(memory_key) > 100:
            raise ValueError("Memory key must contain 1 to 100 characters.")
        if not note or len(note) > 4000:
            raise ValueError("Memory content must contain 1 to 4000 characters.")
        with self.connection() as conn:
            self.execute(
                conn,
                """INSERT INTO facility_memory (facility_id, "key", content, updated_at)
                   VALUES (%s, %s, %s, %s)
                   ON CONFLICT (facility_id, "key") DO UPDATE SET
                       content = excluded.content, updated_at = excluded.updated_at""",
                (facility, memory_key, note, datetime.now(UTC).isoformat()),
            )

    def get_facility_memory(
        self, facility_id: str, *, limit: int = 20
    ) -> list[dict[str, str]]:
        """Return the most recently updated memory items for one facility."""
        facility = str(facility_id).strip()
        if not facility or len(facility) > 200:
            return []
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("Memory limit must be between 1 and 100.")
        if not self.postgres and not self.path.exists():
            return []
        with self.connection() as conn:
            rows = self.execute(
                conn,
                'SELECT "key" AS key, content, updated_at FROM facility_memory '
                'WHERE facility_id = %s ORDER BY updated_at DESC, "key" ASC LIMIT %s',
                (facility, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def create_project(
        self, name: str, config: Mapping[str, Any], project_id: str | None = None
    ) -> dict[str, Any]:
        project_name = str(name).strip()
        if not project_name or len(project_name) > 200:
            raise ValueError("Tên dự án cần có từ 1 đến 200 ký tự.")
        if not isinstance(config, Mapping):
            raise ValueError("Cấu hình dự án cần là một bảng.")
        identifier = str(project_id or uuid4().hex).strip()
        if not identifier or len(identifier) > 200:
            raise ValueError("project_id cần có từ 1 đến 200 ký tự.")
        config_json = json.dumps(
            _json_safe(dict(config)), ensure_ascii=False, allow_nan=False
        )
        updated_at = datetime.now(UTC).isoformat()
        with self.connection() as conn:
            self.execute(
                conn,
                "INSERT INTO project_configs (project_id, name, config_json, updated_at) "
                "VALUES (%s, %s, %s, %s)",
                (identifier, project_name, config_json, updated_at),
            )
        return {
            "project_id": identifier,
            "name": project_name,
            "config": json.loads(config_json),
            "updated_at": updated_at,
        }

    def save_project_config(
        self, project_id: str, name: str, config: Mapping[str, Any]
    ) -> dict[str, Any]:
        identifier = str(project_id).strip()
        project_name = str(name).strip()
        if not identifier or len(identifier) > 200:
            raise ValueError("project_id cần có từ 1 đến 200 ký tự.")
        if not project_name or len(project_name) > 200:
            raise ValueError("Tên dự án cần có từ 1 đến 200 ký tự.")
        if not isinstance(config, Mapping):
            raise ValueError("Cấu hình dự án cần là một bảng.")
        config_json = json.dumps(
            _json_safe(dict(config)), ensure_ascii=False, allow_nan=False
        )
        updated_at = datetime.now(UTC).isoformat()
        with self.connection() as conn:
            cursor = self.execute(
                conn,
                "UPDATE project_configs SET name = %s, config_json = %s, updated_at = %s "
                "WHERE project_id = %s",
                (project_name, config_json, updated_at, identifier),
            )
            if cursor.rowcount != 1:
                raise KeyError(f"Không tìm thấy dự án '{identifier}'.")
        return {
            "project_id": identifier,
            "name": project_name,
            "config": json.loads(config_json),
            "updated_at": updated_at,
        }

    def get_project(self, project_id: str) -> dict[str, Any] | None:
        identifier = str(project_id).strip()
        with self.connection() as conn:
            row = self.execute(
                conn,
                "SELECT project_id, name, config_json, updated_at FROM project_configs "
                "WHERE project_id = %s",
                (identifier,),
            ).fetchone()
        if row is None:
            return None
        return {
            "project_id": row["project_id"],
            "name": row["name"],
            "config": json.loads(row["config_json"]),
            "updated_at": row["updated_at"],
        }

    def list_projects(self) -> list[dict[str, Any]]:
        with self.connection() as conn:
            rows = self.execute(
                conn,
                "SELECT project_id, name, updated_at FROM project_configs "
                "ORDER BY name, project_id",
            ).fetchall()
        return [dict(row) for row in rows]

    @property
    def decision_id(self) -> str:
        return "decision_id" if self.postgres else "rowid"

    def list_decisions(self, scope_id: str | None) -> list[dict[str, str]]:
        where = " WHERE scope_id = %s" if scope_id is not None else ""
        with self.connection() as conn:
            rows = self.execute(
                conn,
                f"SELECT opportunity_name, status, ts FROM decisions{where} ORDER BY {self.decision_id}",
                (scope_id,) if scope_id is not None else (),
            )
            return [dict(row) for row in rows]

    def latest_decisions(self, scope_id: str) -> dict[str, str]:
        with self.connection() as conn:
            rows = self.execute(
                conn,
                f"""SELECT opportunity_name, status FROM decisions WHERE {self.decision_id} IN (
                SELECT MAX({self.decision_id}) FROM decisions WHERE scope_id = %s GROUP BY opportunity_name
            )""",
                (scope_id,),
            )
            return {row["opportunity_name"]: row["status"] for row in rows}

    def save_mapping_template(
        self,
        customer_name: str,
        columns: Sequence[str],
        mapping: Mapping[str, str],
        unit_factors: Mapping[str, float] | None = None,
    ) -> int:
        customer = str(customer_name).strip()
        if not customer:
            raise ValueError("Tên khách hàng hoặc nhà máy không được để trống.")
        normalized_cols = sorted(
            {key for column in columns if (key := normalize_label(column))}
        )
        if not normalized_cols:
            raise ValueError("Template mapping cần ít nhất một tên cột hợp lệ.")
        signature = json.dumps(normalized_cols, ensure_ascii=False)
        mapping_json = json.dumps(
            {str(k): str(v) for k, v in mapping.items()},
            ensure_ascii=False,
        )
        factors_json = json.dumps(
            _json_safe(dict(unit_factors or {})),
            ensure_ascii=False,
            allow_nan=False,
        )
        updated_at = datetime.now(UTC).isoformat()
        with self.connection() as conn:
            row = self.execute(
                conn,
                """
                INSERT INTO mapping_templates (
                    customer_name, columns_signature, mapping_json, unit_factors_json, updated_at
                )
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (customer_name, columns_signature)
                DO UPDATE SET
                    mapping_json = excluded.mapping_json,
                    unit_factors_json = excluded.unit_factors_json,
                    updated_at = excluded.updated_at
                RETURNING template_id
                """,
                (customer, signature, mapping_json, factors_json, updated_at),
            ).fetchone()
        return int(row["template_id"])

    def list_mapping_templates(
        self, customer_name: str | None = None
    ) -> list[dict[str, Any]]:
        if not self.postgres and not self.path.exists():
            return []
        with self.connection(readonly=not self.postgres) as conn:
            if not self.postgres:
                present = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='mapping_templates'"
                ).fetchone()
                if not present:
                    return []
            rows = self.execute(
                conn,
                """
                SELECT template_id, customer_name, columns_signature, mapping_json, unit_factors_json, updated_at
                FROM mapping_templates
                ORDER BY updated_at DESC, template_id DESC
                """,
            ).fetchall()
        target_customer = normalize_label(customer_name) if customer_name and customer_name.strip() else ""
        templates: list[dict[str, Any]] = []
        for row in rows:
            if target_customer and normalize_label(row["customer_name"]) != target_customer:
                continue
            templates.append(
                {
                    "template_id": int(row["template_id"]),
                    "customer_name": row["customer_name"],
                    "columns_signature": json.loads(row["columns_signature"]),
                    "mapping": json.loads(row["mapping_json"]),
                    "unit_factors": json.loads(row["unit_factors_json"] or "{}"),
                    "updated_at": row["updated_at"],
                }
            )
        return templates

    def delete_mapping_template(self, template_id: int) -> bool:
        with self.connection() as conn:
            cursor = self.execute(
                conn,
                "DELETE FROM mapping_templates WHERE template_id = %s",
                (int(template_id),),
            )
            return cursor.rowcount > 0

    def list_equipment_assets(self, project_id: str) -> list[dict[str, Any]]:
        """Liệt kê toàn bộ thiết bị hiện trường của một dự án theo mã thiết bị."""
        identifier = _normalize_project_id(project_id)
        if not self.postgres and not self.path.exists():
            return []
        with self.connection(readonly=not self.postgres) as conn:
            if not self.postgres:
                present = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='equipment_assets'"
                ).fetchone()
                if not present:
                    return []
            rows = self.execute(
                conn,
                """
                SELECT id, project_id, asset_code, name, category,
                       rated_power_kw, rated_capacity, capacity_unit,
                       has_vfd, efficiency_rated, operating_hours_yr,
                       install_year, notes, created_at, updated_at
                FROM equipment_assets
                WHERE project_id = %s
                ORDER BY asset_code ASC, id ASC
                """,
                (identifier,),
            ).fetchall()
        return [_row_to_equipment_asset(row) for row in rows]

    def upsert_equipment_assets(
        self,
        project_id: str,
        assets: Iterable[EquipmentAssetRecord | Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        """Thêm mới hoặc cập nhật các thiết bị theo khóa (project_id, asset_code)."""
        identifier = _normalize_project_id(project_id)
        records = _normalize_equipment_assets(identifier, assets)
        if not records:
            return []
        now = datetime.now(UTC).isoformat()
        by_code: dict[str, dict[str, Any]] = {}
        with self.connection() as conn:
            for record in records:
                row = self.execute(
                    conn,
                    """
                    INSERT INTO equipment_assets (
                        project_id, asset_code, name, category,
                        rated_power_kw, rated_capacity, capacity_unit,
                        has_vfd, efficiency_rated, operating_hours_yr,
                        install_year, notes, created_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (project_id, asset_code) DO UPDATE SET
                        name = excluded.name,
                        category = excluded.category,
                        rated_power_kw = excluded.rated_power_kw,
                        rated_capacity = excluded.rated_capacity,
                        capacity_unit = excluded.capacity_unit,
                        has_vfd = excluded.has_vfd,
                        efficiency_rated = excluded.efficiency_rated,
                        operating_hours_yr = excluded.operating_hours_yr,
                        install_year = excluded.install_year,
                        notes = excluded.notes,
                        updated_at = excluded.updated_at
                    RETURNING id, project_id, asset_code, name, category,
                              rated_power_kw, rated_capacity, capacity_unit,
                              has_vfd, efficiency_rated, operating_hours_yr,
                              install_year, notes, created_at, updated_at
                    """,
                    _equipment_asset_params(identifier, record, now, now),
                ).fetchone()
                converted = _row_to_equipment_asset(row)
                by_code[converted["asset_code"]] = converted
        return list(by_code.values())

    def delete_equipment_asset(self, project_id: str, asset_id: int) -> bool:
        """Xóa một thiết bị thuộc đúng project_id theo khóa chính id."""
        identifier = _normalize_project_id(project_id)
        if isinstance(asset_id, bool) or not isinstance(asset_id, int) or asset_id < 1:
            raise ValueError("asset_id phải là số nguyên dương.")
        with self.connection() as conn:
            cursor = self.execute(
                conn,
                "DELETE FROM equipment_assets WHERE project_id = %s AND id = %s",
                (identifier, asset_id),
            )
            return cursor.rowcount > 0

    def replace_equipment_assets(
        self,
        project_id: str,
        assets: Iterable[EquipmentAssetRecord | Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        """Thay thế toàn bộ danh mục thiết bị của một dự án trong một giao dịch."""
        identifier = _normalize_project_id(project_id)
        records = _normalize_equipment_assets(
            identifier, assets, reject_duplicates=True
        )
        now = datetime.now(UTC).isoformat()
        inserted: list[dict[str, Any]] = []
        with self.connection() as conn:
            self.execute(
                conn,
                "DELETE FROM equipment_assets WHERE project_id = %s",
                (identifier,),
            )
            for record in records:
                row = self.execute(
                    conn,
                    """
                    INSERT INTO equipment_assets (
                        project_id, asset_code, name, category,
                        rated_power_kw, rated_capacity, capacity_unit,
                        has_vfd, efficiency_rated, operating_hours_yr,
                        install_year, notes, created_at, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id, project_id, asset_code, name, category,
                              rated_power_kw, rated_capacity, capacity_unit,
                              has_vfd, efficiency_rated, operating_hours_yr,
                              install_year, notes, created_at, updated_at
                    """,
                    _equipment_asset_params(identifier, record, now, now),
                ).fetchone()
                inserted.append(_row_to_equipment_asset(row))
        return inserted


def _normalize_project_id(project_id: str) -> str:
    identifier = str(project_id).strip()
    if not identifier or len(identifier) > 200:
        raise ValueError("project_id cần có từ 1 đến 200 ký tự.")
    return identifier


def _normalize_equipment_assets(
    project_id: str,
    assets: Iterable[EquipmentAssetRecord | Mapping[str, Any]],
    *,
    reject_duplicates: bool = False,
) -> list[EquipmentAssetRecord]:
    from schemas import EquipmentAssetRecord

    records: list[EquipmentAssetRecord] = []
    seen_codes: set[str] = set()
    for asset in assets:
        if isinstance(asset, EquipmentAssetRecord):
            record = asset
        elif isinstance(asset, Mapping):
            record = EquipmentAssetRecord.model_validate(dict(asset))
        else:
            raise TypeError(
                "Mỗi thiết bị phải là EquipmentAssetRecord hoặc Mapping."
            )
        if record.project_id is not None and record.project_id != project_id:
            raise ValueError(
                f"project_id của thiết bị ('{record.project_id}') không khớp '{project_id}'."
            )
        if reject_duplicates:
            if record.asset_code in seen_codes:
                raise ValueError(
                    f"Trùng mã thiết bị '{record.asset_code}' trong danh sách thay thế."
                )
            seen_codes.add(record.asset_code)
        records.append(record)
    return records


def _equipment_asset_params(
    project_id: str,
    record: EquipmentAssetRecord,
    created_at: str,
    updated_at: str,
) -> tuple[Any, ...]:
    return (
        project_id,
        record.asset_code,
        record.name,
        record.category,
        float(record.rated_power_kw),
        float(record.rated_capacity) if record.rated_capacity is not None else None,
        record.capacity_unit,
        int(record.has_vfd),
        float(record.efficiency_rated) if record.efficiency_rated is not None else None,
        (
            float(record.operating_hours_yr)
            if record.operating_hours_yr is not None
            else None
        ),
        record.install_year,
        record.notes,
        created_at,
        updated_at,
    )


def _row_to_equipment_asset(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "project_id": row["project_id"],
        "asset_code": row["asset_code"],
        "name": row["name"],
        "category": row["category"],
        "rated_power_kw": float(row["rated_power_kw"]),
        "rated_capacity": (
            float(row["rated_capacity"]) if row["rated_capacity"] is not None else None
        ),
        "capacity_unit": row["capacity_unit"],
        "has_vfd": bool(row["has_vfd"]),
        "efficiency_rated": (
            float(row["efficiency_rated"])
            if row["efficiency_rated"] is not None
            else None
        ),
        "operating_hours_yr": (
            float(row["operating_hours_yr"])
            if row["operating_hours_yr"] is not None
            else None
        ),
        "install_year": (
            int(row["install_year"]) if row["install_year"] is not None else None
        ),
        "notes": row["notes"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def repository() -> RunRepository:
    return RunRepository(os.environ.get("DATABASE_URL", "").strip())


def log_run(tool: str, args: dict[str, Any], result: Any, *, scope_id: str = "") -> int:
    return repository().log_run(tool, args, result, scope_id)


def get_runs(
    run_ids: Iterable[int], *, scope_id: str | None = None
) -> dict[int, dict[str, Any]]:
    return repository().get_runs(run_ids, scope_id)


def get_run(run_id: int, *, scope_id: str | None = None) -> dict[str, Any] | None:
    return get_runs((run_id,), scope_id=scope_id).get(run_id)


def save_decision(name: str, status: str, scope_id: str = "") -> None:
    repository().save_decision(name, status, scope_id)


def save_facility_memory(facility_id: str, key: str, content: str) -> None:
    repository().save_facility_memory(facility_id, key, content)


def get_facility_memory(
    facility_id: str, *, limit: int = 20
) -> list[dict[str, str]]:
    return repository().get_facility_memory(facility_id, limit=limit)


def create_project(
    name: str, config: Mapping[str, Any], project_id: str | None = None
) -> dict[str, Any]:
    return repository().create_project(name, config, project_id)


def save_project_config(
    project_id: str, name: str, config: Mapping[str, Any]
) -> dict[str, Any]:
    return repository().save_project_config(project_id, name, config)


def get_project(project_id: str) -> dict[str, Any] | None:
    return repository().get_project(project_id)


def list_projects() -> list[dict[str, Any]]:
    return repository().list_projects()


def list_decisions(scope_id: str | None = None) -> list[dict[str, str]]:
    return repository().list_decisions(scope_id)


def latest_decisions(scope_id: str = "") -> dict[str, str]:
    return repository().latest_decisions(scope_id)


def save_mapping_template(
    customer_name: str,
    columns: Sequence[str],
    mapping: Mapping[str, str],
    unit_factors: Mapping[str, float] | None = None,
) -> int:
    return repository().save_mapping_template(
        customer_name, columns, mapping, unit_factors
    )


def list_mapping_templates(customer_name: str | None = None) -> list[dict[str, Any]]:
    return repository().list_mapping_templates(customer_name)


def delete_mapping_template(template_id: int) -> bool:
    return repository().delete_mapping_template(template_id)


def list_equipment_assets(project_id: str) -> list[dict[str, Any]]:
    return repository().list_equipment_assets(project_id)


def upsert_equipment_assets(
    project_id: str,
    assets: Iterable[EquipmentAssetRecord | Mapping[str, Any]],
) -> list[dict[str, Any]]:
    return repository().upsert_equipment_assets(project_id, assets)


def delete_equipment_asset(project_id: str, asset_id: int) -> bool:
    return repository().delete_equipment_asset(project_id, asset_id)


def replace_equipment_assets(
    project_id: str,
    assets: Iterable[EquipmentAssetRecord | Mapping[str, Any]],
) -> list[dict[str, Any]]:
    return repository().replace_equipment_assets(project_id, assets)
