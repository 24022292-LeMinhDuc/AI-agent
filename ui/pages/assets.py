"""Trang quản lý Danh mục Thiết bị Hiện trường (Asset Register)."""

from __future__ import annotations

from typing import Any

import pandas as pd
import streamlit as st

import db
from analytics.assets import (
    SAMPLE_ASSET_LABELS,
    AssetImportError,
    assets_to_dataframe,
    build_asset_survey_template_xlsx,
    parse_asset_survey_bytes,
    parse_asset_survey_dataframe,
    suggest_sample_asset_filename,
)
from schemas import EQUIPMENT_CATEGORIES
from ui.components import _page_heading
from ui.constants import PROJECT_ROOT, UPLOAD_ERRORS
from ui.state import _format_value


def _show_import_errors(errors: list[AssetImportError]) -> None:
    st.error(f"Phát hiện {len(errors)} lỗi dữ liệu thiết bị. Vui lòng kiểm tra và sửa lại:")
    st.dataframe(
        pd.DataFrame(
            [
                {
                    "Dòng": err.row_number,
                    "Mã thiết bị": err.asset_code or "—",
                    "Chi tiết lỗi": err.message,
                }
                for err in errors
            ]
        ),
        hide_index=True,
        width="stretch",
    )


def _render_asset_kpis(assets: list[dict[str, Any]]) -> None:
    total_count = len(assets)
    total_power_kw = sum(float(item.get("rated_power_kw", 0.0)) for item in assets)
    vfd_count = sum(1 for item in assets if bool(item.get("has_vfd")))
    kpis = (
        ("Tổng số thiết bị", f"{total_count:,}"),
        ("Tổng công suất lắp đặt (kW)", _format_value(total_power_kw, 1)),
        ("Số thiết bị đã gắn VFD", f"{vfd_count:,}"),
    )
    with st.container(key="ve_asset_metrics"):
        for column, (label, value) in zip(st.columns(len(kpis)), kpis):
            column.metric(label, value, border=True)


def _render_sample_and_template_controls(store: dict[str, Any], project_id: str) -> None:
    template_col, sample_col = st.columns([1, 1.6], gap="medium")
    with template_col:
        st.markdown("**Biểu mẫu khảo sát chuẩn**")
        st.caption("File Excel gồm sheet nhập liệu `Thiet_bi` và sheet `Huong_dan` quy tắc hợp lệ.")
        st.download_button(
            "Tải file Excel mẫu khảo sát",
            data=build_asset_survey_template_xlsx(),
            file_name="mau_khao_sat_thiet_bi.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            key="download_asset_survey_template",
            width="stretch",
        )

    with sample_col:
        st.markdown("**Dữ liệu thiết bị mẫu đồng bộ**")
        dataset_filename = store.get("filename")
        suggested_sample = suggest_sample_asset_filename(dataset_filename)
        sample_options = list(SAMPLE_ASSET_LABELS)
        selector_key = f"sample_asset_choice_{project_id}"
        if suggested_sample and st.session_state.get(f"_asset_suggested_for_{project_id}") != dataset_filename:
            st.session_state[selector_key] = suggested_sample
            st.session_state[f"_asset_suggested_for_{project_id}"] = dataset_filename

        if suggested_sample:
            st.caption(f"Gợi ý theo bộ dữ liệu `{dataset_filename}`: `{suggested_sample}`.")
        else:
            st.caption("Chọn một bộ thiết bị mẫu phù hợp với kịch bản nhà máy hoặc tòa nhà.")

        select_col, btn_col = st.columns([1.6, 1], gap="small")
        selected_sample = select_col.selectbox(
            "Bộ thiết bị mẫu",
            options=sample_options,
            format_func=lambda fname: SAMPLE_ASSET_LABELS.get(fname, fname),
            key=selector_key,
            label_visibility="collapsed",
        )
        if btn_col.button(
            "Nạp dữ liệu thiết bị mẫu",
            key="load_sample_assets",
            icon=":material/science:",
            width="stretch",
        ):
            sample_path = PROJECT_ROOT / "data" / selected_sample
            try:
                result = parse_asset_survey_bytes(sample_path.name, sample_path.read_bytes())
                if result.errors:
                    _show_import_errors(result.errors)
                    return
                saved = db.replace_equipment_assets(project_id, result.assets)
            except (*UPLOAD_ERRORS, db.StorageError) as exc:
                st.error(f"Không nạp được dữ liệu thiết bị mẫu: {exc}")
            else:
                st.session_state[f"_asset_flash_{project_id}"] = (
                    f"Đã nạp {len(saved):,} thiết bị mẫu từ `{selected_sample}`."
                )
                rev_key = f"_asset_editor_rev_{project_id}"
                st.session_state[rev_key] = int(st.session_state.get(rev_key, 0)) + 1
                st.rerun()


