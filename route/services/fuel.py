"""Fuel-stop optimizer.

Given a route polyline (from ORS) and the bundled, pre-geocoded truck-stop
dataset, pick cost-effective fuel stops that respect the vehicle's range and
report the total fuel spend. All of this is local - no network calls.

Model / assumptions
-------------------
* Vehicle: MAX_RANGE_MILES range on a full tank, MPG miles per gallon.
* A truck stop is "on the route" if its (city-level) coordinate is within
  CORRIDOR_MILES of the driven polyline. Its position along the trip is the
  cumulative distance to the nearest polyline vertex.
* Greedy rule: start on a full tank; whenever the destination is farther than
  one tank away, refuel at the CHEAPEST stop reachable within the remaining
  range. Repeat. This always refuels at the cheapest station the vehicle can
  actually reach - the cost-effective choice.
* Total fuel burned = distance / MPG gallons. Each leg is priced at the stop
  that fuels it; the initial leg to the first stop is priced at that stop.
"""
from __future__ import annotations

import json
import math
from functools import lru_cache
from pathlib import Path

import numpy as np

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
STATIONS_JSON = DATA_DIR / "stations.json"

MAX_RANGE_MILES = 500.0
MPG = 10.0
CORRIDOR_MILES = 25.0  # how far off the polyline a stop may sit (city-level coords)
_EARTH_RADIUS_MILES = 3958.7613


class RouteError(RuntimeError):
    """Raised when no valid fuel plan exists for the route."""


@lru_cache(maxsize=1)
def _stations() -> dict:
    """Load pre-geocoded stations once as parallel numpy arrays."""
    if not STATIONS_JSON.exists():
        raise RouteError(
            "stations.json missing - run `python manage.py build_stations` first."
        )
    with open(STATIONS_JSON, encoding="utf-8") as fh:
        rows = json.load(fh)
    return {
        "rows": rows,
        "lat": np.array([r["lat"] for r in rows], dtype=float),
        "lon": np.array([r["lon"] for r in rows], dtype=float),
        "price": np.array([r["price"] for r in rows], dtype=float),
    }


def _haversine_miles(lat1, lon1, lat2, lon2):
    """Vectorized great-circle distance in miles (numpy-broadcastable)."""
    lat1, lon1, lat2, lon2 = map(np.radians, (lat1, lon1, lat2, lon2))
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    a = np.sin(dlat / 2) ** 2 + np.cos(lat1) * np.cos(lat2) * np.sin(dlon / 2) ** 2
    return 2 * _EARTH_RADIUS_MILES * np.arcsin(np.sqrt(a))


def _cumulative_miles(lat: np.ndarray, lon: np.ndarray) -> np.ndarray:
    """Cumulative distance along an ordered polyline, one value per vertex."""
    seg = _haversine_miles(lat[:-1], lon[:-1], lat[1:], lon[1:])
    return np.concatenate([[0.0], np.cumsum(seg)])


