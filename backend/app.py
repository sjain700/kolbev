"""
MarineKolbevCharge (Molbev) — FastAPI + Pydantic v2 Backend API
================================================================
Run with  : uvicorn backend.app:app --reload --port 8000
Swagger UI: http://localhost:8000/docs

Implements the frozen 8-endpoint /api/v1 REST API contract:
  1. GET  /api/v1/marinas
  2. GET  /api/v1/marinas/{marina_id}
  3. POST /api/v1/marinas
  4. GET  /api/v1/marinas/{marina_id}/weather
  5. GET  /api/v1/marinas/{marina_id}/forecast
  6. POST /api/v1/simulations
  7. GET  /api/v1/simulations/{run_id}
  8. GET  /api/v1/marinas/{marina_id}/pareto
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any, Dict, List, Optional

from backend.models import (
    BoatClassName,
    BoatClassSpec,
    CountryCode,
    DeploymentMode,
    ErrorResponse,
    FieldError,
    ForecastResponse,
    GeoJSONFeatureCollection,
    GeoJSONLineStringFeature,
    MarinaListResponse,
    MarinaProfile,
    MarinaSummary,
    OptimizationPriority,
    ParetoResponse,
    SimulationRequest,
    SimulationResponse,
    TariffSchedule,
    WeatherResponse,
)
from backend.simulator import (
    calculate_geojson_pier_length_meters,
    compute_pareto_recommendations,
    haversine_meters,
    run_simulation,
)
from backend.weather import (
    UpstreamWeatherError,
    generate_demand_forecast,
    get_marina_weather,
)

try:
    from fastapi import FastAPI, HTTPException, Query, Request
    from fastapi.exceptions import RequestValidationError
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import JSONResponse
    from fastapi.staticfiles import StaticFiles

    _HAS_FASTAPI = True
except ImportError:
    _HAS_FASTAPI = False

    class HTTPException(Exception):  # type: ignore[no-redef]
        def __init__(self, status_code: int, detail: Any):
            self.status_code = status_code
            self.detail = detail
            super().__init__(f"{status_code}: {detail}")

    def Query(default: Any = None, **_kwargs: Any) -> Any:  # type: ignore[no-redef]
        return default

    class _FallbackApp:
        def get(self, *_a: Any, **_kw: Any):
            return lambda fn: fn

        def post(self, *_a: Any, **_kw: Any):
            return lambda fn: fn

        def exception_handler(self, *_a: Any, **_kw: Any):
            return lambda fn: fn

    app: Any = _FallbackApp()

if _HAS_FASTAPI:
    app = FastAPI(
        title="MarineKolbevCharge Intelligence API",
        description=(
            "REST API & Discrete-Event Simulation Engine for Autonomous "
            "Marina Electrification (Marina Enge & Port de Cap d'Ail Pilot)."
        ),
        version="2.0.0",
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.exception_handler(RequestValidationError)
    async def _validation_exception_handler(_request: Request, exc: RequestValidationError):
        field_errors = [
            FieldError(
                field=".".join(str(part) for part in err.get("loc", []) if part != "body"),
                reason=str(err.get("msg", "Invalid value")),
            )
            for err in exc.errors()
        ]
        payload = ErrorResponse(
            error_code="VALIDATION_ERROR",
            message="Request payload failed schema validation.",
            field_errors=field_errors,
        )
        return JSONResponse(status_code=422, content=payload.model_dump())

    @app.exception_handler(HTTPException)
    async def _http_exception_handler(_request: Request, exc: HTTPException):
        if isinstance(exc.detail, dict) and "error_code" in exc.detail:
            return JSONResponse(status_code=exc.status_code, content=exc.detail)
        code_map = {
            400: "INVALID_CONFIGURATION",
            404: "RESOURCE_NOT_FOUND",
            503: "UPSTREAM_WEATHER_UNAVAILABLE",
        }
        payload = ErrorResponse(
            error_code=code_map.get(exc.status_code, "API_ERROR"),
            message=str(exc.detail),
            field_errors=[],
        )
        return JSONResponse(status_code=exc.status_code, content=payload.model_dump())


# =====================================================================
# PRE-CONFIGURED PILOT MARINAS & IN-MEMORY SIMULATION CACHE
# =====================================================================

PILOT_MARINAS: Dict[str, MarinaProfile] = {
    "zurich_enge": MarinaProfile(
        marina_id="zurich_enge",
        name="Marina Enge (Zurich)",
        country_code=CountryCode.CH,
        coordinates=(8.5362, 47.3614),
        slip_count=95,
        electrified_target_slips=20,
        grid_capacity_kw=250.0,
        solar_capacity_kw=0.0,
        shore_station_location=(8.5359, 47.3618),
        deployment_mode_default=DeploymentMode.PURE_USV,
        tariff=TariffSchedule(
            currency="USD",  # Standardized to USD (source ewz.natur 2026 tariff: 0.2625 / 0.1590 CHF/kWh)
            peak_rate_per_kwh=0.30,
            off_peak_rate_per_kwh=0.18,
            peak_hours_start=7,
            peak_hours_end=20,
            fixed_monthly_charge=12.30,
            demand_charge_per_kw_month=16.30,
            retail_price_per_kwh=0.55,
        ),
        default_boat_classes=[
            BoatClassSpec(
                boat_class=BoatClassName.LEISURE,
                battery_kwh=45.0,
                max_charge_kw=11.0,
                arrival_share_pct=75.0,
            ),
            BoatClassSpec(
                boat_class=BoatClassName.SPORT,
                battery_kwh=90.0,
                max_charge_kw=150.0,
                arrival_share_pct=25.0,
            ),
            BoatClassSpec(
                boat_class=BoatClassName.SUPERYACHT_AUX,
                battery_kwh=100.0,
                max_charge_kw=50.0,
                arrival_share_pct=0.0,
            ),
        ],
        layout_geojson=GeoJSONFeatureCollection(
            features=[
                GeoJSONLineStringFeature(
                    properties={
                        "name": "Main Pier Enge A",
                        "surface_type": "fixed_pier",
                        "width_m": 3.0,
                        "max_load_kg": 3500.0,
                        "single_lane": False,
                    },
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
                    properties={
                        "name": "Floating Pontoon B",
                        "surface_type": "floating_pontoon",
                        "width_m": 2.1,
                        "max_load_kg": 1800.0,
                        "single_lane": True,
                    },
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
        grid_capacity_kw=1000.0,
        solar_capacity_kw=0.0,
        shore_station_location=(7.4108, 43.7229),
        deployment_mode_default=DeploymentMode.HYBRID,
        tariff=TariffSchedule(
            currency="USD",  # Standardized to USD (source FR 2026 tariff: 0.1927 EUR/kWh incl. tax)
            peak_rate_per_kwh=0.21,
            off_peak_rate_per_kwh=0.17,
            peak_hours_start=8,
            peak_hours_end=21,
            fixed_monthly_charge=48.60,
            demand_charge_per_kw_month=9.20,
            retail_price_per_kwh=0.55,
        ),
        default_boat_classes=[
            BoatClassSpec(
                boat_class=BoatClassName.LEISURE,
                battery_kwh=50.0,
                max_charge_kw=11.0,
                arrival_share_pct=55.0,
            ),
            BoatClassSpec(
                boat_class=BoatClassName.SPORT,
                battery_kwh=95.0,
                max_charge_kw=180.0,
                arrival_share_pct=45.0,
            ),
            BoatClassSpec(
                boat_class=BoatClassName.SUPERYACHT_AUX,
                battery_kwh=100.0,
                max_charge_kw=50.0,
                arrival_share_pct=0.0,
            ),
        ],
        layout_geojson=GeoJSONFeatureCollection(
            features=[
                GeoJSONLineStringFeature(
                    properties={
                        "name": "Quai Ouest",
                        "surface_type": "fixed_pier",
                        "width_m": 4.2,
                        "max_load_kg": 5000.0,
                        "single_lane": False,
                    },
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
                    properties={
                        "name": "Jetee Centrale",
                        "surface_type": "fixed_pier",
                        "width_m": 3.4,
                        "max_load_kg": 4000.0,
                        "single_lane": False,
                    },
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

SIMULATION_RUNS: Dict[str, SimulationResponse] = {}


def _require_marina(marina_id: str) -> MarinaProfile:
    marina = PILOT_MARINAS.get(marina_id)
    if marina is None:
        raise HTTPException(
            status_code=404,
            detail={
                "error_code": "RESOURCE_NOT_FOUND",
                "message": f"Marina '{marina_id}' not found. Available IDs: {sorted(PILOT_MARINAS.keys())}",
                "field_errors": [],
            },
        )
    return marina


# =====================================================================
# 1. MARINA ENDPOINTS
# =====================================================================

@app.get("/api/v1/marinas", response_model=MarinaListResponse, tags=["1. Marinas"])
def list_marinas(
    country_code: Annotated[
        Optional[CountryCode],
        Query(description="Optional ISO country filter (CH, FR, IT, SE, NL, DE)"),
    ] = None,
) -> MarinaListResponse:
    """Lists all configured pilot and custom marinas with computed Haversine pier lengths."""
    summaries: List[MarinaSummary] = []
    for m in PILOT_MARINAS.values():
        if country_code is not None and m.country_code != country_code:
            continue
        pier_m = calculate_geojson_pier_length_meters(m.layout_geojson)
        summaries.append(
            MarinaSummary(
                marina_id=m.marina_id,
                name=m.name,
                country_code=m.country_code,
                coordinates=m.coordinates,
                slip_count=m.slip_count,
                grid_capacity_kw=m.grid_capacity_kw,
                solar_capacity_kw=m.solar_capacity_kw,
                computed_pier_cable_length_m=pier_m,
                deployment_mode_default=m.deployment_mode_default,
                tariff_currency=m.tariff.currency,
                peak_rate_per_kwh=m.tariff.peak_rate_per_kwh,
                off_peak_rate_per_kwh=m.tariff.off_peak_rate_per_kwh,
            )
        )
    return MarinaListResponse(marinas=summaries)


@app.get("/api/v1/marinas/{marina_id}", response_model=MarinaProfile, tags=["1. Marinas"])
def get_marina_profile(marina_id: str) -> MarinaProfile:
    """Returns the complete MarinaProfile including GeoJSON piers, tariffs, and boat classes."""
    marina = _require_marina(marina_id).model_copy(deep=True)
    marina.computed_pier_cable_length_m = calculate_geojson_pier_length_meters(marina.layout_geojson)
    return marina


@app.post("/api/v1/marinas", response_model=MarinaProfile, tags=["1. Marinas"])
def onboard_marina(marina: MarinaProfile) -> MarinaProfile:
    """Validates GeoJSON, computes Haversine pier length, and persists a new or updated marina."""
    saved = marina.model_copy(deep=True)
    saved.computed_pier_cable_length_m = calculate_geojson_pier_length_meters(saved.layout_geojson)
    PILOT_MARINAS[saved.marina_id] = saved
    return saved


# =====================================================================
# 2. WEATHER & DEMAND FORECAST ENDPOINTS
# =====================================================================

@app.get("/api/v1/marinas/{marina_id}/weather", response_model=WeatherResponse, tags=["2. Weather & Forecast"])
def fetch_marina_weather(
    marina_id: str,
    forecast_days: Annotated[int, Query(ge=1, le=16)] = 7,
    solar_kw_override: Annotated[Optional[float], Query(ge=0.0)] = None,
    max_wind_speed_kmh: Annotated[float, Query(gt=0.0)] = 30.0,
    max_wave_height_m: Annotated[float, Query(gt=0.0)] = 5.0,
    live: Annotated[
        bool,
        Query(description="Fetch live Open-Meteo data when reachable; falls back gracefully"),
    ] = True,
) -> WeatherResponse:
    """Returns cached Open-Meteo weather, estimated solar PV kW, and USV safety pause flags."""
    marina = _require_marina(marina_id)
    try:
        return get_marina_weather(
            marina=marina,
            forecast_days=forecast_days,
            solar_kw_override=solar_kw_override,
            max_wind_speed_kmh=max_wind_speed_kmh,
            max_wave_height_m=max_wave_height_m,
            allow_live_fetch=live,
            allow_fallback=True,
        )
    except UpstreamWeatherError as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "error_code": "UPSTREAM_WEATHER_UNAVAILABLE",
                "message": str(exc),
                "field_errors": [],
            },
        ) from exc


@app.get("/api/v1/marinas/{marina_id}/forecast", response_model=ForecastResponse, tags=["2. Weather & Forecast"])
def fetch_marina_forecast(
    marina_id: str,
    forecast_days: Annotated[int, Query(ge=1, le=16)] = 7,
    boats_per_day: Annotated[int, Query(ge=1, le=200)] = 18,
    scenario: Annotated[
        str,
        Query(description="normal | sunny_weekend | rainy_weekday | peak_summer"),
    ] = "normal",
    live_weather: Annotated[bool, Query()] = False,
) -> ForecastResponse:
    """Returns hourly predicted boat arrivals and energy demand (Synthetic AIS Replay v1)."""
    marina = _require_marina(marina_id)
    weather = get_marina_weather(
        marina=marina,
        forecast_days=forecast_days,
        allow_live_fetch=live_weather,
        allow_fallback=True,
    )
    return generate_demand_forecast(
        marina=marina,
        weather=weather,
        active_boats_per_day=boats_per_day,
        scenario=scenario,
    )


# =====================================================================
# 3. SIMULATION & PARETO OPTIMIZATION ENDPOINTS
# =====================================================================

@app.post("/api/v1/simulations", response_model=SimulationResponse, tags=["3. Simulation & Optimization"])
def create_simulation(req: SimulationRequest) -> SimulationResponse:
    """Runs the hourly discrete-event simulator (`sim core`), caches the run, and returns full KPIs."""
    marina = _require_marina(req.marina_id)
    result = run_simulation(req, marina, allow_live_weather=False)
    SIMULATION_RUNS[result.run_id] = result
    return result


@app.get("/api/v1/simulations/{run_id}", response_model=SimulationResponse, tags=["3. Simulation & Optimization"])
def get_simulation_run(run_id: str) -> SimulationResponse:
    """Retrieves a previously executed simulation result by run_id from cache."""
    sim = SIMULATION_RUNS.get(run_id)
    if sim is None:
        raise HTTPException(
            status_code=404,
            detail={
                "error_code": "RESOURCE_NOT_FOUND",
                "message": f"Simulation run '{run_id}' not found.",
                "field_errors": [],
            },
        )
    return sim


@app.get("/api/v1/marinas/{marina_id}/pareto", response_model=ParetoResponse, tags=["3. Simulation & Optimization"])
def get_marina_pareto(
    marina_id: str,
    boats_per_day: Annotated[int, Query(ge=1, le=200)] = 18,
    deployment_mode: Annotated[DeploymentMode, Query()] = DeploymentMode.PURE_USV,
    solar_capacity_kw: Annotated[Optional[float], Query(ge=0.0)] = None,
) -> ParetoResponse:
    """Returns optimal fleet recipes across all 3 priority modes plus the Pareto frontier."""
    marina = _require_marina(marina_id)
    return compute_pareto_recommendations(
        marina=marina,
        boats_per_day=boats_per_day,
        deployment_mode=deployment_mode,
        solar_capacity_kw=solar_capacity_kw,
        allow_live_weather=False,
    )


# Mount static interactive prototypes when running via FastAPI/Uvicorn
if _HAS_FASTAPI:
    _frontend_dir = Path(__file__).resolve().parent.parent / "frontend"
    if _frontend_dir.is_dir():
        app.mount("/", StaticFiles(directory=str(_frontend_dir), html=True), name="frontend")


if __name__ == "__main__":
    print("=== 1. Configured Pilot Marinas (GET /api/v1/marinas) ===")
    for m in list_marinas().marinas:
        print(
            f"- {m.name} ({m.country_code.value}): Grid={m.grid_capacity_kw} kW | "
            f"Pier={m.computed_pier_cable_length_m} m | Mode={m.deployment_mode_default.value}"
        )

    print("\n=== 2. 7-Day Simulation (POST /api/v1/simulations) ===")
    sim = create_simulation(
        SimulationRequest(
            marina_id="zurich_enge",
            num_days=7,
            optimization_priority=OptimizationPriority.MAXIMIZE_GREEN_ENERGY,
            deployment_mode=DeploymentMode.PURE_USV,
            active_electric_boats_per_day=18,
        )
    )
    dump = sim.model_dump()
    dump["tri_state_timeline"] = f"<{len(sim.tri_state_timeline)} hourly records>"
    print(json.dumps(dump, indent=2))

    print("\n=== 3. Pareto Priority Comparison (GET /api/v1/marinas/zurich_enge/pareto) ===")
    pareto = get_marina_pareto("zurich_enge", boats_per_day=18, deployment_mode=DeploymentMode.PURE_USV)
    print(json.dumps(pareto.model_dump(), indent=2))
