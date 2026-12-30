#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
=====================================================================
 ArcGIS Map Data Downloader  -  interactive, unauthenticated
=====================================================================

WHAT IT DOES
  1. Opens the map URL you paste.
  2. Finds the ArcGIS organization behind it.
  3. Enumerates every layer published by that organization:
        - the open service directory on services*.arcgis.com/<orgId>
        - the organization's public item catalog
        - web maps / app configs referenced by those items
  4. Shows you a numbered table of every layer with its row count.
  5. You pick a layer (or several), and it downloads every record of that
     layer with pagination (resultOffset / resultRecordCount).

OUTPUT
  Default: GeoJSON  (.geojson) - QGIS-ready, one Feature per record.
  Optional: CSV     (--csv)    - one row per record, lon/lat + geometry_json.

  GeoJSON is streamed to a .ndjson sidecar while downloading, then
  atomically assembled into a .geojson at the end. If the run is
  interrupted you keep the .ndjson and can resume.

REQUIREMENTS
  Python 3.7+   and   requests
      pip install requests

USAGE
  python arcgis_downloader.py                     (prompts for URL)
  python arcgis_downloader.py "https://....."     (URL on command line)
  python arcgis_downloader.py --limit 500 ...
  python arcgis_downloader.py --csv ...           (old CSV output)
  python arcgis_downloader.py --where "STATE='CA'"