def _candidates_along_route(geometry, total_distance_miles):
    """Truck stops within the corridor, each tagged with its mile marker.

    Returns a list of dicts sorted by ``mile``. Uses a bounding-box prefilter,
    then a vectorized nearest-vertex search, so it stays fast on 7k+ stops.
    """
    coords = np.asarray(geometry, dtype=float)  # [[lon, lat], ...]
    r_lon, r_lat = coords[:, 0], coords[:, 1]

    # Cumulative distance per vertex, rescaled so the end equals ORS's reported
    # driving distance (our haversine sum slightly under-counts road curvature).
    cum = _cumulative_miles(r_lat, r_lon)
    if cum[-1] > 0:
        cum = cum * (total_distance_miles / cum[-1])

    # Downsample the polyline for matching (keeps memory + time low); mile
    # markers stay accurate to within a sample spacing.
    step = max(1, len(coords) // 1500)
    s_lon, s_lat, s_cum = r_lon[::step], r_lat[::step], cum[::step]

    st = _stations()
    lat, lon, price, rows = st["lat"], st["lon"], st["price"], st["rows"]

    # Bounding-box prefilter (~CORRIDOR_MILES padding in degrees).
    pad = CORRIDOR_MILES / 69.0
    box = (
        (lat >= r_lat.min() - pad) & (lat <= r_lat.max() + pad)
        & (lon >= r_lon.min() - pad) & (lon <= r_lon.max() + pad)
    )
    idx = np.nonzero(box)[0]
    if idx.size == 0:
        return []

    # Nearest polyline vertex for each surviving stop (vectorized distance grid).
    dist = _haversine_miles(
        lat[idx][:, None], lon[idx][:, None], s_lat[None, :], s_lon[None, :]
    )
    nearest = dist.argmin(axis=1)
    off_route = dist[np.arange(idx.size), nearest]

    keep = off_route <= CORRIDOR_MILES
    candidates = []
    for local_i, station_i in enumerate(idx[keep]):
        v = nearest[keep][local_i]
        row = rows[station_i]
        candidates.append({
            **row,
            "mile": float(s_cum[v]),
            "detour_miles": round(float(off_route[keep][local_i]), 1),
        })
    candidates.sort(key=lambda c: c["mile"])
    return candidates


def _select_stops(candidates, total_distance_miles):
    """Greedy: always refuel at the cheapest stop reachable within range."""
    D = total_distance_miles
    stops = []
    pos = 0.0
    guard = 0
    while D - pos > MAX_RANGE_MILES:
        window = [c for c in candidates if pos < c["mile"] <= pos + MAX_RANGE_MILES]
        if not window:
            raise RouteError(
                f"no fuel stop within {MAX_RANGE_MILES:.0f} mi near mile "
                f"{pos:.0f} - route not coverable with the available stations."
            )
        choice = min(window, key=lambda c: (c["price"], -c["mile"]))
        stops.append(choice)
        pos = choice["mile"]
        guard += 1
        if guard > 10_000:  # pathological safety net
            raise RouteError("stop selection did not converge.")

    if not stops:
        # Trip fits in one tank: still recommend the single cheapest reachable
        # fill so we can report a real, cost-effective spend.
        window = [c for c in candidates if c["mile"] <= min(MAX_RANGE_MILES, D)]
        if window:
            stops.append(min(window, key=lambda c: c["price"]))
    return stops


def _summarize(stops, total_distance_miles):
    """Price each leg and build the response payload."""
    D = total_distance_miles
    total_gallons = D / MPG

    if not stops:
        return {
            "total_cost_usd": 0.0,
            "total_gallons": round(total_gallons, 2),
            "initial_fill": None,
            "fuel_stops": [],
            "note": "No truck stop found within the corridor for this route.",
        }

    miles = [s["mile"] for s in stops]
    prices = [s["price"] for s in stops]

    # Initial leg (origin -> first stop), priced at the first stop.
    initial_gallons = miles[0] / MPG
    initial_cost = initial_gallons * prices[0]

    fuel_stops = []
    total_cost = initial_cost
    for i, s in enumerate(stops):
        upper = miles[i + 1] if i + 1 < len(stops) else D
        gallons = max(0.0, (upper - miles[i]) / MPG)
        leg_cost = gallons * prices[i]
        total_cost += leg_cost
        fuel_stops.append({
            "name": s["name"],
            "address": s["address"],
            "city": s["city"],
            "state": s["state"],
            "price_per_gallon": round(s["price"], 3),
            "mile_marker": round(s["mile"], 1),
            "detour_miles": s["detour_miles"],
            "gallons_bought": round(gallons, 2),
            "leg_cost_usd": round(leg_cost, 2),
            "coordinates": [round(s["lon"], 5), round(s["lat"], 5)],
        })

    return {
        "total_cost_usd": round(total_cost, 2),
        "total_gallons": round(total_gallons, 2),
        "initial_fill": {
            "note": "fuel to reach the first stop, priced at the first stop",
            "gallons": round(initial_gallons, 2),
            "price_per_gallon": round(prices[0], 3),
            "cost_usd": round(initial_cost, 2),
        },
        "fuel_stops": fuel_stops,
    }


def plan_fuel_stops(geometry, total_distance_miles):
    """Full optimization: match stops to route, pick stops, price the trip."""
    candidates = _candidates_along_route(geometry, total_distance_miles)
    stops = _select_stops(candidates, total_distance_miles)
    result = _summarize(stops, total_distance_miles)
    result["stops_count"] = len(stops)
    result["candidates_considered"] = len(candidates)
    return result
