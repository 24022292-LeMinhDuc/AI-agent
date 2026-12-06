"""API tương thích cho các công cụ phân tích năng lượng."""

from collections.abc import Mapping, Sequence
from typing import Any

from analytics.utils import (
    FUEL_TYPES,
    GJ_PER_KWH,
    GJ_PER_TOE,
    KW_PER_REFRIGERATION_TON,
    REPORTING_TIMEZONE,
    TOTAL_METER,
    finite_readings,
    math_eval,
    normalize_label,
    reporting_timestamps,
    resolve_measurement_rows,
    submeter_columns,
    total_kwh,
    total_meter_columns,
)
from analytics.cleaning import clean
from analytics.dashboard import (
    aggregate_consumption,
    compare_periods,
    dashboard_analysis as _dashboard_analysis,
    dataset_summary,
    degree_days_summary as _degree_days_summary,
    merge_historical_weather,
    weather_sensitivity_analysis as _weather_sensitivity_analysis,
)
from analytics.seu import seu_pareto as _seu_pareto
from analytics.enpi import enpi_regression
from analytics.energy_balance import energy_balance_analysis as _energy_balance_analysis
from analytics.tariff_pq import tariff_and_power_quality_analysis as _tariff_and_power_quality_analysis
from analytics.opportunities import (
    evaluate_ecm_financials as _evaluate_ecm_financials,
    evaluate_ecm_portfolio as _evaluate_ecm_portfolio,
    list_opportunities as _list_opportunities,
    opportunity,
    summarize_opportunity_portfolio,
)
from project_config import load_project_config


def _config_for_project(project_id: str | None, config: Mapping[str, Any] | None) -> Mapping[str, Any]:
    return load_project_config(project_id) if project_id else (config or {})


def seu_pareto(
    df, kwh_cols, threshold: float | None = None, *, project_id: str | None = None
):
    config = load_project_config(project_id) if project_id else {}
    selected = threshold if threshold is not None else config.get("seu_threshold", 0.8)
    if selected is None:
        raise ValueError("Cần ngưỡng SEU hoặc project_id để đọc cấu hình dự án.")
    return _seu_pareto(df, kwh_cols, selected)


def degree_days_summary(
    df, *, cdd_base_temp_c: float = 24.0, hdd_base_temp_c: float = 18.0,
    project_id: str | None = None,
):
    config = load_project_config(project_id) if project_id else {}
    return _degree_days_summary(
        df,
        cdd_base_temp_c=config.get("cdd_base_temp_c", cdd_base_temp_c),
        hdd_base_temp_c=config.get("hdd_base_temp_c", hdd_base_temp_c),
    )


def weather_sensitivity_analysis(
    df, kwh_cols, *, cdd_base_temp_c: float = 24.0,
    hdd_base_temp_c: float = 18.0, project_id: str | None = None,
):
    config = load_project_config(project_id) if project_id else {}
    return _weather_sensitivity_analysis(
        df, kwh_cols,
        cdd_base_temp_c=config.get("cdd_base_temp_c", cdd_base_temp_c),
        hdd_base_temp_c=config.get("hdd_base_temp_c", hdd_base_temp_c),
    )


def dashboard_analysis(
    df, level, kwh_cols, start_date, end_date, tariff=None, *, audit_df=None,
    cdd_base_temp_c: float = 24.0, hdd_base_temp_c: float = 18.0,
    project_id: str | None = None,
):
    config = load_project_config(project_id) if project_id else {}
    return _dashboard_analysis(
        df, level, kwh_cols, start_date, end_date,
        config.get("tariff_vnd_per_kwh", tariff), audit_df=audit_df,
        cdd_base_temp_c=config.get("cdd_base_temp_c", cdd_base_temp_c),
        hdd_base_temp_c=config.get("hdd_base_temp_c", hdd_base_temp_c),
    )


def energy_balance_analysis(
    df, config: Mapping[str, Any] | None = None, fuel_type: str | None = None, *,
    project_id: str | None = None,
):
    return _energy_balance_analysis(
        df, _config_for_project(project_id, config), fuel_type=fuel_type
    )


