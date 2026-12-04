# Virtual Energy Engineer architecture

## API boundary

`api/main.py` exposes the existing analysis and audit services through FastAPI.
The Streamlit interface still runs in-process by default. Its service calls go
through `ui/backend.py`, so existing deployments keep the same behavior while
`VE_BACKEND_MODE=api` proxies chat and tool calls to `VE_API_BASE_URL`.

```text
Streamlit ── direct mode ──> agent / tools / baseline / report
    │
    └── api mode ──────────> FastAPI ──> same service modules ──> SQLite/PostgreSQL
                                  ├── LLM provider adapter
                                  └── ingestion service ──> daily Parquet / TimescaleDB
```

Start the API with:

```powershell
.\.venv\Scripts\python.exe -m uvicorn api.main:app --host 127.0.0.1 --port 8000
```

The main routes are:

| Route | Purpose |
|---|---|
| `POST /data/upload` | Upload CSV/XLSX and get suggested column mapping |
| `POST /data/validate` | Apply confirmed mapping, validate readings, and clean measurements |
| `POST /data/register` | Register canonical frames from the Streamlit adapter under a scope |
| `GET /tools`, `POST /tools/{name}` | List tool schemas and run a tool under `scope_id` |
| `POST /ask` | Ask the agent using the scoped dataset and run history |
| `POST /reports/{markdown,json,docx,pdf}` | Build and download an audit report |
| `POST /ingestion/webhook` | Normalize incoming telemetry and write daily partitions |

The API keeps uploaded datasets in a process-local, scope-keyed registry for
this first migration step. Run one API worker when using uploads, or replace
`api/runtime.py` with shared storage before scaling API workers horizontally.
The existing database continues to own project settings and scoped tool runs.

## LLM provider adapter

Business modules depend on `llm_provider.py` message/config objects and a single
session interface. The adapter supports `gemini`, `openai`, `anthropic`,
`ollama`, and `vllm`; Ollama/vLLM use an OpenAI-compatible endpoint. Provider and
model selection use `LLM_PROVIDER` and `LLM_MODEL`. Credentials use the usual
provider variables (`GEMINI_API_KEY`, `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`);
local endpoints can set `OLLAMA_BASE_URL`, `VLLM_BASE_URL`, or `LLM_BASE_URL`.
`GEMINI_MODEL` remains available as a compatibility setting.

## Ingestion

`ingestion.service.IngestionService` applies `mapping.py` canonicalization and
validation, then writes Parquet files under
`data/ingested/scope_id=<scope>/date=<YYYY-MM-DD>/`. `POST /ingestion/webhook`
uses this path. `ingestion.mqtt.MQTTSubscriber` provides an optional Paho
subscriber; set `MQTT_ENABLED=true`, broker/topic variables, and
`INGESTION_MAPPING_JSON` to start it with the API. `TimescaleDBSink` implements
the same sink interface for a PostgreSQL/TimescaleDB connection string.

Use `VE_BACKEND_MODE=direct` for the current Streamlit process model, or set
`VE_BACKEND_MODE=api` and `VE_API_BASE_URL=http://127.0.0.1:8000` to proxy its
tool and chat calls. The API remains usable independently of Streamlit.
