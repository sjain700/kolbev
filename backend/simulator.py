"""Discrete-event marina charging simulator (`sim core`) and multi-objective fleet optimizer."""

from __future__ import annotations

import math
import uuid
from typing import Dict, List, Optional, Tuple

from backend.models import (
    AVG_PERMIT_TRENCHING_MONTHS_SAVED,
    BASE_STATION_CAPEX_USD,
    BUOY_ADAPTER_CAPEX_USD,
    CO2_NET_AVOIDED_KG_PER_KWH,
    CapexCounterfactual,
    Co2Ledger,
    DeploymentMode,
    EMBODIED_HARDWARE_DEBIT_TONS_PER_SYSTEM,
    FIXED_FAST_CHARGER_PEDESTAL_USD,
    FIXED_TRENCHING_COST_PER_METER_USD,
    GRID_UPGRADE_COST_PER_KW_OVER_LIMIT_USD,
    GeoJSONFeatureCollection,
    HardwareParams,
    MONTHLY_OPEX_PER_BUNDLE_USD,
    MarinaProfile,
    OptimizationPriority,
    PETROL_LITERS_PER_KWH_PLUG,
    PRIORITY_DEFAULT_GUARDRAILS,
    ParetoFleetSummary,
    ParetoResponse,
    RecommendedFleet,
    SECOND_LIFE_CONSERVATIVE_TONS_PER_SEASON,
    SECOND_LIFE_HEADLINE_CREDIT_TONS_PER_PACK,
    SankeyEnergyFlow,
    SimulationKPIs,
    SimulationRequest,
    SimulationResponse,
    TriStateHourlyPoint,
    USV_UNIT_CAPEX_USD,
    WHEELED_ROBOT_CAPEX_USD,
)
from backend.weather import generate_demand_forecast, get_marina_weather


def haversine_meters(coord1: Tuple[float, float], coord2: Tuple[float, float]) -> float:
    """Calculates great-circle distance in meters between two [lon, lat] WGS84 coordinates."""
    lon1, lat1 = math.radians(coord1[0]), math.radians(coord1[1])
    lon2, lat2 = math.radians(coord2[0]), math.radians(coord2[1])
    dlon = lon2 - lon1
    dlat = lat2 - lat1
    a = math.sin(dlat / 2.0) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2.0) ** 2
    return 2.0 * 6_371_000.0 * math.asin(math.sqrt(a))


def calculate_geojson_pier_length_meters(geojson: GeoJSONFeatureCollection) -> float:
    """Sums Haversine segment lengths across all LineString pier/pontoon features."""
    total_m = 0.0
    for feature in geojson.features:
        geom = feature.geometry
        if geom.get("type") == "LineString":
            coords = geom.get("coordinates", [])
            for i in range(len(coords) - 1):
                total_m += haversine_meters(
                    (float(coords[i][0]), float(coords[i][1])),
                    (float(coords[i + 1][0]), float(coords[i + 1][1])),
                )
    return round(total_m, 1)


def _split_units_by_deployment_mode(total_units: int, mode: DeploymentMode) -> Tuple[int, int]:
    """Splits total mobile units into (usv_count, wheeled_robot_count)."""
    if mode == DeploymentMode.PURE_USV:
        return total_units, 0
    if mode == DeploymentMode.PURE_WHEELED:
        return 0, total_units
    # Hybrid: balanced split favoring wheeled robots for pier slips and USVs for buoys
    wheeled = total_units // 2
    usv = total_units - wheeled
    return usv, wheeled


def _effective_usable_sortie_kwh(hw: HardwareParams) -> float:
    """Scales usable sortie energy cleanly when modular pack capacity changes (30-120 kWh)."""
    # If caller customized robot_usable_sortie_kwh away from default, honor it directly
    if abs(hw.robot_usable_sortie_kwh - 45.0) > 0.01:
        return min(hw.robot_usable_sortie_kwh, hw.robot_battery_nominal_kwh * 0.80)
    # Default 45% usable ratio (accounts for second-life SoH + 20-80% SoC window)
    return round(hw.robot_battery_nominal_kwh * 0.45, 2)


