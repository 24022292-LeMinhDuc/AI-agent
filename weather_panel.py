"""Bảng thời tiết lịch sử, ngày độ (CDD/HDD) và theo dõi thời tiết theo giờ cho Dashboard."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from math import isfinite
from typing import Any
from zoneinfo import ZoneInfo

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from tools import (
    merge_historical_weather,
    reporting_timestamps,
    weather_sensitivity_analysis,
)
from weather_api import (
    WEATHER_STATION_PRESETS,
    HistoricalWeatherSnapshot,
    WeatherAPIError,
    WeatherSnapshot,
    fetch_historical_daily_weather,
    fetch_hourly_weather,
)

Location = tuple[str, float, float]
DEMO_LOCATION: Location = ("TP. Hồ Chí Minh (mẫu)", 10.7769, 106.7009)
ERROR_RETRY_DELAY = timedelta(minutes=5)

_REGIME_MESSAGES = {
    "cooling_dominated": (
        "Phụ tải chịu chi phối bởi **làm lạnh** (Cooling-dominated). "
        "Gợi ý mô hình EnB: **3PC** (Change-Point làm lạnh) hoặc biến **CDD**."
    ),
    "heating_dominated": (
        "Phụ tải chịu chi phối bởi **sưởi ấm** (Heating-dominated). "
        "Gợi ý mô hình EnB: **3PH** (Change-Point sưởi) hoặc biến **HDD**."
    ),
    "dual_thermal": (
        "Phụ tải nhạy cảm **cả nóng và lạnh**. "
        "Gợi ý mô hình EnB: **5P** hoặc **4P** theo ASHRAE 14."
    ),
    "weather_independent": (
        "Tiêu thụ điện **ít phụ thuộc nhiệt độ ngoài trời** (tải công nghệ/sản xuất chi phối). "
        "Gợi ý mô hình EnB: **OLS** theo sản lượng hoặc giờ vận hành."
    ),
    "insufficient_data": (
        "Chưa đủ số ngày ghép cặp điện – nhiệt độ (cần ≥ 7 ngày có biến thiên) để phân loại chế độ nhiệt."
    ),
}


@st.cache_data(ttl=7200, max_entries=128, show_spinner=False)
def _cached_hourly_weather(latitude: float, longitude: float, hour: int) -> WeatherSnapshot:
    """Dùng cùng một phản hồi cho tọa độ và giờ UTC đang theo dõi."""
    return fetch_hourly_weather(latitude, longitude)


@st.cache_data(ttl=86400, max_entries=64, show_spinner=False)
def _cached_historical_weather(
    latitude: float, longitude: float, start_date: str, end_date: str
) -> HistoricalWeatherSnapshot:
    """Lưu cache thời tiết lịch sử theo ngày cho tọa độ và kỳ kiểm toán."""
    return fetch_historical_daily_weather(latitude, longitude, start_date, end_date)


def _refresh_weather(
    state: dict[str, Any], location: Location, now: datetime
) -> tuple[WeatherSnapshot | None, str | None]:
    """Tải dữ liệu khi sang giờ và giữ kết quả cùng tọa độ khi API lỗi."""
    _, latitude, longitude = location
    coordinates = (latitude, longitude)
    if state.get("coordinates") != coordinates:
        state.clear()
        state["coordinates"] = coordinates

    hour = int(now.timestamp()) // 3600
    retry_after = state.get("retry_after")
    if state.get("hour") != hour and (retry_after is None or now >= retry_after):
        try:
            state["snapshot"] = _cached_hourly_weather(latitude, longitude, hour)
        except (WeatherAPIError, ValueError) as exc:
            state["error"] = str(exc)
            state["retry_after"] = now + ERROR_RETRY_DELAY
        else:
            state["hour"] = hour
            state.pop("error", None)
            state.pop("retry_after", None)
    return state.get("snapshot"), state.get("error")


def _make_location(name: str, latitude: Any, longitude: Any) -> Location | None:
    """Kiểm tra tọa độ nhập qua biểu mẫu hoặc cấu hình khởi động."""
    values = ((latitude, 90), (longitude, 180))
    if any(
        type(value) not in (int, float) or not -limit <= value <= limit or not isfinite(value)
        for value, limit in values
    ):
        return None
    point = name.strip() or f"{latitude:.4f}°, {longitude:.4f}°"
    return point, round(float(latitude), 4), round(float(longitude), 4)


def _temperature_figure(snapshot: WeatherSnapshot) -> go.Figure:
    """Vẽ nhiệt độ với trục thời gian thực và nhãn giờ tại điểm tra cứu."""
    figure = go.Figure()
    for forecast, title, color, dash in (
        (False, "Các giờ gần đây · mô hình", "#138676", "solid"),
        (True, "Dự báo tại lần tải", "#436f94", "dash"),
    ):
        readings = [reading for reading in snapshot.hourly if reading.is_forecast == forecast]
        if not readings:
            continue
        figure.add_scatter(
            x=[int(reading.timestamp.timestamp() * 1000) for reading in readings],
            y=[reading.temperature_c for reading in readings],
            customdata=[reading.timestamp.strftime("%d/%m %H:%M %z") for reading in readings],
            name=title,
            mode="lines+markers",
            line={"color": color, "dash": dash, "width": 2},
            marker={"size": 4},
            hovertemplate="%{customdata}<br>%{y:.1f} °C<extra>" + title + "</extra>",
        )

    ticks = snapshot.hourly[::8]
    figure.update_xaxes(
        type="date",
        tickvals=[int(reading.timestamp.timestamp() * 1000) for reading in ticks],
        ticktext=[reading.timestamp.strftime("%d/%m %H:%M") for reading in ticks],
        title_text="Giờ địa phương",
    )
    figure.update_yaxes(title_text="Nhiệt độ (°C)", gridcolor="#e8efed")
    figure.update_layout(
        height=320,
        paper_bgcolor="#ffffff",
        plot_bgcolor="#ffffff",
        margin={"t": 60, "b": 55, "l": 55, "r": 20},
        legend={"orientation": "h", "y": 1.15},
    )
    return figure


def _sensitivity_figure(sensitivity: dict[str, Any]) -> go.Figure:
    """Vẽ biểu đồ phân tán điện năng ngày theo nhiệt độ ngoài trời."""
    points = sensitivity.get("daily_points", [])
    figure = go.Figure()
    figure.add_scatter(
        x=[item["temp_c"] for item in points],
        y=[item["kwh_total"] for item in points],
        customdata=[item["date"] for item in points],
        mode="markers",
        name="Ngày đo",
        marker={"color": "#138676", "size": 6, "opacity": 0.72},
        hovertemplate="%{customdata}<br>Nhiệt độ: %{x:.1f} °C<br>Điện: %{y:,.0f} kWh<extra></extra>",
    )
    cdd_base = sensitivity.get("cdd_base_temp_c")
    if isinstance(cdd_base, (int, float)):
        figure.add_vline(
            x=float(cdd_base),
            line_dash="dash",
            line_color="#d97736",
            annotation_text=f"Nền CDD {cdd_base:g} °C",
            annotation_position="top right",
        )
    figure.update_xaxes(title_text="Nhiệt độ ngoài trời TB ngày (°C)", gridcolor="#e8efed")
    figure.update_yaxes(title_text="Tổng điện năng (kWh/ngày)", gridcolor="#e8efed")
    figure.update_layout(
        height=300,
        paper_bgcolor="#ffffff",
        plot_bgcolor="#ffffff",
        margin={"t": 35, "b": 45, "l": 60, "r": 20},
        showlegend=False,
    )
    return figure


@st.fragment(run_every="1min")
def _show_weather_snapshot(state: dict[str, Any], location: Location) -> None:
    """Kiểm tra giờ hiện tại mà không chạy lại các phép tính năng lượng."""
    now = datetime.now(UTC)
    snapshot, error = _refresh_weather(state, location, now)
    if error:
        message = f"{error} Đang hiển thị lần tải gần nhất." if snapshot else error
        st.warning(message)
    if snapshot is None:
        return

    current = snapshot.current
    temperature = "—" if current.temperature_c is None else f"{current.temperature_c:.1f} °C"
    humidity = "—" if current.humidity_pct is None else f"{current.humidity_pct:.0f}%"
    temperature_col, humidity_col = st.columns(2)
    temperature_col.metric("Nhiệt độ hiện tại · mô hình", temperature, border=True)
    humidity_col.metric("Độ ẩm tương đối · mô hình", humidity, border=True)
    fetched = snapshot.fetched_at.astimezone(ZoneInfo(snapshot.timezone))
    st.caption(
        f"Mốc hiện tại {current.timestamp:%d/%m/%Y %H:%M} · "
        f"Tải lúc {fetched:%d/%m/%Y %H:%M} · {snapshot.timezone}"
    )
    st.plotly_chart(
        _temperature_figure(snapshot),
        width="stretch",
        alt="Nhiệt độ theo giờ, nét liền cho các giờ gần đây và nét đứt cho các giờ dự báo.",
        key="weather_temperature_chart",
    )


def _show_location_form(state: dict[str, Any], location: Location | None) -> None:
    """Xác nhận tọa độ trước khi gửi yêu cầu tới nguồn thời tiết."""
    st.caption("Nhập tọa độ điểm cần theo dõi hoặc thử với vị trí mẫu. Tọa độ được gửi tới Open-Meteo.")
    with st.form("weather_location_form"):
        name = st.text_input("Tên địa điểm", value=location[0] if location else "", key="weather_name")
        lat_col, lon_col = st.columns(2)
        latitude = lat_col.number_input(
            "Vĩ độ (°)", min_value=-90.0, max_value=90.0, value=location[1] if location else None,
            step=0.0001, format="%.4f", key="weather_latitude",
        )
        longitude = lon_col.number_input(
            "Kinh độ (°)", min_value=-180.0, max_value=180.0, value=location[2] if location else None,
            step=0.0001, format="%.4f", key="weather_longitude",
        )
        if st.form_submit_button("Áp dụng vị trí", type="primary", key="weather_save_location"):
            updated = _make_location(name, latitude, longitude)
            if updated is None:
                st.error("Nhập đủ vĩ độ và kinh độ hợp lệ.")
            else:
                state.update(location=updated, editing=False)
                st.rerun()
    if st.button("Dùng vị trí mẫu", key="weather_use_demo"):
        state.update(location=DEMO_LOCATION, editing=False)
        st.rerun()


def _apply_weather_to_store(
    store: dict[str, Any],
    *,
    cdd_base: float,
    hdd_base: float,
    daily_records: tuple[Any, ...] | None = None,
    overwrite_existing: bool = False,
) -> dict[str, int] | None:
    """Cập nhật nền nhiệt CDD/HDD và ghép thời tiết lịch sử nếu được yêu cầu."""
    config = store.setdefault("config", {})
    config["cdd_base_temp_c"] = float(cdd_base)
    config["hdd_base_temp_c"] = float(hdd_base)

    stats: dict[str, int] | None = None
    for frame_key in ("df", "measured_df", "clean_df"):
        frame = store.get(frame_key)
        if not isinstance(frame, pd.DataFrame):
            continue
        if daily_records is not None:
            updated, frame_stats = merge_historical_weather(
                frame,
                daily_records,
                cdd_base_temp_c=cdd_base,
                overwrite_existing=overwrite_existing,
            )
            store[frame_key] = updated
            if frame_key == "df":
                stats = frame_stats
        elif "temp_c" in frame.columns:
            updated = frame.copy()
            temp = pd.to_numeric(updated["temp_c"], errors="coerce")
            updated["cdd"] = (temp - float(cdd_base)).clip(lower=0.0)
            store[frame_key] = updated

    if daily_records is not None:
        store["weather_source"] = "open-meteo-archive"
    for cache_key in ("_derived_cache", "analysis_results", "report_export"):
        store.pop(cache_key, None)
    return stats


def _show_historical_audit_weather(store: dict[str, Any] | None, state: dict[str, Any]) -> None:
    """Hiển thị phân tích ngày độ (CDD/HDD), độ nhạy nhiệt và đồng bộ thời tiết lịch sử."""
    if not isinstance(store, dict) or not store.get("mapping_confirmed") or not isinstance(store.get("df"), pd.DataFrame):
        st.info(
            "Tải và xác nhận dữ liệu năng lượng trong tab **Dữ liệu** để đối chiếu nhiệt độ lịch sử, "
            "tính CDD/HDD theo chuẩn ASHRAE/RETScreen và bổ sung dữ liệu Open-Meteo ERA5 khi tệp thiếu cột nhiệt độ."
        )
        return

    df = store["df"]
    kwh_cols = [str(col) for col in df.columns if str(col).startswith("kwh_")]
    config = store.setdefault("config", {})
    cdd_default = float(config.get("cdd_base_temp_c", 24.0))
    hdd_default = float(config.get("hdd_base_temp_c", 18.0))

    has_temp = "temp_c" in df.columns and pd.to_numeric(df["temp_c"], errors="coerce").notna().any()
    weather_source = store.get("weather_source", "file" if has_temp else "missing")
    source_label = {
        "file": "Số đo nhiệt độ từ tệp tải lên",
        "open-meteo-archive": "Đã bổ sung dữ liệu tái phân tích Open-Meteo (ERA5 / mô hình)",
        "missing": "Chưa có dữ liệu nhiệt độ trong bộ dữ liệu hiện tại",
    }.get(weather_source, str(weather_source))
    st.caption(f"Nguồn dữ liệu khí hậu hiện tại: **{source_label}**.")

    base_col1, base_col2, apply_col = st.columns([1, 1, 1.1])
    cdd_base = base_col1.number_input(
        "Nhiệt độ nền CDD (°C)",
        min_value=10.0, max_value=35.0, value=cdd_default, step=0.5, format="%.1f",
        key="weather_cdd_base_input",
        help="Chuẩn VN thường dùng 24,0 °C; ASHRAE / Portfolio Manager thường dùng 18,3 °C (65 °F).",
    )
    hdd_base = base_col2.number_input(
        "Nhiệt độ nền HDD (°C)",
        min_value=5.0, max_value=25.0, value=hdd_default, step=0.5, format="%.1f",
        key="weather_hdd_base_input",
    )
    apply_col.write("")
    apply_col.write("")
    if apply_col.button("Cập nhật nền CDD/HDD", key="weather_apply_degree_base", width="stretch"):
        _apply_weather_to_store(store, cdd_base=cdd_base, hdd_base=hdd_base)
        st.rerun()

    if has_temp:
        derived_cache = store.setdefault("_derived_cache", {})
        cache_key = ("weather_sensitivity", id(df), float(cdd_base), float(hdd_base))
        sensitivity = derived_cache.get(cache_key)
        if sensitivity is None:
            sensitivity = weather_sensitivity_analysis(
                df, kwh_cols, cdd_base_temp_c=cdd_base, hdd_base_temp_c=hdd_base
            )
            derived_cache[cache_key] = sensitivity

        t_mean = sensitivity.get("average_temp_c")
        t_min = sensitivity.get("min_temp_c")
        t_max = sensitivity.get("max_temp_c")
        cdd_total = sensitivity.get("cdd_total")
        hdd_total = sensitivity.get("hdd_total")
        r2_temp = sensitivity.get("r2_temp")
        temp_days = sensitivity.get("temp_days", 0)
        total_days = sensitivity.get("total_days", 0)

        m1, m2, m3, m4 = st.columns(4)
        m1.metric(
            "Nhiệt độ TB (°C)",
            "—" if t_mean is None else f"{t_mean:.1f} °C",
            delta=None if t_min is None or t_max is None else f"{t_min:.1f} – {t_max:.1f} °C",
            delta_color="off",
            border=True,
        )
        m2.metric(
            f"Tổng CDD (>{cdd_base:g}°C)",
            "—" if cdd_total is None else f"{cdd_total:,.1f}",
            border=True,
        )
        m3.metric(
            f"Tổng HDD (<{hdd_base:g}°C)",
            "—" if hdd_total is None else f"{hdd_total:,.1f}",
            border=True,
        )
        m4.metric(
            "Độ nhạy nhiệt (R²)",
            "—" if r2_temp is None else f"{r2_temp:.3f}",
            delta=f"{temp_days}/{total_days} ngày có số đo",
            delta_color="off",
            border=True,
        )
        st.info(_REGIME_MESSAGES.get(str(sensitivity.get("regime")), _REGIME_MESSAGES["insufficient_data"]))
        if sensitivity.get("daily_points"):
            st.plotly_chart(
                _sensitivity_figure(sensitivity),
                width="stretch",
                key="weather_sensitivity_chart",
            )

    if "timestamp" not in df.columns:
        return
    valid_days = reporting_timestamps(df["timestamp"]).dropna().dt.normalize()
    if valid_days.empty:
        return
    start_iso = valid_days.min().date().isoformat()
    end_iso = valid_days.max().date().isoformat()

    st.divider()
    st.markdown("**Đồng bộ thời tiết lịch sử theo vị trí cơ sở (Open-Meteo ERA5)**")
    st.caption(
        f"Kỳ dữ liệu: **{start_iso}** → **{end_iso}**. Dùng khi tệp công tơ thiếu nhiệt độ ngoài trời "
        "hoặc cần điền ngày bị khuyết để chạy hồi quy CDD/HDD và ASHRAE 14."
    )
    station_options = ["Tùy chỉnh tọa độ", *WEATHER_STATION_PRESETS.keys()]
    station = st.selectbox("Trạm / Tỉnh thành", station_options, key="weather_hist_station")
    preset_coords = WEATHER_STATION_PRESETS.get(station)
    default_lat = preset_coords[0] if preset_coords else (
        state["location"][1] if state.get("location") else DEMO_LOCATION[1]
    )
    default_lon = preset_coords[1] if preset_coords else (
        state["location"][2] if state.get("location") else DEMO_LOCATION[2]
    )
    lat_col, lon_col, btn_col = st.columns([1, 1, 1.2])
    hist_lat = lat_col.number_input(
        "Vĩ độ cơ sở (°)", min_value=-90.0, max_value=90.0,
        value=float(default_lat), step=0.0001, format="%.4f", key="weather_hist_lat",
    )
    hist_lon = lon_col.number_input(
        "Kinh độ cơ sở (°)", min_value=-180.0, max_value=180.0,
        value=float(default_lon), step=0.0001, format="%.4f", key="weather_hist_lon",
    )
    btn_col.write("")
    btn_col.write("")
    if btn_col.button("Tải thời tiết lịch sử", key="weather_fetch_historical", width="stretch"):
        try:
            snapshot = _cached_historical_weather(
                round(float(hist_lat), 4), round(float(hist_lon), 4), start_iso, end_iso
            )
        except (WeatherAPIError, ValueError) as exc:
            st.error(str(exc))
        else:
            store["weather_preview"] = snapshot
            store["weather_preview_range"] = (start_iso, end_iso)

    preview: HistoricalWeatherSnapshot | None = (
        store.get("weather_preview")
        if store.get("weather_preview_range") == (start_iso, end_iso)
        else None
    )
    if preview is not None:
        temps = [item.temp_mean_c for item in preview.daily if item.temp_mean_c is not None]
        mean_preview = sum(temps) / len(temps) if temps else None
        st.success(
            f"Đã tải {len(preview.daily)} ngày từ Open-Meteo ({preview.timezone})"
            + (f" · Nhiệt độ TB {mean_preview:.1f} °C." if mean_preview is not None else ".")
        )
        overwrite = st.checkbox(
            "Ghi đè giá trị nhiệt độ/độ ẩm đã có trong tệp",
            value=not has_temp,
            key="weather_hist_overwrite",
        )
        if st.button("Áp dụng vào phiên phân tích", type="primary", key="weather_apply_historical"):
            stats = _apply_weather_to_store(
                store,
                cdd_base=cdd_base,
                hdd_base=hdd_base,
                daily_records=preview.daily,
                overwrite_existing=overwrite,
            )
            store["weather_applied_stats"] = stats
            st.rerun()

    if applied_stats := store.get("weather_applied_stats"):
        st.caption(
            f"Đã ghép {applied_stats['matched_days']} ngày lịch sử "
            f"({applied_stats['filled_temp_rows']} dòng nhiệt độ, "
            f"{applied_stats['filled_humidity_rows']} dòng độ ẩm)."
        )


def show_weather_panel(
    store: dict[str, Any] | None = None,
    config: dict[str, Any] | None = None,
) -> None:
    """Hiển thị phân tích thời tiết lịch sử (CDD/HDD) và thời tiết theo giờ (vận hành)."""
    state: dict[str, Any] = st.session_state.setdefault("hourly_weather", {})
    if "location" not in state:
        settings = config if isinstance(config, dict) else {}
        state["location"] = _make_location(
            str(settings.get("location_name") or ""), settings.get("latitude"), settings.get("longitude")
        )
    location = state["location"]
    dataset_missing_temp = (
        isinstance(store, dict)
        and bool(store.get("mapping_confirmed"))
        and isinstance(store.get("df"), pd.DataFrame)
        and "temp_c" not in store["df"].columns
    )
    expanded = location is not None or dataset_missing_temp
    with st.expander("Thời tiết, Ngày độ (CDD/HDD) & Vị trí cơ sở", expanded=expanded):
        st.caption(
            "Nguồn khí tượng [Open-Meteo](https://open-meteo.com/) (mô hình / ERA5). "
            "Phân tích EnPI và đường cơ sở ưu tiên số đo tại cơ sở khi có trong tệp."
        )
        tab_audit, tab_live = st.tabs([
            "Thời tiết lịch sử & Ngày độ (Kiểm toán)",
            "Thời tiết hiện tại & Dự báo 24h",
        ])
        with tab_audit:
            _show_historical_audit_weather(store, state)
        with tab_live:
            if location is not None:
                site_col, edit_col, stop_col = st.columns([2, 1, 1])
                site_col.text(location[0])
                if edit_col.button("Đổi vị trí", key="weather_edit_location"):
                    state["editing"] = not state.get("editing", False)
                if stop_col.button("Ngừng theo dõi", key="weather_stop"):
                    state.update(location=None, editing=False)
                    state.pop("fetch", None)
                    st.rerun()
            if location is None or state.get("editing"):
                _show_location_form(state, location)
            if location is not None:
                _show_weather_snapshot(state.setdefault("fetch", {}), location)


def show_hourly_weather(config: dict[str, Any] | None = None) -> None:
    """Điểm vào tương thích cho bảng thời tiết độc lập với dữ liệu năng lượng."""
    show_weather_panel(None, config)
