"""Ước tính hiệu quả và tài chính của cơ hội tiết kiệm."""

from __future__ import annotations

import itertools
import sqlite3
from collections.abc import Mapping, Sequence
from math import isfinite
from typing import Any

import numpy as np
import pandas as pd
from scipy.optimize import brentq

import db
from project_config import config_number

from .assets import analyze_equipment_utilization
from .energy_balance import energy_balance_analysis
from .sanity_rules import SanityStatus, evaluate_ecm_sanity_rules, worst_sanity_status
from .utils import (
    GJ_PER_KWH,
    _FUEL_NAMES,
    _reading,
    finite_readings,
    normalize_label,
    reporting_timestamps,
    resolve_measurement_rows,
    submeter_columns,
    total_meter_columns,
)
from .tariff_pq import (
    _row_prices,
    _tariff_weights,
    _weighted_price,
    tariff_and_power_quality_analysis,
)


def opportunity(
    name: str,
    base_kwh: float | None,
    saving_pct: float,
    tariff: float | None,
    capex: float,
    emission_factor: float | None,
) -> dict[str, object]:
    """Ước tính tiết kiệm năng lượng, chi phí, phát thải và hoàn vốn."""
    assumptions = {"Vốn đầu tư": capex}
    if tariff is not None:
        assumptions["Giá điện"] = tariff
    if base_kwh is not None:
        assumptions["Điện năng cơ sở"] = base_kwh
    if emission_factor is not None:
        assumptions["Hệ số phát thải"] = emission_factor
    for label, value in assumptions.items():
        if isinstance(value, bool) or not isfinite(value) or value < 0:
            raise ValueError(f"{label} phải là số hữu hạn không âm.")
    if not 0 <= saving_pct <= 1:
        raise ValueError("Tỷ lệ tiết kiệm phải nằm trong khoảng từ 0 đến 1.")

    saved_kwh = float(base_kwh * saving_pct) if base_kwh is not None else None
    saved_vnd = float(saved_kwh * tariff) if saved_kwh is not None and tariff is not None else None
    co2_tonnes = (
        float(saved_kwh * emission_factor / 1000)
        if emission_factor is not None and saved_kwh is not None
        else None
    )
    roi_pct = float(saved_vnd / capex * 100) if saved_vnd is not None and capex > 0 else None
    payback_months = (
        float(capex / saved_vnd * 12) if saved_vnd is not None and saved_vnd > 0 else None
    )

    emission_assumption = (
        "chưa có hệ số phát thải"
        if emission_factor is None
        else f"hệ số phát thải {emission_factor:g} kg/kWh"
    )
    price_note = f"giá điện {tariff:,.0f} VND/kWh" if tariff is not None else "thiếu đơn giá cho điện quan sát"
    assumption = (
        f"GIẢ ĐỊNH - cần kiểm chứng: {name}; tỷ lệ tiết kiệm {saving_pct:.1%}; "
        f"{price_note}; vốn đầu tư {capex:,.0f} VND; "
        f"{emission_assumption}. Tiết kiệm tiền là ước tính mỗi năm; "
        "ROI (%) = tiết kiệm tiền năm / vốn đầu tư × 100; "
        "hoàn vốn (tháng) = vốn đầu tư / tiết kiệm tiền năm × 12."
    )

    return {
        "name": name,
        "saved_kwh": saved_kwh,
        "saved_vnd": saved_vnd,
        "co2_tonnes": co2_tonnes,
        "roi_pct": roi_pct,
        "payback_months": payback_months,
        "assumption": assumption,
    }


def _cash_flow_irr(cash_flows: list[float]) -> float | None:
    """Tìm IRR duy nhất của dòng tiền đầu tư có đúng một lần đổi dấu."""
    nonzero = [flow for flow in cash_flows if flow]
    if not nonzero or cash_flows[0] >= 0 or nonzero[-1] <= 0:
        return None
    if any(left > 0 > right for left, right in itertools.pairwise(nonzero)):
        return None
    # Tìm nghiệm trên (0, 1] bằng hệ số chiết khấu hoặc hệ số tăng trưởng.
    # Hai dạng đa thức tương đương tránh chia cho (1+r)^n khi r gần -1.
    positive_rate = sum(cash_flows) > 0
    last_payment = max(i for i, flow in enumerate(cash_flows) if flow)
    payments = cash_flows[:last_payment + 1]
    coefficients = payments if positive_rate else payments[::-1]
    root = brentq(np.polynomial.polynomial.polyval, 0.0, 1.0, args=(coefficients,),
                  xtol=np.finfo(float).tiny, maxiter=1024)
    if positive_rate and root <= 0:
        return None
    return (1 / root if positive_rate else root) - 1


