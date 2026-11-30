#!/usr/bin/env python3
"""
Gridics Zoning Downloader - local web app
=========================================
Run:      python scraper.py
It opens  http://localhost:8765  in your browser.

1. Paste a Gridics or PropZone map URL, e.g.
     https://map.gridics.com/us/fl/miami-gardens
     https://propzone.gridics.com/city/us/fl/broward-county/coral-springs
2. Tick the layers you want (or use the Zoning / Overlays / All buttons)
3. Click Download -> you get a ZIP with GeoJSON, CSV and Shapefile

Requirements (once):
     pip install requests pyshp
(pyshp is only needed for the Shapefile; without it you still get GeoJSON + CSV)

Stop the app with Ctrl+C in the CMD window.

Server mode (Render etc.)
-------------------------
When the PORT environment variable is set, the app listens on 0.0.0.0:$PORT,
does not open a browser, and REQUIRES a login password:
    APP_PASSWORD   the password your team types on the login page (required)
    SECRET_KEY     any long random text; keeps people logged in across restarts
    SESSION_HOURS  how long a login lasts (default 12)
You can also set APP_PASSWORD locally to protect the localhost app.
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
import zipfile
from concurrent.futures import ThreadPoolExecutor
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

try:
    import requests
    from requests.adapters import HTTPAdapter
    from urllib3.util.retry import Retry
except ImportError:
    sys.exit("Missing package. Run:  pip install requests pyshp")

try:
    import shapefile  # pyshp
    HAS_PYSHP = True
except ImportError:
    HAS_PYSHP = False


API = "https://pr1-api.gridics.com/api/ui-api"
PAGE_SIZE = 100
PORT = 8765

SERVER_MODE = bool(os.environ.get("PORT"))
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
SECRET_KEY = (os.environ.get("SECRET_KEY") or secrets.token_hex(32)).encode()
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

WGS84_PRJ = ('GEOGCS["GCS_WGS_1984",DATUM["D_WGS_1984",SPHEROID["WGS_1984",6378137.0,'
             '298.257223563]],PRIMEM["Greenwich",0.0],UNIT["Degree",0.0174532925199433]]')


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


FIELDS = ["zone_code", "zone_name", "title", "layer_type", "layer_id", "place_id", "area_acres"]


def build_files(features, base):
    """Return {filename: bytes} for GeoJSON, CSV and (if pyshp) Shapefile."""
    files = {}
    files[base + ".geojson"] = json.dumps(
        {"type": "FeatureCollection", "features": features}).encode("utf-8")

    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(FIELDS)
    for f in features:
        w.writerow([f["properties"].get(k, "") for k in FIELDS])
    files[base + ".csv"] = ("﻿" + buf.getvalue()).encode("utf-8")

    if HAS_PYSHP:
        shp, shx, dbf = io.BytesIO(), io.BytesIO(), io.BytesIO()
        sw = shapefile.Writer(shp=shp, shx=shx, dbf=dbf, shapeType=shapefile.POLYGON)
        for name, size in (("zone_code", 50), ("zone_name", 150), ("title", 200),
                           ("layer_type", 60), ("layer_id", 80), ("place_id", 40)):
            sw.field(name, "C", size=size)
        sw.field("area_acres", "N", size=18, decimal=3)
        for f in features:
            if f["geometry"]["type"] not in ("Polygon", "MultiPolygon"):
                continue
            sw.shape(f["geometry"])
            sw.record(*[f["properties"].get(k, "") for k in FIELDS])
        sw.close()
        files[base + ".shp"] = shp.getvalue()
        files[base + ".shx"] = shx.getvalue()
        files[base + ".dbf"] = dbf.getvalue()
        files[base + ".prj"] = WGS84_PRJ.encode()
        files[base + ".cpg"] = b"UTF-8"
    return files


def safe_name(s):
    return (re.sub(r"[^\w\-]+", "_", s).strip("_") or "layer")[:80]


def make_zip(layers, place, state, do_explode, split):
    def safe_fetch(l):
        try:
            return fetch_geometry(l["id"], state)
        except Exception as e:
            print(f"  ! {l['title']}: {e}")
            return None

    with ThreadPoolExecutor(max_workers=6) as ex:
        geoms = dict(zip([l["id"] for l in layers], ex.map(safe_fetch, layers)))

    def feats_for(layer_list):
        out = []
        for l in layer_list:
            g = geoms.get(l["id"])
            if not g:
                continue
            props = make_props(l, place)
            props["area_acres"] = area_acres(g)
            for part in (explode(g) if do_explode else [g]):
                p = dict(props)
                if do_explode:
                    p["area_acres"] = area_acres(part)
                out.append({"type": "Feature", "properties": p, "geometry": part})
        return out

    missing = [l["title"] for l in layers if not geoms.get(l["id"])]
    all_feats = feats_for(layers)
    if not all_feats:
        raise RuntimeError("Gridics returned no geometry for the selected layers.")

    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in build_files(all_feats, f"{place}_selected_layers").items():
            z.writestr(name, data)
        if split:
            for l in layers:
                f = feats_for([l])
                if f:
                    for name, data in build_files(f, f"per_layer/{safe_name(l['title'])}").items():
                        z.writestr(name, data)
        if missing:
            z.writestr("README_missing_layers.txt",
                       "No geometry was returned for:\n" + "\n".join(missing))
    return zbuf.getvalue(), len(all_feats), missing


# ============================================================================
# Web page
# ============================================================================

PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Gridics Zoning Downloader</title>
<style>
  :root { --bg:#f6f7f9; --card:#fff; --line:#e3e6ea; --text:#1d2430; --muted:#6b7480;
          --accent:#1f6feb; --accent-dark:#1858c4; --err:#c62828; --ok:#2e7d32; }
  * { box-sizing:border-box; }
  body { margin:0; font:14px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
         background:var(--bg); color:var(--text); }
  .wrap { max-width:900px; margin:0 auto; padding:28px 20px 60px; }
  h1 { font-size:22px; margin:0 0 4px; }
  .sub { color:var(--muted); margin:0 0 20px; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:16px; margin-bottom:16px; }
  .row { display:flex; gap:8px; }
  input[type=text] { flex:1; padding:10px 12px; border:1px solid var(--line); border-radius:8px; font-size:14px; }
  button { padding:9px 14px; border:1px solid var(--line); border-radius:8px; background:#fff; cursor:pointer; font-size:13px; }
  button:hover { background:#f0f2f5; }
  button.primary { background:var(--accent); border-color:var(--accent); color:#fff; font-weight:600; }
  button.primary:hover { background:var(--accent-dark); }
  button:disabled { opacity:.5; cursor:not-allowed; }
  #status { margin-top:10px; min-height:20px; color:var(--muted); }
  #status.err { color:var(--err); } #status.ok { color:var(--ok); }
  .toolbar { display:flex; flex-wrap:wrap; gap:6px; align-items:center; margin-bottom:12px; }
  .toolbar input { flex:1; min-width:160px; padding:8px 10px; border:1px solid var(--line); border-radius:8px; }
  .group { margin-bottom:14px; }
  .group h3 { font-size:13px; margin:0 0 6px; display:flex; justify-content:space-between; align-items:center;
              color:var(--muted); text-transform:uppercase; letter-spacing:.03em; }
  .group h3 a { font-size:12px; color:var(--accent); cursor:pointer; text-transform:none; letter-spacing:0; margin-left:10px; }
  .list { display:grid; grid-template-columns:repeat(auto-fill,minmax(250px,1fr)); gap:4px 12px; }
  label.item { display:flex; gap:8px; align-items:flex-start; padding:5px 6px; border-radius:6px; cursor:pointer; }
  label.item:hover { background:#f3f5f8; }
  label.item input { margin-top:3px; }
  .code { color:var(--muted); font-size:11px; display:block; }
  .tag { font-size:10px; background:#e8f0fe; color:var(--accent); border-radius:4px; padding:0 5px; margin-left:4px; }
  .foot { display:flex; flex-wrap:wrap; gap:16px; align-items:center; justify-content:space-between; }
  .opts label { margin-right:16px; color:var(--muted); }
  #layersCard { display:none; }
  .meta { color:var(--muted); margin-bottom:12px; }
</style></head>
<body><div class="wrap">
  <div style="display:flex;justify-content:space-between;align-items:baseline">
    <h1>Gridics Zoning Downloader</h1>{{LOGOUT}}
  </div>
  <p class="sub">Paste a Gridics or PropZone map link, choose layers, download GeoJSON, CSV and Shapefile.</p>

  <div class="card">
    <div class="row">
      <input type="text" id="url" placeholder="https://map.gridics.com/us/fl/miami-gardens" autofocus>
      <button class="primary" id="loadBtn">Load layers</button>
    </div>
    <div id="status"></div>
  </div>

  <div class="card" id="layersCard">
    <div class="meta" id="meta"></div>
    <div class="toolbar">
      <button data-pick="zoning">Zoning districts</button>
      <button data-pick="overlays">Overlays</button>
      <button data-pick="url">On in my URL</button>
      <button data-pick="all">All</button>
      <button data-pick="none">None</button>
      <input type="text" id="filter" placeholder="Filter layers...">
    </div>
    <div id="groups"></div>
    <div class="foot">
      <div class="opts">
        <label><input type="checkbox" id="explode"> Split districts into single polygons</label>
        <label><input type="checkbox" id="split"> Also one file per layer</label>
      </div>
      <button class="primary" id="dlBtn" disabled>Download (0)</button>
    </div>
  </div>
</div>

<script>
const $ = s => document.querySelector(s);
let DATA = null;
const selected = new Set();

function status(msg, cls) { const s = $('#status'); s.textContent = msg; s.className = cls || ''; }
function esc(s) { return String(s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }

async function post(path, body) {
  const r = await fetch(path, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
  if (r.status === 401) { location.href = '/login'; throw new Error('Session expired, please log in again.'); }
  if (!r.ok) {
    let msg = r.statusText;
    try { msg = (await r.json()).error || msg; } catch (e) {}
    throw new Error(msg);
  }
  return r;
}

async function loadLayers() {
  const url = $('#url').value.trim();
  if (!url) { status('Paste a map URL first.', 'err'); return; }
  $('#loadBtn').disabled = true;
  $('#layersCard').style.display = 'none';
  status('Connecting to Gridics and loading layers...');
  try {
    DATA = await (await post('/api/layers', {url})).json();
    selected.clear();
    DATA.layers.forEach(l => { if (l.inUrl) selected.add(l.id); });
    render();
    $('#layersCard').style.display = 'block';
    status(`Loaded ${DATA.layers.length} layers.`, 'ok');
  } catch (e) {
    status('Error: ' + e.message, 'err');
  } finally {
    $('#loadBtn').disabled = false;
  }
}

function render() {
  const q = $('#filter').value.trim().toLowerCase();
  const groups = {};
  DATA.layers.forEach(l => {
    if (q && !(l.title.toLowerCase().includes(q) || l.code.toLowerCase().includes(q))) return;
    (groups[l.kind] = groups[l.kind] || []).push(l);
  });
  $('#meta').textContent = `${DATA.placeTitle || DATA.city || ''}  ·  ${DATA.place}`;
  let html = '';
  DATA.kinds.forEach(kind => {
    const items = groups[kind];
    if (!items) return;
    const nSel = items.filter(l => selected.has(l.id)).length;
    html += `<div class="group"><h3><span>${esc(kind)} (${nSel}/${items.length})</span>
      <span><a data-gall="${esc(kind)}">select all</a><a data-gnone="${esc(kind)}">clear</a></span></h3><div class="list">`;
    items.forEach(l => {
      html += `<label class="item"><input type="checkbox" data-id="${esc(l.id)}" ${selected.has(l.id) ? 'checked' : ''}>
        <span>${esc(l.title)}${l.inUrl ? '<span class="tag">in URL</span>' : ''}<span class="code">${esc(l.code)}</span></span></label>`;
    });
    html += '</div></div>';
  });
  $('#groups').innerHTML = html || '<p class="meta">No layers match the filter.</p>';
  $('#dlBtn').textContent = `Download (${selected.size})`;
  $('#dlBtn').disabled = selected.size === 0;
}

function pick(mode) {
  if (mode === 'none') selected.clear();
  else if (mode === 'all') DATA.layers.forEach(l => selected.add(l.id));
  else {
    selected.clear();
    DATA.layers.forEach(l => {
      if ((mode === 'zoning' && l.kind === DATA.kinds[0]) ||
          (mode === 'overlays' && l.kind === DATA.kinds[1]) ||
          (mode === 'url' && l.inUrl)) selected.add(l.id);
    });
  }
  render();
}

async function download() {
  const ids = [...selected];
  $('#dlBtn').disabled = true;
  status(`Downloading ${ids.length} layer(s) from Gridics...`);
  try {
    const r = await post('/api/download', {
      ids, place: DATA.place, state: DATA.state,
      explode: $('#explode').checked, split: $('#split').checked
    });
    const blob = await r.blob();
    const name = (r.headers.get('Content-Disposition') || '').match(/filename="([^"]+)"/);
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = name ? name[1] : 'gridics_layers.zip';
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 5000);
    const missing = r.headers.get('X-Missing-Layers');
    status(`Done: ${r.headers.get('X-Feature-Count')} features saved to ${a.download}` +
           (missing && missing !== '0' ? ` (${missing} layer(s) had no geometry, see README in the ZIP)` : ''), 'ok');
  } catch (e) {
    status('Error: ' + e.message, 'err');
  } finally {
    $('#dlBtn').disabled = selected.size === 0;
  }
}

$('#loadBtn').onclick = loadLayers;
$('#url').addEventListener('keydown', e => { if (e.key === 'Enter') loadLayers(); });
$('#filter').addEventListener('input', render);
$('#dlBtn').onclick = download;
document.querySelectorAll('[data-pick]').forEach(b => b.onclick = () => pick(b.dataset.pick));
$('#groups').addEventListener('change', e => {
  const id = e.target.dataset.id;
  if (!id) return;
  e.target.checked ? selected.add(id) : selected.delete(id);
  render();
});
$('#groups').addEventListener('click', e => {
  const k = e.target.dataset.gall || e.target.dataset.gnone;
  if (!k) return;
  const q = $('#filter').value.trim().toLowerCase();
  DATA.layers.filter(l => l.kind === k &&
      (!q || l.title.toLowerCase().includes(q) || l.code.toLowerCase().includes(q)))
    .forEach(l => e.target.dataset.gall ? selected.add(l.id) : selected.delete(l.id));
  render();
});
</script>
</body></html>
"""

