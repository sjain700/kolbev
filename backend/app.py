"""
MarineKolbevCharge (Molbev) — Backend API & Discrete-Event Simulator Starter
=============================================================================
Framework : Python 3.11+ | FastAPI | Pydantic v2
Run with  : uvicorn backend.app:app --reload --port 8000
Swagger UI: http://localhost:8000/docs (Share this URL/JSON with your UI Dev!)

Incorporates confirmed marina pilot & hardware baseline specs:
  - Pilot Marinas:
      1. Marina Enge (Zurich, CH): 250 kVA grid, ewz.natur 2026 tariffs
         (Peak 26.25 Rp./kWh, Off-Peak 15.90 Rp./kWh, +CHF 10.90/mo fixed,
          optional CHF 14.40/kW/mo peak demand charge)
      2. Port de Cap d'Ail (France, next to Monaco): 1,000 kVA (1 MVA) grid,
         €0.1927/kWh tariff (from 1 Feb 2026)
  - Target Vessel Profiles:
      * Leisure e-boats: 40–100 kWh pack, 3.7–11 kW AC charging
      * Sport e-boats ("power-peak problem"): 80–100 kWh pack, 135–270 kW DC fast charging
      * Superyachts (40–80m): 50–300 kW continuous draw (optional/deprioritized for pilot)
  - Hardware & Economics:
      * Mobile Units: Floating USV (100 kWh pack, 45 kWh net sortable budget per cycle,
        3–5 knots travel speed, 93% transfer efficiency, linear curve in 20–80% SoC)
        or Wheeled Dock Robot
      * Stationary Adapters: Buoy A (smart mooring buoy) & Buoy B / Shore Base Station
        (22 kW initial shore recharge -> 50 kW future)
      * CAPEX: $80,000 USD per turnkey single-robot system ($74k USV + $2k base + $2k buoys)
      * OPEX Option: $6,000 USD / month subscription per robot unit
  - CO2e Offset Factors (per kWh delivered at boat plug):
      * CH (Lake Zurich): 0.93 kg CO2e/kWh | FR (Cap d'Ail): 1.03 kg CO2e/kWh | DE: 0.59 kg CO2e/kWh
      * Second-life battery credit: 6–9 t CO2e headline per 100 kWh pack (0.75 t/season conservative)
      * Embodied hardware debit: ~10 t CO2e per USV + 3 buoys (<6 mo carbon payback)
"""

from __future__ import annotations

import copy
import json
import math
import random
from enum import Enum
from typing import Dict, List, Literal, Optional, Tuple

try:
    from fastapi import FastAPI, HTTPException, Query
    from fastapi.middleware.cors import CORSMiddleware
    from pydantic import BaseModel, Field

    app = FastAPI(
        title="MarineKolbevCharge Intelligence API",
        description=(
            "REST API & Discrete-Event Simulation Engine for Kolbev's Autonomous "
            "Marina Charging Dashboard (Marina Enge & Port de Cap d'Ail Pilot)."
        ),
        version="1.0.0",
    )

    # Enable CORS so the Frontend Developer (React / Next.js / Angular / Vue) can call localhost:8000 directly
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    _HAS_FASTAPI = True
except ImportError:
    _HAS_FASTAPI = False
    # Graceful fallback so `python3 -m backend.app` runs out-of-the-box even before `pip install fastapi uvicorn pydantic`
    class HTTPException(Exception):
        def __init__(self, status_code: int, detail: str):
            super().__init__(f"{status_code}: {detail}")

    def Query(default=None, **_kwargs):
        return default

    def Field(default=..., default_factory=None, **_kwargs):
        return default_factory() if default_factory is not None else default

    class BaseModel:
        def __init__(self, **kwargs):
            for k, v in self.__class__.__dict__.items():
                if not k.startswith("_") and not callable(v):
                    setattr(self, k, copy.deepcopy(v))
            for k, v in kwargs.items():
                setattr(self, k, v)

        def model_copy(self, deep: bool = False):
            return copy.deepcopy(self) if deep else copy.copy(self)

        def model_dump(self):
            def _conv(obj):
                if isinstance(obj, Enum):
                    return obj.value
                if isinstance(obj, BaseModel):
                    return {k: _conv(v) for k, v in obj.__dict__.items()}
                if isinstance(obj, list):
                    return [_conv(i) for i in obj]
                if isinstance(obj, tuple):
                    return [_conv(i) for i in obj]
                if isinstance(obj, dict):
                    return {k: _conv(v) for k, v in obj.items()}
                return obj
            return _conv(self)

    class _DummyApp:
        def get(self, *_a, **_kw):
            return lambda fn: fn

        def post(self, *_a, **_kw):
            return lambda fn: fn

    app = _DummyApp()


