"""ArcGIS Online / ArcGIS Enterprise map apps.

Input: almost any ArcGIS map link, for example
    https://<org>.maps.arcgis.com/apps/webappviewer/index.html?id=<app id>      (Web AppBuilder)
    https://<org>.maps.arcgis.com/apps/mapviewer/index.html?webmap=<map id>    (Map Viewer)
    https://<org>.maps.arcgis.com/apps/instant/.../index.html?appid=<app id>   (Instant / configurable apps)
    https://experience.arcgis.com/experience/<id>                                (Experience Builder)
    https://<org>.maps.arcgis.com/apps/dashboards/<id>                          (Dashboards)
    https://<org>.maps.arcgis.com/home/item.html?id=<id>                         (any item page)
    https://services.arcgis.com/.../FeatureServer  or  .../MapServer            (a service directly)
    https://gis.city.gov/portal/apps/...?id=<id>                                 (ArcGIS Enterprise portals)

How it works: the app item names its web map(s); the web map lists its layers with their service
URLs; each layer is downloaded with the ArcGIS REST /query endpoint (paged, original geometry, all
attributes). Map filters set in the web map (definition expressions) are kept.

Layers of any size up to BIG_LAYER features are downloaded in full (large ones in ID-range chunks).
Only national-scale layers over BIG_LAYER features are limited to the map's own area. Layers that need a sign-in, and picture-only layers (imagery, tiles), are reported but not
offered. Only public data is read; no login is ever used.
"""
import ipaddress
import json
import math
import re
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from urllib.parse import urlparse, parse_qs

import requests

from axisgis import esri_to_geojson   # shared ArcGIS JSON -> GeoJSON converter

HEADERS = {"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")}
SESSION = requests.Session()
SESSION.headers.update(HEADERS)

ITEM_RE = re.compile(r"\b[0-9a-f]{32}\b", re.I)
SERVICE_RE = re.compile(r"^(https?://[^?#]+?/(?:FeatureServer|MapServer))(?:/(\d+))?/?$", re.I)
ZONING_WORDS = ("zoning", "zone district", "land use", "landuse", "overlay", "general plan", "future land",
                "residential", "commercial", "agricultur", "industrial")
NOT_ZONING = ("flood", "school", "fire", "zip", "voting", "precinct", "license", "permit", "address", "parcel")
BIG_LAYER = 5_000_000        # only layers larger than this (national-scale data) are limited to the map's area
CHUNK_OVER = 20_000          # layers larger than this are downloaded in ID-range chunks
IMAGE_TYPES = ("ArcGISTiledMapServiceLayer", "ArcGISImageServiceLayer", "ArcGISTiledImageServiceLayer",
               "VectorTileLayer", "WMS", "WMTS", "WebTiledLayer", "BingMapsAerial", "BingMapsRoad",
               "BingMapsHybrid", "OpenStreetMap", "ArcGISSceneServiceLayer", "IntegratedMeshLayer")

_lock = threading.Lock()
_resolved = {}               # link -> (time, result)
_safe_hosts = {}             # host -> bool
CACHE_TTL = 600


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
def _safe_url(url):
    """Only public internet hosts may be queried (never local or private addresses)."""
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        return False
    host = u.hostname.lower()
    with _lock:
        if host in _safe_hosts:
            return _safe_hosts[host]
    try:
        ips = {ai[4][0] for ai in socket.getaddrinfo(host, None)}
        ok = bool(ips) and all(ipaddress.ip_address(ip.split("%")[0]).is_global for ip in ips)
    except (socket.gaierror, ValueError):
        ok = True            # unresolvable here (e.g. behind a proxy): the request itself will decide
    with _lock:
        _safe_hosts[host] = ok
    return ok


