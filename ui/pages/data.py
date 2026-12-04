"""Upload, mapping confirmation, and data quality page."""
from io import BytesIO
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st

from ui import backend
import db
import mapping as mapping_service
from analytics.dashboard import merge_historical_weather
from analytics.utils import reporting_timestamps
from mapping import CANONICAL_COLUMNS
from weather_api import (
    WEATHER_STATION_PRESETS,
    HistoricalWeatherSnapshot,
    WeatherAPIError,
    fetch_historical_weather,
)
from ui.components import _page_heading, _render_data_steps, _show_interval_quality
from ui.constants import PROJECT_ROOT, SAMPLE_FILES, UPLOAD_ERRORS
from ui.state import (
    _clear_dataset_state, _decision_scope_id, _derived_cache_key, _hash_upload,
    _invalidate_analysis_state, _invalidate_dataset_state, _invalidate_sheet_state,
    _on_upload_change, _read_upload_bytes, _session_cached,
)


def _apply_archive_weather(store: dict[str, Any], snapshot: HistoricalWeatherSnapshot) -> dict[str, int]:
    """Ghép thời tiết đã tải vào các bản dữ liệu dùng cho phân tích và kiểm toán."""
    stats: dict[str, int] = {}
    base_temp = float(store.get("config", {}).get("cdd_base_temp_c", 24.0))
    for frame_key in ("df", "clean_df", "measured_df"):
        frame = store.get(frame_key)
        if not isinstance(frame, pd.DataFrame):
            continue
        updated, frame_stats = merge_historical_weather(
            frame, snapshot.daily, cdd_base_temp_c=base_temp
        )
        if "outdoor_humidity_pct" not in updated.columns:
            updated["outdoor_humidity_pct"] = float("nan")
        # Giữ tên chuẩn cho phân tích và tên ngắn theo dữ liệu thời tiết cho xuất dữ liệu.
        updated["humidity_pct"] = updated["outdoor_humidity_pct"]
        updated.attrs["weather_source"] = "open-meteo-archive"
        store[frame_key] = updated
        if frame_key == "df":
            stats = frame_stats

    store["weather_source"] = "open-meteo-archive"
    store["weather_metadata"] = {
        "source": "open-meteo-archive",
        "latitude": snapshot.latitude,
        "longitude": snapshot.longitude,
        "timezone": snapshot.timezone,
        "date_start": snapshot.daily[0].day.isoformat() if snapshot.daily else None,
        "date_end": snapshot.daily[-1].day.isoformat() if snapshot.daily else None,
        "granularity": snapshot.granularity,
    }
    store["weather_applied_stats"] = stats
    for key in ("_derived_cache", "analysis_results", "report_export"):
        store.pop(key, None)
    return stats


def _show_archive_weather_enrichment(store: dict[str, Any]) -> None:
    """Hiển thị thao tác bổ sung khí hậu sau khi người dùng xác nhận mapping."""
    frame = store.get("df")
    if not isinstance(frame, pd.DataFrame) or "temp_c" in frame.columns:
        return
    if "timestamp" not in frame.columns:
        return
    valid_timestamps = reporting_timestamps(frame["timestamp"]).dropna()
    if valid_timestamps.empty:
        return

    st.markdown("**Bổ sung thời tiết lịch sử cho EnPI và M&V**")
    first_day = valid_timestamps.min().date().isoformat()
    last_day = valid_timestamps.max().date().isoformat()
    st.caption(f"Kỳ dữ liệu hợp lệ: {first_day} → {last_day}. Dữ liệu được ghép theo ngày địa phương.")

    station_names = ["Tùy chỉnh tọa độ", *WEATHER_STATION_PRESETS]
    station = st.selectbox(
        "Địa điểm / trạm thời tiết",
        station_names,
        key="data_weather_station",
    )
    selected = WEATHER_STATION_PRESETS.get(station)
    config = store.get("config", {})
    default_lat = selected[0] if selected else config.get("latitude", 10.7769)
    default_lon = selected[1] if selected else config.get("longitude", 106.7009)
    lat_col, lon_col, button_col = st.columns([1, 1, 1.8])
    latitude = lat_col.number_input(
        "Vĩ độ cơ sở (°)", min_value=-90.0, max_value=90.0, value=float(default_lat),
        step=0.0001, format="%.4f", key=f"data_weather_lat_{station}",
    )
    longitude = lon_col.number_input(
        "Kinh độ cơ sở (°)", min_value=-180.0, max_value=180.0, value=float(default_lon),
        step=0.0001, format="%.4f", key=f"data_weather_lon_{station}",
    )
    if button_col.button(
        "Tự động tải dữ liệu thời tiết lịch sử",
        key="data_weather_fetch_historical",
        type="primary",
        width="stretch",
    ):
        try:
            with st.spinner("Đang tải thời tiết lịch sử từ Open-Meteo Archive..."):
                snapshot = fetch_historical_weather(
                    float(latitude), float(longitude), first_day, last_day, "daily"
                )
                stats = _apply_archive_weather(store, snapshot)
        except (WeatherAPIError, ValueError) as exc:
            st.error(f"Không thể bổ sung thời tiết lịch sử: {exc}")
        else:
            st.success(
                f"Đã ghép thời tiết Archive cho {stats.get('matched_days', 0):,} ngày "
                f"({stats.get('filled_temp_rows', 0):,} dòng nhiệt độ, "
                f"{stats.get('filled_humidity_rows', 0):,} dòng độ ẩm)."
            )

