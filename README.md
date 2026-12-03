# Geo Data Fetcher (private)

By Muhammad Junaid Baig.

Paste a map link, choose layers, and download GeoJSON, CSV and Shapefile in one ZIP.
Each data source has its own tab.

| Tab | Accepts |
|---|---|
| Gridics / PropZone | `map.gridics.com/us/<state>/<city>` and `propzone.gridics.com/city/us/<state>/<county>/<city>` |
| CGIS | `cgis.com/cpal/Default.aspx?CLIENT=<name>` (CommunityPAL) and `cgis.com/publicmaps/?c=<name>` |
| AxisGIS | `www.axisgis.com/<Town>/` or the town's `.../rest/services/<Town>/.../MapServer` link |
| CCGISC | `maps.ccgisc.org/public/`, optionally with a view such as `#UrbanaZoningMap` |
| GeoViewer | `https://<city>.geoviewer.io/` for cities set up in `geoviewer_cities.json` (planning layers only) |
| MapGeo | Any `https://<town>.mapgeo.io/...` map link, e.g. `quincyma.mapgeo.io/datasets/properties?...&themes=["zoning"]` |
| ArcGIS Online | `<org>.maps.arcgis.com` app or map links (Web AppBuilder, Map Viewer, Instant Apps, Experience Builder, Dashboards, item pages), ArcGIS Enterprise portal links, and `.../FeatureServer` or `.../MapServer` links |

## Files
| File | Purpose |
|---|---|
| `scraper.py` | Web app: pages, login and accounts, Gridics source, API |
| `cgis.py` | CGIS logic (CommunityPAL / MapGuide and publicmaps) |
| `axisgis.py` | AxisGIS logic (token from the viewer page, ArcGIS MapServer queries in batches) |
| `ccgisc.py` | Champaign County GIS Consortium logic (services from MapInit.js, paged ArcGIS queries) |
| `geoviewer.py` | GeoViewer logic (public Mapbox token from the city page, planning layers rebuilt from vector tiles) |
| `mapgeo.py` | MapGeo logic (site config, CARTO named maps, layers rebuilt from vector tiles) |
| `arcgisonline.py` | ArcGIS Online / Enterprise logic (app -> web map -> layers, paged REST queries) |
| `geoviewer_cities.json` | GeoViewer cities that are set up (El Monte is built in) |
| `app.py` | Entry point Vercel uses; it just loads `scraper.py` |
| `requirements.txt` | Python packages |

Keep this repository **private**.

## How downloads work
The server fetches a layer and sends it to the browser in parts under 3.5 MB
(Vercel's limit is 4.5 MB per response). The browser joins the parts and builds
GeoJSON, CSV, Shapefile and the ZIP, so large layers work online too.
If one single shape is bigger than the limit, the page says so; use the local version for that layer.

## Accounts and roles
- **admin**: uses the scraper and opens the **Admin** page to create teammate accounts.
- **viewer**: uses the scraper only.

Environment variables (Vercel > Project > Settings > Environment Variables):

| Variable | Purpose |
|---|---|
| `ADMIN_USER` | Your admin username (default `admin`) |
| `ADMIN_PASSWORD` | Your admin password (required) |
| `USERS` | Teammate accounts, created on the Admin page |
| `SESSION_HOURS` | How long a login lasts, default 12 (optional) |

After changing any variable, redeploy (Deployments > latest > ⋯ > Redeploy).

## Run on your own computer
```
pip install -r requirements.txt
python scraper.py
```
Opens at http://localhost:8765 without a login.

## GeoViewer: adding a city (one time per city)
GeoViewer keeps each city's list of map tilesets behind its own sign-in, so a city is set up once:
1. Open the city's map, e.g. `https://pasadena.geoviewer.io/`, and press **F12** > **Network**.
2. Type `api.mapbox.com/v4` in the filter box and reload the page (F5).
3. Copy any of those requests (one ending in `.json`, or a tile ending in `.vector.pbf`) and paste it into the GeoViewer tab. The layers load right away,
   and the page shows the line to save, e.g. `{"tilesets": ["arethasamuel.0vhkxg1a"]}`.
4. Add the city to `geoviewer_cities.json` (the key is the first part of the link):
   ```json
   "pasadena": {"name": "Pasadena, CA", "tilesets": ["arethasamuel.0vhkxg1a"]}
   ```
5. Push to GitHub. From then on anyone can paste `https://pasadena.geoviewer.io/`.

Only planning layers (zoning, overlays, specific plans, general plan, land use, housing overlays) are
listed or downloaded. Utility layers in the same tilesets are never offered. Tiles are only fetched
inside the city's own area, and shapes are rebuilt from display tiles (about 0.1 m precision at zoom 16).

## MapGeo
Paste any MapGeo map link (`https://<town>.mapgeo.io/...`). Nothing needs to be set up per town.
- Every vector layer on the map is listed, one entry per data table, grouped by the map's theme groups.
  Layers turned on in the link (`themes=[...]`) are preselected, and "Zoning layers" selects zoning.
- Themes that are only images (aerial photos, some older flood maps) have no data behind them and are not listed.
- MapGeo's data API is closed, so shapes are rebuilt from the map's vector tiles over the town's whole
  map area at zoom 15 (about 0.3 m precision). Every attribute is kept. Tables of the same theme share
  one download, so picking several of them is fast.
- Only `*.mapgeo.io` hosts are queried, and only layers listed in that town's own map configuration.

## ArcGIS Online
Paste the link of an ArcGIS map or app, for example
`https://fairviewcity.maps.arcgis.com/apps/webappviewer/index.html?id=b5d161e531e14788822bf5e8144f1884`.
Map Viewer (`?webmap=`), Instant Apps (`?appid=`), Experience Builder, Dashboards, item pages
(`home/item.html?id=`), ArcGIS Enterprise portals and direct `FeatureServer` / `MapServer` links work too.
- The app's web map is read and every layer in it is listed with its feature count, in the map's own groups.
  Filters set on a layer in the web map are kept.
- Data comes from the layers' own ArcGIS services: original shapes and every attribute, not rebuilt from tiles.
- Very large regional or national layers (over 100,000 features, e.g. statewide address points) are
  marked "map area only" and only the features in the area the map opens on are downloaded.
- Layers that need a sign-in, and picture-only layers (imagery, tiles), are named in the status message but not offered.
- Story maps and scenes are not supported directly; open the map inside them and paste that link.
