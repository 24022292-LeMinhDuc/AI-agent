"""Hợp đồng tham số Pydantic cho công cụ kiểm toán và Gemini."""

from __future__ import annotations

import json
from datetime import date
from typing import Annotated, Any, Literal, Self, cast, get_args

from pydantic import (
    MISSING,
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    model_validator,
)

from llm_provider import CompatibleFunctionDeclaration


def _calendar_date(value: str) -> str:
    date.fromisoformat(value)
    return value


def _unique[T](values: list[T]) -> list[T]:
    if len(set(values)) != len(values):
        raise ValueError("Mỗi biến điều chỉnh chỉ được xuất hiện một lần.")
    return values


Day = Annotated[
    str,
    Field(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])$"),
    AfterValidator(_calendar_date),
]
Month = Annotated[str, Field(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")]
Meter = Annotated[str, Field(pattern=r"^kwh_[A-Za-z0-9_]+$")]
Fuel = Literal["biomass", "coal", "do_oil", "fo_oil", "lpg", "cng"]
BaselineDriver = Literal[
    "production_t",
    "cdd",
    "hdd",
    "operating_hours",
    "outdoor_humidity_pct",
    "floor_area_m2",
    "occupancy_people",
    "occupancy_pct",
]


class ToolArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class EnergyBalance(ToolArgs):
    """Cân bằng năng lượng đầu vào theo GJ/TOE, phân tích lò hơi, chiller và SEU toàn kỳ."""

    fuel_type: Fuel | MISSING = Field(
        default=MISSING,
        description="Loại nhiên liệu thay thế cho toàn kỳ. Chỉ truyền khi người dùng yêu cầu ghi đè.",
        examples=["biomass", "do_oil"],
    )


class TariffPowerQuality(ToolArgs):
    """Phân tích TOU, dịch tải, đỉnh kW, hệ số phụ tải, cos φ và tiền phạt ước tính."""


class DatasetSummary(ToolArgs):
    """Đọc thống kê và metadata của bộ dữ liệu đã xác nhận."""


class DateRange(ToolArgs):
    start_date: Day = Field(
        description="Ngày đầu kỳ, tính cả ngày này, dạng YYYY-MM-DD.",
        examples=["2026-01-01"],
    )
    end_date: Day = Field(
        description="Ngày cuối kỳ, tính cả ngày này, dạng YYYY-MM-DD và từ ngày đầu kỳ trở đi.",
        examples=["2026-01-31"],
    )

    @model_validator(mode="after")
    def check_range(self) -> Self:
        if self.start_date > self.end_date:
            raise ValueError("start_date phải nhỏ hơn hoặc bằng end_date.")
        return self


class DashboardData(DateRange):
    """Tổng hợp tiêu thụ theo ngày, tuần hoặc tháng trong khoảng ngày được chọn."""

    level: Literal["day", "week", "month"] = Field(
        description="Khoảng thời gian dùng để gộp các số đo trong kỳ.",
        examples=["day", "week"],
    )


class DataQuality(ToolArgs):
    """Kiểm tra và làm sạch các cột điện trong dữ liệu đã nạp."""

    max_interp_gap: int = Field(
        default=3, ge=0,
        description="Số chu kỳ đo thiếu liên tiếp tối đa được nội suy. Đặt 0 để tắt nội suy.",
        examples=[3, 0],
    )


class SeuAnalysis(ToolArgs):
    """Tính Pareto và xác định các hạng mục sử dụng năng lượng đáng kể."""

    threshold: float = Field(
        ge=0,
        le=1,
        description="Tỷ phần tiêu thụ tích lũy để chọn SEU. Nhập 0.8 cho ngưỡng 80%.",
        examples=[0.8],
    )


class Enpi(ToolArgs):
    """Tính kWh/tấn và hồi quy điện năng theo sản lượng, CDD hoặc cả hai."""

    total_col: Meter = Field(
        description="Tên cột điện năng sau ánh xạ, tính bằng kWh.",
        examples=["kwh_total", "kwh_chiller"],
    )
    drivers: Annotated[
        list[Literal["production_t", "cdd"]], AfterValidator(_unique)
    ] = Field(
        min_length=1,
        max_length=2,
        json_schema_extra={"uniqueItems": True},
        description="Danh sách biến hồi quy khác nhau. production_t là sản lượng tấn, cdd là ngày độ làm mát.",
        examples=[["production_t"], ["production_t", "cdd"]],
    )


class NonRoutineAdjustment(DateRange):
    delta_kwh_per_day: float = Field(
        description="Điều chỉnh phi thường lệ có dấu, theo kWh cho mỗi ngày áp dụng.",
        examples=[12.5, -7.0],
    )
    reason: str = Field(
        min_length=1,
        pattern=r"\S",
        description="Lý do điều chỉnh đã được người dùng cung cấp.",
        examples=["Bổ sung tải chiếu sáng"],
    )


class EnergyBaseline(ToolArgs):
    """Ước tính điện theo đường cơ sở và đối chiếu với thực đo. Chỉ dùng các kỳ và điều chỉnh do người dùng xác định."""

    baseline_start: Day = Field(
        description="Ngày đầu kỳ đại diện dùng để khớp mô hình, dạng YYYY-MM-DD.",
        examples=["2025-11-01"],
    )
    baseline_end: Day = Field(
        description="Ngày cuối kỳ cơ sở, dạng YYYY-MM-DD, phải trước kỳ báo cáo.",
        examples=["2026-07-31"],
    )
    reporting_start: Day = Field(
        description="Ngày đầu kỳ báo cáo để so sánh với đường cơ sở, dạng YYYY-MM-DD.",
        examples=["2026-08-01"],
    )
    reporting_end: Day = Field(
        description="Ngày cuối kỳ báo cáo, dạng YYYY-MM-DD, bao gồm trong phép tính.",
        examples=["2026-10-31"],
    )
    energy_col: Meter = Field(
        description="Công tơ hoặc nhánh điện cần lập đường cơ sở, dùng kwh_total cho tổng.",
        examples=["kwh_total", "kwh_chiller"],
    )
    drivers: Annotated[list[BaselineDriver], AfterValidator(_unique)] = Field(
        max_length=len(get_args(BaselineDriver)),
        json_schema_extra={"uniqueItems": True},
        description="Các biến đã ánh xạ, mỗi biến một lần. OLS cần ít nhất một biến. Mô hình nhiệt và auto cho phép danh sách rỗng.",
        examples=[["production_t", "cdd"], ["operating_hours", "occupancy_pct"], []],
    )
    model_type: Literal["ols", "3pc", "3ph", "4p", "5p", "towt", "auto"] = Field(
        default="ols",
        description="OLS cho hồi quy tuyến tính, 3pc/3ph/4p/5p cho điểm đổi nhiệt, towt cho giờ trong tuần và nhiệt độ, auto để tự chọn.",
        examples=["ols", "3pc"],
    )
    granularity: Literal["hourly", "daily", "shift", "monthly"] = Field(
        default="daily",
        description="hourly dùng kWh từng giờ, shift dùng kWh từng ca và kiểm định theo ngày đủ ca. daily và monthly dùng số đo ngày.",
        examples=["hourly", "daily", "monthly"],
    )
    non_routine_adjustments: list[NonRoutineAdjustment] = Field(
        default_factory=list,
        description="Các điều chỉnh do người dùng xác nhận. Mỗi mục gồm khoảng ngày, kWh/ngày có dấu và lý do.",
        examples=[
            [
                {
                    "start_date": "2026-08-01",
                    "end_date": "2026-08-05",
                    "delta_kwh_per_day": -7.0,
                    "reason": "Dừng một dây chuyền",
                }
            ]
        ],
    )

    @model_validator(mode="after")
    def check_periods_and_drivers(self) -> Self:
        if (
            not self.baseline_start
            <= self.baseline_end
            < self.reporting_start
            <= self.reporting_end
        ):
            raise ValueError(
                "Hai kỳ phải có ngày theo thứ tự và kỳ cơ sở phải kết thúc trước kỳ báo cáo."
            )
        if self.model_type == "ols" and not self.drivers:
            raise ValueError("Mô hình OLS cần ít nhất một biến trong drivers.")
        if self.model_type == "towt" and self.granularity != "hourly":
            raise ValueError("Mô hình TOWT cần granularity=hourly.")
        return self


class ComparePeriods(ToolArgs):
    """So sánh hai tháng theo điện, nhiệt độ và sản lượng."""

    month_a: Month = Field(
        description="Tháng làm mốc so sánh, dạng YYYY-MM với tháng đủ hai chữ số.",
        examples=["2026-01"],
    )
    month_b: Month = Field(
        description="Tháng đem so với tháng mốc, dạng YYYY-MM.", examples=["2026-02"]
    )


class ListOpportunities(ToolArgs):
    """Liệt kê cơ hội từ cấu hình kèm kiểm định kỹ thuật Sanity Rules; tuyệt đối không khuyến nghị ECM có sanity_status là BLOCKED và phải nêu rõ WARNING nếu có."""


class AuditOverview(ToolArgs):
    """Gộp tóm tắt dữ liệu, chất lượng và Pareto SEU của dataset đã xác nhận."""


class MathEval(ToolArgs):
    """Tính biểu thức số học an toàn từ các giá trị có nguồn và lưu kết quả thành run_id."""

    expression: str = Field(
        min_length=1,
        max_length=256,
        pattern=r"^[0-9.()+*/ \-]+$",
        description=(
            "Biểu thức gồm số thập phân, ngoặc và phép cộng, trừ, nhân, chia. Dùng phép chia rồi nhân 100 "
            "để tính tỷ lệ phần trăm, ví dụ (1200 - 950) / 1200 * 100. Chỉ nhập số đã có nguồn từ công cụ; "
            "giới hạn 256 ký tự."
        ),
        examples=["(1200 - 950) / 1200 * 100"],
    )


EQUIPMENT_CATEGORIES: tuple[str, ...] = (
    "motor",
    "chiller",
    "boiler",
    "compressor",
    "hvac",
    "lighting",
    "other",
)
EquipmentCategory = Literal[
    "motor",
    "chiller",
    "boiler",
    "compressor",
    "hvac",
    "lighting",
    "other",
]


def _strip_required_text(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("Trường văn bản không được để trống.")
    return cleaned


def _strip_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


class AnalyzeEquipmentUtilization(ToolArgs):
    """Đối chiếu công suất thiết kế (Nameplate) trong danh mục thiết bị với phụ tải thực đo."""

    category: EquipmentCategory | MISSING = Field(
        default=MISSING,
        description=(
            "Lọc theo nhóm thiết bị (motor, chiller, boiler, compressor, hvac, lighting, other). "
            "Bỏ trống để phân tích toàn bộ danh mục thiết bị."
        ),
        examples=["chiller"],
    )
    asset_code: Annotated[
        str,
        Field(min_length=1, max_length=100, pattern=r"\S"),
        AfterValidator(_strip_required_text),
    ] | MISSING = Field(
        default=MISSING,
        description="Lọc theo một mã thiết bị cụ thể trong danh mục (ví dụ CH-01). Bỏ trống để phân tích tất cả.",
        examples=["CH-01"],
    )


class RetrofitIsolationMV(ToolArgs):
    """Đánh giá tiết kiệm năng lượng cấp thiết bị theo IPMVP Option A hoặc Option B."""

    option: Literal["option_a", "option_b"] = Field(
        description=(
            "Phương pháp IPMVP áp dụng: option_a (đo công suất trước/sau + giờ cố định) "
            "hoặc option_b (đo trực tiếp chuỗi thời gian thiết bị trước/sau)."
        ),
        examples=["option_a"],
    )
    baseline_power_kw: float | MISSING = Field(
        default=MISSING,
        gt=0.0,
        description="Công suất trung bình đo được trước cải tạo (kW) cho Option A.",
        examples=[45.0],
    )
    post_power_kw: float | MISSING = Field(
        default=MISSING,
        ge=0.0,
        description="Công suất trung bình đo được sau cải tạo (kW) cho Option A.",
        examples=[28.0],
    )
    baseline_power_samples_kw: list[Annotated[float, Field(ge=0.0)]] | MISSING = Field(
        default=MISSING,
        min_length=1,
        description="Danh sách các điểm đo công suất trước cải tạo (kW) cho Option A.",
        examples=[[45.0, 44.5, 45.5]],
    )
    post_power_samples_kw: list[Annotated[float, Field(ge=0.0)]] | MISSING = Field(
        default=MISSING,
        min_length=1,
        description="Danh sách các điểm đo công suất sau cải tạo (kW) cho Option A.",
        examples=[[28.0, 27.5, 28.5]],
    )
    stipulated_hours_yr: float | MISSING = Field(
        default=MISSING,
        gt=0.0,
        le=8784.0,
        description="Số giờ vận hành cố định mỗi năm (0 < giờ <= 8784) cho Option A.",
        examples=[4800.0],
    )
    equipment_name: Annotated[
        str,
        Field(min_length=1, max_length=200, pattern=r"\S"),
        AfterValidator(_strip_required_text),
    ] | MISSING = Field(
        default=MISSING,
        description="Tên hoặc mã thiết bị được đánh giá cải tạo (tùy chọn).",
        examples=["Bơm giải nhiệt MTR-03"],
    )
    energy_col: Meter | MISSING = Field(
        default=MISSING,
        description="Tên cột điện năng thiết bị sau ánh xạ (bắt đầu bằng kwh_) cho Option B.",
        examples=["kwh_chiller"],
    )
    baseline_start: Day | MISSING = Field(
        default=MISSING,
        description="Ngày đầu kỳ đo trước cải tạo (YYYY-MM-DD) cho Option B.",
        examples=["2026-11-01"],
    )
    baseline_end: Day | MISSING = Field(
        default=MISSING,
        description="Ngày cuối kỳ đo trước cải tạo (YYYY-MM-DD) cho Option B.",
        examples=["2026-11-30"],
    )
    reporting_start: Day | MISSING = Field(
        default=MISSING,
        description="Ngày đầu kỳ đo sau cải tạo (YYYY-MM-DD) cho Option B.",
        examples=["2026-12-01"],
    )
    reporting_end: Day | MISSING = Field(
        default=MISSING,
        description="Ngày cuối kỳ đo sau cải tạo (YYYY-MM-DD) cho Option B.",
        examples=["2026-12-31"],
    )
    meter_accuracy_pct: float | MISSING = Field(
        default=MISSING,
        ge=0.0,
        le=20.0,
        description="Sai số cấp chính xác đồng hồ đo (%) trong [0, 20]. Bỏ trống để dùng cấu hình dự án.",
        examples=[1.0],
    )
    confidence_level: float | MISSING = Field(
        default=MISSING,
        gt=0.5,
        lt=1.0,
        description="Mức tin cậy thống kê (ví dụ 0.90 hoặc 0.95). Bỏ trống để dùng cấu hình dự án.",
        examples=[0.90],
    )

    @model_validator(mode="after")
    def check_option_requirements(self) -> Self:
        if self.option == "option_a":
            has_base = (
                self.baseline_power_kw is not MISSING
                or self.baseline_power_samples_kw is not MISSING
            )
            has_post = (
                self.post_power_kw is not MISSING
                or self.post_power_samples_kw is not MISSING
            )
            if not (has_base and has_post):
                raise ValueError(
                    "Option A cần công suất trước và sau cải tạo (đơn trị hoặc danh sách mẫu đo)."
                )
        else:
            required_b = (
                self.energy_col,
                self.baseline_start,
                self.baseline_end,
                self.reporting_start,
                self.reporting_end,
            )
            if any(field is MISSING for field in required_b):
                raise ValueError(
                    "Option B cần đầy đủ energy_col, baseline_start, baseline_end, reporting_start, reporting_end."
                )
            baseline_start = cast(str, self.baseline_start)
            baseline_end = cast(str, self.baseline_end)
            reporting_start = cast(str, self.reporting_start)
            reporting_end = cast(str, self.reporting_end)
            if not (
                baseline_start
                <= baseline_end
                < reporting_start
                <= reporting_end
            ):
                raise ValueError(
                    "Option B: kỳ cơ sở phải kết thúc trước ngày bắt đầu kỳ báo cáo."
                )
        return self


TOOL_MODELS: dict[str, type[ToolArgs]] = {
    "energy_balance": EnergyBalance,
    "tariff_power_quality": TariffPowerQuality,
    "dataset_summary": DatasetSummary,
    "dashboard_data": DashboardData,
    "data_quality": DataQuality,
    "seu_analysis": SeuAnalysis,
    "enpi": Enpi,
    "energy_baseline": EnergyBaseline,
    "compare_periods": ComparePeriods,
    "list_opportunities": ListOpportunities,
    "audit_overview": AuditOverview,
    "math_eval": MathEval,
    "analyze_equipment_utilization": AnalyzeEquipmentUtilization,
    "retrofit_isolation_mv": RetrofitIsolationMV,
}


class EquipmentAssetRecord(BaseModel):
    """Hồ sơ một thiết bị hiện trường trong Danh mục Thiết bị (ISO 50002 / EN 16247)."""

    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    id: int | None = Field(
        default=None,
        ge=1,
        description="Khóa chính bản ghi thiết bị trong cơ sở dữ liệu.",
        examples=[1],
    )
    project_id: Annotated[
        str,
        Field(min_length=1, max_length=200, pattern=r"\S"),
        AfterValidator(_strip_required_text),
    ] | None = Field(
        default=None,
        description="Mã định danh dự án sở hữu thiết bị.",
        examples=["default-project"],
    )
    asset_code: Annotated[
        str,
        Field(min_length=1, max_length=100, pattern=r"\S"),
        AfterValidator(_strip_required_text),
    ] = Field(
        description="Mã thiết bị duy nhất trong phạm vi một dự án.",
        examples=["CH-01"],
    )
    name: Annotated[
        str,
        Field(min_length=1, max_length=200, pattern=r"\S"),
        AfterValidator(_strip_required_text),
    ] = Field(
        description="Tên mô tả thiết bị hiện trường.",
        examples=["Chiller ly tâm số 1"],
    )
    category: EquipmentCategory = Field(
        description="Nhóm thiết bị chuẩn hóa theo danh mục kiểm toán.",
        examples=["chiller"],
    )
    rated_power_kw: float = Field(
        gt=0.0,
        description="Công suất điện định mức của thiết bị (kW), phải lớn hơn 0.",
        examples=[180.0],
    )
    rated_capacity: float | None = Field(
        default=None,
        ge=0.0,
        description="Công suất hoặc năng lực thiết kế đầu ra (nếu có).",
        examples=[350.0],
    )
    capacity_unit: Annotated[
        str | None,
        Field(max_length=50),
        AfterValidator(_strip_optional_text),
    ] = Field(
        default=None,
        description="Đơn vị của rated_capacity (ví dụ: RT, m3/min, tấn hơi/h, lumen).",
        examples=["RT"],
    )
    has_vfd: bool = Field(
        default=False,
        description="Thiết bị có lắp biến tần (VFD) hay không.",
        examples=[True],
    )
    efficiency_rated: float | None = Field(
        default=None,
        gt=0.0,
        le=1.0,
        description="Hiệu suất định mức dạng tỷ phần thập phân trong khoảng (0, 1.0] (ví dụ 0.92 cho 92%).",
        examples=[0.92],
    )
    operating_hours_yr: float | None = Field(
        default=None,
        ge=0.0,
        le=8784.0,
        description="Số giờ vận hành ước tính mỗi năm (từ 0 đến 8784 giờ/năm).",
        examples=[4800.0],
    )
    install_year: int | None = Field(
        default=None,
        ge=1900,
        le=2100,
        description="Năm lắp đặt thiết bị.",
        examples=[2021],
    )
    notes: Annotated[
        str | None,
        Field(max_length=4000),
        AfterValidator(_strip_optional_text),
    ] = Field(
        default=None,
        description="Ghi chú khảo sát hiện trường bổ sung.",
        examples=["Chạy nền 2 ca/ngày"],
    )
    created_at: Annotated[
        str | None,
        Field(max_length=64),
        AfterValidator(_strip_optional_text),
    ] = Field(
        default=None,
        description="Thời điểm tạo bản ghi dạng ISO timestamp.",
        examples=["2026-01-01T00:00:00+00:00"],
    )
    updated_at: Annotated[
        str | None,
        Field(max_length=64),
        AfterValidator(_strip_optional_text),
    ] = Field(
        default=None,
        description="Thời điểm cập nhật bản ghi gần nhất dạng ISO timestamp.",
        examples=["2026-01-01T00:00:00+00:00"],
    )


class ToolDeclaration(CompatibleFunctionDeclaration):
    """Khai báo Gemini hỗ trợ các khóa của caller dùng dictionary cũ."""

    _input_schema: dict[str, Any] = PrivateAttr()

    def __getitem__(self, key: str) -> Any:
        if key == "input_schema":
            return self._input_schema
        if key in ("name", "description"):
            return getattr(self, key)
        raise KeyError(key)


def _gemini_parameters(
    schema: dict[str, Any], definitions: dict[str, Any]
) -> dict[str, Any]:
    """Trải tham chiếu và đưa ví dụ vào mô tả cho provider."""
    if "$ref" in schema:
        return _gemini_parameters(
            definitions[schema["$ref"].rsplit("/", 1)[1]], definitions
        )
    result = {
        k: v
        for k, v in schema.items()
        if k not in ("$defs", "title", "default", "examples", "uniqueItems")
    }
    if "examples" in schema:
        result["description"] = (
            f"{schema['description']} Ví dụ: {json.dumps(schema['examples'][0], ensure_ascii=False)}."
        )
    if "properties" in result:
        result["properties"] = {
            k: _gemini_parameters(v, definitions)
            for k, v in result["properties"].items()
        }
    if "items" in result:
        result["items"] = _gemini_parameters(result["items"], definitions)
    return result


def build_tool_contracts(
    models: dict[str, type[ToolArgs]],
) -> tuple[dict[str, dict[str, Any]], list[ToolDeclaration]]:
    schemas = {}
    declarations = []
    for name, model in models.items():
        schema = model.model_json_schema()
        schema.setdefault("required", [])
        schemas[name] = schema
        declaration = ToolDeclaration(
            name=name,
            description=model.__doc__,
            parameters_json_schema=_gemini_parameters(schema, schema.get("$defs", {})),
        )
        declaration._input_schema = schema
        declarations.append(declaration)
    return schemas, declarations


SCHEMAS, TOOLS = build_tool_contracts(TOOL_MODELS)
