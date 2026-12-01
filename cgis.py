"""Core logic for CGIS "CommunityPal" maps (https://cgis.com/cpal/Default.aspx?CLIENT=<name>).

These maps run on Autodesk/OSGeo MapGuide. The page creates an anonymous MapGuide session; with
it we can read the map/layer definitions and select features through the public mapagent.
"""
import json
import re
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlparse

import requests

AGENT = "https://cgis.com/mapguide/mapagent/mapagent.fcgi"
PAGE = "https://cgis.com/cpal/Default.aspx"
HEADERS = {  # the site rejects non-browser user agents ("UnsupportedBrowser")
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"),
}
SESSION_RE = re.compile(r"mgSessionId\s*=\s*'([^']+)'")
XS = "{http://www.w3.org/2001/XMLSchema}"


# --------------------------------------------------------------------------
# Session / agent helpers
# --------------------------------------------------------------------------
def client_from_link(link):
    u = urlparse(link.strip())
    if not u.netloc.endswith("cgis.com"):
        raise ValueError("Please paste a cgis.com/cpal or cgis.com/publicmaps link.")
    q = {k.lower(): v for k, v in parse_qs(u.query).items()}
    client = (q.get("client") or q.get("c") or [None])[0]   # cpal uses CLIENT=, publicmaps c=
    if not client:
        raise ValueError("The link has no CLIENT=... (or c=...) part "
                         "(e.g. ?CLIENT=Tay%20Valley or ?c=EdwardsburghCardinal).")
    return client


def new_session(client):
    """Open the viewer page like a browser would and return the MapGuide session id."""
    s = requests.Session()
    r = s.get(PAGE, params={"CLIENT": client}, headers=HEADERS, timeout=60)
    r.raise_for_status()
    m = SESSION_RE.search(r.text)
    if not m:
        raise RuntimeError(f"No map session found for client '{client}'. "
                           "Check the CLIENT name in the link.")
    return m.group(1)


def agent_get(session_id, retries=3, stream=False, timeout=120, **params):
    params = {"VERSION": "1.0.0", "SESSION": session_id, **params}
    last = None
    for attempt in range(retries):
        try:
            r = requests.get(AGENT, params=params, headers=HEADERS, timeout=timeout,
                             stream=stream)
            r.raise_for_status()
            return r
        except requests.RequestException as exc:
            last = exc
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(str(last))


def get_resource(session_id, resource_id):
    r = agent_get(session_id, OPERATION="GETRESOURCECONTENT", RESOURCEID=resource_id,
                  FORMAT="text/xml")
    return ET.fromstring(r.content)


# --------------------------------------------------------------------------
# Discovery
# --------------------------------------------------------------------------
def _text(el, tag, default=""):
    child = el.find(tag)
    return (child.text or "").strip() if child is not None and child.text else default


def discover(client):
    """Return the vector layers of a client's maps. Tries the older CommunityPAL (MapGuide)
    viewer first, then the newer /publicmaps (SLIMS) viewer."""
    try:
        return discover_cpal(client)
    except RuntimeError as exc:
        if "No map session" not in str(exc):
            raise
        try:
            return discover_publicmaps(client)
        except Exception as exc2:
            raise RuntimeError(f"{exc} Also not a /publicmaps client ({exc2}).")


