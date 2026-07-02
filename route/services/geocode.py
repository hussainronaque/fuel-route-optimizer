"""Offline geocoding.

Resolves ``"City, ST"`` (or ``"lat,lon"``) strings to coordinates using a
bundled US-cities dataset, so the API needs *zero* external geocoding calls for
normal city inputs. Free-form addresses that miss here fall back to the ORS
geocoder (see ``services.ors``).
"""
from __future__ import annotations

import csv
import re
from functools import lru_cache
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
CITIES_CSV = DATA_DIR / "us_cities.csv"

# Full state/territory name -> USPS abbreviation (lets "Illinois" work like "IL").
STATE_NAME_TO_ABBR = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR",
    "california": "CA", "colorado": "CO", "connecticut": "CT", "delaware": "DE",
    "district of columbia": "DC", "florida": "FL", "georgia": "GA", "hawaii": "HI",
    "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
    "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD",
    "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS",
    "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
    "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI",
    "south carolina": "SC", "south dakota": "SD", "tennessee": "TN", "texas": "TX",
    "utah": "UT", "vermont": "VT", "virginia": "VA", "washington": "WA",
    "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
}
VALID_ABBRS = set(STATE_NAME_TO_ABBR.values())

_COORD_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$")


def normalize_city(name: str) -> str:
    """Lowercase, expand St./Ft., strip punctuation - matches the build step."""
    s = name.strip().lower()
    s = re.sub(r"\bst\.?\b", "saint", s)
    s = re.sub(r"\bft\.?\b", "fort", s)
    s = re.sub(r"[^a-z0-9 ]", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def resolve_state(token: str) -> str | None:
    """Accept a USPS abbreviation or a full state name; return the abbreviation."""
    t = token.strip()
    if t.upper() in VALID_ABBRS:
        return t.upper()
    return STATE_NAME_TO_ABBR.get(t.lower())


@lru_cache(maxsize=1)
def _city_index() -> dict[tuple[str, str], tuple[float, float]]:
    """(normalized_city, state_abbr) -> (lat, lon), loaded once and cached."""
    index: dict[tuple[str, str], tuple[float, float]] = {}
    with open(CITIES_CSV, encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            key = (normalize_city(row["CITY"]), row["STATE_CODE"].strip().upper())
            try:
                index[key] = (float(row["LATITUDE"]), float(row["LONGITUDE"]))
            except (KeyError, ValueError):
                continue
    return index


def lookup_city(city: str, state_abbr: str) -> tuple[float, float] | None:
    return _city_index().get((normalize_city(city), state_abbr.upper()))


def geocode_offline(text: str) -> tuple[float, float] | None:
    """Resolve a location string to ``(lat, lon)`` without any network call.

    Handles ``"lat,lon"`` pairs and ``"City, ST"`` / ``"City, State"``.
    Returns ``None`` when it can't (caller should fall back to ORS geocoding).
    """
    # 1) explicit "lat,lon"
    m = _COORD_RE.match(text)
    if m:
        lat, lon = float(m.group(1)), float(m.group(2))
        if -90 <= lat <= 90 and -180 <= lon <= 180:
            return lat, lon

    # 2) "City, ST" - last comma-separated token is the state
    if "," in text:
        head, _, tail = text.rpartition(",")
        state = resolve_state(tail)
        if state and head.strip():
            return lookup_city(head, state)
    return None
