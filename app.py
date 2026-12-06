"""Streamlit entry point for the energy audit workspace."""

from __future__ import annotations

import sqlite3

import streamlit as st
import yaml

import db
import llm_provider
from ui.components import (
    _apply_styles,
    _render_dataset_status,
    _render_navigation,
)
from ui.project_controls import render_project_controls
from ui.pages import assets, chat, dashboard, data, opportunities, report, seu_enpi
from ui.state import initialize_store, save_session


def main() -> None:
    """Restore the URL-scoped session, then dispatch to the selected page."""
    st.set_page_config(
        page_title="Virtual Energy Engineer",
        page_icon=":material/electric_bolt:",
        layout="wide",
        initial_sidebar_state="auto",
    )
    _apply_styles()

    requested_scope_id = st.query_params.get("scope_id")
    try:
        store = initialize_store(requested_scope_id)
    except (OSError, TypeError, ValueError, yaml.YAMLError) as exc:
        st.error(f"Không thể nạp cấu hình ứng dụng: {exc}")
        return
    scope_id = store["session_scope_id"]
    if st.query_params.get("scope_id") != scope_id:
        st.query_params["scope_id"] = scope_id

    render_project_controls(store)
    current_page = _render_navigation()
    store["active_page"] = current_page
    fingerprint = llm_provider.connection_cache_key()
    cached = st.session_state.get("gemini_connection")
    if cached is None or cached[0] != fingerprint:
        cached = (fingerprint, llm_provider.check_connection())
        st.session_state["gemini_connection"] = cached
    connection = cached[1]
    store["llm_model"] = connection.model
    store["gemini_model"] = connection.model  # compatibility for existing Streamlit pages
    if connection.warning:
        st.sidebar.warning(connection.warning)
        if st.sidebar.button("Kiểm tra lại Gemini", key="retry_gemini_connection"):
            del st.session_state["gemini_connection"]
            st.rerun()

    with st.container(key="ve_main_layout"):
        if current_page == "Dữ liệu":
            data.render(store)
        elif current_page == "Thiết bị":
            assets.render(store)
        elif current_page == "Dashboard":
            dashboard.render(store)
            from weather_panel import show_weather_panel

            show_weather_panel(store, store["config"].get("weather"))
        elif current_page == "SEU & EnPI":
            seu_enpi.render(store)
        elif current_page == "Cơ hội":
            opportunities.render(store)
        elif current_page == "Báo cáo":
            report.render(store)
        elif current_page == "Hỏi đáp":
            chat.render(store)

    _render_dataset_status(store)
    save_session(store, active_page=current_page)


if __name__ == "__main__":
    try:
        main()
    except (sqlite3.Error, db.StorageError):
        st.error("Không thể đọc hoặc ghi lịch sử phân tích. Kiểm tra kết nối, quyền truy cập và thử lại.")