# =====================================================================
# 1. CONSTANTS & CONFIRMED KOLBEV DOMAIN PARAMETERS
# =====================================================================

class CountryCode(str, Enum):
    CH = "CH"  # Switzerland (Lake Zurich — Marina Enge)
    FR = "FR"  # France (Monaco border — Port de Cap d'Ail)
    DE = "DE"  # Germany (Expansion benchmark)
    IT = "IT"
    SE = "SE"
    NL = "NL"


class RobotType(str, Enum):
    FLOATING_USV = "floating_usv"
    WHEELED_DOCK = "wheeled_dock"


# Net avoided kg CO2e per kWh delivered at boat plug (pilot reference factors)
CO2_NET_AVOIDED_KG_PER_KWH: Dict[CountryCode, float] = {
    CountryCode.CH: 0.93,  # Petrol displaced ~1.1 kg - (1.35 kWh grid * 0.125 CH factor)
    CountryCode.FR: 1.03,  # Petrol displaced ~1.1 kg - (1.35 kWh grid * 0.050 FR factor)
    CountryCode.DE: 0.59,  # Petrol displaced ~1.1 kg - (1.35 kWh grid * 0.380 DE factor)
    CountryCode.IT: 0.72,
    CountryCode.SE: 1.05,
    CountryCode.NL: 0.68,
}

PETROL_LITERS_PER_KWH_PLUG = 0.40  # Midpoint of 0.34–0.46 L/kWh at boat plug
SECOND_LIFE_CREDIT_TONS_PER_PACK = 7.5  # Midpoint of 6–9 t CO2e per 100 kWh pack
SECOND_LIFE_SEASONAL_TONS_PER_USV = 0.75  # Midpoint of 0.5–1.0 t CO2e / drone-season
EMBODIED_HARDWARE_DEBIT_TONS_PER_SYSTEM = 10.0  # Midpoint of 8–12 t CO2e (USV + 3 buoys)

# CAPEX & OPEX unit costs (USD)
USV_UNIT_COST_USD = 74_000.0
SHORE_BASE_COST_USD = 2_000.0
BUOY_ADAPTER_COST_USD = 2_000.0
TURNKEY_SINGLE_SYSTEM_CAPEX_USD = 80_000.0
MONTHLY_OPEX_SUBSCRIPTION_PER_ROBOT_USD = 6_000.0

# Counterfactual Fixed Infrastructure Assumptions (Wired trenching + marine transformers)
FIXED_TRENCHING_COST_PER_METER_USD = 1_450.0  # Underwater/pontoon armored cabling & civil works
FIXED_FAST_CHARGER_PEDESTAL_USD = 28_000.0  # Marine-grade DC/AC pedestal per equipped slip
GRID_UPGRADE_COST_PER_KW_OVER_LIMIT_USD = 950.0  # Utility substation transformer upgrade penalty


# =====================================================================
# 2. PYDANTIC DATA MODELS (SHARED CONTRACT WITH UI DEVELOPER)
# =====================================================================

class GeoJSONLineStringFeature(BaseModel):
    type: Literal["Feature"] = "Feature"
    properties: Dict[str, str | int | float] = Field(default_factory=dict)
    geometry: Dict[str, object]


class GeoJSONFeatureCollection(BaseModel):
    type: Literal["FeatureCollection"] = "FeatureCollection"
    features: List[GeoJSONLineStringFeature]


class BoatMixConfig(BaseModel):
    leisure_eboats_pct: float = Field(
        70.0, ge=0, le=100, description="40-100 kWh pack, 3.7-11 kW AC charging"
    )
    sport_eboats_pct: float = Field(
        30.0, ge=0, le=100, description="80-100 kWh pack, 135-270 kW fast charging (power-peak problem)"
    )
    superyachts_pct: float = Field(
        0.0, ge=0, le=100, description="40-80m yachts, 50-300 kW base-load (not primary pilot target)"
    )


class TariffSchedule(BaseModel):
    currency: str = Field(..., examples=["CHF", "EUR"])
    peak_rate_per_kwh: float = Field(..., description="Peak electricity price in local currency/kWh")
    off_peak_rate_per_kwh: float = Field(..., description="Off-peak electricity price in local currency/kWh")
    peak_hours_start: int = Field(7, ge=0, le=23)
    peak_hours_end: int = Field(20, ge=0, le=23)
    fixed_monthly_charge: float = Field(0.0, description="Monthly fixed metering + basic charge")
    demand_charge_per_kw_month: float = Field(
        0.0, description="Monthly peak demand charge per kW (e.g. CHF 14.40/kW/mo for Zurich ewz)"
    )


