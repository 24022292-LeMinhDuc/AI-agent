"""Energy-saving opportunity review page."""

from __future__ import annotations

from html import escape
from typing import Any

import pandas as pd
import streamlit as st

import db
from analytics.opportunities import summarize_opportunity_portfolio
from ui import backend
from ui.components import _page_heading, _show_mapping_guide
from ui.constants import CATEGORY_LABELS
from ui.pages.report import _show_report_export
from ui.state import _decision_scope_id, _format_value, _handoff_to_chat, _remember_report_run

_BADGE_STYLES: dict[str, tuple[str, str, str, str]] = {
    "PASS": ("PASS", "#14532d", "#dcfce7", "#86efac"),
    "WARNING": ("WARNING", "#854d0e", "#fef9c3", "#fde047"),
    "BLOCKED": ("BLOCKED", "#991b1b", "#fee2e2", "#fca5a5"),
}


def _sanity_badge_html(status: str) -> str:
    label, text_color, bg_color, border_color = _BADGE_STYLES.get(
        status, _BADGE_STYLES["PASS"]
    )
    return (
        f'<span style="display:inline-block;padding:0.18rem 0.6rem;border-radius:999px;'
        f"font-size:0.78rem;font-weight:700;letter-spacing:0.03em;"
        f'color:{text_color};background:{bg_color};border:1px solid {border_color};">'
        f"{escape(label)}</span>"
    )


