import os
import time
import unittest

from luxembourg_mcp.server import McpServer


LIVE = os.environ.get("LUXEMBOURG_MCP_LIVE") == "1"


@unittest.skipUnless(LIVE, "set LUXEMBOURG_MCP_LIVE=1 to call official upstream services")
class EveryToolLiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = McpServer()
        cls.request_id = 0

    # data.public.lu often times out or refuses connections from CI runners.
    # Retry those, then skip: an unreachable host says nothing about our code.
    # Any other upstream error (bad payload, HTTP status, host change) still fails.
    UNREACHABLE = "Could not reach upstream "
    RETRY_DELAYS = (15, 45)

    def call(self, name, arguments=None):
        for delay in (*self.RETRY_DELAYS, None):
            type(self).request_id += 1
            response = self.server.handle({
                "jsonrpc": "2.0",
                "id": self.request_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments or {}},
            })
            self.assertNotIn("error", response)
            result = response["result"]
            text = result["content"][0]["text"] if result["isError"] else ""
            if not text.startswith(self.UNREACHABLE):
                break
            if delay is None:
                self.skipTest(f"upstream unreachable after retries: {text}")
            time.sleep(delay)
        self.assertFalse(result["isError"], text)
        data = result.get("structuredContent")
        self.assertIsInstance(data, dict)
        self.assertTrue(str(data.get("source", "")).startswith("https://"))
        return data

    def test_search_datasets(self):
        self.assertGreaterEqual(self.call("search_datasets", {"query": "weather", "page_size": 2})["total"], 1)

    def test_get_dataset(self):
        self.assertEqual(self.call("get_dataset", {"dataset_id_or_slug": "niveau-deau"})["slug"], "niveau-deau")

    def test_geocode_address(self):
        self.assertGreaterEqual(self.call("geocode_address", {"query": "54 Avenue Gaston Diderich, Luxembourg"})["count"], 1)

    def test_reverse_geocode(self):
        self.assertGreaterEqual(self.call("reverse_geocode", {"latitude": 49.61055, "longitude": 6.11249})["count"], 1)

    def test_list_geo_collections(self):
        self.assertGreaterEqual(self.call("list_geo_collections", {"query": "water", "limit": 2})["total"], 1)

    def test_get_geo_features(self):
        self.assertIn("features", self.call("get_geo_features", {"collection_id": "655", "limit": 1}))

    def test_get_weather_alerts(self):
        self.assertIn("alerts", self.call("get_weather_alerts", {"language": "en"}))

    def test_search_legislation(self):
        self.assertGreaterEqual(self.call("search_legislation", {"query": "pension", "limit": 2})["count"], 1)

    def test_search_statistics(self):
        self.assertGreaterEqual(self.call("search_statistics", {"query": "population", "limit": 2})["count"], 1)

    def test_get_statistics(self):
        self.assertGreaterEqual(self.call("get_statistics", {"dataflow_id": "DF_D7100", "last_n_observations": 1, "max_rows": 5})["count"], 1)
        # LUSTAT lists many dataflows as "<DSD id>@<dataflow id>"; whatever search returns must be retrievable.
        composite = [flow["id"] for flow in self.call("search_statistics", {"query": "DF_D8462", "limit": 5})["dataflows"] if "@" in flow["id"]]
        self.assertTrue(composite, "expected search_statistics to return a composite dataflow id")
        self.assertGreaterEqual(self.call("get_statistics", {"dataflow_id": composite[0], "last_n_observations": 1, "max_rows": 5})["count"], 1)

    def test_get_city_parking(self):
        self.assertIn("parking", self.call("get_city_parking", {"available_only": True}))

    def test_list_cfl_parking(self):
        self.assertGreaterEqual(self.call("list_cfl_parking")["count"], 1)

    def test_get_cfl_parking(self):
        self.assertEqual(self.call("get_cfl_parking", {"parking_id": "RDWRW"})["parking"]["id"], "RDWRW")

    def test_get_traffic(self):
        self.assertGreaterEqual(self.call("get_traffic", {"road": "a6"})["count"], 1)

    def test_get_water_levels(self):
        self.assertGreaterEqual(self.call("get_water_levels", {"station": "Mersch"})["count"], 1)

    def test_get_air_quality(self):
        self.assertIn("stations", self.call("get_air_quality", {"city": "Luxembourg"}))

    def test_search_chamber_bodies(self):
        self.assertGreaterEqual(self.call("search_chamber_bodies", {"query": "Pétitions", "limit": 2})["count"], 1)

    def test_get_accessibility_figures(self):
        self.assertIn("total_audits", self.call("get_accessibility_figures")["figures"])

    def test_get_accessibility_audits(self):
        self.assertIn("audits", self.call("get_accessibility_audits", {"limit": 2}))

    def test_search_transit_stops(self):
        self.assertGreaterEqual(self.call("search_transit_stops", {"query": "Hamilius", "limit": 3})["count"], 1)

    def test_get_city_mobility(self):
        self.assertGreaterEqual(self.call("get_city_mobility", {"category": "bike_rentals"})["count"], 1)

    def test_get_weather_observations(self):
        data = self.call("get_weather_observations")
        self.assertGreaterEqual(data["count"], 5)
        self.assertIn("st", {item["id"] for item in data["observations"]})

    def test_get_public_holidays(self):
        self.assertGreaterEqual(self.call("get_public_holidays", {"year": 2026})["count"], 10)

    def test_search_parliamentary_questions(self):
        self.assertGreaterEqual(self.call("search_parliamentary_questions", {"query": "logement", "limit": 2})["count"], 1)

    def test_get_housing_prices(self):
        data = self.call("get_housing_prices", {"property_type": "apartment", "commune": "Bertrange"})
        self.assertGreaterEqual(data["count"], 1)
        self.assertEqual(data["rows"][0]["commune"], "Bertrange")

    def test_get_election_results(self):
        data = self.call("get_election_results")
        self.assertGreaterEqual(len(data["national"]["lists"]), 5)
        self.assertEqual(len(data["circonscriptions"]), 4)

    def test_get_ev_charging(self):
        self.assertGreaterEqual(self.call("get_ev_charging", {"query": "Esch"})["count"], 1)

    def test_get_waste_collections(self):
        data = self.call("get_waste_collections", {"commune": "Dudelange", "limit": 3})
        self.assertGreaterEqual(data["count"], 1)
        self.assertTrue(all(len(item["date"]) == 10 for item in data["collections"]))

    def test_get_weather_forecast(self):
        data = self.call("get_weather_forecast", {"language": "en"})
        self.assertEqual(len(data["daily"]), 5)
        self.assertIsNotNone(data["current"]["temperature_c"])
        self.assertRegex(data["sunset"], r"^\d{2}:\d{2}$")

    def test_get_fuel_prices(self):
        data = self.call("get_fuel_prices", {"months": 3})
        self.assertGreaterEqual(data["count"], 1)
        self.assertGreater(data["prices"][0]["diesel_b7_eur_per_litre"], 0)

    def test_get_public_alerts(self):
        data = self.call("get_public_alerts", {"limit": 2, "active_only": False})
        self.assertGreaterEqual(data["count"], 1)
        self.assertTrue(data["alerts"][0]["event"])

    def test_get_commune_leaders(self):
        data = self.call("get_commune_leaders", {"commune": "Bech"})
        self.assertGreaterEqual(data["count"], 1)
        self.assertIn("Bourgmestre", {item["role"] for item in data["leaders"]})

    def test_get_commune_population(self):
        data = self.call("get_commune_population", {"commune": "Bertrange"})
        self.assertEqual(data["count"], 1)
        self.assertGreater(data["communes"][0]["population"], 1000)

    def test_get_pharmacies_on_duty(self):
        data = self.call("get_pharmacies_on_duty")
        self.assertGreaterEqual(data["count"], 1)
        self.assertTrue(data["pharmacies"][0]["address"])

    def test_get_electricity_prices(self):
        data = self.call("get_electricity_prices")
        self.assertGreaterEqual(data["count"], 24)
        self.assertEqual(data["currency"], "EUR")
        self.assertLessEqual(data["cheapest"]["eur_per_mwh"], data["most_expensive"]["eur_per_mwh"])

    def test_get_carsharing(self):
        data = self.call("get_carsharing", {"fuel_type": "electric"})
        self.assertGreaterEqual(data["count"], 1)
        self.assertTrue(data["vehicles"][0]["station"])

    def test_get_bike_sharing(self):
        data = self.call("get_bike_sharing", {"query": "Esch"})
        self.assertGreaterEqual(data["count"], 1)
        self.assertTrue(data["stations"][0]["station"])

    def test_search_tenders(self):
        data = self.call("search_tenders", {"limit": 3})
        self.assertGreaterEqual(data["count"], 1)
        self.assertTrue(data["tenders"][0]["title"])

    def test_get_plenary_votes(self):
        data = self.call("get_plenary_votes", {"limit": 2})
        self.assertEqual(data["count"], 2)
        self.assertGreaterEqual(sum(data["votes"][0]["tally"].values()), 50)
        self.assertGreaterEqual(len(data["votes"][0]["by_party"]), 3)

    def test_get_deputies(self):
        data = self.call("get_deputies")
        self.assertEqual(data["count"], 60)
        self.assertEqual(sum(data["seats_by_party"].values()), 60)
        self.assertNotIn("address", data["deputies"][0])

    def test_lookup_luxembourgish(self):
        data = self.call("lookup_luxembourgish", {"word": "Haus", "limit": 1})
        self.assertEqual(data["entries"][0]["lemma"], "Haus")
        self.assertIn("house", data["entries"][0]["meanings"][0]["translations"]["en"])

    def test_get_traffic_events(self):
        data = self.call("get_traffic_events")
        self.assertIsNotNone(data["published"])
        self.assertTrue(all(event["kind"] for event in data["events"]))

    def test_get_electricity_grid(self):
        data = self.call("get_electricity_grid")
        self.assertGreater(data["load"]["average_mw"], 100)
        self.assertGreaterEqual(len(data["generation"]), 3)
        self.assertGreaterEqual(len(data["cross_border_flows"]), 2)

    def test_get_unemployment(self):
        data = self.call("get_unemployment", {"months": 2})
        self.assertEqual(data["count"], 2)
        self.assertGreater(data["months"][0]["resident_jobseekers"], 5000)
        self.assertIsNotNone(data["months"][0]["open_vacancies"])


if __name__ == "__main__":
    unittest.main()