def evaluate_fleet_recipe(
    req: SimulationRequest,
    marina: MarinaProfile,
    usv_count: int,
    wheeled_robot_count: int,
    base_station_count: int,
    buoy_count: int,
    *,
    allow_live_weather: bool = False,
    run_id: Optional[str] = None,
) -> SimulationResponse:
    """
    Runs the hourly discrete-event simulation (`sim core`) for a concrete fleet recipe.

    Incorporates 2026-11-04 alignment specs:
      - Programmable shore-to-robot and robot-to-boat power (22 kW default, up to 50 kW)
      - Modular second-life packs (30-120 kWh nominal, 45 kWh default usable)
      - 74% end-to-end grid-to-plug efficiency (93% wireless USV-to-Buoy transfer)
      - Weather safety pauses (wind > 30 km/h or wave > 5 m pauses floating USVs)
      - Pure USV ($74k), Pure Wheeled ($37k), or Hybrid deployment modes
      - Optional custom contractor quote override for counterfactual wired CAPEX
    """
    hw = req.hardware_params
    overrides = req.site_overrides
    grid_limit_kw = overrides.grid_capacity_kw if overrides.grid_capacity_kw is not None else marina.grid_capacity_kw
    solar_kw = overrides.solar_capacity_kw if overrides.solar_capacity_kw is not None else marina.solar_capacity_kw
    pier_length_m = (
        overrides.pier_length_m
        if overrides.pier_length_m is not None
        else calculate_geojson_pier_length_meters(marina.layout_geojson)
    )
    retail_price = (
        overrides.retail_price_per_kwh
        if overrides.retail_price_per_kwh is not None
        else marina.tariff.retail_price_per_kwh
    )

    priority_key = req.optimization_priority.value
    default_guard = PRIORITY_DEFAULT_GUARDRAILS[priority_key]
    max_grid_util_pct = (
        req.guardrails.max_grid_utilization_pct
        if req.guardrails.max_grid_utilization_pct is not None
        else default_guard["max_grid_utilization_pct"]
    )
    grid_cap_kw = grid_limit_kw * (max_grid_util_pct / 100.0)

    weather = get_marina_weather(
        marina=marina,
        forecast_days=req.num_days,
        solar_kw_override=solar_kw,
        max_wind_speed_kmh=hw.max_wind_speed_kmh,
        max_wave_height_m=hw.max_wave_height_m,
        allow_live_fetch=allow_live_weather,
        allow_fallback=True,
    )
    forecast = generate_demand_forecast(
        marina=marina,
        weather=weather,
        active_boats_per_day=req.active_electric_boats_per_day,
        scenario=req.scenario,
        boat_split_override=req.boat_class_split_override,
    )

    total_mobile_units = max(1, usv_count + wheeled_robot_count)
    usable_per_unit_kwh = _effective_usable_sortie_kwh(hw)
    max_fleet_usable_kwh = total_mobile_units * usable_per_unit_kwh
    current_fleet_usable_kwh = max_fleet_usable_kwh
    max_shore_power_kw = base_station_count * hw.shore_to_robot_kw

    # Priority-specific peak-hour shore recharge policy
    if req.optimization_priority == OptimizationPriority.MAXIMIZE_REVENUE:
        peak_soc_trigger = 0.15
        peak_throttle_ratio = 0.0  # Strictly avoid expensive peak power unless nearly empty
    elif req.optimization_priority == OptimizationPriority.MAXIMIZE_GREEN_ENERGY:
        peak_soc_trigger = 0.20
        peak_throttle_ratio = 0.0  # Rely on solar + off-peak night charging
    else:  # maximize_boat_recharging (VIP high-SLA)
        peak_soc_trigger = 0.75
        peak_throttle_ratio = 0.85

    total_sorties = 0
    total_boats_requested = 0
    total_energy_requested_kwh = 0.0
    unmet_boats = 0
    delivered_leisure_kwh = 0.0
    delivered_sport_kwh = 0.0
    delivered_yacht_kwh = 0.0
    raw_solar_kwh = 0.0
    raw_off_peak_grid_kwh = 0.0
    raw_peak_grid_kwh = 0.0
    peak_kolbev_grid_kw = 0.0
    peak_counterfactual_kw = 0.0
    smart_elec_cost = 0.0
    unmanaged_elec_cost = 0.0
    tri_state_series: List[TriStateHourlyPoint] = []

    # Active marina charging queues (boats remain berthed across multiple hours while charging)
    # Sport boats have a short turnaround SLA window (default 2 hours); leisure & yachts charge overnight
    pending_sport_queue: List[Tuple[float, int]] = []  # (remaining_kwh, hours_left_before_sla_miss)
    pending_leisure_kwh = 0.0
    pending_yacht_kwh = 0.0
    sport_sla_hours = max(1, math.ceil(req.guardrails.max_wait_minutes_sport / 60.0))

    hours_count = min(len(weather.hourly), len(forecast.hourly_demand))
    for idx in range(hours_count):
        w = weather.hourly[idx]
        d = forecast.hourly_demand[idx]
        hod = idx % 24
        is_peak = marina.tariff.peak_hours_start <= hod < marina.tariff.peak_hours_end
        unit_rate = marina.tariff.peak_rate_per_kwh if is_peak else marina.tariff.off_peak_rate_per_kwh

        req_energy_kwh = d.leisure_energy_kwh + d.sport_energy_kwh + d.superyacht_aux_kwh
        total_boats_requested += d.expected_boats_arriving
        total_energy_requested_kwh += req_energy_kwh
        peak_counterfactual_kw = max(peak_counterfactual_kw, d.unmanaged_peak_kw)
        unmanaged_elec_cost += (req_energy_kwh / hw.end_to_end_efficiency) * marina.tariff.peak_rate_per_kwh

        # Enqueue newly arriving boat charging requests
        if d.sport_energy_kwh > 0.0:
            pending_sport_queue.append((d.sport_energy_kwh, sport_sla_hours))
        pending_leisure_kwh += d.leisure_energy_kwh
        pending_yacht_kwh += d.superyacht_aux_kwh

        # Active units in this hour: severe wind/waves pause floating USVs; wheeled robots keep running on fixed piers
        active_usvs = usv_count if w.usv_operation_allowed else 0
        active_wheeled = wheeled_robot_count
        active_units = active_usvs + active_wheeled

        # Hourly power delivery limit across active units (~0.90 duty factor for docking/transit)
        hourly_dispatch_budget_kwh = min(
            current_fleet_usable_kwh,
            active_units * min(usable_per_unit_kwh, hw.robot_to_boat_kw * 0.90),
        )
        delivered_this_hour_kwh = 0.0

        # 1) Prioritize Sport e-boats first (tight turnaround SLA)
        next_sport_queue: List[Tuple[float, int]] = []
        for rem_kwh, hrs_left in pending_sport_queue:
            served = min(rem_kwh, hourly_dispatch_budget_kwh)
            rem_kwh -= served
            hourly_dispatch_budget_kwh -= served
            delivered_sport_kwh += served
            delivered_this_hour_kwh += served
            if rem_kwh > 1.0:
                if hrs_left - 1 > 0:
                    next_sport_queue.append((rem_kwh, hrs_left - 1))
                else:
                    unmet_boats += max(1, round(rem_kwh / 45.0))
        pending_sport_queue = next_sport_queue

        # 2) Serve Leisure e-boats and Superyacht harbor batteries
        if pending_leisure_kwh > 0.0 and hourly_dispatch_budget_kwh > 0.0:
            served = min(pending_leisure_kwh, hourly_dispatch_budget_kwh)
            pending_leisure_kwh -= served
            hourly_dispatch_budget_kwh -= served
            delivered_leisure_kwh += served
            delivered_this_hour_kwh += served

        if pending_yacht_kwh > 0.0 and hourly_dispatch_budget_kwh > 0.0:
            served = min(pending_yacht_kwh, hourly_dispatch_budget_kwh)
            pending_yacht_kwh -= served
            hourly_dispatch_budget_kwh -= served
            delivered_yacht_kwh += served
            delivered_this_hour_kwh += served

        # Overnight deadline check at 08:00 AM: any uncharged leisure/yacht backlog from previous day counts as missed
        if hod == 8:
            leftover = pending_leisure_kwh + pending_yacht_kwh
            if leftover > 5.0:
                unmet_boats += max(1, round(leftover / 35.0))
                pending_leisure_kwh = 0.0
                pending_yacht_kwh = 0.0

        if delivered_this_hour_kwh > 0.0:
            total_sorties += max(1, math.ceil(delivered_this_hour_kwh / usable_per_unit_kwh))
            current_fleet_usable_kwh = max(0.0, current_fleet_usable_kwh - delivered_this_hour_kwh)

        # Smart Shore Base Station Recharging
        deficit_usable_kwh = max_fleet_usable_kwh - current_fleet_usable_kwh
        gross_needed_kwh = deficit_usable_kwh / hw.end_to_end_efficiency
        soc_fraction = current_fleet_usable_kwh / max(max_fleet_usable_kwh, 1.0)

        # Always harvest free on-site solar first (up to shore base limit and battery deficit)
        solar_used_kw = min(gross_needed_kwh, w.estimated_solar_kw, max_shore_power_kw)
        remaining_after_solar = max(0.0, gross_needed_kwh - solar_used_kw)
        remaining_shore_headroom = max(0.0, min(max_shore_power_kw, grid_cap_kw) - solar_used_kw)

        if not is_peak or soc_fraction < peak_soc_trigger:
            allowed_grid_kw = remaining_shore_headroom
        else:
            allowed_grid_kw = remaining_shore_headroom * peak_throttle_ratio

        grid_drawn_kw = min(remaining_after_solar, allowed_grid_kw)
        total_recharged_inflow_kw = solar_used_kw + grid_drawn_kw
        current_fleet_usable_kwh = min(
            max_fleet_usable_kwh,
            current_fleet_usable_kwh + total_recharged_inflow_kw * hw.end_to_end_efficiency,
        )

        raw_solar_kwh += solar_used_kw
        if is_peak:
            raw_peak_grid_kwh += grid_drawn_kw
        else:
            raw_off_peak_grid_kwh += grid_drawn_kw

        peak_kolbev_grid_kw = max(peak_kolbev_grid_kw, grid_drawn_kw)
        smart_elec_cost += grid_drawn_kw * unit_rate

        # Tri-State Opportunity Classification
        if d.unmanaged_peak_kw > grid_cap_kw * 0.55 and delivered_this_hour_kwh > 0:
            tri_state = "blue_peak_shield"
        elif (not is_peak) or solar_used_kw > 1.0:
            tri_state = "green_charge"
        else:
            tri_state = "amber_standby"

        if idx < 24:
            tri_state_series.append(
                TriStateHourlyPoint(
                    hour=f"{hod:02d}:00",
                    tri_state=tri_state,
                    tariff_period="peak" if is_peak else "off_peak",
                    tariff_rate=round(unit_rate, 4),
                    kolbev_grid_draw_kw=round(grid_drawn_kw, 1),
                    solar_used_kw=round(solar_used_kw, 1),
                    counterfactual_unmanaged_kw=round(d.unmanaged_peak_kw, 1),
                    fleet_usable_soc_pct=round((current_fleet_usable_kwh / max(max_fleet_usable_kwh, 1.0)) * 100.0, 1),
                )
            )

    # Account for any unserved sport/leisure energy still queued at the end of the horizon
    end_backlog_kwh = pending_leisure_kwh + pending_yacht_kwh + sum(k for k, _ in pending_sport_queue)
    if end_backlog_kwh > 25.0:
        unmet_boats += max(1, round(end_backlog_kwh / 40.0))

    total_delivered_kwh = delivered_leisure_kwh + delivered_sport_kwh + delivered_yacht_kwh
    # Steady-state weekly inflow so Sankey inflow == delivered + conversion/travel losses identically
    steady_inflow_kwh = total_delivered_kwh / hw.end_to_end_efficiency if total_delivered_kwh > 0 else 0.0
    raw_inflow_sum = raw_solar_kwh + raw_off_peak_grid_kwh + raw_peak_grid_kwh
    if raw_inflow_sum > 0.0 and steady_inflow_kwh > 0.0:
        solar_share = raw_solar_kwh / raw_inflow_sum
        off_peak_share = raw_off_peak_grid_kwh / raw_inflow_sum
        peak_share = raw_peak_grid_kwh / raw_inflow_sum
    else:
        solar_share, off_peak_share, peak_share = 0.0, 1.0, 0.0

    sankey_solar = round(steady_inflow_kwh * solar_share, 1)
    sankey_off_peak = round(steady_inflow_kwh * off_peak_share, 1)
    sankey_peak = round(max(0.0, steady_inflow_kwh - sankey_solar - sankey_off_peak), 1)
    sankey_total_inflow = round(sankey_solar + sankey_off_peak + sankey_peak, 1)

    sankey_leisure = round(delivered_leisure_kwh, 1)
    sankey_sport = round(delivered_sport_kwh, 1)
    sankey_yacht = round(delivered_yacht_kwh, 1)
    sankey_loss = round(max(0.0, sankey_total_inflow - sankey_leisure - sankey_sport - sankey_yacht), 1)

    green_score_pct = round(
        ((sankey_solar + sankey_off_peak) / max(sankey_total_inflow, 1.0)) * 100.0, 1
    )
    sla_pct = round(
        100.0 * (1.0 - unmet_boats / max(total_boats_requested, 1)), 1
    )

    # Demand charge penalty added to unmanaged counterfactual if direct plug-in exceeds grid limit
    grid_excess_kw = max(0.0, peak_counterfactual_kw - grid_limit_kw)
    if grid_excess_kw > 0 and marina.tariff.demand_charge_per_kw_month > 0:
        unmanaged_elec_cost += (grid_excess_kw * marina.tariff.demand_charge_per_kw_month) * (req.num_days / 30.0)

    # Normalize net margin to a 7-day weekly basis
    scale_to_week = 7.0 / max(req.num_days, 1)
    weekly_net_margin = round((total_delivered_kwh * retail_price - smart_elec_cost) * scale_to_week, 2)

    # CAPEX / OPEX Counterfactual
    kolbev_capex_usd = (
        usv_count * USV_UNIT_CAPEX_USD
        + wheeled_robot_count * WHEELED_ROBOT_CAPEX_USD
        + base_station_count * BASE_STATION_CAPEX_USD
        + buoy_count * BUOY_ADAPTER_CAPEX_USD
    )
    # Wheeled robot subscription scales at half the USV bundle rate
    kolbev_monthly_opex_usd = (
        usv_count * MONTHLY_OPEX_PER_BUNDLE_USD
        + wheeled_robot_count * (MONTHLY_OPEX_PER_BUNDLE_USD * 0.5)
    )

    wired_trenching = round(pier_length_m * FIXED_TRENCHING_COST_PER_METER_USD, 0)
    target_slips = max(marina.electrified_target_slips, round(req.active_electric_boats_per_day * 1.1))
    wired_pedestals = round(target_slips * FIXED_FAST_CHARGER_PEDESTAL_USD, 0)
    wired_grid_upgrade = round(grid_excess_kw * GRID_UPGRADE_COST_PER_KW_OVER_LIMIT_USD, 0)
    if overrides.custom_wired_quote_override_usd is not None:
        wired_total = round(overrides.custom_wired_quote_override_usd, 0)
    else:
        wired_total = wired_trenching + wired_pedestals + wired_grid_upgrade

    # CO2e Accounting
    co2_factor = CO2_NET_AVOIDED_KG_PER_KWH.get(marina.country_code.value, 0.93)
    net_co2_kg = round(total_delivered_kwh * co2_factor, 1)
    petrol_liters = round(total_delivered_kwh * PETROL_LITERS_PER_KWH_PLUG, 1)
    seasonal_co2_tons = round(
        total_mobile_units * (23_600.0 * co2_factor / 1000.0 + SECOND_LIFE_CONSERVATIVE_TONS_PER_SEASON),
        1,
    )
    second_life_headline = round(total_mobile_units * SECOND_LIFE_HEADLINE_CREDIT_TONS_PER_PACK, 1)
    embodied_debit = total_mobile_units * EMBODIED_HARDWARE_DEBIT_TONS_PER_SYSTEM
    carbon_payback_mo = round((embodied_debit / max(seasonal_co2_tons, 1.0)) * 6.0, 1)

    return SimulationResponse(
        run_id=run_id or f"sim_{marina.marina_id}_{uuid.uuid4().hex[:8]}",
        marina_id=marina.marina_id,
        optimization_priority=req.optimization_priority,
        recommended_fleet=RecommendedFleet(
            deployment_mode=req.deployment_mode,
            usv_count=usv_count,
            wheeled_robot_count=wheeled_robot_count,
            base_station_count=base_station_count,
            buoy_count=buoy_count,
        ),
        kpis=SimulationKPIs(
            total_sorties_completed=total_sorties,
            unmet_boat_requests=unmet_boats,
            boats_charged_sla_pct=sla_pct,
            green_score_pct=green_score_pct,
            peak_kolbev_grid_kw=round(peak_kolbev_grid_kw, 1),
            counterfactual_unmanaged_peak_kw=round(peak_counterfactual_kw, 1),
            grid_limit_exceeded_without_kolbev=peak_counterfactual_kw > grid_limit_kw,
            tariff_currency=marina.tariff.currency,
            electricity_cost_smart=round(smart_elec_cost, 2),
            electricity_cost_unmanaged=round(unmanaged_elec_cost, 2),
            weekly_net_margin=weekly_net_margin,
        ),
        capex_counterfactual=CapexCounterfactual(
            kolbev_turnkey_capex_usd=round(kolbev_capex_usd, 0),
            kolbev_monthly_opex_usd=round(kolbev_monthly_opex_usd, 0),
            wired_trenching_usd=wired_trenching,
            wired_pedestals_usd=wired_pedestals,
            wired_grid_upgrade_usd=wired_grid_upgrade,
            wired_total_capex_usd=wired_total,
            capex_saved_usd=round(wired_total - kolbev_capex_usd, 0),
            estimated_permit_months_saved=AVG_PERMIT_TRENCHING_MONTHS_SAVED,
        ),
        co2_ledger=Co2Ledger(
            net_co2e_avoided_kg=net_co2_kg,
            petrol_displaced_liters=petrol_liters,
            seasonal_co2e_tons=seasonal_co2_tons,
            second_life_headline_credit_tons=second_life_headline,
            carbon_payback_months=carbon_payback_mo,
        ),
        sankey_energy_flow=SankeyEnergyFlow(
            solar_kwh=sankey_solar,
            off_peak_grid_kwh=sankey_off_peak,
            peak_grid_kwh=sankey_peak,
            total_fleet_inflow_kwh=sankey_total_inflow,
            leisure_boats_kwh=sankey_leisure,
            sport_boats_kwh=sankey_sport,
            superyacht_aux_kwh=sankey_yacht,
            conversion_and_travel_loss_kwh=sankey_loss,
        ),
        tri_state_timeline=tri_state_series,
    )


