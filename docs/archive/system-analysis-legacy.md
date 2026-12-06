# Báo cáo Phân tích Kỹ thuật Hệ thống Virtual Energy Engineer

> Báo cáo được tổng hợp trực tiếp từ mã nguồn hiện tại của dự án **Virtual Energy Engineer** (tại thư mục gốc và các phân hệ `ui/`, `api/`, `ingestion/`, `analytics/`, `templates/`, `data/`, `scripts/`, `tests/`). Mọi tên hàm, lớp, endpoint, tham số, ngưỡng kiểm định và phiên bản thư viện đều đối chiếu trực tiếp từ code đang chạy.

---

## Phần 1: Kiến trúc tổng thể & Luồng xử lý dữ liệu

### 1.1. Sơ đồ kiến trúc tổng thể

Hệ thống được thiết kế theo kiến trúc phân lớp tách biệt giữa giao diện người dùng, cổng REST API, lớp tiếp nhận dữ liệu tự động, lớp điều phối AI có kiểm chứng số liệu, lõi tính toán kỹ thuật năng lượng tất định (deterministic) và lớp lưu trữ bền vững. Giao diện Streamlit (`app.py`) hỗ trợ cả hai chế độ vận hành qua `ui/backend.py`: **chế độ trực tiếp (`VE_BACKEND_MODE=direct`)** gọi thẳng `agent.py` trong cùng tiến trình, và **chế độ dịch vụ (`VE_BACKEND_MODE=api`)** ủy quyền tính toán/hỏi đáp sang FastAPI (`api/main.py`).

```mermaid
flowchart TB
    subgraph External["Dịch vụ ngoài & Thiết bị"]
        LLM["LLM APIs\n(Gemini / OpenAI / Anthropic / Ollama / vLLM)"]
        METEO["Open-Meteo REST API\n(Forecast & Archive ERA5)"]
        MQTT_BROKER["MQTT Broker\n(Topic: energy/+/readings)"]
    end

    subgraph UI["Lớp Giao diện (Streamlit - app.py & ui/)"]
        APP["app.py\n(Scope URL, Sidebar, Dispatch)"]
        PAGES["ui/pages/\n(data, dashboard, seu_enpi,\nopportunities, report, chat)"]
        WPANEL["weather_panel.py\n(CDD/HDD & Live Forecast)"]
        UISTATE["ui/state.py\n(Snapshot SQLite ui_sessions,\nLRU _derived_cache)"]
        UIBACKEND["ui/backend.py\n(Facade: direct / api)"]
    end

    subgraph API["Lớp REST API (api/)"]
        FASTAPI["api/main.py\n(Upload, Validate, Tools,\nAsk, Reports, Webhook)"]
        RUNTIME["api/runtime.py\n(DatasetRegistry theo scope_id)"]
    end

    subgraph INGEST["Lớp Tiếp nhận Tự động (ingestion/)"]
        MQTTSUB["ingestion/mqtt.py\n(MQTTSubscriber - paho-mqtt)"]
        INGSERV["ingestion/service.py\n(IngestionService)"]
    end

    subgraph AI["Lớp Điều phối AI & Kiểm chứng"]
        AGENT["agent.py\n(run_tool, ask, ThreadPool,\n_model_result, _verify_reply)"]
        LLMPROV["llm_provider.py & gemini_service.py\n(LLMSession, Streaming, Fallback)"]
        SCHEMAS["schemas.py\n(12 Pydantic v2 + JSON Schema)"]
        VERIFY["verification.py\n(verify_results, extract_run_ids)"]
    end

    subgraph CORE["Lõi Tính toán & Báo cáo"]
        MAP["mapping.py\n(Gợi ý cột, Unit check, Canonicalize)"]
        TOOLS["tools.py\n(Compatibility Facade)"]
        ANALYTICS["analytics/\n(cleaning, dashboard, seu, enpi,\nenergy_balance, tariff_pq, opportunities)"]
        BASELINE["energy_baseline.py\n(OLS, 3PC/3PH/4P/5P, TOWT, ASHRAE 14)"]
        REPORT["report.py & templates/\n(MD, JSON, DOCX, PDF)"]
        PCONF["project_config.py & config.yaml\n(Cấu hình theo project_id)"]
    end

    subgraph STORAGE["Lớp Lưu trữ"]
        DB["db.py (RunRepository)\nSQLite WAL / PostgreSQL\n(runs, run_artifacts zlib, decisions,\nmapping_templates, facility_memory,\nproject_configs, ui_sessions)"]
        PARQUET["ParquetPartitionSink\n(data/ingested/scope_id=.../date=...)"]
        TIMESCALE["TimescaleDBSink\n(Bảng PostgreSQL JSONB)"]
    end

    APP --> PAGES
    APP --> WPANEL
    PAGES --> UISTATE
    PAGES --> UIBACKEND
    PAGES --> MAP
    PAGES --> REPORT
    WPANEL --> METEO
    PAGES --> METEO

    UIBACKEND -- "VE_BACKEND_MODE=direct" --> AGENT
    UIBACKEND -- "VE_BACKEND_MODE=api (HTTP)" --> FASTAPI

    FASTAPI --> RUNTIME
    FASTAPI --> MAP
    FASTAPI --> AGENT
    FASTAPI --> REPORT
    FASTAPI --> INGSERV
    FASTAPI -- "lifespan (MQTT_ENABLED)" --> MQTTSUB

    MQTT_BROKER --> MQTTSUB
    MQTTSUB --> INGSERV
    INGSERV --> MAP
    INGSERV --> PARQUET
    INGSERV --> TIMESCALE

    AGENT --> SCHEMAS
    AGENT --> LLMPROV
    AGENT --> VERIFY
    AGENT --> TOOLS
    AGENT --> BASELINE
    AGENT --> PCONF
    AGENT --> DB

    LLMPROV --> LLM
    TOOLS --> ANALYTICS
    BASELINE --> TOOLS
    BASELINE --> PCONF
    MAP --> DB
    MAP --> LLMPROV
    REPORT --> AGENT
    REPORT --> LLMPROV
    REPORT --> VERIFY
    REPORT --> DB
    PCONF --> DB
    UISTATE --> DB
```

---

### 1.2. Ba luồng dữ liệu chính

#### (1) Luồng upload file thủ công & làm sạch dữ liệu
1. **Tải lên & Định danh nguồn**: Người dùng tải file CSV/XLSX qua `ui/pages/data.py` (hoặc gọi `POST /data/upload` trên FastAPI). Hệ thống tính mã băm SHA-256 (`_hash_upload`), giải mã UTF-8/UTF-16 kèm tự nhận diện dấu phân cách `,`, `;`, `\t` (`csv.Sniffer`), nếu là `.xlsx` thì lưu `workbook_content` và liệt kê `sheet_names`.
2. **Gợi ý ánh xạ cột & Kiểm tra đơn vị**: `mapping.suggest_mapping()` ưu tiên khớp **template đã lưu** trong bảng `mapping_templates` (theo độ tương đồng Jaccard `>= 0.6`), sau đó mới dùng Gemini (`_suggest_with_gemini`, chỉ gửi tên cột khi bấm nút) hoặc từ điển từ khóa Việt/Anh (`_keyword_mapping`, hỗ trợ quy ước Project Haystack cho pha A/B/C, hơi, khí nén, nước lạnh). Song song, `mapping.detect_unit_issues()` phát hiện đơn vị `Wh`/`MWh`/`GWh` qua tên cột hoặc phân vị `P50/P75` khi thiết bị đang chạy (`_active_operating_mask`).
3. **Chuẩn hóa & Làm sạch Hampel**: Khi người dùng bấm **Xác nhận mapping** (hoặc gọi `POST /data/validate`), `mapping.apply_mapping()` đổi tên về các cột chuẩn (`CANONICAL_COLUMNS`), nhân hệ số quy đổi điện năng, ép kiểu thời gian về múi giờ `Asia/Ho_Chi_Minh`, tính `cdd` và `occupancy_people`/`occupancy_pct`. Sau đó `mapping.validate_mapped_data()` kiểm tra điều kiện tối thiểu, rồi `ui/backend.run_tool("data_quality", ...)` gọi `analytics.cleaning.clean()` chạy **Hampel filter theo từng chế độ vận hành** (cửa sổ 31 điểm, MAD), giữ bản gốc ở `store["measured_df"]` và bản đã làm sạch ở `store["clean_df"]` (cùng `store["df"]`).
4. **Lưu vết & Khôi phục phiên**: Mọi lần chạy được ghi vào bảng `runs` (`db.py`), và toàn bộ state + DataFrame nén `zlib` được lưu vào bảng `ui_sessions` theo `session_scope_id` gắn trên query param `?scope_id=...` để chống mất dữ liệu khi nhấn F5.

#### (2) Luồng nhận dữ liệu IoT/Webhook tự động
1. **Tiếp nhận**: Dữ liệu telemetry dạng JSON đi vào qua hai ngõ vào:
   - **Webhook HTTP**: `POST /ingestion/webhook` (`api/main.py`) nhận `WebhookIngestRequest` (`scope_id`, `records`, `mapping`, `unit_factors`) và trả về HTTP `202 Accepted`.
   - **MQTT Subscriber**: Nếu bật `MQTT_ENABLED=true`, FastAPI `lifespan` khởi chạy `MQTTSubscriber` (`ingestion/mqtt.py`) kết nối broker bằng `paho-mqtt`, đăng ký topic (`MQTT_TOPIC`), giải mã payload JSON (object, list hoặc `{"records": [...]}`).
2. **Chuẩn hóa & Kiểm định đầu vào**: Cả hai ngõ đều chuyển qua `IngestionService.ingest()` (`ingestion/service.py`). Hàm kiểm tra an toàn `scope_id` (`_safe_partition` chống path traversal), chuyển `records` thành DataFrame, chạy `mapping.apply_mapping()` và `mapping.validate_mapped_data()`. Bản ghi lỗi timestamp hoặc sai định dạng sẽ ném `ValueError` (HTTP `422` với webhook, log exception và bỏ qua bản ghi với MQTT để không làm sập worker).
3. **Ghi bền vững (Sink)**: Mặc định ghi vào `ParquetPartitionSink` theo phân vùng ngày `data/ingested/scope_id=<scope>/date=YYYY-MM-DD/part-<uuid>.parquet` bằng cơ chế **atomic write** (ghi `.parquet.tmp` rồi `os.replace()`). Ngoài ra hỗ trợ `TimescaleDBSink` ghi vào bảng PostgreSQL/TimescaleDB dưới dạng `(scope_id, timestamp TIMESTAMPTZ, payload JSONB)` với `ON CONFLICT DO UPDATE`.

