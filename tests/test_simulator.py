"""Unit tests covering all 8 /api/v1 endpoints, Nov 4 hardware rules, and Pareto optimization."""

import unittest

from backend.app import (
    HTTPException,
    PILOT_MARINAS,
    SIMULATION_RUNS,
    create_simulation,
    fetch_marina_forecast,
    fetch_marina_weather,
    get_marina_pareto,
    get_marina_profile,
    get_simulation_run,
    list_marinas,
    onboard_marina,
)
from backend.models import (
    BoatClassName,
    BoatClassSpec,
    BoatClassSplitOverride,
    CountryCode,
    DeploymentMode,
    FleetOverride,
    GeoJSONFeatureCollection,
    GeoJSONLineStringFeature,
    HardwareParams,
    MarinaProfile,
    OptimizationPriority,
    SimulationRequest,
    SiteOverrides,
    TariffSchedule,
)
from backend.simulator import calculate_geojson_pier_length_meters, haversine_meters


class MarinaContractTests(unittest.TestCase):
    def test_haversine_and_list_marinas(self):
        self.assertAlmostEqual(haversine_meters((8.5362, 47.3614), (8.5362, 47.3614)), 0.0, places=5)
        all_resp = list_marinas()
        ids = {m.marina_id for m in all_resp.marinas}
        self.assertIn("zurich_enge", ids)
        self.assertIn("port_de_cap_dail", ids)

        ch_only = list_marinas(country_code=CountryCode.CH)
        self.assertTrue(all(m.country_code == CountryCode.CH for m in ch_only.marinas))

    def test_get_marina_profile_and_404(self):
        enge = get_marina_profile("zurich_enge")
        self.assertEqual(enge.grid_capacity_kw, 250.0)
        self.assertGreater(enge.computed_pier_cable_length_m, 150.0)

        with self.assertRaises(HTTPException) as ctx:
            get_marina_profile("unknown_marina")
        self.assertEqual(ctx.exception.status_code, 404)

    def test_onboard_custom_marina_and_boat_share_validation(self):
        with self.assertRaises(ValueError):
            BoatClassSplitOverride(leisure_pct=80.0, sport_pct=30.0, superyacht_aux_pct=0.0)

        custom_id = "test_marina_it"
        try:
            marina = MarinaProfile(
                marina_id=custom_id,
                name="Test Marina Italy",
                country_code=CountryCode.IT,
                coordinates=(9.1900, 45.4642),
                slip_count=60,
                electrified_target_slips=15,
                grid_capacity_kw=300.0,
                solar_capacity_kw=30.0,
                shore_station_location=(9.1900, 45.4642),
                tariff=TariffSchedule(
                    currency="USD",
                    peak_rate_per_kwh=0.27,
                    off_peak_rate_per_kwh=0.15,
                ),
                default_boat_classes=[
                    BoatClassSpec(boat_class=BoatClassName.LEISURE, battery_kwh=45.0, max_charge_kw=11.0, arrival_share_pct=70.0),
                    BoatClassSpec(boat_class=BoatClassName.SPORT, battery_kwh=90.0, max_charge_kw=150.0, arrival_share_pct=30.0),
                    BoatClassSpec(boat_class=BoatClassName.SUPERYACHT_AUX, battery_kwh=100.0, max_charge_kw=50.0, arrival_share_pct=0.0),
                ],
                layout_geojson=GeoJSONFeatureCollection(
                    features=[
                        GeoJSONLineStringFeature(
                            properties={"name": "Pier 1", "surface_type": "fixed_pier", "width_m": 3.0},
                            geometry={
                                "type": "LineString",
                                "coordinates": [[9.1900, 45.4642], [9.1915, 45.4642]],
                            },
                        )
                    ]
                ),
            )
            saved = onboard_marina(marina)
            self.assertGreater(saved.computed_pier_cable_length_m, 100.0)
            self.assertEqual(calculate_geojson_pier_length_meters(saved.layout_geojson), saved.computed_pier_cable_length_m)
        finally:
            PILOT_MARINAS.pop(custom_id, None)

    def test_weather_and_forecast_endpoints(self):
        weather = fetch_marina_weather(
            "zurich_enge",
            forecast_days=4,
            solar_kw_override=25.0,
            max_wind_speed_kmh=30.0,
            max_wave_height_m=5.0,
            live=False,
        )
        self.assertEqual(len(weather.hourly), 96)
        self.assertTrue(any(p.estimated_solar_kw > 0.0 for p in weather.hourly))
        # Verify severe wind threshold pauses USVs
        strict_weather = fetch_marina_weather(
            "zurich_enge",
            forecast_days=4,
            max_wind_speed_kmh=10.0,
            max_wave_height_m=5.0,
            live=False,
        )
        self.assertTrue(any(not p.usv_operation_allowed for p in strict_weather.hourly))

        forecast = fetch_marina_forecast(
            "zurich_enge",
            forecast_days=7,
            boats_per_day=18,
            scenario="sunny_weekend",
            live_weather=False,
        )
        self.assertEqual(len(forecast.hourly_demand), 168)
        self.assertGreater(sum(h.expected_boats_arriving for h in forecast.hourly_demand), 0)

    def test_simulation_sankey_conservation_and_cached_run_lookup(self):
        req = SimulationRequest(
            marina_id="zurich_enge",
            num_days=7,
            optimization_priority=OptimizationPriority.MAXIMIZE_GREEN_ENERGY,
            deployment_mode=DeploymentMode.PURE_USV,
            active_electric_boats_per_day=18,
            site_overrides=SiteOverrides(solar_capacity_kw=25.0),
        )
        res = create_simulation(req)
        self.assertEqual(len(res.tri_state_timeline), 24)
        self.assertLessEqual(res.kpis.peak_kolbev_grid_kw, 250.0)
        self.assertGreater(res.capex_counterfactual.capex_saved_usd, 0.0)
        self.assertGreater(res.co2_ledger.net_co2e_avoided_kg, 0.0)

        # Sankey energy conservation check (inflow == delivered + conversion/travel loss)
        sk = res.sankey_energy_flow
        inflow_sum = round(sk.solar_kwh + sk.off_peak_grid_kwh + sk.peak_grid_kwh, 1)
        outflow_sum = round(
            sk.leisure_boats_kwh + sk.sport_boats_kwh + sk.superyacht_aux_kwh + sk.conversion_and_travel_loss_kwh, 1
        )
        self.assertAlmostEqual(inflow_sum, sk.total_fleet_inflow_kwh, places=1)
        self.assertAlmostEqual(outflow_sum, sk.total_fleet_inflow_kwh, places=1)

        # Retrieve saved run from GET /api/v1/simulations/{run_id}
        cached = get_simulation_run(res.run_id)
        self.assertEqual(cached.run_id, res.run_id)
        SIMULATION_RUNS.pop(res.run_id, None)

        with self.assertRaises(HTTPException) as ctx:
            get_simulation_run("sim_missing_run")
        self.assertEqual(ctx.exception.status_code, 404)

    def test_wheeled_robot_half_capex_and_custom_wired_quote_override(self):
        usv_res = create_simulation(
            SimulationRequest(
                marina_id="zurich_enge",
                deployment_mode=DeploymentMode.PURE_USV,
                fleet_override=FleetOverride(auto_size=False, usv_count=2, wheeled_robot_count=0, base_station_count=1, buoy_count=4),
                site_overrides=SiteOverrides(custom_wired_quote_override_usd=650_000.0),
            )
        )
        wheeled_res = create_simulation(
            SimulationRequest(
                marina_id="zurich_enge",
                deployment_mode=DeploymentMode.PURE_WHEELED,
                fleet_override=FleetOverride(auto_size=False, usv_count=0, wheeled_robot_count=2, base_station_count=1, buoy_count=4),
                site_overrides=SiteOverrides(custom_wired_quote_override_usd=650_000.0),
            )
        )
        # 2 USVs ($148k) + 1 Base ($2k) + 4 Buoys ($8k) = $158k
        self.assertEqual(usv_res.capex_counterfactual.kolbev_turnkey_capex_usd, 158_000.0)
        # 2 Wheeled ($74k) + 1 Base ($2k) + 4 Adapters ($8k) = $84k
        self.assertEqual(wheeled_res.capex_counterfactual.kolbev_turnkey_capex_usd, 84_000.0)
        # Custom wired quote honored directly
        self.assertEqual(usv_res.capex_counterfactual.wired_total_capex_usd, 650_000.0)
        self.assertEqual(usv_res.capex_counterfactual.capex_saved_usd, 650_000.0 - 158_000.0)

    def test_modular_battery_and_programmable_power(self):
        small_pack = create_simulation(
            SimulationRequest(
                marina_id="zurich_enge",
                fleet_override=FleetOverride(auto_size=False, usv_count=2, wheeled_robot_count=0, base_station_count=1, buoy_count=4),
                hardware_params=HardwareParams(robot_battery_nominal_kwh=60.0, shore_to_robot_kw=22.0, robot_to_boat_kw=22.0),
            )
        )
        fast_pack = create_simulation(
            SimulationRequest(
                marina_id="zurich_enge",
                fleet_override=FleetOverride(auto_size=False, usv_count=2, wheeled_robot_count=0, base_station_count=1, buoy_count=4),
                hardware_params=HardwareParams(robot_battery_nominal_kwh=100.0, shore_to_robot_kw=50.0, robot_to_boat_kw=50.0),
            )
        )
        self.assertGreaterEqual(fast_pack.kpis.boats_charged_sla_pct, small_pack.kpis.boats_charged_sla_pct)

    def test_pareto_endpoint_returns_all_three_priority_modes(self):
        pareto = get_marina_pareto(
            "zurich_enge",
            boats_per_day=18,
            deployment_mode=DeploymentMode.PURE_USV,
            solar_capacity_kw=25.0,
        )
        self.assertEqual(
            set(pareto.recommended_by_priority.keys()),
            {"maximize_revenue", "maximize_green_energy", "maximize_boat_recharging"},
        )
        self.assertGreaterEqual(len(pareto.pareto_frontier), 1)
        rev = pareto.recommended_by_priority["maximize_revenue"]
        vip = pareto.recommended_by_priority["maximize_boat_recharging"]
        self.assertGreaterEqual(vip.sla_pct, rev.sla_pct)


if __name__ == "__main__":
    unittest.main()
