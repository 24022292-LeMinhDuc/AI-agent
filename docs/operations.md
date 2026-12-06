# Hướng dẫn vận hành

## Cài đặt và khởi chạy

Cần Python 3.12 trở lên và PowerShell. `run.ps1` tạo môi trường `.venv` nếu cần, cài các phiên bản trong `requirements.txt` và chạy Streamlit.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\run.ps1
```

Chỉ chuẩn bị môi trường mà chưa mở ứng dụng:

```powershell
.\run.ps1 -SetupOnly
```

Có thể chạy thủ công sau khi đã cài thư viện:

```powershell
.\.venv\Scripts\python.exe -m streamlit run app.py --server.address 127.0.0.1 --browser.gatherUsageStats false
```

## Cấu hình

Tạo `.env` từ [.env.example](../.env.example). Không lưu API key thật vào Git. Các biến thường dùng:

| Biến | Mục đích |
|---|---|
| `GEMINI_API_KEY` | Bật hỏi đáp và mapping bằng Gemini; để trống vẫn dùng được các phép phân tích tất định. |
| `LLM_PROVIDER`, `LLM_MODEL` | Chọn adapter và model LLM. |
| `DATABASE_URL` | Chọn SQLite hoặc PostgreSQL; mặc định dùng `runs.db` cạnh mã nguồn. |
| `VE_BACKEND_MODE`, `VE_API_BASE_URL` | Chọn giao diện gọi dịch vụ trực tiếp hay qua FastAPI. |
| `PDF_EXPORT_BACKEND` | Chọn `auto`, `weasyprint` hoặc `playwright`; `auto` còn thử Chrome/Edge headless khi hai backend trước không dùng được. |
| `MQTT_ENABLED` và `INGESTION_*` | Cấu hình ingestion MQTT tùy chọn khi chạy API. |

Danh sách biến và giá trị mẫu đầy đủ nằm trong `.env.example`; chi tiết thành phần ở [architecture.md](architecture.md).

### Kho lịch sử

Mặc định ứng dụng lưu các lần chạy công cụ và quyết định ECM trong SQLite `runs.db`. Dùng URL như `DATABASE_URL=sqlite:///data/history.db` để chọn tệp SQLite khác. PostgreSQL dùng URL `postgresql://USER:PASSWORD@HOST:5432/DATABASE`; tài khoản cần quyền tạo schema ở lần khởi chạy đầu.

Không dùng cơ sở dữ liệu thật để chạy kiểm thử. `tests/conftest.py` cô lập kho cục bộ; để chạy ca PostgreSQL thật, đặt `TEST_POSTGRES_URL` trỏ tới database dành riêng cho kiểm thử.

## Demo với dữ liệu mẫu

1. Trong **Dữ liệu**, chọn bộ mẫu phù hợp rồi tải mẫu vào phiên.
2. Kiểm tra cột được ánh xạ và bấm **Xác nhận mapping**.
3. Xem Dashboard, Pareto SEU, EnPI và các giả định ECM.
4. Trong **SEU & EnPI**, có thể chạy đường cơ sở trước khi tạo báo cáo M&V.
5. Ghi quyết định tại **Cơ hội**, rồi xuất DOCX, HTML/PDF, Markdown hoặc JSON ở trang **Báo cáo**.

Các bộ mẫu và lệnh tạo lại nằm trong [`data/`](../data/). Mẫu chỉ phục vụ demo; không dùng giả định mẫu làm kết luận cho cơ sở thật.

## Xuất báo cáo

Biểu đồ tĩnh dùng Kaleido. PDF ưu tiên WeasyPrint, tiếp đến Playwright; chế độ `auto` có thể dùng Chrome/Edge headless đã cài trên máy. Trên Windows, WeasyPrint cần Pango/GTK. Nếu backend PDF không sẵn sàng, xuất DOCX/HTML/Markdown/JSON vẫn có thể dùng.

Mẫu DOCX và HTML có thể chỉnh sửa nằm trong [`templates/`](../templates/). Báo cáo tạo từ dữ liệu mẫu đã được xuất thử tại [`reports/sample_a/`](../reports/sample_a/).

## Kiểm chứng và kiểm thử

Kiểm tra câu trả lời có trích dẫn với kho mặc định:

```powershell
.\.venv\Scripts\python.exe scripts\verify_numbers.py "Tiết kiệm 1,000 kWh [run_id: 12]"
.\.venv\Scripts\python.exe scripts\verify_numbers.py --file answer.txt
```

Chạy kiểm thử thường:

```powershell
.\.venv\Scripts\python.exe -m pytest
```

Chạy riêng các ca được đánh dấu chậm:

```powershell
.\.venv\Scripts\python.exe -m pytest -m slow
```

Các ca hiệu năng cần `pytest-benchmark` từ `requirements-dev.txt`. Xem cách các run và số liệu được đối chiếu trong [energy-audit-and-verification.md](energy-audit-and-verification.md).