def get_json(url, params=None, post=False, retries=3, timeout=60):
    if not _safe_url(url):
        raise RuntimeError("That address is not a public ArcGIS server.")
    params = dict(params or {})
    params.setdefault("f", "json")
    last = None
    for attempt in range(retries):
        try:
            r = (SESSION.post(url, data=params, timeout=timeout) if post
                 else SESSION.get(url, params=params, timeout=timeout))
            if r.status_code in (401, 403):
                raise PermissionError("needs a sign-in")
            r.raise_for_status()
            data = r.json()
            if isinstance(data, dict) and "error" in data:
                err = data["error"] or {}
                code = err.get("code") if isinstance(err, dict) else None
                msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                if code in (498, 499, 401, 403) or "token" in msg.lower() or "permission" in msg.lower():
                    raise PermissionError("needs a sign-in")
                raise RuntimeError(msg)
            return data
        except PermissionError:
            raise
        except (requests.RequestException, RuntimeError, ValueError) as exc:
            last = exc
            if attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"ArcGIS server did not respond: {last}")


# --------------------------------------------------------------------------
# Link -> portal + item / service
# --------------------------------------------------------------------------
def sharing_base(link):
    """The portal's REST address for a link."""
    u = urlparse(link)
    host = (u.hostname or "").lower()
    if host == "arcgis.com" or host.endswith(".arcgis.com"):
        return "https://www.arcgis.com/sharing/rest"
    parts = [p for p in u.path.split("/") if p]
    for i, p in enumerate(parts):            # Enterprise: https://host/<portal>/apps/... or /home/...
        if p.lower() in ("apps", "home", "sharing") and i > 0:
            return f"https://{u.netloc}/{'/'.join(parts[:i])}/sharing/rest"
    return f"https://{u.netloc}/portal/sharing/rest"


def parse_link(link):
    """Return ("service", service_url, layer_index) or ("item", sharing_base, [item ids])."""
    link = link.strip()
    if "://" not in link:
        link = "https://" + link
    m = SERVICE_RE.match(link.split("?")[0])
    if m:
        return "service", m.group(1), (int(m.group(2)) if m.group(2) else None)
    u = urlparse(link)
    if not u.hostname:
        raise ValueError("Please paste an ArcGIS map link.")
    ids = []
    qs = parse_qs(u.query)
    for key in ("webmap", "appid", "id", "itemId", "itemid", "map"):
        for v in qs.get(key, []):
            ids += ITEM_RE.findall(v)
    ids += ITEM_RE.findall(u.path) + ITEM_RE.findall(u.fragment)
    ids = list(dict.fromkeys(i.lower() for i in ids))
    if not ids:
        raise ValueError("No map id found in that link. Paste the full link of an ArcGIS map or app "
                         "(it contains id=..., appid=... or webmap=...), or a FeatureServer / MapServer link.")
    return "item", sharing_base(link), ids


def _item(base, item_id):
    return get_json(f"{base}/content/items/{item_id}")


def _item_data(base, item_id):
    try:
        return get_json(f"{base}/content/items/{item_id}/data")
    except RuntimeError:
        return {}


