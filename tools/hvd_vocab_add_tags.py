"""Add the 25 third-level HVD categories (6.1.x, Inland waterways) to the portal's
"High-value dataset categories" vocabulary -- RUN BY THE PORTAL'S OWN ADMIN, not by Claude.

Why this exists: the EU's HVD category scheme has THREE levels. Under 6.1 "Inland waterways datasets" there are 25 more
concepts (c_03ba8d92 ... c_fef208ab) that the portal vocabulary does not have yet. A tag is created through the vocabulary-admin
web form (ckanext-vocabulary-admin, POST /ckan-admin/vocabulary-management/tag/new): it creates the CKAN tag AND the metadata
(value_uri, labels, order). There is no API action for that, so this script does what the form does (GET the form for the CSRF
token, POST each tag).

SAFE BY DEFAULT: without --apply it only READS (the public vocabulary) and prints what it would add.

    # preview (no key needed, one read of the public vocabulary)
    python tools/hvd_vocab_add_tags.py

    # create the tags (needs a sysadmin API token; keep it OUT of chat and shell history)
    set CKAN_TOKEN=...            (PowerShell:  $env:CKAN_TOKEN = Read-Host)
    python tools/hvd_vocab_add_tags.py --apply

If the token is refused by the web form (CKAN versions differ), use the browser session instead:
    set CKAN_COOKIE=ckan=<value of your logged-in 'ckan' cookie>
Re-running is safe: tags whose value_uri or name already exist are skipped.
"""
import argparse
import csv
import html
import os
import re
import sys
import time

import requests

BASE = "https://data.gov.gr"
VOCAB = "High-value dataset categories"
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CSV = os.path.join(HERE, "hvd_third_level_inland_waterways.csv")
UA = {"User-Agent": "DataGovGR-Dashboard/1.0"}
PACE_SECONDS = 2.0


def read_rows(path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def read_vocabulary(session=None):
    """(vocabulary_id, [tag dicts]) from the public vocabularyadmin_vocabulary_show."""
    s = session or requests
    r = s.get(f"{BASE}/api/3/action/vocabularyadmin_vocabulary_show", params={"id": VOCAB}, headers=UA, timeout=60)
    r.raise_for_status()
    res = r.json()["result"]
    tags = res.get("tags", [])
    vid = next((t.get("vocabulary_id") for t in tags if t.get("vocabulary_id")), None)
    return vid, tags


def plan(rows, tags):
    """Split the CSV rows into (to_add, skipped[(row, reason)]) against the tags already in the vocabulary."""
    have_uri = {(t.get("value_uri") or "").strip() for t in tags}
    have_name = {(t.get("name") or "").strip().upper() for t in tags}
    to_add, skipped, seen_uri, seen_name = [], [], set(), set()
    for r in rows:
        uri, name = r["value_uri"].strip(), r["tag_name"].strip().upper()
        if uri in have_uri:
            skipped.append((r, "its IRI is already in the vocabulary"))
        elif name in have_name:
            skipped.append((r, "a tag with this name already exists"))
        elif uri in seen_uri or name in seen_name:
            skipped.append((r, "duplicated inside the CSV"))
        else:
            to_add.append(r)
            seen_uri.add(uri)
            seen_name.add(name)
    return to_add, skipped


def csrf_token(page_html):
    m = re.search(r'name=["\']_csrf_token["\'][^>]*value=["\']([^"\']+)', page_html) or \
        re.search(r'value=["\']([^"\']+)["\'][^>]*name=["\']_csrf_token["\']', page_html) or \
        re.search(r'<meta[^>]+name=["\']csrf_token["\'][^>]+content=["\']([^"\']+)', page_html)
    return html.unescape(m.group(1)) if m else None


def make_session():
    s = requests.Session()
    s.headers.update(UA)
    token, cookie = os.environ.get("CKAN_TOKEN", "").strip(), os.environ.get("CKAN_COOKIE", "").strip()
    if token:
        s.headers["Authorization"] = token
    if cookie:
        s.headers["Cookie"] = cookie
    return s, bool(token or cookie)


def form_payload(row, vocabulary_id, csrf):
    d = {
        "name": row["tag_name"].strip(),
        "vocabulary_id": vocabulary_id,
        "value_uri": row["value_uri"].strip(),
        "order_index": row.get("suggested_order_index", "").strip(),
        "label_el": row["label_el_suggested"].strip(),
        "label_en": row["label_en"].strip(),
        "description_el": "",
        "description_en": "",
        "is_active": "true",
    }
    if csrf:
        d["_csrf_token"] = csrf
    return d


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--csv", default=DEFAULT_CSV)
    ap.add_argument("--apply", action="store_true", help="really create the tags (default: preview only)")
    a = ap.parse_args()

    rows = read_rows(a.csv)
    vocab_id, tags = read_vocabulary()
    to_add, skipped = plan(rows, tags)
    print(f"Vocabulary '{VOCAB}': {len(tags)} tags now, id {vocab_id}")
    print(f"CSV: {len(rows)} rows -> {len(to_add)} to add, {len(skipped)} skipped\n")
    for r, why in skipped:
        print(f"  skip  {r['tag_name'][:50]:50} ({why})")
    for r in to_add:
        print(f"  ADD   {r['suggested_number']:7} order {r['suggested_order_index']:>3}  {r['tag_name'][:52]:52} {r['value_uri'].rsplit('/', 1)[-1]}")
    if not to_add:
        print("Nothing to do.")
        return 0
    if not a.apply:
        print(f"\nPreview only. After the run the vocabulary would have {len(tags) + len(to_add)} tags. Use --apply to create them.")
        return 0

    s, authed = make_session()
    if not authed:
        sys.exit("--apply needs CKAN_TOKEN (a sysadmin API token) or CKAN_COOKIE in the environment.")
    form_url = f"{BASE}/ckan-admin/vocabulary-management/tag/new"
    r = s.get(form_url, timeout=60)
    if r.status_code != 200 or "vocabulary_id" not in r.text:
        sys.exit(f"The tag form was not available (HTTP {r.status_code}); the token/cookie is probably not a sysadmin session.")
    csrf = csrf_token(r.text)
    print(f"\nForm reachable. CSRF token {'found' if csrf else 'NOT found (continuing without)'}.")
    created = failed = 0
    for row in to_add:
        resp = s.post(form_url, data=form_payload(row, vocab_id, csrf), timeout=60, allow_redirects=False)
        ok = resp.status_code in (301, 302, 303)
        print(f"  {'created' if ok else 'FAILED '} {row['suggested_number']} {row['tag_name'][:50]} (HTTP {resp.status_code})")
        created += ok
        failed += (not ok)
        if not ok:
            print("     first failure -- stopping so nothing is half-understood.")
            break
        time.sleep(PACE_SECONDS)
    _, after = read_vocabulary()
    print(f"\nCreated {created}, failed {failed}. The vocabulary now has {len(after)} tags (expected {len(tags) + len(to_add)}).")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
