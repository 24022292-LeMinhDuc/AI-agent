"""Đọc cấu hình phân tích dùng chung cho giao diện và ánh xạ dữ liệu."""

from math import isfinite
from pathlib import Path
from typing import Any

import yaml


def config_number(value: object, key: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
        raise ValueError(f"Cấu hình '{key}' cần một số hữu hạn.")
    return float(value)


def load_config(path: Path = Path(__file__).with_name("config.yaml")) -> dict[str, Any]:
    with path.open(encoding="utf-8") as source:
        config = yaml.safe_load(source)
    if not isinstance(config, dict):
        raise ValueError("config.yaml phải chứa bảng cấu hình.")
    config_number(config.get("cdd_base_temp_c"), "cdd_base_temp_c")
    if "hdd_base_temp_c" in config:
        config_number(config["hdd_base_temp_c"], "hdd_base_temp_c")
    threshold = config_number(config.get("seu_threshold", 0.8), "seu_threshold")
    if not 0 <= threshold <= 1:
        raise ValueError("Cấu hình 'seu_threshold' phải từ 0 đến 1.")
    return config
