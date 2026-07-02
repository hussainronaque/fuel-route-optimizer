"""Tests for the offline pieces - geocoding, stop selection, cost math, and
route-corridor matching. None of these hit the network (no ORS key needed)."""
import json
from unittest.mock import patch

from django.test import Client, SimpleTestCase

from route.services.fuel import (
    MAX_RANGE_MILES,
    MPG,
    _candidates_along_route,
    _optimize_purchases,
    _summarize,
    plan_fuel_stops,
)
from route.services.geocode import geocode_offline


def _candidate(mile, price):
    """Minimal candidate dict matching what the summarizer reads."""
    return {
        "name": f"Stop@{mile}", "address": "US-1", "city": "Town", "state": "TX",
        "price": price, "lat": 0.0, "lon": 0.0, "mile": float(mile),
        "detour_miles": 0.0,
    }


class GeocodeTests(SimpleTestCase):
    def test_city_state_resolves_offline(self):
        self.assertIsNotNone(geocode_offline("Dallas, TX"))
        self.assertIsNotNone(geocode_offline("Chicago, Illinois"))

    def test_latlon_pair_parses(self):
        coords = geocode_offline("41.88, -87.63")
        self.assertIsNotNone(coords)
        self.assertAlmostEqual(coords[0], 41.88, places=2)

    def test_unknown_returns_none(self):
        self.assertIsNone(geocode_offline("Nowheresville, ZZ"))


class StopSelectionTests(SimpleTestCase):
    def _plan(self, cands, distance):
        buys, m0 = _optimize_purchases(cands, distance)
        return _summarize(cands, buys, m0, distance)

    def test_optimal_plan_prefers_cheap_stops_and_costs_reconcile(self):
        # 1000-mi trip. Optimal fractional plan: buy minimally at pricey stops,
        # load up at the cheapest reachable one, and skip the $4.00 outlier.
        cands = [
            _candidate(100, 3.00), _candidate(300, 2.50), _candidate(450, 4.00),
            _candidate(600, 2.80), _candidate(900, 2.60),
        ]
        summary = self._plan(cands, 1000.0)

        self.assertAlmostEqual(summary["total_gallons"], 1000.0 / MPG)
        self.assertAlmostEqual(summary["total_cost_usd"], 269.0, places=2)  # provably optimal

        stops = summary["fuel_stops"]
        prices = [s["price_per_gallon"] for s in stops]
        self.assertNotIn(4.00, prices)  # never buys at the expensive outlier
        # The cheapest reachable stop ($2.50) carries the most fuel.
        cheapest = max(stops, key=lambda s: s["gallons_bought"])
        self.assertEqual(cheapest["price_per_gallon"], 2.50)

        # Range respected + per-stop legs sum back to the reported total.
        miles = [s["mile_marker"] for s in stops]
        self.assertLessEqual(miles[0], MAX_RANGE_MILES)
        for a, b in zip(miles, miles[1:]):
            self.assertLessEqual(b - a, MAX_RANGE_MILES)
        self.assertAlmostEqual(
            sum(s["leg_cost_usd"] for s in stops), summary["total_cost_usd"], places=2
        )

    def test_short_trip_prices_whole_route(self):
        summary = self._plan([_candidate(50, 3.10), _candidate(200, 2.90)], 300.0)
        self.assertAlmostEqual(summary["total_gallons"], 30.0)
        self.assertAlmostEqual(
            sum(s["leg_cost_usd"] for s in summary["fuel_stops"]),
            summary["total_cost_usd"], places=2,
        )
        self.assertIn(2.90, [s["price_per_gallon"] for s in summary["fuel_stops"]])


class CorridorMatchingTests(SimpleTestCase):
    def test_straight_line_finds_stops_on_real_dataset(self):
        # Interpolate a Dallas -> Chicago line and confirm real stops match.
        (lat1, lon1), (lat2, lon2) = (32.78, -96.80), (41.88, -87.63)
        n = 300
        geometry = [
            [lon1 + (lon2 - lon1) * i / n, lat1 + (lat2 - lat1) * i / n]
            for i in range(n + 1)
        ]
        cands = _candidates_along_route(geometry, 925.0)
        self.assertGreater(len(cands), 0)
        # Mile markers stay within the trip length and are ordered.
        self.assertTrue(all(0 <= c["mile"] <= 925.0 for c in cands))
        self.assertEqual([c["mile"] for c in cands], sorted(c["mile"] for c in cands))

        plan = plan_fuel_stops(geometry, 925.0)
        self.assertGreaterEqual(plan["stops_count"], 1)
        self.assertGreater(plan["total_cost_usd"], 0)


class EndpointTests(SimpleTestCase):
    """Full HTTP path with ORS routing mocked (city inputs geocode offline)."""

    def _fake_route(self):
        (lat1, lon1), (lat2, lon2) = (32.78, -96.80), (41.88, -87.63)
        n = 300
        geometry = [
            [lon1 + (lon2 - lon1) * i / n, lat1 + (lat2 - lat1) * i / n]
            for i in range(n + 1)
        ]
        return {"geometry": geometry, "distance_miles": 925.0, "duration_min": 900.0}

    @patch("route.views.ors.directions")
    def test_route_endpoint_returns_plan_and_map(self, mock_directions):
        mock_directions.return_value = self._fake_route()
        resp = Client().get("/api/route/", {"start": "Dallas, TX", "finish": "Chicago, IL"})
        self.assertEqual(resp.status_code, 200)
        body = json.loads(resp.content)

        self.assertEqual(body["route"]["distance_miles"], 925.0)
        self.assertEqual(body["route"]["external_api_calls"], 1)  # offline geocode + 1 route call
        self.assertGreater(body["fuel"]["total_cost_usd"], 0)
        self.assertGreaterEqual(body["fuel"]["stops_count"], 1)
        self.assertEqual(body["map"]["type"], "FeatureCollection")
        # Route line is present, plus one point feature per fuel stop.
        kinds = [f["properties"]["kind"] for f in body["map"]["features"]]
        self.assertIn("route", kinds)
        self.assertEqual(kinds.count("fuel_stop"), len(body["fuel"]["fuel_stops"]))

    def test_missing_params_returns_400(self):
        resp = Client().get("/api/route/", {"start": "Dallas, TX"})
        self.assertEqual(resp.status_code, 400)
