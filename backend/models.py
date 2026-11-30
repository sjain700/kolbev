"""Pydantic v2 data models and confirmed hardware defaults for the Kolbev / Molbev API."""

from __future__ import annotations

import copy
from enum import Enum
from typing import Any, Dict, List, Literal, Optional, Tuple

try:
    from pydantic import BaseModel, Field, model_validator

    HAS_PYDANTIC = True
except ImportError:
    HAS_PYDANTIC = False

    def Field(default: Any = ..., default_factory: Any = None, **_kwargs: Any) -> Any:
        if default_factory is not None:
            return ("__factory__", default_factory)
        return default

    def model_validator(*_args: Any, **_kwargs: Any):
        def _decorator(fn):
            fn._is_model_validator = True
            return fn

        return _decorator

    class BaseModel:  # type: ignore[no-redef]
        """Lightweight stdlib fallback mirroring Pydantic v2 BaseModel APIs."""

        def __init__(self, **kwargs: Any):
            for cls in reversed(type(self).__mro__):
                for attr_name in getattr(cls, "__annotations__", {}):
                    if attr_name in kwargs:
                        setattr(self, attr_name, kwargs[attr_name])
                    elif hasattr(cls, attr_name):
                        val = getattr(cls, attr_name)
                        if isinstance(val, tuple) and len(val) == 2 and val[0] == "__factory__":
                            setattr(self, attr_name, val[1]())
                        else:
                            setattr(self, attr_name, copy.deepcopy(val))
            for attr_name in dir(self):
                fn = getattr(type(self), attr_name, None)
                if callable(fn) and getattr(fn, "_is_model_validator", False):
                    fn(self)

        def model_copy(self, deep: bool = False):
            return copy.deepcopy(self) if deep else copy.copy(self)

        def model_dump(self) -> Dict[str, Any]:
            def _conv(obj: Any) -> Any:
                if isinstance(obj, BaseModel):
                    return obj.model_dump()
                if isinstance(obj, Enum):
                    return obj.value
                if isinstance(obj, list):
                    return [_conv(x) for x in obj]
                if isinstance(obj, tuple):
                    return [_conv(x) for x in obj]
                if isinstance(obj, dict):
                    return {k: _conv(v) for k, v in obj.items()}
                return obj

            return {k: _conv(v) for k, v in self.__dict__.items() if not k.startswith("_")}


# =====================================================================
# CONFIRMED HARDWARE, COST, SAFETY & CO2 DEFAULTS (2026-11-04 ALIGNMENT)
# =====================================================================

USV_UNIT_CAPEX_USD = 74_000.0
WHEELED_ROBOT_CAPEX_USD = 37_000.0  # ~Half the floating USV price
BASE_STATION_CAPEX_USD = 2_000.0  # Grid-connected shore dock / Buoy B
BUOY_ADAPTER_CAPEX_USD = 2_000.0  # Boat charging point / Buoy A
MONTHLY_OPEX_PER_BUNDLE_USD = 6_000.0  # 1 Base + 1 USV + 2 Buoys (~1.5 yr breakeven)

DEFAULT_SHORE_TO_ROBOT_KW = 22.0
DEFAULT_ROBOT_TO_BOAT_KW = 22.0
DEFAULT_ROBOT_BATTERY_NOMINAL_KWH = 100.0
DEFAULT_ROBOT_USABLE_SORTIE_KWH = 45.0
DEFAULT_END_TO_END_EFFICIENCY = 0.74  # ~1.35 kWh grid draw per 1 kWh at plug
DEFAULT_WIRELESS_TRANSFER_EFFICIENCY = 0.93
DEFAULT_WHEELED_MAX_SPEED_KMH = 20.0
DEFAULT_USV_SPEED_KNOTS = 4.0
DEFAULT_MAX_WIND_SPEED_KMH = 30.0
DEFAULT_MAX_WAVE_HEIGHT_M = 5.0

# Regional average wired counterfactual placeholders (overridable via custom quote)
FIXED_TRENCHING_COST_PER_METER_USD = 1_450.0
FIXED_FAST_CHARGER_PEDESTAL_USD = 28_000.0
GRID_UPGRADE_COST_PER_KW_OVER_LIMIT_USD = 950.0
AVG_PERMIT_TRENCHING_MONTHS_SAVED = 18

