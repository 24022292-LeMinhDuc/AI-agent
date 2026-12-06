"""Widget và thành phần trình bày dùng chung giữa các trang."""

from html import escape
from pathlib import Path
from typing import Any

import streamlit as st

PAGES = {
    "Dữ liệu": (1, ":material/upload_file:"),
    "Thiết bị": (7, ":material/precision_manufacturing:"),
    "Dashboard": (2, ":material/monitoring:"),
    "SEU & EnPI": (3, ":material/query_stats:"),
    "Cơ hội": (4, ":material/energy_savings_leaf:"),
    "Báo cáo": (6, ":material/description:"),
    "Hỏi đáp": (5, ":material/forum:"),
}


def _apply_styles() -> None:
    stylesheet = Path(__file__).resolve().parents[1] / "assets" / "workspace.css"
    if stylesheet.is_file():
        st.html(stylesheet)


def _render_navigation() -> str:
    current_page = st.session_state.setdefault("active_page", "Dữ liệu")
    if current_page not in PAGES:
        current_page = "Dữ liệu"
        st.session_state["active_page"] = current_page

    with st.sidebar:
        st.html(
            """
            <div class="ve-brand">
                <span class="ve-brand-mark" aria-hidden="true">ϟ</span>
                <span class="ve-brand-copy">
                    <strong>Virtual Energy Engineer</strong>
                    <small>Kiểm toán năng lượng</small>
                </span>
            </div>
            """
        )
        with st.container(key="ve_navigation"):
            for page, (index, icon) in PAGES.items():
                if st.button(
                    page,
                    key=f"nav_{index}_{page}",
                    icon=icon,
                    type="primary" if page == current_page else "tertiary",
                    width="stretch",
                ):
                    st.session_state["active_page"] = page
                    store = st.session_state.get("store")
                    if isinstance(store, dict):
                        store["active_page"] = page
                        from ui.state import save_session

                        save_session(store, active_page=page)
                    st.rerun()
    return current_page


def _render_dataset_status(store: dict[str, Any]) -> None:
    with st.sidebar:
        dataset = store.get("filename")
        if store.get("mapping_confirmed"):
            status, detail = "Dữ liệu đã xác nhận", dataset or "Sẵn sàng phân tích"
        elif dataset:
            status, detail = "Đang chuẩn bị dữ liệu", dataset
        else:
            status, detail = "Chưa nạp dữ liệu", "CSV hoặc Excel XLSX"
        st.html(
            f'<div class="ve-dataset-status"><strong>{status}</strong>'
            f'<small>{escape(detail)}</small></div>'
        )


def _page_heading(title: str, description: str, *, entry: bool = False) -> None:
    class_name = "ve-page-intro ve-entry" if entry else "ve-page-intro"
    st.html(
        f'<header class="{class_name}"><h1>{escape(title)}</h1>'
        f"<p>{escape(description)}</p></header>"
    )


def _render_data_steps(current_step: int) -> None:
    steps = []
    for index, name in enumerate(("Nạp dữ liệu", "Ánh xạ cột", "Xác nhận và kiểm tra"), start=1):
        state = "active" if index == current_step else "done" if index < current_step else ""
        current = ' aria-current="step"' if index == current_step else ""
        steps.append(
            f'<span class="ve-step {state}"{current}>'
            f'<b class="ve-step-number">{index}</b>{name}</span>'
        )
    st.html('<div class="ve-stepper">' + "".join(steps) + "</div>")


def _show_mapping_guide(store: dict[str, Any]) -> bool:
    import pandas as pd

    if not store.get("mapping_confirmed") or not isinstance(store.get("df"), pd.DataFrame):
        st.info("Tải dữ liệu và xác nhận mapping trong tab **Dữ liệu** để xem phân tích.")
        return False
    return True


def _show_interval_quality(quality: dict[str, int]) -> None:
    if duplicate_rows := quality.get("duplicate_rows_removed"):
        st.caption(f"Đã loại {duplicate_rows:,} dòng lặp có số đo giống nhau.")
    if conflicts := quality.get("conflicting_timestamps"):
        rows = quality.get("conflicting_timestamp_rows", 0)
        st.warning(
            f"Có {conflicts:,} mốc thời gian ghi số đo xung đột. "
            f"Phép tính đã loại {rows:,} dòng tại các mốc này."
        )
