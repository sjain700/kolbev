"""Unit tests for the Kolbev / Molbev discrete-event marina simulator."""

import unittest

from backend.app import (
    BoatMixConfig,
    CountryCode,
    GeoJSONFeatureCollection,
    GeoJSONLineStringFeature,
    MarinaProfile,
    PILOT_MARINAS,
    SimulationRequest,
    TariffSchedule,
    calculate_geojson_pier_length_meters,
    get_pareto_fleet_recommendations,
    haversine_meters,
    list_marinas,
    onboard_new_marina,
    simulate_marina,
)


class SimulatorTests(unittest.TestCase):
    def test_haversine_and_pier_length(self):
        # Zero distance for identical points
        self.assertAlmostEqual(haversine_meters((8.5362, 47.3614), (8.5362, 47.3614)), 0.0, places=5)
        enge = PILOT_MARINAS["zurich_enge"]
        pier_m = calculate_geojson_pier_length_meters(enge.layout_geojson)
        self.assertGreater(pier_m, 150.0)
        self.assertLess(pier_m, 400.0)

    def test_list_marinas_returns_pilots_with_pier_lengths(self):
        marinas = list_marinas()
        ids = {m.marina_id for m in marinas}
        self.assertIn("zurich_enge", ids)
        self.assertIn("port_de_cap_dail", ids)
        for m in marinas:
            self.assertIsNotNone(m.computed_pier_cable_length_m)
            self.assertGreater(m.computed_pier_cable_length_m, 0.0)

    def test_simulate_marina_enge_peak_shaving_and_capex(self):
        req = SimulationRequest(
            marina_id="zurich_enge",
            num_days=7,
            active_electric_boats_per_day=18,
            robot_count=2,
            shore_base_station_count=1,
            shore_recharge_speed_kw=22.0,
            buoy_adapter_count=4,
        )
        res = simulate_marina(req)
        self.assertEqual(res.marina_id, "zurich_enge")
        self.assertEqual(len(res.hourly_timeseries_sample), 24)
        self.assertLessEqual(res.peak_grid_draw_with_kolbev_kw, res.marina_grid_limit_kw)
        self.assertGreater(res.capex_saved_usd, 0.0)
        self.assertGreater(res.net_co2e_avoided_kg, 0.0)
        self.assertGreater(res.total_energy_delivered_plug_kwh, 0.0)

    def test_pareto_recommendations_return_four_tiers(self):
        frontier = get_pareto_fleet_recommendations("zurich_enge", active_boats_per_day=18)
        self.assertEqual(len(frontier), 4)
        # Larger fleets should have equal or higher CAPEX
        capex_values = [p.kolbev_capex_usd for p in frontier]
        self.assertEqual(capex_values, sorted(capex_values))

    def test_onboard_custom_marina_and_simulate(self):
        custom_id = "test_marina_it"
        try:
            marina = MarinaProfile(
                marina_id=custom_id,
                name="Test Marina Italy",
                country_code=CountryCode.IT,
                coordinates=(9.1900, 45.4642),
                slip_count=50,
                electrified_target_slips=12,
                grid_capacity_kw=300.0,
                solar_capacity_kw=30.0,
                shore_station_location=(9.1900, 45.4642),
                tariff=TariffSchedule(
                    currency="EUR",
                    peak_rate_per_kwh=0.25,
                    off_peak_rate_per_kwh=0.14,
                ),
                default_boat_mix=BoatMixConfig(
                    leisure_eboats_pct=70.0,
                    sport_eboats_pct=30.0,
                    superyachts_pct=0.0,
                ),
                layout_geojson=GeoJSONFeatureCollection(
                    features=[
                        GeoJSONLineStringFeature(
                            properties={"name": "Pier 1"},
                            geometry={
                                "type": "LineString",
                                "coordinates": [[9.1900, 45.4642], [9.1915, 45.4642]],
                            },
                        )
                    ]
                ),
            )
            saved = onboard_new_marina(marina)
            self.assertGreater(saved.computed_pier_cable_length_m, 100.0)
            res = simulate_marina(SimulationRequest(marina_id=custom_id, num_days=3, robot_count=2))
            self.assertEqual(res.num_days_simulated, 3)
            self.assertGreater(res.total_solar_energy_used_kwh, 0.0)
        finally:
            PILOT_MARINAS.pop(custom_id, None)


if __name__ == "__main__":
    unittest.main()
