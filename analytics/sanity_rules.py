"""Bộ quy tắc kiểm định logic vật lý tất định (Engineering Sanity Rules Engine) cho ECM."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from math import isfinite
from typing import Any

from .utils import normalize_label

INTERACTIVE_SAVINGS_THRESHOLD_PCT = 40.0
HIGH_LOAD_VFD_THRESHOLD_PCT = 85.0
PF_BLOCK_THRESHOLD = 0.95
BOILER_MAX_NON_CONDENSING_EFF_PCT = 95.0
CHILLER_MIN_KW_PER_RT = 0.45

_CATEGORY_FROM_SUBMETER: dict[str, str] = {
    "kwh_chiller": "chiller",
    "kwh_compressed_air": "compressor",
    "kwh_lighting": "lighting",
    "kwh_production": "motor",
}


class SanityStatus(str, Enum):
    """Mức nghiêm trọng của kiểm định kỹ thuật ECM."""

    PASS = "PASS"
    WARNING = "WARNING"
    BLOCKED = "BLOCKED"


_STATUS_RANK: dict[SanityStatus, int] = {
    SanityStatus.PASS: 0,
    SanityStatus.WARNING: 1,
    SanityStatus.BLOCKED: 2,
}


@dataclass(frozen=True)
class SanityCheckResult:
    """Kết quả kiểm định một quy tắc kỹ thuật trên ECM hoặc danh mục."""

    rule_id: str
    status: SanityStatus
    message: str
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "status": self.status.value,
            "message": self.message,
            "evidence": dict(self.evidence),
        }


@dataclass(frozen=True)
class SanityEvaluationReport:
    """Kết quả tổng hợp kiểm định kỹ thuật cho danh sách ECM và toàn danh mục."""

    item_statuses: list[SanityStatus]
    item_flags: list[list[SanityCheckResult]]
    portfolio_flags: list[SanityCheckResult]
    portfolio_status: SanityStatus
    non_blocked_saved_kwh: float
    total_baseline_kwh: float | None
    cumulative_savings_pct: float | None


def worst_sanity_status(statuses: Sequence[SanityStatus]) -> SanityStatus:
    """Trả về mức nghiêm trọng nhất trong danh sách trạng thái."""
    if not statuses:
        return SanityStatus.PASS
    return max(statuses, key=lambda item: _STATUS_RANK[item])


def _finite_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if isfinite(number) else None


def _first_finite(*values: Any) -> float | None:
    for value in values:
        number = _finite_float(value)
        if number is not None:
            return number
    return None


def _asset_to_dict(asset: Any) -> dict[str, Any]:
    if hasattr(asset, "model_dump"):
        return dict(asset.model_dump())
    if isinstance(asset, Mapping):
        return dict(asset)
    return {}


def _is_pf_capacitor_ecm(ecm: Mapping[str, Any]) -> bool:
    method = str(ecm.get("method", "")).strip().lower()
    category = str(ecm.get("category", "")).strip().lower()
    if method == "power_factor_penalty" or category in {"power_factor", "capacitor"}:
        return True
    text = normalize_label(ecm.get("name", ""))
    return any(
        token in text
        for token in ("cong suat phan khang", "bu cos", "cos phi", "power factor", "tu bu", "capacitor")
    )


def _is_vfd_ecm(ecm: Mapping[str, Any]) -> bool:
    if bool(ecm.get("is_vfd_ecm")):
        return True
    method = str(ecm.get("method", "")).strip().lower()
    if method == "vfd":
        return True
    text = normalize_label(ecm.get("name", ""))
    return any(token in text for token in ("bien tan", "vfd", "vsd", "inverter"))


def _infer_vfd_target_category(ecm: Mapping[str, Any]) -> str | None:
    explicit = str(ecm.get("asset_category") or ecm.get("category") or "").strip().lower()
    if explicit in {"motor", "chiller", "boiler", "compressor", "hvac", "lighting", "other"}:
        return explicit
    applies_to = str(ecm.get("applies_to", "")).strip().lower()
    if applies_to in _CATEGORY_FROM_SUBMETER:
        return _CATEGORY_FROM_SUBMETER[applies_to]
    text = normalize_label(ecm.get("name", ""))
    if "chiller" in text:
        return "chiller"
    if "khi nen" in text or "may nen" in text or "compressor" in text:
        return "compressor"
    if "hvac" in text or "ahu" in text:
        return "hvac"
    if any(token in text for token in ("bom", "quat", "dong co", "motor", "pump", "fan")):
        return "motor"
    return None


def _is_boiler_ecm(ecm: Mapping[str, Any]) -> bool:
    if _finite_float(ecm.get("boiler_efficiency_pct")) is not None:
        return True
    category = str(ecm.get("asset_category") or ecm.get("category") or "").strip().lower()
    if category == "boiler":
        return True
    text = normalize_label(ecm.get("name", ""))
    return any(token in text for token in ("lo hoi", "boiler", "steam"))


def _is_chiller_ecm(ecm: Mapping[str, Any]) -> bool:
    if _finite_float(ecm.get("chiller_kw_per_rt")) is not None:
        return True
    category = str(ecm.get("asset_category") or ecm.get("category") or "").strip().lower()
    applies_to = str(ecm.get("applies_to", "")).strip().lower()
    if category == "chiller" or applies_to == "kwh_chiller":
        return True
    text = normalize_label(ecm.get("name", ""))
    return "chiller" in text or "may lanh" in text


def _check_pf_capacitor(
    ecm: Mapping[str, Any], ctx: Mapping[str, Any]
) -> list[SanityCheckResult]:
    if not _is_pf_capacitor_ecm(ecm):
        return []
    pq = ctx.get("power_quality") if isinstance(ctx.get("power_quality"), Mapping) else {}
    mean_pf = _first_finite(
        ecm.get("mean_power_factor"),
        ctx.get("mean_power_factor"),
        pq.get("mean_power_factor"),
    )
    penalty_vnd = _first_finite(
        ecm.get("measured_penalty_vnd"),
        ctx.get("reactive_penalty_vnd"),
        pq.get("reactive_penalty_vnd"),
        ecm.get("saved_vnd"),
    )

    reasons: list[str] = []
    if mean_pf is not None and mean_pf >= PF_BLOCK_THRESHOLD:
        reasons.append(
            f"Hệ số công suất trung bình hiện đạt {mean_pf:.3f} (>= {PF_BLOCK_THRESHOLD:.2f})."
        )
    if penalty_vnd is not None and penalty_vnd <= 0.0:
        reasons.append("Chi phí phạt công suất phản kháng thực đo bằng 0 VNĐ.")

    if not reasons:
        return []
    return [
        SanityCheckResult(
            rule_id="RULE_PF_CAPACITOR",
            status=SanityStatus.BLOCKED,
            message="Loại trừ giải pháp tụ bù công suất phản kháng: " + " ".join(reasons),
            evidence={
                "mean_power_factor": mean_pf,
                "reactive_penalty_vnd": penalty_vnd,
                "threshold_pf": PF_BLOCK_THRESHOLD,
            },
        )
    ]


def _check_vfd_eligibility(
    ecm: Mapping[str, Any], ctx: Mapping[str, Any], assets: list[dict[str, Any]]
) -> list[SanityCheckResult]:
    if not _is_vfd_ecm(ecm):
        return []
    target_code = str(ecm.get("asset_code", "")).strip() or None
    target_cat = _infer_vfd_target_category(ecm)

    matched_assets: list[dict[str, Any]] = []
    if target_code:
        matched_assets = [
            item for item in assets if str(item.get("asset_code", "")).strip() == target_code
        ]
    elif target_cat:
        matched_assets = [
            item for item in assets if str(item.get("category", "")).strip().lower() == target_cat
        ]

    flags: list[SanityCheckResult] = []
    has_vfd_blocked = False
    if matched_assets:
        with_vfd = [item for item in matched_assets if bool(item.get("has_vfd"))]
        without_vfd = [item for item in matched_assets if not bool(item.get("has_vfd"))]
        if target_code and with_vfd:
            has_vfd_blocked = True
        elif not target_code and len(with_vfd) == len(matched_assets):
            has_vfd_blocked = True

        if has_vfd_blocked:
            codes = [str(item.get("asset_code", "")) for item in with_vfd]
            flags.append(
                SanityCheckResult(
                    rule_id="RULE_VFD_ELIGIBILITY",
                    status=SanityStatus.BLOCKED,
                    message=(
                        f"Loại trừ lắp biến tần: thiết bị mục tiêu ({', '.join(codes)}) đã có biến tần (has_vfd=True)."
                    ),
                    evidence={
                        "asset_code": target_code,
                        "category": target_cat,
                        "vfd_asset_codes": codes,
                    },
                )
            )
            return flags

        if without_vfd and with_vfd:
            vfd_codes = [str(item.get("asset_code", "")) for item in with_vfd]
            non_vfd_codes = [str(item.get("asset_code", "")) for item in without_vfd]
            flags.append(
                SanityCheckResult(
                    rule_id="RULE_VFD_ELIGIBILITY",
                    status=SanityStatus.WARNING,
                    message=(
                        f"Nhóm {target_cat} đã có thiết bị gắn VFD ({', '.join(vfd_codes)}); "
                        f"chỉ áp dụng cho các thiết bị chưa có VFD ({', '.join(non_vfd_codes)})."
                    ),
                    evidence={"vfd_asset_codes": vfd_codes, "eligible_asset_codes": non_vfd_codes},
                )
            )

    load_by_asset = ctx.get("load_factor_by_asset") if isinstance(ctx.get("load_factor_by_asset"), Mapping) else {}
    load_by_cat = ctx.get("load_factor_by_category") if isinstance(ctx.get("load_factor_by_category"), Mapping) else {}
    util = ctx.get("equipment_utilization") if isinstance(ctx.get("equipment_utilization"), Mapping) else {}
    load_factor_pct = _first_finite(
        ecm.get("load_factor_pct"),
        load_by_asset.get(target_code) if target_code else None,
        load_by_cat.get(target_cat) if target_cat else None,
        ctx.get("load_factor_pct"),
        ctx.get("overall_load_factor_pct"),
        util.get("overall_load_factor_pct"),
    )

    if load_factor_pct is not None and load_factor_pct > HIGH_LOAD_VFD_THRESHOLD_PCT:
        flags.append(
            SanityCheckResult(
                rule_id="RULE_VFD_ELIGIBILITY",
                status=SanityStatus.WARNING,
                message=(
                    f"Hệ số tải thực đo đạt {load_factor_pct:.1f}% (> {HIGH_LOAD_VFD_THRESHOLD_PCT:.0f}%): "
                    "biên độ tiết kiệm khi lắp VFD thấp, thời gian hoàn vốn có thể kéo dài."
                ),
                evidence={
                    "asset_code": target_code,
                    "category": target_cat,
                    "load_factor_pct": load_factor_pct,
                    "threshold_pct": HIGH_LOAD_VFD_THRESHOLD_PCT,
                },
            )
        )
    return flags


def _check_thermodynamic_bounds(
    ecm: Mapping[str, Any], ctx: Mapping[str, Any]
) -> list[SanityCheckResult]:
    eb = ctx.get("energy_balance") if isinstance(ctx.get("energy_balance"), Mapping) else {}
    flags: list[SanityCheckResult] = []

    if _is_boiler_ecm(ecm):
        boiler_eff = _first_finite(
            ecm.get("boiler_efficiency_pct"),
            ctx.get("boiler_efficiency_pct"),
            eb.get("boiler_efficiency_pct"),
        )
        condensing = bool(ecm.get("is_condensing_boiler", ctx.get("is_condensing_boiler", False)))
        if not condensing and boiler_eff is not None and boiler_eff > BOILER_MAX_NON_CONDENSING_EFF_PCT:
            flags.append(
                SanityCheckResult(
                    rule_id="RULE_THERMODYNAMIC_BOUNDS",
                    status=SanityStatus.WARNING,
                    message=(
                        f"Hiệu suất lò hơi đo được {boiler_eff:.2f}% (> {BOILER_MAX_NON_CONDENSING_EFF_PCT:.0f}% đối với lò không ngưng tụ): "
                        "nghi ngờ sai số đồng hồ nhiên liệu/lưu lượng hơi, cần hiệu chuẩn trước khi tin số tiết kiệm."
                    ),
                    evidence={
                        "boiler_efficiency_pct": boiler_eff,
                        "max_non_condensing_pct": BOILER_MAX_NON_CONDENSING_EFF_PCT,
                    },
                )
            )

    if _is_chiller_ecm(ecm):
        kw_per_rt = _first_finite(
            ecm.get("chiller_kw_per_rt"),
            ctx.get("chiller_kw_per_rt"),
            eb.get("chiller_kw_per_rt"),
        )
        if kw_per_rt is not None and kw_per_rt < CHILLER_MIN_KW_PER_RT:
            flags.append(
                SanityCheckResult(
                    rule_id="RULE_THERMODYNAMIC_BOUNDS",
                    status=SanityStatus.WARNING,
                    message=(
                        f"Suất tiêu hao Chiller đo được {kw_per_rt:.3f} kW/RT (< {CHILLER_MIN_KW_PER_RT:.2f} kW/RT): "
                        "nghi ngờ sai số công tơ điện hoặc cảm biến tải lạnh, cần kiểm tra hiệu chuẩn trước khi chốt tiết kiệm."
                    ),
                    evidence={
                        "chiller_kw_per_rt": kw_per_rt,
                        "min_kw_per_rt": CHILLER_MIN_KW_PER_RT,
                    },
                )
            )
    return flags


def _resolve_total_baseline_kwh(
    ecms: Sequence[Mapping[str, Any]], ctx: Mapping[str, Any]
) -> float | None:
    for key in ("total_baseline_kwh", "total_kwh_annual"):
        value = _finite_float(ctx.get(key))
        if value is not None and value > 0:
            return value

    for ecm in ecms:
        if str(ecm.get("applies_to", "")).strip().lower() == "kwh_total":
            base = _finite_float(ecm.get("base_kwh_annual"))
            if base is not None and base > 0:
                return base

    by_meter: dict[str, float] = {}
    for index, ecm in enumerate(ecms):
        base = _finite_float(ecm.get("base_kwh_annual"))
        if base is None or base <= 0:
            continue
        meter = str(ecm.get("applies_to") or f"__item_{index}").strip().lower()
        by_meter[meter] = max(by_meter.get(meter, 0.0), base)
    if by_meter:
        return sum(by_meter.values())
    return None


def evaluate_ecm_sanity_rules(
    ecm_candidates: Sequence[Mapping[str, Any]],
    context: Mapping[str, Any] | None = None,
) -> SanityEvaluationReport:
    """Chạy 4 nhóm luật kiểm định kỹ thuật tất định trên danh sách ECM và toàn danh mục."""
    ctx = context or {}
    raw_assets = ctx.get("equipment_assets") or ()
    assets = [_asset_to_dict(item) for item in raw_assets]

    item_statuses: list[SanityStatus] = []
    item_flags: list[list[SanityCheckResult]] = []
    non_blocked_saved_kwh = 0.0

    for ecm in ecm_candidates:
        flags: list[SanityCheckResult] = []
        flags.extend(_check_pf_capacitor(ecm, ctx))
        flags.extend(_check_vfd_eligibility(ecm, ctx, assets))
        flags.extend(_check_thermodynamic_bounds(ecm, ctx))
        status = worst_sanity_status([flag.status for flag in flags])
        item_flags.append(flags)
        item_statuses.append(status)
        if status != SanityStatus.BLOCKED:
            saved = _finite_float(ecm.get("saved_kwh"))
            if saved is not None and saved > 0:
                non_blocked_saved_kwh += saved

    portfolio_flags: list[SanityCheckResult] = []
    total_baseline_kwh = _resolve_total_baseline_kwh(ecm_candidates, ctx)
    cumulative_savings_pct: float | None = None
    if total_baseline_kwh is not None and total_baseline_kwh > 0:
        cumulative_savings_pct = (non_blocked_saved_kwh / total_baseline_kwh) * 100.0
        if cumulative_savings_pct > INTERACTIVE_SAVINGS_THRESHOLD_PCT:
            portfolio_flags.append(
                SanityCheckResult(
                    rule_id="RULE_INTERACTIVE_EFFECTS",
                    status=SanityStatus.WARNING,
                    message=(
                        f"Tổng tiết kiệm cộng dồn ({cumulative_savings_pct:.1f}%) vượt ngưỡng "
                        f"{INTERACTIVE_SAVINGS_THRESHOLD_PCT:.0f}% tiêu thụ cơ sở: cần hiệu chỉnh hiệu ứng tương tác (interactive effects) để tránh đếm trùng."
                    ),
                    evidence={
                        "non_blocked_saved_kwh": non_blocked_saved_kwh,
                        "total_baseline_kwh": total_baseline_kwh,
                        "cumulative_savings_pct": cumulative_savings_pct,
                        "threshold_pct": INTERACTIVE_SAVINGS_THRESHOLD_PCT,
                    },
                )
            )

    portfolio_status = worst_sanity_status(
        [*item_statuses, *(flag.status for flag in portfolio_flags)]
    )
    return SanityEvaluationReport(
        item_statuses=item_statuses,
        item_flags=item_flags,
        portfolio_flags=portfolio_flags,
        portfolio_status=portfolio_status,
        non_blocked_saved_kwh=non_blocked_saved_kwh,
        total_baseline_kwh=total_baseline_kwh,
        cumulative_savings_pct=cumulative_savings_pct,
    )
