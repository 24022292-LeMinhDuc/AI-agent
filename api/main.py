"""REST API over the existing analysis, agent, and report modules.

Start with ``uvicorn api.main:app --host 127.0.0.1 --port 8000``.
"""

from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from io import BytesIO
from typing import Any, Literal
from uuid import uuid4

import pandas as pd
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

import agent
import db
import mapping
import report
from ingestion import IngestionService
from ingestion.mqtt import MQTTSubscriber
from project_config import get_or_create_default_project, load_project_config

from .runtime import datasets, records_to_frame


class DataValidationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope_id: str
    mapping: dict[str, str]
    unit_factors: dict[str, float] = Field(default_factory=dict)
    project_id: str | None = None


class DataRegistrationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope_id: str
    data: list[dict[str, Any]]
    clean_data: list[dict[str, Any]] | None = None
    measured_data: list[dict[str, Any]] | None = None
    mapping_confirmed: bool = False
    project_id: str | None = None
    config: dict[str, Any] = Field(default_factory=dict)


class ToolRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope_id: str
    args: dict[str, Any] = Field(default_factory=dict)


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope_id: str
    question: str = Field(min_length=1, max_length=20_000)
    history: list[dict[str, Any]] = Field(default_factory=list)
    facility_id: str | None = None


class WebhookIngestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope_id: str
    records: list[dict[str, Any]]
    mapping: dict[str, str]
    unit_factors: dict[str, float] = Field(default_factory=dict)


_mqtt_subscriber: MQTTSubscriber | None = None


@asynccontextmanager
async def lifespan(application: FastAPI):
    global _mqtt_subscriber
    if os.getenv("MQTT_ENABLED", "").strip().lower() in {"1", "true", "yes"}:
        mapping_json = os.getenv("INGESTION_MAPPING_JSON", "{}")
        try:
            configured_mapping = json.loads(mapping_json)
            _mqtt_subscriber = MQTTSubscriber(
                host=os.getenv("MQTT_BROKER_HOST", "localhost"),
                port=int(os.getenv("MQTT_BROKER_PORT", "1883")),
                topic=os.getenv("MQTT_TOPIC", "energy/+/readings"),
                scope_id=os.getenv("INGESTION_SCOPE_ID", "mqtt-default"),
                column_mapping=configured_mapping,
                service=IngestionService(),
            )
            _mqtt_subscriber.start()
        except (ValueError, TypeError, OSError) as exc:
            raise RuntimeError(f"MQTT subscriber configuration failed: {exc}") from exc
    try:
        yield
    finally:
        if _mqtt_subscriber is not None:
            _mqtt_subscriber.stop()
            _mqtt_subscriber = None


app = FastAPI(
    title="Virtual Energy Engineer API",
    version="1.0.0",
    description="REST boundary for energy data mapping, analysis, chat, reports, and ingestion.",
    lifespan=lifespan,
)