class MarinaProfile(BaseModel):
    marina_id: str
    name: str
    country_code: CountryCode
    coordinates: Tuple[float, float] = Field(..., description="[longitude, latitude]")
    slip_count: int
    electrified_target_slips: int = Field(..., description="Number of slips actively requesting EV charging")
    grid_capacity_kw: float = Field(..., description="Site transformer/grid limit in kW/kVA")
    solar_capacity_kw: float = Field(0.0, ge=0, description="On-site solar PV capacity (0 for pilot, future-ready)")
    shore_station_location: Tuple[float, float] = Field(..., description="[longitude, latitude]")
    tariff: TariffSchedule
    default_boat_mix: BoatMixConfig
    layout_geojson: GeoJSONFeatureCollection
    computed_pier_cable_length_m: Optional[float] = None


class SimulationRequest(BaseModel):
    marina_id: str = Field("zurich_enge", description="ID of target marina or 'custom'")
    num_days: int = Field(7, ge=1, le=90, description="Number of days to simulate (e.g., 7-day week or 90-day pilot)")
    active_electric_boats_per_day: int = Field(18, ge=1, le=200)
    boat_mix: Optional[BoatMixConfig] = None

    # Kolbev Hardware & Fleet Knobs
    robot_type: RobotType = RobotType.FLOATING_USV
    robot_count: int = Field(2, ge=1, le=20, description="Number of autonomous USVs / wheeled robots")
    robot_battery_capacity_kwh: float = Field(100.0, ge=40.0, le=300.0)
    usable_sortie_kwh: float = Field(45.0, description="Net deliverable kWh per sortie (20-80% SoC window)")
    shore_base_station_count: int = Field(1, ge=1, le=10, description="1-2 for pilot; recommended dynamically")
    shore_recharge_speed_kw: float = Field(22.0, description="22 kW starting value -> 50 kW future value")
    buoy_adapter_count: int = Field(4, ge=1, le=50, description="Stationary Buoy A/B adapters ($2k each)")
    charging_efficiency: float = Field(0.93, gt=0.5, le=1.0, description="93% transfer efficiency confirmed by Kolbev")
    smart_tariff_charging_enabled: bool = Field(
        True, description="Prioritize off-peak / solar recharge to minimize tariff & grid peak"
    )
    solar_capacity_override_kw: Optional[float] = Field(
        None, ge=0.0, description="Optional override to test 'what-if' solar PV installations"
    )


classHourlyPoint = Dict[str, float | int | str]


class SimulationResponse(BaseModel):
    marina_id: str
    marina_name: str
    country_code: CountryCode
    num_days_simulated: int

    # Fleet & Infrastructure Summary
    recommended_shore_stations: int
    total_sorties_completed: int
    unmet_boat_requests: int
    service_sla_met_pct: float
    total_energy_delivered_plug_kwh: float
    total_grid_energy_drawn_kwh: float
    total_solar_energy_used_kwh: float

    # Grid Peak Comparison (The "Sport Boat Power-Peak Problem")
    peak_grid_draw_with_kolbev_kw: float
    counterfactual_unmanaged_peak_kw: float
    marina_grid_limit_kw: float
    grid_limit_exceeded_without_kolbev: bool

    # Commercial CAPEX / OPEX Counterfactuals (USD & Local Tariff Currency)
    kolbev_turnkey_capex_usd: float
    kolbev_monthly_opex_option_usd: float
    counterfactual_wired_capex_usd: float
    capex_saved_usd: float
    estimated_civil_permit_months_saved: int = 18
    electricity_cost_smart_local: float
    electricity_cost_unmanaged_local: float
    tariff_currency: str

    # Environmental / CO2e Impact
    net_co2e_avoided_kg: float
    petrol_displaced_liters: float
    annualized_seasonal_co2e_tons: float
    second_life_pack_headline_credit_tons: float
    carbon_payback_months: float

    # 24-Hour Representative Time-Series for Frontend Charts
    hourly_timeseries_sample: List[Dict[str, float | int | str]]


