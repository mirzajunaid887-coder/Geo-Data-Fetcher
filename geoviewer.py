"""GeoViewer (geoviewer.io) planning layers.

GeoViewer maps draw their layers from Mapbox vector tilesets. Which tilesets belong to which
city comes from GeoViewer's private API (sign-in required), so each city is set up ONCE in
geoviewer_cities.json with its tileset ids. After that, pasting the city link
(https://<city>.geoviewer.io/) is enough: the public Mapbox token is read from the city's page.

Only planning layers are offered (zoning, overlays, specific plans, general plan, land use,
housing overlays). Utility layers in the same tilesets (water, sewer, storm) are never listed
or downloaded. Tiles are fetched only inside the city's own area.

Shapes are rebuilt from map tiles at the tileset's full detail and joined across tile edges
using the feature id (GVUNIQUEID / ESOBJECTID / OBJECTID).
"""
import gzip
import hashlib
import json
import math
import os
import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urljoin, urlparse, parse_qs

import mapbox_vector_tile
import requests
from shapely.geometry import mapping, shape
from shapely.ops import unary_union

MAPBOX = "https://api.mapbox.com/v4"
HEADERS = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")}
SESSION = requests.Session()
SESSION.headers.update(HEADERS)

PLANNING_RE = re.compile(r"zon|overlay|specific.?plan|general.?plan|land.?use|rhod|housing|(^|_)spa(_?land|_?use|_?plan|$)", re.I)
# layers that carry zoning, including specific-plan land use that replaces zoning in plan areas
ZONING_LIKE_RE = re.compile(r"zon|specific.?plan|(^|_)spa(_?land|_?use|_?plan|$)", re.I)
TILESET_RE = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
CITY_RE = re.compile(r"([a-z0-9-]+)\.geoviewer\.io")
TOKEN_RE = re.compile(r"pk\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
CITIES_FILE = Path(__file__).with_name("geoviewer_cities.json")
MAX_ZOOM = 16
MAX_TILES = 1500
ID_FIELDS = ("GVUNIQUEID", "ESOBJECTID", "OBJECTID", "OBJECTID_1", "FID")

# Built-in cities (also work if the JSON file is missing from a deployment).
DEFAULT_CITIES = {
    "elmonte": {"name": "El Monte, CA",
                "tilesets": ["arethasamuel.0vhkxg1a", "arethasamuel.e7d25b44_GV10_prod"]},
}

_lock = threading.Lock()
_tokens = {}                     # slug -> (token, time)
_tileset_info = {}               # tileset -> info json
_tiles = OrderedDict()           # (tileset, z, x, y) -> raw bytes (recent tiles, shared by layers)
TILE_CACHE_MAX = 1600


# --------------------------------------------------------------------------
# Cities
# --------------------------------------------------------------------------
def load_cities():
    """Cities set up so far: built-in list, geoviewer_cities.json, and the GEOVIEWER_CITIES env var."""
    cities = dict(DEFAULT_CITIES)
    try:
        cities.update(json.loads(CITIES_FILE.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    try:
        cities.update(json.loads(os.environ.get("GEOVIEWER_CITIES") or "{}"))
    except ValueError:
        pass
    clean = {}
    for slug, cfg in cities.items():
        if slug.startswith("_") or not isinstance(cfg, dict):
            continue
        ids = [t for t in cfg.get("tilesets", []) if TILESET_RE.fullmatch(t) and not t.startswith("mapbox.")]
        if ids:
            clean[slug.lower()] = {"name": cfg.get("name") or slug, "tilesets": ids}
    return clean


def city_from_link(link):
    host = urlparse(link.strip()).netloc.lower()
    m = CITY_RE.fullmatch(host)
    if not m or m.group(1) in ("www", "api"):
        raise ValueError("Please paste a GeoViewer city link, e.g. https://elmonte.geoviewer.io/")
    return m.group(1)


def parse_mapbox_link(link):
    """Any api.mapbox.com/v4 request copied from F12 -> (tileset ids, token).
    Works with the '.json' request and with tile requests ending in /z/x/y.vector.pbf (or .mvt)."""
    u = urlparse(link.strip())
    path = re.sub(r"/\d+/\d+/\d+(@2x)?\.(vector\.pbf|pbf|mvt|png|jpg|webp)$", "", u.path)
    path = re.sub(r"\.json$", "", path)
    if u.netloc.lower() != "api.mapbox.com" or not path.startswith("/v4/"):
        raise ValueError("Paste an api.mapbox.com/v4/... request copied from F12 > Network.")
    ids = [t for t in path[4:].split(",") if TILESET_RE.fullmatch(t) and not t.startswith("mapbox.")]
    token = (parse_qs(u.query).get("access_token") or [""])[0]
    if not ids or not TOKEN_RE.fullmatch(token):
        raise ValueError("That link has no tileset ids or no public (pk.) token.")
    return ids, token


def get_token(slug):
    """Public Mapbox token from the city's own page (REACT_APP_MAPBOX_PUBLIC_TOKEN)."""
    with _lock:
        hit = _tokens.get(slug)
        if hit and time.time() - hit[1] < 3600:
            return hit[0]
    page = f"https://{slug}.geoviewer.io/"
    r = SESSION.get(page, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"GeoViewer page not found for '{slug}'.")
    scripts = re.findall(r'src="([^"]*static/js/main[^"]*\.js)"', r.text) or \
        re.findall(r'src="([^"]+\.js)"', r.text)
    for src in scripts[:6]:
        js = SESSION.get(urljoin(page, src), timeout=60).text
        m = re.search(r'REACT_APP_MAPBOX_PUBLIC_TOKEN:"(pk\.[^"]+)"', js)
        if m:
            with _lock:
                _tokens[slug] = (m.group(1), time.time())
            return m.group(1)
    raise RuntimeError("Could not find the public map token on the GeoViewer page.")


# --------------------------------------------------------------------------
# Tilesets and layers
# --------------------------------------------------------------------------
def _get_json(url):
    last = None
    for attempt in range(3):
        try:
            r = SESSION.get(url, timeout=60)
            if r.status_code in (401, 403):
                raise RuntimeError("The map token was refused by Mapbox.")
            r.raise_for_status()
            return r.json()
        except (requests.RequestException, ValueError) as exc:
            last = exc
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"Mapbox did not respond: {last}")


def tileset_info(tileset, token):
    with _lock:
        if tileset in _tileset_info:
            return _tileset_info[tileset]
    info = _get_json(f"{MAPBOX}/{tileset}.json?secure&access_token={token}")
    with _lock:
        _tileset_info[tileset] = info
    return info


def city_bbox(tilesets, token):
    """Starting area for the search: the smallest city-sized tileset bounds (some tilesets claim
    the whole world or a whole region). The download grows outward from here if data continues."""
    boxes = []
    for t in tilesets:
        b = tileset_info(t, token).get("bounds") or []
        if len(b) == 4 and 0 < (b[2] - b[0]) < 5 and 0 < (b[3] - b[1]) < 5:
            boxes.append(b)
    if not boxes:
        raise RuntimeError("Could not work out the city's area from its tilesets.")
    return min(boxes, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))


def planning_layers(tilesets, token):
    """Planning layers in the city's tilesets: [{name, tileset, fields}]."""
    out = []
    for t in tilesets:
        for v in tileset_info(t, token).get("vector_layers") or []:
            name = v.get("id") or ""
            if PLANNING_RE.search(name):
                out.append({"name": name, "tileset": t, "fields": list((v.get("fields") or {}).keys())})
    return out


# --------------------------------------------------------------------------
# Tiles -> features
# --------------------------------------------------------------------------
def _tile_range(bbox, z):
    n = 2 ** z

    def x_of(lon):
        return int((lon + 180) / 360 * n)

    def y_of(lat):
        r = math.radians(max(min(lat, 85.0511), -85.0511))
        return int((1 - math.log(math.tan(r) + 1 / math.cos(r)) / math.pi) / 2 * n)

    return x_of(bbox[0]), x_of(bbox[2]), y_of(bbox[3]), y_of(bbox[1])


def _get_tile(tileset, z, x, y, token):
    key = (tileset, z, x, y)
    with _lock:
        if key in _tiles:
            _tiles.move_to_end(key)
            return _tiles[key]
    data, last = None, None
    for attempt in range(3):
        try:
            r = SESSION.get(f"{MAPBOX}/{tileset}/{z}/{x}/{y}.vector.pbf?access_token={token}", timeout=60)
            if r.status_code == 404:
                data = b""
                break
            r.raise_for_status()
            data = r.content
            break
        except requests.RequestException as exc:
            last = exc
            time.sleep(1.5 * (attempt + 1))
    if data is None:
        raise RuntimeError(f"Tile {z}/{x}/{y} failed: {last}")
    if data[:2] == b"\x1f\x8b":
        data = gzip.decompress(data)
    with _lock:
        _tiles[key] = data
        while len(_tiles) > TILE_CACHE_MAX:
            _tiles.popitem(last=False)
    return data


def _to_lonlat(coords, z, x, y, extent):
    if coords and isinstance(coords[0], (int, float)):
        n = 2 ** z
        xf = (x + coords[0] / extent) / n
        yf = (y + 1 - coords[1] / extent) / n          # decoded tile y points up
        lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * yf))))
        return [xf * 360 - 180, lat]
    return [_to_lonlat(c, z, x, y, extent) for c in coords]


