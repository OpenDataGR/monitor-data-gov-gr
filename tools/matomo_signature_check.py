"""Read-only: how many visits does each candidate "real visitors" filter leave on a few chosen days? Run on the VM:

    venv/bin/python tools/matomo_signature_check.py

Reads MATOMO_TOKEN from .env (never printed). Days: a flood day, a quiet day, and two ordinary days from before
the flood. ";" = AND, "," = OR (OR binds tighter). The flood's signature (2026-12-12): GNU/Linux + Chrome +
1920x1080, 96% 'search engine' referrers, 100% new visitors. Only reports are read."""
import sys
from pathlib import Path

import requests
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
sys.path.insert(0, str(ROOT))
import config  # noqa: E402

DAYS = ["2026-12-12", "2026-12-16", "2026-12-20", "2026-11-05", "2026-10-28"]
BASE = "browserName!=Headless Chrome;browserName!=Python urllib"
NOT_FLOOD = "operatingSystemCode!=LIN,resolution!=1920x1080,browserName!=Chrome"     # NOT (Linux AND 1920x1080 AND Chrome)
SEGMENTS = [
    ("all visits", ""),
    ("current switch (no headless / python)", BASE),
    ("  + not Linux+Chrome+1920x1080", BASE + ";" + NOT_FLOOD),
    ("  + not Linux+Chrome+1920x1080, + Windows/Mac/Android/iOS only", BASE + ";" + NOT_FLOOD + ";operatingSystemCode!=UNK"),
    ("only Linux+Chrome+1920x1080 (the signature)", "operatingSystemCode==LIN;resolution==1920x1080;browserName==Chrome"),
    ("only 'unknown' operating system", "operatingSystemCode==UNK"),
]


def visits(day, segment):
    r = requests.post(config.MATOMO_URL, data={
        "module": "API", "method": "VisitsSummary.get", "idSite": config.MATOMO_SITE_ID, "format": "JSON",
        "token_auth": config.MATOMO_TOKEN, "period": "day", "date": day, "segment": segment},
        timeout=300, headers={"User-Agent": "DataGovGR-Dashboard/1.0"})
    d = r.json()
    if isinstance(d, dict) and d.get("result") == "error":
        return "ERR " + str(d.get("message"))[:40]
    return (d or {}).get("nb_visits", 0)


def main():
    if not config.MATOMO_TOKEN:
        sys.exit("MATOMO_TOKEN is not set")
    print(f"{'segment':62s}" + "".join(f"{d:>12s}" for d in DAYS))
    for name, seg in SEGMENTS:
        print(f"{name:62s}" + "".join(f"{str(visits(d, seg)):>12s}" for d in DAYS))


if __name__ == "__main__":
    main()