def discover_cpal(client):
    sid = new_session(client)
    appdef = get_resource(sid, f"Session:{sid}//CPal.ApplicationDefinition")

    # which map definitions does the viewer use, and under which view name
    map_defs = {}   # resource id -> [view names]
    for grp in appdef.iter("MapGroup"):
        view = grp.get("id", "")
        if view.endswith("_Overview"):
            continue
        for rid in grp.iter("ResourceId"):
            res = (rid.text or "").strip()
            if res.startswith("Library://") and res.endswith(".MapDefinition"):
                map_defs.setdefault(res, []).append(view)

    # map layers per map definition
    map_layers = []   # (view names, map layer element fields)
    for res, views in map_defs.items():
        mdef = get_resource(sid, res)
        for ml in mdef.iter("MapLayer"):
            map_layers.append({
                "views": views,
                "ld": _text(ml, "ResourceId"),
                "name": _text(ml, "Name"),
                "label": _text(ml, "LegendLabel"),
                "group": _text(ml, "Group"),
            })

    # layer definitions (feature source + class + filter)
    ld_ids = sorted({m["ld"] for m in map_layers if m["ld"]})

    def load_ld(res):
        try:
            root = get_resource(sid, res)
        except Exception as exc:
            return res, {"error": str(exc)}
        v = root.find("VectorLayerDefinition")
        if v is None:
            kind = root[0].tag if len(root) else "unknown"
            return res, {"unsupported": kind}
        return res, {
            "source": _text(v, "ResourceId"),
            "class": _text(v, "FeatureName"),
            "geometry": _text(v, "Geometry"),
            "filter": _text(v, "Filter"),
        }

    with ThreadPoolExecutor(max_workers=8) as pool:
        lds = dict(pool.map(load_ld, ld_ids))

    # one entry per distinct feature class+filter; remember every alias / view
    unique = {}
    for m in map_layers:
        info = lds.get(m["ld"], {})
        if "source" not in info:
            continue
        key = f"{info['source']}|{info['class']}|{info['filter']}"
        display = m["label"] or m["name"]
        ent = unique.setdefault(key, {
            "key": key, "name": display, "group": m["group"] or "(ungrouped)",
            "source": info["source"], "class": info["class"],
            "geometry": info["geometry"], "filter": info["filter"],
            "views": [], "aliases": [],
        })
        for v in m["views"]:
            if v not in ent["views"]:
                ent["views"].append(v)
        if display != ent["name"] and display not in ent["aliases"]:
            ent["aliases"].append(display)

    layers = sorted(unique.values(), key=lambda e: (e["group"].lower(), e["name"].lower()))
    skipped = sorted({m["name"] for m in map_layers
                      if "unsupported" in lds.get(m["ld"], {}) or "error" in lds.get(m["ld"], {})})
    return {"layers": layers, "views": sorted({v for vs in map_defs.values() for v in vs}),
            "skipped_non_vector": skipped}


# --------------------------------------------------------------------------
# Newer "publicmaps" (SLIMS) viewer: layer list is embedded in the page, geometry and
# attributes come from /api2/public/<client>/geometry/<datasetId>.geobuf
# --------------------------------------------------------------------------
PUBLIC_PAGE = "https://www.cgis.com/publicmaps/"
PUBLIC_API = "https://www.cgis.com/api2/public"


def discover_publicmaps(client):
    r = requests.get(PUBLIC_PAGE, params={"c": client}, headers=HEADERS, timeout=60)
    r.raise_for_status()
    i = r.text.find("window.preload")
    if i < 0:
        raise RuntimeError("no preload data in page")
    dec = json.JSONDecoder()
    j = r.text.index("client:", i) + len("client:")
    info, _ = dec.raw_decode(r.text[j:].lstrip())
    j = r.text.index("datasets:", i) + len("datasets:")
    datasets, _ = dec.raw_decode(r.text[j:].lstrip())

    layers, skipped = [], []
    for d in datasets.get("data", []):
        label = (d.get("label") or f"Dataset {d['id']}").strip()
        if not d.get("geom_col_id") or not d.get("columns"):   # basemaps / imagery
            skipped.append(label)
            continue
        layers.append({
            "key": f"publicmaps|{client}|{d['id']}", "name": label, "group": "(ungrouped)",
            "source": f"dataset {d['id']}", "class": label, "geometry": "", "filter": "",
            "views": [], "aliases": [],
            "backend": "publicmaps", "client": client, "dataset_id": d["id"],
            "timestamp": d.get("tileset_timestamp"),
            "columns": {c["id"]: c.get("name") or c["id"] for c in d["columns"]},
        })
    layers.sort(key=lambda e: e["name"].lower())
    views = sorted(v.get("shortname") for v in info.get("map_views", []) if v.get("shortname"))
    return {"layers": layers, "views": views, "skipped_non_vector": sorted(skipped)}


def _scale_coords(c, k):
    if c and isinstance(c[0], (int, float)):
        return [c[0] / k, c[1] / k]
    return [_scale_coords(i, k) for i in c]


def fetch_layer_publicmaps(layer, progress=None, cancelled=lambda: False):
    """Download one /publicmaps layer. Returns (features, warning_or_None)."""
    try:
        import geobuf
    except ImportError:
        raise RuntimeError("Install geobuf (pip install geobuf) to download /publicmaps layers.")
    url = f"{PUBLIC_API}/{layer['client']}/geometry/{layer['dataset_id']}.geobuf"
    r = requests.get(url, params={"t": layer.get("timestamp") or ""}, headers=HEADERS, timeout=600)
    r.raise_for_status()
    if cancelled():
        raise InterruptedError("cancelled")
    fc = geobuf.decode(r.content)
    cols = layer.get("columns", {})
    feats = []
    for f in fc.get("features", []):
        g = f.get("geometry")
        if g and _first_coord(g) > 360:   # this server leaves coordinates scaled by 1e6
            g = _reproject_scale(g, 1e6)
        props = {cols.get(k, k): v for k, v in (f.get("properties") or {}).items()
                 if k not in ("__key__", "__map_key__")}
        feats.append({"type": "Feature", "geometry": g, "properties": props})
    if progress:
        progress(len(feats))
    return feats, None


