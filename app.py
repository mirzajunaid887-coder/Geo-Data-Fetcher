# Vercel entrypoint: Vercel looks for a top-level `app` in app.py.
# All the code lives in scraper.py, which you can also run locally with: python scraper.py
from scraper import app  # noqa: F401