def tariff_and_power_quality_analysis(
    df, config: Mapping[str, Any] | None = None, *, project_id: str | None = None
):
    return _tariff_and_power_quality_analysis(df, _config_for_project(project_id, config))


def list_opportunities(
    df, opportunities: Sequence[Mapping[str, object]] | None = None,
    tariff: float | Mapping[str, float] | None = None,
    emission_factor: float | None = None, *, project_id: str | None = None,
    config: Mapping[str, Any] | None = None,
    equipment_assets: Sequence[Mapping[str, Any]] | None = None,
    sanity_context: Mapping[str, Any] | None = None,
):
    selected_config = load_project_config(project_id) if project_id else (config or {})
    selected_opportunities = selected_config.get("opportunities", opportunities or [])
    selected_tariff = selected_config.get("tariff_vnd_per_kwh", tariff)
    selected_emission = selected_config.get("emission_factor_kg_per_kwh", emission_factor)
    if selected_tariff is None:
        raise ValueError("Cần cấu hình 'tariff_vnd_per_kwh' để tính cơ hội.")
    return _list_opportunities(
        df, selected_opportunities, selected_tariff, selected_emission,
        config=selected_config, project_id=project_id,
        equipment_assets=equipment_assets, sanity_context=sanity_context,
    )


def evaluate_ecm_portfolio(
    df, opportunities: Sequence[Mapping[str, object]] | None = None,
    tariff: float | Mapping[str, float] | None = None,
    emission_factor: float | None = None, *, project_id: str | None = None,
    config: Mapping[str, Any] | None = None,
    equipment_assets: Sequence[Mapping[str, Any]] | None = None,
    sanity_context: Mapping[str, Any] | None = None,
):
    selected_config = load_project_config(project_id) if project_id else (config or {})
    selected_opportunities = selected_config.get("opportunities", opportunities or [])
    selected_tariff = selected_config.get("tariff_vnd_per_kwh", tariff)
    selected_emission = selected_config.get("emission_factor_kg_per_kwh", emission_factor)
    if selected_tariff is None:
        raise ValueError("Cần cấu hình 'tariff_vnd_per_kwh' để tính cơ hội.")
    return _evaluate_ecm_portfolio(
        df, selected_opportunities, selected_tariff, selected_emission,
        config=selected_config, project_id=project_id,
        equipment_assets=equipment_assets, sanity_context=sanity_context,
    )


def evaluate_ecm_financials(
    opportunity_data, financial_assumptions: Mapping[str, Any] | None = None,
    ghg_assumptions: Mapping[str, Any] | None = None, *,
    fuel_properties: Mapping | None = None, project_id: str | None = None,
):
    config = load_project_config(project_id) if project_id else {}
    finance = config.get("financial_assumptions", financial_assumptions or {})
    ghg = config.get("ghg_assumptions", ghg_assumptions or {})
    if project_id and "default_grid_ef_kgco2e_per_kwh" not in ghg:
        ghg = {**ghg, "default_grid_ef_kgco2e_per_kwh": config.get("emission_factor_kg_per_kwh")}
    return _evaluate_ecm_financials(
        opportunity_data, finance, ghg, fuel_properties=fuel_properties
    )


calculate_sample_opportunities = list_opportunities

__all__ = [
    "FUEL_TYPES",
    "GJ_PER_KWH",
    "GJ_PER_TOE",
    "KW_PER_REFRIGERATION_TON",
    "REPORTING_TIMEZONE",
    "TOTAL_METER",
    "aggregate_consumption",
    "calculate_sample_opportunities",
    "clean",
    "compare_periods",
    "dashboard_analysis",
    "dataset_summary",
    "degree_days_summary",
    "energy_balance_analysis",
    "enpi_regression",
    "evaluate_ecm_financials",
    "evaluate_ecm_portfolio",
    "finite_readings",
    "list_opportunities",
    "math_eval",
    "merge_historical_weather",
    "normalize_label",
    "opportunity",
    "reporting_timestamps",
    "resolve_measurement_rows",
    "seu_pareto",
    "submeter_columns",
    "summarize_opportunity_portfolio",
    "tariff_and_power_quality_analysis",
    "total_kwh",
    "total_meter_columns",
    "weather_sensitivity_analysis",
]
