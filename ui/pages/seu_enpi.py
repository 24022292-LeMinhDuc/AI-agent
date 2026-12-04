"""SEU, EnPI, audit, and baseline analysis pages."""
import json
import sqlite3
from collections.abc import Callable
from datetime import timedelta
from math import isfinite
from typing import Any, Literal

import pandas as pd
import plotly.graph_objects as go
import plotly.subplots
import streamlit as st

from ui import backend
import db
from energy_baseline import BASELINE_DRIVER_LABELS, BASELINE_MODEL_TYPES, DEFAULT_HDD_BASE_TEMP_C
from tools import TOTAL_METER, reporting_timestamps, submeter_columns, total_meter_columns
from ui.components import _page_heading, _show_interval_quality, _show_mapping_guide
from ui.constants import CATEGORY_LABELS, MV_GRANULARITY_LABELS
from ui.state import (
    _decision_scope_id, _format_value, _handoff_to_chat, _remember_report_run,
    _session_cached, _derived_cache_key,
)

def _build_seu_figure(pareto: pd.DataFrame, threshold: float) -> go.Figure:
    """Dựng biểu đồ Pareto và đánh dấu hạng mục SEU."""
    colors = ["#138676" if is_seu else "#b6cdc7" for is_seu in pareto["is_seu"]]
    figure = plotly.subplots.make_subplots(specs=[[{"secondary_y": True}]])
    figure.add_trace(
        go.Bar(
            x=[CATEGORY_LABELS.get(item, item) for item in pareto.index],
            y=pareto["kwh"],
            marker_color=colors,
            name="Điện năng",
        ),
        secondary_y=False,
    )
    figure.add_trace(
        go.Scatter(
            x=[CATEGORY_LABELS.get(item, item) for item in pareto.index],
            y=pareto["cum"],
            name="Tích lũy",
            mode="lines+markers",
            line={"color": "#325f87", "width": 2},
        ),
        secondary_y=True,
    )
    figure.add_trace(
        go.Scatter(
            x=[CATEGORY_LABELS.get(item, item) for item in pareto.index],
            y=[threshold] * len(pareto),
            name="Ngưỡng SEU",
            mode="lines",
            line={"color": "#ad661e", "dash": "dash"},
        ),
        secondary_y=True,
    )
    figure.update_yaxes(title_text="kWh", secondary_y=False)
    figure.update_yaxes(
        title_text="Tỷ trọng tích lũy",
        tickformat=".0%",
        range=[0, 1.05],
        secondary_y=True,
    )
    figure.update_layout(
        height=400,
        paper_bgcolor="#ffffff",
        plot_bgcolor="#ffffff",
        margin={"t": 62, "b": 42, "l": 50, "r": 50},
        legend={"orientation": "h", "y": 1.12},
    )
    figure.update_yaxes(gridcolor="#e8efed", zerolinecolor="#d6e6e2")
    return figure

def _show_seu_enpi(store: dict[str, Any]) -> None:
    """Hiển thị phân tích điện, cân bằng năng lượng và chất lượng điện."""
    if not _show_mapping_guide(store):
        return

    balance_title = "Cân bằng Đa năng lượng"
    tariff_title = "Biểu giá TOU & Chất lượng điện"
    electrical, balance, tariff = st.tabs(["SEU & EnPI điện", balance_title, tariff_title])
    with electrical:
        _show_electric_seu_enpi(store)
    with balance:
        _show_audit_tool(store, "energy_balance", balance_title, _show_energy_balance,
                         "Giải thích cân bằng GJ, các SEU và hiệu suất lò hơi, chiller từ số đo ghép cặp.")
    with tariff:
        _show_audit_tool(store, "tariff_power_quality", tariff_title, _show_tariff_power_quality,
                         "Giải thích phân bổ chi phí TOU, khả năng dịch tải, hệ số phụ tải và cos φ của kỳ đo.")

def _remember_report_run(store: dict[str, Any], key: str, response: dict[str, Any]) -> None:
    """Vô hiệu hóa cả ba bản xuất khi bằng chứng trong hồ sơ thay đổi."""
    if store.get("report_export") and response["run_id"] not in store["report_export"]["run_ids"]:
        store.pop("report_export")
    store.setdefault("analysis_results", {})[key] = response

def _show_audit_tool(
    store: dict[str, Any], tool: str, title: str, render: Callable[[dict], None], question: str,
) -> None:
    source = store.get("measured_df", store["df"])
    config_key = json.dumps(store["config"], sort_keys=True, ensure_ascii=False, default=str)
    key = _derived_cache_key(store, tool, config_key)
    response = _session_cached(store, key, lambda: backend.run_tool(tool, {}, store))
    result = response.get("result", {})
    if error := response.get("error") or result.get("error"):
        st.error(error)
        return
    run_id = response["run_id"]
    _remember_report_run(store, tool, response)
    st.caption(f"Toàn bộ dữ liệu đã xác nhận · run_id {run_id}")
    _show_interval_quality(result["interval_quality"])
    for warning in result.get("warnings", []):
        st.warning(warning)
    if not result["available"]:
        st.info(result["reason"])
        return
    render(result)
    for section in result.get("sections", {}).values():
        if not section["available"] and section.get("reason"):
            st.caption(section["reason"])
    if st.button("Hỏi AI về kết quả này", key=f"ask_{tool}_{run_id}"):
        _handoff_to_chat(store, title, [run_id], question)