# CO2e Offset Factors (kg CO2e net avoided per kWh delivered at boat plug)
CO2_NET_AVOIDED_KG_PER_KWH: Dict[str, float] = {
    "CH": 0.93,
    "FR": 1.03,
    "DE": 0.59,
    "IT": 0.78,
    "SE": 1.01,
    "NL": 0.72,
}
PETROL_LITERS_PER_KWH_PLUG = 0.40
SECOND_LIFE_HEADLINE_CREDIT_TONS_PER_PACK = 7.5
SECOND_LIFE_CONSERVATIVE_TONS_PER_SEASON = 0.75
EMBODIED_HARDWARE_DEBIT_TONS_PER_SYSTEM = 10.0

PRIORITY_DEFAULT_GUARDRAILS: Dict[str, Dict[str, float]] = {
    "maximize_revenue": {
        "min_boats_charged_sla_pct": 85.0,
        "max_grid_utilization_pct": 85.0,
    },
    "maximize_green_energy": {
        "min_boats_charged_sla_pct": 90.0,
        "max_grid_utilization_pct": 85.0,
    },
    "maximize_boat_recharging": {
        "min_boats_charged_sla_pct": 98.0,
        "max_grid_utilization_pct": 90.0,
    },
}


# =====================================================================
# ENUMS
# =====================================================================

class CountryCode(str, Enum):
    CH = "CH"
    FR = "FR"
    IT = "IT"
    SE = "SE"
    NL = "NL"
    DE = "DE"


class DeploymentMode(str, Enum):
    PURE_USV = "pure_usv"
    PURE_WHEELED = "pure_wheeled"
    HYBRID = "hybrid"


class OptimizationPriority(str, Enum):
    MAXIMIZE_REVENUE = "maximize_revenue"
    MAXIMIZE_GREEN_ENERGY = "maximize_green_energy"
    MAXIMIZE_BOAT_RECHARGING = "maximize_boat_recharging"


class BoatClassName(str, Enum):
    LEISURE = "leisure"
    SPORT = "sport"
    SUPERYACHT_AUX = "superyacht_aux"


# =====================================================================
# MARINA PROFILE MODELS
# =====================================================================

class TariffSchedule(BaseModel):
    currency: str = Field(..., examples=["CHF", "EUR"])
    peak_rate_per_kwh: float = Field(..., gt=0)
    off_peak_rate_per_kwh: float = Field(..., gt=0)
    peak_hours_start: int = Field(7, ge=0, le=23)
    peak_hours_end: int = Field(20, ge=1, le=24)
    fixed_monthly_charge: float = Field(0.0, ge=0)
    demand_charge_per_kw_month: float = Field(0.0, ge=0)
    retail_price_per_kwh: float = Field(0.55, gt=0)


class BoatClassSpec(BaseModel):
    boat_class: BoatClassName
    battery_kwh: float = Field(..., gt=0)
    max_charge_kw: float = Field(..., gt=0)
    arrival_share_pct: float = Field(..., ge=0.0, le=100.0)


class GeoJSONLineStringFeature(BaseModel):
    type: Literal["Feature"] = "Feature"
    properties: Dict[str, Any] = Field(default_factory=dict)
    geometry: Dict[str, Any] = Field(...)

    @model_validator(mode="after")
    def _validate_linestring(self):
        if self.geometry.get("type") != "LineString":
            raise ValueError("GeoJSON feature geometry.type must be 'LineString'.")
        coords = self.geometry.get("coordinates", [])
        if not isinstance(coords, list) or len(coords) < 2:
            raise ValueError("GeoJSON LineString must contain at least 2 [lon, lat] points.")
        return self


class GeoJSONFeatureCollection(BaseModel):
    type: Literal["FeatureCollection"] = "FeatureCollection"
    features: List[GeoJSONLineStringFeature] = Field(default_factory=list)


class MarinaProfile(BaseModel):
    marina_id: str = Field(..., min_length=2)
    name: str
    country_code: CountryCode
    coordinates: Tuple[float, float] = Field(..., description="[lon, lat] WGS84")
    slip_count: int = Field(..., gt=0)
    electrified_target_slips: int = Field(..., gt=0)
    grid_capacity_kw: float = Field(..., gt=0)
    solar_capacity_kw: float = Field(0.0, ge=0)
    shore_station_location: Tuple[float, float]
    deployment_mode_default: DeploymentMode = DeploymentMode.PURE_USV
    tariff: TariffSchedule
    default_boat_classes: List[BoatClassSpec]
    layout_geojson: GeoJSONFeatureCollection
    computed_pier_cable_length_m: Optional[float] = None

    @model_validator(mode="after")
    def _validate_boat_shares(self):
        total = sum(b.arrival_share_pct for b in self.default_boat_classes)
        if abs(total - 100.0) > 0.5:
            raise ValueError(f"default_boat_classes arrival_share_pct must sum to 100%, got {total:.1f}%.")
        return self