def _find_ids(obj, out):
    if isinstance(obj, dict):
        for v in obj.values():
            _find_ids(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _find_ids(v, out)
    elif isinstance(obj, str):
        out.extend(i.lower() for i in ITEM_RE.findall(obj))


def webmaps_for_item(base, item_id, depth=0):
    """Web map ids (and direct service urls) behind any item: app, dashboard, experience, map, service."""
    item = _item(base, item_id)
    typ = item.get("type") or ""
    if typ == "Web Map":
        return [item_id], [], item
    if typ in ("Feature Service", "Map Service") and item.get("url"):
        return [], [item["url"]], item
    data = _item_data(base, item_id)
    ids = []
    if isinstance(data, dict):
        m = data.get("map") or {}
        ids += [m.get("itemId")] if isinstance(m, dict) else []                    # Web AppBuilder
        vals = data.get("values") or {}
        if isinstance(vals, dict):                                                # Instant / configurable apps
            for k in ("webmap", "webmaps", "map"):
                v = vals.get(k)
                ids += v if isinstance(v, list) else [v]
        for ds in (data.get("dataSources") or {}).values() if isinstance(data.get("dataSources"), dict) else []:
            if isinstance(ds, dict) and ds.get("type") in ("WEB_MAP", "WEB_SCENE"):  # Experience Builder
                ids.append(ds.get("itemId"))
        for w in data.get("widgets") or []:                                       # Dashboards
            if isinstance(w, dict) and w.get("type") == "mapWidget":
                ids.append(w.get("itemId"))
    ids = [i.lower() for i in ids if isinstance(i, str) and ITEM_RE.fullmatch(i)]
    if not ids and depth == 0:                                                    # anything else: look inside
        found = []
        _find_ids(data, found)
        for cand in list(dict.fromkeys(found))[:8]:
            if cand == item_id:
                continue
            try:
                maps, _, _ = webmaps_for_item(base, cand, depth + 1)
                ids += maps
            except (RuntimeError, PermissionError):
                pass
    return list(dict.fromkeys(ids)), [], item


# --------------------------------------------------------------------------
# Web map -> layers
# --------------------------------------------------------------------------
def _to_wgs84_extent(ext):
    """An Esri extent (4326 or Web Mercator) -> (west, south, east, north), or None."""
    if not isinstance(ext, dict) or "xmin" not in ext:
        return None
    sr = (ext.get("spatialReference") or {})
    wkid = sr.get("latestWkid") or sr.get("wkid")
    x0, y0, x1, y1 = ext["xmin"], ext["ymin"], ext["xmax"], ext["ymax"]
    if wkid in (102100, 3857, 102113, 900913):
        def ll(x, y):
            return x / 6378137 * 180 / math.pi, math.degrees(2 * math.atan(math.exp(y / 6378137)) - math.pi / 2)
        (x0, y0), (x1, y1) = ll(x0, y0), ll(x1, y1)
    elif wkid not in (4326, None):
        return None
    if not (-180 <= x0 < x1 <= 180 and -90 <= y0 < y1 <= 90):
        return None
    return x0, y0, x1, y1


def _service_layers(svc_url):
    """Queryable layers and tables of a FeatureServer / MapServer."""
    try:
        data = get_json(f"{svc_url}/layers", timeout=30, retries=2)
        raw = (data.get("layers") or []) + (data.get("tables") or [])
    except RuntimeError:
        raw = get_json(svc_url, timeout=30, retries=2).get("layers") or []
    out = []
    for l in raw:
        t = (l.get("type") or "").lower()
        if l.get("subLayerIds") or "group" in t or "raster" in t or "annotation" in t:
            continue
        out.append({"url": f"{svc_url}/{l['id']}", "name": (l.get("name") or "").strip() or f"layer {l['id']}"})
    return out


def _walk(layers, group, out, skipped):
    for l in layers or []:
        typ = l.get("layerType") or ""
        title = (l.get("title") or "").strip() or "Untitled"
        url = (l.get("url") or "").strip()
        where = ((l.get("layerDefinition") or {}).get("definitionExpression")) or None
        if typ == "GroupLayer":
            _walk(l.get("layers"), f"{group} / {title}" if group != "Layers" else title, out, skipped)
        elif typ in IMAGE_TYPES:
            skipped["image"].append(title)
        elif typ in ("ArcGISFeatureLayer", "ArcGISMapServiceLayer", "") and url:
            m = SERVICE_RE.match(url)
            if not m:
                skipped["other"].append(title)
            elif m.group(2) is not None:
                out.append({"url": f"{m.group(1)}/{m.group(2)}", "title": title, "group": group, "where": where})
            else:
                out.append({"service": m.group(1), "title": title, "group": group,
                            "sub": {str(s.get("id")): (s.get("layerDefinition") or {}).get("definitionExpression")
                                    for s in l.get("layers") or []}})
        elif typ == "ArcGISFeatureLayer" and l.get("featureCollection"):
            for i, sub in enumerate(l["featureCollection"].get("layers") or []):
                name = ((sub.get("layerDefinition") or {}).get("name") or title)
                out.append({"embedded": True, "title": name if name == title else f"{title} - {name}",
                            "group": group, "fc_layer": l.get("id"), "fc_index": i})
        else:
            skipped["other"].append(title)


def _layer_info(entry):
    """Metadata and feature count for one layer (count limited to the map area when the layer is huge)."""
    meta = get_json(entry["url"], timeout=30, retries=2)
    where = entry.get("where") or "1=1"
    total = get_json(f"{entry['url']}/query", {"where": where, "returnCountOnly": "true"},
                     timeout=60, retries=2).get("count")
    return meta, total


def resolve(link):
    """Everything about a link: {title, layers:[...], notes, area}. Cached for 10 minutes."""
    with _lock:
        hit = _resolved.get(link)
        if hit and time.time() - hit[0] < CACHE_TTL:
            return hit[1]
    kind, base, ids = parse_link(link)
    entries, skipped, title, area, webmaps = [], {"image": [], "other": [], "private": []}, "ArcGIS map", None, {}
    if kind == "service":
        title = base.rstrip("/").split("/")[-2].replace("_", " ")
        for s in _service_layers(base):
            if ids is None or s["url"].endswith(f"/{ids}"):
                entries.append({"url": s["url"], "title": s["name"], "group": title, "where": None})
    else:
        maps, services = [], []
        for item_id in ids:
            try:
                m, s, item = webmaps_for_item(base, item_id)
            except PermissionError:
                raise RuntimeError("This map is not public (it needs a sign-in), so it can't be read.")
            except RuntimeError:
                continue
            if m or s:
                title = (item.get("title") or title).strip()
                area = area or _to_wgs84_extent_from_item(item)
                maps += m
                services += s
                break
        if not maps and not services:
            raise RuntimeError("No web map found behind this link. If it is a story map or a scene, "
                               "open the map inside it and paste that link instead.")
        for wm in maps:
            try:
                data = _item_data(base, wm)
                wm_item = _item(base, wm)
            except PermissionError:
                skipped["private"].append("web map " + wm)
                continue
            webmaps[wm] = data
            area = area or _to_wgs84_extent_from_webmap(data) or _to_wgs84_extent_from_item(wm_item)
            group = "Layers" if len(maps) == 1 else (wm_item.get("title") or wm)
            _walk(data.get("operationalLayers"), group, entries, skipped)
            for t in data.get("tables") or []:
                if t.get("url") and SERVICE_RE.match(t["url"]):
                    entries.append({"url": t["url"], "title": (t.get("title") or "Table").strip(),
                                    "group": "Tables", "where": (t.get("layerDefinition") or {}).get("definitionExpression")})
        for s in services:
            m = SERVICE_RE.match(s)
            if m:
                entries.append({"service": m.group(1), "title": title, "group": title, "sub": {}})

    # expand whole services into their layers
    expanded = []
    for e in entries:
        if "service" in e:
            try:
                for s in _service_layers(e["service"]):
                    lid = s["url"].rsplit("/", 1)[1]
                    expanded.append({"url": s["url"], "title": s["name"], "group": f"{e['group']} / {e['title']}"
                                     if e["group"] != e["title"] else e["group"], "where": e["sub"].get(lid)})
            except PermissionError:
                skipped["private"].append(e["title"])
            except RuntimeError:
                skipped["other"].append(e["title"])
        else:
            expanded.append(e)

    def info(e):
        if e.get("embedded"):
            return e, None, None, None
        try:
            meta, total = _layer_info(e)
            return e, meta, total, None
        except PermissionError:
            return e, None, None, "private"
        except RuntimeError as exc:
            return e, None, None, str(exc)

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(info, expanded))

    layers, seen = [], set()
    for e, meta, total, err in results:
        if err == "private":
            skipped["private"].append(e["title"])
            continue
        if err:
            skipped["other"].append(e["title"])
            continue
        key = e.get("url") or f"fc:{e['fc_layer']}:{e['fc_index']}"
        key_full = (key, e.get("where"))
        if key_full in seen:
            continue
        seen.add(key_full)
        geom = "table"
        if meta:
            geom = (meta.get("geometryType") or "table").replace("esriGeometry", "")
            if "Query" not in (meta.get("capabilities") or "Query"):
                skipped["other"].append(e["title"])
                continue
        layers.append({"key": f"{key}|{e.get('where') or ''}", "url": e.get("url"), "title": e["title"],
                       "group": e["group"], "where": e.get("where"), "geometry": geom, "count": total,
                       "big": bool(total and total > BIG_LAYER and area),
                       "embedded": bool(e.get("embedded")), "fc_layer": e.get("fc_layer"),
                       "fc_index": e.get("fc_index"), "zoning": is_zoning(e["title"] + " " + e["group"])})

    notes = []
    if skipped["private"]:
        notes.append(f"{len(skipped['private'])} layer(s) need a sign-in and can't be downloaded: "
                     + ", ".join(dict.fromkeys(skipped["private"])) + ".")
    if skipped["image"]:
        notes.append(f"{len(skipped['image'])} picture-only layer(s) have no data: "
                     + ", ".join(dict.fromkeys(skipped["image"])) + ".")
    if skipped["other"]:
        notes.append(f"{len(skipped['other'])} layer(s) can't be queried: " + ", ".join(dict.fromkeys(skipped["other"])) + ".")
    if any(l["big"] for l in layers):
        notes.append("Very large regional layers (marked 'map area only') are limited to the area the map opens on.")
    result = {"title": title, "layers": layers, "notes": notes, "area": area, "webmaps": webmaps}
    with _lock:
        _resolved[link] = (time.time(), result)
    return result


