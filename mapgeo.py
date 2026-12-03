"""MapGeo (<town>.mapgeo.io) layer logic.

Input: any MapGeo map link, e.g.
    https://quincyma.mapgeo.io/datasets/properties?...&themes=["zoning"]
The site's configuration (/api/config/datasets/<dataset>) lists every map theme. Themes drawn
from MapGeo's CARTO server (mapstudio.mapgeo.io) are vector data: each one is a "named map"
with one or more data tables. Their SQL API is closed, but the map's vector tiles (MVT) carry
the full geometry and every attribute, so a layer is rebuilt from all tiles covering the
town and the tile-clipped pieces are joined again by cartodb_id.

Themes that are only pictures (aerial photos, some flood maps: types LRC / GOOGLE / WMS) have
no data behind them; they are counted in the notes but cannot be downloaded.

Only *.mapgeo.io hosts are ever queried, and only named maps listed in that site's own
configuration, inside the site's own map extent.
"""
import json
import math
import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse, parse_qs, unquote

import mapbox_vector_tile
import requests
from shapely.geometry import mapping, shape
from shapely.ops import linemerge, unary_union

HEADERS = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")}
SESSION = requests.Session()
SESSION.headers.update(HEADERS)

SITE_RE = re.compile(r"([a-z0-9-]+)\.mapgeo\.io")
SLUG_RE = re.compile(r"[A-Za-z0-9_-]+")
TEMPLATE_RE = re.compile(r"tpl_[A-Za-z0-9_]+")
ZONING_RE = re.compile(r"zoning", re.I)
DEFAULT_ZOOM = 15          # about 0.3 m precision; zoom 13 drops small features
MAX_TILES = 600            # per named map; very large towns drop one zoom level

_lock = threading.Lock()
_configs = {}              # (site, dataset) -> (time, dataset config)
_viz = {}                  # viz url -> viz json
_results = OrderedDict()   # (maps_api, template, z, bbox) -> {"layerN": [features]}
_key_locks = {}            # one download per named map at a time (layers are fetched in parallel)
RESULT_CACHE_MAX = 3
CONFIG_TTL = 600


def _request(method, url, retries=3, **kw):
    kw.setdefault("timeout", 60)
    last = None
    for attempt in range(retries):
        try:
            r = SESSION.request(method, url, **kw)
            if r.status_code in (429, 500, 502, 503, 504):
                raise requests.HTTPError(f"HTTP {r.status_code}", response=r)
            return r
        except requests.RequestException as exc:
            last = exc
            if attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"MapGeo did not respond: {last}")


def _get_json(url):
    r = _request("GET", url)
    if r.status_code == 404:
        raise RuntimeError("MapGeo page not found. Check the link.")
    r.raise_for_status()
    try:
        return r.json()
    except ValueError:
        raise RuntimeError("MapGeo returned an unexpected answer.")


# --------------------------------------------------------------------------
# Link and configuration
# --------------------------------------------------------------------------
def parse_link(link):
    """Return (site, dataset, preselected_theme_ids) from a MapGeo link."""
    link = link.strip()
    if "://" not in link:
        link = "https://" + link
    u = urlparse(link)
    m = SITE_RE.fullmatch(u.netloc.lower())
    if not m or m.group(1) in ("www", "help", "mapstudio", "api"):
        raise ValueError("Please paste a MapGeo map link, e.g. https://quincyma.mapgeo.io/datasets/properties")
    d = re.search(r"/datasets/([^/?#]+)", u.path)
    dataset = d.group(1) if d and SLUG_RE.fullmatch(d.group(1)) else "properties"
    themes = []
    q = parse_qs(u.query).get("themes")
    if q:
        try:
            themes = [str(t) for t in json.loads(unquote(q[0]))]
        except (ValueError, TypeError):
            pass
    return m.group(1), dataset, themes


def site_config(site, dataset):
    if not SLUG_RE.fullmatch(site) or not SLUG_RE.fullmatch(dataset):
        raise RuntimeError("Invalid MapGeo map.")
    key = (site, dataset)
    with _lock:
        hit = _configs.get(key)
        if hit and time.time() - hit[0] < CONFIG_TTL:
            return hit[1]
    data = _get_json(f"https://{site}.mapgeo.io/api/config/datasets/{dataset}")
    cfg = data.get("dataset") if isinstance(data, dict) else None
    if not cfg or "map" not in cfg:
        raise RuntimeError(f"MapGeo dataset '{dataset}' was not found on {site}.mapgeo.io.")
    with _lock:
        _configs[key] = (time.time(), cfg)
    return cfg


