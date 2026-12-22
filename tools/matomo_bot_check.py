"""Read-only Matomo bot check, run on the VM from the repo root:

    venv/bin/python tools/matomo_bot_check.py

Reads MATOMO_TOKEN from .env like the app does (never prints it). Answers: does Matomo already drop bots, how
many visits of the last 30 days look like bots/scripts, and can a "real visitors only" segment be used (does it
work, how long does it take). Only GET-style report reads; changes nothing."""
import os
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import requests
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
sys.path.insert(0, str(ROOT))
import config  # noqa: E402

H = {"User-Agent": "DataGovGR-Dashboard/1.0"}
END = date.today()
START = END - timedelta(days=29)
RANGE = {"period": "range", "date": f"{START},{END}"}
BOT_WORDS = ["bot", "crawl", "spider", "curl", "python", "go-http", "scrapy", "wget", "java/", "okhttp", "headless"]
BOT_SEGMENT = ",".join(f"userAgent=@{w}" for w in BOT_WORDS)      # comma = OR


def q(method, **p):
    t = time.time()
    try:
        r = requests.post(config.MATOMO_URL, data={"module": "API", "method": method, "idSite": config.MATOMO_SITE_ID,
                          "format": "JSON", "token_auth": config.MATOMO_TOKEN, **p}, timeout=300, headers=H)
        data = r.json()
    except Exception as e:  # noqa: BLE001
        return None, f"{type(e).__name__}: {str(e)[:150]}", time.time() - t
    if isinstance(data, dict) and data.get("result") == "error":
        return None, str(data.get("message"))[:250], time.time() - t
    return data, None, time.time() - t


def show(title, method, **p):
    d, err, secs = q(method, **p)
    print(f"\n== {title}  ({secs:.1f}s)")
    if err:
        print("   ERROR:", err)
    return d


def main():
    if not config.MATOMO_TOKEN:
        sys.exit("MATOMO_TOKEN is not set")
    print("Matomo:", config.MATOMO_URL, "site", config.MATOMO_SITE_ID, "| range", START, "to", END)

    d = show("Matomo version", "API.getMatomoVersion")
    if d:
        print("  ", d)

    d = show("Site settings (needs admin; an error here just means the token is view-only)",
             "SitesManager.getSiteFromId")
    if isinstance(d, dict):
        for k in ("excluded_user_agents", "excluded_ips", "excluded_parameters", "exclude_unknown_urls", "type"):
            print(f"   {k}: {d.get(k)!r}")

    tot = show("All visits, last 30 days", "VisitsSummary.get", **RANGE)
    if isinstance(tot, dict):
        print("  ", {k: tot.get(k) for k in ("nb_visits", "nb_actions", "nb_uniq_visitors")})

    bots = show("Visits whose user agent looks like a bot/script (segment)", "VisitsSummary.get",
                segment=BOT_SEGMENT, **RANGE)
    if isinstance(bots, dict):
        print("  ", {k: bots.get(k) for k in ("nb_visits", "nb_actions")})
        if isinstance(tot, dict) and tot.get("nb_visits"):
            print(f"   share of visits: {100 * (bots.get('nb_visits') or 0) / tot['nb_visits']:.1f}%")

    d = show("Device types (bots are normally not listed here)", "DevicesDetection.getType", **RANGE)
    if isinstance(d, list):
        for r in d:
            print("  ", r.get("label"), r.get("nb_visits"))

    d = show("Top browsers (look for Python/curl/unknown clients)", "DevicesDetection.getBrowsers",
             filter_limit=12, **RANGE)
    if isinstance(d, list):
        for r in d:
            print("  ", r.get("label"), r.get("nb_visits"))

    print("\nNote: a segment over a long range is only fast when Matomo has pre-archived it; the timings above show it.")


if __name__ == "__main__":
    main()