class MarinaSummary(BaseModel):
    marina_id: str
    name: str
    country_code: CountryCode
    coordinates: Tuple[float, float]
    slip_count: int
    grid_capacity_kw: float
    solar_capacity_kw: float
    computed_pier_cable_length_m: float
    deployment_mode_default: DeploymentMode
    tariff_currency: str
    peak_rate_per_kwh: float
    off_peak_rate_per_kwh: float


class MarinaListResponse(BaseModel):
    marinas: List[MarinaSummary]


# =====================================================================
# WEATHER & DEMAND FORECAST MODELS
# =====================================================================

class WeatherSafetyThresholds(BaseModel):
    max_wind_speed_kmh: float = Field(DEFAULT_MAX_WIND_SPEED_KMH, gt=0)
    max_wave_height_m: float = Field(DEFAULT_MAX_WAVE_HEIGHT_M, gt=0)


class HourlyWeatherPoint(BaseModel):
    timestamp: str
    temperature_c: float
    wind_speed_kmh: float
    precipitation_mm: float
    wave_height_m: float
    shortwave_radiation_wm2: float
    estimated_solar_kw: float
    usv_operation_allowed: bool


class WeatherResponse(BaseModel):
    marina_id: str
    provider: str
    forecast_days: int
    safety_thresholds: WeatherSafetyThresholds
    hourly: List[HourlyWeatherPoint]


class HourlyDemandPoint(BaseModel):
    timestamp: str
    expected_boats_arriving: int
    leisure_energy_kwh: float
    sport_energy_kwh: float
    superyacht_aux_kwh: float
    unmanaged_peak_kw: float


class ForecastResponse(BaseModel):
    marina_id: str
    model_source: str
    scenario: str
    hourly_demand: List[HourlyDemandPoint]


# =====================================================================
# SIMULATION & OPTIMIZER MODELS
# =====================================================================

class BoatClassSplitOverride(BaseModel):
    leisure_pct: float = Field(75.0, ge=0.0, le=100.0)
    sport_pct: float = Field(25.0, ge=0.0, le=100.0)
    superyacht_aux_pct: float = Field(0.0, ge=0.0, le=100.0)

    @model_validator(mode="after")
    def _validate_sum(self):
        total = self.leisure_pct + self.sport_pct + self.superyacht_aux_pct
        if abs(total - 100.0) > 0.5:
            raise ValueError(f"Boat class percentages must sum to 100%, got {total:.1f}%.")
        return self


class FleetOverride(BaseModel):
    auto_size: bool = True
    usv_count: Optional[int] = Field(None, ge=0, le=30)
    wheeled_robot_count: Optional[int] = Field(None, ge=0, le=30)
    base_station_count: Optional[int] = Field(None, ge=1, le=20)
    buoy_count: Optional[int] = Field(None, ge=0, le=80)


class HardwareParams(BaseModel):
    robot_battery_nominal_kwh: float = Field(DEFAULT_ROBOT_BATTERY_NOMINAL_KWH, ge=30.0, le=120.0)
    robot_usable_sortie_kwh: float = Field(DEFAULT_ROBOT_USABLE_SORTIE_KWH, ge=15.0, le=90.0)
    shore_to_robot_kw: float = Field(DEFAULT_SHORE_TO_ROBOT_KW, ge=7.0, le=100.0)
    robot_to_boat_kw: float = Field(DEFAULT_ROBOT_TO_BOAT_KW, ge=7.0, le=150.0)
    end_to_end_efficiency: float = Field(DEFAULT_END_TO_END_EFFICIENCY, ge=0.50, le=0.95)
    wireless_transfer_efficiency: float = Field(DEFAULT_WIRELESS_TRANSFER_EFFICIENCY, ge=0.80, le=0.98)
    wheeled_max_speed_kmh: float = Field(DEFAULT_WHEELED_MAX_SPEED_KMH, ge=5.0, le=25.0)
    usv_speed_knots: float = Field(DEFAULT_USV_SPEED_KNOTS, ge=1.0, le=10.0)
    max_wind_speed_kmh: float = Field(DEFAULT_MAX_WIND_SPEED_KMH, ge=10.0, le=80.0)
    max_wave_height_m: float = Field(DEFAULT_MAX_WAVE_HEIGHT_M, ge=0.5, le=10.0)


class SiteOverrides(BaseModel):
    grid_capacity_kw: Optional[float] = Field(None, gt=0)
    solar_capacity_kw: Optional[float] = Field(None, ge=0)
    pier_length_m: Optional[float] = Field(None, gt=0)
    retail_price_per_kwh: Optional[float] = Field(None, gt=0)
    custom_wired_quote_override_usd: Optional[float] = Field(None, gt=0)


