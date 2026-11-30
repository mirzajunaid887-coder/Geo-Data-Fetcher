# Gridics Zoning Downloader (private)

Paste a Gridics or PropZone map URL, choose layers, and download GeoJSON, CSV and Shapefile in one ZIP.

## Files
| File | Purpose |
|---|---|
| `scraper.py` | The whole app (Gridics logic, web page, login) |
| `app.py` | Entry point Vercel uses; it just loads `scraper.py` |
| `requirements.txt` | Python packages (`requests`, `pyshp`) |

Keep this repository **private**.

## Run on your own computer
```
pip install -r requirements.txt
python scraper.py
```
Opens at http://localhost:8765. Press Ctrl+C to stop.
Optional password locally: `set APP_PASSWORD=yourpassword` before running.

## Live version (Vercel)
Environment variables in Vercel > Project > Settings > Environment Variables:

| Variable | Purpose |
|---|---|
| `APP_PASSWORD` | Team password for the login page (required) |
| `SESSION_HOURS` | How long a login lasts, default 12 (optional) |

Changing `APP_PASSWORD` and redeploying logs everyone out.
