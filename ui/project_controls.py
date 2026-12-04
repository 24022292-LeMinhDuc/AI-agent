"""Project selection and per-project analysis settings."""

from __future__ import annotations

import json
import uuid
from copy import deepcopy
from typing import Any

import streamlit as st

import db
from project_config import create_project, load_project_config, save_project_config


def _mark_project_selection_changed(flag_key: str) -> None:
    st.session_state[flag_key] = True


def _activate_project(store: dict[str, Any], project: dict[str, Any]) -> None:
    store.update(
        project_id=project["project_id"],
        project_name=project["name"],
        config=project["config"],
        _config_loaded_project_id=project["project_id"],
    )
    for key in (
        "analysis_results", "opportunities_tool_response", "report_export",
        "_derived_cache", "decision_scope_id", "baseline_args", "baseline_filters",
        "seu_threshold_value", "enpi_drivers", "compare_periods_response",
        "compare_periods_args",
    ):
        store.pop(key, None)
    store["run_scope_id"] = uuid.uuid4().hex


def _save_project_settings(
    store: dict[str, Any], name: str, tariff_mode: str, peak: float, normal: float,
    off_peak: float, flat_rate: float, use_emission: bool, emission_factor: float,
    seu_threshold: float, discount_rate: float, escalation_rate: float,
    lifetime_years: int, opex_pct: float, pf_min: float, demand_charge: float,
    opportunities_json: str,
) -> None:
    try:
        opportunities = json.loads(opportunities_json)
        updated = deepcopy(store["config"])
        if tariff_mode == "Theo khung giờ TOU":
            updated["tariff_vnd_per_kwh"] = {
                "peak": peak, "normal": normal, "off_peak": off_peak,
            }
        else:
            updated["tariff_vnd_per_kwh"] = flat_rate
        updated["emission_factor_kg_per_kwh"] = emission_factor if use_emission else None
        updated["seu_threshold"] = seu_threshold
        finance = dict(updated.get("financial_assumptions", {}))
        finance.update(
            discount_rate=discount_rate,
            energy_escalation_rate=escalation_rate,
            default_lifetime_years=lifetime_years,
            default_opex_pct_of_capex=opex_pct,
        )
        updated["financial_assumptions"] = finance
        penalty = dict(updated.get("power_factor_penalty", {}))
        penalty.update(min_pf=pf_min, demand_charge_vnd_per_kw=demand_charge)
        updated["power_factor_penalty"] = penalty
        updated["opportunities"] = opportunities
        saved = save_project_config(store["project_id"], name, updated)
    except (json.JSONDecodeError, ValueError, TypeError, db.StorageError, KeyError) as exc:
        st.error(f"Không lưu được cấu hình dự án: {exc}")
        return

    _activate_project(store, saved)
    st.success("Đã lưu cấu hình riêng cho dự án.")