def _to_wgs84_extent_from_webmap(data):
    vp = ((data.get("initialState") or {}).get("viewpoint") or {}).get("targetGeometry")
    return _to_wgs84_extent(vp)


def _to_wgs84_extent_from_item(item):
    ext = item.get("extent")      # [[west, south], [east, north]]
    try:
        (w, s), (e, n) = ext
        return (w, s, e, n) if w < e and s < n else None
    except (TypeError, ValueError):
        return None


def is_zoning(text):
    t = text.lower()
    return any(k in t for k in ZONING_WORDS) and not any(x in t for x in NOT_ZONING)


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


def _embedded(resolved, layer):
    """Features stored inside the web map itself (sketches, imported files)."""
    for data in resolved["webmaps"].values():
        stack = list(data.get("operationalLayers") or [])
        while stack:
            l = stack.pop()
            stack += l.get("layers") or [] if l.get("layerType") == "GroupLayer" else []
            if l.get("id") != layer["fc_layer"] or not l.get("featureCollection"):
                continue
            sub = (l["featureCollection"].get("layers") or [])[layer["fc_index"]]
            ldef = sub.get("layerDefinition") or {}
            fs = sub.get("featureSet") or {}
            sr = (ldef.get("spatialReference") or fs.get("spatialReference") or {})
            merc = (sr.get("latestWkid") or sr.get("wkid")) in (102100, 3857, 102113)
            feats = []
            for f in fs.get("features") or []:
                g = esri_to_geojson(f.get("geometry"))
                if g and merc:
                    g = {"type": g["type"], "coordinates": _merc_to_ll(g["coordinates"])}
                feats.append({"type": "Feature", "geometry": g, "properties": dict(f.get("attributes") or {})})
            return feats
    return []