#### (3) Luồng hỏi đáp AI có kiểm chứng số liệu
1. **Chuẩn bị ngữ cảnh**: Từ `ui/pages/chat.py` (streaming) hoặc `POST /ask`, `agent.ask()` nạp tối đa `12` tin nhắn gần nhất (`MAX_HISTORY_MESSAGES`), đọc `selected_context` (các `run_id` người dùng bấm *"Hỏi AI về..."* từ các trang phân tích, lọc theo `run_scope_id`) và tối đa `12` ghi chú/tối đa `4000` ký tự từ bảng `facility_memory` (`_facility_memory_text`).
2. **Vòng lặp Function Calling có giới hạn**: Khởi tạo `LLMSession` (`llm_provider.py`), đính kèm 12 khai báo tool từ `schemas.TOOLS` (chỉ cấp tool khi `mapping_confirmed=True`). Tối đa `MAX_TOOL_ROUNDS = 3` vòng và `MAX_TOOL_CALLS = 8` lượt gọi. Nếu LLM gọi nhiều tool độc lập trong cùng một lượt (và không chứa `data_quality` vì tool này đột biến `clean_df`), `agent.py` thực thi song song bằng `ThreadPoolExecutor`.
3. **Validate kép & Nén token**: Mỗi lời gọi tool đều đi qua `run_tool()` để kiểm tra 2 lớp (**JSON Schema Draft 2020-12** + **Pydantic v2 `strict=True`**), thực thi hàm phân tích tất định, ghi vào `db.log_run()` lấy `run_id`, sau đó đi qua `_model_result()` để cắt bỏ chuỗi dữ liệu lớn (biểu đồ, `tou_profile`, `sankey_nodes`, `cusum_series`...) trước khi trả JSON tóm tắt cho LLM.
4. **Streaming & Kiểm chứng hậu kiểm (Post-hoc Verification)**: Khi LLM trả câu trả lời văn bản cuối cùng, nếu UI hỗ trợ `stream_final`, `agent.ask()` gọi `session.generate_stream()` để truyền chunk trực tiếp lên `st.write_stream`. Sau đó `_verify_reply()` tải lại kết quả gốc từ SQLite (`db.get_runs`) và chạy `verification.verify_results()` kiểm tra từng con số, đơn vị, số viết bằng chữ và trích dẫn `[run_id: N]`. Nếu không khớp, hệ thống tự động chạy tối đa `MAX_VERIFY_RETRIES = 1` lượt sửa văn bản (tắt tools) dựa trên bằng chứng JSON thực tế và gắn badge trạng thái (`verified`, `repaired`, `warning`, hoặc `not_applicable`) lên giao diện.

---

## Phần 2: Phân tích chi tiết từng Module & Tính năng

### 2.1. `app.py` & Thư mục `ui/` (`constants.py`, `state.py`, `backend.py`, `components.py`, `project_controls.py`, `ui/pages/*`)

* **Vai trò & Trách nhiệm chính**:
  * `app.py`: Điểm vào ứng dụng Streamlit, thiết lập `st.set_page_config`, nạp CSS (`assets/workspace.css`), khôi phục session theo `?scope_id=...`, kiểm tra trạng thái kết nối LLM (cache theo `connection_cache_key()`), điều phối 6 trang chức năng và lưu snapshot cuối mỗi lượt chạy.
  * `ui/constants.py`: Định nghĩa nhãn tiếng Việt (`CATEGORY_LABELS`, `MV_GRANULARITY_LABELS`), bảng màu biểu đồ (`METER_COLORS`), danh sách file mẫu (`SAMPLE_FILES`), giới hạn cache (`MAX_DERIVED_CACHE_ENTRIES = 24`).
  * `ui/state.py`: Quản lý vòng đời state, đọc file CSV/XLSX đa encoding, cache kết quả tính toán theo khóa ổn định (`_derived_cache_key`), tính `decision_scope_id` (SHA-256), và lưu/khôi phục toàn bộ phiên làm việc trong SQLite (`ui_sessions`).
  * `ui/backend.py`: Lớp facade chuyển đổi mượt giữa chạy nội bộ (`direct`) và gọi REST API (`api`).
  * `ui/components.py` & `ui/project_controls.py`: Thanh điều hướng sidebar, stepper 3 bước nạp dữ liệu, hiển thị chất lượng khoảng đo, quản lý đa dự án và form cấu hình thông số dự án (`tariff_vnd_per_kwh`, `emission_factor_kg_per_kwh`, `seu_threshold`, `financial_assumptions`, `power_factor_penalty`, `opportunities` JSON).
  * `ui/pages/`:
    * `data.py`: Upload/chọn mẫu, chọn sheet Excel, bảng `st.data_editor` ánh xạ cột, gợi ý bằng Gemini, cảnh báo và checkbox xác nhận quy đổi đơn vị (`Wh`/`MWh`/`GWh`), lưu/nạp `mapping_templates`, kích hoạt `data_quality` và làm giàu thời tiết Open-Meteo Archive.
    * `dashboard.py`: Lọc khoảng ngày & mức gộp (`day`/`week`/`month`), KPI tổng quan, chi phí TOU, thời tiết/CDD/HDD, đối chiếu công tơ tổng vs phụ tải, biểu đồ cột chồng + đường sản lượng + nhiệt độ (`_build_dashboard_figure`), và chức năng **So sánh hai tháng** (`compare_periods`).
    * `seu_enpi.py`: Chia 3 tab: *(1) Đường cơ sở M&V + Pareto SEU + hồi quy EnPI*, *(2) Cân bằng Đa năng lượng (Sankey GJ/TOE, lò hơi, chiller)*, *(3) Biểu giá TOU & Chất lượng điện (Load Factor, cos φ, tiền phản kháng, bù kVAr)*. Hỗ trợ nhập bảng NRA động (`_edit_baseline_adjustments`) và vẽ biểu đồ CUSUM.
    * `opportunities.py`: Hiển thị bảng cơ hội tiết kiệm (cả `measured` và `assumed`), ghi nhận quyết định `Approve`/`Reject` theo `decision_scope_id` vào SQLite, cho phép xuất báo cáo nhanh.
    * `report.py`: Tạo báo cáo tổng hợp và tải xuống 4 định dạng (`DOCX`, `PDF`, `Markdown`, `JSON`), tự động vô hiệu hóa bản xuất cũ khi quyết định phê duyệt hoặc thông số thay đổi.
    * `chat.py`: Giao diện trợ lý ảo sử dụng `@st.fragment`, nút gợi ý câu hỏi, trạng thái tiến trình chạy tool (`st.status`), streaming text (`st.write_stream`), badge kiểm chứng số liệu và expander xem JSON gốc theo từng `run_id`.
* **Hàm / Class cốt lõi**:
  * `initialize_store(requested_scope_id)` & `save_session(store, active_page)`: Lưu `state_json` và 4 DataFrame (`raw_df`, `df`, `clean_df`, `measured_df`) nén `zlib` cùng `workbook_content` vào bảng `ui_sessions`.
  * `_session_cached(store, key, factory)`: LRU cache trong bộ nhớ phiên tối đa 24 mục, khóa dựa trên `(upload_fingerprint, upload_sheet, mapping_revision, run_scope_id, *parts)`; tự động bỏ qua không cache kết quả chứa `"error"`.
  * `backend.run_tool(...)` / `backend.ask(...)`: Nếu `VE_BACKEND_MODE=api`, `_ensure_remote_store()` đồng bộ frame lên `POST /data/register` khi `sync_key` thay đổi rồi gọi `/tools/{name}` hoặc `/ask`, sau đó `_restore_value()` tái tạo DataFrame từ payload `__dataframe__`.
* **Cơ chế tối ưu & Bảo vệ lỗi**:
  * **Chống F5 mất dữ liệu**: Gắn `session_scope_id` (32 ký tự hex) vào `st.query_params["scope_id"]` và snapshot vào `ui_sessions` cùng `frame_attrs`.
  * **Streaming thật & Tự sửa UI**: `chat.py` truyền `stream_to_ui` (`st.write_stream`) vào `agent.ask`; nếu `_verify_reply()` sửa câu trả lời sau khi stream xong, UI thay thế hiển thị bằng bản đã hiệu chỉnh (`st.markdown`).
  * **Cô lập widget khi đổi file/sheet**: Dùng `upload_widget_revision`, `mapping_revision` và `upload_fingerprint` trong `key` của các widget Streamlit để tránh đụng độ `st.session_state` khi rời trang hoặc đổi sheet.

---

### 2.2. Thư mục `api/` (`api/main.py`, `api/runtime.py`, `api/__init__.py`)

* **Vai trò & Trách nhiệm chính**: Cung cấp lớp REST API bằng FastAPI phục vụ tách biệt giao diện hoặc tích hợp hệ thống ngoài, đồng thời quản lý vòng đời `MQTTSubscriber` khi khởi động.
* **Hàm / Class / Endpoint cốt lõi**:
  * `DatasetRegistry` (`api/runtime.py`): Bộ lưu trữ thread-safe (dùng `threading.RLock`) ánh xạ `scope_id` (`^[A-Za-z0-9_.-]{1,128}$`) tới dictionary `store` trên RAM của tiến trình API. Các phương thức: `validate_scope`, `get`, `put`, `require`, `clear`.
  * `lifespan(application)`: `@asynccontextmanager` đọc biến `MQTT_ENABLED`; nếu bật thì khởi tạo và chạy `MQTTSubscriber` nền, dừng an toàn khi shutdown.
  * Endpoints trong `api/main.py`:
    * `GET /health`: Trả `{"status": "ok"}`.
    * `POST /data/upload`: Nhận `UploadFile` CSV/XLSX (`scope_id` tùy chọn), đọc DataFrame, gợi ý mapping bằng từ khóa (`use_ai=False`), lưu `raw_df` và trả preview 5 dòng.
    * `POST /data/register`: Nhận `DataRegistrationRequest` (JSON records cho `data`, `clean_data`, `measured_data`, `project_id`, `config`) để đồng bộ store từ Streamlit API mode hoặc client ngoài.
    * `POST /data/validate`: Nhận `DataValidationRequest`, chạy `mapping.apply_mapping()`, `validate_mapped_data()` và `clean()`, cập nhật `df`, `measured_df`, `clean_df`, `mapping_confirmed=True` vào `DatasetRegistry`.
    * `GET /tools`: Liệt kê 12 tool và JSON Schema từ `schemas.SCHEMAS`.
    * `POST /tools/{tool_name}`: Chạy `agent.run_tool()` trên store của `scope_id`; tuần tự hóa DataFrame thành cấu trúc `{"__dataframe__": True, "records": ..., "index": ..., "index_name": ...}` qua `_api_value()`.
    * `POST /ask`: Gọi `agent.ask()` với câu hỏi, lịch sử chat và `facility_id`.
    * `POST /reports/{output_format}`: Xuất báo cáo (`markdown`, `json`, `docx`, `pdf`) bằng `report.build_report_data()`, `generate_interpretation()` và các hàm render tương ứng.
    * `POST /ingestion/webhook`: Nhận `WebhookIngestRequest` (`scope_id`, `records`, `mapping`, `unit_factors`), gọi `IngestionService().ingest()` và trả HTTP `202`.
* **Cơ chế tối ưu & Bảo vệ lỗi**:
  * Toàn bộ Pydantic request model đều đặt `ConfigDict(extra="forbid")` chặn tham số lạ; `AskRequest.question` giới hạn `1..20,000` ký tự.
  * Chặn chạy tool phân tích khi `mapping_confirmed` chưa `True` (trả HTTP `409`), trừ `math_eval` và `data_quality`.
  * Kiểm tra định dạng file upload (chỉ CSV/XLSX/XLSM, sai trả `415`), kiểm tra `scope_id` (sai trả `422`), thiếu `scope_id` hoặc `project_id` trả `404`.

---

### 2.3. Thư mục `ingestion/` (`ingestion/service.py`, `ingestion/mqtt.py`, `ingestion/__init__.py`)

