"""Thin OpenRouteService client.

Only the two endpoints we need:
  * ``directions`` - ONE call per request; returns the driving polyline + distance.
  * ``geocode``    - fallback only, used when offline city lookup misses.
"""
from __future__ import annotations

import requests
from django.conf import settings

_BASE = "https://api.openrouteservice.org"
_METERS_PER_MILE = 1609.344
_TIMEOUT = 20  # seconds


class ORSError(RuntimeError):
    """Raised when OpenRouteService can't fulfil a request."""


def _api_key() -> str:
    key = getattr(settings, "ORS_API_KEY", "") or ""
    if not key:
        raise ORSError(
            "ORS_API_KEY is not set. Add it to your environment or .env file."
        )
    return key


def directions(start: tuple[float, float], end: tuple[float, float]) -> dict:
    """Driving route between two ``(lat, lon)`` points.

    Returns ``{"geometry": [[lon, lat], ...], "distance_miles": float,
    "duration_min": float}``. This is the single map/route API call per request.
    """
    (s_lat, s_lon), (e_lat, e_lon) = start, end
    url = f"{_BASE}/v2/directions/driving-car/geojson"
    body = {"coordinates": [[s_lon, s_lat], [e_lon, e_lat]]}
    headers = {"Authorization": _api_key(), "Content-Type": "application/json"}
    try:
        resp = requests.post(url, json=body, headers=headers, timeout=_TIMEOUT)
    except requests.RequestException as exc:
        raise ORSError(f"routing request failed: {exc}") from exc
    if resp.status_code != 200:
        raise ORSError(f"routing failed ({resp.status_code}): {resp.text[:200]}")

    feature = resp.json()["features"][0]
    summary = feature["properties"]["summary"]
    return {
        "geometry": feature["geometry"]["coordinates"],  # [[lon, lat], ...]
        "distance_miles": summary["distance"] / _METERS_PER_MILE,
        "duration_min": summary["duration"] / 60.0,
    }


def geocode(text: str) -> tuple[float, float]:
    """Geocode a free-form location via ORS (Pelias). Returns ``(lat, lon)``.

    Fallback path only - offline lookup handles the common ``City, ST`` case.
    """
    url = f"{_BASE}/geocode/search"
    params = {
        "api_key": _api_key(),
        "text": text,
        "boundary.country": "US",
        "size": 1,
    }
    try:
        resp = requests.get(url, params=params, timeout=_TIMEOUT)
    except requests.RequestException as exc:
        raise ORSError(f"geocoding request failed: {exc}") from exc
    if resp.status_code != 200:
        raise ORSError(f"geocoding failed ({resp.status_code}): {resp.text[:200]}")

    features = resp.json().get("features") or []
    if not features:
        raise ORSError(f"could not geocode location: {text!r}")
    lon, lat = features[0]["geometry"]["coordinates"]
    return lat, lon