def _merc_to_ll(c):
    if c and isinstance(c[0], (int, float)):
        return [c[0] / 6378137 * 180 / math.pi, math.degrees(2 * math.atan(math.exp(c[1] / 6378137)) - math.pi / 2)]
    return [_merc_to_ll(x) for x in c]


_meta_cache = {}             # layer url -> (time, metadata)


def _layer_meta(url):
    with _lock:
        hit = _meta_cache.get(url)
        if hit and time.time() - hit[0] < CACHE_TTL:
            return hit[1]
    meta = get_json(url)
    with _lock:
        _meta_cache[url] = (time.time(), meta)
    return meta


def _context(link, key):
    """Everything needed to query one layer of a resolved link."""
    res = resolve(link)
    layer = next((l for l in res["layers"] if l["key"] == key), None)
    if not layer:
        raise RuntimeError("Invalid ArcGIS layer. Load the layers again.")
    if layer["embedded"]:
        return {"res": res, "layer": layer}
    url = layer["url"]
    meta = _layer_meta(url)
    fields = meta.get("fields") or []
    adv = meta.get("advancedQueryCapabilities") or {}
    ctx = {
        "res": res, "layer": layer, "url": url,
        "page": max(1, min(int(meta.get("maxRecordCount") or 1000), 2000)),
        "use_geojson": "geojson" in (meta.get("supportedQueryFormats") or "").lower(),
        "paginates": bool(adv.get("supportsPagination")),
        "oid": meta.get("objectIdField") or next((f["name"] for f in fields
                                                    if f.get("type") == "esriFieldTypeOID"), None),
        "date_fields": {f["name"] for f in fields if f.get("type") == "esriFieldTypeDate"},
        "stats": bool(adv.get("supportsStatistics", meta.get("supportsStatistics"))),
    }
    base = {"where": layer["where"] or "1=1", "outFields": "*",
            "returnGeometry": "true" if meta.get("geometryType") else "false",
            "outSR": 4326, "f": "geojson" if ctx["use_geojson"] else "json"}
    note = None
    if layer["big"]:
        w, s, e, n = res["area"]
        base.update(geometry=json.dumps({"xmin": w, "ymin": s, "xmax": e, "ymax": n,
                                         "spatialReference": {"wkid": 4326}}),
                    geometryType="esriGeometryEnvelope", inSR=4326, spatialRel="esriSpatialRelIntersects")
        note = (f"This layer has {layer['count']:,} features in total, so only the ones in the map's area "
                f"were downloaded.")
    ctx["base"], ctx["note"] = base, note
    ctx["count_params"] = {k: v for k, v in base.items() if k not in ("outFields", "returnGeometry", "outSR", "f")}
    return ctx


