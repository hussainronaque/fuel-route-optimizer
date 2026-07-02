"""HTTP layer: one endpoint that turns start/finish into a fuel plan + map."""
from __future__ import annotations

import json

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from .services import ors
from .services.fuel import RouteError, plan_fuel_stops
from .services.geocode import geocode_offline


def _resolve(text: str):
    """Location string -> (lat, lon, method, ors_calls).

    Tries the offline dataset first (0 calls); only falls back to the ORS
    geocoder when that misses, keeping external calls to a minimum.
    """
    coords = geocode_offline(text)
    if coords:
        return coords[0], coords[1], "offline", 0
    lat, lon = ors.geocode(text)  # may raise ORSError
    return lat, lon, "ors", 1


def _read_params(request):
    """Accept start/finish from a query string or a JSON body, with aliases."""
    if request.method == "POST" and request.body:
        try:
            data = json.loads(request.body)
        except json.JSONDecodeError:
            data = {}
    else:
        data = request.GET
    start = data.get("start") or data.get("from")
    finish = data.get("finish") or data.get("to") or data.get("destination")
    return start, finish


def _map_geojson(geometry, fuel_stops):
    """A single FeatureCollection: the route line + a marker per fuel stop."""
    features = [{
        "type": "Feature",
        "properties": {"kind": "route"},
        "geometry": {"type": "LineString", "coordinates": geometry},
    }]
    for i, stop in enumerate(fuel_stops, start=1):
        features.append({
            "type": "Feature",
            "properties": {
                "kind": "fuel_stop",
                "order": i,
                "name": stop["name"],
                "price_per_gallon": stop["price_per_gallon"],
                "mile_marker": stop["mile_marker"],
            },
            "geometry": {"type": "Point", "coordinates": stop["coordinates"]},
        })
    return {"type": "FeatureCollection", "features": features}


@csrf_exempt
@require_http_methods(["GET", "POST"])
def route_view(request):
    start_text, finish_text = _read_params(request)
    if not start_text or not finish_text:
        return JsonResponse(
            {"error": "Provide 'start' and 'finish' (city/state, address, or lat,lon)."},
            status=400,
        )

    try:
        s_lat, s_lon, s_method, s_calls = _resolve(start_text)
        f_lat, f_lon, f_method, f_calls = _resolve(finish_text)
    except ors.ORSError as exc:
        return JsonResponse({"error": str(exc)}, status=400)

    try:
        route = ors.directions((s_lat, s_lon), (f_lat, f_lon))
    except ors.ORSError as exc:
        return JsonResponse({"error": str(exc)}, status=502)

    try:
        fuel = plan_fuel_stops(route["geometry"], route["distance_miles"])
    except RouteError as exc:
        return JsonResponse({"error": str(exc)}, status=422)

    external_calls = s_calls + f_calls + 1  # geocoding fallbacks + 1 directions call
    return JsonResponse({
        "input": {"start": start_text, "finish": finish_text},
        "resolved": {
            "start": {"lat": s_lat, "lon": s_lon, "method": s_method},
            "finish": {"lat": f_lat, "lon": f_lon, "method": f_method},
        },
        "route": {
            "distance_miles": round(route["distance_miles"], 1),
            "duration_hours": round(route["duration_min"] / 60.0, 2),
            "external_api_calls": external_calls,
            "geometry": route["geometry"],
        },
        "fuel": fuel,
        "map": _map_geojson(route["geometry"], fuel["fuel_stops"]),
    })


def index(request):
    """Tiny usage hint at the root path."""
    return JsonResponse({
        "service": "fuel-route-optimizer",
        "usage": "GET /api/route/?start=Dallas,TX&finish=Chicago,IL",
        "assumptions": {"max_range_miles": 500, "mpg": 10},
    })