class ParetoSolutionPoint(BaseModel):
    solution_label: str
    robot_count: int
    shore_base_stations: int
    shore_charger_kw: float
    buoy_count: int
    kolbev_capex_usd: float
    monthly_opex_usd: float
    peak_grid_kw: float
    sla_served_pct: float
    seasonal_co2_saved_tons: float


# =====================================================================
# 3. PRE-CONFIGURED PILOT MARINAS (ENGE ZURICH & PORT DE CAP D'AIL)
# =====================================================================

PILOT_MARINAS: Dict[str, MarinaProfile] = {
    "zurich_enge": MarinaProfile(
        marina_id="zurich_enge",
        name="Marina Enge (Zurich)",
        country_code=CountryCode.CH,
        coordinates=(8.5362, 47.3614),
        slip_count=95,
        electrified_target_slips=20,
        grid_capacity_kw=250.0,  # Pilot baseline: Enge = 250 kVA
        solar_capacity_kw=0.0,   # Confirmed: No solar currently, future-proofed
        shore_station_location=(8.5359, 47.3618),
        tariff=TariffSchedule(
            currency="CHF",
            peak_rate_per_kwh=0.2625,      # Confirmed: ewz.natur 2026 LV Peak = 26.25 Rp./kWh
            off_peak_rate_per_kwh=0.1590,  # Confirmed: ewz.natur 2026 LV Off-Peak = 15.90 Rp./kWh
            peak_hours_start=7,
            peak_hours_end=20,
            fixed_monthly_charge=10.90,    # CHF 6.90 metering + CHF 4.00 basic charge
            demand_charge_per_kw_month=14.40,
        ),
        default_boat_mix=BoatMixConfig(
            leisure_eboats_pct=75.0,
            sport_eboats_pct=25.0,
            superyachts_pct=0.0,
        ),
        layout_geojson=GeoJSONFeatureCollection(
            features=[
                GeoJSONLineStringFeature(
                    properties={"name": "Main Pier Enge A"},
                    geometry={
                        "type": "LineString",
                        "coordinates": [
                            [8.53590, 47.36180],
                            [8.53645, 47.36165],
                            [8.53690, 47.36140],
                            [8.53725, 47.36110],
                        ],
                    },
                ),
                GeoJSONLineStringFeature(
                    properties={"name": "Floating Pontoon B"},
                    geometry={
                        "type": "LineString",
                        "coordinates": [
                            [8.53645, 47.36165],
                            [8.53660, 47.36210],
                            [8.53710, 47.36225],
                        ],
                    },
                ),
            ]
        ),
    ),
    "port_de_cap_dail": MarinaProfile(
        marina_id="port_de_cap_dail",
        name="Port de Cap d'Ail (Monaco Border)",
        country_code=CountryCode.FR,
        coordinates=(7.4116, 43.7224),
        slip_count=260,
        electrified_target_slips=35,
        grid_capacity_kw=1000.0,  # Pilot baseline: Cap d'Ail = 1 MVA
        solar_capacity_kw=0.0,    # Confirmed: No solar currently, future-proofed
        shore_station_location=(7.4108, 43.7229),
        tariff=TariffSchedule(
            currency="EUR",
            peak_rate_per_kwh=0.1927,      # Confirmed: €0.1927/kWh incl. tax from 1 Feb 2026
            off_peak_rate_per_kwh=0.1580,  # Off-peak ENTSO-E / French commercial night schedule estimate
            peak_hours_start=8,
            peak_hours_end=21,
            fixed_monthly_charge=45.0,
            demand_charge_per_kw_month=8.50,
        ),
        default_boat_mix=BoatMixConfig(
            leisure_eboats_pct=55.0,
            sport_eboats_pct=45.0,  # High share of high-power sport tenders near Monaco!
            superyachts_pct=0.0,
        ),
        layout_geojson=GeoJSONFeatureCollection(
            features=[
                GeoJSONLineStringFeature(
                    properties={"name": "Quai Ouest"},
                    geometry={
                        "type": "LineString",
                        "coordinates": [
                            [7.41080, 43.72290],
                            [7.41140, 43.72190],
                            [7.41260, 43.72140],
                            [7.41390, 43.72180],
                        ],
                    },
                ),
                GeoJSONLineStringFeature(
                    properties={"name": "Jetée Centrale"},
                    geometry={
                        "type": "LineString",
                        "coordinates": [
                            [7.41140, 43.72190],
                            [7.41220, 43.72275],
                            [7.41310, 43.72310],
                        ],
                    },
                ),
            ]
        ),
    ),
}


# =====================================================================
# 4. GEOSPATIAL & DISCRETE-EVENT SIMULATION ENGINE (`sim core`)
# =====================================================================