LOGIN_PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sign in - Gridics Zoning Downloader</title>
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
  <h1>Gridics Zoning Downloader</h1>
  <p>Enter the team password to continue.</p>
  <div class="err">{{ERROR}}</div>
  <input type="password" name="password" placeholder="Password" autofocus required>
  <button type="submit">Sign in</button>
</form>
</body></html>
"""


# ============================================================================
# Login
# ============================================================================

def _sign(exp):
    pw_fp = hashlib.sha256(APP_PASSWORD.encode()).hexdigest()   # changing the password logs everyone out
    return hmac.new(SECRET_KEY, f"{exp}:{pw_fp}".encode(), hashlib.sha256).hexdigest()


def make_session_cookie():
    exp = int(time.time() + SESSION_HOURS * 3600)
    return f"{exp}.{_sign(exp)}"


def valid_session(value):
    try:
        exp, sig = value.split(".", 1)
        return int(exp) > time.time() and hmac.compare_digest(sig, _sign(int(exp)))
    except Exception:
        return False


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

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # keep the CMD window quiet

    def _send(self, status, body, ctype, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, status=200):
        self._send(status, json.dumps(obj).encode("utf-8"), "application/json")

    # ---- auth helpers
    def _client_ip(self):
        # Render sits behind Cloudflare, which sets these headers itself
        for h in ("CF-Connecting-IP", "True-Client-IP"):
            if self.headers.get(h):
                return self.headers[h].strip()
        fwd = self.headers.get("X-Forwarded-For", "")
        return fwd.split(",")[0].strip() if fwd else self.client_address[0]

    def _is_https(self):
        return self.headers.get("X-Forwarded-Proto", "").lower() == "https"

    def _authed(self):
        if not APP_PASSWORD:
            return True
        c = SimpleCookie(self.headers.get("Cookie", ""))
        return COOKIE in c and valid_session(c[COOKIE].value)

    def _cookie_header(self, value, max_age):
        flags = "; Path=/; HttpOnly; SameSite=Lax" + ("; Secure" if self._is_https() else "")
        return f"{COOKIE}={value}; Max-Age={max_age}{flags}"

    def _redirect(self, where, cookie=None):
        self.send_response(303)
        self.send_header("Location", where)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _login_page(self, error="", status=200):
        page = LOGIN_PAGE.replace("{{ERROR}}", html_lib.escape(error))
        self._send(status, page.encode("utf-8"), "text/html; charset=utf-8")

    # ---- routes
    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/healthz":
            self._send(200, b"ok", "text/plain")
        elif path == "/login":
            if not APP_PASSWORD or self._authed():
                self._redirect("/")
            else:
                self._login_page()
        elif path == "/logout":
            self._redirect("/login" if APP_PASSWORD else "/", self._cookie_header("", 0))
        elif path in ("/", "/index.html"):
            if not self._authed():
                self._redirect("/login")
                return
            logout = '<a href="/logout" style="font-size:13px;color:#6b7480">Log out</a>' if APP_PASSWORD else ""
            self._send(200, PAGE.replace("{{LOGOUT}}", logout).encode("utf-8"),
                       "text/html; charset=utf-8")
        else:
            self._send(404, b"Not found", "text/plain")

    def _handle_login(self):
        ip = self._client_ip()
        if too_many_fails(ip):
            self._login_page("Too many attempts. Try again in 15 minutes.", 429)
            return
        length = min(int(self.headers.get("Content-Length", 0)), 4096)
        form = parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
        given = (form.get("password") or [""])[0]
        if APP_PASSWORD and hmac.compare_digest(given.encode(), APP_PASSWORD.encode()):
            with _fails_lock:
                _fails.pop(ip, None)
            self._redirect("/", self._cookie_header(make_session_cookie(),
                                                     int(SESSION_HOURS * 3600)))
        else:
            record_fail(ip)
            print(f"  ! Failed login from {ip}")
            self._login_page("Wrong password.", 401)

    def do_POST(self):
        path = self.path.split("?")[0]
        if path == "/login":
            self._handle_login()
            return
        if not self._authed():
            self._json({"error": "Not logged in"}, 401)
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
            if path == "/api/layers":
                self._json(self.api_layers(body))
            elif path == "/api/download":
                self.api_download(body)
            else:
                self._json({"error": "Unknown endpoint"}, 404)
        except Exception as e:
            print(f"  ! {e}")
            try:
                self._json({"error": str(e)}, 400)
            except Exception:
                pass

    def api_layers(self, body):
        url = (body.get("url") or "").strip()
        if "gridics.com" not in url:
            raise RuntimeError("Please paste a map.gridics.com or propzone.gridics.com URL.")
        info = parse_map_url(url)
        place, place_title = resolve_place(info)
        state = info["state"] or place.split("-")[0]
        layers = list_layers(place, state, info["city"])
        if not layers:
            raise RuntimeError("Gridics returned no layers for this place.")
        url_set = set(info["url_layers"])
        for l in layers:
            l["inUrl"] = l["id"] in url_set
            l["code"] = re.sub(r"^[a-z]{2}-city-land_use-", "", l["id"])
        _layer_index.update({l["id"]: l for l in layers})
        print(f"  Loaded {len(layers)} layers for {place}")
        return {"place": place, "placeTitle": place_title, "state": state, "city": info["city"],
                "layers": layers, "kinds": [KIND_ZONING, KIND_OVERLAY, KIND_OTHER, KIND_MZO]}

    def api_download(self, body):
        ids = body.get("ids") or []
        if not ids:
            raise RuntimeError("No layers selected.")
        layers = [_layer_index.get(i) or {"id": i, "title": i, "kind": KIND_OTHER} for i in ids]
        place, state = body.get("place"), body.get("state")
        print(f"  Downloading {len(layers)} layer(s)...")
        data, n, missing = make_zip(layers, place, state,
                                    bool(body.get("explode")), bool(body.get("split")))
        fname = f"{place}_{time.strftime('%Y%m%d_%H%M')}.zip"
        print(f"  Done: {n} features -> {fname}")
        self._send(200, data, "application/zip", {
            "Content-Disposition": f'attachment; filename="{fname}"',
            "X-Feature-Count": str(n), "X-Missing-Layers": str(len(missing)),
            "Access-Control-Expose-Headers": "Content-Disposition, X-Feature-Count, X-Missing-Layers"})


_layer_index = {}


def free_port(start):
    for port in range(start, start + 50):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port
    raise RuntimeError("No free port found.")


def main():
    if SERVER_MODE:
        if not APP_PASSWORD:
            sys.exit("APP_PASSWORD is not set. Add it as an environment variable before going live.")
        host, port = "0.0.0.0", int(os.environ["PORT"])
    else:
        host, port = "127.0.0.1", free_port(PORT)

    server = ThreadingHTTPServer((host, port), Handler)
    url = f"http://localhost:{port}"
    print("=" * 56)
    print("  Gridics Zoning Downloader is running")
    print(f"  Mode: {'server' if SERVER_MODE else 'local'}  |  "
          f"Password: {'on' if APP_PASSWORD else 'off'}  |  Port: {port}")
    if not SERVER_MODE:
        print(f"  Open: {url}")
        print("  Press Ctrl+C to stop")
    if not HAS_PYSHP:
        print("  Note: 'pip install pyshp' to also get Shapefiles")
    print("=" * 56, flush=True)
    if not SERVER_MODE:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
        server.server_close()


if __name__ == "__main__":
    main()
