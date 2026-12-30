#!/usr/bin/env python3
"""
Geo Data Fetcher - multi-source GIS downloader (by Muhammad Junaid Baig)
===========================================================
Run locally:   python scraper.py      (opens http://localhost:8765)
Live:          deployed on Vercel through app.py

Sources (one tab each in the page):
  * Gridics / PropZone   map.gridics.com, propzone.gridics.com
  * CGIS                 cgis.com/cpal (?CLIENT=...) and cgis.com/publicmaps (?c=...)
  * AxisGIS              www.axisgis.com/<Town>/ or a gisserverN.axisgis.com MapServer link
  * CCGISC               maps.ccgisc.org/public/ (optionally #ViewName, e.g. #UrbanaZoningMap)
  * GeoViewer            <city>.geoviewer.io (planning layers only; cities set up in geoviewer_cities.json)
  * MapGeo               <town>.mapgeo.io (any dataset link; vector layers rebuilt from map tiles)
  * ArcGIS Online        <org>.maps.arcgis.com apps / web maps, Enterprise portals, FeatureServer/MapServer links
  * zoneomics            Paste a city map URL like that "https://www.zoneomics.com/zoning-maps/arkansas/fayetteville" or enter the city name with state "Fayetteville, Arkansas" 

The server fetches layer data and sends it to the browser in parts under 3.5 MB
(Vercel limit). The browser builds GeoJSON, CSV, Shapefile and the ZIP.

Requirements:  pip install -r requirements.txt

Accounts (live version)
-----------------------
    ADMIN_USER      your admin username (default: admin)
    ADMIN_PASSWORD  your admin password (APP_PASSWORD also works, for older setups)
    USERS           teammate accounts, created on the Admin page
    SESSION_HOURS   how long a login lasts (default 12)
Locally, with none of these set, the app opens without a login.
"""

import base64
import csv
import hashlib
import hmac
import html as html_lib
import os
import secrets
import io
import json
import math
import re
import socket
import sys
import threading
import time
import webbrowser
from collections import OrderedDict
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

try:
    import requests
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry
except ImportError:
    sys.exit("Missing package. Run:  pip install requests pyshp")

import cgis     # CGIS CommunityPAL / publicmaps logic
import axisgis  # AxisGIS (CAI Technologies) ArcGIS MapServer logic
import ccgisc   # Champaign County GIS Consortium public map logic
import geoviewer  # GeoViewer (geoviewer.io) planning layers from Mapbox tiles
import mapgeo     # MapGeo (<town>.mapgeo.io) layers from CARTO vector tiles
import arcgisonline  # ArcGIS Online / Enterprise apps and web maps (REST /query)
import zoneomics  # Zoneomics zoning tiles (user.zoneomics.com) 


API = "https://pr1-api.gridics.com/api/ui-api"
PAGE_SIZE = 100
PORT = 8765

ON_VERCEL = bool(os.environ.get("VERCEL"))
SERVER_MODE = bool(os.environ.get("PORT")) or ON_VERCEL
ADMIN_USER = (os.environ.get("ADMIN_USER") or "admin").strip().lower()
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD") or os.environ.get("APP_PASSWORD", "")
USERS_RAW = os.environ.get("USERS", "")
AUTH_ON = bool(ADMIN_PASSWORD or USERS_RAW.strip())
# Serverless platforms run several copies of the app, so the cookie-signing key
# must be the same everywhere: use SECRET_KEY if given, else derive it from the settings.
SECRET_KEY = (os.environ.get("SECRET_KEY")
              or (hashlib.sha256(("gridics-app:" + (ADMIN_PASSWORD or USERS_RAW)).encode()).hexdigest()
                  if AUTH_ON else secrets.token_hex(32))).encode()
MAX_RESPONSE = 4_300_000 if ON_VERCEL else None   # Vercel rejects responses over 4.5 MB
PAGE_BYTES = 3_500_000 if ON_VERCEL else 40_000_000  # size of each data part sent to the browser
SESSION_HOURS = float(os.environ.get("SESSION_HOURS", "12"))
COOKIE = "gz_session"
MAX_FAILS, FAIL_WINDOW = 8, 15 * 60          # 8 wrong passwords per 15 min per IP

KIND_ZONING = "Zoning districts"
KIND_OVERLAY = "Zoning overlays"
KIND_OTHER = "Other layers (land use, council districts, etc.)"
KIND_MZO = "Other map layers"
KIND_ORDER = {KIND_ZONING: 0, KIND_OVERLAY: 1, KIND_OTHER: 2, KIND_MZO: 3}

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"),
    "Referer": "https://map.gridics.com/",
    "Origin": "https://map.gridics.com",
    "Accept": "application/json, text/plain, */*",
}


# ============================================================================
# Gridics API
# ============================================================================

def make_session():
    s = requests.Session()
    s.headers.update(HEADERS)
    retry = Retry(total=5, backoff_factor=1.0, status_forcelist=[429, 500, 502, 503, 504],
                  allowed_methods=["GET"])
    adapter = HTTPAdapter(max_retries=retry, pool_connections=10, pool_maxsize=10)
    s.mount("https://", adapter)
    return s


SESSION = make_session()
_token = {"value": None, "exp": 0}
_token_lock = threading.Lock()
_geom_cache = {}


def _token_expiry(token):
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload)).get("exp")
    except Exception:
        return None


def get_token(state=None, city=None):
    """Gridics can serve a cached page with an expired token, so we add a
    unique query string to force a fresh page, and check the expiry date."""
    with _token_lock:
        if _token["value"] and _token["exp"] > time.time() + 300:
            return _token["value"]
        stamp = int(time.time() * 1000)
        tries = []
        if state and city:
            tries.append(f"https://map.gridics.com/us/{state}/{city}?_cb={stamp}")
        tries.append(f"https://map.gridics.com/?_cb={stamp + 1}")
        for url in tries:
            try:
                r = SESSION.get(url, timeout=60,
                                headers={"Cache-Control": "no-cache", "Pragma": "no-cache"})
                if r.status_code != 200:
                    continue
            except requests.RequestException:
                continue
            m = re.search(r'"gridicsApiPublicToken"\s*:\s*"([^"]+)"', r.text)
            if not m:
                continue
            exp = _token_expiry(m.group(1)) or (time.time() + 3600)
            if exp > time.time() + 60:
                _token.update(value=m.group(1), exp=exp)
                return m.group(1)
        raise RuntimeError("Could not get a valid access token from Gridics.")


def api_get(params, fields=("id", "title"), state=None, city=None):
    token = get_token(state, city)
    p = list(params.items()) + [("fields[]", f) for f in fields] + [("publicToken", token)]
    r = SESSION.get(API, params=p, timeout=120)
    r.raise_for_status()
    j = r.json()
    if isinstance(j, dict) and j.get("error"):
        if "expired" in str(j["error"]).lower():
            _token.update(value=None, exp=0)          # force a fresh token next time
        raise RuntimeError(f"Gridics: {j['error']}")
    return j


# ============================================================================
# URL -> place -> layers
# ============================================================================