* **Vai trò & Trách nhiệm chính**: Chuẩn hóa các bản ghi telemetry dạng luồng từ Webhook hoặc MQTT thành schema chuẩn và ghi xuống lưu trữ phân vùng theo ngày hoặc cơ sở dữ liệu chuỗi thời gian.
* **Hàm / Class cốt lõi**:
  * `RecordSink` (Protocol): Giao diện chuẩn `write(scope_id: str, frame: pd.DataFrame) -> int`.
  * `ParquetPartitionSink(root="data/ingested")`: Gom nhóm theo ngày `YYYY-MM-DD`, lưu xuống `root/scope_id=<scope>/date=<day>/part-<uuid>.parquet` bằng `pyarrow`.
  * `TimescaleDBSink(dsn, table="ve_measurements")`: Kết nối PostgreSQL qua `psycopg`, tự tạo bảng `(scope_id TEXT, timestamp TIMESTAMPTZ, payload JSONB, PRIMARY KEY(scope_id, timestamp))` và thực hiện `executemany` với `ON CONFLICT ... DO UPDATE`.
  * `IngestionService(sink=None)`: Hàm `ingest(scope_id, records, column_mapping, unit_factors)` chuyển records sang DataFrame, gọi `mapping.apply_mapping()` + `mapping.validate_mapped_data()` rồi ghi vào `sink`.
  * `MQTTSubscriber` (`ingestion/mqtt.py`): Sử dụng `paho.mqtt.client.Client(CallbackAPIVersion.VERSION2)` kết nối bất đồng bộ (`loop_start()`), lắng nghe `_on_message`, phân tích JSON và đẩy vào `IngestionService.ingest()`.
* **Cơ chế tối ưu & Bảo vệ lỗi**:
  * `_safe_partition(scope_id)`: Kiểm tra regex `[A-Za-z0-9_.-]{1,128}` và cấm `.` / `..` để ngăn chặn tấn công **Path Traversal** khi tạo thư mục Parquet.
  * **Ghi nguyên tử (Atomic Write)**: `ParquetPartitionSink` luôn ghi vào file tạm `.parquet.tmp` rồi mới gọi `os.replace(temporary, destination)` để tránh file hỏng khi tiến trình bị ngắt giữa chừng.
  * `TimescaleDBSink` kiểm tra tên bảng bằng regex `[A-Za-z_][A-Za-z0-9_]*` và bind identifier qua `psycopg.sql.Identifier` để chống SQL Injection.
  * `MQTTSubscriber._on_message` bắt ngoại lệ JSON/Validation và ghi log thay vì làm văng thread nền.

---

### 2.4. `agent.py`

* **Vai trò & Trách nhiệm chính**: Bộ điều phối trung tâm giữa LLM, các hàm kiểm chứng schema, lõi tính toán năng lượng, SQLite lưu vết (`runs`) và bộ kiểm chứng số liệu đầu ra.
* **Hàm / Class cốt lõi**:
  * `run_tool(name, args, store)`: Validate tham số qua 2 lớp (`jsonschema.Draft202012Validator` và `TOOL_MODELS[name].model_validate`), thực thi logic của 1 trong 12 tool, ghi log vào `db.log_run(...)` để lấy `run_id`, cập nhật `store["clean_df"]` (và lưu `store["measured_df"]`) nếu tool là `data_quality`.
  * `_model_result(tool, result)`: Lọc/rút gọn kết quả tool trước khi đưa vào context gửi LLM (giữ KPI tóm tắt, loại bỏ mảng chuỗi lớn như `aggregated`, `sankey_nodes`, `sankey_links`, `tou_profile`, `pf_alerts`, `cusum_series`, `monthly`).
  * `_facility_memory_text(memory)`: Đóng gói tối đa 12 ghi chú (`MAX_FACILITY_MEMORY_ITEMS`) và 4.000 ký tự (`MAX_FACILITY_MEMORY_CHARS`) thành dữ liệu tham khảo JSON trong system prompt (nhấn mạnh LLM coi là dữ liệu, không phải chỉ thị).
  * `_verify_reply(...)`: Tải lại kết quả nguồn đã ghi trong DB theo `run_ids` & `scope_id`, gọi `verification.verify_results()`, nếu sai lệch thì gửi prompt sửa lỗi dạng văn bản (tối đa `MAX_VERIFY_RETRIES = 1`, tắt tools).
  * `ask(question, store, history, *, on_tool_call, stream_final, facility_id)`: Điều phối toàn bộ hội thoại multi-turn tool calling (`MAX_TOOL_ROUNDS = 3`, `MAX_TOOL_CALLS = 8`), hỗ trợ tiêm `selected_context` (tối đa 12 `run_id`), chạy song song nhiều tool bằng `ThreadPoolExecutor`, và streaming câu trả lời cuối qua `session.generate_stream()`.
* **Cơ chế tối ưu & Bảo vệ lỗi**:
  * **Kiểm tra ranh giới dữ liệu thô vs đã làm sạch**: Các tool `energy_balance`, `tariff_power_quality`, `energy_baseline` bắt buộc dùng `measured_df` (dữ liệu đo gốc trước khi Hampel nội suy/loại bỏ), chặn chạy nếu chỉ có `clean_df`.
  * **An toàn thực thi song song**: Chỉ bật `ThreadPoolExecutor` khi có `> 1` function call và **không có** `data_quality` trong batch (tránh race condition khi cập nhật `store["clean_df"]`).
  * **Bảo toàn chữ ký tư duy (Thought Signature)**: Giữ nguyên `model_content` gốc từ Gemini trong `contents` cho vòng lặp tiếp theo.
  * **Chặn prompt injection**: System prompt phân định ranh giới chỉ thị vs dữ liệu, không cho LLM tự tính nhẩm (bắt buộc dùng `math_eval`), và tách ngữ cảnh `scope_id` khi đọc DB.

---

### 2.5. `llm_provider.py` & `gemini_service.py`

* **Vai trò & Trách nhiệm chính**:
  * `llm_provider.py`: Lớp trừu tượng đa nhà cung cấp LLM (Provider-neutral adapter) không phụ thuộc thư viện wrapper ngoài, thống nhất cấu trúc `Content`, `Part`, `FunctionCall`, `FunctionResponse`, `Tool`, `GenerationConfig`, `LLMSession` cho **5 provider**: `gemini`, `openai`, `anthropic`, `ollama`, `vllm` (kèm alias `claude` -> `anthropic`, `local` -> `ollama`, `openai-compatible` -> `vllm`).
  * `gemini_service.py`: Adapter chuyên biệt cho Google Gemini qua SDK `google-genai`, tự nạp `.env` (chỉ 3 biến `GEMINI_API_KEY`, `GEMINI_MODEL`, `GEMINI_FALLBACK_MODELS`), quản lý chuỗi fallback model (`gemini-2.5-flash` -> `gemini-2.5-flash-lite`, `gemini-2.5-pro`) và chuẩn hóa thông báo lỗi SDK.
* **Hàm / Class cốt lõi**:
  * `provider_name()`, `model_name()`, `is_configured()`, `check_connection()`, `connection_cache_key()`: Kiểm tra cấu hình/metadata model không tốn token sinh nội dung (Gemini dùng `client.models.get` với timeout 4 giây).
  * `LLMSession.generate(contents, config)` & `LLMSession.generate_stream(contents, config)`: Chuyển đổi qua lại giữa định dạng chuẩn nội bộ và JSON payload của từng hãng (`/chat/completions` cho OpenAI/Ollama/vLLM, `/v1/messages` cho Anthropic, hoặc `GeminiSession` cho Gemini).
  * `GeminiSession.generate()` / `generate_stream()`: Giữ `active_model` xuyên suốt các vòng function calling; tự động chuyển sang model dự phòng khi gặp lỗi `404`, `500`, `503`, `504` (`NOT_FOUND`, `UNAVAILABLE`, `INTERNAL`, `DEADLINE_EXCEEDED`).
* **Cơ chế tối ưu & Bảo vệ lỗi**:
  * **Streaming thật**: Gemini gọi `client.models.generate_content_stream` (chỉ fallback nếu chưa yield chunk nào); OpenAI/Ollama/vLLM dùng `requests.post(..., stream=True)` đọc SSE `data: ...` từng dòng đến `[DONE]`.
  * **Che giấu chi tiết lỗi nhạy cảm**: `error_message()` chuẩn hóa các mã lỗi HTTP 400/401/403/404/429 thành thông báo thân thiện bằng tiếng Việt, không rò rỉ API key hay stack trace.
  * **Tương thích ngược**: `CompatibleFunctionDeclaration` kế thừa `_google_types.FunctionDeclaration` nhưng vẫn giữ `_input_schema` cho caller/provider khác (Anthropic/OpenAI).

---

### 2.6. `schemas.py`

* **Vai trò & Trách nhiệm chính**: Định nghĩa hợp đồng dữ liệu đầu vào nghiêm ngặt bằng **Pydantic v2** cho toàn bộ 12 công cụ của AI Agent, đồng thời biên dịch thành `SCHEMAS` (JSON Schema chuẩn) và `TOOLS` (`ToolDeclaration` cho LLM).
* **Hàm / Class cốt lõi**:
  * `ToolArgs(BaseModel)`: Lớp cơ sở cấu hình `ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)`.
  * Custom types: `Day` (`YYYY-MM-DD` + `AfterValidator(_calendar_date)` kiểm tra ngày lịch hợp lệ), `Month` (`YYYY-MM`), `Meter` (`^kwh_[A-Za-z0-9_]+$`), `Fuel` (`Literal[...]`), `BaselineDriver` (`Literal[8 biến]`).
  * 12 Model con: `EnergyBalance`, `TariffPowerQuality`, `DatasetSummary`, `DateRange` / `DashboardData`, `DataQuality`, `SeuAnalysis`, `Enpi`, `NonRoutineAdjustment` / `EnergyBaseline`, `ComparePeriods`, `ListOpportunities`, `AuditOverview`, `MathEval`.
  * `_gemini_parameters(schema, definitions)` & `build_tool_contracts(models)`: Giải tham chiếu `$ref`/`$defs`, loại bỏ trường thừa (`title`, `default`, `uniqueItems`), nhúng `examples[0]` vào `description` để hướng dẫn LLM gọi tool chính xác.
* **Cơ chế tối ưu & Bảo vệ lỗi**:
  * `@model_validator(mode="after")` kiểm tra logic liên trường: `start_date <= end_date` (`DateRange`), `baseline_start <= baseline_end < reporting_start <= reporting_end`, `ols` bắt buộc có ít nhất 1 driver, `towt` bắt buộc `granularity="hourly"` (`EnergyBaseline`).
  * Chặn trùng lặp driver bằng `AfterValidator(_unique)`.
  * `MathEval.expression` chặn ký tự lạ bằng regex `^[0-9.()+*/ \-]+$` và giới hạn 256 ký tự.

---

### 2.7. `verification.py`

