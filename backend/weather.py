"""Open-Meteo weather/solar adapter with TTL caching and Synthetic AIS demand forecasting."""

from __future__ import annotations

import json
import math
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from backend.models import (
    BoatClassName,
    BoatClassSplitOverride,
    DEFAULT_MAX_WAVE_HEIGHT_M,
    DEFAULT_MAX_WIND_SPEED_KMH,
    ForecastResponse,
    HourlyDemandPoint,
    HourlyWeatherPoint,
    MarinaProfile,
    WeatherResponse,
    WeatherSafetyThresholds,
)

# Simple in-memory TTL cache: key -> (expires_epoch_s, payload)
_WEATHER_CACHE: Dict[Tuple[str, int, float, float, float], Tuple[float, WeatherResponse]] = {}
_CACHE_TTL_SECONDS = 1800  # 30 minutes
_PV_PERFORMANCE_RATIO = 0.80

# Hourly arrival distribution peaking during late afternoon boat returns (15:00-19:00)
_HOURLY_ARRIVAL_WEIGHTS = [
    0.01, 0.00, 0.00, 0.00, 0.00, 0.01,
    0.02, 0.03, 0.04, 0.05, 0.06, 0.07,
    0.08, 0.08, 0.09, 0.12, 0.14, 0.11,
    0.05, 0.02, 0.01, 0.01, 0.00, 0.00,
]

_SCENARIO_MULTIPLIERS: Dict[str, float] = {
    "normal": 1.0,
    "sunny_weekend": 1.35,
    "rainy_weekday": 0.60,
    "peak_summer": 1.50,
}


class UpstreamWeatherError(RuntimeError):
    """Raised when Open-Meteo is unreachable and fallback is disabled."""