def _register_source(
    filename: str, content: bytes, store: dict[str, Any], *, upload_id: str | None = None
) -> None:
    """Lưu tệp mới một lần và lấy tên các bảng Excel."""
    if upload_id is not None and upload_id == store.get("upload_file_id"):
        return

    fingerprint = _hash_upload(content)
    suffix = Path(filename).suffix.lower()
    same_source = (
        fingerprint == store.get("upload_fingerprint")
        and suffix == Path(store.get("filename", "")).suffix.lower()
    )
    if not same_source:
        _invalidate_dataset_state(store)
    elif store.get("filename") != filename:
        store.pop("report_export", None)
    store.update(
        filename=filename,
        upload_size_bytes=len(content),
        upload_fingerprint=fingerprint,
        upload_file_id=upload_id,
    )
    if same_source:
        return

    if suffix == ".xlsx":
        try:
            with pd.ExcelFile(BytesIO(content)) as workbook:
                store["upload_sheet_names"] = workbook.sheet_names
            store["workbook_content"] = content
        except UPLOAD_ERRORS as exc:
            store["upload_error"] = str(exc)
    else:
        _load_upload_draft(store, content)

def _load_upload_draft(store: dict[str, Any], content: bytes) -> None:
    """Đọc bảng đang chọn và tạo bản nháp ánh xạ cục bộ."""
    try:
        raw_df = _read_upload_bytes(store["filename"], content, store.get("upload_sheet", 0))
    except UPLOAD_ERRORS as exc:
        store["upload_error"] = str(exc)
        return
    customer_name = store.get("customer_name")
    suggested = mapping_service.suggest_mapping(raw_df, use_ai=False, customer_name=customer_name)
    store.update(raw_df=raw_df, mapping_seed=suggested, mapping=suggested.copy())
    if matched := mapping_service.find_mapping_template(raw_df, customer_name=customer_name):
        if matched_factors := matched.get("unit_factors"):
            store["draft_unit_factors"] = dict(matched_factors)
        store["applied_template_customer"] = matched["customer_name"]
    else:
        store.pop("applied_template_customer", None)

