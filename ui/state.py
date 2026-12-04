"""State, cache, upload parsing, and SQLite-backed session snapshots."""

from __future__ import annotations

import csv
import hashlib
import json
import re
import sqlite3
import uuid
import zlib
from collections.abc import Callable
from contextlib import closing
from datetime import date, datetime
from io import BytesIO, TextIOWrapper
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st

import db
from project_config import get_or_create_default_project, load_project_config
from .constants import MAX_DERIVED_CACHE_ENTRIES

_SCOPE_ID = re.compile(r"^[0-9a-f]{32}$")
_SESSION_FIELDS = (
    "filename", "upload_size_bytes", "upload_fingerprint", "upload_sheet",
    "upload_sheet_names", "upload_error", "mapping", "mapping_seed", "mapping_revision",
    "mapping_confirmed", "confirmed_mapping", "confirmed_unit_factors", "draft_unit_factors",
    "customer_name", "applied_template_customer", "project_id", "project_name",
    "session_scope_id", "run_scope_id",
    "decision_scope_id", "active_page", "chat_history", "selected_context", "pending_question",
    "seu_threshold_value", "enpi_drivers", "quality_report", "quality_run_id",
    "opportunities_tool_response", "baseline_args", "baseline_filters", "dashboard_filters",
    "weather_source", "weather_metadata", "weather_applied_stats", "weather_preview_range",
)
_FRAME_FIELDS = ("raw_df", "df", "clean_df", "measured_df")


