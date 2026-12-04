"""Energy-saving opportunity review page."""
from typing import Any

import pandas as pd
import streamlit as st

import db
from ui.components import _page_heading, _show_mapping_guide
from ui.constants import CATEGORY_LABELS
from ui.pages.report import _show_report_export
from ui.state import _decision_scope_id, _format_value, _handoff_to_chat, _remember_report_run
from ui import backend

def _show_opportunities(store: dict[str, Any]) -> None:
    """Hiển thị cơ hội, nguồn tính và lưu lựa chọn người dùng."""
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
        "Kết quả ghi rõ phép tính từ số đo hoặc giả định cấu hình."
    )
    if not opportunities:
        st.info("Không có cơ hội nào trong cấu hình dự án.")
        return

    decision_scope = store.get("decision_scope_id") or _decision_scope_id(store)
    store["decision_scope_id"] = decision_scope
    decisions = db.latest_decisions(decision_scope)
    status_labels = {"Approve": "Đã duyệt", "Reject": "Đã từ chối"}
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "Cơ hội": item["name"],
                    "kWh/năm": item.get("saved_kwh"),
                    "Dịch tải kWh/năm": item.get("shifted_kwh_annual"),
                    "VNĐ/năm": item.get("saved_vnd"),
                    "tCO₂/năm": item.get("co2_tonnes"),
                    "Ước lượng": item.get("estimation_method"),
                    "ROI (%)": item.get("roi_pct"),
                    "Hoàn vốn (tháng)": item.get("payback_months"),
                    "Quyết định": status_labels.get(decisions.get(str(item["name"])) or "", "Chờ duyệt"),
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
        with st.expander(f"{name} · {status_labels.get(status or '', 'Chờ duyệt')}"):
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
                disabled=status == "Approve" or item.get("saved_kwh") is None,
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
                    f"Giải thích cơ hội '{name}', bằng chứng từ mức tiêu thụ và các giả định cần kiểm chứng.",
                )
def render(store: dict[str, Any]) -> None:
    _page_heading("C? h?i ti?t ki?m", "??i chi?u gi? ??nh, so s?nh m?c ti?t ki?m v? ghi nh?n quy?t ??nh.")
    _show_opportunities(store)
    if store.get("mapping_confirmed"):
        with st.expander("Xu?t h? s? ki?m to?n"):
            _show_report_export(store)
