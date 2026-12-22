"""Read-only: what does a spike day look like compared with a quiet day? Run on the VM from the repo root:

    venv/bin/python tools/matomo_spike_profile.py [SPIKE_DAY] [QUIET_DAY]      (defaults 2026-12-12 and 2026-12-16)

Reads MATOMO_TOKEN from .env (never printed). For each dimension it prints the top values on both days with their
share of that day's visits; a value that is a few percent on the quiet day and most of the spike is the
signature of the flood and a candidate for the "real visitors only" segment. Only reports are read."""
import sys
from pathlib import Path

import requests
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
sys.path.insert(0, str(ROOT))
import config  # noqa: E402

SPIKE = sys.argv[1] if len(sys.argv) > 1 else "2026-12-12"
QUIET = sys.argv[2] if len(sys.argv) > 2 else "2026-12-16"
DIMS = [
    ("country", "UserCountry.getCountry"),
    ("referrer type", "Referrers.getReferrerType"),
    ("screen resolution", "Resolution.getResolution"),
    ("operating system", "DevicesDetection.getOsVersions"),
    ("browser version", "DevicesDetection.getBrowserVersions"),
    ("new vs returning", "VisitFrequency.get"),
    ("visit length", "VisitorInterest.getNumberOfVisitsPerVisitDuration"),
    ("pages per visit", "VisitorInterest.getNumberOfVisitsPerPage"),
    ("hour of day (server)", "VisitTime.getVisitInformationPerServerTime"),
]


def report(method, day):
    r = requests.post(config.MATOMO_URL, data={
        "module": "API", "method": method, "idSite": config.MATOMO_SITE_ID, "format": "JSON",
        "token_auth": config.MATOMO_TOKEN, "period": "day", "date": day, "filter_limit": 12},
        timeout=300, headers={"User-Agent": "DataGovGR-Dashboard/1.0"})
    d = r.json()
    if isinstance(d, dict) and d.get("result") == "error":
        return None, d.get("message")
    return d, None


def shares(d):
    if isinstance(d, dict):    # VisitFrequency.get: one row of numbers
        return {"new": d.get("nb_visits_new"), "returning": d.get("nb_visits_returning")}, None
    rows = {(x.get("label") or "?"): x.get("nb_visits", 0) or 0 for x in d if isinstance(x, dict)}
    return rows, None


def main():
    if not config.MATOMO_TOKEN:
        sys.exit("MATOMO_TOKEN is not set")
    for title, method in DIMS:
        print(f"\n== {title}")
        data = {}
        for day in (SPIKE, QUIET):
            d, err = report(method, day)
            if err:
                print(f"   {day}: ERROR {err[:120]}")
                break
            data[day], _ = shares(d)
        else:
            tot = {day: sum(v or 0 for v in data[day].values()) or 1 for day in data}
            labels = sorted(set(data[SPIKE]) | set(data[QUIET]), key=lambda k: -(data[SPIKE].get(k) or 0))[:10]
            print(f"   {'value':32s} {SPIKE:>16s} {QUIET:>16s}")
            for k in labels:
                a, b = data[SPIKE].get(k) or 0, data[QUIET].get(k) or 0
                print(f"   {str(k)[:32]:32s} {a:>9} {100 * a / tot[SPIKE]:5.1f}% {b:>9} {100 * b / tot[QUIET]:5.1f}%")


if __name__ == "__main__":
    main()