def evaluate_ecm_financials(
    opportunity: dict, financial_assumptions: dict, ghg_assumptions: dict, *,
    fuel_properties: Mapping | None = None,
) -> dict:
    """Ước tính dòng tiền và phát thải. annual_kwh là điện tiết kiệm đã quy năm."""
    lifetime = opportunity.get("lifetime_years")
    if lifetime is None:
        lifetime = financial_assumptions.get("default_lifetime_years", 10)
    if type(lifetime) is not int or lifetime < 1:
        raise ValueError("Tuổi thọ phải là số năm nguyên dương.")
    discount = financial_assumptions.get("discount_rate", 0.10)
    escalation = financial_assumptions.get("energy_escalation_rate", 0.03)
    if any(not isfinite(rate) or rate <= -1 for rate in (discount, escalation)):
        raise ValueError("Tỷ lệ chiết khấu và tăng giá phải hữu hạn và lớn hơn -100%.")

    kwh = opportunity.get("kwh_total", 0)
    fraction = opportunity.get("saving_pct", 0)
    annual_kwh = opportunity.get("annual_kwh")
    method = "direct"
    if not 0 <= fraction <= 1:
        raise ValueError("Tỷ lệ tiết kiệm phải từ 0 đến 1.")
    if annual_kwh is None:
        days = opportunity.get("coverage_days", 365)
        if not isfinite(days) or days <= 0:
            raise ValueError("Cần số ngày có số đo dương để quy đổi năm.")
        annual_kwh = kwh * fraction
        if days < 330:
            annual_kwh *= 365 / days
            method = "extrapolated_warning"

    price = opportunity.get("tariff_vnd_per_kwh", 0)
    capex = opportunity.get("capex_vnd", 0)
    opex = opportunity.get("annual_opex_vnd")
    if opex is None:
        opex = capex * financial_assumptions.get("default_opex_pct_of_capex", 0.02)
    mass = opportunity.get("boiler_fuel_kg", 0)
    irec = ghg_assumptions.get("irec_kwh", 0)
    if any(not isfinite(x) or x < 0 for x in (kwh, annual_kwh, price, capex, opex, mass, irec)):
        raise ValueError("Điện, nhiên liệu, giá và chi phí phải hữu hạn và không âm.")
    renewable = ghg_assumptions.get("renewable_electricity_share_pct", 0) / 100
    if not 0 <= renewable <= 1:
        raise ValueError("Tỷ lệ điện tái tạo phải từ 0 đến 100%.")
    grid = ghg_assumptions.get("default_grid_ef_kgco2e_per_kwh")
    if grid is not None and (not isfinite(grid) or grid < 0):
        raise ValueError("Hệ số phát thải lưới phải hữu hạn và không âm.")

    carrier = opportunity.get("energy_carrier") or "electricity"
    fuel = opportunity.get("fuel_type") or (carrier if carrier != "electricity" else None)
    scope1 = biogenic = 0.0
    avoided_factor = grid
    if mass or carrier != "electricity":
        name = _FUEL_NAMES.get(normalize_label(fuel))
        properties = (fuel_properties or ghg_assumptions.get("fuel_properties", {})).get(name, {})
        ncv, co2 = properties.get("ncv_gj_per_kg"), properties.get("co2_kg_per_gj")
        if ncv is None or co2 is None or not isfinite(ncv) or not isfinite(co2) or ncv <= 0 or co2 < 0:
            raise ValueError("Cần fuel_type, nhiệt trị và hệ số CO₂ trong fuel_properties cho nhiên liệu.")
        combustion = mass * ncv * co2 / 1000
        if name == "biomass":
            biogenic = combustion
        else:
            scope1 = combustion
        if carrier != "electricity":
            avoided_factor = 0.0 if name == "biomass" else co2 * GJ_PER_KWH
    avoided = annual_kwh * avoided_factor / 1000 if avoided_factor is not None else None
    residual_kwh = max(0.0, kwh * (1 - renewable) - irec)
    scope2_loc = kwh * grid / 1000 if grid is not None else (None if kwh else 0.0)
    scope2_mkt = residual_kwh * grid / 1000 if grid is not None else (None if residual_kwh else 0.0)

    annual_savings = annual_kwh * price
    cash_flows = [-capex]
    cumulative = discounted = -capex
    simple_payback = discounted_payback = None
    pv_benefits = 0.0
    pv_costs = capex
    for year in range(1, lifetime + 1):
        benefit = annual_savings * (1 + escalation) ** (year - 1)
        factor = (1 + discount) ** -year
        net = benefit - opex
        cash_flows.append(net)
        pv_benefits += benefit * factor
        pv_costs += opex * factor
        cumulative += net
        discounted += net * factor
        if simple_payback is None and cumulative >= 0:
            simple_payback = year
        if discounted_payback is None and discounted >= 0:
            discounted_payback = year
    npv = pv_benefits - pv_costs
    irr = _cash_flow_irr(cash_flows)
    return {
        **opportunity, "annual_kwh_saved": annual_kwh, "annual_cost_saved_vnd": annual_savings,
        "annual_co2_saved_t": avoided, "annualization_method": method,
        "simple_payback_years": simple_payback, "discounted_payback_years": discounted_payback,
        "npv_vnd": npv, "irr_pct": 100 * irr if irr is not None else None,
        "sir": pv_benefits / pv_costs if pv_costs else None,
        "mac_vnd_per_tco2e": -npv / (avoided * lifetime) if avoided else None,
        "ghg_scope1_tco2e": scope1, "biogenic_co2_t": biogenic,
        "ghg_scope2_location_tco2e": scope2_loc, "ghg_scope2_market_tco2e": scope2_mkt,
        "total_emissions_tco2e": scope1 + scope2_loc if scope2_loc is not None else None,
    }


