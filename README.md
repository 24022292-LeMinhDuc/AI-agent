# Virtual Energy Engineer

Ứng dụng chạy trên máy để phân tích dữ liệu điện lịch sử. Nhập số đo, kiểm tra chất lượng, theo dõi tiêu thụ, đánh giá hiệu suất và chênh lệch so với đường cơ sở, rồi xuất báo cáo có nguồn tính toán.

**Dữ liệu mẫu và các giả định trong cấu hình phục vụ chạy thử.** Để đánh giá một cơ sở thực tế, dùng số đo và giả định đã xác minh. Hệ số phát thải mặc định là `null`.

## Cài đặt và chạy bằng một lệnh

Cần Python 3.12 trở lên và PowerShell. `run.ps1` tạo `.venv` khi cần, cài các phiên bản thư viện trong `requirements.txt` và khởi chạy Streamlit tại `http://127.0.0.1:8501` theo mặc định.

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\run.ps1
```

`ExecutionPolicy Bypass` chỉ áp dụng cho tiến trình này, không thay đổi policy toàn máy. Nếu policy hiện tại cho phép chạy script thì có thể dùng ngắn hơn: `.\run.ps1`.

Để bật Gemini, tạo API key trong Google AI Studio và lưu vào `.env`.

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
notepad .env
```

Điền `GEMINI_API_KEY=...`, lưu tệp rồi chạy lại `.\run.ps1`. `.env` bị loại khỏi Git. Khi chạy offline, nhập liệu, mapping từ khóa, tính toán, duyệt cơ hội và xuất báo cáo mẫu đều hoạt động. Hỏi đáp Gemini cần API key.