def render_project_controls(store: dict[str, Any]) -> None:
    """Chọn dự án, tạo dự án mới và chỉnh cấu hình dùng cho phân tích."""
    with st.sidebar.expander("Dự án khách hàng & cấu hình", expanded=False):
        projects = db.list_projects()
        project_map = {item["project_id"]: item for item in projects}
        project_id = str(store["project_id"])
        pending_id = store.pop("_project_selector_update", None)
        selector_key = f"active_project_id_{store['session_scope_id']}"
        if pending_id in project_map:
            st.session_state[selector_key] = pending_id
        else:
            st.session_state.setdefault(selector_key, project_id)

        selection_changed_key = f"project_selection_changed_{store['session_scope_id']}"
        selected_id = st.selectbox(
            "Dự án đang chọn",
            options=list(project_map),
            format_func=lambda identifier: project_map[identifier]["name"],
            key=selector_key,
            on_change=_mark_project_selection_changed,
            args=(selection_changed_key,),
        )
        if st.session_state.pop(selection_changed_key, False) and selected_id != project_id:
            project = db.get_project(selected_id)
            if project is not None:
                _activate_project(store, project)
                st.rerun()

        new_name = st.text_input(
            "Tên dự án mới", key="new_project_name", placeholder="Ví dụ: Nhà máy Bình Dương"
        )
        if st.button("Tạo dự án từ bộ mặc định", key="create_customer_project", width="stretch"):
            try:
                created = create_project(new_name.strip() or "Dự án mới")
            except (ValueError, db.StorageError) as exc:
                st.error(f"Không tạo được dự án: {exc}")
            else:
                _activate_project(store, created)
                store["_project_selector_update"] = created["project_id"]
                st.rerun()

        config = store["config"]
        tariff = config.get("tariff_vnd_per_kwh")
        tariff_mode = "Theo khung giờ TOU" if isinstance(tariff, dict) else "Một mức giá"
        if isinstance(tariff, dict):
            peak = float(tariff.get("peak", 0))
            normal = float(tariff.get("normal", 0))
            off_peak = float(tariff.get("off_peak", 0))
            flat_rate = 0.0
        else:
            peak = normal = off_peak = 0.0
            flat_rate = float(tariff or 0)
        finance = config.get("financial_assumptions", {})
        penalty = config.get("power_factor_penalty", {})
        current_emission = config.get("emission_factor_kg_per_kwh")

        with st.form(f"project_config_form_{project_id}"):
            name = st.text_input("Tên dự án", value=store.get("project_name", "Dự án"))
            tariff_mode = st.radio(
                "Biểu giá điện", ["Theo khung giờ TOU", "Một mức giá"],
                index=0 if tariff_mode == "Theo khung giờ TOU" else 1,
                horizontal=True,
            )
            if tariff_mode == "Theo khung giờ TOU":
                tariff_cols = st.columns(3)
                peak = tariff_cols[0].number_input("Cao điểm", min_value=0.0, value=peak, step=50.0)
                normal = tariff_cols[1].number_input("Bình thường", min_value=0.0, value=normal, step=50.0)
                off_peak = tariff_cols[2].number_input("Thấp điểm", min_value=0.0, value=off_peak, step=50.0)
            else:
                flat_rate = st.number_input("Giá điện (VNĐ/kWh)", min_value=0.0, value=flat_rate, step=50.0)

            use_emission = st.checkbox(
                "Dùng hệ số phát thải lưới", value=current_emission is not None
            )
            emission_factor = st.number_input(
                "Hệ số phát thải (kg CO₂e/kWh)", min_value=0.0,
                value=float(current_emission if current_emission is not None else 0.6592),
                step=0.001, format="%.4f", disabled=not use_emission,
            )
            seu_threshold = st.slider(
                "Ngưỡng năng lượng tích lũy SEU", 0.0, 1.0,
                float(config.get("seu_threshold", 0.8)), step=0.01,
            )
            financial_cols = st.columns(2)
            discount_rate = financial_cols[0].number_input(
                "Tỷ lệ chiết khấu", min_value=0.0,
                value=float(finance.get("discount_rate", 0.10)), step=0.01, format="%.3f",
            )
            escalation_rate = financial_cols[1].number_input(
                "Tăng giá năng lượng/năm", min_value=0.0,
                value=float(finance.get("energy_escalation_rate", 0.03)), step=0.01, format="%.3f",
            )
            lifetime_years = st.number_input(
                "Tuổi thọ mặc định (năm)", min_value=1,
                value=int(finance.get("default_lifetime_years", 10)), step=1,
            )
            opex_pct = st.number_input(
                "OPEX (% vốn đầu tư/năm)", min_value=0.0,
                value=float(finance.get("default_opex_pct_of_capex", 0.02)), step=0.01, format="%.3f",
            )
            pf_cols = st.columns(2)
            pf_min = pf_cols[0].number_input(
                "Ngưỡng cos φ", min_value=0.01, max_value=1.0,
                value=float(penalty.get("min_pf", 0.90)), step=0.01,
            )
            demand_charge = pf_cols[1].number_input(
                "Phí công suất (VNĐ/kW)", min_value=0.0,
                value=float(penalty.get("demand_charge_vnd_per_kw", 0)), step=1000.0,
            )
            opportunities_json = st.text_area(
                "Cấu hình cơ hội (JSON)",
                value=json.dumps(config.get("opportunities", []), ensure_ascii=False, indent=2),
                height=220,
                help="Các phương pháp đo gồm tou_shift, idle_load, power_factor_penalty; cải tạo đặc thù dùng method=assumed và saving_pct.",
            )
            submitted = st.form_submit_button("Lưu cấu hình dự án", type="primary", width="stretch")

        if submitted:
            _save_project_settings(
                store, name, tariff_mode, peak, normal, off_peak, flat_rate,
                use_emission, emission_factor, seu_threshold, discount_rate,
                escalation_rate, int(lifetime_years), opex_pct, pf_min,
                demand_charge, opportunities_json,
            )