def _show_energy_balance(result: dict) -> None:
    labels = {
        **CATEGORY_LABELS, "electricity": "Điện", "boiler": "Lò hơi",
        "unallocated_electricity": "Điện chưa phân bổ", "biomass": "Sinh khối",
        "coal": "Than đá", "do_oil": "Dầu DO", "fo_oil": "Dầu FO", "lpg": "LPG", "cng": "Khí tự nhiên",
    }
    energy, boiler, chiller, cop = st.columns(4)
    energy.metric("Năng lượng đầu vào (GJ)", _format_value(result["total_input_gj"]), border=True)
    boiler.metric("Hiệu suất lò hơi (%)", _format_value(result["boiler_efficiency_pct"]), border=True)
    chiller.metric("Chiller (kW/RT)", _format_value(result["chiller_kw_per_rt"], 3), border=True)
    cop.metric("COP chiller", _format_value(result["chiller_cop"]), border=True)
    st.caption(
        f"Đầu vào quy đổi {_format_value(result['total_input_toe'], 3)} TOE · "
        f"Lò hơi có {result['boiler_paired_rows']} bản ghi ghép cặp · "
        f"Chiller có {result['chiller_paired_rows']} bản ghi ghép cặp."
    )
    if result["chiller_rating"]:
        st.caption(f"Chiller xếp loại {result['chiller_rating'].lower()} theo ngưỡng tham chiếu kW/RT.")
    if links := result["sankey_links"]:
        diagram = go.Figure(go.Sankey(
            valuesuffix=" GJ", valueformat=",.2f",
            node={"label": [labels.get(name, name) for name in result["sankey_nodes"]],
                  "thickness": 16, "pad": 18},
            link={field: [link[field] for link in links] for field in ("source", "target", "value")},
        ))
        diagram.update_layout(title="Phân bổ năng lượng đầu vào", margin={"l": 12, "r": 12, "t": 45, "b": 12})
        st.plotly_chart(diagram, width="stretch")
    if rows := result["seu_breakdown"]:
        table = pd.DataFrame(rows)
        table["use"] = table["use"].replace(labels)
        st.dataframe(table.rename(columns={
            "use": "Hạng mục", "gj": "GJ", "toe": "TOE", "share_pct": "Tỷ trọng (%)", "is_seu": "SEU",
        }), width="stretch", hide_index=True)
    outputs = [
        {"Đầu ra": label, "GJ": result["outputs"][key]["gj"], "TOE": result["outputs"][key]["toe"]}
        for key, label in (("steam", "Hơi"), ("cooling", "Lạnh")) if result["outputs"][key]["rows"]
    ]
    if outputs:
        st.dataframe(outputs, width="stretch", hide_index=True)

def _show_tariff_power_quality(result: dict) -> None:
    periods = {"peak": ("Cao điểm", "#b66028"), "normal": ("Bình thường", "#167a75"),
               "off_peak": ("Thấp điểm", "#6392bb")}
    cost, share, saving = st.columns(3)
    cost.metric("Chi phí TOU ước tính (VNĐ)", _format_value(result["estimated_cost_vnd"], 0), border=True)
    share.metric("Điện giờ cao điểm (%)", _format_value(result["peak_share_pct"]), border=True)
    saving.metric("Tiết kiệm khi dịch tải (VNĐ)", _format_value(result["shift_savings_vnd"], 0), border=True)
    st.caption(
        f"Kịch bản dịch {result['shift_fraction']:.0%} điện cao điểm sang thấp điểm · "
        f"{result['priced_rows']}/{result['energy_rows']} bản ghi điện có đơn giá."
    )
    if result["unclassified_kwh"]:
        st.warning(f"Có {_format_value(result['unclassified_kwh'])} kWh chưa xác định khung giờ.")
    profile = pd.DataFrame(result["tou_profile"])
    if not profile.empty:
        figure = go.Figure()
        for period, (label, color) in periods.items():
            data = profile[profile["period"] == period]
            if not data.empty:
                figure.add_bar(x=data["month"], y=data["kwh"], name=label, marker_color=color)
        figure.update_layout(title="Điện theo tháng và khung giờ", barmode="stack", yaxis_title="kWh",
                             xaxis_type="category", legend_orientation="h", margin={"l": 12, "r": 12, "t": 45, "b": 12})
        st.plotly_chart(figure, width="stretch")
        table = pd.DataFrame(result["tou"])
        table["period"] = table["period"].map({key: label for key, (label, _) in periods.items()})
        st.dataframe(table.rename(columns={
            "period": "Khung giờ", "rows": "Bản ghi", "kwh": "kWh", "rate_vnd_per_kwh": "VNĐ/kWh",
            "cost_vnd": "Chi phí ước tính (VNĐ)",
        }), width="stretch", hide_index=True)
    if result["reported_cost_vnd"] is not None:
        st.caption(f"Chi phí năng lượng ghi trong tệp · {_format_value(result['reported_cost_vnd'], 0)} VNĐ")

    peak, factor, pf = st.columns(3)
    peak.metric("Công suất đỉnh (kW)", _format_value(result["peak_demand_kw"]), border=True)
    factor.metric("Hệ số phụ tải (Load Factor)", _format_value(result["load_factor"], 3), border=True)
    pf.metric("cos φ trung bình", _format_value(result["mean_power_factor"], 3), border=True)
    if result["peak_timestamp"]:
        st.caption(f"Mốc đo có công suất đỉnh · {pd.Timestamp(result['peak_timestamp']):%d/%m/%Y %H:%M}")
    if result["demand_charge_vnd_per_kw"] > 0:
        st.caption(f"Phí công suất ước tính · {_format_value(result['demand_charge_vnd'], 0)} VNĐ")
    if result["pf_rows"]:
        st.caption(
            f"cos φ dưới {result['min_pf']:g} tại {result['low_pf_records']} bản ghi "
            f"({_format_value(result['low_pf_days'], 0)} ngày) · "
            f"Tiền phản kháng ước tính {_format_value(result['reactive_penalty_vnd'], 0)} VNĐ · "
            f"Dung lượng bù sơ bộ {_format_value(result['compensation_kvar'])} kVAr."
        )
    if alerts := result["pf_alerts"]:
        st.dataframe(pd.DataFrame(alerts).rename(columns={
            "day": "Ngày dưới ngưỡng", "records": "Bản ghi", "min_pf": "cos φ thấp nhất",
            "compensation_kvar": "Dung lượng bù (kVAr)", "penalty_vnd": "Tiền phản kháng (VNĐ)",
        }), width="stretch", hide_index=True)