def map_extent(cfg):
    """fullExtent 'south,west,north,east' -> (west, south, east, north)."""
    try:
        s, w, n, e = (float(v) for v in cfg["map"]["fullExtent"].split(","))
    except (KeyError, ValueError, AttributeError):
        raise RuntimeError("This MapGeo map has no extent, so its area is unknown.")
    if not (0 < e - w < 5 and 0 < n - s < 5):
        raise RuntimeError("This MapGeo map's area is too large to download.")
    return w, s, e, n


def _viz_json(url):
    with _lock:
        if url in _viz:
            return _viz[url]
    v = _get_json(url)
    with _lock:
        _viz[url] = v
    return v


def _mapgeo_url(url):
    """Normalise a layer URL and accept only MapGeo hosts."""
    url = "https:" + url if url.startswith("//") else url.replace("http://", "https://", 1)
    host = urlparse(url).netloc.lower().split(":")[0]
    return url if host.endswith(".mapgeo.io") else None


def named_maps(cfg):
    """{template: {"maps_api", "params", "tables"}} for every CARTO layer of the site."""
    urls = {}
    for l in cfg["map"].get("layers", []):
        if l.get("type") == "CARTO" and l.get("url"):
            u = _mapgeo_url(l["url"])
            if u:
                urls[l["pk"]] = u

    def one(u):
        try:
            return u, _viz_json(u)
        except Exception:
            return u, None

    with ThreadPoolExecutor(max_workers=8) as pool:
        vizzes = dict(pool.map(one, set(urls.values())))

    out, by_layer = {}, {}
    for pk, u in urls.items():
        v = vizzes.get(u)
        if not v:
            continue
        for vl in v.get("layers", []):
            if vl.get("type") != "namedmap":
                continue
            o = vl.get("options") or {}
            nm = o.get("named_map") or {}
            tpl = nm.get("name") or ""
            api = (o.get("maps_api_template") or "").replace("{user}", o.get("user_name") or "")
            api = api.replace(":443", "").rstrip("/")
            if not TEMPLATE_RE.fullmatch(tpl) or not _mapgeo_url(api):
                continue
            out[tpl] = {"maps_api": api, "params": nm.get("params") or {},
                        "tables": [s.get("layer_name") or f"layer{i}" for i, s in enumerate(nm.get("layers") or [])]}
            by_layer.setdefault(pk, []).append(tpl)
    return out, by_layer


def list_layers(link):
    """Every data table of every vector theme. Returns (title, layers, groups, notes, preselected)."""
    site, dataset, wanted = parse_link(link)
    cfg = site_config(site, dataset)
    m = cfg["map"]
    layer_type = {l["pk"]: l.get("type") for l in m.get("layers", [])}
    group_of = {}
    for g in m.get("themeGroups", []):
        for t in g.get("themes", []):
            group_of.setdefault(t, (g.get("name") or "Other").strip())
    maps, by_layer = named_maps(cfg)

    themes = [t for t in m.get("thematicMaps", []) if t.get("isPublished") is not False]
    # the themes in the link first, then zoning, then the rest by group
    themes.sort(key=lambda t: (0 if t["pk"] in wanted else 1 if ZONING_RE.search(t.get("name") or "") else 2,
                               group_of.get(t["pk"], "Other"), (t.get("name") or "").lower()))
    layers, seen, image_only = [], set(), []
    for t in themes:
        tname = (t.get("name") or t["pk"]).strip()
        tpls = [tpl for lpk in t.get("layers", []) for tpl in by_layer.get(lpk, [])]
        if not tpls:
            if any(layer_type.get(lpk) in ("LRC", "GOOGLE", "WMS") for lpk in t.get("layers", [])):
                image_only.append(tname)
            continue
        group = f"{group_of.get(t['pk'], 'Other')} · {tname}"
        for tpl in tpls:
            for i, table in enumerate(maps[tpl]["tables"]):
                if (tpl, i) in seen:           # the same data is reused by several themes
                    continue
                seen.add((tpl, i))
                layers.append({"id": f"{tpl}#{i}", "title": table, "group": group,
                               "theme": tname, "in_url": t["pk"] in wanted,
                               "zoning": bool(ZONING_RE.search(table) or (ZONING_RE.search(tname) and len(maps[tpl]["tables"]) == 1)),
                               "template": tpl, "index": i})
    notes = []
    if image_only:
        notes.append(f"{len(image_only)} theme(s) are images only and have no data to download "
                     f"({', '.join(sorted(set(image_only))[:6])}{'...' if len(set(image_only)) > 6 else ''}).")
    title = f"{site}.mapgeo.io" + (f" · {cfg.get('name')}" if cfg.get("name") else "")
    return title, (site, dataset), layers, notes, bool(wanted)


