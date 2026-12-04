"""Energy dashboard page and chart builders."""
from typing import Any

import pandas as pd
import plotly.graph_objects as go
import plotly.subplots
import streamlit as st

from energy_baseline import DEFAULT_HDD_BASE_TEMP_C
from report import audit_summary_rows
from tools import TOTAL_METER, submeter_columns, total_meter_columns
from ui.components import _page_heading, _show_interval_quality, _show_mapping_guide
from ui.constants import CATEGORY_LABELS, METER_COLORS
from ui.state import _derived_cache_key, _format_value, _handoff_to_chat, _session_cached

from ui import backend


def _build_dashboard_figure(aggregated: pd.DataFrame, kwh_cols: list[str]) -> go.Figure:
    """Dựng biểu đồ tổng điện, sản lượng và nhiệt độ ngoài trời."""
    panels = [("energy", "Điện năng tiêu thụ")]
    if "production_t" in aggregated.columns and aggregated["production_t"].notna().any():
        panels.append(("production", "Sản lượng"))
    if "temp_c" in aggregated.columns and aggregated["temp_c"].notna().any():
        panels.append(("temperature", "Nhiệt độ ngoài trời (°C)"))
    panel_weights = {"energy": 0.6, "production": 0.2, "temperature": 0.2}
    heights = [panel_weights[name] for name, _ in panels]
    normalized_heights = [weight / sum(heights) for weight in heights]
    figure = plotly.subplots.make_subplots(
        rows=len(panels),
        cols=1,
        shared_xaxes=True,
        vertical_spacing=0.08 if len(panels) > 1 else 0,
        row_heights=normalized_heights,
        subplot_titles=[title for _, title in panels],
    )
    for column in submeter_columns(kwh_cols):
        figure.add_trace(
            go.Bar(
                x=aggregated["timestamp"],
                y=aggregated[column],
                name=CATEGORY_LABELS.get(column, column),
                marker_color=METER_COLORS.get(column),
            ),
            row=1,
            col=1,
        )
    figure.add_trace(
        go.Scatter(
            x=aggregated["timestamp"],
            y=aggregated["kwh_total"],
            name="Tổng điện",
            mode="lines",
            line={"color": "#183b3a", "width": 2},
        ),
        row=1,
        col=1,
    )
    panel_rows = {name: index for index, (name, _) in enumerate(panels, start=1)}
    if "production" in panel_rows:
        figure.add_trace(
            go.Scatter(
                x=aggregated["timestamp"],
                y=aggregated["production_t"],
                name="Sản lượng (tấn)",
                mode="lines",
                line={"color": "#4275a0"},
            ),
            row=panel_rows["production"],
            col=1,
        )
        figure.update_yaxes(title_text="Tấn", row=panel_rows["production"], col=1)
    if "temperature" in panel_rows:
        figure.add_trace(
            go.Scatter(
                x=aggregated["timestamp"],
                y=aggregated["temp_c"],
                name="Nhiệt độ (°C)",
                mode="lines",
                line={"color": "#d97736", "width": 2},
            ),
            row=panel_rows["temperature"],
            col=1,
        )
        figure.update_yaxes(title_text="°C", row=panel_rows["temperature"], col=1)
    figure.update_layout(
        height=330 + 135 * (len(panels) - 1),
        barmode="stack",
        paper_bgcolor="#ffffff",
        plot_bgcolor="#ffffff",
        hovermode="x unified",
        legend={"orientation": "h", "y": 1.03, "x": 0},
        margin={"t": 82, "b": 35, "l": 55, "r": 20},
    )
    figure.update_yaxes(gridcolor="#e8efed", zerolinecolor="#d6e6e2")
    figure.update_yaxes(title_text="kWh", row=1, col=1)
    figure.update_xaxes(title_text="Thời gian", row=len(panels), col=1)
    return figure