def _convert(ctx, data):
    df = ctx["date_fields"]
    if ctx["use_geojson"]:
        return [{"type": "Feature", "geometry": f.get("geometry"),
                 "properties": _fix_dates(dict(f.get("properties") or {}), df)}
                for f in data.get("features", [])]
    return [{"type": "Feature", "geometry": esri_to_geojson(f.get("geometry")),
             "properties": _fix_dates(dict(f.get("attributes") or {}), df)}
            for f in data.get("features", [])]


def _count(ctx):
    return get_json(f"{ctx['url']}/query", dict(ctx["count_params"], returnCountOnly="true"), post=True)["count"]


def _ids(ctx, extra_where=None, timeout=120):
    p = dict(ctx["count_params"], returnIdsOnly="true")
    if extra_where:
        p["where"] = f"({p['where']}) AND ({extra_where})"
    return sorted(get_json(f"{ctx['url']}/query", p, post=True, timeout=timeout).get("objectIds") or [])


def plan_layer(link, key, chunk):
    """For a large layer, split it into ranges of about `chunk` features each.

    Returns None when the layer is small enough for a single download, otherwise
    {"total", "kind": "oid"|"offset", "ranges": [[lo, hi], ...], "note"}.
    "oid" ranges are inclusive OBJECTID ranges; "offset" ranges are [start, end) record offsets.
    """
    ctx = _context(link, key)
    if ctx["layer"]["embedded"]:
        return None
    total = _count(ctx)
    if not total or total <= CHUNK_OVER:
        return None
    chunk = max(1, min(int(chunk), ctx["page"]))    # one server request per range
    out = {"total": total, "note": ctx["note"]}
    if ctx["oid"]:
        ids = None
        try:
            ids = _ids(ctx, timeout=240)
        except RuntimeError:
            ids = None
        if ids:
            out.update(kind="oid", ranges=[[ids[i], ids[min(i + chunk, len(ids)) - 1]]
                                           for i in range(0, len(ids), chunk)])
            return out
        if ctx["stats"]:                      # no ID list: split the OBJECTID value range instead
            try:
                st = get_json(f"{ctx['url']}/query", dict(ctx["count_params"], outStatistics=json.dumps([
                    {"statisticType": "min", "onStatisticField": ctx["oid"], "outStatisticFieldName": "lo"},
                    {"statisticType": "max", "onStatisticField": ctx["oid"], "outStatisticFieldName": "hi"}])),
                    post=True)
                a = st["features"][0]["attributes"]
                lo, hi = int(a.get("lo", a.get("LO"))), int(a.get("hi", a.get("HI")))
                width = max(1, math.ceil(chunk * (hi - lo + 1) / total))
                out.update(kind="oid", ranges=[[v, min(v + width - 1, hi)] for v in range(lo, hi + 1, width)])
                return out
            except (RuntimeError, KeyError, IndexError, TypeError, ValueError):
                pass
    if ctx["paginates"]:
        out.update(kind="offset", ranges=[[i, min(i + chunk, total)] for i in range(0, total, chunk)])
        return out
    raise RuntimeError(f"This layer has {total:,} features, and its server can't be split into smaller "
                       "requests (no ID list, statistics or paging).")


