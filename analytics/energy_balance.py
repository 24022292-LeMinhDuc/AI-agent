"""Cân bằng điện năng và nhiên liệu."""

from __future__ import annotations

from collections.abc import Mapping
from math import isfinite

import pandas as pd

from .utils import (
    GJ_PER_KWH,
    GJ_PER_TOE,
    KW_PER_REFRIGERATION_TON,
    _FUEL_NAMES,
    _audit_readings,
    _audit_warnings,
    _availability,
    _optional_number,
    _reading,
    finite_readings,
    normalize_label,
    submeter_columns,
)


def _chiller_performance(df: pd.DataFrame, energy: pd.DataFrame) -> dict[str, float | int] | None:
    """Tính hiệu suất từ điện và tải lạnh ghi trên cùng khoảng chạy."""
    if "kwh_chiller" not in energy or "cooling_load_rth" not in df:
        return None
    chiller_energy = energy["kwh_chiller"]
    cooling = finite_readings(df["cooling_load_rth"])
    paired = chiller_energy.gt(0) & cooling.gt(0)
    if not paired.any():
        return None

    kilowatt_hours = float(chiller_energy.loc[paired].sum())
    ton_hours = float(cooling.loc[paired].sum())
    return {
        "paired_rows": int(paired.sum()),
        "electricity_kwh": kilowatt_hours,
        "cooling_load_rth": ton_hours,
        "kw_per_rt": kilowatt_hours / ton_hours,
        "cop": KW_PER_REFRIGERATION_TON * ton_hours / kilowatt_hours,
    }


def _energy_amount(series: pd.Series) -> dict:
    gj = _optional_number(series.sum(min_count=1))
    return {"gj": gj, "toe": gj / GJ_PER_TOE if gj is not None else None, "rows": int(series.count())}


