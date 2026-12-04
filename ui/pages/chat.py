"""Chat page with tool activity and real model streaming."""
import sqlite3
import inspect
from typing import Any

import streamlit as st

import db
from ui.components import _page_heading
from ui.state import save_session
from ui import backend

def _show_run_sources(run_ids: list[int], scope_id: str) -> None:
    """Hiển thị tham số và kết quả đã lưu cho các run_id."""
    with st.expander("Nguồn tính toán"):
        if not run_ids:
            st.caption("Câu trả lời này chưa gọi công cụ tính toán.")
            return
        try:
            runs = db.get_runs(run_ids, scope_id=scope_id)
        except (sqlite3.Error, db.StorageError, OSError, ValueError):
            st.warning("Không đọc được nguồn tính toán từ lịch sử phân tích.")
            return
        for run_id in run_ids:
            run = runs.get(int(run_id))
            if run is None:
                st.warning(f"Phiên hiện tại không có nguồn cho run_id {run_id}.")
                continue
            st.markdown(f"**run_id {run_id} · {run['tool']}**")
            result = run["result"]
            if run["tool"] == "dashboard_data" and isinstance(result, dict):
                result = result.get("summary", result)
            st.json({"Tham số": run["args"], "Kết quả": result}, expanded=False)

def _show_answer_evidence(message: dict[str, Any], scope_id: str) -> None:
    """Hiện kết quả đối chiếu số liệu và nguồn trong phạm vi phiên."""
    check = message.get("verification") or {}
    status = check.get("status")
    if status == "verified":
        st.badge("Đã đối chiếu lịch sử", color="green")
    elif status == "repaired":
        st.badge("Đã tự hiệu chỉnh & xác thực", color="blue", help=f"Số lượt hiệu chỉnh · {check['retries']}")
    elif status == "warning" or (status is None and check.get("verified") is False):
        st.badge("Cảnh báo có số liệu chưa khớp", color="yellow")
        quantities = [
            issue["quantity"] + (" · " + ", ".join(f"run_id {i}" for i in issue["run_ids"]) if issue["run_ids"] else "")
            for issue in check.get("issues", [])
        ]
        for label, items in (
            ("Số chưa khớp", quantities or [item["text"] for item in check.get("unmatched_numbers", [])]),
            ("Số thiếu trích dẫn", check.get("missing_citations", [])),
            ("run_id thiếu nguồn hợp lệ", check.get("missing_run_ids", [])),
        ):
            if items:
                st.caption(f"{label} · {', '.join(dict.fromkeys(map(str, items)))}")
        if detail := check.get("detail"):
            st.caption(detail)
    elif status == "not_applicable":
        st.badge("Không có số liệu cần đối chiếu", color="gray")
    elif check.get("verified"):
        st.badge("Đã đối chiếu theo phiên bản trước", color="gray")
    else:
        st.badge("Chưa đối chiếu số liệu", color="gray")
    _show_run_sources(message.get("run_ids", []), scope_id)