def _show_electric_seu_enpi(store: dict[str, Any]) -> None:
    df = store["df"]
    kwh_cols = [column for column in df.columns if str(column).startswith("kwh_")]
    if not kwh_cols:
        st.info("Mapping chưa có cột điện chuẩn bắt đầu bằng `kwh_`.")
        return

    default_threshold = float(store["config"].get("seu_threshold", 0.8))
    threshold = st.slider(
        "Ngưỡng SEU (GIẢ ĐỊNH - cần kiểm chứng)",
        min_value=0.0,
        max_value=1.0,
        value=float(store.get("seu_threshold_value", default_threshold)),
        step=0.05,
        key=f"seu_threshold_{store.get('decision_scope_id', 'dataset')}",
    )
    previous_threshold = store.get("seu_threshold_value")
    if previous_threshold is not None and float(previous_threshold) != float(threshold):
        store.pop("report_export", None)
    store["seu_threshold_value"] = float(threshold)
    data_key = _derived_cache_key(store)
    seu_response = _session_cached(
        store,
        ("seu_analysis", data_key, tuple(kwh_cols), float(threshold)),
        lambda: backend.run_tool("seu_analysis", {"threshold": float(threshold)}, store),
    )
    if "run_id" not in seu_response:
        st.error(seu_response.get("error", "Không thể tính Pareto SEU."))
        return
    pareto = seu_response.get("result")
    if isinstance(pareto, dict) and "error" in pareto:
        st.error(pareto["error"])
        return
    _remember_report_run(store, "seu", seu_response)
    if pareto.empty:
        st.info("Cần số đo theo phụ tải để phân tích Pareto SEU.")
    else:
        figure = _session_cached(
            store,
            ("seu_figure", data_key, tuple(kwh_cols), float(threshold)),
            lambda: _build_seu_figure(pareto, float(threshold)),
        )
        st.plotly_chart(figure, width="stretch")
        pareto_display = pareto.rename(
            columns={"kwh": "kWh", "share": "Tỷ trọng", "cum": "Tích lũy", "is_seu": "SEU"}
        ).copy()
        pareto_display.index = [CATEGORY_LABELS.get(item, item) for item in pareto.index]
        st.dataframe(pareto_display, width="stretch")
        st.caption(
            f"run_id {seu_response['run_id']} · Tỷ trọng = kWh hạng mục / tổng kWh; "
            "SEU gồm hạng mục khi tỷ trọng tích lũy trước nó còn dưới ngưỡng."
        )
        if st.button("Hỏi AI về SEU", key=f"ask_seu_{seu_response['run_id']}"):
            _handoff_to_chat(
                store,
                "Kết quả Pareto SEU",
                [int(seu_response["run_id"])],
                "Giải thích các hạng mục SEU, tỷ trọng và ngưỡng đã dùng.",
            )

    st.subheader("EnPI")
    driver_labels = {"production_t": "Sản lượng", "cdd": "CDD"}
    present_drivers = tuple(driver for driver in driver_labels if driver in df)
    available_drivers = tuple(driver for driver in present_drivers if df[driver].nunique() > 1) or present_drivers
    if not available_drivers:
        st.info("Ánh xạ sản lượng hoặc nhiệt độ để chọn biến hồi quy EnPI.")
        return
    driver_options = [available_drivers]
    if len(available_drivers) == 2:
        driver_options.extend((driver,) for driver in available_drivers)
    previous_selection = tuple(store.get("enpi_drivers", available_drivers))
    selection = st.selectbox(
        "Biến hồi quy EnPI",
        driver_options,
        index=driver_options.index(previous_selection) if previous_selection in driver_options else 0,
        format_func=lambda option: " + ".join(driver_labels[driver] for driver in option),
        key=f"enpi_drivers_{store.get('decision_scope_id', 'dataset')}",
        disabled=len(driver_options) == 1,
    )
    if selection != previous_selection:
        store.pop("report_export", None)
        store.get("analysis_results", {}).pop("enpi", None)
    store["enpi_drivers"] = list(selection)

    try:
        enpi_response = _session_cached(
            store,
            ("enpi_analysis", data_key, selection),
            lambda: backend.run_tool(
                "enpi",
                {"total_col": "kwh_total", "drivers": list(selection)},
                store,
            ),
        )
    except (KeyError, ValueError) as exc:
        st.info(f"Chưa đủ dữ liệu để tính EnPI: {exc}")
        return
    if "run_id" not in enpi_response:
        st.error(enpi_response.get("error", "Không thể tính EnPI."))
        return
    enpi_result = enpi_response.get("result", {})
    if isinstance(enpi_result, dict) and "error" in enpi_result:
        st.info(f"Chưa đủ dữ liệu để tính EnPI: {enpi_result['error']}")
        return
    _remember_report_run(store, "enpi", enpi_response)

    st.caption(f"Nguồn EnPI · run_id {enpi_response['run_id']}")
    coefficients = enpi_result["coefficients"]
    metric_col, fit_col = st.columns(2)
    with metric_col:
        if enpi_result.get("kwh_per_ton") is None:
            st.info("Suất tiêu hao kWh/tấn cần điện năng và sản lượng ghép cặp với tổng sản lượng dương.")
        else:
            st.metric("kWh/tấn tổng thể", _format_value(enpi_result["kwh_per_ton"]))
            if enpi_result.get("intensity_rows") is not None:
                st.caption(f"Dòng ghép được điện năng với sản lượng · {enpi_result['intensity_rows']:,}")
    if coefficients:
        with fit_col:
            st.metric("R² trong mẫu", _format_value(enpi_result.get("r2"), 4))
            if enpi_result.get("regression_rows") is not None:
                st.caption(f"Dòng dùng để khớp mô hình · {enpi_result['regression_rows']:,}")
        with st.expander("Mô hình hồi quy và hệ số"):
            terms = [
                f"{coefficient} × {driver_labels[driver]}"
                for coefficient, driver in zip(("β₁", "β₂"), selection)
            ]
            st.caption("kWh = " + " + ".join(["β₀", *terms]))
            if "cdd" in selection:
                st.caption(
                    f"CDD = max(nhiệt độ − {store['config'].get('cdd_base_temp_c', 24)} °C, 0)."
                )
            st.dataframe(
                pd.DataFrame(
                    [{"Thành phần": name, "Hệ số": value} for name, value in coefficients.items()]
                ),
                hide_index=True,
                width="stretch",
            )
    if note := enpi_result.get("regression_note"):
        st.info(note)
    monthly = enpi_result["monthly_kwh_per_ton"]
    if not monthly.empty:
        st.caption("kWh/tấn theo tháng")
        st.dataframe(
            monthly.rename("kWh/tấn").rename_axis("Tháng").reset_index(),
            hide_index=True,
            width="stretch",
        )
    ask_run_ids = [int(seu_response["run_id"]), int(enpi_response["run_id"])]
    if st.button("Hỏi AI về kết quả SEU & EnPI", key=f"ask_seu_enpi_{data_key}"):
        _handoff_to_chat(
            store,
            "Kết quả SEU và EnPI",
            ask_run_ids,
            "Giải thích kết quả SEU và EnPI, nêu rõ công thức và giới hạn dữ liệu.",
        )