def _render_bulk_upload(project_id: str) -> None:
    st.markdown("**Nhập hàng loạt từ tệp Excel / CSV**")
    upload_rev_key = f"_asset_upload_rev_{project_id}"
    upload_rev = int(st.session_state.get(upload_rev_key, 0))
    uploaded = st.file_uploader(
        "Chọn tệp khảo sát (.xlsx hoặc .csv)",
        type=["xlsx", "csv"],
        key=f"asset_survey_upload_{project_id}_{upload_rev}",
        help="Các bản ghi hợp lệ sẽ được thêm mới hoặc cập nhật theo mã thiết bị (asset_code).",
    )
    if uploaded is None:
        return

    if st.button(
        "Nhập vào danh mục thiết bị",
        key=f"import_asset_upload_{project_id}_{upload_rev}",
        type="secondary",
    ):
        try:
            result = parse_asset_survey_bytes(uploaded.name, uploaded.getvalue())
        except UPLOAD_ERRORS as exc:
            st.error(f"Không đọc được tệp thiết bị: {exc}")
            return
        if result.errors:
            _show_import_errors(result.errors)
            return
        if not result.assets:
            st.warning("Tệp tải lên không có dòng thiết bị hợp lệ nào.")
            return
        try:
            saved = db.upsert_equipment_assets(project_id, result.assets)
        except (ValueError, db.StorageError) as exc:
            st.error(f"Không thể lưu danh mục thiết bị: {exc}")
            return

        st.session_state[f"_asset_flash_{project_id}"] = (
            f"Đã nhập/cập nhật {len(saved):,} thiết bị từ `{uploaded.name}`."
        )
        rev_key = f"_asset_editor_rev_{project_id}"
        st.session_state[rev_key] = int(st.session_state.get(rev_key, 0)) + 1
        st.session_state[upload_rev_key] = upload_rev + 1
        st.rerun()


def _render_asset_editor(project_id: str, saved_assets: list[dict[str, Any]]) -> None:
    st.markdown("**Bảng danh mục thiết bị hiện trường**")
    st.caption(
        "Chỉnh sửa trực tiếp, thêm dòng mới ở cuối bảng hoặc chọn dòng để xóa, rồi bấm **Lưu danh mục thiết bị**."
    )
    editor_rev = int(st.session_state.get(f"_asset_editor_rev_{project_id}", 0))
    editor_df = assets_to_dataframe(saved_assets)
    edited_df = st.data_editor(
        editor_df,
        num_rows="dynamic",
        hide_index=True,
        width="stretch",
        key=f"asset_data_editor_{project_id}_{editor_rev}",
        column_config={
            "asset_code": st.column_config.TextColumn(
                "Mã thiết bị", required=True, max_chars=100
            ),
            "name": st.column_config.TextColumn(
                "Tên thiết bị", required=True, max_chars=200
            ),
            "category": st.column_config.SelectboxColumn(
                "Nhóm thiết bị",
                options=list(EQUIPMENT_CATEGORIES),
                required=True,
            ),
            "rated_power_kw": st.column_config.NumberColumn(
                "Công suất ĐM (kW)", min_value=0.01, format="%.2f", required=True
            ),
            "rated_capacity": st.column_config.NumberColumn(
                "Năng lực ĐM", min_value=0.0, format="%.2f"
            ),
            "capacity_unit": st.column_config.TextColumn("Đơn vị", max_chars=50),
            "has_vfd": st.column_config.CheckboxColumn("Có VFD", default=False),
            "efficiency_rated": st.column_config.NumberColumn(
                "Hiệu suất (0-1)", min_value=0.001, max_value=1.0, step=0.01, format="%.3f"
            ),
            "operating_hours_yr": st.column_config.NumberColumn(
                "Giờ chạy/năm", min_value=0.0, max_value=8784.0, step=10.0, format="%.0f"
            ),
            "install_year": st.column_config.NumberColumn(
                "Năm lắp đặt", min_value=1900, max_value=2100, step=1, format="%d"
            ),
            "notes": st.column_config.TextColumn("Ghi chú", max_chars=4000),
        },
    )

    if st.button(
        "Lưu danh mục thiết bị",
        key=f"save_equipment_assets_{project_id}",
        type="primary",
    ):
        result = parse_asset_survey_dataframe(edited_df, row_offset=1)
        if result.errors:
            _show_import_errors(result.errors)
            return
        try:
            saved = db.replace_equipment_assets(project_id, result.assets)
        except (ValueError, db.StorageError) as exc:
            st.error(f"Không thể lưu danh mục thiết bị: {exc}")
            return

        st.session_state[f"_asset_flash_{project_id}"] = (
            f"Đã lưu {len(saved):,} thiết bị cho dự án hiện tại."
        )
        rev_key = f"_asset_editor_rev_{project_id}"
        st.session_state[rev_key] = editor_rev + 1
        st.rerun()


def render(store: dict[str, Any]) -> None:
    """Hiển thị trang quản lý Danh mục Thiết bị Hiện trường cho dự án hiện tại."""
    _page_heading(
        "Danh mục thiết bị hiện trường",
        "Quản lý hồ sơ thiết bị (Asset Register theo ISO 50002 / EN 16247) gắn với từng dự án.",
    )
    project_id = str(store["project_id"])
    project_name = str(store.get("project_name") or project_id)
    st.caption(f"Dự án hiện tại: **{project_name}** (`{project_id}`)")

    if flash := st.session_state.pop(f"_asset_flash_{project_id}", None):
        st.success(flash)

    saved_assets = db.list_equipment_assets(project_id)
    _render_asset_kpis(saved_assets)

    with st.container(border=True):
        _render_sample_and_template_controls(store, project_id)

    with st.container(border=True):
        _render_bulk_upload(project_id)

    with st.container(border=True):
        _render_asset_editor(project_id, saved_assets)
