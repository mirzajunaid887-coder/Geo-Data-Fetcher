#!/usr/bin/env python3
"""
AxisGIS Layer Downloader — frontend + API

User pastes MapServer URL only.
Token auto-fetched from www.axisgis.com/{slug}/.

API:
  POST /extract_layers  → list layers
  POST /download_layer  → GeoJSON in response (client downloads / views)
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlparse

import requests
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; AxisGIS-Downloader/1.0)",
    "Accept": "application/json, text/html, */*",
}
SESSION = requests.Session()
SESSION.headers.update(HEADERS)
TIMEOUT = 25
QUERY_TIMEOUT = 120

STATIC_DIR = Path(__file__).parent / "static"
STATIC_DIR.mkdir(exist_ok=True)

app = FastAPI(title="AxisGIS Layer Downloader", version="3.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class ExtractLayersRequest(BaseModel):
    mapserver_url: str = Field(..., description="MapServer root URL")


class DownloadLayerRequest(BaseModel):
    mapserver_url: str
    layer_id: int
    layer_name: Optional[str] = None
    as_file: bool = False  # if True, stream file download; else JSON for UI


def normalize_mapserver_url(url: str) -> str:
    url = url.strip().split("?")[0].rstrip("/")
    if re.search(r"/MapServer/\d+$", url, re.I):
        url = re.sub(r"/\d+$", "", url)
    if not url.lower().endswith("mapserver"):
        raise ValueError("URL must end with MapServer")
    return url


def slug_from_mapserver(url: str) -> Optional[str]:
    path = urlparse(url).path
    m = re.search(r"/services/([^/]+)/", path, re.I)
    return m.group(1) if m else None


def extract_app_config(html: str) -> Optional[dict]:
    m = re.search(r"window\.appConfig\s*=\s*(\{)", html)
    if not m:
        return None
    start = m.start(1)
    depth = 0
    for i, ch in enumerate(html[start:], start=start):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(html[start : i + 1])
                except json.JSONDecodeError:
                    return None
    return None


def get_token_from_config(config: dict) -> Optional[str]:
    tokens = (config.get("root") or {}).get("arcgis", {}).get("token") or {}
    if not isinstance(tokens, dict):
        return None
    for host in ("www.axisgis.com", "axisgis.com", "next.axisgis.com"):
        t = tokens.get(host)
        if isinstance(t, str) and len(t) > 50:
            return t
    for k, t in tokens.items():
        if k == "bingBirdsEye":
            continue
        if isinstance(t, str) and len(t) > 50:
            return t
    return None


def fetch_token_for_slug(slug: str) -> str:
    page_url = f"https://www.axisgis.com/{slug}/"
    try:
        r = SESSION.get(page_url, timeout=TIMEOUT, allow_redirects=True)
    except requests.RequestException as e:
        raise HTTPException(status_code=502, detail=f"Could not reach AxisGIS page: {e}")

    if r.status_code != 200:
        r = SESSION.get(f"https://www.axisgis.com/{slug}", timeout=TIMEOUT, allow_redirects=True)
        if r.status_code != 200:
            raise HTTPException(status_code=404, detail=f"AxisGIS page not found for slug '{slug}'")

    config = extract_app_config(r.text)
    if not config:
        raise HTTPException(status_code=500, detail=f"No appConfig on {page_url}")
    token = get_token_from_config(config)
    if not token:
        raise HTTPException(status_code=500, detail="No usable ArcGIS token in appConfig")
    return token


def resolve_token(mapserver_url: str) -> tuple[str, str]:
    try:
        ms_url = normalize_mapserver_url(mapserver_url)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    slug = slug_from_mapserver(ms_url)
    if not slug:
        raise HTTPException(status_code=400, detail="Could not parse service slug from MapServer URL")
    token = fetch_token_for_slug(slug)
    return ms_url, token


def probe_mapserver(url: str, token: str) -> Dict[str, Any]:
    r = SESSION.get(url, params={"f": "json", "token": token}, timeout=TIMEOUT)
    if r.status_code != 200:
        raise HTTPException(status_code=r.status_code, detail=f"MapServer HTTP {r.status_code}")
    data = r.json()
    err = data.get("error")
    if err:
        msg = err.get("message") or str(err)
        if "token" in msg.lower():
            raise HTTPException(status_code=401, detail=f"Token rejected: {msg}")
        raise HTTPException(status_code=400, detail=msg)
    return data


def is_group_layer(layer: dict) -> bool:
    t = (layer.get("type") or "").lower()
    return t == "group layer" or bool(layer.get("subLayerIds"))


def query_layer(layer_url: str, token: str) -> Dict[str, Any]:
    base = layer_url.split("?")[0].rstrip("/")
    params: Dict[str, Any] = {
        "where": "1=1",
        "outFields": "*",
        "returnGeometry": "true",
        "outSR": "4326",
        "f": "json",
        "token": token,
    }
    r = SESSION.get(f"{base}/query", params=params, timeout=QUERY_TIMEOUT)
    data = r.json() if r.status_code == 200 else {}

    if data.get("error") or not data.get("features"):
        params.pop("outSR", None)
        r = SESSION.get(f"{base}/query", params=params, timeout=QUERY_TIMEOUT)
        data = r.json() if r.status_code == 200 else {}

    if data.get("error"):
        raise HTTPException(status_code=400, detail=str(data["error"]))
    return data


def features_to_geojson(features: list) -> dict:
    def geom_type(g):
        if not g:
            return None
        if "rings" in g:
            return "Polygon"
        if "paths" in g:
            return "LineString"
        if "x" in g and "y" in g:
            return "Point"
        return None

    def coords(g):
        if not g:
            return None
        if "rings" in g:
            return g["rings"]
        if "paths" in g:
            return g["paths"][0] if g["paths"] else None
        if "x" in g and "y" in g:
            return [g["x"], g["y"]]
        return None

    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": (
                    {
                        "type": geom_type(f.get("geometry")),
                        "coordinates": coords(f.get("geometry")),
                    }
                    if f.get("geometry")
                    else None
                ),
                "properties": f.get("attributes") or {},
            }
            for f in features
        ],
    }


def safe_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", name or "layer")[:80]


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/extract_layers")
def extract_layers(req: ExtractLayersRequest):
    ms_url, token = resolve_token(req.mapserver_url)
    data = probe_mapserver(ms_url, token)
    layers_raw = data.get("layers") or []

    layers = []
    for L in layers_raw:
        lid = L.get("id")
        name = (L.get("name") or "").strip()
        full_url = f"{ms_url}/{lid}"
        layers.append(
            {
                "id": lid,
                "name": name,
                "type": L.get("type") or "",
                "geometryType": L.get("geometryType"),
                "is_group": is_group_layer(L),
                "layer_url": full_url,
                "is_zoning_like": any(
                    k in name.lower()
                    for k in ("zoning", "zone", "land use", "landuse", "district")
                )
                and not any(
                    x in name.lower()
                    for x in ("school", "fire", "flood", "parcel", "tax")
                ),
            }
        )

    # also flat map for simple clients
    layer_map = {str(L["id"]): L["name"] for L in layers}

    return {
        "mapserver_url": ms_url,
        "slug": slug_from_mapserver(ms_url),
        "token_ok": True,
        "layer_count": len(layers),
        "layers": layers,
        "layer_map": layer_map,
        "service_name": data.get("mapName") or data.get("serviceDescription") or "",
    }


@app.post("/download_layer")
def download_layer(req: DownloadLayerRequest):
    """
    Returns GeoJSON.
    - as_file=false (default): JSON body for the frontend (view + client-side save)
    - as_file=true: attachment stream for curl / direct download
    Nothing stored on the server.
    """
    ms_url, token = resolve_token(req.mapserver_url)
    layer_url = f"{ms_url}/{req.layer_id}"
    data = query_layer(layer_url, token)
    features = data.get("features") or []
    geojson = features_to_geojson(features)

    slug = slug_from_mapserver(ms_url) or "layer"
    label = req.layer_name or f"{slug}_layer_{req.layer_id}"
    fname = f"{safe_filename(label)}.geojson"
    body = json.dumps(geojson, indent=2)

    if req.as_file:
        return Response(
            content=body,
            media_type="application/geo+json",
            headers={
                "Content-Disposition": f'attachment; filename="{fname}"',
                "X-Feature-Count": str(len(features)),
                "X-Layer-URL": layer_url,
            },
        )

    return {
        "ok": True,
        "layer_url": layer_url,
        "feature_count": len(features),
        "filename": fname,
        "geojson": geojson,
    }


@app.get("/")
def serve_index():
    return FileResponse(STATIC_DIR / "index.html")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("backend:app", host="0.0.0.0", port=8000, reload=True)