* **Vai trò & Trách nhiệm chính**: Hệ thống **hậu kiểm tất định (deterministic post-hoc verification)** kiểm tra độ trung thực của mọi con số và trích dẫn trong câu trả lời AI (cả ở `agent.py` và `report.py`, cũng như CLI `scripts/verify_numbers.py`).
* **Hàm / Class cốt lõi**:
  * `extract_run_ids(answer)`: Trích xuất danh sách `run_id` duy nhất từ các dạng `[run_id: 123]`, `[123]`, `run_id=123`.
  * `_source_facts(value, path)`: Đệ quy phân rã JSON kết quả công cụ thành tập `_Fact(value: Decimal, unit, meter, metric, context, source_path)`, tự suy luận đơn vị (`kwh`, `vnd`, `%`, `fraction`, `tco2e`, `kwh/tấn`, `°c`, `count`...) và ngữ cảnh công tơ/kỳ.
  * `_derived_facts(facts)`: Tự động sinh các giá trị phái sinh hợp lệ (tổng `A + B`, hiệu `A - B`, % thay đổi `(A - B) / A * 100`) từ các `_Fact` cùng `(unit, meter, context)` (giới hạn 128 phần tử/nhóm để chặn bùng nổ tổ hợp).
  * `_written_quantity_spans(claim)`: Phát hiện **số viết bằng chữ** (tiếng Việt/tiếng Anh như *"hai mươi"*, *"triệu"*, *"một nửa"*, *"gấp đôi"*) đi kèm đơn vị hoặc động từ định lượng để gắn cờ chưa kiểm chứng (ép LLM dùng chữ số 0-9).
  * `verify_results(answer, results)`: Đối chiếu từng mệnh đề (`_claim_groups`) với tập `_Fact` của các `run_id` được trích dẫn ngay sau/trước mệnh đề đó, so khớp số dạng `1.234,56` hoặc `1,234.56` kèm làm tròn `ROUND_HALF_UP`, thang đo (`nghìn`/`triệu`/`tỷ`) và phân biệt rõ `saving_assumption` vs `savings` thực đo.
* **Cơ chế tối ưu & Bảo vệ lỗi**:
  * Loại bỏ số thứ tự danh sách đầu dòng (`1.`, `2)`), nhãn chuẩn tham chiếu (`ISO 50001`, `ASHRAE 14`, `Scope 1/2/3`) để tránh báo động giả.
  * Sử dụng số học thập phân chính xác `decimal.Decimal` thay vì `float` để tránh sai số dấu phẩy động khi đối chiếu làm tròn.

---

### 2.8. Thư mục `analytics/` & Lớp facade `tools.py`

* **Vai trò & Trách nhiệm chính**:
  * `analytics/utils.py`: Hằng số vật lý (`GJ_PER_KWH = 0.0036`, `GJ_PER_TOE = 41.868`, `KW_PER_REFRIGERATION_TON = 3.51685284`, `REPORTING_TIMEZONE = "Asia/Ho_Chi_Minh"`), hàm tính an toàn `math_eval()` bằng `ast.parse`, chuẩn hóa nhãn tiếng Việt (`normalize_label`), chuẩn hóa thời gian (`reporting_timestamps`), xử lý trùng lặp/xung đột mốc đo (`resolve_measurement_rows`), chọn ranh giới công tơ tổng (`total_meter_columns`), và trình thực thi DuckDB theo lô (`_batches` 32.768 dòng, `_query_batches`).
  * `analytics/cleaning.py`: Làm sạch chuỗi điện năng bằng **Hampel filter** theo chế độ vận hành (`_operating_state`), phát hiện tải nền bất thường lúc nghỉ (`high_idle_load_intervals`) và nội suy tuyến tính khoảng thiếu ngắn (`max_interp_gap`, mặc định `3`).
  * `analytics/dashboard.py`: Tổng hợp KPI & chuỗi thời gian bằng DuckDB (`dashboard_analysis`, `aggregate_consumption`), tóm tắt bộ dữ liệu (`dataset_summary`), so sánh 2 tháng (`compare_periods`), tính ngày độ (`degree_days_summary`), phân tích độ nhạy nhiệt (`weather_sensitivity_analysis`) và ghép thời tiết lịch sử (`merge_historical_weather`).
  * `analytics/seu.py`: Xếp hạng phụ tải theo nguyên lý Pareto (`seu_pareto`) dùng DuckDB quét theo cột (`_meter_totals`).
  * `analytics/enpi.py`: Tính suất tiêu hao `kWh/tấn` (riêng các dòng `facility_type == "Nha_may"`) và hồi quy OLS đa biến (`enpi_regression`, `_fit_enpi`) có chuẩn hóa Z-score để kiểm tra hạng ma trận (`np.linalg.lstsq`).
  * `analytics/energy_balance.py`: Cân bằng năng lượng đầu vào quy đổi sang **GJ** và **TOE** (điện năng + 6 loại nhiên liệu lò hơi theo NCV và hệ số CO₂ IPCC), tính hiệu suất lò hơi (%), suất tiêu thụ chiller (`kW/RT`, `COP`, xếp hạng `Tốt`/`Trung bình`/`Kém`), xây dựng dữ liệu biểu đồ Sankey (`sankey_nodes`, `sankey_links`) và SEU đa năng lượng.
  * `analytics/tariff_pq.py`: Phân tích chi phí điện theo khung giờ TOU (`_tariff_weights` hỗ trợ cột `tariff_peak_fraction` chia tỷ lệ phút giao ca giữa bình thường và cao điểm), kịch bản dịch tải 10%, công suất đỉnh `peak_demand_kw`, Load Factor, phân tích `power_factor` (`cos φ < min_pf`), ước tính tiền phạt công suất phản kháng (`cost * (target / low_pf - 1)`) và dung lượng tụ bù sơ bộ (`kW * (tan(arccos(pf)) - tan(arccos(target)))`).
  * `analytics/opportunities.py`: Đánh giá danh sách cơ hội tiết kiệm (`list_opportunities`) hỗ trợ 4 phương pháp: `assumed`, `tou_shift`, `idle_load`, `power_factor_penalty`, kèm bộ tính tài chính vòng đời đầy đủ `evaluate_ecm_financials()` (NPV, IRR bằng `scipy.optimize.brentq`, SIR, Simple/Discounted Payback, MAC VNĐ/tCO₂e, phát thải Scope 1, Biogenic CO₂, Scope 2 Location-based & Market-based).
  * `tools.py`: Giữ API tương thích ngược, tự động nạp cấu hình theo `project_id` qua `project_config.load_project_config()` trước khi gọi xuống `analytics/*`.
* **Cơ chế tối ưu & Bảo vệ lỗi**:
  * **Xử lý dữ liệu lớn bằng DuckDB Out-of-Core**: `_query_batches()` chia DataFrame thành lô `32.768` dòng, nạp vào DuckDB với `memory_limit="192MB"`, `threads=2`, `temp_directory=TemporaryDirectory()` để tự ghi tràn đĩa khi vượt RAM (đã benchmark 500.000 dòng).
  * **Hampel filter thông minh (`cleaning.py`)**:
    * Cửa sổ trượt vector hóa (`sliding_window_view`) bán kính 15 (tổng 31 điểm), chunk 8.192 dòng, ngưỡng `3 * 1.4826 * MAD`.
    * Phân đoạn chuỗi thời gian theo nhịp lấy mẫu (`cadence`) để không trượt cửa sổ qua khoảng gián đoạn dữ liệu.
    * **Kiểm tra chéo trạng thái vận hành (`_operating_state`)**: Tách riêng chế độ chạy (`_RUNNING`), dừng (`_STOPPED`), khởi động (`_STARTING`) và dựa trên `operating_hours`. Bảo vệ đỉnh dương lúc khởi động ca (`starting[1:] |= (state[1:] == 1) & (state[:-1] == 0)`) không bị xóa nhầm là outlier.
    * **Kiểm tra chéo hiệu suất Chiller**: Nếu `kwh_chiller` chạy cùng `cooling_load_rth > 0` mà tỷ lệ `kWh/RTh` bình thường theo Hampel thì bảo vệ không xóa dù ngoài ca.
    * Không bao giờ nội suy cột `kwh_total`, và chỉ nội suy khoảng trống `<= max_interp_gap` nằm lọt giữa hai đầu cùng một phân đoạn liên tục (`anchors.ffill().eq(anchors.bfill())`).
  * **Chống đếm trùng & Mất nhất quán ranh giới đo**: `resolve_measurement_rows()` tách dòng lặp giống hệt nhau (giữ 1) khỏi dòng xung đột cùng timestamp (loại cả cụm và cảnh báo). `total_meter_columns()` nhất quán chọn công tơ tổng hoặc tổng phụ tải cho toàn bộ dataset.
  * **An toàn biểu thức toán học**: `math_eval()` phân tích cây AST của Python và chỉ cho phép `ast.Constant` số, phép toán `+`, `-`, `*`, `/` và dấu `+`/`-` một ngôi; tuyệt đối không dùng `eval()`.

---

### 2.9. `energy_baseline.py`

* **Vai trò & Trách nhiệm chính**: Lõi lập mô hình Đường cơ sở Năng lượng (EnB) và Đo lường & Kiểm chứng (M&V) theo chuẩn **ASHRAE Guideline 14-2023** ở 4 độ phân giải (`hourly`, `daily`, `shift`, `monthly`).
* **Hàm / Class cốt lõi**:
  * `normalized_baseline(...)`: Hàm chính thực hiện toàn bộ pipeline M&V:
    1. Kiểm tra lịch lấy mẫu (`_sampling_schedule`) và ghép khoảng đo hợp lệ từng kỳ (`_interval_samples`).
    2. Huấn luyện mô hình trên kỳ cơ sở theo 7 lựa chọn (`BASELINE_MODEL_TYPES`):
       * `ols`: Hồi quy tuyến tính đa biến (`_fit_linear` chuẩn hóa tâm/độ lệch chuẩn, dùng `np.linalg.lstsq`).
       * `3pc`, `3ph`, `4p`, `5p`: Các mô hình Change-Point nhiệt độ (`_change_point_fit`) tìm lưới điểm cân bằng bước `0.5 °C` trong `[Q10, Q90]` sao cho tối thiểu SSE và thỏa mãn **ràng buộc vật lý** (`_physical_slopes`: hệ số nhiệt/CDD/HDD phải `>= 0`).
       * `towt`: Mô hình **Time-of-Week and Temperature** (`_towt_fit`, `_Towt`) theo quy tắc LBNL: mã hóa `168` giờ trong tuần (`day_of_week * 24 + hour`), tự phân loại giờ `occupied` nếu >65% phần dư mô hình nhiệt thô dương, dựng đường nhiệt gấp khúc tại các nút `(40, 55, 65, 75, 90) °F` (yêu cầu tối thiểu 20 quan sát mỗi đoạn).
       * `auto`: Chạy thử tất cả các mô hình hợp lệ (`_auto_fit`), lọc theo `_physical_slopes` và chọn mô hình có `RMSE` (hiệu chỉnh bậc tự do) thấp nhất.
    3. Kiểm định thống kê (`_coefficient_tests`, `_ashrae_check`): Tính `std_err`, `t_stat`, `p_value` (phân phối Student-t `scipy.stats.t.sf`), `VIF` cho từng hệ số; kiểm tra `CV(RMSE)` và `|NMBE|` theo ngưỡng của từng độ phân giải (với `monthly` và `shift` gom tổng các tháng/ngày đủ ca trước khi đánh giá).
    4. Dự báo kỳ báo cáo, áp dụng Điều chỉnh phi thường lệ **NRA** (`_apply_adjustments`, hỗ trợ phân bổ theo phần giao thời gian thực đối với ca đêm), tính **FSU** (Fractional Savings Uncertainty) ở mức 90% và 95% theo ASHRAE 14 Phụ lục B (`_uncertainty`, có hiệu chỉnh tự tương quan bậc 1 `rho` thành `n_effective`) và tạo chuỗi **CUSUM** (`cusum_series`).