def _show_data_page(store: dict[str, Any]) -> None:
    """Hiển thị bước tải file, ánh xạ cột và kiểm tra dữ liệu."""
    _page_heading(
        "Nạp và ánh xạ dữ liệu",
        "Nhập số liệu tiêu thụ theo kỳ đo, xác nhận đơn vị và kiểm tra chất lượng trước khi phân tích.",
        entry=True,
    )

    with st.container(border=True):
        if store.get("upload_fingerprint"):
            upload_column, sample_column = st.container(), None
        else:
            upload_column, sample_column = st.columns([1.6, 1], gap="medium")
        upload_widget_revision = int(st.session_state.setdefault("upload_widget_revision", 0))
        upload_key = f"energy_data_upload_{upload_widget_revision}"
        uploaded_file = upload_column.file_uploader(
            "Tệp số liệu CSV hoặc XLSX",
            type=["csv", "xlsx"],
            key=upload_key,
            on_change=_on_upload_change,
            args=(upload_key,),
            help="CSV UTF-8/UTF-16 hoặc Excel XLSX.",
        )
        if uploaded_file is not None:
            _register_source(
                uploaded_file.name, uploaded_file.getvalue(), store,
                upload_id=getattr(uploaded_file, "file_id", None),
            )
        if sample_column is not None and not store.get("upload_fingerprint"):
            with sample_column:
                st.markdown("**Dữ liệu mẫu**")
                sample_name = st.selectbox("Loại dữ liệu mẫu theo ngày", tuple(SAMPLE_FILES), key="sample_variant")
                st.caption("Số liệu giả lập theo ngày về vận hành, điện, nhiệt, chi phí và phát thải.")
                daily_clicked = st.button("Dùng dữ liệu mẫu", key="load_sample_dataset", icon=":material/science:")
                hourly_clicked = st.button("Nạp mẫu theo giờ (TOU và M&V)", key="load_hourly_sample", icon=":material/schedule:")
                if daily_clicked or hourly_clicked:
                    filename = "sample_d_hourly.csv" if hourly_clicked else SAMPLE_FILES[sample_name]
                    path = PROJECT_ROOT / "data" / filename
                    try:
                        _register_source(path.name, path.read_bytes(), store)
                    except OSError as exc:
                        st.error(f"Không đọc được dữ liệu mẫu: {exc}")
                    else:
                        st.rerun()

        if sheet_names := store.get("upload_sheet_names"):
            current_sheet = store.get("upload_sheet")
            selected_sheet = st.selectbox(
                "Trang tính Excel",
                options=sheet_names,
                index=sheet_names.index(current_sheet) if current_sheet in sheet_names else 0,
                key=f"upload_sheet_{store['upload_fingerprint']}",
            )
            if selected_sheet != current_sheet:
                _invalidate_sheet_state(store)
                store["upload_sheet"] = selected_sheet
                _load_upload_draft(store, store["workbook_content"])

        if store.get("upload_fingerprint"):
            st.button(
                "Xóa bộ dữ liệu",
                key="clear_energy_dataset",
                on_click=_clear_dataset_state,
            )
        if upload_error := store.get("upload_error"):
            st.error(f"Không đọc được file: {upload_error}")

    raw_df = store.get("raw_df")
    has_data = isinstance(raw_df, pd.DataFrame)
    current_step = 3 if store.get("mapping_confirmed") else 2 if has_data else 1
    _render_data_steps(current_step)
    if not isinstance(raw_df, pd.DataFrame):
        return

    file_size_kib = float(store.get("upload_size_bytes", 0)) / 1024
    sheet_label = f" · Trang tính {store['upload_sheet']}" if store.get("upload_sheet") else ""
    st.caption(
        f"Tệp {store.get('filename', 'đã tải lên')}{sheet_label} · {file_size_kib:,.1f} KiB · "
        f"{len(raw_df):,} dòng · {len(raw_df.columns):,} cột · "
        f"{int(raw_df.isna().sum().sum()):,} ô trống"
    )

    mapping_column, guide_column = st.columns([1.55, 1], gap="medium")
    with mapping_column:
        st.markdown("**Ánh xạ các cột dữ liệu**")
        if st.button(
            "Đề xuất ánh xạ bằng Gemini",
            key=f"resuggest_{store['upload_fingerprint']}",
            disabled=not store.get("gemini_model"),
            help="Chỉ gửi tên cột cho Gemini. Gợi ý ban đầu dùng từ khóa trên máy này.",
        ):
            with st.spinner("Đang đề xuất ánh xạ..."):
                store["mapping"] = mapping_service.suggest_mapping(raw_df, preferred_model=store["gemini_model"])
            store["mapping_seed"] = store["mapping"].copy()
            store["mapping_revision"] = int(store.get("mapping_revision", 0)) + 1
            st.info("Đã cập nhật đề xuất. Kiểm tra tên cột và đơn vị trước khi xác nhận.")
        editor_key = (
            f"mapping_editor_{store['upload_fingerprint']}_"
            f"{store.get('mapping_revision', 0)}"
        )
        # Streamlit xóa widget khi rời trang. Khởi tạo lại từ bản nháp đã lưu.
        if editor_key not in st.session_state:
            store["mapping_seed"] = store.get("mapping", {}).copy()
        suggested_mapping = store.get("mapping_seed", store.get("mapping", {}))
        editor_df = pd.DataFrame(
            {
                "Cột nguồn": list(raw_df.columns),
                "Tên cột chuẩn": [
                    suggested_mapping.get(str(column), "unmapped")
                    for column in raw_df.columns
                ],
            }
        )
        edited_df = st.data_editor(
            editor_df,
            column_config={
                "Tên cột chuẩn": st.column_config.SelectboxColumn(
                    "Tên cột chuẩn",
                    options=[*CANONICAL_COLUMNS, "unmapped"],
                    required=True,
                )
            },
            disabled=["Cột nguồn"],
            hide_index=True,
            width="stretch",
            key=editor_key,
        )
        current_mapping = {
            str(row["Cột nguồn"]): str(row["Tên cột chuẩn"])
            for _, row in edited_df.iterrows()
        }

        unit_warnings = _session_cached(
            store,
            _derived_cache_key(store, "unit_warnings", tuple(sorted(current_mapping.items()))),
            lambda: mapping_service.detect_unit_issues(raw_df, current_mapping),
        )
        unit_factors: dict[str, float] = {}
        saved_factors = store.get("draft_unit_factors", {})
        for warning in unit_warnings:
            st.warning(f"{warning['column']}: {warning['warning']}")
            unit_key = (
                f"unit_{store['upload_fingerprint']}_{store.get('upload_sheet')}_"
                f"{warning['column']}"
            )
            st.session_state.setdefault(unit_key, warning["column"] in saved_factors)
            confirmed_unit = st.checkbox(
                f"Xác nhận {warning['column']} là {warning['unit']} và đổi sang kWh (×{warning['factor']:g})",
                key=unit_key,
            )
            if confirmed_unit:
                unit_factors[warning["column"]] = warning["factor"]

        mapping_changed = (
            store.get("mapping_confirmed")
            and (
                current_mapping != store.get("confirmed_mapping")
                or unit_factors != store.get("confirmed_unit_factors")
            )
        )
        if mapping_changed:
            _invalidate_analysis_state(store)
            st.info("Ánh xạ hoặc đơn vị đã đổi. Xác nhận lại để cập nhật phân tích.")
        store["mapping"] = current_mapping
        store["draft_unit_factors"] = unit_factors

        if applied_customer := store.get("applied_template_customer"):
            st.caption(f"Đã tự động áp dụng template mapping đã lưu cho: {applied_customer}.")
        template_col, save_tpl_col, load_tpl_col = st.columns([1.8, 1, 1])
        customer_name = template_col.text_input(
            "Tên khách hàng / nhà máy (tùy chọn)",
            value=str(store.get("customer_name", "")),
            placeholder="Ví dụ: Nhà máy Bình Dương",
            key=f"mapping_customer_{store['upload_fingerprint']}",
        ).strip()
        store["customer_name"] = customer_name
        if save_tpl_col.button(
            "Lưu template",
            key=f"save_template_{store['upload_fingerprint']}",
            width="stretch",
            disabled=not customer_name,
        ):
            try:
                mapping_service.save_mapping_template(customer_name, raw_df, current_mapping, unit_factors)
            except (ValueError, db.StorageError) as exc:
                st.error(f"Không lưu được template: {exc}")
            else:
                store["applied_template_customer"] = customer_name
                st.success(f"Đã lưu template mapping cho {customer_name}.")
        if load_tpl_col.button(
            "Nạp template",
            key=f"load_template_{store['upload_fingerprint']}",
            width="stretch",
            disabled=not customer_name,
        ):
            if loaded := mapping_service.load_mapping_template(customer_name, raw_df):
                loaded_map = dict(loaded["mapping"])
                store["mapping"] = {
                    str(col): loaded_map.get(str(col), current_mapping.get(str(col), "unmapped"))
                    for col in raw_df.columns
                }
                store["mapping_seed"] = store["mapping"].copy()
                store["draft_unit_factors"] = dict(loaded.get("unit_factors", {}))
                store["applied_template_customer"] = loaded["customer_name"]
                store["mapping_revision"] = int(store.get("mapping_revision", 0)) + 1
                st.rerun()
            else:
                st.info(f"Chưa tìm thấy template phù hợp cho {customer_name}.")

        if st.button(
            "Xác nhận mapping",
            type="primary",
            key=f"confirm_{store['upload_fingerprint']}",
            width="stretch",
            disabled=bool(store.get("mapping_confirmed")),
        ):
            try:
                mapped_df = mapping_service.apply_mapping(raw_df, current_mapping, unit_factors,
                                          cdd_base_temp_c=store["config"]["cdd_base_temp_c"])
                validation_errors = mapping_service.validate_mapped_data(mapped_df)
                if validation_errors:
                    raise ValueError(" ".join(validation_errors))
                quality_store = {
                    "df": mapped_df,
                    "config": store["config"],
                    "run_scope_id": store["run_scope_id"],
                }
                quality_response = backend.run_tool("data_quality", {}, quality_store)
                if "run_id" not in quality_response:
                    raise ValueError(quality_response.get("error", "Không thể làm sạch dữ liệu."))
                if isinstance(quality_response.get("result"), dict) and "error" in quality_response["result"]:
                    raise ValueError(quality_response["result"]["error"])
                cleaned_df = quality_store["clean_df"]
                validation_errors = mapping_service.validate_mapped_data(cleaned_df)
                if validation_errors:
                    raise ValueError(" ".join(validation_errors))
                store.update(
                    df=cleaned_df,
                    clean_df=cleaned_df,
                    measured_df=mapped_df,
                    quality_report=quality_response["result"],
                    quality_run_id=quality_response["run_id"],
                    confirmed_mapping=current_mapping.copy(),
                    confirmed_unit_factors=unit_factors.copy(),
                    mapping_confirmed=True,
                    analysis_results={"quality": quality_response},
                )
                store["decision_scope_id"] = _decision_scope_id(store)
                st.success("Đã xác nhận mapping và làm sạch dữ liệu.")
            except (ValueError, KeyError) as exc:
                st.error(f"Không thể áp dụng mapping: {exc}")

        if store.get("mapping_confirmed") and store.get("quality_report"):
            st.markdown("**Báo cáo chất lượng dữ liệu**")
            report_df = pd.DataFrame.from_dict(store["quality_report"], orient="index")
            report_df.index.name = "Cột điện"
            report_df = report_df.rename(
                columns={
                    "removed": "Giá trị bị loại",
                    "interpolated": "Giá trị nội suy",
                    "missing": "Còn thiếu",
                }
            )
            st.caption(f"Nguồn kiểm tra chất lượng · run_id {store['quality_run_id']}")
            st.dataframe(report_df, width="stretch")
            _show_interval_quality(store["clean_df"].attrs.get("measurement_interval_quality", {}))
            if st.button("Mở Dashboard", key=f"open_dashboard_{store['upload_fingerprint']}"):
                st.session_state["active_page"] = "Dashboard"
                st.rerun()
        elif store.get("mapping_confirmed"):
            st.info("Không có cột điện cần kiểm tra chất lượng.")

        if store.get("mapping_confirmed"):
            _show_archive_weather_enrichment(store)

        if store.get("mapping_confirmed") and isinstance(store.get("df"), pd.DataFrame):
            mapping_issues = store.get("measured_df", store["df"]).attrs.get("mapping_issues", {})
            if mapping_issues:
                st.warning("Có giá trị cần kiểm tra sau ánh xạ. Xem số lượng theo cột ở bảng bên dưới.")
                st.dataframe(
                    pd.DataFrame(mapping_issues.items(), columns=["Cột chuẩn", "Số giá trị"]),
                    hide_index=True,
                    width="stretch",
                )
            with st.expander("Xem trước dữ liệu sau chuẩn hóa"):
                normalized_df = store["df"]
                st.caption(
                    f"{len(normalized_df):,} dòng · {len(normalized_df.columns):,} cột chuẩn · "
                    f"{int(normalized_df.isna().sum().sum()):,} ô trống"
                )
                preview = normalized_df.head(10).copy()
                preview.attrs.clear()
                st.dataframe(preview, hide_index=True, width="stretch")

    with guide_column, st.container(border=True):
        st.markdown(
            """
                <div class="ve-hint-card">
                  <strong>⚡ Gợi ý dữ liệu</strong>
                  <p>✓ Thời gian (datetime)</p>
                  <p>✓ Điện năng (kWh)</p>
                  <p>✓ Sản lượng (nếu có)</p>
                  <p>✓ Nhiệt độ hoặc biến liên quan</p>
                </div>
                """,
            unsafe_allow_html=True,
        )
        st.caption("Dữ liệu xem trước")
        st.dataframe(raw_df.head(6), hide_index=True, width="stretch")
        st.info("Kiểm tra đơn vị và mapping trước khi xác nhận để cập nhật phân tích.")
def render(store: dict[str, Any]) -> None:
    _show_data_page(store)