def haversine_meters(coord1: Tuple[float, float], coord2: Tuple[float, float]) -> float:
    """Calculates great-circle distance in meters between two [lon, lat] WGS84 points."""
    lon1, lat1 = math.radians(coord1[0]), math.radians(coord1[1])
    lon2, lat2 = math.radians(coord2[0]), math.radians(coord2[1])
    dlon = lon2 - lon1
    dlat = lat2 - lat1
    a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * 6_371_000.0 * math.asin(math.sqrt(a))


def calculate_geojson_pier_length_meters(geojson: GeoJSONFeatureCollection) -> float:
    """Sums the Haversine segment lengths across all pier/pontoon LineStrings."""
    total_m = 0.0
    for feature in geojson.features:
        geom = feature.geometry
        if geom.get("type") == "LineString":
            coords = geom.get("coordinates", [])
            for i in range(len(coords) - 1):
                total_m += haversine_meters(tuple(coords[i]), tuple(coords[i + 1]))
    return round(total_m, 1)


def run_discrete_event_simulation(req: SimulationRequest, marina: MarinaProfile) -> SimulationResponse:
    """
    Hourly Discrete-Event / Time-Step Marina Simulation (`sim core`):
    Models boat returns (peaking 16:00-20:00), Kolbev USV sorties, Buoy A buffering,
    and Shore Base Station off-peak recharging vs. Unmanaged Direct Plug-in Counterfactual.
    """
    rng = random.Random(42)  # Deterministic seed so UI slider changes are smooth & reproducible
    boat_mix = req.boat_mix or marina.default_boat_mix
    solar_kw_installed = (
        req.solar_capacity_override_kw
        if req.solar_capacity_override_kw is not None
        else marina.solar_capacity_kw
    )

    total_hours = req.num_days * 24
    # Track fleet battery state (usable energy pool across robots)
    max_fleet_usable_kwh = req.robot_count * req.usable_sortie_kwh
    current_fleet_usable_kwh = max_fleet_usable_kwh

    # Recommended base station heuristic: 1 shore station per ~2 robots (or if peak demand requires faster turnaround)
    recommended_base_stations = max(1, math.ceil(req.robot_count / 2))
    max_shore_charge_power_kw = req.shore_base_station_count * req.shore_recharge_speed_kw

    total_sorties = 0
    unmet_requests = 0
    total_plug_kwh = 0.0
    total_grid_kwh = 0.0
    total_solar_kwh = 0.0
    peak_kolbev_grid_kw = 0.0
    peak_counterfactual_grid_kw = 0.0
    smart_cost_local = 0.0
    unmanaged_cost_local = 0.0

    representative_day_series: List[Dict[str, float | int | str]] = []

    # Hourly arrival weights (boats returning from afternoon outings between 15:00 and 20:00)
    hourly_arrival_weights = [
        0.01, 0.00, 0.00, 0.00, 0.00, 0.01,
        0.02, 0.03, 0.04, 0.05, 0.06, 0.07,
        0.08, 0.08, 0.09, 0.12, 0.14, 0.11,
        0.05, 0.02, 0.01, 0.01, 0.00, 0.00,
    ]

    for h in range(total_hours):
        hour_of_day = h % 24
        is_peak_tariff = marina.tariff.peak_hours_start <= hour_of_day < marina.tariff.peak_hours_end
        unit_rate = (
            marina.tariff.peak_rate_per_kwh if is_peak_tariff else marina.tariff.off_peak_rate_per_kwh
        )

        # 1. Solar generation curve (bell curve between 07:00 and 19:00)
        solar_gen_kw = 0.0
        if 7 <= hour_of_day <= 19 and solar_kw_installed > 0:
            solar_factor = math.sin(math.pi * (hour_of_day - 7) / 12.0)
            solar_gen_kw = round(solar_kw_installed * solar_factor * 0.82, 2)

        # 2. Boat arrivals & demand generation in this hour
        expected_arrivals = req.active_electric_boats_per_day * hourly_arrival_weights[hour_of_day]
        arriving_boats = int(round(expected_arrivals + rng.uniform(-0.35, 0.35)))
        arriving_boats = max(0, arriving_boats)

        hour_energy_requested_kwh = 0.0
        counterfactual_instant_power_kw = 0.0

        for _ in range(arriving_boats):
            roll = rng.uniform(0, 100)
            if roll < boat_mix.sport_eboats_pct:
                # Sport boat: 80-100 kWh pack, 135-270 kW fast-charge spike!
                kwh_needed = rng.uniform(42.0, 58.0)
                counterfactual_instant_power_kw += rng.uniform(135.0, 220.0)
            else:
                # Leisure boat: 40-100 kWh pack, 3.7-11 kW AC draw
                kwh_needed = rng.uniform(25.0, 48.0)
                counterfactual_instant_power_kw += rng.uniform(7.4, 11.0)
            hour_energy_requested_kwh += kwh_needed

        peak_counterfactual_grid_kw = max(peak_counterfactual_grid_kw, counterfactual_instant_power_kw)
        unmanaged_cost_local += (hour_energy_requested_kwh / req.charging_efficiency) * marina.tariff.peak_rate_per_kwh

        # 3. Kolbev Fleet Dispatch (USV -> Buoy A / Vessel)
        # Physical dispatch limit per hour across `robot_count` USVs (~1 sortie per USV every 1.25 hours)
        max_hourly_deliverable_kwh = req.robot_count * req.usable_sortie_kwh * 0.8
        deliverable_now_kwh = min(
            hour_energy_requested_kwh, current_fleet_usable_kwh, max_hourly_deliverable_kwh
        )

        if hour_energy_requested_kwh > deliverable_now_kwh + 5.0:
            unmet_requests += 1

        sorties_this_hour = math.ceil(deliverable_now_kwh / req.usable_sortie_kwh) if deliverable_now_kwh > 0 else 0
        total_sorties += sorties_this_hour
        current_fleet_usable_kwh -= deliverable_now_kwh
        total_plug_kwh += deliverable_now_kwh

        # 4. Smart Shore Base Station Recharging (Tariff & Grid Aware!)
        deficit_usable_kwh = max_fleet_usable_kwh - current_fleet_usable_kwh
        gross_recharge_needed_kwh = deficit_usable_kwh / req.charging_efficiency

        # If smart charging is ON and we are in expensive Peak Tariff hours, throttle shore charging unless fleet SoC < 35%
        soc_fraction = current_fleet_usable_kwh / max(max_fleet_usable_kwh, 1.0)
        if req.smart_tariff_charging_enabled and is_peak_tariff and soc_fraction > 0.35:
            allowed_shore_kw = min(max_shore_charge_power_kw * 0.35, marina.grid_capacity_kw)
        else:
            allowed_shore_kw = min(max_shore_charge_power_kw, marina.grid_capacity_kw)

        actual_recharge_kw = min(gross_recharge_needed_kwh, allowed_shore_kw)
        solar_used_kw = min(actual_recharge_kw, solar_gen_kw)
        grid_drawn_kw = max(0.0, actual_recharge_kw - solar_used_kw)

        current_fleet_usable_kwh += actual_recharge_kw * req.charging_efficiency
        total_solar_kwh += solar_used_kw
        total_grid_kwh += grid_drawn_kw
        peak_kolbev_grid_kw = max(peak_kolbev_grid_kw, grid_drawn_kw)
        smart_cost_local += grid_drawn_kw * unit_rate

        if h < 24:
            representative_day_series.append(
                {
                    "hour": f"{hour_of_day:02d}:00",
                    "tariff_period": "peak" if is_peak_tariff else "off_peak",
                    "tariff_rate_local": round(unit_rate, 4),
                    "counterfactual_unmanaged_kw": round(counterfactual_instant_power_kw, 1),
                    "kolbev_smart_grid_draw_kw": round(grid_drawn_kw, 1),
                    "solar_pv_used_kw": round(solar_used_kw, 1),
                    "fleet_usable_soc_pct": round((current_fleet_usable_kwh / max_fleet_usable_kwh) * 100, 1),
                }
            )

    # 5. CAPEX / OPEX Counterfactual Math
    pier_length_m = calculate_geojson_pier_length_meters(marina.layout_geojson)
    kolbev_capex_usd = (
        req.robot_count * USV_UNIT_COST_USD
        + req.shore_base_station_count * SHORE_BASE_COST_USD
        + req.buoy_adapter_count * BUOY_ADAPTER_COST_USD
    )
    kolbev_opex_monthly_usd = req.robot_count * MONTHLY_OPEX_SUBSCRIPTION_PER_ROBOT_USD

    # Counterfactual: Trenching armored cables along piers + pedestals + grid transformer upgrade if peak > grid_capacity_kw
    grid_excess_kw = max(0.0, peak_counterfactual_grid_kw - marina.grid_capacity_kw)
    counterfactual_capex_usd = (
        pier_length_m * FIXED_TRENCHING_COST_PER_METER_USD
        + marina.electrified_target_slips * FIXED_FAST_CHARGER_PEDESTAL_USD
        + grid_excess_kw * GRID_UPGRADE_COST_PER_KW_OVER_LIMIT_USD
    )

    # 6. CO2e Offset Calculations
    co2_factor = CO2_NET_AVOIDED_KG_PER_KWH.get(marina.country_code, 0.93)
    net_co2_avoided_kg = total_plug_kwh * co2_factor
    petrol_liters = total_plug_kwh * PETROL_LITERS_PER_KWH_PLUG

    # Annualize/Seasonalize based on Kolbev's 525-sortie (23.6 MWh/USV) design basis
    seasonal_co2_tons = req.robot_count * (23_600.0 * co2_factor / 1000.0 + SECOND_LIFE_SEASONAL_TONS_PER_USV)
    embodied_debit_tons = req.robot_count * EMBODIED_HARDWARE_DEBIT_TONS_PER_SYSTEM
    carbon_payback_months = round((embodied_debit_tons / max(seasonal_co2_tons, 1.0)) * 6.0, 1)

    total_events = max(1, total_sorties + unmet_requests)
    sla_pct = round(100.0 * (1.0 - unmet_requests / total_events), 1)

    return SimulationResponse(
        marina_id=marina.marina_id,
        marina_name=marina.name,
        country_code=marina.country_code,
        num_days_simulated=req.num_days,
        recommended_shore_stations=recommended_base_stations,
        total_sorties_completed=total_sorties,
        unmet_boat_requests=unmet_requests,
        service_sla_met_pct=sla_pct,
        total_energy_delivered_plug_kwh=round(total_plug_kwh, 1),
        total_grid_energy_drawn_kwh=round(total_grid_kwh, 1),
        total_solar_energy_used_kwh=round(total_solar_kwh, 1),
        peak_grid_draw_with_kolbev_kw=round(peak_kolbev_grid_kw, 1),
        counterfactual_unmanaged_peak_kw=round(peak_counterfactual_grid_kw, 1),
        marina_grid_limit_kw=marina.grid_capacity_kw,
        grid_limit_exceeded_without_kolbev=peak_counterfactual_grid_kw > marina.grid_capacity_kw,
        kolbev_turnkey_capex_usd=round(kolbev_capex_usd, 0),
        kolbev_monthly_opex_option_usd=round(kolbev_opex_monthly_usd, 0),
        counterfactual_wired_capex_usd=round(counterfactual_capex_usd, 0),
        capex_saved_usd=round(counterfactual_capex_usd - kolbev_capex_usd, 0),
        electricity_cost_smart_local=round(smart_cost_local, 2),
        electricity_cost_unmanaged_local=round(unmanaged_cost_local, 2),
        tariff_currency=marina.tariff.currency,
        net_co2e_avoided_kg=round(net_co2_avoided_kg, 1),
        petrol_displaced_liters=round(petrol_liters, 1),
        annualized_seasonal_co2e_tons=round(seasonal_co2_tons, 1),
        second_life_pack_headline_credit_tons=round(req.robot_count * SECOND_LIFE_CREDIT_TONS_PER_PACK, 1),
        carbon_payback_months=carbon_payback_months,
        hourly_timeseries_sample=representative_day_series,
    )


