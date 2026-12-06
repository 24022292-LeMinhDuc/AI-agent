# Virtual Energy Engineer

Ứng dụng phân tích dữ liệu năng lượng lịch sử: nhập và ánh xạ dữ liệu, kiểm tra chất lượng, xem Dashboard/SEU/EnPI, đánh giá cơ hội tiết kiệm, hỏi đáp có kiểm chứng và xuất báo cáo.

> Bộ dữ liệu và giả định trong `config.yaml` dành cho chạy thử. Khi đánh giá cơ sở thực tế, hãy dùng số đo và giả định đã được xác minh.

## Chạy nhanh

Cần Python 3.12 trở lên và PowerShell. Lệnh sau tạo môi trường `.venv` khi cần, cài thư viện và chạy Streamlit tại `http://127.0.0.1:8501`:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\run.ps1
```

Gemini cần API key. Tạo `.env` từ mẫu rồi đặt `GEMINI_API_KEY`; ứng dụng vẫn chạy phân tích và xuất báo cáo offline khi không có key.

```powershell
Copy-Item .env.example .env
notepad .env
```

## Demo

1. Mở **Dữ liệu**, chọn **Dùng dữ liệu mẫu** và xác nhận ánh xạ cột.
2. Xem điện năng và chỉ số tại **Dashboard**, **SEU & EnPI**.
3. Xem giả định, kiểm định và ghi quyết định tại **Cơ hội**.
4. Chạy đường cơ sở nếu cần, rồi xuất DOCX, HTML/PDF, Markdown hoặc JSON tại **Báo cáo**.

## Tài liệu

- [Hướng dẫn vận hành](docs/operations.md): cài đặt, cấu hình, demo, xuất báo cáo và kiểm thử.
- [Kiến trúc](docs/architecture.md): thành phần, luồng dữ liệu và ranh giới API.
- [Kiểm toán năng lượng và kiểm chứng số liệu](docs/energy-audit-and-verification.md): M&V, ECM, nguồn `run_id` và chống số liệu không có bằng chứng.
- [Báo cáo phân tích hệ thống cũ](docs/archive/system-analysis-legacy.md): bản lưu tham khảo; thông tin chi tiết có thể không còn phản ánh mã hiện tại.

Quy tắc làm việc của agent nằm trong [CLAUDE.md](CLAUDE.md). Thay đổi theo phiên bản được ghi trong [CHANGELOG.md](CHANGELOG.md).
