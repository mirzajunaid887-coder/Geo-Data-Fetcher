import json
import math
import re
import threading
import time
from collections import OrderedDict, defaultdict
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import mapbox_vector_tile
import requests
from shapely.geometry import mapping, shape
from shapely.ops import linemerge, unary_union

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/130.0 Safari/537.36"),
}
SESSION = requests.Session()
SESSION.headers.update(HEADERS)

CITY_TILES_URL = "https://user.zoneomics.com/tiles/cities"
ZONE_TILES_URL = "https://user.zoneomics.com/tiles/zones"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
NOMINATIM_UA = "GeoDataFetcher/1.0 (zoning tile downloader)"

PATH_RE = re.compile(r"/zoning-maps/([a-z0-9-]+)/([a-z0-9-]+)", re.I)

DEFAULT_ZOOM = 15
MAX_TILES = 2000
TILE_WORKERS = 4  # Lowered to avoid rate-limiting (429 errors)

NOMINATIM_MIN_INTERVAL = 1.0
CITY_CACHE_MAX = 64
RESULT_CACHE_MAX = 2

_lock = threading.Lock()
_city_cache = OrderedDict()
_results = OrderedDict()
_key_locks = {}
_nominatim_lock = threading.Lock()
_last_nominatim = [0.0]

def _request(method, url, retries=3, timeout=60, **kw):
    last = None
    for attempt in range(retries):
        try:
            r = SESSION.request(method, url, timeout=timeout, **kw)
            if r.status_code in (429, 500, 502, 503, 504):
                raise requests.HTTPError(f"HTTP {r.status_code}", response=r)
            return r
        except requests.RequestException as exc:
            last = exc
            if attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"Zoneomics did not respond: {last}")

