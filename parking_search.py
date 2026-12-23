import logging
import math
import os
import threading
import time

import requests

logger = logging.getLogger(__name__)

OVERPASS_URLS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
)
GOOGLE_PLACES_URL = "https://places.googleapis.com/v1/places:searchText"
GOOGLE_FIELD_MASK = "places.displayName,places.location,places.googleMapsUri"
USER_AGENT = "TruckHelperBot/1.0"
CACHE_TTL_SECONDS = 15 * 60
CACHE_MAX_ENTRIES = 200
DUPLICATE_DISTANCE_KM = 0.15

_cache = {}
_cache_lock = threading.Lock()


class ParkingSearchError(Exception):
    """No map source could answer, so the bot should say the service is down."""


def _distance_km(lat1, lon1, lat2, lon2):
    """Haversine distance in km."""
    r = 6371
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlmb = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlmb / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _osm_queries(lat, lon, radius):
    around = f"(around:{radius},{lat},{lon})"
    near = f"(around:{min(radius, 25000)},{lat},{lon})"
    return [
        "[out:json][timeout:20];("
        f'nwr["amenity"="parking"]["hgv"]{around};'
        f'nwr["amenity"="parking"]["capacity:hgv"]{around};'
        f'nwr["amenity"="parking"]["parking"="truck"]{around};'
        ");out center;",
        "[out:json][timeout:20];("
        f'nwr["highway"="rest_area"]{around};'
        f'nwr["highway"="services"]{around};'
        f'nwr["amenity"="fuel"]["hgv"="yes"]{around};'
        f'nwr["amenity"="fuel"]["hgv"="designated"]{around};'
        ");out center;",
        "[out:json][timeout:20];("
        f'nwr["amenity"="parking"]["capacity"~"^[5-9][0-9]|[1-9][0-9][0-9]"]{near};'
        f'nwr["tourism"="caravan_site"]{around};'
        ");out center;",
    ]


def _fetch_overpass(query):
    last_error = None
    for url in OVERPASS_URLS:
        try:
            response = requests.post(
                url, data={"data": query},
                headers={"User-Agent": USER_AGENT}, timeout=25)
            response.raise_for_status()
            return response.json().get("elements", [])
        except (requests.RequestException, ValueError) as e:
            last_error = e
            logger.warning("Overpass %s failed: %s", url, e)
    raise ParkingSearchError(f"Overpass unavailable: {last_error}")


def _osm_place(element):
    lat = element.get("lat")
    lon = element.get("lon")
    if lat is None or lon is None:
        center = element.get("center") or {}
        lat, lon = center.get("lat"), center.get("lon")
    if lat is None or lon is None:
        return None

    tags = element.get("tags", {})
    name = tags.get("name", "")
    if not name:
        if tags.get("highway") == "rest_area":
            name = "Зона отдыха"
        elif tags.get("highway") == "services":
            name = "Сервисная зона"
        elif tags.get("amenity") == "fuel":
            brand = tags.get("brand", tags.get("operator", ""))
            name = f"АЗС {brand}".strip() if brand else "АЗС"
        elif tags.get("tourism") == "caravan_site":
            name = "Кемпинг"
        else:
            name = "Парковка"

    amenities = {
        "shower": tags.get("shower") == "yes" or tags.get("hgv:shower") == "yes",
        "wc": tags.get("toilets") == "yes" or tags.get("hgv:toilets") == "yes" or tags.get("toilet") == "yes",
        "fuel": tags.get("amenity") == "fuel" or tags.get("fuel") == "yes",
        "restaurant": tags.get("restaurant") == "yes" or tags.get("food") == "yes" or tags.get("diner") == "yes",
    }
    return {
        "name": name,
        "latitude": lat,
        "longitude": lon,
        "amenities": amenities,
        "source": "OpenStreetMap",
        "maps_url": f"https://www.google.com/maps?q={lat},{lon}",
    }


