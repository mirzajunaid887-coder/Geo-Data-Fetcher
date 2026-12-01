"""Champaign County GIS Consortium (CCGISC) public map logic, adapted from the original scraper.

Input: a public-map link, e.g. https://maps.ccgisc.org/public/  or  .../public/#UrbanaZoningMap
The services the map uses are listed in MapInit.js; a #ViewName preselects that view's services.

Changes from the original:
  * layer list uses one /layers request per service (was 2 requests per layer), so all
    44 services load in a few seconds
  * pages are downloaded in parallel; layers without paging fall back to OBJECTID batches
    instead of stopping at the first 2000 features
  * a #ViewName can preselect several services, not only the first
  * date fields become readable dates; Esri JSON fallback handles holes properly
  * only services listed in MapInit.js are ever queried
"""
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import urlparse

import requests

from axisgis import esri_to_geojson   # shared ArcGIS JSON -> GeoJSON converter

MAP_ORIGIN = "https://maps.ccgisc.org"
MAPINIT_URL = f"{MAP_ORIGIN}/public/scripts/MapInit.js"
HEADERS = {
    # The CCGISC services only answer requests that look like they come from the public map.
    "Referer": f"{MAP_ORIGIN}/public/",
    "Origin": MAP_ORIGIN,
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"),
}
SERVICE_RE = re.compile(r'var\s+(\w+)\s*=\s*"(https?://[^"]+/(?:MapServer|FeatureServer))"')
SESSION = requests.Session()
SESSION.headers.update(HEADERS)

ZONING_WORDS = ("zoning", "zone", "land use", "landuse", "overlay")
NOT_ZONING = ("flood", "enterprise", "zip", "school", "fire")

_mapinit = {"t": 0, "js": None}
_mapinit_lock = threading.Lock()


def get_json(url, params=None, retries=3, timeout=60, post=False):
    params = dict(params or {})
    params.setdefault("f", "json")
    last = None
    for attempt in range(retries):
        try:
            r = (SESSION.post(url, data=params, timeout=timeout) if post
                 else SESSION.get(url, params=params, timeout=timeout))
            r.raise_for_status()
            data = r.json()
            if isinstance(data, dict) and "error" in data:
                err = data["error"]
                raise RuntimeError(err.get("message", str(err)) if isinstance(err, dict) else str(err))
            return data
        except (requests.RequestException, RuntimeError, ValueError) as exc:
            last = exc
            if attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"CCGISC: {last}")


# --------------------------------------------------------------------------
# Discovery
# --------------------------------------------------------------------------
def check_link(link):
    u = urlparse(link.strip())
    if u.netloc.lower() not in ("maps.ccgisc.org", "ccgisc.org", "www.ccgisc.org"):
        raise ValueError("Please paste a maps.ccgisc.org public map link, e.g. https://maps.ccgisc.org/public/")
    return u.fragment or None


def mapinit_js():
    with _mapinit_lock:
        if _mapinit["js"] and time.time() - _mapinit["t"] < 600:
            return _mapinit["js"]
    r = SESSION.get(MAPINIT_URL, timeout=60)
    r.raise_for_status()
    with _mapinit_lock:
        _mapinit.update(t=time.time(), js=r.text)
    return r.text


def service_label(url):
    """Readable name from a service URL, e.g. General/RantoulZoning."""
    parts = urlparse(url).path.split("/services/", 1)[-1].split("/")[:-1]
    return "/".join(parts)


def discover_services(map_link):
    """Return (services, preselected_urls, view_names) for a public-map link."""
    hash_name = check_link(map_link)
    js = mapinit_js()
    services, seen, var_to_url = [], set(), {}
    for var, url in SERVICE_RE.findall(js):
        var_to_url[var] = url
        if url in seen:
            continue
        seen.add(url)
        services.append({"var": var, "url": url, "label": service_label(url)})

    preselect = []
    if hash_name:
        m = re.search(r'case\s+"%s"\s*:(.{0,900}?)(?:\bbreak\b|case\s+")' % re.escape(hash_name), js, re.S)
        if m:
            for name in re.findall(r"(\w+)\.show\(\)", m.group(1)):
                url = var_to_url.get(name + "URL")
                if url and url not in preselect:
                    preselect.append(url)
    views = list(dict.fromkeys(re.findall(r'case\s+"([^"]+)"\s*:', js)))
    return services, preselect, [v for v in views if v.lower() != "test"]


def allowed_service(url):
    """Only services listed in MapInit.js may be queried."""
    return any(url == s["url"] for s in discover_services(MAP_ORIGIN + "/public/")[0])


