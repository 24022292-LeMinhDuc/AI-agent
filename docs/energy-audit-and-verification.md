# Kiểm toán năng lượng và kiểm chứng số liệu

Tài liệu này mô tả cách ứng dụng lưu nguồn tính toán, trình bày nội dung kiểm toán và kiểm tra số liệu trong câu trả lời. Các mục ISO trong báo cáo giúp ghi nhận hồ sơ kiểm toán và kế hoạch M&V; bản thân ứng dụng không xác nhận chứng nhận hay thay thế việc thẩm tra tại cơ sở.

## Nguồn gốc số liệu

- Dữ liệu cần được ánh xạ và xác nhận trước khi chạy công cụ.
- Các phép tính do `tools.py`, `analytics/` và `energy_baseline.py` thực hiện.
- `agent.py` kiểm tra tham số theo schema, chạy công cụ và ghi kết quả vào bảng `runs`; mỗi kết quả có `run_id`.
- `report.py` tổng hợp kết quả từ các run đã lưu. Context báo cáo chứa bảng thiết bị, kết quả M&V và danh sách ECM theo trạng thái kiểm định.
- Diễn giải AI phải trích dẫn `[run_id: N]`; báo cáo giữ vòng hậu kiểm để đối chiếu số liệu với nguồn lưu trong database.

Chi tiết schema lưu trữ ở [db.py](../db.py), kiểm tra số ở [verification.py](../verification.py), và dựng báo cáo ở [report.py](../report.py).

## Danh mục thiết bị và ECM

Khi dự án có `equipment_assets`, báo cáo tổng hợp số thiết bị, công suất định mức, hệ số tải tổng thể và cảnh báo non tải/thiếu VFD từ phân tích mức sử dụng thiết bị. Nếu chưa có danh mục hoặc chưa chạy phân tích, báo cáo nêu trạng thái dữ liệu thay vì tự suy ra chỉ số.

Action Plan áp dụng các nhóm sau:

| Nhóm | Điều kiện |
|---|---|
| Không tốn chi phí / vận hành | `capex == 0` |
| Chi phí thấp | `capex > 0` và hoàn vốn dưới 1,5 năm |
| Trung và dài hạn | Hoàn vốn từ 1,5 năm trở lên |

ECM `PASS` được trình bày như giải pháp đạt kiểm định. ECM `WARNING` được giữ lại cùng cảnh báo kỹ thuật. ECM `BLOCKED` bị loại khỏi danh sách khuyến nghị và xuất riêng trong mục **Giải pháp đã loại trừ theo kiểm định kỹ thuật**, kèm lý do.

## Kế hoạch M&V

Context báo cáo lấy tùy chọn IPMVP từ cấu hình hoặc kết quả phân tích tương ứng:

- **Option A/B**: kết quả đo cô lập cải tạo, ranh giới thiết bị/công tơ nhánh, tham số đo và độ không đảm bảo.
- **Option C**: đường cơ sở cấp cơ sở, kỳ cơ sở/kỳ báo cáo, phương trình, biến dẫn động và chẩn đoán mô hình.

Khi có dữ liệu, phụ lục trình bày CV(RMSE), NMBE, FSU mô hình/đo/tổng hợp, độ chính xác đồng hồ, cùng bảng Điều chỉnh phi thường lệ (NRA). Các trường chưa có kết quả được để trạng thái phù hợp; không tự điền bằng số giả định.

## Chống số liệu không có bằng chứng

`verification.py` lấy các số trong câu trả lời, chuẩn hóa và đối chiếu bằng `Decimal` với payload của đúng run được trích dẫn. Kết quả không được xác nhận khi:

- Số liệu không có trong nguồn hoặc sai độ chính xác/đơn vị.
- Trích dẫn thiếu, không hợp lệ hoặc không trỏ tới run khả dụng.
- Văn bản khuyến nghị triển khai một ECM đang `BLOCKED`.

Khi kiểm tra một câu trả lời, dùng [CLI](../scripts/verify_numbers.py). Các trường hợp tương thích cho thiết bị, M&V, FSU, NRA và sanity flags có trong [test_verification_compat.py](../tests/test_verification_compat.py).

## Tài liệu tham khảo trong repository

- Mẫu báo cáo: [`templates/audit_report_template.html`](../templates/audit_report_template.html) và [`templates/audit_report_template.docx`](../templates/audit_report_template.docx).
- Chi tiết phân tích cũ được giữ trong [archive](archive/system-analysis-legacy.md); kiểm tra mã nguồn hiện hành trước khi dựa vào thông số cụ thể trong tài liệu đó.