def _osm_places(lat, lon, radius):
    found = {}
    queries = _osm_queries(lat, lon, radius)
    failures = 0
    for query in queries:
        try:
            elements = _fetch_overpass(query)
        except ParkingSearchError:
            failures += 1
            continue
        for element in elements:
            key = f"{element.get('type', '')}_{element.get('id', '')}"
            if key in found:
                continue
            place = _osm_place(element)
            if place:
                found[key] = place
    if failures == len(queries):
        raise ParkingSearchError("All OSM queries failed")
    return list(found.values())


def _google_places(lat, lon, radius):
    """Google Places text search. Returns [] when no API key is configured."""
    api_key = os.environ.get("GOOGLE_MAPS_API_KEY", "").strip()
    if not api_key:
        return []
    response = requests.post(
        GOOGLE_PLACES_URL,
        json={
            "textQuery": "truck parking",
            "languageCode": "ru",
            "maxResultCount": 20,
            "locationBias": {"circle": {
                "center": {"latitude": lat, "longitude": lon},
                "radius": float(min(radius, 50000)),
            }},
        },
        headers={"X-Goog-Api-Key": api_key, "X-Goog-FieldMask": GOOGLE_FIELD_MASK},
        timeout=15,
    )
    response.raise_for_status()
    places = []
    for item in response.json().get("places", []):
        loc = item.get("location") or {}
        plat, plon = loc.get("latitude"), loc.get("longitude")
        if plat is None or plon is None:
            continue
        places.append({
            "name": (item.get("displayName") or {}).get("text") or "Парковка",
            "latitude": plat,
            "longitude": plon,
            "amenities": {"shower": False, "wc": False, "fuel": False, "restaurant": False},
            "source": "Google Maps",
            "maps_url": item.get("googleMapsUri") or f"https://www.google.com/maps?q={plat},{plon}",
        })
    return places


def _store(key, now, places):
    with _cache_lock:
        if len(_cache) >= CACHE_MAX_ENTRIES:
            for old_key in [k for k, (ts, _) in _cache.items() if now - ts >= CACHE_TTL_SECONDS]:
                del _cache[old_key]
            if len(_cache) >= CACHE_MAX_ENTRIES:
                _cache.clear()
        _cache[key] = (now, places)


class ParkingSearch:
    def search_parking(self, latitude, longitude, radius=50000):
        """Nearest truck parkings from OpenStreetMap and Google Maps, sorted by straight-line distance."""
        cache_key = (round(latitude, 2), round(longitude, 2), radius)
        now = time.time()
        with _cache_lock:
            cached = _cache.get(cache_key)
        if cached and now - cached[0] < CACHE_TTL_SECONDS:
            return list(cached[1])

        osm, osm_ok = [], True
        try:
            osm = _osm_places(latitude, longitude, radius)
        except ParkingSearchError as e:
            osm_ok = False
            logger.warning("OSM parking search failed: %s", e)

        google, google_ok = [], True
        try:
            google = _google_places(latitude, longitude, radius)
        except requests.RequestException as e:
            google_ok = False
            logger.warning("Google Places search failed: %s", e)

        if not osm and not google and not (osm_ok and google_ok):
            raise ParkingSearchError("No map source answered")

        places = list(osm)
        for g in google:
            near_osm = any(
                _distance_km(g["latitude"], g["longitude"], p["latitude"], p["longitude"]) < DUPLICATE_DISTANCE_KM
                for p in osm)
            if not near_osm:
                places.append(g)

        for p in places:
            p["distance"] = _distance_km(latitude, longitude, p["latitude"], p["longitude"])
        places.sort(key=lambda p: p["distance"])

        # Only cache complete answers, so a temporary outage is not remembered.
        if osm_ok and google_ok:
            _store(cache_key, now, places)
        return list(places)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    results = ParkingSearch().search_parking(52.5200, 13.4050)
    print(f"Found {len(results)} results")
    for i, p in enumerate(results[:10], 1):
        print(f"{i}. {p['name']} — {p['distance']:.1f} км [{p['source']}]")