def _show_opportunities(store: dict[str, Any]) -> None:
    """Hiển thị cơ hội, kết quả kiểm định kỹ thuật, nguồn tính và lưu lựa chọn người dùng."""
    if not _show_mapping_guide(store):
        return

    response = store.get("opportunities_tool_response") or store.get("analysis_results", {}).get("opportunities")
    if response is None or not isinstance(response.get("result"), list):
        response = backend.run_tool("list_opportunities", {}, store)
    if "run_id" not in response:
        st.error(response.get("error", "Không thể tính danh sách cơ hội."))
        return
    if isinstance(response.get("result"), dict) and "error" in response["result"]:
        st.error(response["result"]["error"])
        return

    opportunities = response.get("result", [])
    store["opportunities_tool_response"] = response
    _remember_report_run(store, "opportunities", response)
    st.caption(
        f"Cơ hội theo cấu hình dự án · nguồn run_id {response['run_id']}. "
        "Kết quả ghi rõ phép tính từ số đo hoặc giả định cấu hình và kiểm định Sanity Rules."
    )
    if not opportunities:
        st.info("Không có cơ hội nào trong cấu hình dự án.")
        return

    portfolio = summarize_opportunity_portfolio(opportunities)
    for flag in portfolio["portfolio_sanity_flags"]:
        st.warning(f"[{flag.get('rule_id', 'PORTFOLIO')}] {flag.get('message', '')}")

    kpi_items = (
        (
            "Tổng tiết kiệm khuyến nghị (kWh/năm)",
            _format_value(portfolio["recommended_saved_kwh"]),
        ),
        (
            "Tổng tiết kiệm khuyến nghị (VNĐ/năm)",
            _format_value(portfolio["recommended_saved_vnd"], 0),
        ),
        (
            "Kiểm định kỹ thuật (PASS / WARNING / BLOCKED)",
            f"{portfolio['pass_count']} / {portfolio['warning_count']} / {portfolio['blocked_count']}",
        ),
    )
    with st.container(key="ve_opportunity_metrics"):
        for col, (label, value) in zip(st.columns(len(kpi_items)), kpi_items):
            col.metric(label, value, border=True)

    if portfolio["blocked_count"]:
        st.caption(
            f"Đã loại trừ {portfolio['blocked_count']} ECM bị gắn BLOCKED khỏi tổng tiết kiệm khuyến nghị: "
            + ", ".join(portfolio["excluded_blocked_names"])
            + "."
        )

    decision_scope = store.get("decision_scope_id") or _decision_scope_id(store)
    store["decision_scope_id"] = decision_scope
    decisions = db.latest_decisions(decision_scope)
    status_labels = {"Approve": "Đã duyệt", "Reject": "Đã từ chối"}
    sanity_labels = {"PASS": "🟢 PASS", "WARNING": "🟡 WARNING", "BLOCKED": "🔴 BLOCKED"}
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "Cơ hội": item["name"],
                    "Kiểm định": sanity_labels.get(
                        str(item.get("sanity_status", "PASS")), "🟢 PASS"
                    ),
                    "kWh/năm": item.get("saved_kwh"),
                    "Dịch tải kWh/năm": item.get("shifted_kwh_annual"),
                    "VNĐ/năm": item.get("saved_vnd"),
                    "tCO₂/năm": item.get("co2_tonnes"),
                    "Ước lượng": item.get("estimation_method"),
                    "ROI (%)": item.get("roi_pct"),
                    "Hoàn vốn (tháng)": item.get("payback_months"),
                    "Quyết định": status_labels.get(
                        decisions.get(str(item["name"])) or "", "Chờ duyệt"
                    ),
                }
                for item in opportunities
            ]
        ),
        column_config={
            "kWh/năm": st.column_config.NumberColumn(format="%.2f"),
            "Dịch tải kWh/năm": st.column_config.NumberColumn(format="%.2f"),
            "VNĐ/năm": st.column_config.NumberColumn(format="%.0f"),
            "tCO₂/năm": st.column_config.NumberColumn(format="%.2f"),
            "ROI (%)": st.column_config.NumberColumn(format="%.2f"),
            "Hoàn vốn (tháng)": st.column_config.NumberColumn(format="%.2f"),
        },
        hide_index=True,
        width="stretch",
    )
    if store["config"].get("emission_factor_kg_per_kwh") is None:
        st.caption("Cột tCO₂ để trống vì chưa cấu hình hệ số phát thải.")

    for index, item in enumerate(opportunities):
        name = str(item["name"])
        status = decisions.get(name)
        sanity_status = str(item.get("sanity_status", "PASS"))
        sanity_flags = item.get("sanity_flags") or []
        with st.expander(
            f"{name} · {sanity_labels.get(sanity_status, sanity_status)} · "
            f"{status_labels.get(status or '', 'Chờ duyệt')}"
        ):
            st.markdown(_sanity_badge_html(sanity_status), unsafe_allow_html=True)
            for flag in sanity_flags:
                rule_id = flag.get("rule_id", "SANITY")
                msg = flag.get("message", "")
                if flag.get("status") == "BLOCKED":
                    st.error(f"**[{rule_id}]** {msg}")
                elif flag.get("status") == "WARNING":
                    st.warning(f"**[{rule_id}]** {msg}")
                else:
                    st.info(f"**[{rule_id}]** {msg}")
            if not sanity_flags:
                st.success("Đạt tất cả quy tắc kiểm định kỹ thuật (PASS).")

            applies_to = str(item.get("applies_to", ""))
            st.caption(
                f"Căn cứ {CATEGORY_LABELS.get(applies_to, applies_to)} · "
                f"{_format_value(item.get('base_kwh_annual'))} kWh/năm"
            )
            st.write(item.get("assumption", "Giả định cần kiểm chứng."))
            approve_column, reject_column, ask_column = st.columns(3)
            if approve_column.button(
                "Duyệt",
                key=f"approve_opportunity_{index}",
                disabled=(
                    status == "Approve"
                    or item.get("saved_kwh") is None
                    or sanity_status == "BLOCKED"
                ),
            ):
                db.save_decision(name, "Approve", decision_scope)
                store.pop("report_export", None)
                st.rerun()
            if reject_column.button(
                "Từ chối", key=f"reject_opportunity_{index}", disabled=status == "Reject"
            ):
                db.save_decision(name, "Reject", decision_scope)
                store.pop("report_export", None)
                st.rerun()
            if ask_column.button("Hỏi AI về cơ hội", key=f"ask_opportunity_{index}"):
                _handoff_to_chat(
                    store,
                    f"Cơ hội: {name}",
                    [int(response["run_id"])],
                    f"Giải thích cơ hội '{name}', trạng thái kiểm định {sanity_status}, bằng chứng từ mức tiêu thụ và các giả định cần kiểm chứng.",
                )


def render(store: dict[str, Any]) -> None:
    _page_heading(
        "Cơ hội tiết kiệm",
        "Đối chiếu giả định, kiểm định logic vật lý, so sánh mức tiết kiệm và ghi nhận quyết định.",
    )
    _show_opportunities(store)
    if store.get("mapping_confirmed"):
        with st.expander("Xuất hồ sơ kiểm toán"):
            _show_report_export(store)
