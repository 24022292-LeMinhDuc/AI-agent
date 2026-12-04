"""Audit report generation and downloads page."""
import sqlite3
from typing import Any

import streamlit as st

import db
import report as report_service
from ui.components import _page_heading, _show_mapping_guide
from ui.state import _decision_scope_id

build_report_data = report_service.build_report_data
generate_interpretation = report_service.generate_interpretation
render_docx = report_service.render_docx
render_pdf = report_service.render_pdf
render_markdown = report_service.render_markdown
render_report_json = report_service.render_report_json
FIXED_INTERPRETATION = report_service.FIXED_INTERPRETATION
def _show_report_export(store: dict[str, Any]) -> None:
    """Tạo và tải cùng một hồ sơ kiểm toán ở các định dạng hỗ trợ."""
    if not _show_mapping_guide(store):
        return

    with st.container(border=True):
        st.subheader("Hồ sơ kiểm toán")
        st.caption(
            "Báo cáo dùng dữ liệu đã xác nhận, kết quả phân tích và các quyết định của hồ sơ."
        )
        baseline = store.get("analysis_results", {}).get("energy_baseline")
        if baseline and "error" not in baseline.get("result", {}):
            st.caption(f"Có kèm đường cơ sở năng lượng · run_id {baseline['run_id']}")

        if st.button("Xuất báo cáo", type="primary", key="export_energy_report"):
            try:
                with st.spinner("Đang tạo báo cáo..."):
                    report_data = build_report_data(store)
                    model = store.get("gemini_model")
                    interpretation = generate_interpretation(report_data, preferred_model=model)
                    plan = report_data["action_plan"]
                    exports = {
                        "markdown": render_markdown(report_data, interpretation),
                        "docx": render_docx(report_data, interpretation, store),
                        "json": render_report_json(report_data),
                        "pdf_report_data": report_data,
                        "run_ids": report_data["run_ids"],
                        "interpretation_verification": report_data.get("interpretation_verification"),
                        "decisions": {
                            item["name"]: status
                            for group, status in (("approved", "Approve"), ("rejected", "Reject"),
                                                  ("waiting_for_approval", None))
                            for item in plan[group]
                        },
                        "errors": [run["result"]["error"] for run in report_data["tool_runs"]
                                   if isinstance(run["result"], dict) and "error" in run["result"]],
                    }
                    store["report_export"] = exports
            except (ValueError, TypeError, KeyError, OSError, RuntimeError, sqlite3.Error, db.StorageError) as exc:
                store.pop("report_export", None)
                st.error(f"Không thể tạo báo cáo: {exc}")

        if report_export := store.get("report_export"):
            decision_scope = store.get("decision_scope_id") or (
                _decision_scope_id(store) if store.get("upload_fingerprint") else store.get("run_scope_id", "")
            )
            current = db.latest_decisions(decision_scope)
            snapshot = report_export.get("decisions")
            if snapshot is None or any(current.get(name) != status for name, status in snapshot.items()):
                store.pop("report_export")
                st.info("Quyết định đã thay đổi. Xuất lại báo cáo để tải hồ sơ hiện tại.")
                return
            if report_export.get("errors"):
                st.warning("Hồ sơ có phần tính toán gặp lỗi: " + " · ".join(report_export["errors"]))
            else:
                st.success("Hồ sơ đã sẵn sàng để tải xuống.")
            if report_export.get("pdf_error"):
                st.warning("PDF chưa sẵn sàng: " + report_export["pdf_error"])
            st.caption(f"Nguồn tính toán · {', '.join(map(str, report_export['run_ids']))}")
            formats = (
                ("docx", "Tải Word", "bao_cao_kiem_toan_nang_luong.docx",
                 "application/vnd.openxmlformats-officedocument.wordprocessingml.document", False),
                ("pdf", "Tải PDF", "bao_cao_kiem_toan_nang_luong.pdf", "application/pdf",
                 "pdf" not in report_export),
                ("markdown", "Tải Markdown", "bao_cao_kiem_toan_nang_luong.md", "text/markdown", False),
                ("json", "Tải hồ sơ JSON", "ho_so_kiem_toan_nang_luong.json", "application/json", False),
            )
            for column, (name, label, filename, mime, disabled) in zip(st.columns(len(formats)), formats):
                if name == "pdf" and name not in report_export:
                    if column.button("Tạo PDF", key="generate_energy_report_pdf", width="stretch"):
                        try:
                            with st.spinner("Đang kết xuất PDF và biểu đồ..."):
                                report_export["pdf"] = render_pdf(
                                    report_export["pdf_report_data"], store
                                )
                                report_export.pop("pdf_error", None)
                        except (RuntimeError, ValueError, TypeError, OSError) as exc:
                            report_export["pdf_error"] = str(exc)
                        st.rerun()
                    column.download_button(
                        "Tải PDF",
                        data=b"",
                        file_name=filename,
                        mime=mime,
                        disabled=True,
                        help=report_export.get("pdf_error") or "Tạo PDF trước khi tải xuống.",
                        key="download_energy_report_pdf",
                        width="stretch",
                    )
                    continue
                column.download_button(
                    label,
                    data=report_export.get(name, b""),
                    file_name=filename,
                    mime=mime,
                    disabled=disabled,
                    help=report_export.get("pdf_error") if name == "pdf" and disabled else None,
                    width="stretch",
                    on_click="ignore",
                    key=f"download_energy_report_{name}",
                )
def render(store: dict[str, Any]) -> None:
    _page_heading("Báo cáo năng lượng", "Xuất hồ sơ PDF, Word, Markdown hoặc JSON kèm nguồn tính toán.")
    _show_report_export(store)