def _first_coord(geom):
    while geom.get("type") == "GeometryCollection":
        geom = geom["geometries"][0]
    c = geom["coordinates"]
    while c and not isinstance(c[0], (int, float)):
        c = c[0]
    return max(abs(c[0]), abs(c[1])) if c else 0


def _reproject_scale(geom, k):
    if geom["type"] == "GeometryCollection":
        return {"type": geom["type"], "geometries": [_reproject_scale(x, k) for x in geom["geometries"]]}
    return {"type": geom["type"], "coordinates": _scale_coords(geom["coordinates"], k)}


# --------------------------------------------------------------------------
# WKT -> GeoJSON
# --------------------------------------------------------------------------
_TOKEN = re.compile(r"\s*(\(|\)|,|[-+0-9.eE]+|[A-Za-z]+)")


class _WKT:
    def __init__(self, text):
        self.t = _TOKEN.findall(text)
        self.i = 0

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else None

    def next(self):
        tok = self.t[self.i]
        self.i += 1
        return tok

    def expect(self, tok):
        got = self.next()
        if got != tok:
            raise ValueError(f"WKT: expected {tok!r}, got {got!r}")

    def coord(self):
        nums = []
        while self.peek() not in (",", ")", None):
            nums.append(float(self.next()))
        return nums[:2] if len(nums) >= 2 else nums    # drop Z/M

    def coords_list(self):
        self.expect("(")
        out = [self.coord()]
        while self.peek() == ",":
            self.next()
            out.append(self.coord())
        self.expect(")")
        return out

    def nested(self, fn):
        self.expect("(")
        out = [fn()]
        while self.peek() == ",":
            self.next()
            out.append(fn())
        self.expect(")")
        return out

    def points(self):  # MULTIPOINT: "(1 2, 3 4)" or "((1 2), (3 4))"
        self.expect("(")
        out = []
        while True:
            if self.peek() == "(":
                self.next()
                out.append(self.coord())
                self.expect(")")
            else:
                out.append(self.coord())
            if self.peek() == ",":
                self.next()
                continue
            break
        self.expect(")")
        return out

    def geometry(self):
        kind = self.next().upper()
        if self.peek() and self.peek().upper() in ("Z", "M", "ZM"):
            self.next()
        if self.peek() and self.peek().upper() == "EMPTY":
            self.next()
            return None
        if kind == "POINT":
            self.expect("(")
            c = self.coord()
            self.expect(")")
            return {"type": "Point", "coordinates": c}
        if kind == "LINESTRING":
            return {"type": "LineString", "coordinates": self.coords_list()}
        if kind == "POLYGON":
            return {"type": "Polygon", "coordinates": self.nested(self.coords_list)}
        if kind == "MULTIPOINT":
            return {"type": "MultiPoint", "coordinates": self.points()}
        if kind == "MULTILINESTRING":
            return {"type": "MultiLineString", "coordinates": self.nested(self.coords_list)}
        if kind == "MULTIPOLYGON":
            return {"type": "MultiPolygon",
                    "coordinates": self.nested(lambda: self.nested(self.coords_list))}
        if kind == "GEOMETRYCOLLECTION":
            self.expect("(")
            geoms = [self.geometry()]
            while self.peek() == ",":
                self.next()
                geoms.append(self.geometry())
            self.expect(")")
            return {"type": "GeometryCollection", "geometries": [g for g in geoms if g]}
        raise ValueError(f"unsupported geometry type {kind}")


_WKT_START = re.compile(r"^\s*(POINT|LINESTRING|POLYGON|MULTI\w+|GEOMETRYCOLLECTION|CURVE\w*)\b", re.I)


def wkt_to_geojson(text):
    return _WKT(text).geometry()


# --------------------------------------------------------------------------
# Reprojection (only needed if a source is not already EPSG:4326)
# --------------------------------------------------------------------------
def source_crs(session_id, source):
    """Return (name, wkt) of the feature source's spatial context."""
    r = agent_get(session_id, OPERATION="GETSPATIALCONTEXTS", RESOURCEID=source, ACTIVEONLY="1")
    root = ET.fromstring(r.content)
    ctx = root.find("SpatialContext")
    if ctx is None:
        return None, None
    return _text(ctx, "CoordinateSystemName"), _text(ctx, "CoordinateSystemWkt")