def _hash_upload(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _read_upload_bytes(filename: str, content: bytes, sheet: str | int = 0) -> pd.DataFrame:
    """Read UTF-8/UTF-16 CSV or the selected worksheet in an XLSX file."""
    file_bytes = BytesIO(content)
    suffix = Path(filename).suffix.lower()
    if suffix == ".csv":
        encoding = "utf-16" if content.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        sample = TextIOWrapper(BytesIO(content), encoding=encoding)
        with sample:
            header = next((line for line in sample if line.strip()), "")
        try:
            delimiter = csv.Sniffer().sniff(header, delimiters=",;\t").delimiter
        except csv.Error:
            delimiter = ","
        return pd.read_csv(
            file_bytes, encoding=encoding, sep=delimiter, decimal="," if delimiter == ";" else "."
        )
    if suffix == ".xlsx":
        return pd.read_excel(file_bytes, sheet_name=sheet)
    raise ValueError("Chỉ hỗ trợ file CSV hoặc XLSX.")


def _derived_cache_key(store: dict[str, Any], *parts: Any) -> tuple[Any, ...]:
    """Stable cache identity, independent of Python object ids and Streamlit reruns."""
    return (
        store.get("upload_fingerprint"),
        store.get("upload_sheet"),
        int(store.get("mapping_revision", 0)),
        store.get("run_scope_id", ""),
        *parts,
    )


def _session_cached(store: dict[str, Any], key: tuple[Any, ...], factory: Callable[[], Any]) -> Any:
    cache = store.setdefault("_derived_cache", {})
    stable_key = _derived_cache_key(store, *key)
    if stable_key in cache:
        value = cache.pop(stable_key)
    else:
        value = factory()
        if isinstance(value, dict):
            result = value.get("result")
            if "error" in value or (isinstance(result, dict) and "error" in result):
                return value
    cache[stable_key] = value
    if len(cache) > MAX_DERIVED_CACHE_ENTRIES:
        del cache[next(iter(cache))]
    return value


def _invalidate_analysis_state(store: dict[str, Any]) -> None:
    for key in (
        "df", "clean_df", "measured_df", "confirmed_mapping", "confirmed_unit_factors",
        "seu_threshold_value", "enpi_drivers", "quality_report", "quality_run_id",
        "opportunities_tool_response", "report_export", "analysis_results", "compare_periods_response",
        "compare_periods_args", "dashboard_filters", "baseline_filters", "baseline_args",
        "chat_history", "selected_context", "pending_question", "decision_scope_id", "_derived_cache",
        "weather_source", "weather_metadata", "weather_preview", "weather_preview_range", "weather_applied_stats",
    ):
        store.pop(key, None)
    store["mapping_confirmed"] = False
    store["chat_history"] = []
    store["run_scope_id"] = uuid.uuid4().hex


def _invalidate_sheet_state(store: dict[str, Any]) -> None:
    _invalidate_analysis_state(store)
    if fingerprint := store.get("upload_fingerprint"):
        prefix = f"unit_{fingerprint}_{store.get('upload_sheet')}_"
        for state_key in [key for key in st.session_state if str(key).startswith(prefix)]:
            st.session_state.pop(state_key, None)
    for key in ("raw_df", "mapping", "mapping_seed", "draft_unit_factors", "upload_error"):
        store.pop(key, None)
    store["mapping_revision"] = int(store.get("mapping_revision", 0)) + 1


def _invalidate_dataset_state(store: dict[str, Any]) -> None:
    _invalidate_sheet_state(store)
    if fingerprint := store.get("upload_fingerprint"):
        prefix = f"unit_{fingerprint}_"
        for state_key in [key for key in st.session_state if str(key).startswith(prefix)]:
            st.session_state.pop(state_key, None)
    for key in (
        "filename", "upload_size_bytes", "upload_fingerprint", "upload_file_id", "upload_sheet",
        "upload_sheet_names", "workbook_content",
    ):
        store.pop(key, None)


def _on_upload_change(widget_key: str) -> None:
    if st.session_state.get(widget_key) is None:
        _invalidate_dataset_state(st.session_state["store"])


def _clear_dataset_state() -> None:
    store = st.session_state.get("store", {})
    _invalidate_dataset_state(store)
    st.session_state["upload_widget_revision"] = int(st.session_state.get("upload_widget_revision", 0)) + 1


def _decision_scope_id(store: dict[str, Any]) -> str:
    local_only = (
        st.get_option("server.address") in {"127.0.0.1", "::1", "localhost"}
        and not db.repository().postgres
    )
    config = store["config"]
    scope = {
        "owner": "local" if local_only else store["session_scope_id"],
        "file": store["upload_fingerprint"],
        "sheet": store.get("upload_sheet"),
        "mapping": store.get("confirmed_mapping", {}),
        "unit_factors": store.get("confirmed_unit_factors", {}),
        "opportunities": config.get("opportunities", []),
        "tariff": config.get("tariff_vnd_per_kwh"),
        "emission_factor": config.get("emission_factor_kg_per_kwh"),
        "project_id": store.get("project_id"),
        "config": config,
    }
    encoded = json.dumps(scope, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _handoff_to_chat(store: dict[str, Any], title: str, run_ids: list[int], question: str) -> None:
    store["selected_context"] = {"title": title, "run_ids": run_ids}
    store["pending_question"] = question
    store["active_page"] = "Hỏi đáp"
    st.session_state["active_page"] = "Hỏi đáp"
    save_session(store)
    st.rerun()


def _format_value(value: Any, decimals: int = 2) -> str:
    if value is None or pd.isna(value):
        return "—"
    if isinstance(value, (int, float)):
        return f"{value:,.{decimals}f}"
    return str(value)


def _remember_report_run(store: dict[str, Any], key: str, response: dict[str, Any]) -> None:
    if store.get("report_export") and response["run_id"] not in store["report_export"]["run_ids"]:
        store.pop("report_export")
    store.setdefault("analysis_results", {})[key] = response


def _session_connection() -> sqlite3.Connection:
    path = Path(db.DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=15)
    connection.execute("PRAGMA busy_timeout=15000")
    connection.execute(
        """CREATE TABLE IF NOT EXISTS ui_sessions (
            scope_id TEXT PRIMARY KEY,
            state_json TEXT NOT NULL,
            raw_df BLOB,
            df BLOB,
            clean_df BLOB,
            measured_df BLOB,
            workbook_content BLOB,
            updated_at TEXT NOT NULL
        )"""
    )
    return connection


def _encode_frame(frame: Any) -> bytes | None:
    if not isinstance(frame, pd.DataFrame):
        return None
    return zlib.compress(frame.to_csv(index=False).encode("utf-8"))


def _decode_frame(payload: bytes | None, attrs: dict[str, Any] | None = None) -> pd.DataFrame | None:
    if payload is None:
        return None
    frame = pd.read_csv(BytesIO(zlib.decompress(payload)))
    if "timestamp" in frame:
        parsed = pd.to_datetime(frame["timestamp"], errors="coerce")
        if parsed.notna().any():
            frame["timestamp"] = parsed
    if attrs:
        frame.attrs.update(attrs)
    return frame


def save_session(store: dict[str, Any], active_page: str | None = None) -> None:
    """Persist resumable state and dataframe snapshots under the URL scope id."""
    scope_id = store.get("session_scope_id")
    if not isinstance(scope_id, str) or not _SCOPE_ID.fullmatch(scope_id):
        scope_id = uuid.uuid4().hex
        store["session_scope_id"] = scope_id
    if active_page is None:
        active_page = st.session_state.get("active_page", store.get("active_page", "Dữ liệu"))
    store["active_page"] = active_page
    state = {key: store[key] for key in _SESSION_FIELDS if key in store}
    state["active_page"] = active_page
    state["frame_attrs"] = {
        key: getattr(store.get(key), "attrs", {})
        for key in _FRAME_FIELDS
        if isinstance(store.get(key), pd.DataFrame)
    }
    state_json = json.dumps(state, ensure_ascii=False, default=str, allow_nan=False)
    workbook = store.get("workbook_content")
    with closing(_session_connection()) as connection:
        with connection:
            connection.execute(
                """INSERT INTO ui_sessions
                   (scope_id, state_json, raw_df, df, clean_df, measured_df, workbook_content, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(scope_id) DO UPDATE SET
                     state_json=excluded.state_json, raw_df=excluded.raw_df, df=excluded.df,
                     clean_df=excluded.clean_df, measured_df=excluded.measured_df,
                     workbook_content=excluded.workbook_content, updated_at=excluded.updated_at""",
                (
                    scope_id, state_json,
                    *(_encode_frame(store.get(key)) for key in _FRAME_FIELDS),
                    workbook if isinstance(workbook, bytes) else None,
                    datetime.now().astimezone().isoformat(),
                ),
            )


def _restore_session(scope_id: str) -> dict[str, Any] | None:
    with closing(_session_connection()) as connection:
        row = connection.execute(
            "SELECT state_json, raw_df, df, clean_df, measured_df, workbook_content "
            "FROM ui_sessions WHERE scope_id = ?",
            (scope_id,),
        ).fetchone()
    if row is None:
        return None
    store = json.loads(row[0])
    attrs = store.pop("frame_attrs", {})
    for key, payload in zip(_FRAME_FIELDS, row[1:5]):
        frame = _decode_frame(payload, attrs.get(key))
        if frame is not None:
            store[key] = frame
    if row[5] is not None:
        store["workbook_content"] = row[5]
    return store


def initialize_store(requested_scope_id: str | None = None) -> dict[str, Any]:
    """Restore a URL-scoped session once, or initialize a new session store."""
    current = st.session_state.get("store")
    requested = requested_scope_id if isinstance(requested_scope_id, str) and _SCOPE_ID.fullmatch(requested_scope_id) else None
    if isinstance(current, dict) and (requested is None or current.get("session_scope_id") == requested):
        store = current
    else:
        scope_id = requested or uuid.uuid4().hex
        store = _restore_session(scope_id) or {
            "session_scope_id": scope_id,
            "run_scope_id": uuid.uuid4().hex,
            "mapping_confirmed": False,
            "chat_history": [],
            "active_page": "Dữ liệu",
        }
    project_id = store.get("project_id")
    if not isinstance(project_id, str) or not project_id:
        created = get_or_create_default_project()
        store.update(
            project_id=created["project_id"],
            project_name=created["name"],
            config=created["config"],
            _config_loaded_project_id=created["project_id"],
        )
    elif store.get("_config_loaded_project_id") != project_id or not isinstance(
        store.get("config"), dict
    ):
        try:
            store["config"] = load_project_config(project_id)
        except KeyError:
            created = get_or_create_default_project()
            store["project_id"] = created["project_id"]
            store["project_name"] = created["name"]
            store["config"] = created["config"]
            project_id = created["project_id"]
        else:
            project = db.get_project(project_id)
            store["project_name"] = project["name"] if project else "Dự án"
        store["_config_loaded_project_id"] = project_id
    store.setdefault("session_scope_id", requested or uuid.uuid4().hex)
    store.setdefault("run_scope_id", uuid.uuid4().hex)
    store.setdefault("mapping_confirmed", False)
    store.setdefault("chat_history", [])
    store.setdefault("active_page", "Dữ liệu")
    st.session_state["store"] = store
    st.session_state["active_page"] = store["active_page"]
    return store
