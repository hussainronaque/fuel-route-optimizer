# Fuel Route Optimizer

A Django API that, given a **start** and **finish** in the USA, returns:

- the **driving route** (as GeoJSON you can drop straight onto a map),
- the **optimal, cost-effective truck stops** to fuel up along the way, and
- the **total fuel spend** for the trip.

Vehicle assumptions (from the brief): **500-mile** max range and **10 MPG**, so
long routes get multiple fuel-ups.

---

## How it works (and why it's fast)

The expensive part of a problem like this is usually geocoding ~8,000 truck
stops and repeatedly calling a routing API. This design avoids both:

1. **Stations are geocoded once, offline.** `python manage.py build_stations`
   attaches a latitude/longitude to every US truck stop in the OPIS price list
   using a bundled US-cities dataset, and writes `route/data/stations.json`.
   That file is committed, so the server starts instantly and **never geocodes
   stations at request time.**

2. **One routing call per request.** For a normal `City, ST` input, the start
   and finish are resolved from the same offline dataset (0 external calls), so
   the only outbound call is the single OpenRouteService *directions* call that
   returns the route polyline + distance. Every response reports its own
   `external_api_calls` count so you can see this.
   *(If an input isn't a recognizable US city, it falls back to the ORS
   geocoder — at most one extra call each, still within the "2-3 acceptable"
   bound.)*

3. **Optimization is pure local computation.** Truck stops within ~25 miles of
   the polyline become candidates (vectorized nearest-point search with NumPy),
   then nearby stops at the same exit are collapsed to the cheapest one. The
   classic **"gas station" fractional-refuel algorithm** then walks the route:
   at each stop, if a cheaper stop is reachable within range, buy just enough to
   get there; otherwise fill the tank and roll to the farthest reachable stop.
   This provably **minimizes total fuel spend** for the 500-mile tank.

Total fuel burned is `distance / 10` gallons. The first stop also covers the
short leg from the origin (you fill up shortly after departure).

---

## Setup

Requires Python 3.11+.

```bash
git clone <your-repo-url>
cd fuel-route-optimizer

python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env                 # then paste your ORS key into .env
python manage.py migrate             # sets up Django's default tables
python manage.py build_stations      # builds route/data/stations.json (already committed)
python manage.py runserver
```

Get a free OpenRouteService key at <https://openrouteservice.org/dev/#/signup>
("Request a token") and put it in `.env`:

```
ORS_API_KEY=your-key-here
```

---

## API

### `GET /api/route/`

| Param    | Required | Example        | Notes                                   |
|----------|----------|----------------|-----------------------------------------|
| `start`  | yes      | `Dallas, TX`   | `City, ST`, full state name, or `lat,lon`|
| `finish` | yes      | `Chicago, IL`  | same formats (aliases: `from`/`to`)     |

Also accepts a JSON body on `POST` (`{"start": "...", "finish": "..."}`).

**Example**

```bash
curl "http://127.0.0.1:8000/api/route/?start=Dallas,TX&finish=Chicago,IL"
```

**Response (shape)**

```jsonc
{
  "input":    { "start": "Dallas,TX", "finish": "Chicago,IL" },
  "resolved": { "start": { "lat": 32.78, "lon": -96.80, "method": "offline" }, "finish": { ... } },
  "route": {
    "distance_miles": 967.2,
    "duration_hours": 14.3,
    "external_api_calls": 1,          // proof of the single routing call
    "geometry": [[-96.80, 32.78], ...]
  },
  "fuel": {
    "total_cost_usd": 275.89,
    "total_gallons": 96.96,
    "fuel_stops": [
      {
        "name": "One9 #1248", "address": "...", "city": "Wilmer", "state": "TX",
        "price_per_gallon": 2.756, "mile_marker": 7.4, "detour_miles": 13.6,
        "gallons_bought": 50.74, "leg_cost_usd": 139.84, "coordinates": [-96.68, 32.59]
      }
      // ... more stops
    ],
    "stops_count": 4,
    "candidates_considered": 523
  },
  "map": { "type": "FeatureCollection", "features": [ /* route line + a point per stop */ ] }
}
```

The `map` field is standard GeoJSON — paste it into <https://geojson.io> to see
the route and the fuel-stop markers.

### `GET /`
Health/usage hint.

---

## Tests

```bash
python manage.py test
```

Covers offline geocoding, the greedy stop selection + cost reconciliation,
corridor matching against the real dataset, and the full HTTP endpoint (with the
ORS call mocked, so no key or network is needed to run the suite).

---

## Project layout

```
config/                 Django project (settings, urls)
route/
  services/
    geocode.py          offline City,ST -> lat/lon
    ors.py              OpenRouteService client (directions + geocode fallback)
    fuel.py             corridor matching + greedy optimizer + cost model
  management/commands/
    build_stations.py   one-time: geocode the OPIS CSV -> stations.json
  data/
    fuel_prices.csv     source price list (OPIS)
    us_cities.csv       offline geocoding dataset
    stations.json       generated, pre-geocoded stations (committed)
  views.py              the /api/route/ endpoint
  tests.py
```

## Notes & assumptions

- Truck-stop coordinates are **city-level** (the source list has no lat/lon),
  which is why a ~25-mile corridor is used and a small `detour_miles` is
  reported per stop. This keeps the whole thing dependency-light and offline.
- Non-US rows in the price list (a handful of Canadian stops) are dropped during
  `build_stations`, matching the "both within the USA" requirement.
- `us_cities.csv` is from the public
  [kelvins/US-Cities-Database](https://github.com/kelvins/US-Cities-Database).
```