def make_transformer(name, wkt):
    if name and name.upper() in ("EPSG:4326", "LL84", "WGS84"):
        return None
    if wkt and wkt.lstrip().upper().startswith("GEOGCS"):
        return None     # already lon/lat degrees (e.g. NAD83, ~1 m from WGS84)
    try:
        from pyproj import CRS, Transformer
    except ImportError:
        raise RuntimeError(f"Layer is in {name or 'an unknown CRS'}, not EPSG:4326. "
                           "Install pyproj (pip install pyproj) to reproject it.")
    src = CRS.from_wkt(wkt) if wkt else CRS.from_user_input(name)
    tr = Transformer.from_crs(src, "EPSG:4326", always_xy=True)
    return tr.transform


def _reproject(geom, fn):
    def walk(c):
        if c and isinstance(c[0], (int, float)):
            x, y = fn(c[0], c[1])
            return [x, y]
        return [walk(i) for i in c]
    if geom["type"] == "GeometryCollection":
        return {"type": geom["type"], "geometries": [_reproject(g, fn) for g in geom["geometries"]]}
    return {"type": geom["type"], "coordinates": walk(geom["coordinates"])}


# --------------------------------------------------------------------------
# Download
# --------------------------------------------------------------------------
_NUM = {"xs:int": int, "xs:short": int, "xs:long": int, "xs:byte": int,
        "xs:double": float, "xs:float": float, "xs:decimal": float}


def _convert(value, base):
    if value is None:
        return None
    conv = _NUM.get(base)
    if conv:
        try:
            return conv(value)
        except ValueError:
            return value
    if base == "xs:boolean":
        return value.strip().lower() in ("true", "1")
    return value


def fetch_layer(session_id, layer, progress=None, cancelled=lambda: False):
    """Download one layer as a list of GeoJSON features (EPSG:4326).
    Returns (features, warning_or_None)."""
    params = dict(OPERATION="SELECTFEATURES", RESOURCEID=layer["source"],
                  CLASSNAME=layer["class"])
    if layer.get("filter"):
        params["FILTER"] = layer["filter"]

    crs_name, crs_wkt = source_crs(session_id, layer["source"])
    transform = make_transformer(crs_name, crs_wkt)

    resp = agent_get(session_id, stream=True, timeout=600, **params)
    resp.raw.decode_content = True

    types = {}                      # property name -> xs type
    features, bad_geoms = [], 0
    geom_name = layer.get("geometry") or None
    for event, el in ET.iterparse(resp.raw, events=("end",)):
        if cancelled():
            resp.close()
            raise InterruptedError("cancelled")
        tag = el.tag
        if tag == XS + "element" and el.get("name"):
            res = el.find(f".//{XS}restriction")
            if res is not None:
                types[el.get("name")] = res.get("base")
        elif tag == "Feature":
            props, geom = {}, None
            for p in el.findall("Property"):
                name = _text(p, "Name")
                v = p.find("Value")
                val = v.text if v is not None else None
                if val is not None and (name == geom_name or
                                        (geom_name is None and _WKT_START.match(val))):
                    try:
                        geom = wkt_to_geojson(val)
                        if geom and transform:
                            geom = _reproject(geom, transform)
                    except Exception:
                        bad_geoms += 1
                    continue
                props[name] = _convert(val, types.get(name))
            features.append({"type": "Feature", "geometry": geom, "properties": props})
            el.clear()
            if progress and len(features) % 500 == 0:
                progress(len(features))
    if progress:
        progress(len(features))
    notes = []
    if bad_geoms:
        notes.append(f"{bad_geoms} geometries could not be converted")
    if (crs_wkt or "").lstrip().upper().startswith("GEOGCS") and \
            (crs_name or "").upper() not in ("EPSG:4326", "LL84", "WGS84") and \
            "WGS_1984" not in (crs_wkt or ""):
        notes.append("source is geographic NAD83 lon/lat, used as-is (about 1 m from WGS84)")
    return features, "; ".join(notes) or None


def safe_name(text):
    return re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_") or "layer"


def write_geojson(path, name, features):
    fc = {"type": "FeatureCollection", "name": name,
          "crs": {"type": "name", "properties": {"name": "urn:ogc:def:crs:OGC:1.3:CRS84"}},
          "features": features}
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(fc, fh)