def _calculated_result(
    name: str,
    method: str,
    base_kwh_annual: float | None,
    saved_kwh: float | None,
    saved_vnd: float | None,
    capex: float,
    emission_factor: float | None,
    observed_days: int,
    note: str,
    **details: object,
) -> dict[str, object]:
    co2_tonnes = (
        saved_kwh * emission_factor / 1000
        if saved_kwh is not None and emission_factor is not None
        else None
    )
    return {
        "name": name,
        "method": method,
        "estimation_method": "measured",
        "measurement_status": "measured" if saved_vnd is not None else "unavailable",
        "base_kwh_annual": base_kwh_annual,
        "saved_kwh": saved_kwh,
        "saved_vnd": saved_vnd,
        "annual_cost_saved_vnd": saved_vnd,
        "co2_tonnes": co2_tonnes,
        "roi_pct": saved_vnd / capex * 100 if saved_vnd is not None and capex > 0 else None,
        "payback_months": capex / saved_vnd * 12 if saved_vnd is not None and saved_vnd > 0 else None,
        "capex_vnd": capex,
        "observed_days": observed_days,
        "assumption": f"Ước lượng measured từ dữ liệu đo. {note}",
        **details,
    }


def _annualized_energy(
    df: pd.DataFrame, applies_to: str, days: pd.Series | None
) -> tuple[float | None, int, pd.Series | None]:
    if days is None or applies_to not in df:
        return None, 0, None
    consumption = finite_readings(df[applies_to])
    valid = days.notna() & consumption.ge(0)
    observed_days = int(days.loc[valid].nunique())
    if not observed_days:
        return None, 0, consumption
    return float(consumption.loc[valid].sum() / observed_days * 365), observed_days, consumption


