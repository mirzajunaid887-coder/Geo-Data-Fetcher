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

## Files
| File | Purpose |
|---|---|
| `scraper.py` | Web app: pages, login and accounts, Gridics source, API |
| `cgis.py` | CGIS logic (CommunityPAL / MapGuide and publicmaps) |
| `axisgis.py` | AxisGIS logic (token from the viewer page, ArcGIS MapServer queries in batches) |
| `ccgisc.py` | Champaign County GIS Consortium logic (services from MapInit.js, paged ArcGIS queries) |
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