# =====================================================================
# 5. MODULAR REST API ENDPOINTS FOR THE FRONTEND DASHBOARD
# =====================================================================

@app.get("/api/v1/marinas", response_model=List[MarinaProfile], tags=["1. Marina Registry & Maps"])
def list_marinas() -> List[MarinaProfile]:
    """
    Returns all configured marinas (Marina Enge Zurich, Port de Cap d'Ail, etc.)
    with pre-computed Haversine pier cable lengths for map pins and dropdown selectors.
    """
    results: List[MarinaProfile] = []
    for m in PILOT_MARINAS.values():
        m_copy = m.model_copy(deep=True)
        m_copy.computed_pier_cable_length_m = calculate_geojson_pier_length_meters(m_copy.layout_geojson)
        results.append(m_copy)
    return results


@app.post("/api/v1/marinas/onboard", response_model=MarinaProfile, tags=["1. Marina Registry & Maps"])
def onboard_new_marina(marina: MarinaProfile) -> MarinaProfile:
    """
    Allows Kolbev to onboard future marinas (IT, SE, NL, DE) by posting a validated MarinaProfile JSON.
    """
    marina.computed_pier_cable_length_m = calculate_geojson_pier_length_meters(marina.layout_geojson)
    PILOT_MARINAS[marina.marina_id] = marina
    return marina