def _show_dashboard(store: dict[str, Any]) -> None:
    """Hiển thị xu hướng điện và sản lượng."""
    if not _show_mapping_guide(store):
        return

    df = store["df"]
    kwh_cols = [column for column in df.columns if str(column).startswith("kwh_")]
    if not kwh_cols:
        st.info("Mapping chưa có cột điện chuẩn bắt đầu bằng `kwh_`.")
        return
    if "timestamp" not in df.columns:
        st.info("Dashboard cần cột thời gian để lọc và sắp xếp biểu đồ.")
        return

    timestamps = pd.to_datetime(df["timestamp"], errors="coerce")
    valid_timestamps = timestamps.dropna()
    if valid_timestamps.empty:
        st.info("Không có ngày hợp lệ trong cột thời gian đã chuẩn hóa.")
        return

    min_date = valid_timestamps.min().date()
    max_date = valid_timestamps.max().date()
    dashboard_state_key = str(
        store.get("decision_scope_id") or store.get("upload_fingerprint", "dataset")
    )
    filters = store.setdefault("dashboard_filters", {})
    filter_column, period_column = st.columns([1.7, 1])
    with filter_column:
        date_selection = st.date_input(
            "Khoảng thời gian",
            value=filters.get("dates", (min_date, max_date)),
            min_value=min_date,
            max_value=max_date,
            key=f"dashboard_dates_{dashboard_state_key}",
        )
    with period_column:
        levels = {"Ngày": "day", "Tuần": "week", "Tháng": "month"}
        selected_level = st.selectbox(
            "Mức tổng hợp",
            list(levels),
            index=list(levels).index(filters.get("level", "Ngày")),
            key=f"dashboard_level_{dashboard_state_key}",
        )
    filters["level"] = selected_level

    if isinstance(date_selection, tuple):
        if len(date_selection) == 2:
            start_date, end_date = date_selection
        else:
            st.info("Chọn ngày bắt đầu và kết thúc để xem Dashboard.")
            return
    else:
        start_date = end_date = date_selection
    if start_date is None or end_date is None:
        st.info("Chọn ngày bắt đầu và kết thúc để xem Dashboard.")
        return
    if start_date > end_date:
        st.warning("Ngày bắt đầu phải nhỏ hơn hoặc bằng ngày kết thúc.")
        return
    filters["dates"] = (start_date, end_date)

    data_key = _derived_cache_key(store)
    level = levels[selected_level]
    args = {
        "level": level,
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
    }
    cdd_base = store["config"].get("cdd_base_temp_c", 24.0)
    hdd_base = store["config"].get("hdd_base_temp_c", DEFAULT_HDD_BASE_TEMP_C)
    dashboard_response = _session_cached(
        store,
        ("dashboard_result", data_key, level, args["start_date"], args["end_date"], cdd_base, hdd_base),
        lambda: backend.run_tool("dashboard_data", args, store),
    )
    if "run_id" not in dashboard_response:
        st.error(dashboard_response.get("error", "Không thể tổng hợp dữ liệu Dashboard."))
        return
    dashboard_result = dashboard_response.get("result", {})
    if isinstance(dashboard_result, dict) and "error" in dashboard_result:
        st.error(dashboard_result["error"])
        return
    aggregated = dashboard_result["aggregated"]
    summary = dashboard_result["summary"]
    store.setdefault("analysis_results", {})["dashboard"] = dashboard_response

    kpis: list[tuple[str, str]] = []
    if summary.get("total_kwh") is not None:
        kpis.append(("Tổng điện năng (kWh)", _format_value(summary["total_kwh"])))
    if summary.get("production_tons") is not None:
        kpis.append(("Sản lượng (tấn)", _format_value(summary["production_tons"])))
    if summary.get("kwh_per_ton") is not None:
        kpis.append(("Suất tiêu hao (kWh/tấn)", _format_value(summary["kwh_per_ton"])))
    if not kpis:
        st.info("Khoảng ngày đã chọn chưa có giá trị cho các KPI tổng quan.")
    else:
        with st.container(key="ve_dashboard_metrics"):
            for column, (label, value) in zip(st.columns(len(kpis)), kpis):
                column.metric(label, value, border=True)
    cost = summary.get("estimated_cost_vnd")
    if cost is not None:
        price_label = (
            "đơn giá TOU bình quân gia quyền theo kWh"
            if isinstance(store["config"].get("tariff_vnd_per_kwh"), dict)
            else "đơn giá giả định"
        )
        st.caption(
            f"Chi phí ước tính **{_format_value(cost, 0)} VNĐ** · "
            f"{price_label} {_format_value(summary.get('tariff_vnd_per_kwh'), 0)} VNĐ/kWh."
        )
    st.caption(
        f"Khoảng {start_date:%Y-%m-%d} đến {end_date:%Y-%m-%d} · "
        f"run_id {dashboard_response['run_id']} · chỉ số tính từ dataset đã xác nhận."
    )
    if summary.get("average_temp_c") is not None:
        weather_parts = [f"Nhiệt độ TB **{_format_value(summary['average_temp_c'], 1)} °C**"]
        if summary.get("min_temp_c") is not None and summary.get("max_temp_c") is not None:
            weather_parts.append(
                f"({_format_value(summary['min_temp_c'], 1)}–{_format_value(summary['max_temp_c'], 1)} °C)"
            )
        if summary.get("cdd_total") is not None:
            weather_parts.append(
                f"CDD ({_format_value(summary.get('cdd_base_temp_c'), 1)} °C): **{_format_value(summary['cdd_total'], 1)}**"
            )
        if summary.get("hdd_total") is not None:
            weather_parts.append(
                f"HDD ({_format_value(summary.get('hdd_base_temp_c'), 1)} °C): **{_format_value(summary['hdd_total'], 1)}**"
            )
        if summary.get("average_humidity_pct") is not None:
            weather_parts.append(f"Độ ẩm TB **{_format_value(summary['average_humidity_pct'], 0)}%**")
        st.caption(" · ".join(weather_parts))
    if summary.get("total_source") == "metered_total":
        st.caption("Điện tổng lấy từ cột công tơ tổng. Biểu đồ cột thể hiện các phụ tải.")
    elif summary.get("total_source") == "submeter_sum":
        if TOTAL_METER in df:
            st.caption("Tệp chưa có số đo hợp lệ ở công tơ tổng. Điện tổng được tính từ các phụ tải có số đo.")
        else:
            st.caption("Điện tổng được tính từ các phụ tải có số đo trong phạm vi đã ánh xạ.")
    if audit := summary.get("reported_audit"):
        rows = audit_summary_rows(audit)
        if rows:
            with st.expander("Vận hành, nhiệt và phát thải"):
                st.caption("Chi phí và phát thải được tổng hợp từ cột đã khai báo trong tệp.")
                st.dataframe(
                    pd.DataFrame(rows, columns=["Chỉ số", "Giá trị", "Dòng dùng tính"]),
                    hide_index=True,
                    width="stretch",
                )
    if "anomaly_note" in df:
        in_period = df["timestamp"].ge(pd.Timestamp(start_date)) & df["timestamp"].lt(
            pd.Timestamp(end_date) + pd.Timedelta(days=1)
        )
        notes = df.loc[in_period & df["anomaly_note"].notna(), ["timestamp", "anomaly_note"]]
        if not notes.empty:
            with st.expander("Ghi chú bất thường từ tệp"):
                st.dataframe(
                    notes.rename(columns={"timestamp": "Thời điểm", "anomaly_note": "Ghi chú"}),
                    hide_index=True,
                    width="stretch",
                )
    energy_coverage = summary.get("energy_coverage_by_column", {})
    if energy_coverage:
        with st.expander("Độ phủ số đo trong khoảng đã chọn"):
            coverage = pd.DataFrame(
                {
                    "Hạng mục": [CATEGORY_LABELS.get(name, name) for name in energy_coverage],
                    "Số đo hợp lệ": [item["measured"] for item in energy_coverage.values()],
                    "Đã nội suy": [item["interpolated"] for item in energy_coverage.values()],
                    "Còn thiếu": [item["missing"] for item in energy_coverage.values()],
                }
            )
            st.dataframe(coverage, hide_index=True, width="stretch")
            if summary.get("intensity_rows") is not None:
                st.caption(f"Dòng ghép được điện năng với sản lượng · {summary['intensity_rows']:,}")
            _show_interval_quality(summary.get("interval_quality", {}))
            if reconciliation := summary.get("energy_reconciliation"):
                st.caption(
                    f"Đối chiếu {reconciliation['paired_rows']:,} dòng đủ số liệu. "
                    f"Điện tổng trừ tổng phụ tải: {_format_value(reconciliation['residual_kwh'])} kWh."
                )

    if aggregated.empty:
        st.info("Không có bản ghi trong khoảng ngày đã chọn.")
        return

    figure = _session_cached(
        store,
        ("dashboard_figure", data_key, level, args["start_date"], args["end_date"]),
        lambda: _build_dashboard_figure(aggregated, kwh_cols),
    )
    st.plotly_chart(figure, width="stretch")
    if st.button(
        "Hỏi AI về Dashboard này",
        key=f"ask_dashboard_{dashboard_response['run_id']}",
    ):
        _handoff_to_chat(
            store,
            "Dashboard và KPI đã lọc",
            [int(dashboard_response["run_id"])],
            "Giải thích xu hướng và KPI trong khoảng ngày đã chọn, chỉ dựa trên kết quả có nguồn.",
        )

    months = sorted(valid_timestamps.dt.strftime("%Y-%m").unique().tolist())
    if len(months) < 2:
        st.caption("Cần ít nhất hai tháng có dữ liệu để so sánh giai đoạn.")
        return

    st.subheader("So sánh giai đoạn")
    st.caption("So sánh số đo của hai tháng trong bộ dữ liệu. Chênh lệch được tính theo B − A.")
    month_a_column, month_b_column, compare_column = st.columns([1, 1, 1.2])
    with month_a_column:
        month_a = st.selectbox(
            "Tháng A",
            months,
            index=months.index(filters.get("month_a", months[-2])),
            key=f"compare_month_a_{dashboard_state_key}",
        )
    with month_b_column:
        month_b = st.selectbox(
            "Tháng B",
            months,
            index=months.index(filters.get("month_b", months[-1])),
            key=f"compare_month_b_{dashboard_state_key}",
        )
    with compare_column:
        st.write("")
        st.write("")
        compare_clicked = st.button(
            "So sánh hai tháng",
            type="secondary",
            key=f"compare_periods_{dashboard_state_key}",
            disabled=month_a == month_b,
            width="stretch",
        )
    compare_args = {"month_a": month_a, "month_b": month_b}
    filters.update(compare_args)
    if compare_clicked:
        store["compare_periods_response"] = backend.run_tool("compare_periods", compare_args, store)
        store["compare_periods_args"] = compare_args
        store.setdefault("analysis_results", {})["compare_periods"] = store[
            "compare_periods_response"
        ]

    compare_response = store.get("compare_periods_response")
    if compare_response and store.get("compare_periods_args") == compare_args:
        comparison = compare_response.get("result", {})
        if "run_id" not in compare_response or "error" in comparison:
            st.error(
                compare_response.get("error")
                or comparison.get("error", "Không thể so sánh hai tháng.")
            )
        else:
            st.caption(f"run_id {compare_response['run_id']}")
            if "rows_month_a" in comparison and "rows_month_b" in comparison:
                st.caption(
                    f"Số dòng dữ liệu · {month_a} ({comparison['rows_month_a']:,}) · "
                    f"{month_b} ({comparison['rows_month_b']:,})"
                )
            comparison_coverage = comparison.get("coverage", {})
            coverage_a = comparison_coverage.get("month_a", {})
            coverage_b = comparison_coverage.get("month_b", {})
            if comparison_coverage:
                st.caption(
                    f"Ngày ghi nhận · {month_a} ({coverage_a['recorded_days']:,}/"
                    f"{coverage_a['calendar_days']:,}) · {month_b} "
                    f"({coverage_b['recorded_days']:,}/{coverage_b['calendar_days']:,})"
                )
            daily_differences = comparison.get("mean_daily_kwh_differences", {})
            difference_rows = [
                {
                    "Hạng mục": CATEGORY_LABELS.get(item, item),
                    "Ngày đo A": coverage_a.get("meter_days", {}).get(item),
                    "Ngày đo B": coverage_b.get("meter_days", {}).get(item),
                    "Chênh lệch tổng (kWh)": value,
                    "Chênh lệch bình quân (kWh/ngày đo)": daily_differences.get(item),
                }
                for item, value in comparison.get("kwh_differences", {}).items()
            ]
            st.dataframe(pd.DataFrame(difference_rows), hide_index=True, width="stretch")
            if note := comparison.get("comparison_note"):
                st.caption(note)
            st.write(
                f"Sản lượng: {_format_value(comparison.get('production_difference_t'))} tấn · "
                f"Nhiệt độ TB: {_format_value(comparison.get('temperature_difference_c'), 1)} °C · "
                "Hạng mục có chênh lệch điện tăng lớn nhất "
                f"{CATEGORY_LABELS.get(comparison.get('main_driver'), comparison.get('main_driver') or '—')}"
            )
            if st.button("Hỏi AI về so sánh này", key=f"ask_compare_{compare_response['run_id']}"):
                _handoff_to_chat(
                    store,
                    f"So sánh {month_a} với {month_b}",
                    [int(compare_response["run_id"])],
                    f"So sánh mức tiêu thụ của tháng {month_b} với {month_a}, nêu độ phủ và giới hạn diễn giải.",
                )
def render(store: dict[str, Any]) -> None:
    _page_heading("Dashboard n?ng l??ng", "Theo d?i ?i?n n?ng, nhi?t ?? v? s?n l??ng trong k? ?? ch?n.")
    _show_dashboard(store)