def _format_value(value: Any, decimals: int = 2) -> str:
    """Định dạng chỉ số hoặc hiện dấu gạch khi chưa có giá trị."""
    if value is None or pd.isna(value):
        return "—"
    return f"{float(value):,.{decimals}f}"

def _show_baseline_result(store: dict[str, Any], response: dict[str, Any]) -> None:
    """Hiển thị phần đối chiếu và chẩn đoán mô hình đã tính ở máy chủ."""
    result = response["result"]
    summary = result["summary"]
    model = result["model"]
    check = result.get("ashrae14_check")
    hourly = bool(check and check["granularity"] == "hourly")
    unit = {"hourly": "giờ", "shift": "ca"}.get(check["granularity"] if check else "daily", "ngày")
    st.caption(f"{model['method']} · run_id {response['run_id']}")
    if (balance := model.get("balance_temp_c")) is not None:
        if isinstance(balance, dict):
            st.caption(f"Điểm cân bằng · Sưởi {balance['heating']:g} °C · Làm lạnh {balance['cooling']:g} °C")
        else:
            st.caption(f"Nhiệt độ cân bằng {balance:g} °C")
    kwh_metrics = (
        ("Thực đo (kWh)", summary["actual_kwh"]),
        ("Cơ sở chuẩn hóa (kWh)", summary["expected_kwh"]),
        ("Tiết kiệm ước tính (kWh)", summary["savings_kwh"]),
    )
    for column, (label, value) in zip(st.columns(3), kwh_metrics):
        column.metric(label, _format_value(value), border=True)
    if summary["savings_pct"] is not None:
        st.caption(
            f"Tỷ lệ tiết kiệm ước tính {_format_value(summary['savings_pct'])}% so với "
            "đường cơ sở sau NRA. Giá trị âm là mức sử dụng điện tăng."
        )
    uncertainty = result.get("uncertainty", {})
    if check:
        left, middle, right = st.columns(3)
        status = "Đạt" if check["passed"] else "Không đạt"
        badge_color: Literal["green", "red"] = "green" if check["passed"] else "red"
        criterion = {"daily": "Ngưỡng ngày của dự án", "shift": "Ngưỡng ngày đủ ca của dự án"}.get(
            check["granularity"], f"ASHRAE 14 {MV_GRANULARITY_LABELS[check['granularity']].lower()}")
        left.badge(f"{criterion} · {status}", color=badge_color)
        fsu = uncertainty.get("fsu_90_pct")
        middle.metric("FSU (90%)", f"{_format_value(fsu)}%" if fsu is not None else "—", border=True)
        if fsu is not None:
            middle.caption(
                "Đạt tiêu chí độ bất định của dự án" if result["statistically_significant_savings"]
                else "Chưa đạt tiêu chí độ bất định của dự án"
            )
        right.metric("Điều chỉnh NRA (kWh)", _format_value(result["nra_total_kwh"]), border=True)
        st.caption(
            f"Ngưỡng mô hình của dự án · CV(RMSE) ≤ {check['max_cv_rmse_pct']:g}% · "
            f"|NMBE| ≤ {check['max_abs_nmbe_pct']:g}% · {check['observations']} quan sát. "
            f"FSU được tính từ phần dư theo {unit}."
        )
        if interval := uncertainty.get("confidence_interval_kwh"):
            confidence = uncertainty["confidence_level"] * 100
            st.caption(
                f"Khoảng ước lượng tiết kiệm {confidence:g}% · "
                f"{_format_value(interval['lower'])} đến {_format_value(interval['upper'])} kWh"
            )
    for warning in result["warnings"]:
        st.warning(warning)
    for assumption in result["assumptions"]:
        st.caption(assumption)

    coverage = []
    for key, label in (("baseline", "Cơ sở"), ("reporting", "Báo cáo")):
        period = result[key]
        coverage.append(
            {
                "Kỳ": label,
                "Bắt đầu": period["start_date"],
                "Kết thúc": period["end_date"],
                f"{unit.title()} theo lịch": period["expected_rows"],
                f"{unit.title()} ghi nhận": period["observed_rows"],
                f"{unit.title()} dùng tính": period["eligible_rows"],
                "Độ phủ": f"{_format_value(period['coverage_pct'], 1)}%",
            }
        )
    st.dataframe(pd.DataFrame(coverage), hide_index=True, width="stretch")

    monthly = result["monthly"]
    if not hourly and any(month["eligible_rows"] for month in monthly):
        figure = go.Figure()
        for key, label, color in (
            ("actual_kwh", "Thực đo", "#138676"),
            ("expected_kwh", "Cơ sở chuẩn hóa", "#5590b3"),
        ):
            figure.add_bar(
                x=[month["month"] for month in monthly],
                y=[month[key] for month in monthly],
                name=label,
                marker_color=color,
                hovertemplate="%{x} · %{y:,.2f} kWh<extra>" + label + "</extra>",
            )
        figure.update_layout(
            barmode="group",
            height=285,
            margin={"l": 10, "r": 10, "t": 15, "b": 10},
            paper_bgcolor="#ffffff",
            plot_bgcolor="#ffffff",
            yaxis_title="Điện năng (kWh)",
            legend={"orientation": "h", "y": 1.12},
        )
        figure.update_xaxes(type="category", title="Tháng báo cáo")
        figure.update_yaxes(gridcolor="#e8efed")
        st.plotly_chart(figure, width="stretch")

    if series := result.get("cusum_series"):
        points = pd.DataFrame(series)
        if hourly:
            comparison = points.set_index(pd.to_datetime(points["date"])).asfreq("1h")
            comparison["Cơ sở sau NRA"] = comparison["expected_kwh"] + comparison["nra_kwh"]
            comparison = comparison.rename(columns={"actual_kwh": "Thực đo"})
            st.line_chart(comparison[["Thực đo", "Cơ sở sau NRA"]], x_label="Giờ báo cáo", y_label="Điện năng (kWh)")
        date_format = "%d/%m/%Y %H:%M" if hourly else "%d/%m/%Y"
        series_unit = "giờ" if hourly else "ngày"
        figure = go.Figure(go.Scatter(
            x=points["date"], y=points["cusum_kwh"], customdata=points["hourly_diff_kwh" if hourly else "daily_diff_kwh"],
            mode="lines", line={"color": "#138676", "width": 2.5}, name="CUSUM",
            hovertemplate=f"%{{x|{date_format}}}<br>Tích lũy %{{y:,.2f}} kWh<br>Trong {series_unit} %{{customdata:,.2f}} kWh<extra></extra>",
        ))
        figure.add_hline(y=0, line_dash="dot", line_color="#83948e")
        figure.update_layout(
            title="Chênh lệch tích lũy (CUSUM)", height=295,
            margin={"l": 10, "r": 10, "t": 55, "b": 10}, xaxis_title=f"{series_unit.title()} báo cáo",
            yaxis_title="Chênh lệch (kWh)", hovermode="x unified",
        )
        figure.update_xaxes(type="date")
        st.plotly_chart(figure, width="stretch")
        st.caption("CUSUM cộng dồn điện thực đo trừ điện tham chiếu và NRA. Đường giảm biểu thị tiết kiệm.")

    with st.container(border=True):
        st.markdown("**Chẩn đoán độ phù hợp mô hình**")
        indicators = (
            ("R²", model["r2"], ""),
            ("R² hiệu chỉnh", model["adjusted_r2"], ""),
            ("CV(RMSE)", check["cvrmse_pct"] if check else model["cvrmse_pct"], "%"),
            ("NMBE", check["nmbe_pct"] if check else model["nmbe_pct"], "%"),
        )
        st.dataframe(
            pd.DataFrame(
                {
                    "Chỉ số": label,
                    "Giá trị": _format_value(value, 4 if not unit else 2) + (unit if value is not None else ""),
                }
                for label, value, unit in indicators
            ),
            hide_index=True,
            width="stretch",
        )
        st.caption(
            "Chỉ số độ phù hợp tính trong kỳ cơ sở. NMBE gần 0 với mô hình có hệ số chặn "
            "phản ánh độ lệch trung bình trong mẫu."
        )
        labels = {
            "intercept": "Hệ số chặn", "temp_c": "Nhiệt độ ngoài trời",
            "heating_degree_c": "Sưởi dưới điểm cân bằng", "cooling_degree_c": "Làm lạnh trên điểm cân bằng",
            **BASELINE_DRIVER_LABELS,
        }
        coefficient_rows = result.get("coefficients", [
            {"feature": name, "coef": coef} for name, coef in model["coefficients"].items()
        ])
        st.dataframe(
            pd.DataFrame(
                {
                    "Thành phần": labels.get(row["feature"], row["feature"]),
                    "Hệ số": row["coef"],
                    "Sai số chuẩn": row.get("std_err"),
                    "p-value": row.get("p_value"),
                    "VIF": row.get("vif"),
                    "Có ý nghĩa": row.get("significant"),
                }
                for row in coefficient_rows
            ),
            hide_index=True,
            width="stretch",
        )
        if check and check["vif_warnings"]:
            flagged = ", ".join(labels.get(name, name) for name in check["vif_warnings"])
            st.warning(f"VIF vượt ngưỡng tại {flagged}.")
        if check and check["insignificant_drivers"]:
            flagged = ", ".join(labels.get(name, name) for name in check["insignificant_drivers"])
            st.caption(f"Biến chưa đạt ngưỡng p-value · {flagged}.")

    if st.button("Hỏi AI về đường cơ sở", key=f"ask_baseline_{response['run_id']}"):
        _handoff_to_chat(
            store,
            "Đường cơ sở và kỳ báo cáo",
            [response["run_id"]],
            f"Giải thích mức tiết kiệm ước tính, độ phù hợp mô hình và những {unit} đủ dữ liệu.",
        )