def _tou_shift_opportunity(
    df: pd.DataFrame,
    item: Mapping[str, object],
    days: pd.Series | None,
    tariff: float | Mapping[str, float],
    emission_factor: float | None,
    capex: float,
) -> dict[str, object]:
    name, applies_to = str(item["name"]), str(item.get("applies_to", "kwh_total"))
    fraction = config_number(item.get("shiftable_peak_fraction", 0.10), "shiftable_peak_fraction")
    if not 0 <= fraction <= 1:
        raise ValueError("shiftable_peak_fraction phải nằm trong khoảng từ 0 đến 1.")
    base, observed_days, consumption = _annualized_energy(df, applies_to, days)
    unavailable = "Cần kWh theo mốc thời gian và nhãn cao điểm/thấp điểm có thể ghép cặp."
    if days is None or consumption is None or not isinstance(tariff, Mapping):
        return _calculated_result(
            name, "tou_shift", base, None, None, capex, emission_factor, observed_days,
            unavailable, applies_to=applies_to,
        )
    peak_rate = tariff.get("peak")
    off_peak_rate = tariff.get("off_peak")
    peak_rate = float(peak_rate) if isinstance(peak_rate, (int, float)) and not isinstance(peak_rate, bool) else None
    off_peak_rate = float(off_peak_rate) if isinstance(off_peak_rate, (int, float)) and not isinstance(off_peak_rate, bool) else None
    weights = _tariff_weights(df)
    valid = days.notna() & consumption.ge(0) & weights.notna().any(axis=1)
    observed = int(days.loc[valid].nunique())
    period_kwh = {
        period: float((consumption.loc[valid] * weights.loc[valid, period]).sum())
        for period in ("peak", "normal", "off_peak")
    }
    if observed <= 0 or peak_rate is None or off_peak_rate is None:
        return _calculated_result(
            name, "tou_shift", base, None, None, capex, emission_factor, observed,
            "Thiếu ngày có nhãn TOU hợp lệ hoặc thiếu giá peak/off_peak.",
            applies_to=applies_to,
        )
    peak_annual = period_kwh["peak"] / observed * 365
    off_peak_annual = period_kwh["off_peak"] / observed * 365
    shiftable_kwh = peak_annual * fraction
    saved_vnd = shiftable_kwh * max(0.0, peak_rate - off_peak_rate)
    total_known = sum(period_kwh.values())
    peak_share = period_kwh["peak"] / total_known * 100 if total_known > 0 else None
    return _calculated_result(
        name,
        "tou_shift",
        base,
        0.0,
        saved_vnd,
        capex,
        emission_factor,
        observed,
        (
            f"Dịch {fraction:.1%} điện cao điểm đo được (tỷ trọng cao điểm {peak_share:.1f}%); "
            f"tiết kiệm = kWh dịch chuyển × chênh lệch giá peak/off_peak. "
            f"Quy đổi từ {observed} ngày quan sát lên 365 ngày."
            if peak_share is not None
            else "Không có điện TOU dương để tính dịch chuyển."
        ),
        applies_to=applies_to,
        peak_share_pct=peak_share,
        peak_kwh_annual=peak_annual,
        off_peak_kwh_annual=off_peak_annual,
        shifted_kwh_annual=shiftable_kwh,
        shiftable_peak_fraction=fraction,
        tariff_savings_vnd_annual=saved_vnd,
    )


def _idle_load_opportunity(
    df: pd.DataFrame,
    item: Mapping[str, object],
    days: pd.Series | None,
    tariff: float | Mapping[str, float],
    emission_factor: float | None,
    capex: float,
) -> dict[str, object]:
    name, applies_to = str(item["name"]), str(item.get("applies_to", "kwh_compressed_air"))
    recoverable = config_number(
        item.get("recoverable_idle_load_fraction", 0.50), "recoverable_idle_load_fraction"
    )
    if not 0 <= recoverable <= 1:
        raise ValueError("recoverable_idle_load_fraction phải nằm trong khoảng từ 0 đến 1.")
    if days is None or applies_to not in df or "operating_hours" not in df or "timestamp" not in df:
        return _calculated_result(
            name, "idle_load", None, None, None, capex, emission_factor, 0,
            "Cần timestamp, operating_hours và cột điện áp dụng.", applies_to=applies_to,
        )
    energy = finite_readings(df[applies_to])
    operating = finite_readings(df["operating_hours"])
    valid = days.notna() & energy.ge(0) & operating.notna()
    idle = valid & operating.eq(0)
    observed_days = int(days.loc[valid].nunique())
    idle_days = int(days.loc[idle].nunique())
    timestamps = reporting_timestamps(df["timestamp"])
    unique_times = timestamps.loc[valid].drop_duplicates().sort_values()
    intervals = unique_times.diff().dropna().dt.total_seconds().div(3600)
    step_hours = float(intervals.median()) if not intervals.empty else None
    if step_hours is None or not 0 < step_hours <= 24:
        return _calculated_result(
            name, "idle_load", None, None, None, capex, emission_factor, observed_days,
            "Không suy ra được thời lượng khoảng đo để đổi kWh thành công suất idle.",
            applies_to=applies_to,
        )
    all_rows, idle_rows = int(valid.sum()), int(idle.sum())
    idle_kwh = float(energy.loc[idle].sum())
    idle_hours = idle_rows * step_hours
    observed_hours = all_rows * step_hours
    mean_idle_kw = idle_kwh / idle_hours if idle_hours > 0 else 0.0
    idle_share = idle_hours / observed_hours if observed_hours > 0 else 0.0
    idle_kwh_annual = mean_idle_kw * idle_share * 8760
    saved_kwh = idle_kwh_annual * recoverable
    base_kwh_annual = idle_kwh_annual

    weights = _tariff_weights(df)
    row_rates = _row_prices(weights, tariff)
    if not isinstance(tariff, Mapping):
        row_rates = pd.Series(float(tariff), index=df.index, dtype=float)
    idle_cost = (energy.loc[idle] * row_rates.loc[idle]).sum(min_count=1)
    average_idle_price = float(idle_cost / idle_kwh) if idle_kwh > 0 and pd.notna(idle_cost) else None
    saved_vnd = saved_kwh * average_idle_price if average_idle_price is not None else None
    return _calculated_result(
        name,
        "idle_load",
        base_kwh_annual,
        saved_kwh,
        saved_vnd,
        capex,
        emission_factor,
        observed_days,
        (
            f"Công suất idle trung bình đo được {mean_idle_kw:.3f} kW trong {idle_days} ngày có "
            f"operating_hours = 0; mức có thể khắc phục {recoverable:.1%}. Quy đổi theo tỷ lệ "
            f"khoảng dừng quan sát và nhân 8.760 giờ/năm."
        ),
        applies_to=applies_to,
        measured_idle_kw=mean_idle_kw,
        idle_days=idle_days,
        idle_share_pct=idle_share * 100,
        recoverable_idle_load_fraction=recoverable,
    )


