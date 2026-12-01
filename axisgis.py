"""AxisGIS (CAI Technologies) logic, adapted from the original backend.py.

Accepts either the public viewer link (https://www.axisgis.com/AttleboroMA/) or a MapServer
link (https://gisserver1.axisgis.com/arcgis/rest/services/AttleboroMA/AttleboroMADynamic/MapServer).
The ArcGIS token is read from window.appConfig on www.axisgis.com/<slug>/.

Changes from backend.py:
  * downloads every feature: the servers return at most maxRecordCount (2000) per query and
    most layers don't support paging, so features are fetched by OBJECTID in batches
  * always asks for WGS84 (outSR=4326); the old fallback returned Web Mercator metres
  * proper ArcGIS -> GeoJSON conversion: polygons with holes, multi-part polygons and lines
  * group and annotation layers are skipped; layers are grouped like the AxisGIS legend
  * date fields become readable dates instead of epoch milliseconds
"""
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import urlparse

import requests

VIEWER = "https://www.axisgis.com"
SERVER_HOSTS = ("gisserver1.axisgis.com", "gisserver2.axisgis.com", "gisserver3.axisgis.com")
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"),
    "Accept": "application/json, text/html, */*",
    "Referer": "https://www.axisgis.com/",
}
TIMEOUT = 30
QUERY_TIMEOUT = 120
SESSION = requests.Session()
SESSION.headers.update(HEADERS)

_tokens = {}            # slug -> (token, time fetched)
_tokens_lock = threading.Lock()
TOKEN_TTL = 20 * 60

ZONING_WORDS = ("zoning", "zone", "land use", "landuse", "district", "overlay")
NOT_ZONING = ("school", "fire", "flood", "parcel", "tax", "voting", "precinct", "ward")


# --------------------------------------------------------------------------
# Input
# --------------------------------------------------------------------------
def normalize_mapserver_url(url):
    url = url.strip().split("?")[0].split("#")[0].rstrip("/")
    url = re.sub(r"/MapServer/\d+$", "/MapServer", url, flags=re.I)
    if not url.lower().endswith("/mapserver"):
        raise ValueError("A MapServer link must end with /MapServer.")
    return url


def is_axisgis_host(host):
    host = (host or "").lower()
    return host == "axisgis.com" or host.endswith(".axisgis.com")


def parse_input(link):
    """Return (slug, mapserver_url_or_None)."""
    u = urlparse(link.strip())
    if not is_axisgis_host(u.netloc):
        raise ValueError("Please paste an axisgis.com link, e.g. https://www.axisgis.com/AttleboroMA/")
    if "/rest/services/" in u.path:
        ms = normalize_mapserver_url(link)
        m = re.search(r"/rest/services/([^/]+)/", urlparse(ms).path, re.I)
        if not m:
            raise ValueError("Could not read the town name from the MapServer link.")
        return m.group(1), ms
    parts = [p for p in u.path.split("/") if p]
    if not parts or not re.fullmatch(r"[A-Za-z0-9_-]{2,60}", parts[0]):
        raise ValueError("The link has no town name, e.g. https://www.axisgis.com/AttleboroMA/")
    return parts[0], None


# --------------------------------------------------------------------------
# Token (from the viewer page's window.appConfig)
# --------------------------------------------------------------------------
def extract_app_config(html):
    m = re.search(r"window\.appConfig\s*=\s*(\{)", html)
    if not m:
        return None
    try:
        config, _ = json.JSONDecoder().raw_decode(html, m.start(1))
        return config if isinstance(config, dict) else None
    except json.JSONDecodeError:
        return None


def token_from_config(config):
    tokens = ((config.get("root") or config).get("arcgis") or {}).get("token") or {}
    if not isinstance(tokens, dict):
        return None
    for host in ("www.axisgis.com", "axisgis.com", "next.axisgis.com"):
        t = tokens.get(host)
        if isinstance(t, str) and len(t) > 50:
            return t
    for k, t in tokens.items():
        if k != "bingBirdsEye" and isinstance(t, str) and len(t) > 50:
            return t
    return None