Tích hợp `google-genai` dùng `gemini-2.5-flash` mặc định. Có thể đặt `GEMINI_MODEL` và danh sách `GEMINI_FALLBACK_MODELS` phân cách bằng dấu phẩy trong `.env`. Khi model đầu tiên gặp lỗi tạm thời hoặc không khả dụng, ứng dụng thử các model dự phòng. Một lượt hỏi đáp giữ model đã phản hồi để tiếp tục các bước gọi công cụ. Thứ tự dự phòng là `gemini-2.5-flash-lite` rồi `gemini-2.5-pro`. Khi khởi động, ứng dụng đọc metadata của model và lưu kết quả trong phiên. Cảnh báo ở thanh bên cho phép kiểm tra lại. Google có thể định tuyến các ID cũ sang model kế nhiệm. [Lịch vòng đời model Gemini](https://aistudio.google.com/docs/deprecations)

Thanh bên dẫn đến **Dữ liệu**, **Dashboard**, **SEU & EnPI**, **Cơ hội**, **Báo cáo** và **Hỏi đáp**. Dữ liệu và bộ lọc được giữ khi chuyển trang. Thao tác **Xóa dữ liệu** kết thúc phạm vi phân tích hiện tại. Xem [phân tích chức năng, công cụ và đề xuất phát triển](docs/ui-backend-map.md).

## Lưu lịch sử bằng SQLite hoặc PostgreSQL

Ứng dụng mặc định ghi vào `runs.db` cạnh mã nguồn. Mỗi kết nối SQLite bật WAL, khóa ngoại, `synchronous=NORMAL` và chờ khóa tối đa 15 giây. Có thể chọn tệp khác bằng biến môi trường, ví dụ `DATABASE_URL=sqlite:///data/history.db`.

Để dùng PostgreSQL, đặt biến trong PowerShell trước khi khởi chạy. Thay các giá trị trong ví dụ bằng tài khoản và cơ sở dữ liệu đã tạo. Tài khoản cần quyền tạo bảng và chỉ mục trong schema ở lần chạy đầu.

```powershell
$env:DATABASE_URL = 'postgresql://USER:PASSWORD@HOST:5432/DATABASE'
powershell -NoProfile -ExecutionPolicy Bypass -File .\run.ps1
```

Đổi URL chọn kho lưu trữ cho những lần chạy tiếp theo. Lịch sử ở tệp SQLite cũ vẫn đọc được bằng `--db` trong công cụ kiểm chứng. Việc chuyển lịch sử giữa hai hệ quản trị cần một lần nhập dữ liệu riêng.

Khi JSON kết quả mới vượt 51.200 byte UTF-8, `runs.result_json` giữ bản tóm tắt KPI và tham chiếu `run_artifacts/<run_id>`. Payload đầy đủ được nén bằng zlib trong bảng `run_artifacts` của cùng cơ sở dữ liệu. Cả hai được ghi trong một giao dịch. Schema mới giữ nguyên dữ liệu lịch sử dạng JSON. `get_run()`, `get_runs()` và CLI kiểm chứng tự đọc cả hai định dạng.

Chạy `.\.venv\Scripts\python.exe -m pytest -q tests/test_db_agent.py` để kiểm tra repository. Đặt `TEST_POSTGRES_URL` trỏ tới một database dành riêng cho kiểm thử để chạy thêm ca PostgreSQL thật. Bộ test tạo schema và ghi các run mẫu trong database đó.

## Thời tiết theo giờ

Mở **Dashboard → Thời tiết theo giờ**. Nhập vĩ độ, kinh độ của địa điểm rồi chọn **Áp dụng vị trí**. **Dùng vị trí mẫu** lấy thời tiết cho một điểm tại TP. Hồ Chí Minh. Nếu cần một địa điểm mặc định khi mở ứng dụng, điền `weather.location_name`, `weather.latitude` và `weather.longitude` trong `config.yaml` rồi khởi chạy lại.

Dashboard lấy nhiệt độ và độ ẩm hiện tại từ mô hình Open-Meteo, hiển thị các mốc nhiệt độ gần đây và dự báo theo giờ địa phương. Khi Dashboard đang mở, ứng dụng kiểm tra xem đã sang giờ mới chưa và dùng chung một lần lấy thành công cho cùng tọa độ trong mỗi giờ. Nếu API gặp sự cố, bảng có thể hiển thị lần tải gần nhất của địa điểm cùng thời điểm tải. **Ngừng theo dõi** dừng cập nhật trong phiên. [Open-Meteo Weather Forecast API](https://open-meteo.com/en/docs)

Nhiệt độ trong tệp tải lên là nguồn của biểu đồ lịch sử, CDD, EnPI và đường cơ sở. Endpoint công khai của Open-Meteo dùng cho mục đích phi thương mại. [Điều khoản Open-Meteo](https://open-meteo.com/en/terms)

## Mã nguồn và tài liệu

`app.py` là điểm vào giao diện. `config.yaml` chứa các giả định phân tích và cấu hình vị trí thời tiết. `data/` chứa bộ mẫu, `tests/` chứa kiểm thử, còn `runs.db` lưu lịch sử tính toán và quyết định trên máy. [Kiến trúc và danh mục công cụ](docs/bao-cao-he-thong.md)

## Demo trong 5 phút

1. Khởi động bằng lệnh ở trên. Mở **Dữ liệu**, chọn loại mẫu **Nhà máy**, **Tòa nhà** hoặc **Kiểm tra chất lượng dữ liệu**, rồi bấm **Dùng dữ liệu mẫu**. Có thể tải CSV hoặc XLSX của cơ sở. Với XLSX, chọn trang tính chứa số đo.
2. Kiểm tra ánh xạ cột, chẳng hạn `Dien_chiller_kWh` → `kwh_chiller`, rồi bấm **Xác nhận mapping**.
3. Mở **Dashboard** để xem điện năng, nhiệt độ và sản lượng. Mục so sánh tháng cho biết chênh lệch tổng, kWh bình quân ngày có số đo và độ phủ từng công tơ.
4. Mở **SEU & EnPI** để xem Pareto và kWh/tấn. Trong mục **Đường cơ sở năng lượng (EnB) và tiết kiệm ước tính**, chọn chiller, biến sản lượng và CDD, kỳ cơ sở 01/11/2025–31/07/2026 và kỳ báo cáo 01/08/2026–31/10/2026 khi dùng `data/sample_a.csv`. Bấm **Tính đường cơ sở** rồi xem chênh lệch, độ phủ và chẩn đoán mô hình.
5. Mở **Cơ hội**, xem các giả định và ghi quyết định. Sang **Báo cáo** để xuất PDF, Word (DOCX), Markdown hoặc JSON. DOCX dùng mẫu có thể chỉnh sửa tại `templates/audit_report_template.docx`. Báo cáo dùng kết quả EnB đã tính cho phạm vi hiện tại.

Xuất PDF dùng Kaleido để tạo biểu đồ SVG và WeasyPrint để kết xuất HTML. Kaleido cần Chrome/Chromium. Trên Windows, WeasyPrint cần Pango: trong MSYS2 UCRT64 chạy `pacman -S mingw-w64-ucrt-x86_64-pango`, sau đó đặt `$env:WEASYPRINT_DLL_DIRECTORIES = 'C:\msys64\ucrt64\bin'` trước khi chạy `run.ps1`. Nếu thiếu thư viện hệ thống, Word, Markdown và JSON vẫn tải được; nút PDF sẽ báo điều kiện còn thiếu. Xem hướng dẫn [Kaleido](https://plotly.com/python/static-image-export/) và [WeasyPrint trên Windows](https://doc.courtbouillon.org/weasyprint/stable/first_steps.html#installation).
6. Nếu đã cấu hình Gemini, mở **Hỏi đáp** hoặc chuyển một kết quả phân tích từ nút hỏi AI để xem diễn giải kèm nguồn.

## Bộ dữ liệu mẫu mở rộng

| Tệp | Nội dung |
|---|---|
| `data/sample_a.csv` | Nhà máy có sản lượng, phụ tải điện, số liệu lò hơi và tải lạnh |
| `data/sample_b.csv` | Tòa nhà có diện tích sàn, tỷ lệ lấp đầy và tải lạnh |
| `data/sample_c.csv` | Nhà máy với 5 số đo chiller âm và 4 ô điện chiếu sáng thiếu để thử kiểm tra chất lượng |
| `data/sample_d_hourly.csv` | Nhà máy có 2.208 khoảng đo một giờ từ 01/11/2026 đến 31/01/2027, có rò khí nén và tụt cos φ |

Ba tệp A–C gồm 365 ngày và 31 cột. `Don_vi_lap_day` khai báo `Nguoi` hoặc `Pct` cho cột lấp đầy. Điện năng được tổng hợp theo ngày. `Khung_gio` ghi bối cảnh vận hành.

Trong **Dữ liệu**, bấm **Nạp mẫu theo giờ (TOU và M&V)** và xác nhận ánh xạ. Trong mẫu D, `timestamp` là đầu giờ địa phương, `tariff_period` là biểu giá tại thời điểm đó. Thấp điểm từ 00:00 đến 06:00 mỗi ngày. Cao điểm từ 17:30 đến 22:30 thứ Hai–thứ Bảy. Các giờ còn lại tính giá bình thường. Mẫu giả định điện năng phân bổ đều giữa hai nửa giờ. Cột `tariff_peak_fraction` cho biết tỷ phần kWh cao điểm, bằng 0,5 lúc 17:00 và 22:00 các ngày có cao điểm. [Lịch TOU áp dụng từ tháng 11/2026](https://vioit.moit.gov.vn/vn/tin-hoat-dong-nganh/dieu-chinh-khung-gio-su-dung-dien-cao-diem--binh-thuong--thap-diem-trong-bieu-gia-ban-le-theo-quyet-dinh-so-2892-qd-bct-7353.4056.html)

Để thử M&V, mở **SEU & EnPI → Đường cơ sở năng lượng**, chọn điện chiller, **Theo giờ**, OLS với `production_t` và `cdd` (nhiệt độ cơ sở 24 °C). Chọn kỳ cơ sở 01/11–31/12/2026 và kỳ báo cáo 01/01–31/01/2027. Kịch bản giảm 15% điện chiller ở cùng tải từ đầu tháng 1. Mô hình khớp trên các giờ cơ sở, so sánh các giờ báo cáo đủ dữ liệu và nằm trong miền biến đã quan sát. Mỗi giờ đủ điều kiện nhận 1/24 mức điều chỉnh NRA theo ngày. Ngưỡng theo giờ của dự án là CV(RMSE) ≤ 30% và |NMBE| ≤ 10%, có thể đặt trong `mv_standards.hourly`. [Hướng dẫn M&V của FEMP](https://www.energy.gov/sites/default/files/2024-10/mv_guide_5_0.pdf#page=45)

Điện tổng trong tệp là số đo ở ranh giới tổng. SEU dùng các phụ tải có số đo. Phần **Vận hành, nhiệt và phát thải** trong Dashboard và báo cáo hiển thị số giờ chạy, công suất cực đại, cos φ, nhiên liệu, hơi, chi phí và phát thải đã khai báo. Cường độ điện tòa nhà tính theo kỳ và công cụ chiller tính kW/RT, COP từ các dòng ghép được điện năng với tải lạnh. [Quy đổi tải lạnh của NIST](https://www.nist.gov/pml/special-publication-811/nist-guide-si-appendix-b-conversion-factors/nist-guide-si-appendix-b9)

Giá 2.500 VNĐ/kWh, hệ số điện 0,65 kgCO₂e/kWh và hệ số dầu DO 3,2 kgCO₂e/kg dùng riêng để sinh mẫu. Các cột Scope 1 và Scope 2 là số liệu khai báo trong tệp. Khi lập kiểm kê, dùng dữ liệu nhiên liệu, điện mua ngoài và hệ số có nguồn phù hợp với ranh giới báo cáo. [GHG Protocol Scope 2](https://ghgprotocol.org/scope-2-guidance) · [GHG Protocol về đốt nhiên liệu](https://ghgprotocol.org/sites/default/files/ghgp/Stationary_Combustion_Guidance_final_1.pdf)

Tạo lại cả bốn tệp bằng `.\.venv\Scripts\python.exe data\make_sample.py`.

## Kiểm chứng câu trả lời

Câu trả lời có số liệu từ công cụ được đối chiếu với các run của lượt hỏi đáp trong phiên hiện tại. Khi số hoặc nguồn chưa khớp, Gemini có tối đa hai lượt viết lại bằng văn bản. Huy hiệu dưới câu trả lời cho biết kết quả đối chiếu. Cảnh báo liệt kê số chưa khớp, số thiếu trích dẫn và mã nguồn không hợp lệ.

Có thể truyền trực tiếp câu trả lời có trích dẫn `[run_id: 12]` hoặc đọc từ tệp.

```powershell
python scripts/verify_numbers.py "Tiết kiệm 1,000 kWh [run_id: 12]"
python scripts/verify_numbers.py --file answer.txt
```

CLI đọc kho dữ liệu theo `DATABASE_URL`, mặc định là `runs.db`. Dùng `--db path\to\runs.db` để đọc riêng một tệp SQLite. Lệnh trả mã thoát khác 0 khi thiếu nguồn hoặc có số chưa khớp.

## Chạy kiểm thử

```powershell
.\.venv\Scripts\python.exe -m pytest
```

Chạy benchmark để đo thời gian các bước giao diện và số lần gọi phép tính với CSV mẫu.

```powershell
.\.venv\Scripts\python.exe scripts\benchmark_app.py
```

Benchmark dùng AppTest và chế độ mapping dự phòng, không gọi Gemini thật; thời gian bao gồm chi phí của Streamlit Test Runner.
