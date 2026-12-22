"""Read-only test of "real visitors only" segments on Matomo, run on the VM from the repo root:

    venv/bin/python tools/matomo_segment_test.py

Reads MATOMO_TOKEN from .env like the app (never prints it). For YESTERDAY (one day, light) and then the last 7
days it prints, per segment, the visit count, the share of all visits and how long Matomo took (a slow segment
means Matomo is archiving it on the fly -- it is then not usable in the Traffic tab). Changes nothing; segments are
sent in the request, none is created in Matomo."""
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
TODAY = date.today()
YEST = TODAY - timedelta(days=1)

# ";" = AND, "," = OR
SEGMENTS = [
    ("all visits", ""),
    ("Headless Chrome", "browserName==Headless Chrome"),
    ("Python urllib", "browserName==Python urllib"),
    ("one action", "actions==1"),
    ("zero seconds", "visitDuration==0"),
    ("one action AND zero seconds", "actions==1;visitDuration==0"),
    ("desktop, one action AND zero seconds", "deviceType==desktop;actions==1;visitDuration==0"),
    ("NOT headless / python", "browserName!=Headless Chrome;browserName!=Python urllib"),
    ("NOT headless / python / (one action AND zero seconds)",
     "browserName!=Headless Chrome;browserName!=Python urllib;actions>1,visitDuration>0"),
]


def visits(date_str, period, segment):
    t = time.time()
    try:
        r = requests.post(config.MATOMO_URL, data={
            "module": "API", "method": "VisitsSummary.get", "idSite": config.MATOMO_SITE_ID, "format": "JSON",
            "token_auth": config.MATOMO_TOKEN, "period": period, "date": date_str, "segment": segment},
            timeout=300, headers=H)
        d = r.json()
    except Exception as e:  # noqa: BLE001
        return None, f"{type(e).__name__}: {str(e)[:120]}", time.time() - t
    if isinstance(d, dict) and d.get("result") == "error":
        return None, str(d.get("message"))[:160], time.time() - t
    return (d or {}).get("nb_visits"), None, time.time() - t


def run(label, date_str, period):
    print(f"\n#### {label}")
    base = None
    for name, seg in SEGMENTS:
        n, err, secs = visits(date_str, period, seg)
        if err:
            print(f"  {name:55s} ERROR {err}  ({secs:.1f}s)")
            continue
        if base is None:
            base = n
        share = f"{100 * (n or 0) / base:5.1f}%" if base else "  n/a"
        print(f"  {name:55s} {n:>9}  {share}  ({secs:.1f}s)")


def main():
    if not config.MATOMO_TOKEN:
        sys.exit("MATOMO_TOKEN is not set")
    run(f"Yesterday ({YEST})", str(YEST), "day")
    run(f"Last 7 days ({TODAY - timedelta(days=7)} to {YEST})", f"{TODAY - timedelta(days=7)},{YEST}", "range")


if __name__ == "__main__":
    main()