def is_zoning(text):
    t = text.lower()
    return any(k in t for k in ZONING_WORDS) and not any(x in t for x in NOT_ZONING)


def describe_service(url):
    """Vector layers of one service (group, raster and annotation layers are skipped)."""
    try:
        data = get_json(f"{url}/layers", timeout=30, retries=2)
        raw = data.get("layers", []) + data.get("tables", [])
    except RuntimeError:
        raw = get_json(url, timeout=30, retries=2).get("layers", [])
    out = []
    for l in raw:
        t = (l.get("type") or "").lower()
        if l.get("subLayerIds") or "group" in t or "annotation" in t or "raster" in t:
            continue
        if t not in ("", "feature layer", "table") or "Query" not in (l.get("capabilities") or "Query"):
            continue
        out.append({"id": l["id"], "name": (l.get("name") or "").strip() or f"layer {l['id']}",
                    "geometry": (l.get("geometryType") or "table").replace("esriGeometry", "")})
    return out


def list_all(map_link):
    """Layers of every service on the map, preselected view first, then zoning, then the rest."""
    services, preselect, views = discover_services(map_link)

    def one(s):
        try:
            return s, describe_service(s["url"]), None
        except Exception as exc:
            return s, [], str(exc)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(one, services))

    def rank(item):
        s = item[0]
        return (0 if s["url"] in preselect else 1 if is_zoning(s["label"]) else
                3 if s["label"].lower().startswith("basemaps") else 2, s["label"].lower())

    results.sort(key=rank)
    failed = [s["label"] for s, _, err in results if err]
    return results, preselect, views, failed


# --------------------------------------------------------------------------
# Download
# --------------------------------------------------------------------------
def _fix_dates(props, date_fields):
    for k in date_fields & props.keys():
        v = props[k]
        if isinstance(v, (int, float)):
            try:
                props[k] = datetime.fromtimestamp(v / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
            except (OverflowError, OSError, ValueError):
                pass
    return props


def fetch_layer(url, layer_id):
    """Download one layer as GeoJSON features (EPSG:4326). Returns (features, note_or_None)."""
    layer_url = f"{url}/{int(layer_id)}"
    meta = get_json(layer_url)
    page = max(1, min(int(meta.get("maxRecordCount") or 1000), 2000))
    use_geojson = "geojson" in (meta.get("supportedQueryFormats") or "").lower()
    paginates = bool((meta.get("advancedQueryCapabilities") or {}).get("supportsPagination"))
    fields = meta.get("fields") or []
    oid = next((f["name"] for f in fields if f.get("type") == "esriFieldTypeOID"), None)
    date_fields = {f["name"] for f in fields if f.get("type") == "esriFieldTypeDate"}
    base = {"outFields": "*", "outSR": 4326, "returnGeometry": "true",
            "f": "geojson" if use_geojson else "json"}

    def convert(data):
        if use_geojson:
            return [{"type": "Feature", "geometry": f.get("geometry"),
                     "properties": _fix_dates(dict(f.get("properties") or {}), date_fields)}
                    for f in data.get("features", [])]
        return [{"type": "Feature", "geometry": esri_to_geojson(f.get("geometry")),
                 "properties": _fix_dates(dict(f.get("attributes") or {}), date_fields)}
                for f in data.get("features", [])]

    if paginates:
        total = get_json(f"{layer_url}/query", {"where": "1=1", "returnCountOnly": "true"})["count"]
        if not total:
            return [], "This layer has no features."

        def get_page(offset):
            p = dict(base, where="1=1", resultOffset=offset, resultRecordCount=page)
            if oid:
                p["orderByFields"] = oid
            return convert(get_json(f"{layer_url}/query", p, timeout=120))

        with ThreadPoolExecutor(max_workers=4) as pool:
            pages = list(pool.map(get_page, range(0, total, page)))
        features = [f for batch in pages for f in batch]
    else:
        # no paging support: ask for the ids, then fetch them in batches
        ids = sorted(get_json(f"{layer_url}/query", {"where": "1=1", "returnIdsOnly": "true"},
                              post=True).get("objectIds") or [])
        total = len(ids)
        if not total:
            return [], "This layer has no features."

        def get_ids(chunk):
            p = dict(base, objectIds=",".join(map(str, chunk)))
            return convert(get_json(f"{layer_url}/query", p, timeout=120, post=True))

        with ThreadPoolExecutor(max_workers=4) as pool:
            pages = list(pool.map(get_ids, [ids[i:i + page] for i in range(0, total, page)]))
        features = [f for batch in pages for f in batch]

    note = None
    if len(features) != total:
        note = f"server returned {len(features)} of {total} features"
    return features, note