def _feature_key(props):
    for f in ID_FIELDS:
        if props.get(f) not in (None, ""):
            return f"{f}:{props[f]}"
    return "p:" + hashlib.md5(json.dumps(props, sort_keys=True, default=str).encode()).hexdigest()


MAX_CHECK = 4000         # safety cap on tiles looked at for one layer


def _layer_in_tile(tileset, layer_name, z, x, y, token):
    data = _get_tile(tileset, z, x, y, token)
    if not data:
        return None
    layer = mapbox_vector_tile.decode(data).get(layer_name)
    return layer if layer and layer.get("features") else None


def _scan(tileset, layer_name, bbox, token, z):
    """Every tile at full detail that contains the layer. Starts from the city's area (plus a margin)
    and keeps adding a ring of tiles on any side where data still touches the edge, so the whole
    layer is found even if it is larger than the area the tileset reports. Works at full detail only,
    because coarser tiles may leave out small features."""
    x0, x1, y0, y1 = _tile_range(bbox, z)
    x0, x1, y0, y1 = x0 - 2, x1 + 2, y0 - 2, y1 + 2
    checked, found = {}, set()

    def check(tiles):
        todo = [t for t in tiles if t not in checked]
        with ThreadPoolExecutor(max_workers=24) as pool:
            res = list(pool.map(lambda t: _layer_in_tile(tileset, layer_name, z, t[0], t[1], token) is not None, todo))
        for t, ok in zip(todo, res):
            checked[t] = ok
            if ok:
                found.add(t)

    while True:
        check([(x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)])
        grow = [any(checked.get((x0, y)) for y in range(y0, y1 + 1)),
                any(checked.get((x1, y)) for y in range(y0, y1 + 1)),
                any(checked.get((x, y0)) for x in range(x0, x1 + 1)),
                any(checked.get((x, y1)) for x in range(x0, x1 + 1))]
        if not any(grow):
            return found, True
        if (x1 - x0 + 3) * (y1 - y0 + 3) > MAX_CHECK:
            return found, False
        x0, x1 = x0 - grow[0], x1 + grow[1]
        y0, y1 = y0 - grow[2], y1 + grow[3]