def energy_balance_analysis(df: pd.DataFrame, config: Mapping, fuel_type: str | None = None) -> dict:
    """Cân bằng năng lượng đầu vào theo NCV và tính hiệu suất trên số đo ghép cặp."""
    rows, energy, total, boundary, quality = _audit_readings(df)
    branches = energy[submeter_columns(energy.columns)]
    electric = _energy_amount(total * GJ_PER_KWH)
    # Chỉ phân bổ nhánh trong khoảng có công tơ biên, giữ phần dư riêng.
    subtotal = branches.sum(axis=1)
    excess = total.notna() & subtotal.gt(total + 1e-9)
    allocatable = total.notna() & ~excess
    allocation = branches.loc[allocatable].sum(min_count=1).dropna().mul(GJ_PER_KWH).to_dict()
    if electric["gj"] is not None:
        residual = electric["gj"] - sum(allocation.values())
        if residual > 1e-10 or not allocation:
            allocation["unallocated_electricity"] = max(0., residual)

    mass = _reading(rows, "boiler_fuel_kg")
    default = config.get("default_boiler_fuel", "biomass")
    if fuel_type is None and "fuel_type" in rows:
        names = rows["fuel_type"].astype("string").str.strip().replace("", pd.NA).fillna(default)
    else:
        names = pd.Series(fuel_type or default, index=rows.index, dtype="string")
    fuels = names.map(normalize_label).map(_FUEL_NAMES)
    properties = config.get("fuel_properties", {})
    heat = pd.Series(float("nan"), index=rows.index)
    fuel_rows = []
    for name, group in mass.groupby(fuels):
        prop = properties.get(name, {})
        ncv = prop.get("ncv_gj_per_kg")
        if not group.notna().any() or ncv is None or not isfinite(ncv) or ncv <= 0:
            continue
        gj = group * ncv
        heat.loc[group.index] = gj
        amount = _energy_amount(gj)
        factor = prop.get("co2_kg_per_gj")
        fuel_rows.append({
            "fuel_type": name, "kg": float(group.sum()), **amount, "ncv_gj_per_kg": ncv,
            "co2_kg_per_gj": factor,
            "combustion_co2_kg": amount["gj"] * factor if factor is not None else None,
        })
    unknown_mass = float(mass[heat.isna()].sum())
    enthalpy = config.get("steam_enthalpy_gj_per_t", 2.76)
    if not isfinite(enthalpy) or enthalpy <= 0:
        raise ValueError("Nhiệt hữu ích mỗi tấn hơi phải là số dương hữu hạn.")
    steam = _reading(rows, "steam_t") * enthalpy
    cooling = _reading(rows, "cooling_load_rth") * KW_PER_REFRIGERATION_TON * GJ_PER_KWH
    paired = heat.gt(0) & steam.notna()
    boiler = float(100 * steam[paired].sum() / heat[paired].sum()) if paired.any() else None
    chiller = _chiller_performance(rows, energy) or {}
    kw_rt = chiller.get("kw_per_rt")

    flows = [("electricity", key, value) for key, value in allocation.items()]
    flows.extend((row["fuel_type"], "boiler", row["gj"]) for row in fuel_rows)
    nodes = list(dict.fromkeys(node for source, target, _ in flows for node in (source, target)))
    links = [{"source": nodes.index(source), "target": nodes.index(target), "value": value}
             for source, target, value in flows if value > 0]
    uses = dict(allocation)
    if fuel_rows:
        uses["boiler"] = sum(row["gj"] for row in fuel_rows)
    input_gj = sum(uses.values()) if uses else None
    ranked = []
    cumulative = 0.
    for key, gj in sorted(uses.items(), key=lambda item: -item[1]):
        share = 100 * gj / input_gj if input_gj else None
        ranked.append({"use": key, "gj": gj, "toe": gj / GJ_PER_TOE, "share_pct": share,
                       "is_seu": gj > 0 and cumulative < 100 * config.get("seu_threshold", .8)})
        cumulative += share or 0
    available = input_gj is not None or steam.notna().any() or cooling.notna().any()
    warnings = _audit_warnings(quality)
    sections = {
        "boiler": _availability(boiler is not None, "Cần kg nhiên liệu có nhiệt trị và tấn hơi ở cùng khoảng đo."),
        "chiller": _availability(kw_rt is not None, "Cần điện chiller và tải lạnh RTh dương ở cùng khoảng đo."),
    }
    if unknown_mass:
        warnings.append(f"{unknown_mass:g} kg nhiên liệu chưa xác định được nhiệt trị.")
    if excess.any():
        warnings.append("Có khoảng tổng công tơ nhánh vượt công tơ tổng. Điện của khoảng này được giữ ở phần chưa phân bổ.")
    if boiler is not None and boiler > 100:
        warnings.append("Hiệu suất lò vượt 100%. Kiểm tra nhiệt trị, nhiệt hữu ích và ranh giới đo.")
    return {
        **_availability(available, " ".join(warnings) or "Thiếu số đo điện, nhiên liệu quy đổi được, hơi hoặc tải lạnh."),
        "total_input_gj": input_gj, "total_input_toe": input_gj / GJ_PER_TOE if input_gj is not None else None,
        "electricity": electric, "electricity_source": boundary, "fuels": fuel_rows,
        "unconverted_fuel_kg": unknown_mass, "overmetered_rows": int(excess.sum()),
        "electric_branches": {key: _energy_amount(branches[key] * GJ_PER_KWH) for key in branches},
        "outputs": {"steam": _energy_amount(steam), "cooling": _energy_amount(cooling)},
        "boiler_efficiency_pct": boiler, "boiler_paired_rows": int(paired.sum()), "steam_enthalpy_gj_per_t": enthalpy,
        "chiller_kw_per_rt": kw_rt, "chiller_cop": chiller.get("cop"), "chiller_paired_rows": chiller.get("paired_rows", 0),
        "chiller_rating": None if kw_rt is None else ("Tốt" if kw_rt < .70 else "Trung bình" if kw_rt <= .85 else "Kém"),
        "sankey_nodes": nodes, "sankey_links": links, "seu_breakdown": ranked,
        "default_boiler_fuel": default, "fuel_override": fuel_type, "seu_threshold": config.get("seu_threshold", .8),
        "warnings": warnings, "interval_quality": quality, "sections": sections,
    }
