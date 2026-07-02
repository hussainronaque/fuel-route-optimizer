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
* Refuelling rule (classic "gas station" optimization, fractional fills):
  at each stop, if a cheaper stop is reachable within range, buy just enough
  to get there; otherwise fill up and drive to the farthest reachable stop.
  This provably minimizes fuel spend for a fixed tank size.
* Total fuel burned = distance / MPG gallons. The first stop also covers the
  leg from the origin (you fill up shortly after departure).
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
BIN_MILES = 20.0       # collapse nearby stops (same exit) to the cheapest one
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


def _declutter(candidates):
    """Keep only the cheapest stop in each BIN_MILES slice of the route.

    Truck stops cluster at the same interstate exit; picking between three
    stations a few miles apart is noise. This collapses each bin to its cheapest
    option, which is what a driver would actually choose in that area.
    """
    best_per_bin: dict[int, dict] = {}
    for c in candidates:
        b = int(c["mile"] // BIN_MILES)
        if b not in best_per_bin or c["price"] < best_per_bin[b]["price"]:
            best_per_bin[b] = c
    return sorted(best_per_bin.values(), key=lambda c: c["mile"])


def _optimize_purchases(candidates, total_distance_miles):
    """Optimal fractional-refuel plan. Returns ``buys`` (miles of fuel bought at
    each candidate index) that minimize spend for the 500-mile tank.

    Standard "gas station" greedy: prefer the nearest cheaper stop in range
    (buy only enough to reach it); if none is cheaper, fill the tank and roll to
    the farthest reachable stop. Distances are tracked in miles of range.
    """
    D = total_distance_miles
    n = len(candidates)
    C = MAX_RANGE_MILES
    m0 = candidates[0]["mile"]
    if m0 > C:
        raise RouteError(
            f"nearest fuel stop is {m0:.0f} mi from the start, beyond the "
            f"{C:.0f} mi range."
        )

    buys = [0.0] * n
    i = 0
    tank = 0.0  # miles of fuel currently in the tank (start empty at first stop)
    guard = 0
    while candidates[i]["mile"] < D:
        guard += 1
        if guard > 100_000:  # pathological safety net
            raise RouteError("fuel optimization did not converge.")
        mile_i, price_i = candidates[i]["mile"], candidates[i]["price"]
        reach = mile_i + C

        # Scan stops within range: first strictly-cheaper one, and the farthest.
        cheaper, farthest = -1, i
        j = i + 1
        while j < n and candidates[j]["mile"] <= reach:
            if candidates[j]["price"] < price_i:
                cheaper = j
                break
            farthest = j
            j += 1

        if cheaper != -1:
            dist = candidates[cheaper]["mile"] - mile_i
            need = dist - tank
            if need > 0:
                buys[i] += need
                tank += need
            tank -= dist
            i = cheaper
            continue

        if reach >= D:  # destination in range and nothing cheaper - finish here
            need = (D - mile_i) - tank
            if need > 0:
                buys[i] += need
            break

        if farthest == i:  # can't move forward and can't finish
            raise RouteError(
                f"gap over {C:.0f} mi near mile {mile_i:.0f}; route not "
                f"coverable with the available stops."
            )
        # Nothing cheaper ahead: top off fully, roll to the farthest reachable.
        buys[i] += C - tank
        tank = C
        tank -= candidates[farthest]["mile"] - mile_i
        i = farthest

    return buys, m0


def _summarize(candidates, buys, m0, total_distance_miles):
    """Turn the purchase plan into the response payload (costs reconcile)."""
    fuel_stops = []
    total_cost = 0.0
    for idx, cand in enumerate(candidates):
        # The first stop also carries the origin -> first-stop leg.
        miles_bought = buys[idx] + (m0 if idx == 0 else 0.0)
        if miles_bought <= 1e-6:
            continue
        gallons = miles_bought / MPG
        leg_cost = gallons * cand["price"]
        total_cost += leg_cost
        fuel_stops.append({
            "name": cand["name"],
            "address": cand["address"],
            "city": cand["city"],
            "state": cand["state"],
            "price_per_gallon": round(cand["price"], 3),
            "mile_marker": round(cand["mile"], 1),
            "detour_miles": cand["detour_miles"],
            "gallons_bought": round(gallons, 2),
            "leg_cost_usd": round(leg_cost, 2),
            "coordinates": [round(cand["lon"], 5), round(cand["lat"], 5)],
        })
    return {
        "total_cost_usd": round(total_cost, 2),
        "total_gallons": round(total_distance_miles / MPG, 2),
        "fuel_stops": fuel_stops,
        "stops_count": len(fuel_stops),
    }


def plan_fuel_stops(geometry, total_distance_miles):
    """Full optimization: match stops to route, plan purchases, price the trip."""
    matched = _candidates_along_route(geometry, total_distance_miles)
    candidates = _declutter(matched)
    if not candidates:
        return {
            "total_cost_usd": 0.0,
            "total_gallons": round(total_distance_miles / MPG, 2),
            "fuel_stops": [],
            "stops_count": 0,
            "candidates_considered": 0,
            "note": "No truck stop found within the corridor for this route.",
        }
    buys, m0 = _optimize_purchases(candidates, total_distance_miles)
    result = _summarize(candidates, buys, m0, total_distance_miles)
    result["candidates_considered"] = len(matched)
    return result