def _to_pareto_summary(sim: SimulationResponse, meets_guardrails: bool) -> ParetoFleetSummary:
    return ParetoFleetSummary(
        usv_count=sim.recommended_fleet.usv_count,
        wheeled_robot_count=sim.recommended_fleet.wheeled_robot_count,
        base_station_count=sim.recommended_fleet.base_station_count,
        buoy_count=sim.recommended_fleet.buoy_count,
        sla_pct=sim.kpis.boats_charged_sla_pct,
        green_score_pct=sim.kpis.green_score_pct,
        weekly_net_margin=sim.kpis.weekly_net_margin,
        kolbev_capex_usd=sim.capex_counterfactual.kolbev_turnkey_capex_usd,
        kolbev_monthly_opex_usd=sim.capex_counterfactual.kolbev_monthly_opex_usd,
        peak_grid_kw=sim.kpis.peak_kolbev_grid_kw,
        meets_guardrails=meets_guardrails,
    )


def _select_best_candidate_for_priority(
    req: SimulationRequest,
    marina: MarinaProfile,
    *,
    allow_live_weather: bool = False,
) -> Tuple[SimulationResponse, List[ParetoFleetSummary]]:
    """Sweeps candidate fleet recipes and selects the optimal fleet under the active priority's guardrails."""
    priority = req.optimization_priority
    default_guard = PRIORITY_DEFAULT_GUARDRAILS[priority.value]
    min_sla = (
        req.guardrails.min_boats_charged_sla_pct
        if req.guardrails.min_boats_charged_sla_pct is not None
        else default_guard["min_boats_charged_sla_pct"]
    )
    max_grid_util = (
        req.guardrails.max_grid_utilization_pct
        if req.guardrails.max_grid_utilization_pct is not None
        else default_guard["max_grid_utilization_pct"]
    )
    grid_limit_kw = (
        req.site_overrides.grid_capacity_kw
        if req.site_overrides.grid_capacity_kw is not None
        else marina.grid_capacity_kw
    )
    max_allowed_kw = grid_limit_kw * (max_grid_util / 100.0)

    # Candidate unit counts scaled to daily boat load (keeps sweeps fast & realistic)
    max_units = min(12, max(6, math.ceil(req.active_electric_boats_per_day / 3.0) + 1))
    candidates: List[Tuple[SimulationResponse, bool]] = []

    for total_units in range(1, max_units + 1):
        usv_n, wheeled_n = _split_units_by_deployment_mode(total_units, req.deployment_mode)
        # Confirmed Nov 4 ratio: ~1 base per 4 units minimum, testing up to 1 base per unit (capped at 4) for overnight recharge
        min_bases = max(1, math.ceil(total_units / 4.0))
        base_options = list(range(min_bases, min(total_units, 4) + 1))
        buoy_n = total_units * 2

        for bases in base_options:
            sim = evaluate_fleet_recipe(
                req=req,
                marina=marina,
                usv_count=usv_n,
                wheeled_robot_count=wheeled_n,
                base_station_count=bases,
                buoy_count=buoy_n,
                allow_live_weather=allow_live_weather,
            )
            passes = (
                sim.kpis.boats_charged_sla_pct >= min_sla
                and sim.kpis.peak_kolbev_grid_kw <= max_allowed_kw + 0.1
            )
            candidates.append((sim, passes))

    passing = [sim for sim, ok in candidates if ok]
    pool = passing if passing else [sim for sim, _ in candidates]

    if priority == OptimizationPriority.MAXIMIZE_REVENUE:
        # Maximize weekly net profit after amortized robot OPEX; tie-break on lowest CAPEX
        def _rev_key(s: SimulationResponse):
            weekly_opex = s.capex_counterfactual.kolbev_monthly_opex_usd * (7.0 / 30.0)
            net_after_opex = s.kpis.weekly_net_margin - weekly_opex
            return (round(net_after_opex, 2), -s.capex_counterfactual.kolbev_turnkey_capex_usd)

        best = max(pool, key=_rev_key)
    elif priority == OptimizationPriority.MAXIMIZE_GREEN_ENERGY:
        # Pick the lowest-CAPEX fleet within 3 percentage points of the highest achievable Green Score
        max_green = max(s.kpis.green_score_pct for s in pool)
        near_top_green = [s for s in pool if s.kpis.green_score_pct >= max_green - 3.0]
        best = min(
            near_top_green,
            key=lambda s: (
                s.capex_counterfactual.kolbev_turnkey_capex_usd,
                -s.kpis.green_score_pct,
                -s.kpis.boats_charged_sla_pct,
            ),
        )
    else:
        # Maximize Boat Recharging: if any meet >= min_sla, pick lowest CAPEX among them; else highest SLA
        if passing:
            best = min(
                passing,
                key=lambda s: (
                    s.capex_counterfactual.kolbev_turnkey_capex_usd,
                    -s.kpis.boats_charged_sla_pct,
                ),
            )
        else:
            best = max(
                pool,
                key=lambda s: (
                    s.kpis.boats_charged_sla_pct,
                    -s.capex_counterfactual.kolbev_turnkey_capex_usd,
                ),
            )

    summaries = [_to_pareto_summary(s, ok) for s, ok in candidates]
    return best, summaries