def _edit_baseline_adjustments(scope: str, filters: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Đọc bảng NRA và chuyển ngày, số về các kiểu JSON."""
    key = f"baseline_nra_{scope}"
    if key not in st.session_state:
        filters["nra_seed"] = filters.get("nra_draft", [])
    fields = ("start_date", "end_date", "delta_kwh_per_day", "reason")
    table = pd.DataFrame(filters.get("nra_seed", []), columns=fields)
    for name in fields[:2]:
        table[name] = pd.to_datetime(table[name])
    table["delta_kwh_per_day"] = table["delta_kwh_per_day"].astype(float)
    table["reason"] = table["reason"].astype("string")
    with st.expander("Điều chỉnh phi thường lệ (NRA)"):
        st.caption(
            "Nhập mức kWh/ngày có dấu và lý do thay đổi. Điều chỉnh dương làm tăng điện tham chiếu."
        )
        edited = st.data_editor(
            table, key=key, num_rows="dynamic", hide_index=True, width="stretch",
            column_config={
                "start_date": st.column_config.DateColumn("Ngày bắt đầu", required=True),
                "end_date": st.column_config.DateColumn("Ngày kết thúc", required=True),
                "delta_kwh_per_day": st.column_config.NumberColumn("Điều chỉnh (kWh/ngày)", required=True),
                "reason": st.column_config.TextColumn("Lý do", required=True),
            },
        ).dropna(how="all")
        filters["nra_draft"] = edited.to_dict("records")
        reasons = edited["reason"].astype("string")
        if edited.isna().any(axis=None) or reasons.str.strip().eq("").any():
            st.warning("Điền đủ hai ngày, mức kWh/ngày và lý do cho mỗi dòng NRA.")
            return None
        rows: list[dict[str, Any]] = []
        for row in edited.itertuples(index=False):
            delta = float(row.delta_kwh_per_day)
            if not isfinite(delta):
                st.warning("Mức điều chỉnh NRA (kWh/ngày) phải là số hữu hạn.")
                return None
            rows.append(
                {
                    "start_date": pd.Timestamp(row.start_date).date().isoformat(),
                    "end_date": pd.Timestamp(row.end_date).date().isoformat(),
                    "delta_kwh_per_day": delta,
                    "reason": str(row.reason).strip(),
                }
            )
        return rows

def _show_energy_baseline(store: dict[str, Any]) -> None:
    """Chọn hai kỳ có thứ tự thời gian và đối chiếu mức điện chuẩn hóa."""
    if not store.get("mapping_confirmed"):
        return

    with st.expander("Đường cơ sở năng lượng (EnB) và tiết kiệm ước tính"):
        df = store.get("measured_df", store["df"])
        kwh_cols = [column for column in df if column.startswith("kwh_")]
        if not kwh_cols:
            st.info("Đường cơ sở điện cần số đo điện năng theo giờ hoặc ngày.")
            return
        drivers = [
            driver for driver in BASELINE_DRIVER_LABELS
            if driver in df and df[driver].nunique() > 1
        ]
        temperature = pd.to_numeric(df.get("temp_c", pd.Series(dtype=float)), errors="coerce")
        temperature = temperature[temperature.between(-100, 70)]
        has_temperature = temperature.nunique() > 1
        config = store.get("config", {})
        hdd_base = config.get("hdd_base_temp_c", DEFAULT_HDD_BASE_TEMP_C)
        if (hdd_base - temperature).clip(lower=0).nunique() > 1 and "hdd" not in drivers:
            drivers.append("hdd")
        if not drivers and not has_temperature:
            st.info("Cần nhiệt độ hoặc biến điều chỉnh có biến thiên, chẳng hạn sản lượng hay giờ vận hành.")
            return
        if "timestamp" not in df.columns:
            st.info("Đường cơ sở điện cần cột thời gian để chọn kỳ cơ sở và kỳ báo cáo.")
            return
        valid_timestamps = reporting_timestamps(df["timestamp"]).dropna()
        if valid_timestamps.empty:
            st.info("Cần dữ liệu nhiều ngày để chọn kỳ cơ sở và kỳ báo cáo.")
            return
        first = valid_timestamps.min().date()
        last = valid_timestamps.max().date()
        if first == last:
            st.info("Cần dữ liệu nhiều ngày để chọn kỳ cơ sở và kỳ báo cáo.")
            return

        st.caption(
            "Chọn kỳ đại diện trước thay đổi và kỳ báo cáo sau thay đổi. Phép tính dùng số đo "
            "cùng độ phân giải để đối chiếu điện thực đo với giá trị kỳ cơ sở tại điều kiện kỳ báo cáo."
        )
        scope = store["run_scope_id"]
        filters = store.setdefault("baseline_filters", {})
        mapped_meters = submeter_columns(kwh_cols)
        uses_total_meter = total_meter_columns(df, kwh_cols) == [TOTAL_METER]
        meter_labels = {
            "kwh_total": "Công tơ tổng" if uses_total_meter else "Tổng các phụ tải đã ánh xạ",
            **{meter: CATEGORY_LABELS.get(meter, meter) for meter in mapped_meters},
        }
        boundary_column, model_column, granularity_column = st.columns(3)
        with boundary_column:
            energy_col = st.selectbox(
                "Phạm vi điện năng",
                tuple(meter_labels),
                index=list(meter_labels).index(filters.get("energy_col", "kwh_total")),
                format_func=meter_labels.__getitem__,
                key=f"baseline_energy_col_{scope}",
            )
        with granularity_column:
            granularities = tuple(MV_GRANULARITY_LABELS)
            hourly_data = valid_timestamps.drop_duplicates().sort_values().diff().min() == pd.Timedelta(hours=1)
            granularity = st.selectbox(
                "Đánh giá độ phù hợp", granularities,
                index=granularities.index(filters.get("granularity", "hourly" if hourly_data else "daily")),
                format_func=MV_GRANULARITY_LABELS.__getitem__,
                key=f"baseline_granularity_{scope}",
                help="Dữ liệu theo ca dùng timestamp đầu ca và kiểm định trên tổng của ngày đủ ca. Theo tháng dùng số đo ngày.",
            )
        with model_column:
            models = ("auto", *(m for m in BASELINE_MODEL_TYPES[:-1] if m != "towt" or granularity == "hourly"))
            preferred_model = filters.get("model_type", "ols" if drivers else "auto")
            model_type = st.selectbox(
                "Mô hình EnB", models, index=models.index(preferred_model) if preferred_model in models else 0,
                format_func=lambda value: "Tự động" if value == "auto" else value.upper(),
                key=f"baseline_model_type_{scope}",
            )
        if model_type not in ("auto", "ols"):
            drivers = [driver for driver in drivers if driver not in ("cdd", "hdd")]
            st.caption(f"Mô hình {model_type.upper()} dùng nhiệt độ ngoài trời. Có thể thêm biến vận hành.")
        preferred = [driver for driver in ("production_t", "cdd") if driver in drivers]
        driver_key = f"baseline_drivers_{scope}"
        if driver_key in st.session_state and isinstance(st.session_state[driver_key], list):
            st.session_state[driver_key] = [
                driver for driver in st.session_state[driver_key] if driver in drivers
            ]
        selection = st.multiselect(
            "Biến điều chỉnh đường cơ sở",
            drivers,
            default=[driver for driver in filters.get("drivers", preferred or drivers[:1]) if driver in drivers],
            format_func=BASELINE_DRIVER_LABELS.__getitem__,
            key=driver_key,
        )
        if energy_col == "kwh_total":
            if uses_total_meter:
                st.caption("Đường cơ sở dùng số đo công tơ tổng tại các khoảng đủ biến đã chọn.")
            else:
                st.caption("Mỗi khoảng dùng tính tổng cần đủ số đo các phụ tải đã ánh xạ.")

        span_days = (last - first).days
        reporting_days = max(1, round((span_days + 1) / 3) if granularity == "hourly" else span_days // 3)
        report_start = last - timedelta(days=reporting_days - 1)
        baseline_end = report_start - timedelta(days=1)
        baseline_col, reporting_col = st.columns(2)
        with baseline_col:
            baseline = st.date_input(
                "Kỳ cơ sở",
                value=filters.get("baseline", (first, baseline_end)),
                min_value=first,
                max_value=last,
                key=f"baseline_dates_{scope}",
            )
        with reporting_col:
            reporting = st.date_input(
                "Kỳ báo cáo",
                value=filters.get("reporting", (report_start, last)),
                min_value=first,
                max_value=last,
                key=f"reporting_dates_{scope}",
            )

        adjustments = _edit_baseline_adjustments(scope, filters)
        filters.update(energy_col=energy_col, drivers=selection, model_type=model_type, granularity=granularity)
        complete_ranges = len(baseline) == len(reporting) == 2
        args = None
        if complete_ranges and adjustments is not None:
            filters.update(baseline=baseline, reporting=reporting)
            args = {
                "baseline_start": baseline[0].isoformat(),
                "baseline_end": baseline[1].isoformat(),
                "reporting_start": reporting[0].isoformat(),
                "reporting_end": reporting[1].isoformat(),
                "drivers": list(selection),
                "energy_col": energy_col,
                "model_type": model_type,
                "granularity": granularity,
                "non_routine_adjustments": adjustments,
            }
        analysis_results = store.setdefault("analysis_results", {})
        if store.get("baseline_args") != args:
            if analysis_results.pop("energy_baseline", None) is not None:
                store.pop("report_export", None)
            store.pop("baseline_args", None)
        if adjustments is None:
            return
        if args is None:
            st.info("Chọn ngày bắt đầu và kết thúc cho cả hai kỳ.")
            return
        if baseline[1] >= reporting[0]:
            st.warning("Kỳ cơ sở phải kết thúc trước ngày bắt đầu kỳ báo cáo.")
            return

        if not selection and model_type == "ols":
            st.info("Chọn ít nhất một biến điều chỉnh đường cơ sở.")
            return
        if not has_temperature and (model_type not in ("auto", "ols") or not selection):
            st.info("Mô hình đã chọn cần số đo nhiệt độ ngoài trời có biến thiên.")
            return

        if st.button("Tính đường cơ sở", key=f"calculate_baseline_{scope}", type="primary"):
            cache_key = _derived_cache_key(store, "energy_baseline", json.dumps(args, sort_keys=True))
            with st.spinner("Đang điều chỉnh đường cơ sở…"):
                response = _session_cached(
                    store, cache_key, lambda: backend.run_tool("energy_baseline", args, store)
                )
            if error := response.get("error") or response.get("result", {}).get("error"):
                st.error(error)
                return
            _remember_report_run(store, "energy_baseline", response)
            store["baseline_args"] = args

        if response := analysis_results.get("energy_baseline"):
            _show_baseline_result(store, response)
def render(store: dict[str, Any]) -> None:
    _page_heading("Hi?u su?t n?ng l??ng", "X?c ??nh h?ng m?c ti?u th? ??ng k?, theo d?i EnPI v? l?p ???ng c? s?.")
    _show_energy_baseline(store)
    _show_seu_enpi(store)