def _strings_in(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _strings_in(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _strings_in(v)


def parse_map_url(url):
    """Handles  map.gridics.com/us/<st>/<city>  and
                propzone.gridics.com/city/us/<st>/<county>/<city>"""
    p = urlparse(url.strip())
    parts = [x.lower() for x in p.path.split("/") if x]
    state = city = None
    if "us" in parts:
        rest = parts[parts.index("us") + 1:]
        if len(rest) >= 2:
            state, city = rest[0], rest[-1]

    url_layers = []
    qs = parse_qs(p.query)
    if "layers" in qs:
        try:
            for s in _strings_in(json.loads(qs["layers"][0])):
                if s not in url_layers:
                    url_layers.append(s)
        except json.JSONDecodeError:
            pass
    place = next((l for l in url_layers if re.fullmatch(r"[a-z]{2}-state-place-\d+", l)), None)
    return {"state": state, "city": city, "url_layers": url_layers, "place": place}


def resolve_place(info):
    if info["place"]:
        return info["place"], None
    st, city = info["state"], info["city"]
    if not (st and city):
        raise RuntimeError("Could not read the state and city from this URL.")
    name = city.replace("-", " ")
    for title in dict.fromkeys([name.title(), name, name.title().replace("St ", "St. ")]):
        j = api_get({"rows": "20", "offset": "0", "skipRelates": "1", "type": "_place",
                     "action": "_place", "state_env": st, "title": title}, state=st, city=city)
        items = [i for i in (j.get("items") or [])
                 if str(i.get("id", "")).startswith(f"{st}-state-place-")]
        exact = [i for i in items if str(i.get("title", "")).lower() == title.lower()]
        pick = exact or items
        if pick:
            return pick[0]["id"], pick[0].get("title")
    raise RuntimeError(f"Could not find the place '{name.title()}' in {st.upper()}.")


def list_layers(place, state, city):
    raw, offset = [], 0
    while offset <= 20000:
        j = api_get({"rows": str(PAGE_SIZE), "offset": str(offset), "skipRelates": "1",
                     "type": "_land_use", "action": "_land_use", "state_env": state,
                     "place": place}, state=state, city=city)
        items = j.get("items") or []
        raw.extend(items)
        if len(items) < PAGE_SIZE:
            break
        offset += PAGE_SIZE

    # Gridics' own tags: which layers are base zoning and which are overlays
    typed = {}
    jurisdiction = ",".join([place] + [f"{place}-{n}" for n in range(1, 10)])
    for ltype, kind in (("municipal-zoning-code", KIND_ZONING),
                        ("municipal-zoning-overlay", KIND_OVERLAY)):
        try:
            j = api_get({"rows": "200", "offset": "0", "order_by": "title", "action": "_land_use",
                         "type": "_land_use", "state_env": state, "jurisdiction": jurisdiction,
                         "publicVisibility": "1", "land_use_type": ltype}, state=state, city=city)
        except Exception:
            continue
        for it in j.get("items") or []:
            if it.get("id"):
                typed.setdefault(it["id"], kind)
                raw.append(it)

    seen, out = set(), []
    for it in raw:
        lid = it.get("id")
        if not lid or lid in seen:
            continue
        seen.add(lid)
        if lid in typed:
            kind = typed[lid]
        elif re.search(r"-mzo-|_mzo_", lid):
            kind = KIND_MZO
        else:
            kind = KIND_OTHER
        out.append({"id": lid, "title": str(it.get("title") or lid), "kind": kind})
    out.sort(key=lambda l: (KIND_ORDER[l["kind"]], l["title"].lower()))
    return out


# ============================================================================
# Geometry + export
# ============================================================================

def _find_geom(obj):
    if isinstance(obj, dict):
        if "type" in obj and "coordinates" in obj:
            return obj
        for v in obj.values():
            g = _find_geom(v)
            if g:
                return g
    return None


def _round(c, nd=7):
    """7 decimals = about 1 cm; keeps files smaller without visible change."""
    if c and isinstance(c[0], (int, float)):
        return [round(v, nd) for v in c]
    return [_round(x, nd) for x in c]


def fetch_geometry(layer_id, state):
    if layer_id in _geom_cache:
        return _geom_cache[layer_id]
    j = api_get({"rows": "20", "offset": "0", "skipRelates": "1", "type": "_land_use",
                 "action": "_land_use", "state_env": state, "geometryFormat": "geojson",
                 "id": layer_id, "land_use": layer_id}, state=state)
    items = j.get("items") or []
    match = [i for i in items if i.get("id") == layer_id] or items
    geom = _find_geom(match[0].get("gisData")) if match else None
    if geom:
        geom = {"type": geom["type"], "coordinates": _round(geom["coordinates"])}
        _geom_cache[layer_id] = geom
    return geom


def clean_zone_name(text):
    """Title Case, no special characters, a repeated 'District' kept once at the end."""
    words = [w.capitalize() for w in re.sub(r"[^A-Za-z0-9 ]+", " ", text).split()]
    for suffix in ("District", "Zone", "Overlay"):
        if words.count(suffix) > 1:
            words = [w for w in words if w != suffix] + [suffix]
    out = []
    for w in words:
        if not out or out[-1] != w:
            out.append(w)
    return " ".join(out)


def _ring_area_m2(ring, lat0):
    kx = 111_320 * math.cos(math.radians(lat0))
    ky = 110_540
    pts = [(x * kx, y * ky) for x, y in ring]
    return abs(sum(pts[i][0] * pts[i - 1][1] - pts[i - 1][0] * pts[i][1]
                   for i in range(len(pts)))) / 2


def area_acres(geom):
    polys = (geom["coordinates"] if geom["type"] == "MultiPolygon"
             else [geom["coordinates"]] if geom["type"] == "Polygon" else [])
    total = 0.0
    for poly in polys:
        if not poly or not poly[0]:
            continue
        lat0 = sum(p[1] for p in poly[0]) / len(poly[0])
        total += _ring_area_m2(poly[0], lat0) - sum(_ring_area_m2(h, lat0) for h in poly[1:])
    return round(total / 4046.856, 3)


def make_props(layer, place):
    title = layer["title"]
    code, name = title, ""
    if " - " in title:
        code, name = [x.strip() for x in title.split(" - ", 1)]
    return {"zone_code": code, "zone_name": clean_zone_name(name) if name else "",
            "title": title, "layer_type": layer["kind"], "layer_id": layer["id"],
            "place_id": place}


def explode(geom):
    if geom["type"].startswith("Multi"):
        single = geom["type"][5:]
        return [{"type": single, "coordinates": c} for c in geom["coordinates"]]
    return [geom]


# ============================================================================
# Web page
# ============================================================================

PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Geo Data Fetcher</title>
<style>
  :root { --bg:#f6f7f9; --card:#fff; --line:#e3e6ea; --text:#1d2430; --muted:#6b7480;
          --accent:#1f6feb; --accent-dark:#1858c4; --err:#c62828; --ok:#2e7d32; }
  * { box-sizing:border-box; }
  body { margin:0; font:14px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; background:var(--bg); color:var(--text); }
  .wrap { max-width:1080px; margin:0 auto; padding:20px 24px 60px; }
  .userbar { text-align:right; font-size:13px; color:var(--muted); min-height:18px; }
  .userbar:empty { display:none; }
  .head { display:flex; justify-content:space-between; align-items:center; gap:20px; flex-wrap:wrap;
          padding:10px 0 18px; border-bottom:1px solid var(--line); }
  .brand h1 { font-size:26px; margin:0; letter-spacing:-.01em; }
  .byline { color:var(--muted); font-size:14px; margin-top:2px; }
  .tabs { display:flex; gap:4px; background:#e9edf2; padding:4px; border-radius:10px; flex-wrap:wrap; }
  .tab { padding:8px 16px; border:none; border-radius:8px; background:none; cursor:pointer;
         font-size:14px; color:var(--muted); }
  .tab:hover { color:var(--text); background:rgba(255,255,255,.55); }
  .tab.active { background:var(--card); color:var(--text); font-weight:600; box-shadow:0 1px 3px rgba(16,24,40,.12); }
  .card { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:18px; margin-top:16px; }
  .search { max-width:760px; margin:48px auto 0; padding:24px 26px; box-shadow:0 2px 10px rgba(16,24,40,.05); }
  .search h2 { font-size:17px; margin:0 0 14px; text-align:center; }
  .search .hint { text-align:center; }
  #status { text-align:center; }
  @media (max-width:720px) { .head { flex-direction:column; align-items:flex-start; } .search { margin-top:24px; } }
  .row { display:flex; gap:8px; }
  input[type=text] { flex:1; padding:10px 12px; border:1px solid var(--line); border-radius:8px; font-size:14px; }
  button { padding:9px 14px; border:1px solid var(--line); border-radius:8px; background:#fff; cursor:pointer; font-size:13px; }
  button:hover { background:#f0f2f5; }
  button.primary { background:var(--accent); border-color:var(--accent); color:#fff; font-weight:600; }
  button.primary:hover { background:var(--accent-dark); }
  button:disabled { opacity:.5; cursor:not-allowed; }
  .hint { color:var(--muted); font-size:12px; margin-top:6px; }
  #status { margin-top:12px; min-height:20px; color:var(--muted); white-space:pre-line; }
  #status.err { color:var(--err); } #status.ok { color:var(--ok); }
  #status button { margin-left:6px; padding:3px 10px; }
  .toolbar { display:flex; flex-wrap:wrap; gap:6px; align-items:center; margin-bottom:12px; }
  .toolbar input { flex:1; min-width:160px; padding:8px 10px; border:1px solid var(--line); border-radius:8px; }
  .group { margin-bottom:14px; }
  .group h3 { font-size:13px; margin:0 0 6px; display:flex; justify-content:space-between; align-items:center;
              color:var(--muted); text-transform:uppercase; letter-spacing:.03em; }
  .group h3 a { font-size:12px; color:var(--accent); cursor:pointer; text-transform:none; letter-spacing:0; margin-left:10px; }
  .list { display:grid; grid-template-columns:repeat(auto-fill,minmax(260px,1fr)); gap:4px 12px; }
  label.item { display:flex; gap:8px; align-items:flex-start; padding:5px 6px; border-radius:6px; cursor:pointer; }
  label.item:hover { background:#f3f5f8; }
  label.item input { margin-top:3px; }
  .code { color:var(--muted); font-size:11px; display:block; word-break:break-all; }
  .tag { font-size:10px; background:#e8f0fe; color:var(--accent); border-radius:4px; padding:0 5px; margin-left:4px; }
  .foot { display:flex; flex-wrap:wrap; gap:12px; align-items:flex-end; justify-content:space-between; border-top:1px solid var(--line); padding-top:12px; }
  .opts { display:flex; flex-direction:column; gap:4px; color:var(--muted); }
  .opts .fmt label { margin-right:14px; }
  #layersCard { display:none; margin-top:24px; }
  .meta { color:var(--muted); margin-bottom:12px; }
  .meta b { color:var(--text); }
</style></head>
<body><div class="wrap">
  <div class="userbar">{{USERBAR}}</div>
  <header class="head">
    <div class="brand">
      <h1>Geo Data Fetcher</h1>
      <div class="byline">Muhammad Junaid Baig</div>
    </div>
    <nav class="tabs" id="tabs"></nav>
  </header>

  <section class="card search">
    <h2 id="srcTitle"></h2>
    <div class="row">
      <input type="text" id="url" autofocus>
      <button class="primary" id="loadBtn">Load layers</button>
    </div>
    <div class="hint" id="hint"></div>
    <div id="status"></div>
  </section>

  <div class="card" id="layersCard">
    <div class="meta" id="meta"></div>
    <div class="toolbar" id="toolbar"></div>
    <div id="groups"></div>
    <div class="foot">
      <div class="opts">
        <div class="fmt">Formats:
          <label><input type="checkbox" id="fGeojson" checked> GeoJSON</label>
          <label><input type="checkbox" id="fCsv" checked> CSV</label>
          <label><input type="checkbox" id="fShp" checked> Shapefile</label>
        </div>
        <label><input type="checkbox" id="combine"> Also combine all selected layers into one file</label>
        <label><input type="checkbox" id="explode"> Split multi-part shapes into single parts</label>
      </div>
      <button class="primary" id="dlBtn" disabled>Download (0)</button>
    </div>
  </div>
</div>

<script>
// ---------------------------------------------------------------------------
// File writers: GeoJSON, CSV, Shapefile, ZIP. Run in the browser, no libraries.
// ---------------------------------------------------------------------------
const ENC = new TextEncoder();

function safeName(s) {
  return String(s).replace(/[^A-Za-z0-9]+/g, '_').replace(/^_+|_+$/g, '').slice(0, 80) || 'layer';
}

function toGeoJSON(name, features) {
  return ENC.encode(JSON.stringify({ type: 'FeatureCollection', name, features }));
}

function csvCell(v) {
  if (v === null || v === undefined) return '';
  if (typeof v === 'object') v = JSON.stringify(v);
  v = String(v);
  return /[",\r\n]/.test(v) ? '"' + v.replace(/"/g, '""') + '"' : v;
}

function propKeys(features) {
  const keys = new Map();
  for (const f of features) for (const k of Object.keys(f.properties || {})) keys.set(k, true);
  return [...keys.keys()];
}

function toCSV(features) {
  const keys = propKeys(features);
  const lines = [keys.concat(['geometry_type']).map(csvCell).join(',')];
  for (const f of features) {
    const p = f.properties || {};
    lines.push(keys.map(k => csvCell(p[k])).concat([csvCell(f.geometry ? f.geometry.type : '')]).join(','));
  }
  return ENC.encode('﻿' + lines.join('\r\n'));
}

// ---- Shapefile ------------------------------------------------------------
const WGS84_PRJ = 'GEOGCS["GCS_WGS_1984",DATUM["D_WGS_1984",SPHEROID["WGS_1984",6378137.0,298.257223563]],' +
                  'PRIMEM["Greenwich",0.0],UNIT["Degree",0.0174532925199433]]';
const FAMILY = { Point: 'points', MultiPoint: 'multipoints', LineString: 'lines',
                 MultiLineString: 'lines', Polygon: 'polygons', MultiPolygon: 'polygons' };
const SHP_TYPE = { points: 1, multipoints: 8, lines: 3, polygons: 5 };

function ringArea(r) {          // > 0 counter-clockwise, < 0 clockwise
  let a = 0;
  for (let i = 0, j = r.length - 1; i < r.length; j = i++) a += (r[j][0] - r[i][0]) * (r[j][1] + r[i][1]);
  return a / 2;
}
function closeRing(r) {
  const a = r[0], b = r[r.length - 1];
  return (a[0] === b[0] && a[1] === b[1]) ? r : r.concat([a]);
}
function shpParts(g) {           // list of point arrays, rings oriented for Shapefile
  if (g.type === 'LineString') return [g.coordinates];
  if (g.type === 'MultiLineString') return g.coordinates;
  const polys = g.type === 'Polygon' ? [g.coordinates] : g.coordinates;
  const parts = [];
  for (const poly of polys) poly.forEach((ring, i) => {
    if (!ring || ring.length < 3) return;
    let r = closeRing(ring);
    const cw = ringArea(r) < 0;
    if ((i === 0 && !cw) || (i > 0 && cw)) r = r.slice().reverse();   // outer clockwise, holes ccw
    parts.push(r);
  });
  return parts;
}

function bboxOf(points, box) {
  for (const p of points) {
    if (p[0] < box[0]) box[0] = p[0]; if (p[1] < box[1]) box[1] = p[1];
    if (p[0] > box[2]) box[2] = p[0]; if (p[1] > box[3]) box[3] = p[1];
  }
  return box;
}

function shpRecordContent(family, g) {
  if (family === 'points') {
    const b = new DataView(new ArrayBuffer(20));
    b.setInt32(0, 1, true); b.setFloat64(4, g.coordinates[0], true); b.setFloat64(12, g.coordinates[1], true);
    return { bytes: new Uint8Array(b.buffer), box: [g.coordinates[0], g.coordinates[1], g.coordinates[0], g.coordinates[1]] };
  }
  if (family === 'multipoints') {
    const pts = g.coordinates, box = bboxOf(pts, [Infinity, Infinity, -Infinity, -Infinity]);
    const b = new DataView(new ArrayBuffer(40 + 16 * pts.length));
    b.setInt32(0, 8, true); box.forEach((v, i) => b.setFloat64(4 + 8 * i, v, true));
    b.setInt32(36, pts.length, true);
    pts.forEach((p, i) => { b.setFloat64(40 + 16 * i, p[0], true); b.setFloat64(48 + 16 * i, p[1], true); });
    return { bytes: new Uint8Array(b.buffer), box };
  }
  const parts = shpParts(g).filter(p => p.length);
  const nPts = parts.reduce((n, p) => n + p.length, 0);
  const box = [Infinity, Infinity, -Infinity, -Infinity];
  parts.forEach(p => bboxOf(p, box));
  const b = new DataView(new ArrayBuffer(44 + 4 * parts.length + 16 * nPts));
  b.setInt32(0, SHP_TYPE[family], true); box.forEach((v, i) => b.setFloat64(4 + 8 * i, v, true));
  b.setInt32(36, parts.length, true); b.setInt32(40, nPts, true);
  let off = 44 + 4 * parts.length, idx = 0;
  parts.forEach((p, i) => {
    b.setInt32(44 + 4 * i, idx, true);
    for (const pt of p) { b.setFloat64(off, pt[0], true); b.setFloat64(off + 8, pt[1], true); off += 16; }
    idx += p.length;
  });
  return { bytes: new Uint8Array(b.buffer), box };
}

function shpHeader(type, fileBytes, box) {
  const h = new DataView(new ArrayBuffer(100));
  h.setInt32(0, 9994, false); h.setInt32(24, fileBytes / 2, false);
  h.setInt32(28, 1000, true); h.setInt32(32, type, true);
  box.forEach((v, i) => h.setFloat64(36 + 8 * i, isFinite(v) ? v : 0, true));
  return new Uint8Array(h.buffer);
}

function dbfText(s, width) {
  let b = ENC.encode(s);
  if (b.length > width) {
    let cut = width;
    while (cut > 0 && (b[cut] & 0xC0) === 0x80) cut--;      // don't split a character
    b = b.slice(0, cut);
  }
  return b;
}

function dbfFields(features) {
  const used = new Set(), fields = [];
  for (const key of propKeys(features).slice(0, 255)) {
    let base = key.replace(/[^A-Za-z0-9_]/g, '_').slice(0, 10) || 'FIELD', name = base, n = 1;
    while (used.has(name.toUpperCase())) { const sfx = String(n++); name = base.slice(0, 10 - sfx.length) + sfx; }
    used.add(name.toUpperCase());
    const vals = features.map(f => (f.properties || {})[key]).filter(v => v !== null && v !== undefined && v !== '');
    let type = 'C', len = 1, dec = 0;
    if (vals.length && vals.every(v => typeof v === 'boolean')) { type = 'L'; len = 1; }
    else if (vals.length && vals.every(v => typeof v === 'number' && isFinite(v))) {
      dec = vals.every(Number.isInteger) ? 0 : 6;
      len = Math.max(1, ...vals.map(v => v.toFixed(dec).length));
      if (len > 19) { type = 'C'; dec = 0; } else type = 'N';
    }
    if (type === 'C') {
      len = Math.min(254, Math.max(1, ...vals.map(v => ENC.encode(typeof v === 'object' ? JSON.stringify(v) : String(v)).length)));
    }
    fields.push({ key, name, type, len, dec });
  }
  return fields;
}

function toDBF(features) {
  const fields = dbfFields(features);
  const recLen = 1 + fields.reduce((n, f) => n + f.len, 0), hdrLen = 32 + 32 * fields.length + 1;
  const buf = new Uint8Array(hdrLen + recLen * features.length + 1);
  const dv = new DataView(buf.buffer), now = new Date();
  buf[0] = 3; buf[1] = now.getFullYear() - 1900; buf[2] = now.getMonth() + 1; buf[3] = now.getDate();
  dv.setUint32(4, features.length, true); dv.setUint16(8, hdrLen, true); dv.setUint16(10, recLen, true);
  fields.forEach((f, i) => {
    const o = 32 + 32 * i;
    buf.set(ENC.encode(f.name), o);
    buf[o + 11] = f.type.charCodeAt(0); buf[o + 16] = f.len; buf[o + 17] = f.dec;
  });
  buf[hdrLen - 1] = 0x0D;
  let o = hdrLen;
  for (const feat of features) {
    buf.fill(0x20, o, o + recLen);
    let c = o + 1;
    const p = feat.properties || {};
    for (const f of fields) {
      const v = p[f.key];
      if (v !== null && v !== undefined && v !== '') {
        let b;
        if (f.type === 'N') { const s = Number(v).toFixed(f.dec); b = ENC.encode(s.padStart(f.len, ' ')); }
        else if (f.type === 'L') b = ENC.encode(v ? 'T' : 'F');
        else b = dbfText(typeof v === 'object' ? JSON.stringify(v) : String(v), f.len);
        buf.set(b.slice(0, f.len), c);
      } else if (f.type === 'L') buf[c] = 0x3F;   // '?'
      c += f.len;
    }
    o += recLen;
  }
  buf[o] = 0x1A;
  return buf;
}

// Returns [{suffix, shp, shx, dbf}] - one set per geometry family in the layer.
function toShapefiles(features) {
  const groups = {};
  for (const f of features) {
    const fam = f.geometry && FAMILY[f.geometry.type];
    if (fam) (groups[fam] = groups[fam] || []).push(f);
  }
  const fams = Object.keys(groups);
  return fams.map(fam => {
    const feats = groups[fam], recs = [], box = [Infinity, Infinity, -Infinity, -Infinity];
    for (const f of feats) { const r = shpRecordContent(fam, f.geometry); recs.push(r.bytes); bboxOf([[r.box[0], r.box[1]], [r.box[2], r.box[3]]], box); }
    const shpLen = 100 + recs.reduce((n, r) => n + 8 + r.length, 0);
    const shp = new Uint8Array(shpLen), shx = new Uint8Array(100 + 8 * recs.length);
    const type = SHP_TYPE[fam];
    shp.set(shpHeader(type, shpLen, box), 0); shx.set(shpHeader(type, shx.length, box), 0);
    const sv = new DataView(shp.buffer), xv = new DataView(shx.buffer);
    let off = 100;
    recs.forEach((r, i) => {
      sv.setInt32(off, i + 1, false); sv.setInt32(off + 4, r.length / 2, false);
      shp.set(r, off + 8);
      xv.setInt32(100 + 8 * i, off / 2, false); xv.setInt32(104 + 8 * i, r.length / 2, false);
      off += 8 + r.length;
    });
    return { suffix: fams.length > 1 ? '_' + fam : '', shp, shx, dbf: toDBF(feats) };
  });
}

// ---- ZIP --------------------------------------------------------------------
const CRC_TABLE = (() => { const t = new Uint32Array(256);
  for (let n = 0; n < 256; n++) { let c = n; for (let k = 0; k < 8; k++) c = c & 1 ? 0xEDB88320 ^ (c >>> 1) : c >>> 1; t[n] = c >>> 0; }
  return t; })();
function crc32(d) { let c = 0xFFFFFFFF; for (let i = 0; i < d.length; i++) c = CRC_TABLE[(c ^ d[i]) & 0xFF] ^ (c >>> 8); return (c ^ 0xFFFFFFFF) >>> 0; }

async function deflateRaw(data) {
  if (typeof CompressionStream === 'undefined') return null;
  try {
    const stream = new Blob([data]).stream().pipeThrough(new CompressionStream('deflate-raw'));
    return new Uint8Array(await new Response(stream).arrayBuffer());
  } catch (e) { return null; }
}

// files: [{name, data: Uint8Array}] -> Blob
async function makeZip(files) {
  const parts = [], central = [];
  let offset = 0;
  const now = new Date();
  const dtime = (now.getHours() << 11) | (now.getMinutes() << 5) | (now.getSeconds() >> 1);
  const ddate = ((now.getFullYear() - 1980) << 9) | ((now.getMonth() + 1) << 5) | now.getDate();
  for (const f of files) {
    const name = ENC.encode(f.name), crc = crc32(f.data);
    let body = await deflateRaw(f.data), method = 8;
    if (!body || body.length >= f.data.length) { body = f.data; method = 0; }
    const lh = new DataView(new ArrayBuffer(30));
    lh.setUint32(0, 0x04034b50, true); lh.setUint16(4, 20, true); lh.setUint16(6, 0x0800, true);
    lh.setUint16(8, method, true); lh.setUint16(10, dtime, true); lh.setUint16(12, ddate, true);
    lh.setUint32(14, crc, true); lh.setUint32(18, body.length, true); lh.setUint32(22, f.data.length, true);
    lh.setUint16(26, name.length, true); lh.setUint16(28, 0, true);
    const ch = new DataView(new ArrayBuffer(46));
    ch.setUint32(0, 0x02014b50, true); ch.setUint16(4, 20, true); ch.setUint16(6, 20, true);
    ch.setUint16(8, 0x0800, true); ch.setUint16(10, method, true); ch.setUint16(12, dtime, true);
    ch.setUint16(14, ddate, true); ch.setUint32(16, crc, true); ch.setUint32(20, body.length, true);
    ch.setUint32(24, f.data.length, true); ch.setUint16(28, name.length, true); ch.setUint32(42, offset, true);
    parts.push(new Uint8Array(lh.buffer), name, body);
    central.push(new Uint8Array(ch.buffer), name);
    offset += 30 + name.length + body.length;
  }
  const cdSize = central.reduce((n, p) => n + p.length, 0);
  const end = new DataView(new ArrayBuffer(22));
  end.setUint32(0, 0x06054b50, true); end.setUint16(8, files.length, true); end.setUint16(10, files.length, true);
  end.setUint32(12, cdSize, true); end.setUint32(16, offset, true);
  return new Blob([...parts, ...central, new Uint8Array(end.buffer)], { type: 'application/zip' });
}

// Adds GeoJSON / CSV / Shapefile for one set of features to `files`.
function addLayerFiles(files, base, name, features, fmt) {
  if (fmt.geojson) files.push({ name: base + '.geojson', data: toGeoJSON(name, features) });
  if (fmt.csv) files.push({ name: base + '.csv', data: toCSV(features) });
  if (fmt.shp) for (const s of toShapefiles(features)) {
    const b = base + s.suffix;
    files.push({ name: b + '.shp', data: s.shp }, { name: b + '.shx', data: s.shx },
               { name: b + '.dbf', data: s.dbf }, { name: b + '.prj', data: ENC.encode(WGS84_PRJ) },
               { name: b + '.cpg', data: ENC.encode('UTF-8') });
  }
}
</script>
<script>
const SOURCES = {{SOURCES_JSON}};
const $ = s => document.querySelector(s);
const state = {};                 // per tab: {url, data, selected:Set, filter, combine}
SOURCES.forEach(s => state[s.id] = { url: '', data: null, selected: new Set(), filter: '', combine: null });
let current = SOURCES[0].id;
try { const t = localStorage.getItem('gz_tab'); if (state[t]) current = t; } catch (e) {}
let busy = false;

function esc(s) { return String(s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
function status(msg, cls) { const s = $('#status'); s.textContent = msg; s.className = cls || ''; }
const src = id => SOURCES.find(s => s.id === id);

async function post(path, body) {
  const r = await fetch(path, { method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body) });
  if (r.status === 401) { location.href = '/login'; throw new Error('Session expired, please log in again.'); }
  let j = null;
  try { j = await r.json(); } catch (e) {}
  if (!r.ok) throw new Error((j && j.error) || r.statusText || 'Request failed');
  return j;
}

// ---- tabs ------------------------------------------------------------------
function renderTabs() {
  $('#tabs').innerHTML = SOURCES.map(s =>
    `<button class="tab ${s.id === current ? 'active' : ''}" data-tab="${s.id}">${esc(s.label)}</button>`).join('');
}
function switchTab(id) {
  if (busy) return;
  state[current].url = $('#url').value;
  state[current].filter = $('#filter') ? $('#filter').value : '';
  current = id;
  try { localStorage.setItem('gz_tab', id); } catch (e) {}
  const s = src(id), st = state[id];
  $('#url').value = st.url; $('#url').placeholder = s.placeholder; $('#hint').textContent = s.hint;
  $('#srcTitle').textContent = 'Fetch data from ' + s.label;
  status('');
  renderTabs(); renderLayers();
}

// ---- load ------------------------------------------------------------------
async function loadLayers() {
  const url = $('#url').value.trim();
  if (!url) { status('Paste a map link first.', 'err'); return; }
  const here = src(current);
  const other = SOURCES.find(s => s.id !== current && url.includes(s.match));
  if (!url.includes(here.match) && other) {
    const st = $('#status'); st.className = 'err';
    st.innerHTML = `This looks like a ${esc(other.label)} link.<button id="goOther">Open in the ${esc(other.label)} tab</button>`;
    $('#goOther').onclick = () => { const u = $('#url').value; switchTab(other.id); $('#url').value = u; loadLayers(); };
    return;
  }
  const tab = current, st = state[tab];
  $('#loadBtn').disabled = true; busy = true;
  status('Connecting and loading layers...');
  try {
    const data = await post('/api/layers', { source: tab, url });
    st.url = url; st.data = data; st.selected = new Set(); st.filter = ''; st.combine = data.combine;
    data.layers.forEach(l => { if (l.inUrl) st.selected.add(l.id); });
    if (tab === current) {
      renderLayers();
      status(`Loaded ${data.layers.length} layers.` + (data.notes && data.notes.length ? ' ' + data.notes.join(' ') : ''), 'ok');
    }
  } catch (e) {
    if (tab === current) status('Error: ' + e.message, 'err');
  } finally { $('#loadBtn').disabled = false; busy = false; }
}

// ---- layer list --------------------------------------------------------------
function matches(l, q) { return !q || l.title.toLowerCase().includes(q) || String(l.code).toLowerCase().includes(q) || String(l.group).toLowerCase().includes(q); }

function renderLayers() {
  const st = state[current], d = st.data;
  if (!d) { $('#layersCard').style.display = 'none'; return; }
  $('#layersCard').style.display = 'block';
  $('#meta').innerHTML = `<b>${esc(d.title)}</b> · ${esc(d.subtitle || '')} · ${d.layers.length} layers`;
  const quick = (d.quick || []).map((q, i) => `<button data-quick="${i}">${esc(q.label)}</button>`).join('');
  $('#toolbar').innerHTML = quick + '<button data-pick="all">All</button><button data-pick="none">None</button>' +
    `<input type="text" id="filter" placeholder="Filter layers..." value="${esc(st.filter)}">`;
  $('#filter').addEventListener('input', () => { st.filter = $('#filter').value; renderList(); });
  $('#combine').checked = st.combine === null ? !!d.combine : st.combine;
  renderList();
}

function renderList() {
  const st = state[current], d = st.data, q = st.filter.trim().toLowerCase();
  const groups = {};
  d.layers.forEach(l => { if (matches(l, q)) (groups[l.group] = groups[l.group] || []).push(l); });
  let html = '';
  for (const g of d.groups) {
    const items = groups[g];
    if (!items) continue;
    const nSel = items.filter(l => st.selected.has(l.id)).length;
    html += `<div class="group"><h3><span>${esc(g)} (${nSel}/${items.length})</span>
      <span><a data-gall="${esc(g)}">select all</a><a data-gnone="${esc(g)}">clear</a></span></h3><div class="list">`;
    for (const l of items) {
      html += `<label class="item"><input type="checkbox" data-id="${esc(l.id)}" ${st.selected.has(l.id) ? 'checked' : ''}>
        <span>${esc(l.title)}${l.inUrl ? '<span class="tag">in URL</span>' : ''}${l.zoning ? '<span class="tag">zoning</span>' : ''}<span class="code">${esc(l.code)}</span></span></label>`;
    }
    html += '</div></div>';
  }
  $('#groups').innerHTML = html || '<p class="meta">No layers match the filter.</p>';
  $('#dlBtn').textContent = `Download (${st.selected.size})`;
  $('#dlBtn').disabled = st.selected.size === 0 || busy;
}

// ---- download --------------------------------------------------------------
async function fetchLayer(tab, d, layer, explode, onPart) {
  let page = 0, pages = 1, note = null;
  const feats = [];
  while (page < pages) {
    const j = await post('/api/features', { source: tab, meta: d.meta, layer: layer.payload, page, explode });
    pages = j.pages; note = j.note;
    for (const f of j.features) feats.push(f);
    page++;
    onPart(page, pages, feats.length);
  }
  return { features: feats, note };
}

async function download() {
  const tab = current, st = state[tab], d = st.data;
  const layers = d.layers.filter(l => st.selected.has(l.id));
  const fmt = { geojson: $('#fGeojson').checked, csv: $('#fCsv').checked, shp: $('#fShp').checked };
  if (!fmt.geojson && !fmt.csv && !fmt.shp) { status('Choose at least one format.', 'err'); return; }
  const explode = $('#explode').checked, combine = $('#combine').checked;
  busy = true; $('#dlBtn').disabled = true; $('#loadBtn').disabled = true;
  const results = [], failed = [], progress = {};
  const show = () => status(`Downloading ${layers.length} layer(s)...\n` +
    Object.entries(progress).map(([t, p]) => `• ${t}: ${p}`).join('\n'));
  try {
    let next = 0;
    async function worker() {
      while (next < layers.length) {
        const l = layers[next++];
        progress[l.title] = 'starting'; show();
        try {
          const r = await fetchLayer(tab, d, l, explode, (p, n, c) => {
            progress[l.title] = n > 1 ? `part ${p} of ${n}, ${c.toLocaleString()} features` : `${c.toLocaleString()} features`;
            show();
          });
          results.push({ layer: l, ...r });
          progress[l.title] = `done, ${r.features.length.toLocaleString()} features`;
        } catch (e) {
          failed.push(`${l.title}: ${e.message}`);
          progress[l.title] = 'failed';
        }
        show();
      }
    }
    await Promise.all([worker(), worker()]);
    if (!results.length) throw new Error('Nothing was downloaded.\n' + failed.join('\n'));

    status('Building files...');
    results.sort((a, b) => layers.indexOf(a.layer) - layers.indexOf(b.layer));
    const folder = safeName(d.title), files = [];
    const used = new Set();
    for (const r of results) {
      let n = safeName(r.layer.title), k = 2;
      while (used.has(n)) n = safeName(r.layer.title) + '_' + k++;
      used.add(n);
      addLayerFiles(files, `${folder}/${n}`, r.layer.title, r.features, fmt);
    }
    if (combine && results.length > 1) {
      const all = [];
      for (const r of results) for (const f of r.features)
        all.push({ type: 'Feature', geometry: f.geometry, properties: { layer: r.layer.title, ...(f.properties || {}) } });
      addLayerFiles(files, `${folder}/_all_selected_layers`, d.title + ' - all layers', all, fmt);
    }
    const notes = results.filter(r => r.note).map(r => `${r.layer.title}: ${r.note}`);
    const readme = [`Source: ${st.url}`, `Downloaded: ${new Date().toISOString()}`,
      `Layers: ${results.length}`, 'Coordinates: WGS84 (EPSG:4326)', '']
      .concat(notes.length ? ['Notes:', ...notes, ''] : [])
      .concat(failed.length ? ['Not downloaded:', ...failed, ''] : []);
    files.push({ name: `${folder}/README.txt`, data: ENC.encode(readme.join('\r\n')) });

    const blob = await makeZip(files);
    const stamp = new Date().toISOString().slice(0, 16).replace(/[-:T]/g, '');
    const name = `${folder}_${results.length === 1 ? safeName(results[0].layer.title) : 'layers'}_${stamp}.zip`;
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob); a.download = name;
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 10000);
    const total = results.reduce((n, r) => n + r.features.length, 0);
    status(`Saved ${name} (${(blob.size / 1e6).toFixed(1)} MB, ${total.toLocaleString()} features).` +
           (failed.length ? '\nNot downloaded:\n' + failed.join('\n') : ''), failed.length ? 'err' : 'ok');
  } catch (e) {
    status('Error: ' + e.message, 'err');
  } finally {
    busy = false; $('#loadBtn').disabled = false; renderList();
  }
}

// ---- events ------------------------------------------------------------------
$('#tabs').addEventListener('click', e => { const t = e.target.dataset.tab; if (t && t !== current) switchTab(t); });
$('#loadBtn').onclick = loadLayers;
$('#url').addEventListener('keydown', e => { if (e.key === 'Enter') loadLayers(); });
$('#dlBtn').onclick = download;
$('#combine').addEventListener('change', () => { state[current].combine = $('#combine').checked; });
$('#toolbar').addEventListener('click', e => {
  const st = state[current], d = st.data;
  if (!d) return;
  if (e.target.dataset.pick === 'all') d.layers.forEach(l => st.selected.add(l.id));
  else if (e.target.dataset.pick === 'none') st.selected.clear();
  else if (e.target.dataset.quick !== undefined) {
    const q = d.quick[+e.target.dataset.quick];
    st.selected.clear();
    d.layers.forEach(l => { if ((q.group && l.group === q.group) || (q.inUrl && l.inUrl) || (q.zoning && l.zoning)) st.selected.add(l.id); });
  } else return;
  renderList();
});
$('#groups').addEventListener('change', e => {
  const id = e.target.dataset.id, st = state[current];
  if (!id) return;
  e.target.checked ? st.selected.add(id) : st.selected.delete(id);
  renderList();
});
$('#groups').addEventListener('click', e => {
  const g = e.target.dataset.gall || e.target.dataset.gnone, st = state[current];
  if (!g) return;
  const q = st.filter.trim().toLowerCase();
  st.data.layers.filter(l => l.group === g && matches(l, q))
    .forEach(l => e.target.dataset.gall ? st.selected.add(l.id) : st.selected.delete(l.id));
  renderList();
});
switchTab(current);
</script>
</body></html>
"""

LOGIN_PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sign in - Geo Data Fetcher</title>
<style>
  * { box-sizing:border-box; }
  body { margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center;
         font:14px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; background:#f6f7f9; color:#1d2430; }
  form { background:#fff; border:1px solid #e3e6ea; border-radius:12px; padding:28px; width:340px; }
  h1 { font-size:19px; margin:0 0 4px; }
  p { color:#6b7480; margin:0 0 18px; }
  input { width:100%; padding:10px 12px; border:1px solid #e3e6ea; border-radius:8px; font-size:14px; margin-bottom:12px; }
  button { width:100%; padding:10px; border:0; border-radius:8px; background:#1f6feb; color:#fff; font-weight:600; font-size:14px; cursor:pointer; }
  button:hover { background:#1858c4; }
  .err { color:#c62828; margin-bottom:12px; min-height:1em; }
</style></head>
<body>
<form method="post" action="/login">
  <h1>Geo Data Fetcher</h1>
  <div style="color:#6b7480;font-size:13px;margin:-2px 0 14px">Muhammad Junaid Baig</div>
  <p>Sign in with your username and password.</p>
  <div class="err">{{ERROR}}</div>
  <input type="text" name="username" placeholder="Username" autocomplete="username" autofocus required>
  <input type="password" name="password" placeholder="Password" autocomplete="current-password" required>
  <button type="submit">Sign in</button>
</form>
</body></html>
"""


# ============================================================================
# Login
# ============================================================================

ROLES = ("admin", "viewer")
USERNAME_RE = re.compile(r"[a-z0-9._-]{2,32}")
PBKDF2_ITER = 150_000


def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(8)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), PBKDF2_ITER)
    return f"pbkdf2_sha256${PBKDF2_ITER}${salt}${dk.hex()}"


def check_password(password, stored):
    try:
        algo, it, salt, hexd = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), int(it))
        return hmac.compare_digest(dk.hex(), hexd)
    except Exception:
        return False


def load_users():
    """Accounts: the admin from ADMIN_USER/ADMIN_PASSWORD, plus USERS lines
    in the form  username:role:pbkdf2_sha256$...  (role is admin or viewer)."""
    users = {}
    for entry in re.split(r"[;\n,]+", USERS_RAW):
        entry = entry.strip()
        if not entry:
            continue
        parts = entry.split(":")
        if len(parts) != 3:
            print(f"  ! Ignoring malformed USERS entry: {parts[0]}", flush=True)
            continue
        name, role, pw_hash = parts[0].strip().lower(), parts[1].strip().lower(), parts[2].strip()
        if USERNAME_RE.fullmatch(name) and role in ROLES and pw_hash.startswith("pbkdf2_sha256$"):
            users[name] = {"role": role, "hash": pw_hash}
    if ADMIN_PASSWORD:
        users[ADMIN_USER] = {"role": "admin", "plain": ADMIN_PASSWORD}
    return users


USERS = load_users()


def verify_login(username, password):
    u = USERS.get(username.strip().lower())
    if not u or not password:
        return None
    ok = (hmac.compare_digest(password.encode(), u["plain"].encode()) if "plain" in u
          else check_password(password, u["hash"]))
    return {"name": username.strip().lower(), "role": u["role"]} if ok else None


def _fingerprint(name):
    u = USERS.get(name)
    if not u:
        return None
    # changes when the user's password or role changes, which logs them out
    return hashlib.sha256((u["role"] + "|" + u.get("hash", u.get("plain", ""))).encode()).hexdigest()


def _sign(name, exp):
    fp = _fingerprint(name)
    if fp is None:
        return None
    return hmac.new(SECRET_KEY, f"{name}:{exp}:{fp}".encode(), hashlib.sha256).hexdigest()


def make_session_cookie(name):
    exp = int(time.time() + SESSION_HOURS * 3600)
    return f"{name}.{exp}.{_sign(name, exp)}"


def session_user(value):
    """Return {'name','role'} for a valid cookie, else None."""
    try:
        name, exp, sig = value.rsplit(".", 2)
        if int(exp) < time.time() or name not in USERS:
            return None
        good = _sign(name, int(exp))
        if good and hmac.compare_digest(sig, good):
            return {"name": name, "role": USERS[name]["role"]}
    except Exception:
        pass
    return None


_fails = {}
_fails_lock = threading.Lock()


def too_many_fails(ip):
    with _fails_lock:
        now = time.time()
        _fails[ip] = [t for t in _fails.get(ip, []) if now - t < FAIL_WINDOW]
        return len(_fails[ip]) >= MAX_FAILS


def record_fail(ip):
    with _fails_lock:
        _fails.setdefault(ip, []).append(time.time())


# ============================================================================
# Local server
# ============================================================================

ADMIN_PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Admin - Geo Data Fetcher</title>
<style>
  * { box-sizing:border-box; }
  body { margin:0; font:14px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; background:#f6f7f9; color:#1d2430; }
  .wrap { max-width:820px; margin:0 auto; padding:28px 20px 60px; }
  h1 { font-size:22px; margin:0; } h2 { font-size:16px; margin:0 0 10px; }
  .top { display:flex; justify-content:space-between; align-items:baseline; margin-bottom:18px; }
  .top a { color:#1f6feb; font-size:13px; text-decoration:none; margin-left:12px; }
  .card { background:#fff; border:1px solid #e3e6ea; border-radius:10px; padding:16px; margin-bottom:16px; }
  table { width:100%; border-collapse:collapse; }
  th, td { text-align:left; padding:7px 8px; border-bottom:1px solid #eef0f3; }
  th { color:#6b7480; font-weight:600; font-size:12px; text-transform:uppercase; }
  .pill { font-size:11px; padding:1px 7px; border-radius:10px; background:#e8f0fe; color:#1f6feb; }
  .pill.admin { background:#fdecea; color:#c62828; }
  .muted { color:#6b7480; }
  .grid { display:grid; grid-template-columns:1fr 1fr 140px; gap:8px; }
  input, select, textarea { width:100%; padding:9px 10px; border:1px solid #e3e6ea; border-radius:8px; font:inherit; }
  textarea { font-family:ui-monospace,Consolas,monospace; font-size:12px; height:90px; resize:vertical; }
  button { padding:9px 14px; border:1px solid #e3e6ea; border-radius:8px; background:#fff; cursor:pointer; font-size:13px; }
  button.primary { background:#1f6feb; border-color:#1f6feb; color:#fff; font-weight:600; }
  .row { display:flex; gap:8px; margin-top:10px; align-items:center; }
  .err { color:#c62828; } .ok { color:#2e7d32; }
  ol { padding-left:20px; margin:8px 0 0; } li { margin-bottom:4px; }
  code { background:#f0f2f5; padding:1px 5px; border-radius:4px; }
  #result { display:none; margin-top:14px; }
</style></head>
<body><div class="wrap">
  <div class="top"><h1>Admin</h1>
    <span><a href="/">Back to scraper</a><a href="/logout">Log out</a></span></div>

  <div class="card">
    <h2>Accounts ({{COUNT}})</h2>
    <table><tr><th>Username</th><th>Role</th><th>Where it is set</th></tr>{{ROWS}}</table>
    <p class="muted" style="margin:10px 0 0">To remove someone, delete their entry from <code>USERS</code> in your
      hosting settings and redeploy. They are logged out immediately after the redeploy.</p>
  </div>

  <div class="card">
    <h2>Add or change a teammate</h2>
    <div class="grid">
      <input id="u" placeholder="Username (e.g. ali)" autocomplete="off">
      <input id="p" placeholder="Password (min 8 characters)" autocomplete="off">
      <select id="r"><option value="viewer">Viewer</option><option value="admin">Admin</option></select>
    </div>
    <div class="row">
      <button id="gen">Generate password</button>
      <button class="primary" id="make">Create account line</button>
      <span id="msg"></span>
    </div>

    <div id="result">
      <p style="margin:0 0 6px"><b>New value for <code>USERS</code></b> (all teammates, including the new one):</p>
      <textarea id="full" readonly></textarea>
      <div class="row"><button id="copy">Copy</button><span id="copied" class="ok"></span></div>
      <ol>
        <li>Vercel: open your project, then <b>Settings</b>, then <b>Environment Variables</b>.</li>
        <li>Edit <code>USERS</code> (or add it the first time), paste this value, and save.</li>
        <li>Go to <b>Deployments</b>, open the latest one, click <b>⋯</b>, then <b>Redeploy</b>.</li>
        <li>Send the teammate their username and password privately.</li>
      </ol>
      <p class="muted" style="margin:8px 0 0">The password is stored only as a scrambled hash; nobody can read it back,
        including you. If a teammate forgets it, create the account again with a new password.</p>
    </div>
  </div>
</div>
<script>
const $ = s => document.querySelector(s);
function msg(t, c) { $('#msg').textContent = t; $('#msg').className = c || ''; }
$('#gen').onclick = () => {
  const chars = 'abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789';
  const a = new Uint32Array(14); crypto.getRandomValues(a);
  $('#p').value = Array.from(a, x => chars[x % chars.length]).join('');
};
$('#make').onclick = async () => {
  msg('Working...');
  const r = await fetch('/api/admin/new-user', { method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({ username: $('#u').value, password: $('#p').value, role: $('#r').value }) });
  if (r.status === 401) { location.href = '/login'; return; }
  const j = await r.json();
  if (!r.ok) { msg(j.error || 'Error', 'err'); return; }
  $('#full').value = j.full;
  $('#result').style.display = 'block';
  msg(j.replaced ? 'Account updated: follow the steps below.' : 'Account created: follow the steps below.', 'ok');
};
$('#copy').onclick = async () => {
  try { await navigator.clipboard.writeText($('#full').value); }
  catch (e) { $('#full').select(); document.execCommand('copy'); }
  $('#copied').textContent = 'Copied';
};
</script>
</body></html>
"""


def admin_page(user):
    rows = []
    for name, u in sorted(USERS.items(), key=lambda x: (x[1]["role"] != "admin", x[0])):
        where = "ADMIN_USER / ADMIN_PASSWORD" if "plain" in u else "USERS"
        rows.append(f'<tr><td>{html_lib.escape(name)}{" (you)" if name == user["name"] else ""}</td>'
                    f'<td><span class="pill {u["role"]}">{u["role"]}</span></td>'
                    f'<td class="muted">{where}</td></tr>')
    return ADMIN_PAGE.replace("{{ROWS}}", "".join(rows)).replace("{{COUNT}}", str(len(USERS)))


class Request:
    """Framework-neutral request, so the same code serves localhost and Vercel."""
    def __init__(self, method, path, headers, body, client_ip):
        self.method = method
        self.path = path.split("?")[0]
        self.headers = {k.lower(): v for k, v in headers.items()}
        self.body = body
        self.client_ip = client_ip

    def header(self, name, default=""):
        return self.headers.get(name.lower(), default)

    def ip(self):
        for h in ("cf-connecting-ip", "true-client-ip", "x-real-ip"):
            if self.header(h):
                return self.header(h).strip()
        fwd = self.header("x-forwarded-for")
        return fwd.split(",")[0].strip() if fwd else self.client_ip

    def is_https(self):
        return self.header("x-forwarded-proto").lower() == "https"

    def user(self):
        """The logged-in user, or a local 'admin' when no accounts are configured."""
        if not AUTH_ON:
            return {"name": "local", "role": "admin"}
        try:
            c = SimpleCookie(self.header("cookie"))
        except Exception:
            return None
        return session_user(c[COOKIE].value) if COOKIE in c else None

    def authed(self):
        return self.user() is not None

    def cookie(self, value, max_age):
        flags = "; Path=/; HttpOnly; SameSite=Lax" + ("; Secure" if self.is_https() else "")
        return f"{COOKIE}={value}; Max-Age={max_age}{flags}"


def _resp(status, body=b"", ctype="text/plain; charset=utf-8", headers=None):
    if isinstance(body, str):
        body = body.encode("utf-8")
    h = [("Content-Type", ctype), ("Content-Length", str(len(body))),
         ("Cache-Control", "no-store")]
    h += list((headers or {}).items())
    return status, h, body


def _json_resp(obj, status=200):
    return _resp(status, json.dumps(obj), "application/json")


def _redirect(where, cookie=None):
    h = {"Location": where}
    if cookie:
        h["Set-Cookie"] = cookie
    return _resp(303, b"", headers=h)


def _login_resp(error="", status=200):
    return _resp(status, LOGIN_PAGE.replace("{{ERROR}}", html_lib.escape(error)),
                 "text/html; charset=utf-8")


def _userbar(user):
    if not AUTH_ON:
        return ""
    admin = ' · <a href="/admin" style="color:#1f6feb">Admin</a>' if user["role"] == "admin" else ""
    return (f'{html_lib.escape(user["name"])} ({user["role"]}){admin} · '
            '<a href="/logout" style="color:#6b7480">Log out</a>')


def handle(req):
    """Route a request. Returns (status, [(header, value)], body_bytes)."""
    if SERVER_MODE and not AUTH_ON:
        return _resp(500, "No accounts are set up. Add ADMIN_PASSWORD in your hosting settings.")

    user = req.user()
    if req.method in ("GET", "HEAD"):
        if req.path == "/healthz":
            return _resp(200, "ok")
        if req.path == "/login":
            return _redirect("/") if user else _login_resp()
        if req.path == "/logout":
            return _redirect("/login" if AUTH_ON else "/", req.cookie("", 0))
        if req.path in ("/", "/index.html"):
            if not user:
                return _redirect("/login")
            page = (PAGE.replace("{{USERBAR}}", _userbar(user))
                        .replace("{{SOURCES_JSON}}", json.dumps(sources_for_page()).replace("</", "<\\/")))
            return _resp(200, page, "text/html; charset=utf-8")
        if req.path == "/admin":
            if not user:
                return _redirect("/login")
            if user["role"] != "admin":
                return _resp(403, "Admins only.")
            return _resp(200, admin_page(user), "text/html; charset=utf-8")
        return _resp(404, "Not found")

    if req.method != "POST":
        return _resp(405, "Method not allowed")

    if req.path == "/login":
        return _handle_login(req)
    if not user:
        return _json_resp({"error": "Not logged in"}, 401)
    try:
        body = json.loads(req.body or b"{}")
        if req.path == "/api/layers":
            return _json_resp(api_layers(body, user))
        if req.path == "/api/features":
            return api_features(body, user)
        if req.path == "/api/admin/new-user":
            if user["role"] != "admin":
                return _json_resp({"error": "Admins only."}, 403)
            return _json_resp(api_new_user(body))
        return _json_resp({"error": "Unknown endpoint"}, 404)
    except Exception as e:
        print(f"  ! [{user['name']}] {e}", flush=True)
        return _json_resp({"error": str(e)}, 400)


def _handle_login(req):
    ip = req.ip()
    if too_many_fails(ip):
        return _login_resp("Too many attempts. Try again in 15 minutes.", 429)
    form = parse_qs(req.body[:4096].decode("utf-8", "replace"))
    username = (form.get("username") or [""])[0]
    password = (form.get("password") or [""])[0]
    user = verify_login(username, password)
    if user:
        with _fails_lock:
            _fails.pop(ip, None)
        print(f"  Login: {user['name']} ({user['role']})", flush=True)
        return _redirect("/", req.cookie(make_session_cookie(user["name"]),
                                         int(SESSION_HOURS * 3600)))
    record_fail(ip)
    print(f"  ! Failed login for '{username[:40]}' from {ip}", flush=True)
    return _login_resp("Wrong username or password.", 401)


def api_new_user(body):
    name = str(body.get("username") or "").strip().lower()
    password = str(body.get("password") or "")
    role = str(body.get("role") or "viewer").lower()
    if not USERNAME_RE.fullmatch(name):
        raise RuntimeError("Username: 2-32 characters, lowercase letters, numbers, dot, dash or underscore.")
    if name == ADMIN_USER:
        raise RuntimeError("That name is your admin username. Pick another.")
    if len(password) < 8:
        raise RuntimeError("Password must be at least 8 characters.")
    if role not in ROLES:
        raise RuntimeError("Role must be admin or viewer.")
    line = f"{name}:{role}:{hash_password(password)}"
    others = [f"{n}:{u['role']}:{u['hash']}" for n, u in USERS.items() if "hash" in u and n != name]
    return {"line": line, "full": ";".join(others + [line]), "replaced": name in USERS}


# ---------------------------------------------------------------------------
# Sources. Each one turns a pasted link into a layer list, and a layer into
# GeoJSON features (EPSG:4326).
# ---------------------------------------------------------------------------

def _round_geom(g):
    if not g:
        return g
    if g.get("type") == "GeometryCollection":
        return {"type": "GeometryCollection", "geometries": [_round_geom(x) for x in g.get("geometries", [])]}
    if g.get("coordinates") is None:
        return g
    return {"type": g["type"], "coordinates": _round(g["coordinates"])}


def gridics_layers(url):
    if "gridics.com" not in url:
        raise RuntimeError("This tab is for map.gridics.com or propzone.gridics.com links.")
    info = parse_map_url(url)
    place, place_title = resolve_place(info)
    state = info["state"] or place.split("-")[0]
    url_set = set(info["url_layers"])
    layers = []
    for l in list_layers(place, state, info["city"]):
        layers.append({"id": l["id"], "title": l["title"], "group": l["kind"],
                       "code": re.sub(r"^[a-z]{2}-city-land_use-", "", l["id"]),
                       "inUrl": l["id"] in url_set,
                       "payload": {"id": l["id"], "title": l["title"], "kind": l["kind"]}})
    if not layers:
        raise RuntimeError("Gridics returned no layers for this place.")
    present = {l["group"] for l in layers}
    return {"title": place_title or place, "subtitle": place,
            "meta": {"place": place, "state": state},
            "layers": layers,
            "groups": [k for k in (KIND_ZONING, KIND_OVERLAY, KIND_OTHER, KIND_MZO) if k in present],
            "quick": [{"label": "Zoning districts", "group": KIND_ZONING},
                      {"label": "Overlays", "group": KIND_OVERLAY},
                      {"label": "On in my URL", "inUrl": True}],
            "combine": True, "notes": []}


def gridics_fetch(meta, p):
    place, state = str(meta.get("place") or ""), str(meta.get("state") or "")
    if not re.fullmatch(r"[a-z]{2}-state-place-[\w-]+", place) or not re.fullmatch(r"[a-z]{2}", state):
        raise RuntimeError("Invalid place. Load the layers again.")
    layer = {"id": str(p.get("id") or ""), "title": str(p.get("title") or p.get("id") or ""),
             "kind": p.get("kind") if p.get("kind") in KIND_ORDER else KIND_OTHER}
    if not re.fullmatch(r"[\w.-]+", layer["id"]):
        raise RuntimeError("Invalid layer id.")
    g = fetch_geometry(layer["id"], state)
    if not g:
        return [], "Gridics returned no geometry for this layer."
    props = make_props(layer, place)
    props["area_acres"] = area_acres(g)
    return [{"type": "Feature", "properties": props, "geometry": g}], None


def cgis_layers(url):
    try:
        client = cgis.client_from_link(url)
    except ValueError as e:
        raise RuntimeError(str(e))
    data = cgis.discover(client)
    layers = []
    for l in data["layers"]:
        publicmaps = l.get("backend") == "publicmaps"
        payload = {k: l.get(k) for k in ("key", "name", "group", "source", "class", "geometry",
                                         "filter", "backend", "client", "dataset_id",
                                         "timestamp", "columns")}
        layers.append({"id": l["key"], "title": l["name"], "group": l["group"],
                       "code": f"dataset {l['dataset_id']}" if publicmaps else l["class"],
                       "inUrl": False, "payload": payload})
    if not layers:
        raise RuntimeError(f"No downloadable vector layers found for '{client}'.")
    groups = list(dict.fromkeys(l["group"] for l in layers))
    notes = []
    if data.get("skipped_non_vector"):
        notes.append(f"{len(data['skipped_non_vector'])} non-vector layers (imagery, basemaps) are not listed.")
    viewer = "publicmaps" if layers[0]["payload"].get("backend") == "publicmaps" else "CommunityPAL"
    return {"title": client, "subtitle": f"CGIS {viewer}", "meta": {"client": client},
            "layers": layers, "groups": groups, "quick": [], "combine": False, "notes": notes}


def cgis_fetch(meta, p):
    client = str(meta.get("client") or "").strip()
    if not client or len(client) > 120:
        raise RuntimeError("Invalid CGIS client. Load the layers again.")
    if p.get("backend") == "publicmaps":
        try:
            dataset_id = int(p.get("dataset_id"))
        except (TypeError, ValueError):
            raise RuntimeError("Invalid CGIS dataset.")
        cols = p.get("columns") if isinstance(p.get("columns"), dict) else {}
        layer = {"client": client, "dataset_id": dataset_id, "timestamp": p.get("timestamp"),
                 "columns": {str(k): str(v) for k, v in cols.items()}}
        feats, note = cgis.fetch_layer_publicmaps(layer)
    else:
        layer = {k: str(p.get(k) or "") for k in ("source", "class", "geometry", "filter")}
        if not layer["source"].startswith("Library://") or not layer["class"] or len(layer["filter"]) > 4000:
            raise RuntimeError("Invalid CGIS layer. Load the layers again.")
        sid = cgis.new_session(client)
        feats, note = cgis.fetch_layer(sid, layer)
    for f in feats:
        f["geometry"] = _round_geom(f.get("geometry"))
    return feats, note


def axisgis_layers(url):
    try:
        slug, ms = axisgis.parse_input(url)
    except ValueError as e:
        raise RuntimeError(str(e))
    axisgis.get_token(slug)            # fails early with a clear message for an unknown town
    services = [ms] if ms else axisgis.find_mapservers(slug)
    layers = []
    for svc in services:
        svc_name = svc.rstrip("/").split("/")[-2]
        for l in axisgis.list_layers(svc, slug):
            group = l["group"] if len(services) == 1 else f"{svc_name} / {l['group']}"
            layers.append({"id": f"{svc}#{l['id']}", "title": l["name"], "group": group,
                           "code": f"layer {l['id']} · {l['geometry']}", "inUrl": False,
                           "zoning": l["zoning"],
                           "payload": {"ms": svc, "layer_id": l["id"], "name": l["name"]}})
    if not layers:
        raise RuntimeError(f"No downloadable layers found for '{slug}'.")
    return {"title": slug, "subtitle": "AxisGIS · " + ", ".join(s.rstrip("/").split("/")[-2] for s in services),
            "meta": {"slug": slug}, "layers": layers,
            "groups": list(dict.fromkeys(l["group"] for l in layers)),
            "quick": [{"label": "Zoning-like layers", "zoning": True}] if any(l["zoning"] for l in layers) else [],
            "combine": False, "notes": []}


def axisgis_fetch(meta, p):
    slug = str(meta.get("slug") or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{2,60}", slug):
        raise RuntimeError("Invalid AxisGIS town. Load the layers again.")
    ms = str(p.get("ms") or "")
    host = urlparse(ms).netloc
    # only ever query AxisGIS servers, for this town
    if (not ms.startswith("https://") or not axisgis.is_axisgis_host(host)
            or f"/rest/services/{slug.lower()}/" not in ms.lower() or not ms.lower().endswith("/mapserver")):
        raise RuntimeError("Invalid AxisGIS layer. Load the layers again.")
    try:
        layer_id = int(p.get("layer_id"))
    except (TypeError, ValueError):
        raise RuntimeError("Invalid AxisGIS layer id.")
    feats, note = axisgis.fetch_layer(ms, layer_id, slug)
    for f in feats:
        f["geometry"] = _round_geom(f.get("geometry"))
    return feats, note


def ccgisc_layers(url):
    try:
        hash_name = ccgisc.check_link(url)
    except ValueError as e:
        raise RuntimeError(str(e))
    results, preselect, views, failed = ccgisc.list_all(url)
    layers = []
    for svc, svc_layers, _err in results:
        for l in svc_layers:
            layers.append({"id": f"{svc['url']}#{l['id']}", "title": l["name"], "group": svc["label"],
                           "code": f"layer {l['id']} · {l['geometry']}",
                           "inUrl": svc["url"] in preselect,
                           "zoning": ccgisc.is_zoning(svc["label"] + " " + l["name"]),
                           "payload": {"url": svc["url"], "layer_id": l["id"], "name": l["name"]}})
    if not layers:
        raise RuntimeError("No downloadable layers found on the CCGISC map.")
    notes = []
    if hash_name and not preselect:
        notes.append(f"View '#{hash_name}' was not found, so nothing is preselected.")
    if failed:
        notes.append(f"{len(failed)} service(s) did not respond: {', '.join(failed)}.")
    if views and not hash_name:
        notes.append("Tip: add a view to the link to preselect it, e.g. #" + views[0] + ".")
    quick = []
    if preselect:
        quick.append({"label": f"View #{hash_name}", "inUrl": True})
    if any(l["zoning"] for l in layers):
        quick.append({"label": "Zoning layers", "zoning": True})
    return {"title": "Champaign County GIS" + (f" · #{hash_name}" if hash_name else ""),
            "subtitle": f"CCGISC · {len(results)} services", "meta": {},
            "layers": layers, "groups": list(dict.fromkeys(l["group"] for l in layers)),
            "quick": quick, "combine": False, "notes": notes}


def ccgisc_fetch(meta, p):
    svc = str(p.get("url") or "")
    if not ccgisc.allowed_service(svc):          # only services listed on the public map
        raise RuntimeError("Invalid CCGISC layer. Load the layers again.")
    try:
        layer_id = int(p.get("layer_id"))
    except (TypeError, ValueError):
        raise RuntimeError("Invalid CCGISC layer id.")
    feats, note = ccgisc.fetch_layer(svc, layer_id)
    for f in feats:
        f["geometry"] = _round_geom(f.get("geometry"))
    return feats, note


def geoviewer_layers(url):
    cities = geoviewer.load_cities()
    try:
        if "api.mapbox.com" in url:                     # one-off: F12 tileset link
            tilesets, token = geoviewer.parse_mapbox_link(url)
            slug, name = None, "GeoViewer map"
        else:
            slug = geoviewer.city_from_link(url)
            if slug not in cities:
                raise RuntimeError(
                    f"'{slug}' isn't set up yet. Each GeoViewer city needs a one-time setup: open "
                    f"https://{slug}.geoviewer.io/ , press F12 > Network, filter 'api.mapbox.com/v4', copy any of those "
                    "requests and paste it here to use it now. To save it for everyone, add the "
                    "tileset ids to geoviewer_cities.json (see README).")
            tilesets, name, token = cities[slug]["tilesets"], cities[slug]["name"], geoviewer.get_token(slug)
    except ValueError as e:
        raise RuntimeError(str(e))
    bbox = geoviewer.city_bbox(tilesets, token)
    found = geoviewer.planning_layers(tilesets, token)
    if not found:
        raise RuntimeError("No planning layers (zoning, overlays, plans) found in this map.")
    layers = [{"id": f"{l['tileset']}#{l['name']}", "title": l["name"], "group": "Planning layers",
               "code": f"{len(l['fields'])} fields", "inUrl": False,
               "zoning": bool(geoviewer.ZONING_LIKE_RE.search(l["name"])),
               "payload": {"tileset": l["tileset"], "layer": l["name"]}} for l in found]
    notes = ["Only planning layers are listed; downloads take 1-2 minutes because shapes are rebuilt from map tiles. "
             "Some cities keep zoning for specific plan areas in a separate layer (e.g. SPA_LandUse): "
             "'Zoning + specific plans' selects both."]
    if not slug:
        notes.append('To save this map for everyone, add its tilesets to geoviewer_cities.json: '
                     + json.dumps({"tilesets": tilesets}))
    return {"title": name, "subtitle": "GeoViewer · " + (f"{slug}.geoviewer.io" if slug else "custom tilesets"),
            "meta": {"slug": slug, "tilesets": tilesets, "token": None if slug else token},
            "layers": layers, "groups": ["Planning layers"],
            "quick": [{"label": "Zoning + specific plans", "zoning": True}], "combine": False, "notes": notes}


def geoviewer_fetch(meta, p):
    slug = meta.get("slug")
    if slug:                                              # a saved city: use the saved tilesets only
        cities = geoviewer.load_cities()
        if slug not in cities:
            raise RuntimeError("Unknown GeoViewer city. Load the layers again.")
        tilesets, token = cities[slug]["tilesets"], geoviewer.get_token(slug)
    else:
        tilesets = [t for t in meta.get("tilesets") or [] if geoviewer.TILESET_RE.fullmatch(str(t))]
        token = str(meta.get("token") or "")
        if not tilesets or not geoviewer.TOKEN_RE.fullmatch(token):
            raise RuntimeError("Invalid GeoViewer map. Load the layers again.")
    tileset, layer = str(p.get("tileset") or ""), str(p.get("layer") or "")
    if tileset not in tilesets or not geoviewer.PLANNING_RE.search(layer):
        raise RuntimeError("Only planning layers of this city can be downloaded.")
    bbox = geoviewer.city_bbox(tilesets, token)           # always the city's own area
    feats, note = geoviewer.fetch_layer(tileset, layer, bbox, token)
    for f in feats:
        f["geometry"] = _round_geom(f.get("geometry"))
    return feats, note


def mapgeo_layers(url):
    try:
        title, (site, dataset), found, notes, from_link = mapgeo.list_layers(url)
    except ValueError as e:
        raise RuntimeError(str(e))
    if not found:
        raise RuntimeError("No downloadable layers found on this MapGeo map.")
    layers = [{"id": l["id"], "title": l["title"], "group": l["group"],
               "code": f"table {l['index'] + 1}", "inUrl": l["in_url"], "zoning": l["zoning"],
               "payload": {"template": l["template"], "index": l["index"], "title": l["title"]}}
              for l in found]
    notes = ["Shapes are rebuilt from map tiles, so downloads take a few seconds to a minute."] + notes
    quick = []
    if any(l["inUrl"] for l in layers):
        quick.append({"label": "Layers in link", "inUrl": True})
    if any(l["zoning"] for l in layers):
        quick.append({"label": "Zoning layers", "zoning": True})
    return {"title": title, "subtitle": f"MapGeo · dataset {dataset}",
            "meta": {"site": site, "dataset": dataset},
            "layers": layers, "groups": list(dict.fromkeys(l["group"] for l in layers)),
            "quick": quick, "combine": False, "notes": notes}


def mapgeo_fetch(meta, p):
    site, dataset = str(meta.get("site") or ""), str(meta.get("dataset") or "")
    template = str(p.get("template") or "")
    try:
        index = int(p.get("index"))
    except (TypeError, ValueError):
        raise RuntimeError("Invalid MapGeo layer.")
    if not mapgeo.TEMPLATE_RE.fullmatch(template):
        raise RuntimeError("Invalid MapGeo layer. Load the layers again.")
    feats, note = mapgeo.fetch_layer(site, dataset, template, index)   # checks the site's own config
    for f in feats:
        f["geometry"] = _round_geom(f.get("geometry"))
    return feats, note


def arcgis_layers(url):
    try:
        res = arcgisonline.resolve(url)
    except ValueError as e:
        raise RuntimeError(str(e))
    if not res["layers"]:
        raise RuntimeError("No downloadable layers found on this map. " + " ".join(res["notes"]))
    layers = []
    for l in res["layers"]:
        count = (f"{l['count']:,} feature" + ("" if l["count"] == 1 else "s")
                 if isinstance(l.get("count"), int) else "stored in the map")
        layers.append({"id": l["key"], "title": l["title"], "group": l["group"],
                       "code": f"{l['geometry']} · {count}" + (" · map area only" if l["big"] else ""),
                       "inUrl": False, "zoning": l["zoning"],
                       "payload": {"key": l["key"], "title": l["title"]}})
    quick = [{"label": "Zoning-like layers", "zoning": True}] if any(l["zoning"] for l in layers) else []
    return {"title": res["title"], "subtitle": "ArcGIS", "meta": {"link": url},
            "layers": layers, "groups": list(dict.fromkeys(l["group"] for l in layers)),
            "quick": quick, "combine": False, "notes": res["notes"]}


def arcgis_fetch(meta, p):
    link, key = str(meta.get("link") or ""), str(p.get("key") or "")
    if not link or not key:
        raise RuntimeError("Invalid ArcGIS layer. Load the layers again.")
    try:
        feats, note = arcgisonline.fetch_layer(link, key)   # only layers listed by that map
    except ValueError as e:
        raise RuntimeError(str(e))
    for f in feats:
        f["geometry"] = _round_geom(f.get("geometry"))
    return feats, note

def zoneomics_layers(url):
    try:
        info = zoneomics.resolve(url)
    except ValueError as e:
        raise RuntimeError(str(e))

    try:
        by_type, _ = zoneomics.fetch_city_grouped(info["city_id"], info["bbox"])
    except Exception as e:
        raise RuntimeError(f"Failed to fetch data: {e}")

    layers = []
    for gt, feats in by_type.items():
        if not feats:
            continue
        title = {
            "Polygon": "Zoning districts (Polygons)",
            "MultiPolygon": "Zoning districts (MultiPolygons)",
            "Point": "Points",
            "LineString": "Lines",
            "MultiLineString": "Lines (Multi)"
        }.get(gt, f"{gt} features")
        
        # Show a preview of the available columns in the UI
        sample_props = feats[0].get("properties", {}) if feats else {}
        sample_keys = list(sample_props.keys())
        attr_str = ", ".join(sample_keys[:5])
        if len(sample_keys) > 5:
            attr_str += "..."
            
        layers.append({
            "id": f"zoneomics-{gt}",
            "title": title,
            "group": "Zoning",
            "code": f"{len(feats):,} features · Attrs: {attr_str}",
            "inUrl": True,
            "zoning": True,
            "payload": {
                "city_id": info["city_id"],
                "bbox": list(info["bbox"]),
                "geometry_type": gt,
            },
        })

    if not layers:
        raise RuntimeError("No downloadable features were found.")

    return {
        "title": f"{info['city']}, {info['state']}",
        "subtitle": "Zoneomics · public tile service",
        "meta": {"city_id": info["city_id"], "bbox": list(info["bbox"])},
        "layers": layers,
        "groups": ["Zoning"],
        "quick": [{"label": "All Zoning", "zoning": True}],
        "combine": False,
        "notes": [
            "Features are grouped by geometry type. If a district crosses a tile boundary, "
            "it may appear as separate polygons. Use QGIS 'Dissolve' to merge them."
        ],
    }

def zoneomics_fetch(meta, p):
    try:
        city_id = int(meta.get("city_id"))
    except (TypeError, ValueError):
        raise RuntimeError("Invalid Zoneomics city. Load the layers again.")

    bbox = meta.get("bbox")
    if not (isinstance(bbox, (list, tuple)) and len(bbox) == 4):
        raise RuntimeError("Invalid Zoneomics bounds. Load the layers again.")

    gt = str(p.get("geometry_type") or "")
    if not gt:
        raise RuntimeError("Missing geometry type. Load the layers again.")

    by_type, note = zoneomics.fetch_city_grouped(city_id, tuple(bbox))
    feats = by_type.get(gt, [])
    if not feats:
        return [], f"No {gt} features found in this city."

    for f in feats:
        f["geometry"] = _round_geom(f.get("geometry"))
    return feats, note



SOURCES = {
    "gridics": {"label": "Gridics / PropZone", "layers": gridics_layers, "fetch": gridics_fetch,
                "match": "gridics.com",
                "placeholder": "https://map.gridics.com/us/fl/miami-gardens",
                "hint": "Paste a map.gridics.com or propzone.gridics.com link."},
    "cgis": {"label": "CGIS", "layers": cgis_layers, "fetch": cgis_fetch,
             "match": "cgis.com",
             "placeholder": "https://cgis.com/cpal/Default.aspx?CLIENT=Tay%20Valley",
             "hint": "Paste a cgis.com/cpal link (with CLIENT=...) or a cgis.com/publicmaps link (with c=...)."},
    "axisgis": {"label": "AxisGIS", "layers": axisgis_layers, "fetch": axisgis_fetch,
                "match": "axisgis.com",
                "placeholder": "https://www.axisgis.com/AttleboroMA/",
                "hint": "Paste the town's AxisGIS link (www.axisgis.com/<Town>/) or its MapServer link."},
    "ccgisc": {"label": "CCGISC", "layers": ccgisc_layers, "fetch": ccgisc_fetch,
               "match": "ccgisc.org",
               "placeholder": "https://maps.ccgisc.org/public/#UrbanaZoningMap",
               "hint": "Paste the Champaign County public map link. Add a view such as #UrbanaZoningMap "
                       "to preselect it (all services on the map are listed either way)."},
    "geoviewer": {"label": "GeoViewer", "layers": geoviewer_layers, "fetch": geoviewer_fetch,
                  "match": "geoviewer.io",
                  "placeholder": "https://elmonte.geoviewer.io/",
                  "hint": "Paste a GeoViewer city link. Only planning layers (zoning, overlays, plans) are offered. "
                          "Cities are set up once in geoviewer_cities.json."},
    "mapgeo": {"label": "MapGeo", "layers": mapgeo_layers, "fetch": mapgeo_fetch,
               "match": "mapgeo.io",
               "placeholder": "https://quincyma.mapgeo.io/datasets/properties",
               "hint": "Paste any <town>.mapgeo.io map link. Layers turned on in the link (themes=...) are preselected. "
                       "Image-only layers such as aerial photos have no data and are not listed."},
    "arcgis": {"label": "ArcGIS Online", "layers": arcgis_layers, "fetch": arcgis_fetch,
               "match": "arcgis.com",
               "placeholder": "https://fairviewcity.maps.arcgis.com/apps/webappviewer/index.html?id=b5d161e531e14788822bf5e8144f1884",
               "hint": "Paste an ArcGIS map or app link (Web AppBuilder, Map Viewer, Instant Apps, Experience Builder, "
                       "Dashboards), an ArcGIS Enterprise portal link, or a FeatureServer / MapServer link. "
                       "Only public layers can be downloaded."},
     "zoneomics": {
        "label": "Zoneomics",
        "layers": zoneomics_layers,
        "fetch": zoneomics_fetch,
        "match": "zoneomics.com",
        "placeholder": "https://www.zoneomics.com/zoning-maps/arkansas/fayetteville",
        "hint": "Paste a Zoneomics zoning-maps link. The city_id and geographic "
                "bounds are found automatically from the page and the geocoder.",
    },
}


def sources_for_page():
    return [{"id": k, "label": v["label"], "match": v["match"], "placeholder": v["placeholder"],
             "hint": v["hint"]} for k, v in SOURCES.items()]


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------

def api_layers(body, user):
    src = str(body.get("source") or "")
    if src not in SOURCES:
        raise RuntimeError("Unknown source.")
    url = (body.get("url") or "").strip()
    if not url:
        raise RuntimeError("Paste a map link first.")
    out = SOURCES[src]["layers"](url)
    out["source"] = src
    print(f"  [{user['name']}] {src}: {len(out['layers'])} layers for {out['title']}", flush=True)
    return out


def explode_features(feats):
    out = []
    for f in feats:
        g = f.get("geometry")
        if g and g.get("type", "").startswith("Multi"):
            single = g["type"][5:]
            for c in g["coordinates"]:
                part = {"type": single, "coordinates": c}
                props = dict(f.get("properties") or {})
                if "area_acres" in props and single == "Polygon":
                    props["area_acres"] = area_acres(part)
                out.append({"type": "Feature", "properties": props, "geometry": part})
        else:
            out.append(f)
    return out


def paginate(feats):
    pages, size = [[]], 0
    for f in feats:
        n = len(json.dumps(f, separators=(",", ":"))) + 1
        if pages[-1] and size + n > PAGE_BYTES:
            pages.append([])
            size = 0
        pages[-1].append(f)
        size += n
    return pages


_cache = OrderedDict()          # recently downloaded layers, so later parts are fast
_cache_lock = threading.Lock()
CACHE_TTL, CACHE_MAX = 15 * 60, 4


def get_pages(src, meta, payload, do_explode):
    key = hashlib.sha256(json.dumps([src, meta, payload, do_explode], sort_keys=True,
                                    default=str).encode()).hexdigest()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and time.time() - hit["t"] < CACHE_TTL:
            _cache.move_to_end(key)
            return hit, False
    feats, note = SOURCES[src]["fetch"](meta, payload)
    if do_explode:
        feats = explode_features(feats)
    entry = {"t": time.time(), "pages": paginate(feats), "total": len(feats), "note": note}
    with _cache_lock:
        _cache[key] = entry
        while len(_cache) > CACHE_MAX:
            _cache.popitem(last=False)
    return entry, True


def api_features(body, user):
    src = str(body.get("source") or "")
    if src not in SOURCES:
        raise RuntimeError("Unknown source.")
    meta = body.get("meta") if isinstance(body.get("meta"), dict) else {}
    payload = body.get("layer") if isinstance(body.get("layer"), dict) else {}
    try:
        page = int(body.get("page") or 0)
    except (TypeError, ValueError):
        page = 0
    entry, fresh = get_pages(src, meta, payload, bool(body.get("explode")))
    if fresh:
        print(f"  [{user['name']}] {src}: {payload.get('title') or payload.get('name') or payload.get('layer')} -> "
              f"{entry['total']} features in {len(entry['pages'])} part(s)", flush=True)
    if not 0 <= page < len(entry["pages"]):
        raise RuntimeError("Invalid part number.")
    data = json.dumps({"page": page, "pages": len(entry["pages"]), "total": entry["total"],
                       "note": entry["note"], "features": entry["pages"][page]},
                      separators=(",", ":"))
    if MAX_RESPONSE and len(data) > MAX_RESPONSE:
        raise RuntimeError(f"One shape in this layer is {len(data) / 1e6:.1f} MB, too large for the "
                           "online version. Download this layer with the local version (python scraper.py).")
    return _resp(200, data, "application/json")


# ---------------------------------------------------------------------------
# WSGI app (used by Vercel and any WSGI host)
# ---------------------------------------------------------------------------

def app(environ, start_response):
    headers = {k[5:].replace("_", "-"): v for k, v in environ.items() if k.startswith("HTTP_")}
    if environ.get("CONTENT_TYPE"):
        headers["content-type"] = environ["CONTENT_TYPE"]
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except ValueError:
        length = 0
    body = environ["wsgi.input"].read(length) if length > 0 else b""
    req = Request(environ.get("REQUEST_METHOD", "GET"), environ.get("PATH_INFO", "/") or "/",
                  headers, body, environ.get("REMOTE_ADDR", ""))
    status, hdrs, data = handle(req)
    reason = {200: "OK", 303: "See Other", 400: "Bad Request", 401: "Unauthorized",
              404: "Not Found", 405: "Method Not Allowed", 413: "Payload Too Large",
              429: "Too Many Requests", 500: "Internal Server Error"}.get(status, "OK")
    start_response(f"{status} {reason}", hdrs)
    return [b"" if req.method == "HEAD" else data]


# ---------------------------------------------------------------------------
# Built-in server (python scraper.py on your computer, or Render)
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # keep the CMD window quiet

    def _serve(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length > 0 else b""
        req = Request(self.command, self.path, dict(self.headers.items()), body,
                      self.client_address[0])
        status, hdrs, data = handle(req)
        self.send_response(status)
        for k, v in hdrs:
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    do_GET = do_POST = do_HEAD = _serve


def free_port(start):
    for port in range(start, start + 50):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise RuntimeError("No free port found.")


def main():
    if os.environ.get("PORT"):
        if not AUTH_ON:
            sys.exit("ADMIN_PASSWORD is not set. Add it as an environment variable before going live.")
        host, port = "0.0.0.0", int(os.environ["PORT"])
    else:
        host, port = "127.0.0.1", free_port(PORT)

    server = ThreadingHTTPServer((host, port), Handler)
    url = f"http://localhost:{port}"
    local = not os.environ.get("PORT")
    print("=" * 56)
    print("  Geo Data Fetcher is running")
    print(f"  Mode: {'local' if local else 'server'}  |  "
          f"Login: {f'on, {len(USERS)} account(s)' if AUTH_ON else 'off'}  |  Port: {port}")
    if local:
        print(f"  Open: {url}")
        print("  Press Ctrl+C to stop")
    print("=" * 56, flush=True)
    if local:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
        server.server_close()


if __name__ == "__main__":
    main()