def _power_factor_opportunity(
    df: pd.DataFrame,
    item: Mapping[str, object],
    days: pd.Series | None,
    tariff: float | Mapping[str, float],
    emission_factor: float | None,
    capex: float,
    config: Mapping[str, object],
) -> dict[str, object]:
    name, applies_to = str(item["name"]), str(item.get("applies_to", "kwh_total"))
    if "power_factor" not in df or days is None:
        return _calculated_result(
            name, "power_factor_penalty", None, None, None, capex, emission_factor, 0,
            "Cần cos φ đo được cùng timestamp và điện năng có đơn giá.", applies_to=applies_to,
        )
    pq_config = {
        "tariff_vnd_per_kwh": tariff,
        "power_factor_penalty": config.get("power_factor_penalty", {}),
    }
    analysis = tariff_and_power_quality_analysis(df, pq_config)
    penalty = analysis.get("reactive_penalty_vnd")
    pf = finite_readings(df["power_factor"])
    eligible = days.notna() & pf.gt(0) & pf.le(1)
    observed_days = int(days.loc[eligible].nunique())
    base, _, _ = _annualized_energy(df, applies_to, days)
    if penalty is None or observed_days <= 0:
        return _calculated_result(
            name, "power_factor_penalty", base, None, None, capex, emission_factor, observed_days,
            "Chưa đủ cos φ, kWh và giá điện ghép cặp để định lượng tiền phạt.",
            applies_to=applies_to,
            min_pf=analysis.get("min_pf", 0.9),
            low_pf_records=analysis.get("low_pf_records"),
        )
    annual_penalty = float(penalty) / observed_days * 365
    target = float(analysis.get("min_pf", 0.9))
    return _calculated_result(
        name,
        "power_factor_penalty",
        base,
        0.0,
        annual_penalty,
        capex,
        emission_factor,
        observed_days,
        (
            f"Tiền phạt cos φ đo được trong {observed_days} ngày được quy đổi lên năm; "
            f"chỉ tính các khoảng cos φ dưới ngưỡng {target:.2f}."
        ),
        applies_to=applies_to,
        min_pf=target,
        low_pf_records=analysis.get("low_pf_records"),
        measured_penalty_vnd=float(penalty),
    )

