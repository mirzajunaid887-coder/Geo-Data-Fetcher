# Gridics/Propzone Data Scraper (private)

Paste a Gridics or PropZone map URL, choose layers, and download GeoJSON, CSV and Shapefile in one ZIP.

## Files
| File | Purpose |
|---|---|
| `scraper.py` | The whole app (Gridics logic, web pages, accounts) |
| `app.py` | Entry point Vercel uses; it just loads `scraper.py` |
| `requirements.txt` | Python packages (`requests`, `pyshp`) |

Keep this repository **private**.

## Accounts and roles
- **admin**: uses the scraper and opens the **Admin** page to create teammate accounts.
- **viewer**: uses the scraper only.

Environment variables (Vercel > Project > Settings > Environment Variables):

| Variable | Purpose |
|---|---|
| `ADMIN_USER` | Your admin username (default `admin`) |
| `ADMIN_PASSWORD` | Your admin password (required) |
| `USERS` | Teammate accounts, created on the Admin page (paste the value it gives you) |
| `SESSION_HOURS` | How long a login lasts, default 12 (optional) |

After changing any variable, redeploy (Deployments > latest > ⋯ > Redeploy).

- **Add or reset a teammate:** Admin page > fill in username, password, role > copy the new `USERS` value > paste into Vercel > redeploy.
- **Remove a teammate:** delete their `username:role:...` entry from `USERS` > redeploy. They are logged out.
- Passwords in `USERS` are stored as hashes and can't be read back.

## Run on your own computer
```
pip install -r requirements.txt
python scraper.py
```
Opens at http://localhost:8765 without a login. To test accounts locally:
`set ADMIN_USER=yourname` and `set ADMIN_PASSWORD=yourpassword` before running.
