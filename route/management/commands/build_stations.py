"""Build the pre-geocoded station dataset.

Reads the raw OPIS fuel-price CSV, attaches a latitude/longitude to every
US truck stop via the offline city lookup, and writes ``route/data/stations.json``.
Run once (committed output means the server starts instantly and never geocodes
stations at request time):

    python manage.py build_stations
"""
from __future__ import annotations

import csv
import json
from pathlib import Path

from django.core.management.base import BaseCommand

from route.services.geocode import lookup_city

DATA_DIR = Path(__file__).resolve().parents[2] / "data"
FUEL_CSV = DATA_DIR / "fuel_prices.csv"
OUT_JSON = DATA_DIR / "stations.json"


class Command(BaseCommand):
    help = "Geocode the fuel-price CSV (offline) into route/data/stations.json"

    def handle(self, *args, **options):
        stations = []
        seen = set()
        total = matched = 0

        with open(FUEL_CSV, encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                total += 1
                try:
                    price = float(row["Retail Price"])
                except (KeyError, ValueError):
                    continue

                city, state = row["City"].strip(), row["State"].strip()
                coords = lookup_city(city, state)  # None for non-US / unknown
                if not coords:
                    continue
                matched += 1

                # Collapse exact duplicate rows (same stop + same price).
                dedup_key = (row["OPIS Truckstop ID"], round(price, 4))
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)

                lat, lon = coords
                stations.append({
                    "id": row["OPIS Truckstop ID"],
                    "name": row["Truckstop Name"].strip(),
                    "address": row["Address"].strip(),
                    "city": city,
                    "state": state,
                    "price": price,
                    "lat": lat,
                    "lon": lon,
                })

        OUT_JSON.write_text(json.dumps(stations), encoding="utf-8")
        pct = (matched / total * 100) if total else 0
        self.stdout.write(self.style.SUCCESS(
            f"Wrote {len(stations)} stations to {OUT_JSON.name} "
            f"({matched}/{total} rows geocoded, {pct:.1f}%; "
            f"{matched - len(stations)} duplicates collapsed)."
        ))
