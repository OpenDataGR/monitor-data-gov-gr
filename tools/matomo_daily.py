"""Read-only: visits per day for the last 60 days, all vs. the "real visitors" segment, run on the VM:

    venv/bin/python tools/matomo_daily.py

Reads MATOMO_TOKEN from .env (never printed). Shows where a spike of visits sits and how much of it is headless
browsers / Python scripts (the rest of a spike is ordinary-looking traffic, e.g. scrapers posing as Chrome)."""
import sys
from datetime import date, timedelta
from pathlib import Path

import requests
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
sys.path.insert(0, str(ROOT))
import config  # noqa: E402

SEG = "browserName!=Headless Chrome;browserName!=Python urllib"


def daily(segment=""):
    end = date.today() - timedelta(days=1)
    r = requests.post(config.MATOMO_URL, data={
        "module": "API", "method": "VisitsSummary.get", "idSite": config.MATOMO_SITE_ID, "format": "JSON",
        "token_auth": config.MATOMO_TOKEN, "period": "day", "date": f"{end - timedelta(days=59)},{end}",
        "segment": segment}, timeout=300, headers={"User-Agent": "DataGovGR-Dashboard/1.0"})
    d = r.json()
    if isinstance(d, dict) and d.get("result") == "error":
        sys.exit(d.get("message"))
    return {k: (v.get("nb_visits", 0) if isinstance(v, dict) else 0) for k, v in d.items()}


def main():
    if not config.MATOMO_TOKEN:
        sys.exit("MATOMO_TOKEN is not set")
    a, h = daily(), daily(SEG)
    print(f"{'day':12s} {'all':>9s} {'real':>8s} {'other':>9s}  (other = headless + python)")
    for day in sorted(a):
        print(f"{day:12s} {a[day]:>9} {h.get(day, 0):>8} {a[day] - h.get(day, 0):>9}")
    print(f"{'TOTAL':12s} {sum(a.values()):>9} {sum(h.values()):>8}")


if __name__ == "__main__":
    main()
