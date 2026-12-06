# Kiến trúc hệ thống

## Nguyên tắc

Virtual Energy Engineer tách giao diện, điều phối yêu cầu, phép tính năng lượng và lưu bằng chứng. LLM có thể đề xuất ánh xạ hoặc diễn giải kết quả; các phép tính năng lượng và tài chính chạy trong mã tất định. Mỗi lần chạy công cụ được ghi vào kho lịch sử trước khi kết quả được dùng làm nguồn cho câu trả lời hoặc báo cáo.

## Luồng chính

```mermaid
flowchart TD
    U[Streamlit UI] --> B[ui/backend.py]
    B -->|direct mặc định| A[agent.py]
    B -->|VE_BACKEND_MODE=api| API[FastAPI]
    API --> A
    U --> M[mapping.py]
    API --> M
    A --> S[schemas.py: JSON Schema và Pydantic]
    A --> T[tools.py]
    T --> N[analytics/*]
    T --> E[energy_baseline.py]
    A --> DB[(db.py: runs và decisions)]
    N --> DB
    E --> DB
    A --> V[verification.py]
    R[report.py và templates/] --> DB
    R --> V
    API --> I[ingestion/]
    I --> P[(Parquet hoặc TimescaleDB)]
```

### Tải dữ liệu và phân tích

1. Giao diện hoặc `POST /data/upload` nhận CSV/XLSX. `mapping.py` đề xuất ánh xạ sang tên cột chuẩn; người dùng xác nhận trước khi chạy phân tích.
2. Dữ liệu gốc và dữ liệu đã xử lý được giữ trong phạm vi phiên. `analytics/` cung cấp các phép làm sạch, tổng hợp Dashboard, SEU, EnPI, cân bằng năng lượng, biểu giá và cơ hội ECM. `energy_baseline.py` tính đường cơ sở và kết quả M&V.
3. `agent.py` kiểm tra tham số theo `schemas.py`, gọi lớp công cụ và ghi kết quả vào `runs`. Kết quả được tham chiếu bằng `run_id`.
4. `verification.py` đọc kết quả run để đối chiếu câu trả lời có trích dẫn. `report.py` tổng hợp các run đã chọn, quyết định ECM và metadata nguồn để kết xuất báo cáo.

## Thành phần

| Thành phần | Vai trò |
|---|---|
| `app.py`, `ui/` | Giao diện Streamlit, trạng thái phiên và điều hướng giữa các trang. |
| `ui/backend.py` | Chọn gọi dịch vụ trong tiến trình hoặc qua HTTP API. |
| `api/` | FastAPI cho upload, validation, tools, hỏi đáp, báo cáo và ingestion webhook. |
| `agent.py`, `schemas.py`, `llm_provider.py` | Điều phối function calling, xác thực tham số và kết nối nhà cung cấp LLM. |
| `tools.py`, `analytics/`, `energy_baseline.py` | Lớp công cụ tương thích và lõi tính toán tất định. |
| `db.py` | SQLite mặc định hoặc PostgreSQL qua `DATABASE_URL`; lưu run, quyết định và cấu hình dự án. |
| `verification.py` | So khớp số liệu trong văn bản với kết quả run được trích dẫn. |
| `report.py`, `templates/` | Tạo context từ nguồn đã lưu và kết xuất Markdown, JSON, DOCX, HTML/PDF. |
| `ingestion/` | Tiếp nhận webhook/MQTT tùy chọn và ghi dữ liệu phân vùng. |

## Chế độ API và triển khai

Streamlit chạy trực tiếp trong tiến trình theo mặc định. Để chuyển phần hỏi đáp và gọi công cụ qua FastAPI, đặt `VE_BACKEND_MODE=api` và `VE_API_BASE_URL`. Xem lệnh khởi chạy tại [operations.md](operations.md).

`api/runtime.py` hiện giữ dữ liệu upload trong bộ nhớ theo `scope_id`. Khi API xử lý upload, chỉ chạy một worker; cần thay registry bằng kho dùng chung trước khi mở rộng nhiều worker. Kho lịch sử công cụ vẫn do `db.py` quản lý.

Các route chính gồm `POST /data/upload`, `POST /data/validate`, `GET /tools`, `POST /tools/{name}`, `POST /ask`, `POST /reports/{markdown,json,docx,pdf}` và `POST /ingestion/webhook`. Định nghĩa route hiện hành nằm trong [api/main.py](../api/main.py).

## Nguyên tắc cập nhật tài liệu

- Mô tả kiến trúc và ranh giới dịch vụ cập nhật tại file này.
- Hướng dẫn thao tác và biến môi trường cập nhật tại [operations.md](operations.md).
- Hợp đồng số liệu, M&V và kiểm chứng cập nhật tại [energy-audit-and-verification.md](energy-audit-and-verification.md).
- Báo cáo trong `docs/archive/` là tư liệu lịch sử, không phải nguồn chuẩn khi nội dung khác mã nguồn.