def _fetch_json(url: str, timeout_s: float = 4.0) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "kolbev-marina-simulator/1.0"})
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _build_synthetic_weather(
    marina: MarinaProfile,
    forecast_days: int,
    solar_kw_installed: float,
    max_wind_speed_kmh: float,
    max_wave_height_m: float,
) -> WeatherResponse:
    """Deterministic local weather curve used when offline or during deterministic unit tests."""
    start = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    is_coastal = marina.country_code.value in {"FR", "IT", "SE", "NL"}
    base_temp = 21.0 if marina.country_code.value in {"FR", "IT"} else 16.5

    hourly: List[HourlyWeatherPoint] = []
    for h in range(forecast_days * 24):
        ts = (start + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")
        hod = h % 24
        day = h // 24

        temp_c = round(base_temp + 5.5 * math.sin(math.pi * (hod - 8) / 14.0), 1)
        # Afternoon breeze peaking around 15:00; inject a mild gusty window on day 3 for realism
        wind_kmh = round(7.0 + 9.0 * max(0.0, math.sin(math.pi * (hod - 9) / 12.0)) + (16.0 if day == 3 and 14 <= hod <= 15 else 0.0), 1)
        precip_mm = 1.8 if (day == 2 and 11 <= hod <= 14) else 0.0
        wave_m = round((0.45 if is_coastal else 0.15) + (wind_kmh / 35.0) * (0.9 if is_coastal else 0.2), 2)

        ghi = 0.0
        if 7 <= hod <= 19:
            cloud_factor = 0.45 if precip_mm > 0 else 0.92
            ghi = round(780.0 * math.sin(math.pi * (hod - 7) / 12.0) * cloud_factor, 1)

        solar_kw = round(solar_kw_installed * (ghi / 1000.0) * _PV_PERFORMANCE_RATIO, 2)
        usv_allowed = (wind_kmh <= max_wind_speed_kmh) and (wave_m <= max_wave_height_m)

        hourly.append(
            HourlyWeatherPoint(
                timestamp=ts,
                temperature_c=temp_c,
                wind_speed_kmh=wind_kmh,
                precipitation_mm=precip_mm,
                wave_height_m=wave_m,
                shortwave_radiation_wm2=ghi,
                estimated_solar_kw=solar_kw,
                usv_operation_allowed=usv_allowed,
            )
        )

    return WeatherResponse(
        marina_id=marina.marina_id,
        provider="synthetic_fallback",
        forecast_days=forecast_days,
        safety_thresholds=WeatherSafetyThresholds(
            max_wind_speed_kmh=max_wind_speed_kmh,
            max_wave_height_m=max_wave_height_m,
        ),
        hourly=hourly,
    )


def get_marina_weather(
    marina: MarinaProfile,
    forecast_days: int = 7,
    solar_kw_override: Optional[float] = None,
    max_wind_speed_kmh: float = DEFAULT_MAX_WIND_SPEED_KMH,
    max_wave_height_m: float = DEFAULT_MAX_WAVE_HEIGHT_M,
    allow_live_fetch: bool = True,
    allow_fallback: bool = True,
) -> WeatherResponse:
    """Fetches hourly weather and solar irradiance from Open-Meteo with TTL caching."""
    solar_kw_installed = (
        solar_kw_override if solar_kw_override is not None else marina.solar_capacity_kw
    )
    cache_key = (
        marina.marina_id,
        forecast_days,
        round(solar_kw_installed, 2),
        round(max_wind_speed_kmh, 2),
        round(max_wave_height_m, 2),
    )

    now = time.time()
    cached = _WEATHER_CACHE.get(cache_key)
    if cached and cached[0] > now:
        return cached[1]

    if not allow_live_fetch:
        resp = _build_synthetic_weather(
            marina, forecast_days, solar_kw_installed, max_wind_speed_kmh, max_wave_height_m
        )
        _WEATHER_CACHE[cache_key] = (now + _CACHE_TTL_SECONDS, resp)
        return resp

    lon, lat = marina.coordinates
    forecast_params = urllib.parse.urlencode(
        {
            "latitude": lat,
            "longitude": lon,
            "hourly": "temperature_2m,precipitation,wind_speed_10m,shortwave_radiation",
            "wind_speed_unit": "kmh",
            "forecast_days": forecast_days,
            "timezone": "UTC",
        }
    )
    forecast_url = f"https://api.open-meteo.com/v1/forecast?{forecast_params}"

    marine_params = urllib.parse.urlencode(
        {
            "latitude": lat,
            "longitude": lon,
            "hourly": "wave_height",
            "forecast_days": forecast_days,
            "timezone": "UTC",
        }
    )
    marine_url = f"https://marine-api.open-meteo.com/v1/marine?{marine_params}"

    try:
        data = _fetch_json(forecast_url)
        hourly_raw = data.get("hourly", {})
        times = hourly_raw.get("time", [])
        temps = hourly_raw.get("temperature_2m", [])
        precips = hourly_raw.get("precipitation", [])
        winds = hourly_raw.get("wind_speed_10m", [])
        ghis = hourly_raw.get("shortwave_radiation", [])

        # Inland lakes (e.g. Zurich) may not return coastal marine wave_height; default cleanly
        waves: List[Optional[float]] = [None] * len(times)
        try:
            marine_data = _fetch_json(marine_url, timeout_s=3.0)
            waves = marine_data.get("hourly", {}).get("wave_height", waves)
        except Exception:
            pass

        points: List[HourlyWeatherPoint] = []
        for idx, ts in enumerate(times):
            temp_c = float(temps[idx]) if idx < len(temps) and temps[idx] is not None else 15.0
            precip_mm = float(precips[idx]) if idx < len(precips) and precips[idx] is not None else 0.0
            wind_kmh = float(winds[idx]) if idx < len(winds) and winds[idx] is not None else 0.0
            ghi = float(ghis[idx]) if idx < len(ghis) and ghis[idx] is not None else 0.0
            raw_wave = waves[idx] if idx < len(waves) else None
            wave_m = float(raw_wave) if raw_wave is not None else round(min(1.5, wind_kmh / 40.0), 2)

            solar_kw = round(solar_kw_installed * (ghi / 1000.0) * _PV_PERFORMANCE_RATIO, 2)
            usv_allowed = (wind_kmh <= max_wind_speed_kmh) and (wave_m <= max_wave_height_m)

            points.append(
                HourlyWeatherPoint(
                    timestamp=ts if ts.endswith("Z") else f"{ts}:00Z" if len(ts) == 16 else f"{ts}Z",
                    temperature_c=round(temp_c, 1),
                    wind_speed_kmh=round(wind_kmh, 1),
                    precipitation_mm=round(precip_mm, 2),
                    wave_height_m=round(wave_m, 2),
                    shortwave_radiation_wm2=round(ghi, 1),
                    estimated_solar_kw=solar_kw,
                    usv_operation_allowed=usv_allowed,
                )
            )

        resp = WeatherResponse(
            marina_id=marina.marina_id,
            provider="open_meteo",
            forecast_days=forecast_days,
            safety_thresholds=WeatherSafetyThresholds(
                max_wind_speed_kmh=max_wind_speed_kmh,
                max_wave_height_m=max_wave_height_m,
            ),
            hourly=points,
        )
        _WEATHER_CACHE[cache_key] = (now + _CACHE_TTL_SECONDS, resp)
        return resp
    except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
        if not allow_fallback:
            raise UpstreamWeatherError(f"Open-Meteo request failed: {exc}") from exc
        resp = _build_synthetic_weather(
            marina, forecast_days, solar_kw_installed, max_wind_speed_kmh, max_wave_height_m
        )
        _WEATHER_CACHE[cache_key] = (now + 300, resp)
        return resp


def generate_demand_forecast(
    marina: MarinaProfile,
    weather: WeatherResponse,
    active_boats_per_day: int = 18,
    scenario: str = "normal",
    boat_split_override: Optional[BoatClassSplitOverride] = None,
) -> ForecastResponse:
    """Weather- and calendar-conditioned Synthetic AIS Replay boat arrival forecast."""
    rng = random.Random(42)
    scenario_mult = _SCENARIO_MULTIPLIERS.get(scenario, 1.0)

    # Resolve boat class shares and specs
    class_specs = {c.boat_class: c for c in marina.default_boat_classes}
    leisure_spec = class_specs.get(BoatClassName.LEISURE)
    sport_spec = class_specs.get(BoatClassName.SPORT)
    yacht_spec = class_specs.get(BoatClassName.SUPERYACHT_AUX)

    if boat_split_override is not None:
        leisure_pct = boat_split_override.leisure_pct
        sport_pct = boat_split_override.sport_pct
        yacht_pct = boat_split_override.superyacht_aux_pct
    else:
        leisure_pct = leisure_spec.arrival_share_pct if leisure_spec else 75.0
        sport_pct = sport_spec.arrival_share_pct if sport_spec else 25.0
        yacht_pct = yacht_spec.arrival_share_pct if yacht_spec else 0.0

    leisure_pack = leisure_spec.battery_kwh if leisure_spec else 45.0
    leisure_kw = leisure_spec.max_charge_kw if leisure_spec else 11.0
    sport_pack = sport_spec.battery_kwh if sport_spec else 90.0
    sport_kw = sport_spec.max_charge_kw if sport_spec else 150.0
    yacht_pack = yacht_spec.battery_kwh if yacht_spec else 100.0
    yacht_kw = yacht_spec.max_charge_kw if yacht_spec else 50.0

    hourly_demand: List[HourlyDemandPoint] = []
    for idx, w in enumerate(weather.hourly):
        hod = idx % 24
        # Weather sensitivity: warm & dry boosts leisure outings; rain/high wind suppresses trips
        weather_mult = 1.0
        if w.temperature_c >= 20.0:
            weather_mult *= 1.15
        if w.precipitation_mm >= 0.5:
            weather_mult *= 0.65
        if not w.usv_operation_allowed:
            weather_mult *= 0.50

        expected = active_boats_per_day * _HOURLY_ARRIVAL_WEIGHTS[hod] * scenario_mult * weather_mult
        arrivals = max(0, int(round(expected + rng.uniform(-0.30, 0.30))))

        leisure_kwh = 0.0
        sport_kwh = 0.0
        yacht_kwh = 0.0
        unmanaged_kw = 0.0

        for _ in range(arrivals):
            roll = rng.uniform(0.0, 100.0)
            # Boats arrive at 20-30% SoC and typically charge to 70-80% SoC (~50-60% top-up)
            top_up_fraction = rng.uniform(0.48, 0.62)
            if roll < sport_pct:
                sport_kwh += sport_pack * top_up_fraction
                unmanaged_kw += rng.uniform(max(110.0, sport_kw * 0.85), min(270.0, sport_kw * 1.45))
            elif roll < sport_pct + yacht_pct:
                yacht_kwh += yacht_pack * rng.uniform(0.55, 0.80)
                unmanaged_kw += rng.uniform(yacht_kw * 0.8, yacht_kw * 1.2)
            else:
                leisure_kwh += leisure_pack * top_up_fraction
                unmanaged_kw += rng.uniform(max(3.7, leisure_kw * 0.65), leisure_kw)

        hourly_demand.append(
            HourlyDemandPoint(
                timestamp=w.timestamp,
                expected_boats_arriving=arrivals,
                leisure_energy_kwh=round(leisure_kwh, 2),
                sport_energy_kwh=round(sport_kwh, 2),
                superyacht_aux_kwh=round(yacht_kwh, 2),
                unmanaged_peak_kw=round(unmanaged_kw, 1),
            )
        )

    return ForecastResponse(
        marina_id=marina.marina_id,
        model_source="synthetic_ais_replay_v1",
        scenario=scenario,
        hourly_demand=hourly_demand,
    )