def get_token(slug, refresh=False):
    with _tokens_lock:
        hit = _tokens.get(slug.lower())
        if hit and not refresh and time.time() - hit[1] < TOKEN_TTL:
            return hit[0]
    r = SESSION.get(f"{VIEWER}/{slug}/", timeout=TIMEOUT, allow_redirects=True)
    if r.status_code != 200:
        r = SESSION.get(f"{VIEWER}/{slug}", timeout=TIMEOUT, allow_redirects=True)
    if r.status_code != 200:
        raise RuntimeError(f"AxisGIS page not found for '{slug}'. Check the town name in the link.")
    config = extract_app_config(r.text)
    if not config:
        raise RuntimeError(f"'{slug}' does not look like an AxisGIS map page.")
    token = token_from_config(config)
    if not token:
        raise RuntimeError("No usable ArcGIS token on the AxisGIS page.")
    with _tokens_lock:
        _tokens[slug.lower()] = (token, time.time())
    return token


# --------------------------------------------------------------------------
# ArcGIS REST helpers
# --------------------------------------------------------------------------
def arcgis(url, slug, params=None, post=False, timeout=TIMEOUT, _retry=True):
    """GET/POST an ArcGIS REST endpoint with the town's token; refreshes an expired token once."""
    token = get_token(slug)
    p = {"f": "json", **(params or {}), "token": token}
    last = None
    for attempt in range(3):
        try:
            r = (SESSION.post(url, data=p, timeout=timeout) if post
                 else SESSION.get(url, params=p, timeout=timeout))
            if r.status_code in (403, 498, 499) and _retry:
                get_token(slug, refresh=True)
                return arcgis(url, slug, params, post, timeout, _retry=False)
            r.raise_for_status()
            data = r.json()
            break
        except (requests.RequestException, ValueError) as exc:
            last = exc
            time.sleep(1.5 * (attempt + 1))
    else:
        raise RuntimeError(f"AxisGIS server did not respond: {last}")
    err = data.get("error") if isinstance(data, dict) else None
    if err:
        code = err.get("code")
        msg = err.get("message") or str(err)
        if _retry and (code in (403, 498, 499) or "token" in msg.lower()):
            get_token(slug, refresh=True)
            return arcgis(url, slug, params, post, timeout, _retry=False)
        raise RuntimeError(f"AxisGIS: {msg}")
    return data


def find_mapservers(slug):
    """List the town's MapServer services (the town lives on one of the gisserverN hosts)."""
    for host in SERVER_HOSTS:
        try:
            data = arcgis(f"https://{host}/arcgis/rest/services/{slug}", slug, _retry=False)
        except RuntimeError:
            continue
        svcs = [f"https://{host}/arcgis/rest/services/{s['name']}/MapServer"
                for s in data.get("services", []) if s.get("type") == "MapServer"]
        if svcs:
            return svcs
    raise RuntimeError(f"No map services found for '{slug}'. Paste the MapServer link instead "
                       "(open the map, press F12, Network tab, search 'MapServer').")


# --------------------------------------------------------------------------
# Layers
# --------------------------------------------------------------------------
def is_downloadable(layer):
    t = (layer.get("type") or "").lower()
    if "group" in t or "annotation" in t or "raster" in t or layer.get("subLayerIds"):
        return False
    return bool(layer.get("geometryType")) or t in ("feature layer", "table")


def is_zoning_like(name):
    n = name.lower()
    return any(k in n for k in ZONING_WORDS) and not any(x in n for x in NOT_ZONING)


def list_layers(ms_url, slug):
    try:
        data = arcgis(f"{ms_url}/layers", slug)
        raw = data.get("layers", []) + data.get("tables", [])
    except RuntimeError:
        raw = arcgis(ms_url, slug).get("layers", [])
    by_id = {l.get("id"): l for l in raw}

    def path(l):
        names, seen = [], set()
        p = l.get("parentLayer") or ({"id": l.get("parentLayerId")} if l.get("parentLayerId", -1) != -1 else None)
        while p and p.get("id") in by_id and p.get("id") not in seen:
            seen.add(p["id"])
            parent = by_id[p["id"]]
            names.append((parent.get("name") or "").strip())
            p = parent.get("parentLayer") or ({"id": parent.get("parentLayerId")}
                                               if parent.get("parentLayerId", -1) != -1 else None)
        return " / ".join(reversed([n for n in names if n])) or "(top level)"

    out = []
    for l in raw:
        if not is_downloadable(l):
            continue
        name = (l.get("name") or f"Layer {l.get('id')}").strip()
        out.append({"id": l.get("id"), "name": name, "group": path(l),
                    "geometry": (l.get("geometryType") or "table").replace("esriGeometry", ""),
                    "zoning": is_zoning_like(name)})
    return out