@app.post("/api/v1/simulate", response_model=SimulationResponse, tags=["2. Real-Time Simulator & Counterfactuals"])
def simulate_marina(req: SimulationRequest) -> SimulationResponse:
    """
    Interactive 'What-If' Simulation endpoint triggered whenever the user moves a dashboard slider
    (Robot count, Boat mix, Shore station power 22kW vs 50kW, Solar PV override, etc.).
    """
    marina = PILOT_MARINAS.get(req.marina_id)
    if not marina:
        raise HTTPException(
            status_code=404,
            detail=f"Marina '{req.marina_id}' not found. Available IDs: {list(PILOT_MARINAS.keys())}",
        )
    return run_discrete_event_simulation(req, marina)


@app.get(
    "/api/v1/marinas/{marina_id}/pareto-recommendations",
    response_model=List[ParetoSolutionPoint],
    tags=["3. Fleet Optimizer (Vertex Vizier / Pareto Frontier)"],
)
def get_pareto_fleet_recommendations(
    marina_id: str,
    active_boats_per_day: int = Query(18, ge=1, le=200),
) -> List[ParetoSolutionPoint]:
    """
    Returns the Pareto-optimal fleet sizing options (Lean Pilot vs. Balanced vs. High-SLA Peak Shield)
    for the frontend comparison cards & scatter plot. In production, reads pre-computed Vertex AI Vizier
    studies from BigQuery or evaluates candidate grid configurations on the fly.
    """
    marina = PILOT_MARINAS.get(marina_id)
    if not marina:
        raise HTTPException(status_code=404, detail=f"Marina '{marina_id}' not found.")

    tiers = [
        ("Lean Pilot (Min CAPEX)", 1, 1, 22.0, 2),
        ("Balanced Fleet (Recommended)", 2, 1, 22.0, 4),
        ("High-Demand Fast Turnaround", 3, 2, 50.0, 6),
        ("Full Marina Electrification", 4, 2, 50.0, 8),
    ]
    frontier: List[ParetoSolutionPoint] = []
    for label, robots, bases, kw, buoys in tiers:
        sim = run_discrete_event_simulation(
            SimulationRequest(
                marina_id=marina_id,
                num_days=7,
                active_electric_boats_per_day=active_boats_per_day,
                robot_count=robots,
                shore_base_station_count=bases,
                shore_recharge_speed_kw=kw,
                buoy_adapter_count=buoys,
            ),
            marina,
        )
        frontier.append(
            ParetoSolutionPoint(
                solution_label=label,
                robot_count=robots,
                shore_base_stations=bases,
                shore_charger_kw=kw,
                buoy_count=buoys,
                kolbev_capex_usd=sim.kolbev_turnkey_capex_usd,
                monthly_opex_usd=sim.kolbev_monthly_opex_option_usd,
                peak_grid_kw=sim.peak_grid_draw_with_kolbev_kw,
                sla_served_pct=sim.service_sla_met_pct,
                seasonal_co2_saved_tons=sim.annualized_seasonal_co2e_tons,
            )
        )
    return frontier


# Optional: serve the interactive frontend prototypes directly from FastAPI when installed
if _HAS_FASTAPI:
    from pathlib import Path as _Path
    from fastapi.staticfiles import StaticFiles

    _frontend_dir = _Path(__file__).resolve().parent.parent / "frontend"
    if _frontend_dir.is_dir():
        app.mount("/", StaticFiles(directory=str(_frontend_dir), html=True), name="frontend")


if __name__ == "__main__":
    print("=== Configured Pilot Marinas ===")
    for m in list_marinas():
        print(
            f"- {m.name} ({m.country_code.value}): "
            f"Grid={m.grid_capacity_kw} kW | Computed GeoJSON Pier Cable={m.computed_pier_cable_length_m} m | "
            f"Peak Tariff={m.tariff.peak_rate_per_kwh} {m.tariff.currency}/kWh"
        )

    for site_id in ("zurich_enge", "port_de_cap_dail"):
        sim = simulate_marina(SimulationRequest(marina_id=site_id, robot_count=2, active_electric_boats_per_day=18))
        print(f"\n=== 7-Day Simulation Summary: {sim.marina_name} ===")
        summary = sim.model_dump()
        summary.pop("hourly_timeseries_sample")
        print(json.dumps(summary, indent=2))