* **Cơ chế tối ưu & Bảo vệ lỗi**:
  * Chặn ngoại suy vượt miền quan sát: Tự động loại các dòng kỳ báo cáo có giá trị driver nằm ngoài `[min, max]` của kỳ cơ sở (`out_of_range_rows`) hoặc giờ tuần chưa xuất hiện ở kỳ cơ sở đối với TOWT.
  * Loại bỏ dự báo âm vượt ngưỡng sai số dấu (`rounding_tol = 32 * eps * max_actual`).
  * Không cho phép giảm độ bất định khi tự tương quan âm (`positive_rho = max(0.0, rho)`).
  * Sử dụng `math.fsum` khi tổng hợp `actual_kwh`, `expected_kwh`, `savings_kwh`, `nra_kwh` để triệt tiêu sai số cộng dồn số thực.

---

### 2.10. `mapping.py`

* **Vai trò & Trách nhiệm chính**: Chuẩn hóa tên cột đầu vào đa dạng (tiếng Việt, tiếng Anh, chuẩn Project Haystack) sang `CANONICAL_COLUMNS` (48 tên cột chuẩn từ `_SCHEMA_HEADERS` + `occupancy_people`, `occupancy_pct`, `tariff_peak_fraction`), phát hiện sai lệch đơn vị điện năng và quản lý mapping template.
* **Hàm / Class cốt lõi**:
  * `suggest_mapping(df, use_ai, preferred_model, customer_name, use_templates)`: Chuỗi ưu tiên 3 tầng: Template đã lưu (`find_mapping_template`) -> Gemini JSON Schema (`_suggest_with_gemini`) -> Bộ từ khóa `_keyword_mapping` + `_industrial_keyword_target`.
  * `detect_unit_issues(df, mapping)`: Kết hợp nhận diện từ khóa đơn vị (`Wh`/`MWh`/`GWh`) và so sánh phân vị `P50`/`P75` (tỉ lệ lệch `>= 100` lần) chỉ tính trên các bản ghi đang hoạt động (`_active_operating_mask`).
  * `apply_mapping(df, mapping, unit_factors, cdd_base_temp_c)`: Kiểm tra trùng cột, cấm ánh xạ nhiều cột nguồn vào cùng 1 cột chuẩn, chuẩn hóa nhãn danh mục (`facility_type`, `tariff_period`, `operating_status`, `occupancy_unit`, `fuel_type`), nhân hệ số đơn vị kWh, kiểm tra biên giá trị (`_BOUNDED_FIELDS`), suy dẫn `occupancy_people`/`occupancy_pct` và tính cột `cdd`.
  * `validate_mapped_data(df)`, `save_mapping_template(...)`, `load_mapping_template(...)`.
* **Cơ chế tối ưu & Bảo vệ lỗi**:
  * Chặn ánh xạ cột công suất (`kW`, `MW`, `GW`, `W`) vào các cột điện năng `kwh_*`, và chặn cột `kwh`/`MWh` ánh xạ vào `peak_demand_kw`.
  * Bắt buộc người dùng xác nhận hệ số nhân nếu tên cột ghi rõ `MWh`/`Wh`/`GWh` (`factor != expected` sẽ báo lỗi).
  * `_suggest_with_gemini` chỉ gửi **tên cột** (không gửi dữ liệu nhạy cảm của nhà máy) và dùng `response_json_schema` + `jsonschema.validate` để khóa giá trị trả về trong tập enum `CANONICAL_COLUMNS + ["unmapped"]`.

---

### 2.11. `weather_api.py` & `weather_panel.py`

* **Vai trò & Trách nhiệm chính**:
  * `weather_api.py`: Client HTTP thuần stdlib (`urllib.request`) giao tiếp với Open-Meteo Forecast API và Open-Meteo Archive API (ERA5) để lấy thời tiết hiện tại/24h tới và chuỗi nhiệt độ/độ ẩm lịch sử.
  * `weather_panel.py`: Thành phần giao diện tích hợp trên Dashboard gồm 2 tab: *(1) Thời tiết lịch sử & Ngày độ (Kiểm toán)* (tùy chỉnh nền CDD/HDD, phân tích chế độ nhiệt `cooling_dominated`/`heating_dominated`/`dual_thermal`/`weather_independent` gợi ý mô hình EnB, đồng bộ Open-Meteo ERA5 cho các trạm preset Việt Nam hoặc tọa độ tùy chỉnh) và *(2) Thời tiết hiện tại & Dự báo 24h*.
* **Hàm / Class cốt lõi**:
  * Dataclasses bất biến (`frozen=True, slots=True`): `WeatherReading`, `WeatherSnapshot`, `DailyWeatherReading`, `HistoricalWeatherSnapshot`.
  * `fetch_hourly_weather(latitude, longitude, timeout=8.0)`: Lấy `past_hours=24` + `forecast_hours=24` với `timeformat=unixtime`.
  * `fetch_historical_weather(lat, lon, start_date, end_date, granularity)`: Tải Archive theo từng khối 366 ngày (`_HISTORICAL_CHUNK_DAYS`), cache với `@lru_cache(maxsize=32)`.
  * `fetch_historical_daily_weather(...)`: Tự động ghép Archive cho quá khứ xa và Forecast API cho 5 ngày gần nhất (`_ARCHIVE_LAG_DAYS = 5`).
  * `show_weather_panel(store, config)` & `_show_weather_snapshot` (`@st.fragment(run_every="1min")`): Làm mới dự báo khi sang giờ mới mà không chạy lại các phép tính năng lượng trên toàn trang.
* **Cơ chế tối ưu & Bảo vệ lỗi**:
  * Giới hạn dung lượng phản hồi HTTP tối đa `512 KiB` (`_MAX_RESPONSE_BYTES`), khoảng tải lịch sử tối đa 10 năm (`_MAX_HISTORICAL_DAYS = 3660`), từ chối tọa độ ngoài `[-90, 90]` / `[-180, 180]` và ngày tương lai.
  * Kiểm tra tính tăng dần nghiêm ngặt của mốc thời gian và tính hữu hạn của số đo (`isfinite`).
  * Cache 2 lớp Streamlit (`_cached_hourly_weather` TTL 2 giờ, `_cached_historical_weather` TTL 24 giờ) + cơ chế backoff lỗi `ERROR_RETRY_DELAY = 5 phút` giữ lại dữ liệu gần nhất khi Open-Meteo gián đoạn.

---

### 2.12. `report.py` & Thư mục `templates/`

* **Vai trò & Trách nhiệm chính**: Gom toàn bộ kết quả phân tích từ các `run_id` đã ghi vết, sinh đoạn diễn giải điều hành bằng AI có kiểm chứng số liệu và kết xuất hồ sơ kiểm toán ra **Markdown, JSON, Word (`.docx`) và PDF**.
* **Hàm / Class cốt lõi**:
  * `build_report_data(store)`: Thu thập/tái sử dụng các `run_id` từ `db.get_runs()` cho `data_quality`, `dataset_summary`, `seu_analysis`, `enpi`, `list_opportunities`, kèm `energy_baseline`, `energy_balance`, `tariff_power_quality` (nếu đã chạy trong phiên); đối chiếu quyết định phê duyệt mới nhất (`db.latest_decisions`).
  * `generate_interpretation(report_data, preferred_model)`: Tải chứng cứ từ DB ở chế độ `readonly=True`, yêu cầu LLM viết tóm tắt định tính tiếng Việt kèm trích dẫn `[run_id: N]`, kiểm chứng bằng `verify_results()` và thử sửa tối đa 2 lần (tổng `3` lượt thử); nếu offline hoặc thất bại thì fallback về `FIXED_INTERPRETATION`.
  * `render_markdown(...)`, `render_report_json(...)`, `render_docx(...)`, `render_pdf(...)`:
    * `templates/audit_report_template.docx`: Mẫu Word chứa các placeholder `docxtpl` (`{{ title }}`, `{{ logo }}`, `{%tr for item in seu_rows %}`, `{%tr for item in opportunities %}`, `{%p for section in details %}`...).
    * `templates/audit_report_template.html`: Mẫu HTML/CSS A4 phân trang (`@page`) dùng **Jinja2** (`autoescape=True`), nhúng trực tiếp biểu đồ Plotly đã chuyển thành SVG data URI (`figure.to_image(format="svg")` qua **Kaleido**) và render PDF bằng **WeasyPrint**.