@st.fragment
def _show_chat(store: dict[str, Any]) -> None:
    """Hiển thị hội thoại, câu hỏi gợi ý và nguồn tính toán."""
    chat_history: list[dict[str, Any]] = store.setdefault("chat_history", [])
    api_ready = bool(store.get("gemini_model"))
    data_ready = bool(store.get("mapping_confirmed"))
    scope_id = store.get("run_scope_id", "")

    with st.container(key="ve_assistant_panel", border=True):
        status_class = "" if api_ready else " offline"
        status_label = "Model khả dụng" if api_ready else "Gemini chưa sẵn sàng"
        st.html(
            f'<div class="ve-chat-title"><strong>Hội thoại</strong>'
            f'<span class="ve-status{status_class}">{status_label}</span></div>'
        )
        if api_ready and not data_ready:
            st.info("Có thể hỏi kiến thức chung. Hãy xác nhận dữ liệu để hỏi về số liệu nhà máy.")
        if store.get("pending_question") and not api_ready:
            st.caption(f"Câu hỏi đang chờ cấu hình API: {store['pending_question']}")

        selected_question: str | None = None
        if api_ready and not chat_history:
            questions = (
                (
                    ("Chất lượng dữ liệu", "Tóm tắt chất lượng và độ phủ số đo năng lượng."),
                    ("Hạng mục SEU", "Các hạng mục nào đóng góp nhiều nhất vào tiêu thụ điện?"),
                    ("Thời gian hoàn vốn", "Cơ hội nào có thời gian hoàn vốn dự kiến ngắn nhất?"),
                )
                if data_ready else (
                    ("EnPI là gì?", "EnPI là gì và đọc chỉ số kWh/tấn như thế nào?"),
                    ("Đường cơ sở là gì?", "Đường cơ sở năng lượng dùng để làm gì?"),
                )
            )
            for index, (column, (label, question_text)) in enumerate(zip(st.columns(len(questions)), questions)):
                if column.button(
                    label,
                    key=f"sample_question_{index}",
                    width="stretch",
                ):
                    selected_question = question_text

        for message in chat_history:
            with st.chat_message(message["role"]):
                st.markdown(message["content"])
                if message["role"] == "assistant":
                    _show_answer_evidence(message, scope_id)

        typed_question = st.chat_input(
            "Nhập câu hỏi về năng lượng", disabled=not api_ready
        )
        pending_question = store.get("pending_question")
        question = pending_question or selected_question or typed_question
        if question and api_ready:
            history = [
                {"role": message["role"], "content": message["content"]}
                for message in chat_history
            ]
            store.pop("pending_question", None)
            chat_history.append({"role": "user", "content": question})
            store["active_page"] = "Hỏi đáp"
            save_session(store, active_page="Hỏi đáp")
            with st.chat_message("user"):
                st.markdown(question)
            with st.chat_message("assistant"):
                try:
                    supports_streaming = "stream_final" in inspect.signature(backend.ask).parameters
                except (TypeError, ValueError):
                    supports_streaming = False
                with st.status("Đang phân tích dữ liệu...", expanded=True) as work_status:
                    if supports_streaming:
                        streamed_text: dict[str, str] = {}

                        def update_tool_status(name: str) -> None:
                            if name.startswith("parallel: "):
                                label = f"Đang chạy song song: {name.removeprefix('parallel: ')}"
                            else:
                                label = f"Đang chạy công cụ: {name}"
                            work_status.update(label=label, state="running")

                        def stream_to_ui(chunks: Any) -> str:
                            streamed_text["value"] = st.write_stream(chunks)
                            return streamed_text["value"]

                        streamed_answer = backend.ask(
                            question,
                            store,
                            history,
                            on_tool_call=update_tool_status,
                            stream_final=stream_to_ui,
                        )
                        response = streamed_answer
                        if streamed_answer.get("answer"):
                            # Replace streamed text only when internal verification repaired it.
                            if streamed_answer["answer"].strip() != streamed_text.get("value", "").strip():
                                st.markdown(streamed_answer["answer"])
                    else:
                        response = backend.ask(question, store, history)
                        st.markdown(response["answer"])
                    work_status.update(label="Đã hoàn tất", state="complete")
                store.pop("selected_context", None)
                assistant_message = {
                    "role": "assistant",
                    "content": response["answer"],
                    "run_ids": response.get("run_ids", []),
                    "verification": response.get("verification"),
                }
                chat_history.append(assistant_message)
                save_session(store, active_page="Hỏi đáp")
                _show_answer_evidence(assistant_message, scope_id)
def render(store: dict[str, Any]) -> None:
    _page_heading("Trợ lý năng lượng", "Hỏi về kết quả phân tích và mở nguồn tính toán ngay trong câu trả lời.")
    _show_chat(store)