def fetch_range(link, key, kind, lo, hi):
    """Download one range from plan_layer. Returns a list of GeoJSON features."""
    ctx = _context(link, key)
    if ctx["layer"]["embedded"]:
        raise RuntimeError("Invalid ArcGIS layer. Load the layers again.")
    url, page, base = ctx["url"], ctx["page"], ctx["base"]
    lo, hi = int(lo), int(hi)
    if kind == "offset":
        if not ctx["paginates"]:
            raise RuntimeError("This server does not support paging.")
        feats = []
        for off in range(lo, hi, page):
            p = dict(base, resultOffset=off, resultRecordCount=min(page, hi - off))
            if ctx["oid"]:
                p["orderByFields"] = ctx["oid"]
            feats += _convert(ctx, get_json(f"{url}/query", p, timeout=120, post=True))
        return feats
    if kind != "oid" or not ctx["oid"]:
        raise RuntimeError("Invalid range.")
    cond = f"{ctx['oid']} >= {lo} AND {ctx['oid']} <= {hi}"
    # Most ranges fit in one request. If the server cut the answer short, fetch by exact IDs.
    data = get_json(f"{url}/query", dict(base, where=f"({base['where']}) AND ({cond})"), timeout=120, post=True)
    feats = _convert(ctx, data)
    cut = data.get("exceededTransferLimit") or (data.get("properties") or {}).get("exceededTransferLimit")
    if not cut and len(feats) < page:
        return feats
    ids = _ids(ctx, cond)
    q = {k: v for k, v in base.items() if k not in ("where", "geometry", "geometryType", "inSR", "spatialRel")}
    feats = []
    for i in range(0, len(ids), page):
        chunk = ids[i:i + page]
        feats += _convert(ctx, get_json(f"{url}/query", dict(q, objectIds=",".join(map(str, chunk))),
                                        timeout=120, post=True))
    return feats


def fetch_layer(link, key):
    """Download one (small) layer of a resolved link in a single call. Returns (features, note).
    Layers over CHUNK_OVER features are downloaded with plan_layer / fetch_range instead."""
    ctx = _context(link, key)
    res, layer = ctx["res"], ctx["layer"]
    if layer["embedded"]:
        feats = _embedded(res, layer)
        return feats, "Features stored inside the web map." if feats else "This layer has no features."

    url, page, base, note, oid = ctx["url"], ctx["page"], ctx["base"], ctx["note"], ctx["oid"]
    total = _count(ctx)
    if not total:
        return [], "This layer has no features" + (" in the map's area." if layer["big"] else ".")

    if ctx["paginates"] and oid:
        def get_page(offset):
            p = dict(base, resultOffset=offset, resultRecordCount=page, orderByFields=oid)
            return _convert(ctx, get_json(f"{url}/query", p, timeout=120, post=True))
        chunks = range(0, total, page)
        fn = get_page
    else:
        ids = _ids(ctx)
        q = {k: v for k, v in base.items() if k not in ("where", "geometry", "geometryType", "inSR", "spatialRel")}

        def get_ids(chunk):
            return _convert(ctx, get_json(f"{url}/query", dict(q, objectIds=",".join(map(str, chunk))),
                                          timeout=120, post=True))
        chunks = [ids[i:i + page] for i in range(0, len(ids), page)]
        fn = get_ids

    with ThreadPoolExecutor(max_workers=4) as pool:
        features = [f for batch in pool.map(fn, chunks) for f in batch]
    if len(features) != total:
        note = ((note + " ") if note else "") + f"The server returned {len(features):,} of {total:,} features."
    return features, note