# --------------------------------------------------------------------------
# Tiles -> features
# --------------------------------------------------------------------------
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
        lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (y + coords[1] / extent) / n))))
        return [lon, lat]
    return [_to_lonlat(c, z, x, y, extent) for c in coords]


def _layergroup(nm, template):
    r = _request("POST", f"{nm['maps_api']}/api/v1/map/named/{template}", json=nm["params"])
    if r.status_code >= 400:
        raise RuntimeError(f"MapGeo refused the map ({r.status_code}).")
    try:
        return r.json()["layergroupid"]
    except (ValueError, KeyError):
        raise RuntimeError("MapGeo did not return the map.")


def _get_tile(api, lg, z, x, y):
    r = _request("GET", f"{api}/api/v1/map/{lg}/{z}/{x}/{y}.mvt")
    if r.status_code == 204 or not r.content:
        return x, y, {}
    if r.status_code >= 400:
        raise RuntimeError(f"Tile {z}/{x}/{y} failed ({r.status_code}).")
    return x, y, mapbox_vector_tile.decode(r.content, default_options={"y_coord_down": True})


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


def _download_map(nm, template, bbox, z):
    """All tables of one named map: {"layerN": [features]}."""
    lg = _layergroup(nm, template)
    pieces = {}
    with ThreadPoolExecutor(max_workers=12) as pool:
        for x, y, data in pool.map(lambda t: _get_tile(nm["maps_api"], lg, z, *t), _tiles(bbox, z)):
            for lname, layer in data.items():
                extent = layer.get("extent", 4096)
                bucket = pieces.setdefault(lname, {})
                for f in layer.get("features", []):
                    g = f.get("geometry")
                    if not g or "coordinates" not in g:
                        continue
                    props = dict(f.get("properties") or {})
                    if "cartodb_id" in props:
                        key = ("id", props["cartodb_id"])
                    elif f.get("id") is not None:
                        key = ("fid", f["id"])
                    else:
                        key = ("p", json.dumps(props, sort_keys=True, default=str))
                    e = bucket.setdefault(key, {"props": props, "geoms": []})
                    e["geoms"].append({"type": g["type"], "coordinates": _to_lonlat(g["coordinates"], z, x, y, extent)})
    out = {}
    for lname, bucket in pieces.items():
        feats = []
        for e in bucket.values():
            geom = _merge(e["geoms"])
            if geom:
                feats.append({"type": "Feature", "properties": e["props"], "geometry": geom})
        out[lname] = feats
    return out


def fetch_layer(site, dataset, template, index):
    """Download one data table. Returns (features, note)."""
    cfg = site_config(site, dataset)
    maps, _ = named_maps(cfg)
    nm = maps.get(template)
    if not nm or not 0 <= index < len(nm["tables"]):
        raise RuntimeError("Invalid MapGeo layer. Load the layers again.")
    bbox = map_extent(cfg)
    z = DEFAULT_ZOOM
    while z > 12 and len(_tiles(bbox, z)) > MAX_TILES:
        z -= 1

    key = (nm["maps_api"], template, z, bbox)
    with _lock:
        klock = _key_locks.setdefault(key, threading.Lock())
    with klock:                                   # sibling tables reuse the same download
        with _lock:
            result = _results.get(key)
            if result is not None:
                _results.move_to_end(key)
        if result is None:
            result = _download_map(nm, template, bbox, z)
            with _lock:
                _results[key] = result
                while len(_results) > RESULT_CACHE_MAX:
                    _results.popitem(last=False)

    feats = result.get(f"layer{index}", [])
    metres = 40075016 * math.cos(math.radians((bbox[1] + bbox[3]) / 2)) / (2 ** z) / 4096
    note = (f"Rebuilt from map tiles at zoom {z} (about {metres:.2f} m precision). "
            "Shapes come from display tiles, not the town's original GIS files.")
    if not feats:
        note = "This layer has no features in the town's area."
    return feats, note
