"""Compatibility facade for gradual Streamlit-to-API migration.

``VE_BACKEND_MODE=direct`` preserves the existing in-process behavior. Set it
to ``api`` and provide ``VE_API_BASE_URL`` to proxy analysis/chat calls through
FastAPI while leaving the Streamlit state and mapping editor unchanged.
"""

from __future__ import annotations

import os
import inspect
from typing import Any

import pandas as pd
import requests

import db

TIMEOUT_SECONDS = 120


def backend_mode() -> str:
    mode = os.getenv("VE_BACKEND_MODE", "direct").strip().lower()
    if mode not in {"direct", "api"}:
        raise ValueError("VE_BACKEND_MODE must be 'direct' or 'api'.")
    return mode


def _base_url() -> str:
    return os.getenv("VE_API_BASE_URL", "http://127.0.0.1:8000").rstrip("/")


def _frame_records(frame: Any) -> list[dict[str, Any]] | None:
    if not isinstance(frame, pd.DataFrame):
        return None
    return db._json_safe(frame.to_dict(orient="records"))


def _ensure_remote_store(store: dict[str, Any]) -> str:
    scope_id = str(store.get("run_scope_id") or store.get("session_scope_id") or "")
    if not scope_id:
        raise ValueError("A run_scope_id is required for API mode.")
    df = store.get("df")
    clean_df = store.get("clean_df")
    measured_df = store.get("measured_df")
    sync_key = (
        scope_id, store.get("project_id"), store.get("mapping_revision"),
        bool(store.get("mapping_confirmed")), id(df), id(clean_df), id(measured_df),
        len(df) if isinstance(df, pd.DataFrame) else 0,
    )
    if store.get("_api_sync_key") != sync_key:
        response = requests.post(
            f"{_base_url()}/data/register",
            json={
                "scope_id": scope_id,
                "data": _frame_records(df) or [],
                "clean_data": _frame_records(clean_df),
                "measured_data": _frame_records(measured_df),
                "mapping_confirmed": bool(store.get("mapping_confirmed")),
                "project_id": store.get("project_id"),
                "config": db._json_safe(store.get("config", {})),
            },
            timeout=TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        store["_api_sync_key"] = sync_key
    return scope_id


def _restore_value(value: Any) -> Any:
    if isinstance(value, dict) and value.get("__dataframe__") is True:
        frame = pd.DataFrame.from_records(value.get("records", []))
        if value.get("index_name"):
            index = value.get("index", [])
            if len(index) == len(frame):
                frame.index = index
            frame.index.name = value["index_name"]
        return frame
    if isinstance(value, dict):
        return {key: _restore_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_restore_value(item) for item in value]
    return value


def run_tool(name: str, args: dict[str, Any], store: dict[str, Any]) -> dict[str, Any]:
    if backend_mode() == "direct":
        import agent

        return agent.run_tool(name, args, store)
    try:
        scope_id = _ensure_remote_store(store)
        response = requests.post(
            f"{_base_url()}/tools/{name}",
            json={"scope_id": scope_id, "args": args},
            timeout=TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        result = response.json()
        result["result"] = _restore_value(result.get("result"))
        return result
    except (requests.RequestException, ValueError, TypeError) as exc:
        return {"error": f"Analysis API request failed: {exc}"}


def ask(
    question: str,
    store: dict[str, Any],
    history: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    *,
    on_tool_call=None,
    stream_final=None,
    facility_id: str | None = None,
) -> dict[str, Any]:
    if backend_mode() == "direct":
        import agent

        signature = inspect.signature(agent.ask)
        accepts_extra = any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in signature.parameters.values()
        )
        optional = {
            "on_tool_call": on_tool_call,
            "stream_final": stream_final,
            "facility_id": facility_id,
        }
        kwargs = optional if accepts_extra else {
            key: value for key, value in optional.items() if key in signature.parameters
        }
        return agent.ask(question, store, history, **kwargs)
    try:
        scope_id = _ensure_remote_store(store)
        response = requests.post(
            f"{_base_url()}/ask",
            json={"scope_id": scope_id, "question": question, "history": list(history),
                  "facility_id": facility_id},
            timeout=TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        return response.json()
    except (requests.RequestException, ValueError, TypeError) as exc:
        return {"answer": f"Analysis API request failed: {exc}", "run_ids": []}


def report_url(output_format: str, scope_id: str) -> str:
    """Return an API report endpoint URL for an export link/button."""
    return f"{_base_url()}/reports/{output_format}?scope_id={scope_id}"