# --------------------------------------------------------------------------
# ArcGIS JSON -> GeoJSON
# --------------------------------------------------------------------------
def _signed_area(ring):
    return sum(ring[i][0] * ring[i + 1][1] - ring[i + 1][0] * ring[i][1]
               for i in range(len(ring) - 1)) / 2


def _point_in_ring(pt, ring):
    x, y, inside = pt[0], pt[1], False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi, xj, yj = ring[i][0], ring[i][1], ring[j][0], ring[j][1]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-300) + xi:
            inside = not inside
        j = i
    return inside


def _xy(pts):
    return [[p[0], p[1]] for p in pts if p and p[0] is not None and p[1] is not None]


def esri_to_geojson(g):
    if not g:
        return None
    if "x" in g and "y" in g:
        if g["x"] is None or g["y"] is None or g["x"] != g["x"]:
            return None
        return {"type": "Point", "coordinates": [g["x"], g["y"]]}
    if "points" in g:
        pts = _xy(g["points"])
        return {"type": "MultiPoint", "coordinates": pts} if pts else None
    if "paths" in g:
        paths = [p for p in (_xy(p) for p in g["paths"]) if len(p) >= 2]
        if not paths:
            return None
        return ({"type": "LineString", "coordinates": paths[0]} if len(paths) == 1
                else {"type": "MultiLineString", "coordinates": paths})
    if "rings" in g:
        outers, holes = [], []
        for ring in g["rings"]:
            r = _xy(ring)
            if len(r) < 4:
                continue
            # ArcGIS: outer rings clockwise (negative area), holes counter-clockwise
            (outers if _signed_area(r) < 0 else holes).append(r)
        if not outers and holes:                 # badly oriented data: treat as outers
            outers, holes = holes, []
        polys = [[o[::-1]] for o in outers]      # GeoJSON: outer counter-clockwise
        for h in holes:
            for poly, o in zip(polys, outers):
                if _point_in_ring(h[0], o):
                    poly.append(h[::-1])         # GeoJSON: holes clockwise
                    break
            else:
                polys.append([h])
        if not polys:
            return None
        return ({"type": "Polygon", "coordinates": polys[0]} if len(polys) == 1
                else {"type": "MultiPolygon", "coordinates": polys})
    return None


# --------------------------------------------------------------------------
# Download
# --------------------------------------------------------------------------
def fetch_layer(ms_url, layer_id, slug):
    """Download every feature of one layer as GeoJSON features (EPSG:4326).
    Returns (features, note_or_None)."""
    layer_url = f"{ms_url}/{int(layer_id)}"
    info = arcgis(layer_url, slug)
    date_fields = {f["name"] for f in info.get("fields") or [] if f.get("type") == "esriFieldTypeDate"}
    max_rec = int(info.get("maxRecordCount") or 1000)
    batch = max(1, min(max_rec, 2000))

    ids_resp = arcgis(f"{layer_url}/query", slug, {"where": "1=1", "returnIdsOnly": "true"},
                      post=True, timeout=QUERY_TIMEOUT)
    ids = sorted(ids_resp.get("objectIds") or [])
    if not ids:
        return [], "This layer has no features."

    def get_batch(chunk):
        data = arcgis(f"{layer_url}/query", slug,
                      {"objectIds": ",".join(map(str, chunk)), "outFields": "*",
                       "returnGeometry": "true", "outSR": "4326"},
                      post=True, timeout=QUERY_TIMEOUT)
        sr = (data.get("spatialReference") or {})
        if sr and (sr.get("wkid") or sr.get("latestWkid")) not in (4326, None):
            raise RuntimeError(f"Server returned coordinates in {sr.get('wkid')}, not WGS84.")
        return data.get("features") or []

    chunks = [ids[i:i + batch] for i in range(0, len(ids), batch)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(get_batch, chunks))

    features, bad = [], 0
    for chunk in results:
        for f in chunk:
            props = dict(f.get("attributes") or {})
            for k in date_fields & props.keys():
                v = props[k]
                if isinstance(v, (int, float)):
                    try:
                        props[k] = datetime.fromtimestamp(v / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
                    except (OverflowError, OSError, ValueError):
                        pass
            try:
                geom = esri_to_geojson(f.get("geometry"))
            except Exception:
                geom, bad = None, bad + 1
            features.append({"type": "Feature", "geometry": geom, "properties": props})
    notes = []
    if len(features) < len(ids):
        notes.append(f"server returned {len(features)} of {len(ids)} features")
    if bad:
        notes.append(f"{bad} geometries could not be converted")
    return features, "; ".join(notes) or None