def _tile_xy(lon, lat, z):
    n = 2 ** z
    x = int((lon + 180.0) / 360.0 * n)
    y = int((1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n)
    return max(0, min(n - 1, x)), max(0, min(n - 1, y))

def _tiles(bbox, z):
    x0, y0 = _tile_xy(bbox[0], bbox[3], z)
    x1, y1 = _tile_xy(bbox[2], bbox[1], z)
    return [(x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)]

def _to_lonlat(coords, z, x, y, extent):
    if coords and isinstance(coords[0], (int, float)):
        n = 2 ** z
        lon = (x + coords[0] / extent) / n * 360.0 - 180.0
        lat = math.degrees(math.atan(math.sinh(
            math.pi * (1 - 2 * (y + coords[1] / extent) / n))))
        return [lon, lat]
    return [_to_lonlat(c, z, x, y, extent) for c in coords]

def _get_city_id_from_html(city_slug, state_slug):
    url = f"https://www.zoneomics.com/zoning-maps/{state_slug}/{city_slug}"
    try:
        r = _request("GET", url)
        if r.status_code == 200:
            # Look for city_id in the HTML payload
            m = re.search(r'city_id["\']?\s*[:=]\s*["\']?(\d+)', r.text, re.I)
            if m: return int(m.group(1))
            m = re.search(r'\\"cityId\\":(\d+)', r.text)
            if m: return int(m.group(1))
    except Exception:
        pass
    return None

def _get_city_id_from_tile(lon, lat):
    z = 15
    x, y = _tile_xy(lon, lat, z)
    try:
        r = _request("GET", f"{CITY_TILES_URL}?x={x}&y={y}&z={z}")
        if r.status_code != 200 or not r.content: return None
        data = mapbox_vector_tile.decode(r.content, default_options={"y_coord_down": True})
        for layer in data.values():
            for feature in layer.get("features", []):
                props = feature.get("properties") or {}
                for key in ("city_id", "id"):
                    if key in props and props[key] is not None:
                        return int(props[key])
    except Exception:
        pass
    return None

def _nominatim_bbox(city, state):
    with _nominatim_lock:
        wait = NOMINATIM_MIN_INTERVAL - (time.time() - _last_nominatim[0])
        if wait > 0:
            time.sleep(wait)
        _last_nominatim[0] = time.time()
        r = SESSION.get(NOMINATIM_URL, params={"city": city, "state": state, "country": "United States", "format": "json", "limit": 1}, headers={"User-Agent": NOMINATIM_UA})
    
    if r.status_code != 200 or not r.json():
        raise RuntimeError(f"Could not geocode '{city}, {state}'.")
    
    bb = r.json()[0].get("boundingbox") or []
    if len(bb) != 4:
        raise RuntimeError(f"No bounding box for '{city}, {state}'.")
    
    south, north, west, east = (float(v) for v in bb)
    pad_x = (east - west) * 0.02
    pad_y = (north - south) * 0.02
    return (west - pad_x, south - pad_y, east + pad_x, north + pad_y)

def _nominatim_point(city, state):
    with _nominatim_lock:
        wait = NOMINATIM_MIN_INTERVAL - (time.time() - _last_nominatim[0])
        if wait > 0:
            time.sleep(wait)
        _last_nominatim[0] = time.time()
        r = SESSION.get(NOMINATIM_URL, params={"city": city, "state": state, "country": "United States", "format": "json", "limit": 1}, headers={"User-Agent": NOMINATIM_UA})
    if r.status_code != 200 or not r.json():
        raise RuntimeError(f"Could not geocode '{city}, {state}'.")
    return float(r.json()[0]["lat"]), float(r.json()[0]["lon"])

def resolve(url_or_place):
    raw = str(url_or_place or "").strip()
    u = urlparse(raw if "://" in raw else "https://" + raw)
    m = PATH_RE.search(u.path)
    if not m:
        raise ValueError("Link does not look like a Zoneomics zoning-maps page.")
    state_slug, city_slug = m.group(1).lower(), m.group(2).lower()
    city = city_slug.replace("-", " ").title()
    state = state_slug.replace("-", " ").title()

    parts = [p for p in u.path.split("/") if p]
    lat = lon = None
    if len(parts) >= 2:
        try:
            lat = float(parts[-2])
            lon = float(parts[-1])
        except ValueError:
            pass

    cache_key = (state_slug, city_slug)
    with _lock:
        if cache_key in _city_cache:
            _city_cache.move_to_end(cache_key)
            return dict(_city_cache[cache_key])

    if lat is None or lon is None:
        lat, lon = _nominatim_point(city, state)

    # 1. Try HTML Scraping First (most reliable)
    city_id = _get_city_id_from_html(city_slug, state_slug)
    # 2. Fallback to tile endpoint if HTML fails
    if not city_id:
        city_id = _get_city_id_from_tile(lon, lat)
        
    if not city_id:
        raise RuntimeError("Could not find a Zoneomics city_id for this city.")

    bbox = _nominatim_bbox(city, state)

    info = {"city_id": city_id, "bbox": bbox, "city": city, "state": state}
    with _lock:
        _city_cache[cache_key] = info
        while len(_city_cache) > CITY_CACHE_MAX:
            _city_cache.popitem(last=False)
    return dict(info)

def _merge(geoms):
    shapes = []
    for g in geoms:
        try:
            s = shape(g)
            if s.geom_type in ("Polygon", "MultiPolygon") and not s.is_valid:
                s = s.buffer(0)
            if not s.is_empty:
                shapes.append(s)
        except Exception:
            pass
    if not shapes:
        return None
    merged = unary_union(shapes)
    if merged.geom_type in ("Polygon", "MultiPolygon"):
        merged = merged.buffer(0)
    elif merged.geom_type == "MultiLineString":
        merged = linemerge(merged)
    return mapping(merged)

def _get_zone_tile(z, x, y, city_id):
    try:
        r = _request("GET", ZONE_TILES_URL, params={"x": x, "y": y, "z": z, "city_id": city_id})
    except RuntimeError:
        return x, y, {}
    if r.status_code == 204 or not r.content:
        return x, y, {}
    if r.status_code >= 400:
        return x, y, {}
    try:
        return x, y, mapbox_vector_tile.decode(r.content, default_options={"y_coord_down": True})
    except Exception:
        return x, y, {}

def _download_city(bbox, z, city_id):
    by_type = defaultdict(list)
    tiles = _tiles(bbox, z)
    pieces = defaultdict(dict)
    
    print(f"  Fetching {len(tiles)} tiles at zoom {z}...", flush=True)
    
    with ThreadPoolExecutor(max_workers=TILE_WORKERS) as pool:
        for x, y, data in pool.map(lambda t: _get_zone_tile(z, t[0], t[1], city_id), tiles):
            for lname, layer in data.items():
                extent = layer.get("extent", 4096)
                for f in layer.get("features", []):
                    g = f.get("geometry")
                    if not g or "coordinates" not in g:
                        continue
                    props = dict(f.get("properties") or {})
                    
                    # ONLY stitch features if they have a strict unique parcel ID
                    key = None
                    for k in ("cartodb_id", "OBJECTID", "objectid"):
                        if k in props and props[k] is not None:
                            key = f"{k}:{props[k]}"
                            break
                    
                    geom = {
                        "type": g["type"],
                        "coordinates": _to_lonlat(g["coordinates"], z, x, y, extent),
                    }
                    
                    if key:
                        entry = pieces[lname].setdefault(key, {"props": props, "geoms": []})
                        entry["geoms"].append(geom)
                    else:
                        # No unique ID: keep separate, do not merge distinct polygons
                        gt = geom["type"]
                        if gt.startswith("Multi"): gt = gt[5:]
                        by_type[gt].append({
                            "type": "Feature",
                            "properties": props,
                            "geometry": geom
                        })
            
    # Merge only the ones that had a unique ID
    for bucket in pieces.values():
        for entry in bucket.values():
            geom = _merge(entry["geoms"])
            if geom:
                gt = geom["type"]
                if gt.startswith("Multi"): gt = gt[5:]
                by_type[gt].append({
                    "type": "Feature",
                    "properties": entry["props"],
                    "geometry": geom
                })
                
    print(f"  Found {sum(len(v) for v in by_type.values())} features.", flush=True)
    return dict(by_type)

def fetch_city_grouped(city_id, bbox):
    bbox = tuple(float(v) for v in bbox)
    z = DEFAULT_ZOOM
    while z > 12 and len(_tiles(bbox, z)) > MAX_TILES:
        z -= 1

    key = (city_id, z, bbox)
    with _lock:
        klock = _key_locks.setdefault(key, threading.Lock())
    with klock:
        with _lock:
            result = _results.get(key)
            if result is not None:
                _results.move_to_end(key)
        if result is None:
            result = _download_city(bbox, z, city_id)
            with _lock:
                _results[key] = result
                while len(_results) > RESULT_CACHE_MAX:
                    _results.popitem(last=False)

    return result, f"Rebuilt from Zoneomics map tiles at zoom {z}."