def fetch_layer(tileset, layer_name, bbox, token):
    """Download every feature of one planning layer. Returns (features, note)."""
    if not PLANNING_RE.search(layer_name):
        raise RuntimeError("Only planning layers can be downloaded from GeoViewer.")
    info = tileset_info(tileset, token)
    z = min(int(info.get("maxzoom") or MAX_ZOOM), MAX_ZOOM)
    while z > 10:                                     # a very large city: one level coarser
        x0, x1, y0, y1 = _tile_range(bbox, z)
        if (x1 - x0 + 5) * (y1 - y0 + 5) <= MAX_CHECK // 2:
            break
        z -= 1
    level, complete = _scan(tileset, layer_name, bbox, token, z)
    if not level:
        return [], "This layer has no data in the city's area."

    # 3. collect the pieces from the final tiles and join them by feature id
    pieces = {}
    for x, y in level:
        layer = _layer_in_tile(tileset, layer_name, z, x, y, token)
        if not layer:
            continue
        extent = layer.get("extent", 4096)
        for f in layer.get("features", []):
            g = f.get("geometry")
            if not g or "coordinates" not in g:
                continue
            props = dict(f.get("properties") or {})
            geom = {"type": g["type"], "coordinates": _to_lonlat(g["coordinates"], z, x, y, extent)}
            entry = pieces.setdefault(_feature_key(props), {"props": props, "geoms": []})
            entry["geoms"].append(geom)

    features = []
    for entry in pieces.values():
        shapes = []
        for g in entry["geoms"]:
            try:
                s = shape(g)
                if s.geom_type in ("Polygon", "MultiPolygon") and not s.is_valid:
                    s = s.buffer(0)
                if not s.is_empty:
                    shapes.append(s)
            except Exception:
                pass
        if not shapes:
            continue
        merged = unary_union(shapes)
        if merged.geom_type in ("Polygon", "MultiPolygon"):
            merged = merged.buffer(0)
        features.append({"type": "Feature", "properties": entry["props"], "geometry": mapping(merged)})

    metres = 40075016 * math.cos(math.radians((bbox[1] + bbox[3]) / 2)) / (2 ** z) / 4096
    note = (f"Rebuilt from {len(level)} map tiles at zoom {z} (about {metres:.2f} m precision). "
            "Shapes come from display tiles, not the city's original GIS files.")
    if not complete:
        note += " Warning: the layer is very large and was cut at the search limit; it may be incomplete."
    return features, note