* **Cơ chế tối ưu & Bảo vệ lỗi**:
  * `_report_tool_run()` tái sử dụng `run_id` cũ nếu tên tool và tham số khớp hoàn toàn, tránh chạy lại tính toán dư thừa.
  * `_document_text()` lọc bỏ ký tự điều khiển XML không hợp lệ trước khi đưa vào DOCX; `_markdown_text()` escape HTML và ký tự `|`, `\` cho bảng Markdown.
  * Thông báo lỗi rõ ràng khi thiếu Chromium/Chrome cho Kaleido hoặc thiếu thư viện Pango (`WEASYPRINT_DLL_DIRECTORIES`) trên Windows.

---

### 2.13. `db.py`

* **Vai trò & Trách nhiệm chính**: Lớp Repository lưu trữ bền vững (`RunRepository`) hỗ trợ song song **SQLite** (mặc định `runs.db`) và **PostgreSQL** (qua biến `DATABASE_URL`).
* **Hàm / Class cốt lõi**:
  * `RunRepository(url="", sqlite_path=None)`: Quản lý schema version (`SCHEMA_VERSION = 5`), mở kết nối theo từng transaction (`@contextmanager def connection(readonly=False)`), chuyển đổi placeholder `%s` <-> `?`.
  * Các bảng dữ liệu:
    1. `runs`: Lưu `run_id`, `ts`, `tool`, `args_json`, `result_json`, `scope_id`, `result_codec` (`json` hoặc `zlib`).
    2. `run_artifacts`: Lưu `payload` nhị phân nén `zlib` (liên kết `ON DELETE CASCADE` với `runs`).
    3. `decisions`: Lưu lịch sử quyết định (`opportunity_name`, `status`, `ts`, `scope_id`).
    4. `mapping_templates`: Lưu mẫu ánh xạ theo `(customer_name, columns_signature)` và `unit_factors_json`.
    5. `facility_memory`: Lưu bộ nhớ dài hạn của từng cơ sở theo khóa `(facility_id, key)`.
    6. `project_configs`: Lưu cấu hình riêng theo `project_id`.
    7. (Trên PostgreSQL có thêm `energy_schema_version`; `ui/state.py` quản lý thêm bảng `ui_sessions` trên `DB_PATH`).
  * Các hàm module-level tiện ích: `log_run`, `get_runs`, `get_run`, `save_decision`, `list_decisions`, `latest_decisions`, `save_facility_memory`, `get_facility_memory`, `create_project`, `save_project_config`, `get_project`, `list_projects`, `save_mapping_template`, `list_mapping_templates`, `delete_mapping_template`.
* **Cơ chế tối ưu & Bảo vệ lỗi**:
  * **SQLite WAL & Chống lock đồng thời**: Bật `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=NORMAL`, `PRAGMA foreign_keys=ON`, `PRAGMA busy_timeout=15000`, kèm vòng lặp retry khi chuyển chế độ WAL gặp `SQLITE_BUSY` từ nhiều tiến trình khởi động cùng lúc.
  * **PostgreSQL Concurrency**: Dùng `pg_advisory_xact_lock(1685241951, 1024)` trong giao dịch nâng cấp schema và `READ COMMITTED`.
  * **Nén Artifact & Manifest KPI**: Khi `raw` JSON của kết quả > `ARTIFACT_THRESHOLD` (**50 KiB**), `log_run()` nén payload bằng `zlib` đưa vào `run_artifacts` và lưu vào `runs.result_json` một manifest nhỏ kèm `_kpi_summary` (ngân sách tối đa `8192` bytes).
  * **Batching truy vấn**: `get_runs()` chia nhỏ danh sách ID theo từng lô `500` phần tử (tránh vượt giới hạn tham số SQLite), hỗ trợ chế độ `readonly=True` (`?mode=ro` URI) và đọc tương thích schema cũ (`< 2`).
  * `_json_safe()`: Chuẩn hóa `NaN`/`Inf` thành `None` (`allow_nan=False`), chuyển `DataFrame`/`Series`/`ndarray`/`Timestamp` sang JSON hợp lệ.

---

### 2.14. `project_config.py` & `config.yaml`

* **Vai trò & Trách nhiệm chính**: Quản lý thông số mặc định từ `config.yaml` và kiểm tra tính hợp lệ (validation) của mọi cấu hình theo từng dự án trước khi lưu vào `db.py`.
* **Hàm / Class cốt lõi**:
  * `config_number(value, key)`: Từ chối `bool`, `NaN`, `Inf` và giá trị không phải số.
  * `load_config(path)` & `validate_config(config)`: Kiểm tra `cdd_base_temp_c`, `hdd_base_temp_c`, `seu_threshold` trong `[0, 1]`, `tariff_vnd_per_kwh` (số đơn hoặc dict TOU không âm), `emission_factor_kg_per_kwh >= 0`, `financial_assumptions` (`discount_rate > -1`, `default_lifetime_years >= 1`), `power_factor_penalty` (`min_pf` trong `(0, 1]`), và từng cơ hội trong `opportunities` theo phương pháp (`assumed`, `tou_shift`, `idle_load`, `power_factor_penalty`).
  * `create_project(name, ...)`, `get_or_create_default_project()`, `load_project_config(project_id)`, `save_project_config(project_id, name, config)`.
* **Cơ chế tối ưu & Bảo vệ lỗi**:
  * Khi tạo dự án mới, sao chép độc lập từ `config.yaml` (`copy.deepcopy`) và lưu vào DB; khi chạy phân tích với `project_id`, `load_project_config()` đọc thẳng từ DB và **không rơi ngược về YAML** nếu thiếu dự án (ném `KeyError`).
  * `get_or_create_default_project()` xử lý tranh chấp tạo trùng `default-project` khi nhiều phiên khởi động đồng thời.

---

### 2.15. Thư mục `data/` (`make_sample.py`, `sample_a.csv`, `sample_b.csv`, `sample_c.csv`, `sample_d_hourly.csv`)

* **Vai trò & Trách nhiệm chính**: Sinh và cung cấp 4 bộ dữ liệu kiểm toán năng lượng tái lập được (`SEED = 42`) phục vụ demo, kiểm thử chấp nhận và đánh giá thuật toán.
* **Thành phần chi tiết**:
  * `make_sample.py`: Chứa `_facility_sample()`, `hourly_factory_sample()`, `generate_sample_frames()`, `generate_sample_files()` (ghi nguyên tử qua `NamedTemporaryFile`).
  * `sample_a.csv` (365 ngày + header = 366 dòng, 31 cột tiếng Việt): Dữ liệu nhà máy công nghiệp (`Nha_may`) theo ngày từ `2025-11-01` đến `2026-10-31`, có sản lượng, lò hơi dầu DO, chiller, tải bất thường cuối tuần (`2025-08-23`).
  * `sample_b.csv` (365 ngày + header = 366 dòng, 31 cột tiếng Việt): Dữ liệu tòa nhà thương mại (`Toa_nha`, diện tích 20.000 m², tỷ lệ lấp đầy `%`, không có lò hơi/khí nén).
  * `sample_c.csv` (365 ngày + header = 366 dòng, 31 cột): Bản sao của `sample_a.csv` được tiêm lỗi cố ý tại các dòng chỉ định: giá trị âm `-999.0` ở `Dien_chiller_kWh` (`SENSOR_ERROR_ROWS`) và 4 ngày thiếu liên tiếp ở `Dien_chieu_sang_kWh` (`MISSING_LIGHTING_ROWS`) để kiểm thử bộ lọc Hampel và giới hạn nội suy `max_interp_gap = 3`.
  * `sample_d_hourly.csv` (2.208 giờ + header = 2.209 dòng, 14 cột canonical): Dữ liệu theo giờ từ `2026-11-01` đến `2027-01-31` có khung giờ TOU (`tariff_period`, `tariff_peak_fraction`), sự kiện rò rỉ khí nén ban đêm, tụt `cos φ` giờ cao điểm và mức giảm 15% điện chiller từ `2027-01-01` để kiểm thử TOWT/ASHRAE 14/TOU/PQ.

---

### 2.16. Thư mục `tests/` & `scripts/`

* **Vai trò & Trách nhiệm chính**:
  * `tests/conftest.py`: Fixture `autouse` (`local_repository`) xóa `DATABASE_URL` và trỏ `db.DB_PATH` vào `tmp_path / "runs.db"` để cách ly hoàn toàn kho dữ liệu thật khi chạy test.
  * 24 file test (tổng **220 test cases**, trong đó 6 test đánh dấu `@pytest.mark.slow` bị bỏ qua mặc định qua `pytest.ini`: `addopts = -m "not slow"`):
    * **Kiểm thử luồng & UI**: `test_acceptance.py` (6), `test_app_data_flow.py` (13), `test_app_performance_cache.py` (1), `test_sample_data.py` (6).
    * **Kiểm thử API & Ingestion**: `test_api.py` (1), `test_ingestion.py` (3).
    * **Kiểm thử AI, Schema & Verification**: `test_agent_ask.py` (23), `test_schemas.py` (5), `test_verify_numbers.py` (11), `test_gemini_service.py` (7), `test_llm_provider.py` (2).
    * **Kiểm thử Lõi tính toán & Thời tiết**: `test_mapping.py` (17), `test_tools_clean_seu.py` (9), `test_tools_analysis.py` (28), `test_multi_energy_tariff.py` (7), `test_energy_baseline.py` (26), `test_baseline_integration.py` (7), `test_weather_api.py` (8), `test_weather_analysis.py` (4), `test_weather_panel.py` (5), `test_report.py` (9), `test_db_agent.py` (16).
    * **Kiểm thử tải lớn & đồng thời (`@pytest.mark.slow`)**: `test_concurrency.py` (1 test: 20 thread × 4 lượt ghi/đọc SQLite song song), `test_performance.py` (5 benchmark `pytest-benchmark` trên 500.000 dòng dữ liệu 1-phút kiểm tra trần thời gian 120s–180s và RAM 1.024–1.536 MiB).
  * `scripts/benchmark_app.py`: Đo thời gian từng pha của `AppTest` Streamlit, đếm số lần gọi hàm phân tích (xác minh cache rerun hoạt động) và đo bộ nhớ qua `tracemalloc`.
  * `scripts/verify_numbers.py`: Công cụ CLI đọc văn bản từ đối số/file/`stdin` và chạy `verify_results` ở chế độ read-only trên SQLite.

---

## Phần 3: Danh mục toàn bộ Công cụ của AI Agent (AI Tools Inventory)

Toàn bộ 12 công cụ được khai báo trong `TOOL_MODELS` (`schemas.py`) và điều phối tập trung tại `agent.run_tool()` (`agent.py`):

| # | Tên Tool | Pydantic Schema đầu vào (`schemas.py`) | Hàm xử lý thực tế gọi tới | Dữ liệu trả về | Cách lọc / nén token trước khi gửi cho LLM (`_model_result` & `agent.py`) |
|---|---|---|---|---|---|
| 1 | `dataset_summary` | `DatasetSummary` (không tham số; `extra="forbid"`) | `energy_tools.dataset_summary(analysis_df, kwh_cols, audit_df=audit_df)` -> `analytics.dashboard.dataset_summary` | Metadata tổng quan: `rows`, `columns`, `missing_values_by_column`, `date_start`, `date_end`, `valid_timestamp_rows`, `interval_quality`, `energy_rows_by_column`, `energy_coverage_by_column`, `energy_kwh_by_column`, `total_kwh`, `total_source`, `energy_reconciliation`, `reported_audit`, `production_tons`, `average_temp_c`. | Giữ nguyên cấu trúc JSON tóm tắt (không chứa chuỗi số đo từng dòng). |
| 2 | `audit_overview` | `AuditOverview` (không tham số) | Gộp 3 hàm: `dataset_summary(...)`, `energy_tools.clean(source_df, kwh_cols)`, và `energy_tools.seu_pareto(analysis_df, kwh_cols, threshold, project_id=...)` | Gộp: `total_kwh`, `total_source`, `energy_reconciliation`, `reported_audit`, `dataset_summary` (rút gọn), `data_quality`, và `seu_analysis` (`threshold`, `items`, `omitted_items`). | Tại `run_tool` chỉ lấy 7 khóa chính của `dataset_summary` và `pareto.head(12)` (cộng `omitted_items`); `_model_result` chỉ giữ `dataset_summary`, `data_quality`, `seu_analysis` (loại bỏ các khóa lặp ở tầng ngoài). |
| 3 | `dashboard_data` | `DashboardData(DateRange)` (`start_date: Day`, `end_date: Day`, `level: Literal["day","week","month"]`) | `energy_tools.dashboard_analysis(...)` -> `analytics.dashboard.dashboard_analysis` | `{"aggregated": DataFrame chuỗi thời gian theo day/week/month, "summary": dict KPI tổng hợp, chi phí, audit, thời tiết CDD/HDD, coverage}`. | `_model_result` **loại bỏ hoàn toàn `aggregated`** (bảng chuỗi thời gian có thể rất dài), chỉ gửi `{"summary": result["summary"]}` cho LLM. |
| 4 | `data_quality` | `DataQuality` (`max_interp_gap: int = 3`, `>= 0`) | `energy_tools.clean(source_df, kwh_cols, max_interp_gap=...)` -> `analytics.cleaning.clean` | `dict` theo từng cột điện `kwh_*`: `{"removed": int, "interpolated": int, "missing": int}`. (DataFrame sạch được cập nhật vào `store["clean_df"]` ở server). | Chỉ trả bảng thống kê đếm theo từng cột điện; DataFrame đã làm sạch nằm ở server không gửi cho LLM. |
| 5 | `seu_analysis` | `SeuAnalysis` (`threshold: float` trong `[0, 1]`) | `energy_tools.seu_pareto(analysis_df, kwh_cols, threshold, project_id=...)` -> `analytics.seu.seu_pareto` | DataFrame xếp hạng phụ tải gồm các cột `kwh`, `share`, `cum`, `is_seu` (được `db._json_safe` chuyển thành dict theo cột/item). | Số dòng bằng số công tơ nhánh (vài hạng mục), gửi trực tiếp dạng dict gọn sau `_json_safe`. |
| 6 | `enpi` | `Enpi` (`total_col: Meter`, `drivers: list[Literal["production_t","cdd"]]` 1–2 phần tử duy nhất) | `energy_tools.enpi_regression(enpi_df, total_col, drivers)` -> `analytics.enpi.enpi_regression` | `coefficients`, `r2`, `kwh_per_ton`, `monthly_kwh_per_ton`, `regression_rows`, `intensity_rows`, `regression_note`. | Không chứa chuỗi dòng chi tiết; gửi trực tiếp bản đã qua `_json_safe`. |
| 7 | `energy_baseline` | `EnergyBaseline` (`baseline_start`, `baseline_end`, `reporting_start`, `reporting_end`, `energy_col: Meter`, `drivers: list[BaselineDriver]`, `model_type`, `granularity`, `non_routine_adjustments`) | `energy_baseline.normalized_baseline(source_df, kwh_cols, ...)` (trên dữ liệu đo gốc `measured_df`) | Toàn bộ kết quả M&V: `baseline`, `reporting`, `model`, `coefficients`, `ashrae14_check`, `uncertainty`, `statistically_significant_savings`, `nra_total_kwh`, `non_routine_adjustments`, `cusum_series`, `summary`, `monthly`, `warnings`, `assumptions`. | `_model_result` **loại bỏ** `cusum_series` (có thể tới hàng nghìn điểm giờ), `monthly`, `non_routine_adjustments` chi tiết, `invalid_timestamp_rows`; chỉ giữ lại 13 trường KPI & kiểm định cốt lõi. |
| 8 | `energy_balance` | `EnergyBalance` (`fuel_type: Fuel \| MISSING`) | `energy_tools.energy_balance_analysis(audit_df, config, fuel_type=..., project_id=...)` -> `analytics.energy_balance.energy_balance_analysis` | `total_input_gj`, `total_input_toe`, `electricity`, `fuels`, `outputs`, `boiler_efficiency_pct`, `chiller_kw_per_rt`, `chiller_cop`, `chiller_rating`, `seu_breakdown`, `sankey_nodes`, `sankey_links`, `warnings`, `sections`... | `_model_result` **loại bỏ `sankey_nodes` và `sankey_links`** (dữ liệu vẽ đồ thị Sankey), chỉ giữ các chỉ số cân bằng và `seu_breakdown`. |
| 9 | `tariff_power_quality` | `TariffPowerQuality` (không tham số) | `energy_tools.tariff_and_power_quality_analysis(audit_df, config, project_id=...)` -> `analytics.tariff_pq.tariff_and_power_quality_analysis` | `tou` (tổng hợp 3 khung giờ), `tou_profile` (chuỗi theo tháng), `peak_share_pct`, `shift_savings_vnd`, `estimated_cost_vnd`, `peak_demand_kw`, `load_factor`, `mean_power_factor`, `reactive_penalty_vnd`, `compensation_kvar`, `pf_alerts` (từng ngày vi phạm), `warnings`, `sections`. | `_model_result` **loại bỏ `tou_profile` và `pf_alerts`** (danh sách chi tiết theo tháng/ngày), chỉ giữ `tou` tóm tắt 3 khung giờ và các KPI chất lượng điện. |
| 10 | `compare_periods` | `ComparePeriods` (`month_a: Month`, `month_b: Month`) | `energy_tools.compare_periods(analysis_df, month_a, month_b, kwh_cols)` -> `analytics.dashboard.compare_periods` | `rows_month_a/b`, `coverage`, `interval_quality`, `total_kwh_difference`, `kwh_differences`, `mean_daily_kwh_differences`, `temperature_difference_c`, `production_difference_t`, `main_driver`, `comparison_note`. | Payload kết quả vốn đã là tổng hợp theo 2 tháng nên giữ nguyên qua `_json_safe`. |
| 11 | `list_opportunities` | `ListOpportunities` (không tham số) | `energy_tools.list_opportunities(analysis_df, opportunities, tariff, emission_factor, project_id=..., config=...)` -> `analytics.opportunities.list_opportunities` | Danh sách `dict` các cơ hội với `name`, `method`, `estimation_method`, `base_kwh_annual`, `saved_kwh`, `saved_vnd`, `co2_tonnes`, `roi_pct`, `payback_months`, `assumption`... | Số lượng cơ hội cấu hình trong dự án nhỏ, gửi trực tiếp danh sách kết quả qua `_json_safe`. |
| 12 | `math_eval` | `MathEval` (`expression: str`, regex `^[0-9.()+*/ \-]+$`, `1..256` ký tự) | `energy_tools.math_eval(args["expression"])` -> `analytics.utils.math_eval` | `{"value": int \| float}` (được ghi vết thành `run_id` riêng trong bảng `runs`). | Trả về đúng 1 trường `{"value": ...}` kèm `run_id` để LLM trích dẫn cạnh số liệu phái sinh. |

---

## Phần 4: Bảng tổng hợp Công nghệ, Thư viện & Thuật toán sử dụng

> **Ghi chú đối chiếu mã nguồn**: Dự án **không** sử dụng Polars hay LiteLLM trong mã nguồn hiện tại; thay vào đó hệ thống sử dụng **DuckDB + Pandas + PyArrow** xử lý theo lô để tối ưu RAM, và tự xây dựng lớp adapter **`llm_provider.py`** gọi trực tiếp các SDK/REST API của 5 nhà cung cấp LLM.

| Nhóm | Công nghệ / Thư viện / Thuật toán | Phiên bản / Chuẩn áp dụng | File sử dụng | Mục đích giải quyết bài toán trong dự án |
|---|---|---|---|---|
| **Web/UI & API** | **Streamlit** (`st.fragment`, `st.data_editor`, `st.write_stream`, `st.query_params`) | `streamlit==1.67.0` | `app.py`, `weather_panel.py`, `ui/*.py`, `ui/pages/*.py` | Xây dựng giao diện web đa trang (Nạp dữ liệu, Dashboard, SEU & EnPI, Cơ hội, Báo cáo, Hỏi đáp), hỗ trợ fragment cập nhật cục bộ và streaming câu trả lời. |
| **Web/UI & API** | **FastAPI** + **Uvicorn** + **Starlette** + **python-multipart** | `fastapi==0.165.1`, `uvicorn==0.54.0`, `starlette==1.10.0`, `python-multipart==0.0.34` | `api/main.py`, `api/runtime.py`, `ui/backend.py` | Cung cấp REST API độc lập (`/data/*`, `/tools/*`, `/ask`, `/reports/*`, `/ingestion/webhook`), quản lý `lifespan` MQTT và upload file multipart. |
| **Web/UI & API** | **Paho-MQTT** | `paho-mqtt==2.2.0` (`CallbackAPIVersion.VERSION2`) | `ingestion/mqtt.py` | Thu nhận dữ liệu telemetry thời gian thực từ MQTT broker theo topic và đẩy vào `IngestionService`. |
| **Xử lý dữ liệu lớn** | **DuckDB** (Out-of-core batch SQL) | `duckdb==2.0.1` | `analytics/utils.py`, `analytics/dashboard.py`, `analytics/seu.py`, `analytics/tariff_pq.py` | Quét, lọc và tổng hợp hàng trăm nghìn bản ghi theo lô `32.768` dòng với giới hạn RAM `192MB` và ghi tràn đĩa tạm (`temp_directory`). |
| **Xử lý dữ liệu lớn** | **Pandas** + **NumPy** + **OpenPyXL** | `pandas==3.1.1`, `numpy==2.5.5`, `openpyxl==3.1.5` | Hầu hết các module `analytics/`, `mapping.py`, `energy_baseline.py`, `ui/state.py` | Đọc CSV/XLSX, biến đổi bảng, vector hóa tính toán số học, đại số tuyến tính (`np.linalg.lstsq`, `np.linalg.pinv`) và cửa sổ trượt (`sliding_window_view`). |
| **Xử lý dữ liệu lớn** | **PyArrow** (Apache Parquet) | `pyarrow==26.0.1` | `ingestion/service.py` | Lưu trữ dữ liệu telemetry đã chuẩn hóa theo định dạng cột nén Parquet phân vùng theo `scope_id` và `date=YYYY-MM-DD`. |
| **Mô hình Toán học & Chuẩn M&V** | **ASHRAE Guideline 14 (OLS, 3PC, 3PH, 4P, 5P)** | ASHRAE Guideline 14-2023 (Phụ lục B: `CV(RMSE)`, `NMBE`, `FSU`, `n_effective`, `rho`) | `energy_baseline.py`, `config.yaml`, `weather_panel.py` | Xây dựng đường cơ sở năng lượng chuẩn hóa ở độ phân giải `hourly`/`daily`/`shift`/`monthly`, kiểm định `CV(RMSE)`/`NMBE` và ước lượng độ bất định tiết kiệm `FSU` 90%/95%. |
| **Mô hình Toán học & Chuẩn M&V** | **TOWT (Time-of-Week and Temperature)** | Quy tắc LBNL (`168` giờ tuần, điểm gãy `40/55/65/75/90 °F`, ngưỡng occupied `>65%`) | `energy_baseline.py` | Mô hình hóa đường cơ sở theo giờ kết hợp lịch vận hành theo giờ trong tuần và đường nhiệt tuyến tính từng đoạn. |
| **Mô hình Toán học & Chuẩn M&V** | **SciPy** (`scipy.stats.t`, `scipy.optimize.brentq`) | `scipy==1.18.1` | `energy_baseline.py`, `analytics/opportunities.py` | Tính phân vị và `p-value` hai phía của phân phối Student-t cho hồi quy & FSU; giải phương trình đa thức tìm `IRR` bằng phương pháp Brent. |
| **Mô hình Toán học & Chuẩn M&V** | **Hampel Filter** (Median & MAD) | Cửa sổ `31` điểm (`radius=15`), ngưỡng `3 × 1.4826 × MAD` | `analytics/cleaning.py` | Phát hiện và loại bỏ giá trị ngoại lai theo từng chế độ vận hành (chạy/dừng/khởi động) kết hợp kiểm tra chéo hiệu suất Chiller. |
| **Mô hình Toán học & Chuẩn M&V** | **CUSUM**, **Pareto (SEU)**, **CDD/HDD**, **EnPI OLS**, **TOU & Bù cos φ**, **IPCC 2006 & Grid EF VN** | ISO 50001 / IPCC 2006 Vol. 2 / Công văn `1726/BĐKH-PTCBT` (EF lưới VN 2023 = `0.6592 kgCO₂/kWh`) / NIST SP 811 (`3.51685284 kW/RT`) | `energy_baseline.py`, `analytics/*.py`, `config.yaml` | Theo dõi chênh lệch tích lũy, xếp hạng phụ tải trọng yếu, phân bổ TOU/tụ bù kVAr, cân bằng GJ/TOE và kiểm kê phát thải Scope 1 & Scope 2. |
| **AI/LLM & Validation** | **Google GenAI SDK** (`google-genai`) & **Adapter đa provider (`llm_provider.py`)** | `google-genai==3.4.0`, `requests==2.34.2` | `gemini_service.py`, `llm_provider.py`, `agent.py`, `mapping.py`, `report.py` | Kết nối Gemini (kèm fallback model + streaming) và gọi REST API trực tiếp tới OpenAI, Anthropic, Ollama, vLLM qua giao diện thống nhất. |
| **AI/LLM & Validation** | **Pydantic v2** + **jsonschema** | `pydantic==2.14.3` (`pydantic_core==2.50.4`), `jsonschema==4.26.0` | `schemas.py`, `agent.py`, `api/main.py`, `mapping.py` | Ép kiểu `strict=True`, `extra="forbid"`, validator ngày lịch/miền giá trị cho 12 AI tool và REST API; khóa schema JSON đầu ra khi gợi ý mapping. |
| **AI/LLM & Validation** | **Post-hoc Numeric Verification & Safe AST `math_eval`** | Decimal `ROUND_HALF_UP`, Python `ast` | `verification.py`, `analytics/utils.py`, `scripts/verify_numbers.py` | Đối chiếu từng con số/đơn vị/trích dẫn `[run_id: N]` trong câu trả lời AI với kết quả lưu trong SQLite; tính toán biểu thức an toàn không dùng `eval()`. |
| **Xuất báo cáo** | **Plotly** + **Kaleido** | `plotly==7.1.0`, `kaleido==1.5.2` | `ui/pages/*.py`, `weather_panel.py`, `report.py` | Vẽ biểu đồ tương tác (Stacked bar, Pareto, Sankey, CUSUM, Scatter) trên UI và xuất ảnh SVG vector chất lượng cao nhúng vào PDF. |
| **Xuất báo cáo** | **docxtpl** + **python-docx** | `docxtpl==0.20.2`, `python-docx==1.2.0` | `report.py`, `templates/audit_report_template.docx` | Kết xuất báo cáo Word (`.docx`) từ template Jinja có chèn logo và bảng lặp động. |
| **Xuất báo cáo** | **Jinja2** + **WeasyPrint** | `Jinja2==3.1.6`, `weasyprint==70.0` | `report.py`, `templates/audit_report_template.html` | Render HTML/CSS khổ A4 (với `autoescape`) và chuyển đổi thành file PDF hoàn chỉnh. |
| **Dữ liệu ngoài** | **Open-Meteo REST API** (Forecast & ERA5 Archive) | HTTP GET JSON (`urllib.request`, `zoneinfo`) | `weather_api.py`, `weather_panel.py`, `ui/pages/data.py` | Tải nhiệt độ/độ ẩm dự báo 24h và tái phân tích lịch sử theo ngày/giờ để tính CDD/HDD và lập đường cơ sở khi tệp thiếu dữ liệu thời tiết. |
| **Lưu trữ & Testing** | **SQLite (WAL)** + **zlib** | Python stdlib `sqlite3`, `zlib` (`SCHEMA_VERSION = 5`) | `db.py`, `ui/state.py` | Lưu vết `runs`, nén `run_artifacts > 50 KiB`, lưu `decisions`, `mapping_templates`, `facility_memory`, `project_configs`, và khôi phục phiên `ui_sessions`. |
| **Lưu trữ & Testing** | **PostgreSQL / TimescaleDB** (`psycopg`) | `psycopg==3.3.9`, `psycopg-binary==3.3.9` | `db.py`, `ingestion/service.py` | Tùy chọn kho lưu trữ dùng chung multi-worker cho `RunRepository` (`DATABASE_URL`) và lưu telemetry dạng `TIMESTAMPTZ` + `JSONB`. |
| **Lưu trữ & Testing** | **PyYAML** | `PyYAML==6.0.3` | `project_config.py`, `config.yaml` | Đọc bộ thông số mặc định khi khởi tạo dự án kiểm toán mới. |
| **Lưu trữ & Testing** | **Pytest**, **pytest-benchmark**, **Mypy**, **Ruff**, **Pylint** | `pytest==9.2.0`, `pytest-benchmark==5.3.1`, `mypy==2.4.1`, `ruff==0.17.6`, `pylint==4.1.4` | `pytest.ini`, `tests/*.py`, `requirements-dev.txt` | Kiểm thử đơn vị, chấp nhận, tích hợp API/Ingestion, kiểm tra đồng thời SQLite WAL, benchmark 500.000 dòng và kiểm tra kiểu/lint tĩnh. |

---

## Phần 5: Hướng dẫn vận hành & Khởi chạy nhanh

### 5.1. Danh sách biến môi trường (`.env`)

Tạo file `.env` ở thư mục gốc (tham khảo từ `.env.example` và các biến được đọc trực tiếp trong code):

| Nhóm | Biến môi trường | Giá trị mặc định / Ví dụ | Mô tả |
|---|---|---|---|
| **LLM Chung** | `LLM_PROVIDER` | `gemini` | Chọn provider: `gemini`, `openai`, `anthropic`, `ollama`, `vllm` (alias: `claude`, `local`, `openai-compatible`). |
| **LLM Chung** | `LLM_MODEL` | `gemini-2.5-flash` | Tên model ưu tiên (nếu bỏ trống sẽ dùng mặc định theo `LLM_PROVIDER`: `gpt-4o-mini`, `claude-sonnet-5`, `llama3.1`, `meta-llama/Llama-3.1-8B-Instruct`). |
| **Gemini** | `GEMINI_API_KEY` *(hoặc `GOOGLE_API_KEY`)* | *(rỗng — chạy offline)* | API key cho Google Gemini (`gemini_service.py` tự nạp từ `.env`). |
| **Gemini** | `GEMINI_MODEL` | `gemini-2.5-flash` | Biến cũ giữ tương thích khi không đặt `LLM_MODEL`. |
| **Gemini** | `GEMINI_FALLBACK_MODELS` | `gemini-2.5-flash-lite,gemini-2.5-pro` | Danh sách model dự phòng khi gặp lỗi 404/500/503/504. |
| **OpenAI / Anthropic** | `OPENAI_API_KEY`, `OPENAI_BASE_URL` | `https://api.openai.com/v1` | Khóa và endpoint cho OpenAI. |
| **OpenAI / Anthropic** | `ANTHROPIC_API_KEY`, `ANTHROPIC_BASE_URL` | `https://api.anthropic.com/v1/messages` | Khóa và endpoint cho Anthropic Claude. |
| **Local LLM** | `OLLAMA_BASE_URL`, `VLLM_BASE_URL`, `LLM_BASE_URL`, `LLM_API_KEY` | `http://localhost:11434/v1` (Ollama) / `http://localhost:8000/v1` (vLLM) | URL chuẩn OpenAI-compatible và API key tùy chọn (`ollama` mặc định). |
| **Chế độ UI-API** | `VE_BACKEND_MODE` | `direct` | `direct` (chạy nội bộ cùng tiến trình) hoặc `api` (gọi qua FastAPI). |
| **Chế độ UI-API** | `VE_API_BASE_URL` | `http://127.0.0.1:8000` | Địa chỉ FastAPI server khi `VE_BACKEND_MODE=api`. |
| **Lưu trữ** | `DATABASE_URL` | *(rỗng — dùng SQLite `runs.db`)* | Chuỗi kết nối `sqlite:///...` hoặc `postgresql://...` cho `db.RunRepository`. |
| **MQTT Ingestion** | `MQTT_ENABLED` | `false` | Đặt `true` (`1`, `yes`) để tự khởi chạy `MQTTSubscriber` cùng FastAPI. |
| **MQTT Ingestion** | `MQTT_BROKER_HOST`, `MQTT_BROKER_PORT` | `localhost`, `1883` | Địa chỉ và cổng của MQTT broker. |
| **MQTT Ingestion** | `MQTT_TOPIC` | `energy/+/readings` | Topic lắng nghe dữ liệu telemetry. |
| **MQTT Ingestion** | `INGESTION_SCOPE_ID` | `mqtt-default` | `scope_id` phân vùng cho dữ liệu từ MQTT. |
| **MQTT Ingestion** | `INGESTION_MAPPING_JSON` | `{"timestamp":"timestamp","energy_kwh":"kwh_total"}` | JSON ánh xạ cột áp dụng cho bản ghi MQTT. |
| **MQTT Ingestion** | `INGESTION_OUTPUT_DIR` | `data/ingested` | Khai báo trong `.env.example` (lưu ý: `ParquetPartitionSink` hiện mặc định thư mục `data/ingested`). |
| **Xuất PDF (Windows)** | `WEASYPRINT_DLL_DIRECTORIES` | *(đường dẫn `ucrt64\bin` của MSYS2)* | Đường dẫn thư viện Pango/GTK trên Windows để `WeasyPrint` kết xuất PDF. |

---

### 5.2. Các lệnh khởi chạy và kiểm thử (Windows PowerShell)

#### 1. Cài đặt môi trường & Chạy giao diện Streamlit
```powershell
# Tự động tạo .venv (yêu cầu Python 3.12+), cài requirements.txt và chạy Streamlit tại 127.0.0.1:8501
.\run.ps1

# Chỉ chuẩn bị môi trường .venv không mở server
.\run.ps1 -SetupOnly

# Hoặc chạy thủ công trực tiếp bằng .venv
.\.venv\Scripts\python.exe -m streamlit run app.py --server.address 127.0.0.1 --browser.gatherUsageStats false
```

#### 2. Chạy FastAPI Server (và chế độ UI gọi qua API)
```powershell
# Khởi động REST API tại http://127.0.0.1:8000
.\.venv\Scripts\python.exe -m uvicorn api.main:app --host 127.0.0.1 --port 8000

# (Tùy chọn) Mở thêm Streamlit ở chế độ proxy qua API trong terminal khác:
$env:VE_BACKEND_MODE = "api"
$env:VE_API_BASE_URL = "http://127.0.0.1:8000"
.\.venv\Scripts\python.exe -m streamlit run app.py --server.address 127.0.0.1 --browser.gatherUsageStats false
```

#### 3. Chạy Ingestion Worker (MQTT Subscriber & Webhook)
* **Qua vòng đời FastAPI (MQTT chạy nền)**:
```powershell
$env:MQTT_ENABLED = "true"
$env:MQTT_BROKER_HOST = "localhost"
$env:MQTT_BROKER_PORT = "1883"
$env:MQTT_TOPIC = "energy/+/readings"
$env:INGESTION_SCOPE_ID = "plant-a"
$env:INGESTION_MAPPING_JSON = '{"timestamp":"timestamp","energy_kwh":"kwh_total"}'
.\.venv\Scripts\python.exe -m uvicorn api.main:app --host 127.0.0.1 --port 8000
```
* **Hoặc gửi dữ liệu qua Webhook HTTP**:
  Gửi `POST http://127.0.0.1:8000/ingestion/webhook` với JSON `{ "scope_id": "...", "records": [...], "mapping": {...}, "unit_factors": {...} }`.

#### 4. Chạy bộ kiểm thử (Tests), Benchmark & Tiện ích
> Lưu ý: `pytest.ini` cấu hình sẵn `addopts = -m "not slow"` để các lần chạy thường nhanh và không phụ thuộc vào dữ liệu lớn.

```powershell
# Chạy toàn bộ test thường (214 tests nhanh, bỏ qua nhóm slow)
.\.venv\Scripts\python.exe -m pytest

# Chạy nhóm test hiệu năng trên 500.000 dòng dữ liệu (cần requirements-dev.txt có pytest-benchmark)
.\.venv\Scripts\python.exe -m pytest -m slow tests/test_performance.py

# Chạy kiểm thử ghi/đọc đồng thời đa luồng SQLite WAL (20 workers)
.\.venv\Scripts\python.exe -m pytest -m slow tests/test_concurrency.py

# Chạy toàn bộ các test chậm (performance + concurrency)
.\.venv\Scripts\python.exe -m pytest -m slow

# Chạy benchmark luồng giao diện Streamlit (AppTest + tracemalloc)
.\.venv\Scripts\python.exe scripts\benchmark_app.py

# Chạy CLI kiểm chứng số liệu từ một file câu trả lời với runs.db
.\.venv\Scripts\python.exe scripts\verify_numbers.py --file answer.txt --db runs.db

# Tái tạo 4 bộ CSV dữ liệu mẫu trong thư mục data/
.\.venv\Scripts\python.exe data\make_sample.py
```