class SimulationGuardrails(BaseModel):
    min_boats_charged_sla_pct: Optional[float] = Field(None, ge=50.0, le=100.0)
    max_grid_utilization_pct: Optional[float] = Field(None, ge=40.0, le=100.0)
    max_wait_minutes_sport: int = Field(120, ge=15, le=720)


class SimulationRequest(BaseModel):
    marina_id: str = "zurich_enge"
    num_days: int = Field(7, ge=1, le=30)
    scenario: str = Field("normal", description="normal | sunny_weekend | rainy_weekday | peak_summer")
    optimization_priority: OptimizationPriority = OptimizationPriority.MAXIMIZE_GREEN_ENERGY
    deployment_mode: DeploymentMode = DeploymentMode.PURE_USV
    active_electric_boats_per_day: int = Field(18, ge=1, le=200)
    boat_class_split_override: Optional[BoatClassSplitOverride] = None
    fleet_override: FleetOverride = Field(default_factory=FleetOverride)
    hardware_params: HardwareParams = Field(default_factory=HardwareParams)
    site_overrides: SiteOverrides = Field(default_factory=SiteOverrides)
    guardrails: SimulationGuardrails = Field(default_factory=SimulationGuardrails)


class RecommendedFleet(BaseModel):
    deployment_mode: DeploymentMode
    usv_count: int
    wheeled_robot_count: int
    base_station_count: int
    buoy_count: int


class SimulationKPIs(BaseModel):
    total_sorties_completed: int
    unmet_boat_requests: int
    boats_charged_sla_pct: float
    green_score_pct: float
    peak_kolbev_grid_kw: float
    counterfactual_unmanaged_peak_kw: float
    grid_limit_exceeded_without_kolbev: bool
    tariff_currency: str
    electricity_cost_smart: float
    electricity_cost_unmanaged: float
    weekly_net_margin: float


class CapexCounterfactual(BaseModel):
    kolbev_turnkey_capex_usd: float
    kolbev_monthly_opex_usd: float
    wired_trenching_usd: float
    wired_pedestals_usd: float
    wired_grid_upgrade_usd: float
    wired_total_capex_usd: float
    capex_saved_usd: float
    estimated_permit_months_saved: int


class Co2Ledger(BaseModel):
    net_co2e_avoided_kg: float
    petrol_displaced_liters: float
    seasonal_co2e_tons: float
    second_life_headline_credit_tons: float
    carbon_payback_months: float


class SankeyEnergyFlow(BaseModel):
    solar_kwh: float
    off_peak_grid_kwh: float
    peak_grid_kwh: float
    total_fleet_inflow_kwh: float
    leisure_boats_kwh: float
    sport_boats_kwh: float
    superyacht_aux_kwh: float
    conversion_and_travel_loss_kwh: float


class TriStateHourlyPoint(BaseModel):
    hour: str
    tri_state: Literal["green_charge", "amber_standby", "blue_peak_shield"]
    tariff_period: Literal["peak", "off_peak"]
    tariff_rate: float
    kolbev_grid_draw_kw: float
    solar_used_kw: float
    counterfactual_unmanaged_kw: float
    fleet_usable_soc_pct: float


class SimulationResponse(BaseModel):
    run_id: str
    marina_id: str
    optimization_priority: OptimizationPriority
    recommended_fleet: RecommendedFleet
    kpis: SimulationKPIs
    capex_counterfactual: CapexCounterfactual
    co2_ledger: Co2Ledger
    sankey_energy_flow: SankeyEnergyFlow
    tri_state_timeline: List[TriStateHourlyPoint]


class ParetoFleetSummary(BaseModel):
    usv_count: int
    wheeled_robot_count: int
    base_station_count: int
    buoy_count: int
    sla_pct: float
    green_score_pct: float
    weekly_net_margin: float
    kolbev_capex_usd: float
    kolbev_monthly_opex_usd: float
    peak_grid_kw: float
    meets_guardrails: bool


class ParetoResponse(BaseModel):
    marina_id: str
    boats_per_day: int
    deployment_mode: DeploymentMode
    recommended_by_priority: Dict[str, ParetoFleetSummary]
    pareto_frontier: List[ParetoFleetSummary]


class FieldError(BaseModel):
    field: str
    reason: str


class ErrorResponse(BaseModel):
    error_code: str
    message: str
    field_errors: List[FieldError] = Field(default_factory=list)