Read-only. It never writes, edits or deletes anything on the server.
"""

import argparse
import csv
import json
import os
import re
import sys
import time
from urllib.parse import urlparse

try:
    import requests
except ImportError:
    sys.exit("This script needs the 'requests' module.\n"
             "Install it with:   pip install requests")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36")
TIMEOUT = 60
SVC_TYPES = ("FeatureServer", "MapServer", "ImageServer", "VectorTileServer")
SVC_RE = re.compile(r"https?://[^\s\"'<>\\]+?/(FeatureServer|MapServer|"
                    r"ImageServer|VectorTileServer)(?:/\d+)?", re.I)

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


# ---------------------------------------------------------------------
#  small helpers
# ---------------------------------------------------------------------
def line(char="-", n=72):
    print(char * n)


def ask(prompt):
    try:
        return input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        print("\nCancelled.")
        sys.exit(0)


def sanitize(name, fallback="layer"):
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", (name or fallback)).strip("_")
    return (name or fallback)[:80]


class Net:
    """HTTP with retries, backoff, and a request counter."""

    def __init__(self, sleep=0.2):
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "Accept": "application/json, */*"})
        self.sleep = sleep
        self.count = 0

    def get(self, url, params=None, tries=4, timeout=TIMEOUT):
        params = dict(params or {})
        params.setdefault("f", "json")
        err = None
        for attempt in range(tries):
            try:
                r = self.s.get(url, params=params, timeout=timeout)
                self.count += 1
                if r.status_code == 429:
                    err = "rate limited (429)"
                    time.sleep(5 * (attempt + 1))
                    continue
                if r.status_code != 200 or not r.text.strip():
                    err = "HTTP %s" % r.status_code
                    time.sleep(1.5 * (attempt + 1))
                    continue
                try:
                    data = r.json()
                except ValueError:
                    err = "non-JSON reply"
                    time.sleep(1.5 * (attempt + 1))
                    continue
                if isinstance(data, dict) and "error" in data:
                    e = data["error"]
                    if isinstance(e, dict):
                        return data
                    return data
                return data
            except requests.RequestException as e:
                err = str(e)
                time.sleep(1.5 * (attempt + 1))
        return {"error": {"message": err or "request failed"}}


def err_of(data):
    if isinstance(data, dict) and isinstance(data.get("error"), dict):
        return data["error"].get("message") or "error"
    if isinstance(data, dict) and data.get("error"):
        return str(data["error"])
    return None


# ---------------------------------------------------------------------
#  ArcGIS geometry  ->  GeoJSON geometry
# ---------------------------------------------------------------------
def _signed_area(ring):
    """Shoelace area. Positive = counter-clockwise (x right, y up)."""
    if len(ring) < 3:
        return 0.0
    s = 0.0
    n = len(ring)
    for i in range(n):
        x1, y1 = ring[i][0], ring[i][1]
        x2, y2 = ring[(i + 1) % n][0], ring[(i + 1) % n][1]
        s += x1 * y2 - x2 * y1
    return s * 0.5


def _point_in_ring(pt, ring):
    """Ray-casting. Returns True if pt is inside the ring."""
    x, y = pt[0], pt[1]
    inside = False
    n = len(ring)
    if n < 3:
        return False
    j = n - 1
    for i in range(n):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if ((yi > y) != (yj > y)) and \
           (x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-30) + xi):
            inside = not inside
        j = i
    return inside


def _vertex(v):
    """ArcGIS vertex -> [x, y] or [x, y, z]. Drops M values."""
    out = [v[0], v[1]]
    if len(v) >= 3:
        out.append(v[2])
    return out


def _rings_to_polygons(rings):
    """
    Split ArcGIS polygon rings into GeoJSON polygon parts.
    ArcGIS: outer rings are clockwise (negative shoelace area),
    inner rings (holes) are counter-clockwise (positive area).
    """
    rings = [[_vertex(v) for v in r] for r in rings if len(r) >= 3]
    if not rings:
        return []
    if len(rings) == 1:
        return [rings]

    exteriors = [r for r in rings if _signed_area(r) < 0]
    holes = [r for r in rings if _signed_area(r) >= 0]

    if not exteriors:
        # Orientation unknown - be pragmatic, treat each ring as its own polygon
        return [[r] for r in rings]

    parts = [[ext] for ext in exteriors]

    if len(exteriors) == 1:
        parts[0].extend(holes)
        return parts

    # Multiple exteriors -> assign each hole to the smallest ring that contains it
    for hole in holes:
        pt = hole[0]
        target = None
        for i, ext in enumerate(exteriors):
            if _point_in_ring(pt, ext):
                if target is None or \
                   abs(_signed_area(ext)) < abs(_signed_area(exteriors[target])):
                    target = i
        if target is not None:
            parts[target].append(hole)
        else:
            parts.append([hole])
    return parts


def arcgis_to_geojson_geom(g):
    """Convert an ArcGIS REST geometry object to a GeoJSON geometry object."""
    if not g or not isinstance(g, dict):
        return None

    # Point / Point+Z
    if "x" in g and "y" in g:
        coords = [g["x"], g["y"]]
        if "z" in g:
            coords.append(g["z"])
        return {"type": "Point", "coordinates": coords}

    # Multipoint
    if "points" in g:
        return {"type": "MultiPoint",
                "coordinates": [_vertex(p) for p in g["points"]]}

    # Polyline
    if "paths" in g:
        paths = [[_vertex(v) for v in path] for path in g["paths"] if len(path) >= 2]
        if not paths:
            return None
        if len(paths) == 1:
            return {"type": "LineString", "coordinates": paths[0]}
        return {"type": "MultiLineString", "coordinates": paths}

    # Polygon
    if "rings" in g:
        polys = _rings_to_polygons(g["rings"])
        if not polys:
            return None
        if len(polys) == 1:
            return {"type": "Polygon", "coordinates": polys[0]}
        return {"type": "MultiPolygon", "coordinates": polys}

    return None


# ---------------------------------------------------------------------
#  discovery
# ---------------------------------------------------------------------
def org_from_input(net, url):
    p = urlparse(url if "://" in url else "https://" + url)
    host = "%s://%s" % (p.scheme, p.netloc)
    d = net.get(host + "/sharing/rest/portals/self")
    if not err_of(d) and d.get("id"):
        return d.get("id"), d.get("name"), host
    return None, None, host


def probe_service_directories(net, orgid):
    found = []
    for prefix in ("", "1", "2", "3", "4", "5", "6", "7", "8", "9"):
        host = "https://services%s.arcgis.com" % prefix
        url = "%s/%s/arcgis/rest/services" % (host, orgid)
        d = net.get(url, tries=2, timeout=25)
        if not isinstance(d, dict) or err_of(d):
            continue
        svcs = d.get("services") or []
        if svcs:
            print("   directory OPEN: %s  (%d service(s))" % (url, len(svcs)))
            for s in svcs:
                nm, ty = s.get("name"), s.get("type")
                if nm and ty in SVC_TYPES:
                    found.append("%s/%s/%s" % (url, nm, ty))
        for folder in (d.get("folders") or [])[:25]:
            fd = net.get("%s/%s" % (url, folder), tries=2, timeout=25)
            for s in (fd.get("services") or []) if isinstance(fd, dict) else []:
                nm, ty = s.get("name"), s.get("type")
                if nm and ty in SVC_TYPES:
                    found.append("%s/%s/%s" % (url, nm, ty))
    return found


def search_org_items(net, orgid):
    items, start = [], 1
    while True:
        d = net.get("https://www.arcgis.com/sharing/rest/search",
                    {"q": "orgid:%s" % orgid, "num": 100, "start": start})
        if err_of(d) or "results" not in d:
            break
        total = d.get("total", 0)
        items.extend(d["results"])
        start += 100
        if start > total or start > 1000:
            break
        print("   ... %d/%d items" % (len(items), total))
    return items


def mine_items_for_services(net, items, cap=40):
    def urls_in(obj, depth=0):
        acc = []
        if depth > 10:
            return acc
        if isinstance(obj, dict):
            for k, v in obj.items():
                if isinstance(v, str):
                    for m in SVC_RE.findall(v):
                        acc.append(m)
                else:
                    acc.extend(urls_in(v, depth + 1))
        elif isinstance(obj, list):
            for v in obj:
                acc.extend(urls_in(v, depth + 1))
        return acc

    targets = [i for i in items
               if i.get("type") in ("Web Map", "Web Mapping Application",
                                    "Web Experience", "Dashboard", "Instant App",
                                    "StoryMap", "Web Scene")]
    found = []
    for i, it in enumerate(targets[:cap], 1):
        d = net.get("https://www.arcgis.com/sharing/rest/content/items/%s/data"
                    % it["id"])
        if err_of(d):
            continue
        found.extend(urls_in(d))
        if i % 10 == 0:
            print("   ... %d/%d configs" % (i, min(len(targets), cap)))
    return found


def base_service(url):
    m = SVC_RE.search(url)
    return m.group(0) if m else None


def build_inventory(net, service_urls, show_progress=True):
    seen, services = set(), []
    for u in service_urls:
        b = base_service(u)
        if b and b not in seen:
            seen.add(b)
            services.append(b)

    layers = []
    for i, svc in enumerate(services, 1):
        kind = svc.rsplit("/", 1)[-1]
        info = net.get(svc, tries=3, timeout=40)
        if err_of(info):
            if show_progress:
                print("   [%d/%d] skipped %s (%s)"
                      % (i, len(services), short_name(svc), err_of(info)[:40]))
            continue
        for key, ltype in (("layers", "layer"), ("tables", "table")):
            for lay in info.get(key) or []:
                lid = lay.get("id")
                lu = "%s/%s" % (svc, lid)
                meta = net.get(lu, tries=2, timeout=40)
                if err_of(meta):
                    rows = None
                else:
                    c = net.get("%s/query" % lu,
                                {"where": "1=1", "returnCountOnly": "true"},
                                tries=2, timeout=40)
                    rows = c.get("count")
                layers.append({
                    "service": svc,
                    "kind": kind,
                    "layer_id": lid,
                    "type": ltype,
                    "name": lay.get("name") or ("layer %s" % lid),
                    "rows": rows,
                    "url": lu,
                    "maxRecordCount": (meta or {}).get("maxRecordCount") or 1000,
                    "supportsPagination": (meta or {}).get("supportsPagination", True),
                })
        if show_progress:
            print("   [%d/%d] %-46s %2d layer(s)"
                  % (i, len(services), short_name(svc), len(info.get("layers") or [])))
    return layers


def short_name(svc):
    parts = svc.split("/")
    if len(parts) >= 3:
        return parts[-2] + "/" + parts[-1]
    return svc


# ---------------------------------------------------------------------
#  selection UI
# ---------------------------------------------------------------------
def show_layers(layers, needle=None):
    shown = []
    print()
    print("  %-4s %-26s %-40s %10s %6s" %
          ("#", "SERVICE", "LAYER", "ROWS", "FIELDS"))
    line()
    n = 0
    for lay in layers:
        label = "%s  [%s]" % (lay["name"],
                              lay.get("type") or lay.get("kind") or "layer")
        hay = (lay["service"] + " " + label).lower()
        if needle and needle.lower() not in hay:
            continue
        n += 1
        shown.append(lay)
        rows = lay["rows"]
        print("  %-4d %-26s %-40s %10s %6s" %
              (n, short_name(lay["service"])[:26],
               label[:40], "-" if rows is None else rows,
               lay.get("field_count", "")))
    line()
    total = sum(l["rows"] for l in shown if isinstance(l["rows"], int))
    print("  %d layer(s) shown, %s rows total" % (len(shown), format(total, ",")))
    return shown


def pick_layers(layers):
    while True:
        shown = show_layers(layers)
        if not shown:
            choice = ask("\n  filter text (or 'q' to quit): ")
            if choice.lower() == "q":
                return []
            shown = show_layers(layers, choice)
            if not shown:
                continue
        raw = ask("\n  layer number(s) to download  "
                  "[e.g. 3 | 1,4,7 | 'f' filter | 'q' quit]: ")
        if raw.lower() == "q":
            return []
        if raw.lower() == "f":
            needle = ask("  filter text: ")
            shown = show_layers(layers, needle)
            layers = shown or layers
            continue
        picks, ok = [], True
        for tok in re.split(r"[,\s]+", raw):
            if not tok:
                continue
            if not tok.isdigit() or not (1 <= int(tok) <= len(shown)):
                ok = False
                break
            picks.append(shown[int(tok) - 1])
        if not ok or not picks:
            print("  invalid selection, try again.")
            continue
        return picks


# ---------------------------------------------------------------------
#  download
# ---------------------------------------------------------------------
def progress(got, total, start, label=""):
    pct = (100.0 * got / total) if total else 0.0
    elapsed = max(time.time() - start, 0.001)
    rate = got / elapsed
    eta = (total - got) / rate if rate > 1 else 0
    sys.stdout.write("\r  %-10s %7d/%-7d %5.1f%%  %6.0f rows/s  eta %3.0fs   "
                     % (label, got, total, pct, rate, eta))
    sys.stdout.flush()


def _check_sr(data, state):
    """Warn once if the server ignored our outSR=4326 request."""
    if state.get("warned"):
        return
    sr = data.get("spatialReference") or {}
    wkid = sr.get("latestWkid") or sr.get("wkid")
    if wkid is None:
        feats = data.get("features") or []
        if feats:
            sr = (feats[0].get("geometry") or {}).get("spatialReference") or {}
            wkid = sr.get("latestWkid") or sr.get("wkid")
    try:
        wkid = int(wkid)
    except (TypeError, ValueError):
        wkid = None
    if wkid and wkid != 4326:
        print("\n  NOTE: server returned wkid %s, not 4326. "
              "QGIS may place features incorrectly." % wkid)
    state["warned"] = True


def write_csv_chunk(path, chunk):
    if not chunk:
        return
    keys = keys_of(chunk[0])
    new = not os.path.exists(path) or os.path.getsize(path) == 0
    with open(path, "a", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        if new:
            w.writerow(keys + ["lon", "lat", "geometry_json"])
        for f in chunk:
            a = f.get("attributes") or {}
            g = f.get("geometry") or {}
            lon = g.get("x", "")
            lat = g.get("y", "")
            blob = ""
            if lon == "" and isinstance(g, dict) and g:
                blob = json.dumps(g, separators=(",", ":"))
            w.writerow([a.get(k) for k in keys] + [lon, lat, blob])


_KEYS_CACHE = {}


def keys_of(feature):
    keys = list((feature.get("attributes") or {}).keys())
    if keys:
        _KEYS_CACHE["k"] = keys
    return keys or _KEYS_CACHE.get("k") or ["OBJECTID"]


def write_geojson_chunk(ndjson_path, chunk):
    if not chunk:
        return
    with open(ndjson_path, "a", encoding="utf-8") as fh:
        for f in chunk:
            feat = {
                "type": "Feature",
                "properties": f.get("attributes") or {},
                "geometry": arcgis_to_geojson_geom(f.get("geometry")),
            }
            fh.write(json.dumps(feat, separators=(",", ":"),
                                ensure_ascii=False) + "\n")


def assemble_geojson(ndjson_path, out_path):
    """Turn the streamed .ndjson into a valid FeatureCollection."""
    print("  assembling %s ..." % out_path)
    tmp = out_path + ".tmp"
    n = 0
    with open(tmp, "w", encoding="utf-8") as out:
        out.write('{"type":"FeatureCollection","features":[\n')
        first = True
        with open(ndjson_path, encoding="utf-8") as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                if not first:
                    out.write(",\n")
                out.write(raw)
                first = False
                n += 1
        out.write("\n]}\n")
    os.replace(tmp, out_path)
    try:
        os.remove(ndjson_path)
    except OSError:
        pass
    print("  wrote %s feature(s) to %s" % (format(n, ","), out_path))


def check_resume_state(out_path, as_geojson):
    """True if any partial run for this output exists on disk."""
    candidates = [out_path]
    if as_geojson:
        candidates.append(out_path + ".ndjson")
    else:
        candidates.append(out_path + ".offset")
    return any(os.path.exists(c) and os.path.getsize(c) > 0
               for c in candidates)


def download(net, lay, out_path, limit=None, page_size=None, where="1=1",
             fields="*", geometry=True, as_geojson=False, resume=False):
    url = lay["url"] + "/query"
    total = lay["rows"]
    if total is None:
        d = net.get(url, {"where": where, "returnCountOnly": "true"})
        total = d.get("count") or 0

    max_rc = lay.get("maxRecordCount") or 1000
    page = int(page_size or max_rc)
    if page > max_rc:
        page = max_rc

    target = total if limit is None else min(total, limit)
    start = time.time()
    got = 0
    offset_path = out_path + ".offset"
    ndjson_path = (out_path + ".ndjson") if as_geojson else None

    # -------- resume state --------
    offset = 0
    if as_geojson:
        if resume and os.path.exists(ndjson_path):
            # line count is the source of truth for the ndjson sidecar
            with open(ndjson_path, encoding="utf-8") as fh:
                offset = sum(1 for ln in fh if ln.strip())
            print("  resuming: %d features already on disk" % offset)
        else:
            open(ndjson_path, "w", encoding="utf-8").close()
            offset = 0
    else:
        if resume and os.path.exists(offset_path):
            try:
                offset = int(open(offset_path).read().strip())
            except Exception:
                offset = 0

    print("\n  layer      : %s (id %s)" % (lay["name"], lay["layer_id"]))
    print("  service    : %s" % lay["service"])
    print("  rows total : %s" % format(total, ","))
    print("  page size  : %d   (maxRecordCount=%s, supportsPagination=%s)"
          % (page, max_rc, lay.get("supportsPagination")))
    print("  output     : %s%s" % (out_path,
          " (streaming via .ndjson)" if as_geojson else ""))
    if offset:
        print("  resuming at: offset %d" % offset)
    print()

    base = {"where": where, "outFields": fields, "outSR": "4326",
            "returnGeometry": "true" if geometry else "false"}
    use_offset = lay.get("supportsPagination", True) is not False
    sr_state = {}

    def emit(chunk):
        if as_geojson:
            write_geojson_chunk(ndjson_path, chunk)
        else:
            write_csv_chunk(out_path, chunk)

    if use_offset:
        while got + offset < target:
            take = min(page, target - (got + offset))
            params = dict(base,
                          resultOffset=str(offset + got),
                          resultRecordCount=str(take))
            data = net.get(url, params)
            if err_of(data):
                print("\n  server refused the page: %s" % err_of(data))
                print("  (this layer probably needs a login - stopping here)")
                break
            _check_sr(data, sr_state)
            chunk = data.get("features") or []
            if not chunk:
                break
            got += len(chunk)
            emit(chunk)
            progress(got + offset, target, start, "downloading")
            if not as_geojson:
                with open(offset_path, "w") as fh:
                    fh.write(str(offset + got))
            if not data.get("exceededTransferLimit") and len(chunk) < take:
                if offset + got >= total:
                    break
            time.sleep(net.sleep)
    else:
        print("  this layer ignores offsets - paging by object id instead")
        ids = (net.get(url, {"where": where, "returnIdsOnly": "true"})
               .get("objectIds") or [])
        target = min(len(ids), target)
        for i in range(offset, target, page):
            part = ids[i:i + page]
            data = net.get(url, dict(base, objectIds=",".join(map(str, part))))
            if err_of(data):
                print("\n  refused: %s" % err_of(data))
                break
            _check_sr(data, sr_state)
            chunk = data.get("features") or []
            got += len(chunk)
            emit(chunk)
            progress(min(i + page, target), target, start, "downloading")
            time.sleep(net.sleep)

    sys.stdout.write("\n")
    if as_geojson:
        assemble_geojson(ndjson_path, out_path)
    if os.path.exists(offset_path):
        os.remove(offset_path)
    return got, total


# ---------------------------------------------------------------------
#  main
# ---------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("url", nargs="?", help="map / app / service URL")
    ap.add_argument("--limit", type=int, default=None, help="max rows per layer")
    ap.add_argument("--page", type=int, default=None, help="rows per request")
    ap.add_argument("--where", default="1=1", help="SQL filter")
    ap.add_argument("--fields", default="*", help="comma separated field list")
    ap.add_argument("--no-geometry", action="store_true", help="attributes only")
    ap.add_argument("--csv", action="store_true",
                    help="write CSV instead of the default GeoJSON")
    ap.add_argument("--geojson", action="store_true",
                    help="(default) write GeoJSON - kept for compatibility")
    ap.add_argument("--sleep", type=float, default=0.2, help="delay between pages")
    ap.add_argument("--outdir", default="downloads")
    a = ap.parse_args()
    as_geojson = not a.csv

    net = Net(sleep=a.sleep)
    print()
    line("=")
    print(" ArcGIS Map Data Downloader   ->  %s"
          % ("GeoJSON (QGIS-ready)" if as_geojson else "CSV"))
    line("=")
    print(" Paste the map URL you were given (it can also be a FeatureServer")
    print(" or MapServer URL, or a single layer URL).")
    print()
    url = a.url or ask(" Map URL: ")
    if not url:
        sys.exit("no URL given.")
    if "://" not in url:
        url = "https://" + url

    os.makedirs(a.outdir, exist_ok=True)

    # ---- direct layer URL -------------------------------------------------
    if re.search(r"/(FeatureServer|MapServer)/\d+/?$", url, re.I):
        print("\n That is a single layer URL - going straight to download.")
        lay = {"url": url.rstrip("/"), "service": url.rsplit("/", 1)[0],
               "layer_id": url.rstrip("/").rsplit("/", 1)[1], "name": "layer",
               "type": "layer", "kind": url.rsplit("/", 2)[-2], "rows": None,
               "field_count": "",
               "maxRecordCount": 1000, "supportsPagination": True}
        meta = net.get(lay["url"])
        if not err_of(meta):
            lay["name"] = meta.get("name") or lay["name"]
            lay["maxRecordCount"] = meta.get("maxRecordCount") or 1000
            lay["supportsPagination"] = meta.get("supportsPagination", True)
            lay["field_count"] = len(meta.get("fields") or [])
        cnt = net.get(lay["url"] + "/query",
                      {"where": "1=1", "returnCountOnly": "true"})
        if not err_of(cnt):
            lay["rows"] = cnt.get("count")
        layers = [lay]
    else:
        # ---- discovery ---------------------------------------------------
        print("\n[1/4] Reading the portal behind that URL ...")
        orgid, orgname, host = org_from_input(net, url)
        if orgid:
            print("      organization: %s" % orgname)
            print("      org id      : %s" % orgid)
        else:
            print("      could not identify an organization from that URL.")
            orgid = ask("      enter the org id manually (or blank to skip): ")

        svc_urls = []
        if orgid:
            print("\n[2/4] Looking for an open service directory ...")
            dir_svcs = probe_service_directories(net, orgid)
            print("      %d service(s) from directory listings" % len(dir_svcs))
            svc_urls.extend(dir_svcs)

            print("\n[3/4] Reading the public item catalog ...")
            items = search_org_items(net, orgid)
            print("      %d public item(s)" % len(items))
            for it in items:
                if it.get("url") and base_service(it["url"]):
                    svc_urls.append(it["url"])
            print("      mining web maps and app configs for more service URLs ...")
            svc_urls.extend(mine_items_for_services(net, items))

        if not svc_urls:
            print("\n      nothing found automatically.")
            manual = ask("      paste a FeatureServer/MapServer URL "
                         "(or blank to quit): ")
            if not manual:
                sys.exit(0)
            svc_urls = [manual]

        print("\n[4/4] Expanding services into layers and counting rows ...")
        layers = build_inventory(net, svc_urls)
        if not layers:
            sys.exit("\n no readable layer found (everything requires a login).")

        for lay in layers:
            meta = net.get(lay["url"], tries=1, timeout=30)
            if not err_of(meta):
                lay["field_count"] = len(meta.get("fields") or [])

    # ---- choose ----------------------------------------------------------
    print("\n%d layer(s) available." % len(layers))
    picks = pick_layers(layers)
    if not picks:
        print(" nothing selected.")
        return

    # ---- download --------------------------------------------------------
    summary = []
    for lay in picks:
        fname = sanitize("%s__%s_%s" % (
            short_name(lay["service"]).replace("/", "_"),
            lay["layer_id"], lay["name"]))
        ext = ".geojson" if as_geojson else ".csv"
        out_path = os.path.join(a.outdir, fname + ext)
        resume = False

        if check_resume_state(out_path, as_geojson):
            print("\n  partial data for %s already exists." % out_path)
            choice = ask("  [a]ppend/resume, [o]verwrite, [s]kip, [n]ew name? ")
            if choice.lower().startswith("s"):
                continue
            if choice.lower().startswith("o"):
                for suffix in ("", ".ndjson", ".offset", ".tmp"):
                    p = out_path + suffix
                    if os.path.exists(p):
                        os.remove(p)
            elif choice.lower().startswith("n"):
                newname = ask("  new file name: ")
                out_path = os.path.join(a.outdir, sanitize(newname) + ext)
            else:
                resume = True

        try:
            got, total = download(net, lay, out_path, a.limit, a.page,
                                  a.where, a.fields, not a.no_geometry,
                                  as_geojson, resume)
        except KeyboardInterrupt:
            print("\n interrupted - everything written so far is kept.")
            if as_geojson and os.path.exists(out_path + ".ndjson"):
                print("  (partial data lives in %s.ndjson - rerun "
                      "and pick [a]ppend to resume)" % out_path)
            break
        summary.append((lay["name"], got, total, out_path))

    print()
    line("=")
    print(" SUMMARY  (format: %s)" % ("GeoJSON" if as_geojson else "CSV"))
    line("=")
    for name, got, total, path in summary:
        flag = "OK" if (total is None or got >= total) else "INCOMPLETE"
        print("  %-8s %7s / %-7s rows   %s" %
              (flag, format(got, ","), format(total or 0, ","), path))
    print("  requests used: %d" % net.count)
    line("=")
    print("\nDone. Files are in: %s" % os.path.abspath(a.outdir))
    if os.name == "nt":
        ask("\nPress Enter to close ...")


if __name__ == "__main__":
    main()