def _build_sanity_context(
    df: pd.DataFrame,
    days: pd.Series | None,
    project_config: Mapping[str, object],
    *,
    project_id: str | None = None,
    equipment_assets: Sequence[Mapping[str, Any]] | None = None,
    sanity_context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Thu thập dữ liệu ngữ cảnh thực đo và danh mục thiết bị để chạy Sanity Rules."""
    context: dict[str, Any] = {}
    if equipment_assets is not None:
        context["equipment_assets"] = list(equipment_assets)
    elif isinstance(project_id, str) and project_id.strip():
        try:
            context["equipment_assets"] = db.list_equipment_assets(project_id)
        except (db.StorageError, sqlite3.Error, ValueError):
            context["equipment_assets"] = []

    if "power_factor" in df.columns:
        pf = finite_readings(df["power_factor"])
        valid_pf = pf.loc[pf.gt(0) & pf.le(1)]
        if not valid_pf.empty:
            context["mean_power_factor"] = float(valid_pf.mean())

    has_boiler_cols = "boiler_fuel_kg" in df.columns and "steam_t" in df.columns
    has_chiller_cols = "kwh_chiller" in df.columns and "cooling_load_rth" in df.columns
    if has_boiler_cols or has_chiller_cols:
        try:
            eb = energy_balance_analysis(df, project_config)
            if eb.get("boiler_efficiency_pct") is not None:
                context["boiler_efficiency_pct"] = eb["boiler_efficiency_pct"]
            if eb.get("chiller_kw_per_rt") is not None:
                context["chiller_kw_per_rt"] = eb["chiller_kw_per_rt"]
        except (ValueError, TypeError, KeyError):
            pass

    if context.get("equipment_assets"):
        try:
            util = analyze_equipment_utilization(df, context["equipment_assets"])
            if util.get("status") == "ok":
                context["overall_load_factor_pct"] = util.get("overall_load_factor_pct")
        except (ValueError, TypeError, KeyError):
            pass
        load_by_category: dict[str, float] = {}
        categories = {
            str(asset.get("category", "")).strip().lower()
            for asset in context["equipment_assets"]
            if isinstance(asset, Mapping) and asset.get("category")
        }
        for cat in sorted(categories):
            try:
                cat_util = analyze_equipment_utilization(df, context["equipment_assets"], category=cat)
            except (ValueError, TypeError, KeyError):
                continue
            if (
                cat_util.get("status") == "ok"
                and cat_util.get("measurement_scope") == "category_submeter"
                and cat_util.get("overall_load_factor_pct") is not None
            ):
                load_by_category[cat] = float(cat_util["overall_load_factor_pct"])
        if load_by_category:
            context["load_factor_by_category"] = load_by_category

    if days is not None:
        kwh_cols = [str(col) for col in df.columns if str(col).startswith("kwh_")]
        boundary = total_meter_columns(df, kwh_cols)
        if boundary:
            total_series = df.loc[:, boundary].apply(finite_readings).sum(axis=1, min_count=len(boundary))
            valid_total = days.notna() & total_series.ge(0)
            obs_days = int(days.loc[valid_total].nunique())
            if obs_days > 0:
                context["total_baseline_kwh"] = float(
                    total_series.loc[valid_total].sum() / obs_days * 365
                )

    if sanity_context:
        context.update(sanity_context)
    return context


def summarize_opportunity_portfolio(
    opportunities: Sequence[Mapping[str, Any]],
    *,
    total_baseline_kwh: float | None = None,
) -> dict[str, Any]:
    """Tổng hợp tiết kiệm và NPV danh mục, loại trừ các ECM có sanity_status == BLOCKED."""
    portfolio_flags: list[dict[str, Any]] = []
    seen_rules: set[str] = set()
    for item in opportunities:
        for raw_flag in item.get("portfolio_sanity_flags") or ():
            if isinstance(raw_flag, Mapping):
                rule_id = str(raw_flag.get("rule_id", ""))
                if rule_id not in seen_rules:
                    seen_rules.add(rule_id)
                    portfolio_flags.append(dict(raw_flag))

    has_precomputed_portfolio_flags = any("portfolio_sanity_flags" in item for item in opportunities)
    if (total_baseline_kwh is not None or not has_precomputed_portfolio_flags) and opportunities:
        report = evaluate_ecm_sanity_rules(
            opportunities,
            {"total_baseline_kwh": total_baseline_kwh} if total_baseline_kwh is not None else None,
        )
        portfolio_flags = [flag.to_dict() for flag in report.portfolio_flags]

    saved_kwh_values: list[float] = []
    saved_vnd_values: list[float] = []
    npv_values: list[float] = []
    has_any_npv = False
    blocked_names: list[str] = []
    counts = {"PASS": 0, "WARNING": 0, "BLOCKED": 0}
    item_statuses: list[SanityStatus] = []

    for item in opportunities:
        status = str(item.get("sanity_status", SanityStatus.PASS.value)).upper()
        if status not in counts:
            status = SanityStatus.PASS.value
        counts[status] += 1
        item_statuses.append(SanityStatus(status))
        npv_val = item.get("npv_vnd")
        is_valid_npv = isinstance(npv_val, (int, float)) and not isinstance(npv_val, bool) and isfinite(npv_val)
        if is_valid_npv:
            has_any_npv = True
        if status == SanityStatus.BLOCKED.value:
            blocked_names.append(str(item.get("name", "")))
            continue

        saved_kwh = item.get("saved_kwh")
        if isinstance(saved_kwh, (int, float)) and not isinstance(saved_kwh, bool) and isfinite(saved_kwh):
            saved_kwh_values.append(float(saved_kwh))
        saved_vnd = item.get("saved_vnd", item.get("annual_cost_saved_vnd"))
        if isinstance(saved_vnd, (int, float)) and not isinstance(saved_vnd, bool) and isfinite(saved_vnd):
            saved_vnd_values.append(float(saved_vnd))
        if is_valid_npv:
            npv_values.append(float(npv_val))

    portfolio_statuses = [
        *item_statuses,
        *(
            SanityStatus(str(flag.get("status", "PASS")))
            for flag in portfolio_flags
            if str(flag.get("status", "PASS")) in {s.value for s in SanityStatus}
        ),
    ]
    recommended_npv = (
        sum(npv_values)
        if npv_values
        else (0.0 if has_any_npv else None)
    )
    return {
        "recommended_saved_kwh": sum(saved_kwh_values) if saved_kwh_values else 0.0,
        "recommended_saved_vnd": sum(saved_vnd_values) if saved_vnd_values else 0.0,
        "recommended_npv_vnd": recommended_npv,
        "pass_count": counts["PASS"],
        "warning_count": counts["WARNING"],
        "blocked_count": counts["BLOCKED"],
        "excluded_blocked_names": blocked_names,
        "portfolio_sanity_flags": portfolio_flags,
        "portfolio_sanity_status": worst_sanity_status(portfolio_statuses).value,
    }


def list_opportunities(
    df: pd.DataFrame,
    opportunities: Sequence[Mapping[str, object]],
    tariff: float | Mapping[str, float],
    emission_factor: float | None,
    *,
    config: Mapping[str, object] | None = None,
    project_id: str | None = None,
    equipment_assets: Sequence[Mapping[str, Any]] | None = None,
    sanity_context: Mapping[str, Any] | None = None,
) -> list[dict[str, object]]:
    """Tính cơ hội đo trực tiếp và giữ saving_pct cho cải tạo đặc thù.

    Được thiết kế để chịu lỗi khi:
    • Không có cột ``timestamp``.
    • ``applies_to`` không tồn tại trong DataFrame.
    • Không có ngày hợp lệ (``observed_days == 0``).
    • ``row_rates`` tồn tại nhưng ``days`` là ``None``.
    """
    # Chuẩn hoá các hàng đo lường và giữ thông tin chất lượng (không thay đổi nội dung hiện tại)
    df, _ = resolve_measurement_rows(df)

    # 1️⃣ Xác định ngày báo cáo – nếu không có cột timestamp thì để None
    days = (
        reporting_timestamps(df["timestamp"]).dt.normalize()
        if "timestamp" in df.columns
        else None
    )

    # 2️⃣ Giá điện theo khung tarif – chỉ tính khi tariff là mapping và có dữ liệu thời gian hợp lệ
    row_rates = (
        _row_prices(_tariff_weights(df), tariff)
        if isinstance(tariff, Mapping)
        else None
    )

    project_config = config or {}
    results: list[dict[str, object]] = []
    for item in opportunities:
        name = str(item["name"])
        applies_to = str(item.get("applies_to", "kwh_total"))
        capex = config_number(item["capex_vnd"], "capex_vnd")
        method = str(item.get("method", "assumed"))

        if method == "tou_shift":
            result = _tou_shift_opportunity(df, item, days, tariff, emission_factor, capex)
        elif method == "idle_load":
            result = _idle_load_opportunity(df, item, days, tariff, emission_factor, capex)
        elif method == "power_factor_penalty":
            result = _power_factor_opportunity(
                df, item, days, tariff, emission_factor, capex, project_config
            )
        elif method != "assumed":
            raise ValueError(f"Phương pháp cơ hội không được hỗ trợ: {method}.")
        else:
            saving_pct = config_number(item["saving_pct"], "saving_pct")

            base_kwh_annual = None
            observed_days = 0
            # ------------------------------------------------------------
            # Kiểm tra cột ``applies_to`` tồn tại
            # ------------------------------------------------------------
            if applies_to not in df.columns:
                annualization_note = f"Không tìm thấy cột {applies_to} trong dữ liệu."
            # Kiểm tra có ngày đo lường để quy đổi
            elif days is None:
                annualization_note = "Cần thời gian đo để quy đổi tiêu thụ năm."
            else:
                consumption = finite_readings(df[applies_to])
                # Chỉ giữ các dòng có ngày hợp lệ và tiêu thụ >= 0
                valid_rows = days.notna() & consumption.ge(0)
                observed_days = int(days.loc[valid_rows].nunique())
                if observed_days:
                    # Tính tiêu thụ trung bình trên năm
                    base_kwh_annual = float(
                        consumption.loc[valid_rows].sum() / observed_days * 365
                    )
                    annualization_note = (
                        f"Quy đổi bình quân {observed_days} ngày có số đo lên 365 ngày, "
                        "giả định số đo trong từng ngày đầy đủ và các ngày đại diện cho cả năm."
                    )
                else:
                    annualization_note = "Không có số đo kèm ngày hợp lệ để ước tính mức tiêu thụ năm."

            # ------------------------------------------------------------
            # Tính giá điện (tariff) – an toàn khi days None
            # ------------------------------------------------------------
            if row_rates is None:
                price = None if isinstance(tariff, Mapping) else tariff
            elif days is None:
                price = None
            else:
                price = _weighted_price(_reading(df, applies_to).where(days.notna()), row_rates)

            # ------------------------------------------------------------
            # Xây dựng kết quả cho cơ hội
            # ------------------------------------------------------------
            result = opportunity(
                name=name,
                base_kwh=base_kwh_annual,
                saving_pct=saving_pct,
                tariff=price,
                capex=capex,
                emission_factor=emission_factor,
            )
            # Thêm các trường bổ sung để UI hiển thị
            result["applies_to"] = applies_to
            result["base_kwh_annual"] = base_kwh_annual
            result["capex_vnd"] = capex
            result["observed_days"] = observed_days
            result["assumption"] = f"{result['assumption']} {annualization_note}"
            result["method"] = "assumed"
            result["estimation_method"] = "assumed"
            result["measurement_status"] = "assumed"
            result["saving_pct_assumption"] = saving_pct

        for meta_key in (
            "asset_code",
            "category",
            "asset_category",
            "is_vfd_ecm",
            "is_condensing_boiler",
            "lifetime_years",
        ):
            if meta_key in item and meta_key not in result:
                result[meta_key] = item[meta_key]
        results.append(result)

    context = _build_sanity_context(
        df,
        days,
        project_config,
        project_id=project_id,
        equipment_assets=equipment_assets,
        sanity_context=sanity_context,
    )
    sanity_report = evaluate_ecm_sanity_rules(results, context)
    serialized_portfolio_flags = [flag.to_dict() for flag in sanity_report.portfolio_flags]
    for item, status, flags in zip(
        results, sanity_report.item_statuses, sanity_report.item_flags, strict=True
    ):
        item["sanity_status"] = status.value
        item["sanity_flags"] = [flag.to_dict() for flag in flags]
        item["portfolio_sanity_flags"] = serialized_portfolio_flags
    return results


def evaluate_ecm_portfolio(
    df: pd.DataFrame,
    opportunities: Sequence[Mapping[str, object]],
    tariff: float | Mapping[str, float],
    emission_factor: float | None,
    *,
    config: Mapping[str, object] | None = None,
    project_id: str | None = None,
    equipment_assets: Sequence[Mapping[str, Any]] | None = None,
    sanity_context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Đánh giá đầy đủ danh mục ECM kèm kiểm định kỹ thuật và tổng hợp loại trừ ECM BLOCKED."""
    items = list_opportunities(
        df,
        opportunities,
        tariff,
        emission_factor,
        config=config,
        project_id=project_id,
        equipment_assets=equipment_assets,
        sanity_context=sanity_context,
    )
    return {
        "opportunities": items,
        **summarize_opportunity_portfolio(items),
    }


# Giữ điểm vào đã có cho các script dùng tên này.
calculate_sample_opportunities = list_opportunities