def _store(scope_id: str) -> dict[str, Any]:
    try:
        return datasets.require(scope_id)
    except (ValueError, KeyError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def _record_values(frame: pd.DataFrame) -> list[dict[str, Any]]:
    return db._json_safe(frame.to_dict(orient="records"))


def _api_value(value: Any) -> Any:
    if isinstance(value, pd.DataFrame):
        return {
            "__dataframe__": True,
            "records": _record_values(value),
            "index": db._json_safe(list(value.index)),
            "index_name": value.index.name,
        }
    if isinstance(value, dict):
        return {str(key): _api_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_api_value(item) for item in value]
    return db._json_safe(value)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/data/upload")
def upload_data(file: UploadFile = File(...), scope_id: str | None = None) -> dict[str, Any]:
    suffix = (file.filename or "").lower().rsplit(".", 1)[-1]
    payload = file.file.read()
    try:
        if suffix == "csv":
            frame = pd.read_csv(BytesIO(payload))
        elif suffix in {"xlsx", "xlsm"}:
            frame = pd.read_excel(BytesIO(payload))
        else:
            raise HTTPException(status_code=415, detail="Only CSV and XLSX uploads are supported.")
    except (UnicodeError, ValueError, ImportError) as exc:
        raise HTTPException(status_code=400, detail=f"Could not parse uploaded data: {exc}") from exc
    selected_scope = scope_id or uuid4().hex
    try:
        datasets.validate_scope(selected_scope)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    suggestions = mapping.suggest_mapping(frame, use_ai=False)
    datasets.put(selected_scope, {
        "raw_df": frame,
        "run_scope_id": selected_scope,
        "session_scope_id": selected_scope,
        "mapping_confirmed": False,
        "source_file": file.filename,
    })
    return {
        "scope_id": selected_scope,
        "rows": len(frame),
        "columns": [str(column) for column in frame.columns],
        "mapping_suggestions": suggestions,
        "preview": _record_values(frame.head(5)),
    }


@app.post("/data/register")
def register_data(request: DataRegistrationRequest) -> dict[str, Any]:
    try:
        datasets.validate_scope(request.scope_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    raw = records_to_frame(request.data)
    source = records_to_frame(request.measured_data or request.data)
    cleaned = records_to_frame(request.clean_data) if request.clean_data is not None else raw
    project_id = request.project_id
    if project_id:
        try:
            config = load_project_config(project_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"Unknown project_id: {project_id}") from exc
    else:
        project = get_or_create_default_project()
        project_id = project["project_id"]
        config = request.config or project["config"]
    store = {
        "df": raw,
        "clean_df": cleaned,
        "measured_df": source,
        "mapping_confirmed": request.mapping_confirmed,
        "run_scope_id": request.scope_id,
        "session_scope_id": request.scope_id,
        "project_id": project_id,
        "config": config,
    }
    datasets.put(request.scope_id, store)
    return {"scope_id": request.scope_id, "rows": len(raw), "registered": True}


@app.post("/data/validate")
def validate_data(request: DataValidationRequest) -> dict[str, Any]:
    store = _store(request.scope_id)
    raw = store.get("raw_df")
    if not isinstance(raw, pd.DataFrame):
        raise HTTPException(status_code=409, detail="Upload data before confirming its mapping.")
    if request.project_id:
        project_id = request.project_id
        try:
            config = load_project_config(project_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f"Unknown project_id: {project_id}") from exc
    else:
        project = get_or_create_default_project()
        project_id = project["project_id"]
        config = project["config"]
    try:
        mapped = mapping.apply_mapping(
            raw,
            request.mapping,
            request.unit_factors,
            cdd_base_temp_c=config.get("cdd_base_temp_c", 24.0),
        )
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    issues = mapping.validate_mapped_data(mapped)
    if issues:
        return {"scope_id": request.scope_id, "valid": False, "errors": issues, "columns": list(mapped.columns)}
    kwh_cols = [str(column) for column in mapped.columns if str(column).startswith("kwh_")]
    cleaned, quality = agent.energy_tools.clean(mapped, kwh_cols)
    store.update({
        "df": mapped,
        "measured_df": mapped,
        "clean_df": cleaned,
        "mapping": request.mapping,
        "mapping_confirmed": True,
        "project_id": project_id,
        "config": config,
        "quality_report": quality,
    })
    return {
        "scope_id": request.scope_id,
        "valid": True,
        "rows": len(mapped),
        "columns": list(mapped.columns),
        "quality_report": quality,
        "preview": _record_values(cleaned.head(5)),
    }


@app.get("/tools")
def list_tools() -> list[dict[str, Any]]:
    from schemas import SCHEMAS

    return [{"name": name, "schema": schema} for name, schema in SCHEMAS.items()]


@app.post("/tools/{tool_name}")
def execute_tool(tool_name: str, request: ToolRequest) -> dict[str, Any]:
    store = _store(request.scope_id)
    if not store.get("mapping_confirmed") and tool_name not in {"math_eval", "data_quality"}:
        raise HTTPException(status_code=409, detail="Confirm a dataset mapping before running analysis tools.")
    result = agent.run_tool(tool_name, request.args, store)
    return _api_value(result)


@app.post("/ask")
def ask(request: AskRequest) -> dict[str, Any]:
    store = _store(request.scope_id)
    result = agent.ask(
        request.question,
        store,
        request.history,
        facility_id=request.facility_id,
    )
    return _api_value(result)


@app.post("/reports/{output_format}")
def export_report(output_format: Literal["markdown", "json", "docx", "pdf"], scope_id: str) -> Response:
    store = _store(scope_id)
    try:
        report_data = report.build_report_data(store)
        interpretation = report.generate_interpretation(
            report_data, preferred_model=store.get("llm_model") or store.get("gemini_model")
        )
        if output_format == "markdown":
            content = report.render_markdown(report_data, interpretation).encode("utf-8")
            return Response(content, media_type="text/markdown; charset=utf-8")
        if output_format == "json":
            return Response(report.render_report_json(report_data).encode("utf-8"), media_type="application/json")
        if output_format == "docx":
            content = report.render_docx(report_data, interpretation, store)
            return Response(content, media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document")
        content = report.render_pdf(report_data, store)
        return Response(content, media_type="application/pdf")
    except (ValueError, TypeError, KeyError, OSError, RuntimeError, db.StorageError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/ingestion/webhook")
def ingest_webhook(request: WebhookIngestRequest) -> JSONResponse:
    try:
        result = IngestionService().ingest(
            scope_id=request.scope_id,
            records=request.records,
            column_mapping=request.mapping,
            unit_factors=request.unit_factors,
        )
    except (TypeError, ValueError, OSError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return JSONResponse(result, status_code=202)
