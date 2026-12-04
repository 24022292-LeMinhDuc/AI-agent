"""Các nhãn và giới hạn dùng chung trong giao diện."""

from pathlib import Path
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

CATEGORY_LABELS = {
    "kwh_production": "Điện sản xuất",
    "kwh_chiller": "Điện chiller",
    "kwh_compressed_air": "Điện khí nén",
    "kwh_lighting": "Điện chiếu sáng",
    "kwh_other": "Điện phụ tải khác",
    "kwh_total": "Điện tổng từ tệp",
}
METER_COLORS = {
    "kwh_production": "#138676",
    "kwh_chiller": "#5590b3",
    "kwh_compressed_air": "#d9944c",
    "kwh_lighting": "#907ab8",
    "kwh_other": "#6d9291",
}
SAMPLE_FILES = {
    "Nhà máy": "sample_a.csv",
    "Tòa nhà": "sample_b.csv",
    "Kiểm tra chất lượng dữ liệu": "sample_c.csv",
}
MV_GRANULARITY_LABELS = {"hourly": "Theo giờ", "daily": "Theo ngày", "shift": "Theo ca", "monthly": "Theo tháng"}
MAX_DERIVED_CACHE_ENTRIES = 24
UPLOAD_ERRORS = (ValueError, OSError, KeyError, TypeError, BadZipFile, ParseError, ImportError, EOFError)
PROJECT_ROOT = Path(__file__).resolve().parents[1]
