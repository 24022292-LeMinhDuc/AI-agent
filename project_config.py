"""Đọc mẫu cấu hình và cấu hình riêng đã lưu theo dự án."""

import copy
from math import isfinite
from pathlib import Path
from collections.abc import Mapping
from typing import Any

import yaml

DEFAULT_PROJECT_ID = "default-project"
MV_OPTIONS = ("option_a", "option_b", "option_c")
DEFAULT_MV_OPTION = "option_c"
DEFAULT_METER_ACCURACY_PCT = 1.0


def config_number(value: object, key: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
        raise ValueError(f"Cấu hình '{key}' cần một số hữu hạn.")
    return float(value)


def load_config(path: Path = Path(__file__).with_name("config.yaml")) -> dict[str, Any]:
    """Đọc bộ thông số mặc định, chỉ dùng khi khởi tạo một dự án mới."""
    with path.open(encoding="utf-8") as source:
        config = yaml.safe_load(source)
    if not isinstance(config, dict):
        raise ValueError("config.yaml phải chứa bảng cấu hình.")
    validate_config(config)
    return config


def validate_config(config: object) -> dict[str, Any]:
    """Kiểm tra cấu trúc và các giới hạn số học quan trọng của cấu hình dự án."""
    if not isinstance(config, dict):
        raise ValueError("Cấu hình dự án cần là một bảng JSON.")
    for key in ("cdd_base_temp_c", "hdd_base_temp_c"):
        if key in config:
            config_number(config[key], key)
    if "seu_threshold" in config:
        threshold = config_number(config["seu_threshold"], "seu_threshold")
        if not 0 <= threshold <= 1:
            raise ValueError("Cấu hình 'seu_threshold' phải từ 0 đến 1.")

    tariff = config.get("tariff_vnd_per_kwh")
    if isinstance(tariff, Mapping):
        for period, rate in tariff.items():
            price = config_number(rate, f"tariff_vnd_per_kwh.{period}")
            if price < 0:
                raise ValueError("Giá điện TOU phải không âm.")
    elif tariff is not None and config_number(tariff, "tariff_vnd_per_kwh") < 0:
        raise ValueError("Giá điện phải không âm.")

    emission_factor = config.get("emission_factor_kg_per_kwh")
    if emission_factor is not None and config_number(
        emission_factor, "emission_factor_kg_per_kwh"
    ) < 0:
        raise ValueError("Hệ số phát thải phải không âm.")

    finance = config.get("financial_assumptions", {})
    if not isinstance(finance, Mapping):
        raise ValueError("'financial_assumptions' cần là một bảng.")
    for key in (
        "discount_rate", "energy_escalation_rate", "default_opex_pct_of_capex"
    ):
        if key in finance:
            rate = config_number(finance[key], f"financial_assumptions.{key}")
            if (key != "discount_rate" and rate < 0) or (
                key == "discount_rate" and rate <= -1
            ):
                raise ValueError(f"'financial_assumptions.{key}' nằm ngoài phạm vi hợp lệ.")
    if "default_lifetime_years" in finance:
        years = finance["default_lifetime_years"]
        if isinstance(years, bool) or not isinstance(years, int) or years < 1:
            raise ValueError("Tuổi thọ mặc định cần là số nguyên dương.")

    opportunities = config.get("opportunities", [])
    if not isinstance(opportunities, list):
        raise ValueError("'opportunities' cần là danh sách.")
    for item in opportunities:
        if not isinstance(item, Mapping):
            raise ValueError("Mỗi cơ hội cần là một bảng.")
        if not str(item.get("name", "")).strip() or not str(item.get("applies_to", "")).strip():
            raise ValueError("Mỗi cơ hội cần có name và applies_to.")
        if "capex_vnd" not in item or config_number(item["capex_vnd"], "capex_vnd") < 0:
            raise ValueError("Vốn đầu tư phải không âm.")
        method = item.get("method", "assumed")
        if method not in {"assumed", "tou_shift", "idle_load", "power_factor_penalty"}:
            raise ValueError(f"Phương pháp cơ hội không hợp lệ: {method}.")
        if method == "assumed":
            if "saving_pct" not in item:
                raise ValueError("Cơ hội assumed cần saving_pct thủ công.")
            saving_pct = config_number(item["saving_pct"], "saving_pct")
            if not 0 <= saving_pct <= 1:
                raise ValueError("Tỷ lệ saving_pct phải từ 0 đến 1.")
        if method == "tou_shift":
            fraction = config_number(item.get("shiftable_peak_fraction", 0.10), "shiftable_peak_fraction")
            if not 0 <= fraction <= 1:
                raise ValueError("shiftable_peak_fraction phải từ 0 đến 1.")
        if method == "idle_load":
            fraction = config_number(
                item.get("recoverable_idle_load_fraction", 0.50),
                "recoverable_idle_load_fraction",
            )
            if not 0 <= fraction <= 1:
                raise ValueError("recoverable_idle_load_fraction phải từ 0 đến 1.")

    power_factor = config.get("power_factor_penalty", {})
    if not isinstance(power_factor, Mapping):
        raise ValueError("'power_factor_penalty' cần là một bảng.")
    if "min_pf" in power_factor:
        min_pf = config_number(power_factor["min_pf"], "power_factor_penalty.min_pf")
        if not 0 < min_pf <= 1:
            raise ValueError("Ngưỡng cos φ cần nằm trong (0, 1].")
    if "demand_charge_vnd_per_kw" in power_factor:
        demand_charge = config_number(
            power_factor["demand_charge_vnd_per_kw"],
            "power_factor_penalty.demand_charge_vnd_per_kw",
        )
        if demand_charge < 0:
            raise ValueError("Phí công suất phải không âm.")

    mv_option = config.get("mv_option", DEFAULT_MV_OPTION)
    if not isinstance(mv_option, str) or mv_option not in MV_OPTIONS:
        raise ValueError("Cấu hình 'mv_option' phải là option_a, option_b hoặc option_c.")

    meter_accuracy = config.get("meter_accuracy_pct", DEFAULT_METER_ACCURACY_PCT)
    meter_accuracy_val = config_number(meter_accuracy, "meter_accuracy_pct")
    if not 0.0 <= meter_accuracy_val <= 20.0:
        raise ValueError("Cấu hình 'meter_accuracy_pct' phải từ 0 đến 20 (%).")

    stipulated_hours = config.get("stipulated_hours_yr")
    if stipulated_hours is not None:
        hours_val = config_number(stipulated_hours, "stipulated_hours_yr")
        if not 0.0 <= hours_val <= 8784.0:
            raise ValueError("Cấu hình 'stipulated_hours_yr' phải từ 0 đến 8784 giờ/năm.")

    validated = copy.deepcopy(config)
    validated.setdefault("mv_option", DEFAULT_MV_OPTION)
    validated.setdefault("meter_accuracy_pct", DEFAULT_METER_ACCURACY_PCT)
    validated.setdefault("stipulated_hours_yr", None)
    return validated


def create_project(
    name: str,
    *,
    path: Path = Path(__file__).with_name("config.yaml"),
    project_id: str | None = None,
) -> dict[str, Any]:
    """Tạo dự án bằng một bản sao độc lập của config.yaml."""
    import db

    defaults = load_config(path)
    return db.create_project(name, defaults, project_id)


def get_or_create_default_project() -> dict[str, Any]:
    """Return a stable starter project shared by new local sessions."""
    import db

    project = db.get_project(DEFAULT_PROJECT_ID)
    if project is not None:
        return project
    try:
        return create_project("Dự án mặc định", project_id=DEFAULT_PROJECT_ID)
    except db.StorageError:
        # Another session may have created the starter project concurrently.
        project = db.get_project(DEFAULT_PROJECT_ID)
        if project is None:
            raise
        return project


def load_project_config(project_id: str) -> dict[str, Any]:
    """Đọc cấu hình đã lưu cho đúng project_id; không quay về YAML khi thiếu dự án."""
    import db

    project = db.get_project(project_id)
    if project is None:
        raise KeyError(f"Không tìm thấy cấu hình cho dự án '{project_id}'.")
    return validate_config(project["config"])


def save_project_config(
    project_id: str, name: str, config: object
) -> dict[str, Any]:
    """Kiểm tra rồi lưu cấu hình chỉnh sửa của một dự án."""
    import db

    return db.save_project_config(project_id, name, validate_config(config))
