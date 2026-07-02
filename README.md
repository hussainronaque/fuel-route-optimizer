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
   the polyline become candidates (vectorized nearest-point search with NumPy).
   A greedy rule then walks the route: **whenever the destination is more than
   one tank away, refuel at the cheapest stop reachable within the remaining
   range.** That always buys fuel at the cheapest station the vehicle can
   actually reach — the cost-effective choice — while respecting the 500-mile
   limit.

Total fuel burned is `distance / 10` gallons; each leg is priced at the stop
that fuels it (the initial leg to the first stop is priced at that stop).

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
    "total_cost_usd": 258.41,
    "total_gallons": 96.72,
    "initial_fill": { "gallons": 12.3, "price_per_gallon": 2.61, "cost_usd": 32.1, "note": "..." },
    "fuel_stops": [
      {
        "name": "PILOT TRAVEL CENTER #...", "city": "Big Cabin", "state": "OK",
        "price_per_gallon": 2.61, "mile_marker": 123.0, "detour_miles": 4.2,
        "gallons_bought": 30.0, "leg_cost_usd": 78.3, "coordinates": [-95.22, 36.53]
      }
    ],
    "stops_count": 2,
    "candidates_considered": 180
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