def run_simulation(
    req: SimulationRequest,
    marina: MarinaProfile,
    *,
    allow_live_weather: bool = False,
) -> SimulationResponse:
    """Entry point for POST /api/v1/simulations (supports auto-sizing or explicit fleet counts)."""
    fo = req.fleet_override
    if not fo.auto_size and (fo.usv_count is not None or fo.wheeled_robot_count is not None):
        usv_n = fo.usv_count or 0
        wheeled_n = fo.wheeled_robot_count or 0
        total_units = max(1, usv_n + wheeled_n)
        if usv_n == 0 and wheeled_n == 0:
            usv_n, wheeled_n = _split_units_by_deployment_mode(2, req.deployment_mode)
            total_units = 2
        bases = fo.base_station_count or max(1, math.ceil(total_units / 4.0))
        buoys = fo.buoy_count if fo.buoy_count is not None else total_units * 2
        return evaluate_fleet_recipe(
            req=req,
            marina=marina,
            usv_count=usv_n,
            wheeled_robot_count=wheeled_n,
            base_station_count=bases,
            buoy_count=buoys,
            allow_live_weather=allow_live_weather,
        )

    best, _ = _select_best_candidate_for_priority(req, marina, allow_live_weather=allow_live_weather)
    return best


def compute_pareto_recommendations(
    marina: MarinaProfile,
    boats_per_day: int = 18,
    deployment_mode: DeploymentMode = DeploymentMode.PURE_USV,
    solar_capacity_kw: Optional[float] = None,
    *,
    allow_live_weather: bool = False,
) -> ParetoResponse:
    """Computes the winning fleet for all 3 priority modes plus the non-dominated Pareto frontier."""
    recommended_by_priority: Dict[str, ParetoFleetSummary] = {}
    all_candidates: List[ParetoFleetSummary] = []

    for mode in (
        OptimizationPriority.MAXIMIZE_REVENUE,
        OptimizationPriority.MAXIMIZE_GREEN_ENERGY,
        OptimizationPriority.MAXIMIZE_BOAT_RECHARGING,
    ):
        req = SimulationRequest(
            marina_id=marina.marina_id,
            num_days=7,
            optimization_priority=mode,
            deployment_mode=deployment_mode,
            active_electric_boats_per_day=boats_per_day,
        )
        if solar_capacity_kw is not None:
            req.site_overrides.solar_capacity_kw = solar_capacity_kw
        best, summaries = _select_best_candidate_for_priority(
            req, marina, allow_live_weather=allow_live_weather
        )
        default_min_sla = PRIORITY_DEFAULT_GUARDRAILS[mode.value]["min_boats_charged_sla_pct"]
        recommended_by_priority[mode.value] = _to_pareto_summary(
            best, best.kpis.boats_charged_sla_pct >= default_min_sla
        )
        all_candidates.extend(summaries)

    # Deduplicate by hardware tuple and filter to Pareto-optimal (non-dominated) points
    unique: Dict[Tuple[int, int, int, int], ParetoFleetSummary] = {}
    for pt in all_candidates:
        key = (pt.usv_count, pt.wheeled_robot_count, pt.base_station_count, pt.buoy_count)
        prev = unique.get(key)
        if prev is None or (pt.sla_pct, pt.green_score_pct) > (prev.sla_pct, prev.green_score_pct):
            unique[key] = pt

    pts = list(unique.values())
    frontier: List[ParetoFleetSummary] = []
    for a in pts:
        dominated = False
        for b in pts:
            if a is b:
                continue
            if (
                b.kolbev_capex_usd <= a.kolbev_capex_usd
                and b.sla_pct >= a.sla_pct
                and b.green_score_pct >= a.green_score_pct
                and (
                    b.kolbev_capex_usd < a.kolbev_capex_usd
                    or b.sla_pct > a.sla_pct
                    or b.green_score_pct > a.green_score_pct
                )
            ):
                dominated = True
                break
        if not dominated:
            frontier.append(a)

    frontier.sort(key=lambda p: (p.kolbev_capex_usd, -p.sla_pct))
    return ParetoResponse(
        marina_id=marina.marina_id,
        boats_per_day=boats_per_day,
        deployment_mode=deployment_mode,
        recommended_by_priority=recommended_by_priority,
        pareto_frontier=frontier,
    )
