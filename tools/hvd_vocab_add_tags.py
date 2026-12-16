"""Create / copy the portal's "High-value dataset categories" vocabulary tags -- RUN BY THE PORTAL'S OWN ADMIN, never by Claude.

Why this exists: the EU's HVD category scheme has THREE levels (6 top, 65 second level, 25 third level under 6.1 Inland waterways =
96 concepts). The production vocabulary has the first 71; the 25 third-level ones (c_03ba8d92 ... c_fef208ab) are in
tools/hvd_third_level_inland_waterways.csv. A tag is created/edited through the vocabulary-admin web form of ckanext-vocabulary-admin
(POST /ckan-admin/vocabulary-management/tag/new and /tag/edit/<id>): it saves the CKAN tag AND its metadata (value_uri, labels, order).
There is no API action for that, so this script does what the form does (GET the form for the CSRF token, POST each tag).

TAG ORDER: the third level sits between 6.1 and 6.2 -- 6 MOBILITY 69, 6.1 = 70, 6.1.1-6.1.25 = 71-95, 6.2 = 96. The script sets the order of
6.1 and 6.2 itself (no manual step); on staging it copies production but with that order.

SAFE BY DEFAULT: without --apply it only READS the public vocabularies and prints what it would do. It never deletes a tag.

PRODUCTION -- add the 25 third-level tags
    python tools/hvd_vocab_add_tags.py                    # preview
    $env:CKAN_TOKEN = Read-Host                           # a sysadmin token OF THAT PORTAL; keep it out of chat/history
    python tools/hvd_vocab_add_tags.py --apply

STAGING (https://staging.data.gov.gr) -- an exact copy of production's vocabulary
    python tools/hvd_vocab_add_tags.py --staging --copy-production            # preview: what is created / updated / extra
    python tools/hvd_vocab_add_tags.py --staging --copy-production --apply    # token of STAGING in CKAN_TOKEN
  The source is production's LIVE vocabulary (read at run time) plus the 25 CSV rows. Tags missing on staging are created; tags that exist
  but differ (labels, descriptions, sort order, active flag) are updated through the edit form; tags only staging has are listed, not touched.
  Production is refused as a --copy-production target.

If the token is refused by the web form (CKAN versions differ), use the browser session instead:
    set CKAN_COOKIE=ckan=<value of your logged-in 'ckan' cookie>
Re-running is safe: whatever already matches is skipped.
"""
import argparse
import csv
import html
import os
import re
import sys
import time

import requests

PRODUCTION = "https://data.gov.gr"
STAGING = "https://staging.data.gov.gr"
BASE = PRODUCTION          # the target; --staging / --base change it (see main)
VOCAB = "High-value dataset categories"
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CSV = os.path.join(HERE, "hvd_third_level_inland_waterways.csv")
UA = {"User-Agent": "DataGovGR-Dashboard/1.0"}
PACE_SECONDS = 2.0
# The tag ORDER: the third level sits between 6.1 and 6.2 (6 MOBILITY is 69). The CSV holds 6.1.1-6.1.25 = 71-95, so the two
# existing tags around them are fixed here (6.1 and 6.2 have no order_index on production today).
ORDER_FIXES = {"http://data.europa.eu/bna/c_b151a0ba": 70,    # 6.1  Inland waterways datasets
               "http://data.europa.eu/bna/c_4b74ea13": 96}    # 6.2  Transport networks
COMPARED = ("name", "label_el", "label_en", "description_el", "description_en", "order_index", "is_active")


def read_rows(path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def read_vocabulary(session=None, base=None):
    """(vocabulary_id, [tag dicts]) from the public vocabularyadmin_vocabulary_show of `base` (default: the target)."""
    s = session or requests
    r = s.get(f"{base or BASE}/api/3/action/vocabularyadmin_vocabulary_show", params={"id": VOCAB}, headers=UA, timeout=60)
    r.raise_for_status()
    tags = r.json()["result"].get("tags", [])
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


def row_to_tag(row):
    """A CSV row as the same dict shape a vocabulary tag has."""
    order = (row.get("suggested_order_index") or "").strip()
    return {"name": row["tag_name"].strip(), "value_uri": row["value_uri"].strip(), "label_el": row["label_el_suggested"].strip(),
            "label_en": row["label_en"].strip(), "description_el": None, "description_en": None,
            "order_index": int(order) if order else None, "is_active": True}


def _norm(field, value):
    if field == "is_active":
        return bool(True if value is None else value)
    if field == "order_index":
        return None if value in (None, "") else int(value)
    return (value or "").strip() or None


def with_order_fixes(tags):
    """Copies of `tags` where the ORDER_FIXES tags carry the intended order_index."""
    return [dict(t, order_index=ORDER_FIXES[(t.get("value_uri") or "").strip()]) if (t.get("value_uri") or "").strip() in ORDER_FIXES else t
            for t in tags]


def order_updates(tags):
    """[(tag, new_order)] for the existing tags whose order_index is not the intended one yet."""
    return [(t, ORDER_FIXES[(t.get("value_uri") or "").strip()]) for t in tags
            if (t.get("value_uri") or "").strip() in ORDER_FIXES and _norm("order_index", t.get("order_index")) != ORDER_FIXES[(t.get("value_uri") or "").strip()]]


def source_tags(prod_tags, rows):
    """What the copy must look like: production's live tags (with the intended order for 6.1 / 6.2) + the CSV's third-level ones
    (when production does not have them yet)."""
    have = {(t.get("value_uri") or "").strip() for t in prod_tags}
    return with_order_fixes(prod_tags) + [row_to_tag(r) for r in rows if r["value_uri"].strip() not in have]


def plan_sync(source, target_tags):
    """(to_create, to_update[(src, target_tag, {field: (old, new)})], extra_in_target) -- matched by value_uri, never by name."""
    by_uri = {(t.get("value_uri") or "").strip(): t for t in target_tags}
    src_uris = {(s.get("value_uri") or "").strip() for s in source}
    to_create, to_update = [], []
    for s in source:
        t = by_uri.get((s.get("value_uri") or "").strip())
        if t is None:
            to_create.append(s)
            continue
        changed = {f: (_norm(f, t.get(f)), _norm(f, s.get(f))) for f in COMPARED if _norm(f, t.get(f)) != _norm(f, s.get(f))}
        if changed:
            to_update.append((s, t, changed))
    extra = [t for u, t in by_uri.items() if u not in src_uris]
    return to_create, to_update, extra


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


def tag_payload(tag, vocabulary_id, csrf):
    """The fields the vocabulary-admin create/edit form reads, from a tag dict."""
    d = {
        "name": (tag.get("name") or "").strip(),
        "vocabulary_id": vocabulary_id,
        "value_uri": (tag.get("value_uri") or "").strip(),
        "order_index": "" if tag.get("order_index") in (None, "") else str(tag["order_index"]),
        "label_el": (tag.get("label_el") or "").strip(),
        "label_en": (tag.get("label_en") or "").strip(),
        "description_el": (tag.get("description_el") or "").strip(),
        "description_en": (tag.get("description_en") or "").strip(),
        "is_active": "true" if _norm("is_active", tag.get("is_active")) else "false",
    }
    if csrf:
        d["_csrf_token"] = csrf
    return d


def form_payload(row, vocabulary_id, csrf):
    """Same, from a CSV row (kept for the add-only mode and its tests)."""
    return tag_payload(row_to_tag(row), vocabulary_id, csrf)


def diagnose(resp):
    """One readable line about a refused response: who answered (CKAN or something in front of it) and what it said."""
    title = re.search(r"<title[^>]*>(.*?)</title>", resp.text or "", re.I | re.S)
    title = html.unescape(re.sub(r"\s+", " ", title.group(1))).strip() if title else ""
    hdr = {k.lower(): v for k, v in resp.headers.items()}
    server = hdr.get("server", "?")
    azure = [k for k in hdr if k.startswith("x-azure") or k.startswith("x-ms-")]
    body = (resp.text or "")[:4000].lower()
    if "ckan" in body and ("not authorized" in body or "not authorised" in body or "need to be system administrator" in body or "403" in title):
        who = "CKAN itself refused it -> the token/cookie is not a SYSADMIN of this portal (wrong portal's token, expired, or not a sysadmin)."
    elif azure or "application-gateway" in server.lower() or "waf" in body or "blocked" in body:
        who = "it looks like the firewall / Application Gateway in front of the portal, not CKAN -> a WAF rule blocks script requests to /ckan-admin."
    else:
        who = "could not tell CKAN from a proxy; compare with the same page in your browser."
    return f"HTTP {resp.status_code}, Server: {server}, title: {title[:80]!r}. {who}"


def _open_form(s, url, expect):
    r = s.get(url, timeout=60)
    if r.status_code != 200 or expect not in r.text:
        sys.exit(f"The form {url} was not available.\n  {diagnose(r)}")
    return csrf_token(r.text)


def _post(s, url, data, label):
    resp = s.post(url, data=data, timeout=60, allow_redirects=False)
    ok = resp.status_code in (301, 302, 303)
    print(f"  {'done  ' if ok else 'FAILED'} {label} (HTTP {resp.status_code})")
    return ok


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--csv", default=DEFAULT_CSV)
    ap.add_argument("--apply", action="store_true", help="really write (default: preview only)")
    ap.add_argument("--staging", action="store_true", help=f"target {STAGING} instead of production")
    ap.add_argument("--base", help="target another portal, e.g. https://example.org (overrides --staging)")
    ap.add_argument("--check-access", action="store_true",
                    help="only test that the token/cookie can open the tag form of the target (read-only, writes nothing) and say why not")
    ap.add_argument("--copy-production", action="store_true",
                    help="make the target's vocabulary an exact copy of production's (+ the 25 CSV tags): create, update, report extras")
    a = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")   # Greek labels in a Windows console
    except Exception:
        pass
    global BASE
    BASE = (a.base or (STAGING if a.staging else PRODUCTION)).rstrip("/")
    if a.copy_production and BASE == PRODUCTION:
        sys.exit("--copy-production copies FROM production; pick another target (--staging or --base).")

    if a.check_access:
        print(f"TARGET: {BASE}")
        s, authed = make_session()
        if not authed:
            sys.exit("Set CKAN_TOKEN (or CKAN_COOKIE) first.")
        r = s.get(f"{BASE}/ckan-admin/vocabulary-management/tag/new", timeout=60)
        ok = r.status_code == 200 and "vocabulary_id" in r.text
        print(("ACCESS OK: the tag form opens" + (", CSRF token found." if csrf_token(r.text) else ", but no CSRF token was found.")) if ok else "ACCESS REFUSED: " + diagnose(r))
        return 0 if ok else 1

    rows = read_rows(a.csv)
    print(f"TARGET: {BASE}" + ("   (STAGING)" if BASE == STAGING else "   (PRODUCTION)" if BASE == PRODUCTION else ""))
    vocab_id, tags = read_vocabulary()
    if not vocab_id:
        sys.exit(f"{BASE} has no vocabulary '{VOCAB}' with tags; create the vocabulary there first (this script only adds/updates tags).")
    print(f"Vocabulary '{VOCAB}' on the target: {len(tags)} tags now, id {vocab_id}")

    if a.copy_production:
        _, prod_tags = read_vocabulary(base=PRODUCTION)
        source = source_tags(prod_tags, rows)
        to_create, to_update, extra = plan_sync(source, tags)
        print(f"Source: production's {len(prod_tags)} tags + {len(source) - len(prod_tags)} from the CSV = {len(source)}")
        print(f"-> create {len(to_create)}, update {len(to_update)}, already identical {len(source) - len(to_create) - len(to_update)}, only on the target {len(extra)} (left alone)\n")
        for s_ in to_create:
            print(f"  CREATE {str(s_.get('order_index')):>4}  {s_['name'][:55]:55} {s_['value_uri'].rsplit('/', 1)[-1]}")
        for s_, t_, ch in to_update:
            print(f"  UPDATE {s_['name'][:40]:40} " + "; ".join(f"{f}: {o!r:.28} -> {n!r:.28}" for f, (o, n) in ch.items()))
        for t_ in extra:
            print(f"  EXTRA  {t_.get('name')} ({(t_.get('value_uri') or '').rsplit('/', 1)[-1]}) -- not touched")
        if not to_create and not to_update:
            print("Nothing to do.")
            return 0
        if not a.apply:
            print(f"\nPreview only. After the run the target would have {len(tags) + len(to_create)} tags. Use --apply to write.")
            return 0
        s, authed = make_session()
        if not authed:
            sys.exit("--apply needs CKAN_TOKEN (a sysadmin API token of the TARGET portal) or CKAN_COOKIE in the environment.")
        new_url = f"{BASE}/ckan-admin/vocabulary-management/tag/new"
        csrf = _open_form(s, new_url, "vocabulary_id")
        print(f"\nForm reachable. CSRF token {'found' if csrf else 'NOT found (continuing without)'}.")
        failed = 0
        for s_ in to_create:
            if not _post(s, new_url, tag_payload(s_, vocab_id, csrf), f"create {s_['name'][:50]}"):
                failed += 1
                print("     first failure -- stopping so nothing is half-understood.")
                break
            time.sleep(PACE_SECONDS)
        if not failed:
            for s_, t_, ch in to_update:
                edit_url = f"{BASE}/ckan-admin/vocabulary-management/tag/edit/{t_['id']}"
                tok = _open_form(s, edit_url, "label_el")
                if not _post(s, edit_url, tag_payload(s_, vocab_id, tok), f"update {s_['name'][:50]}"):
                    failed += 1
                    print("     first failure -- stopping.")
                    break
                time.sleep(PACE_SECONDS)
        _, after = read_vocabulary()
        c2, u2, e2 = plan_sync(source, after)
        print(f"\nThe target now has {len(after)} tags (expected {len(tags) + len(to_create)}); still to create {len(c2)}, still different {len(u2)}.")
        return 0 if not failed and not c2 and not u2 else 1

    to_add, skipped = plan(rows, tags)
    fixes = order_updates(tags)
    print(f"CSV: {len(rows)} rows -> {len(to_add)} to add, {len(skipped)} skipped; tag order to fix on {len(fixes)} existing tag(s)\n")
    for t_, new in fixes:
        print(f"  ORDER {t_['name'][:50]:50} {t_.get('order_index')!r} -> {new}")
    for r, why in skipped:
        print(f"  skip  {r['tag_name'][:50]:50} ({why})")
    for r in to_add:
        print(f"  ADD   {r['suggested_number']:7} order {r['suggested_order_index']:>3}  {r['tag_name'][:52]:52} {r['value_uri'].rsplit('/', 1)[-1]}")
    if not to_add and not fixes:
        print("Nothing to do.")
        return 0
    if not a.apply:
        print(f"\nPreview only. After the run the vocabulary would have {len(tags) + len(to_add)} tags. Use --apply to write.")
        return 0

    s, authed = make_session()
    if not authed:
        sys.exit("--apply needs CKAN_TOKEN (a sysadmin API token) or CKAN_COOKIE in the environment.")
    form_url = f"{BASE}/ckan-admin/vocabulary-management/tag/new"
    csrf = _open_form(s, form_url, "vocabulary_id")
    print(f"\nForm reachable. CSRF token {'found' if csrf else 'NOT found (continuing without)'}.")
    created = failed = 0
    for row in to_add:
        ok = _post(s, form_url, form_payload(row, vocab_id, csrf), f"create {row['suggested_number']} {row['tag_name'][:50]}")
        created += ok
        failed += (not ok)
        if not ok:
            print("     first failure -- stopping so nothing is half-understood.")
            break
        time.sleep(PACE_SECONDS)
    if not failed:
        for t_, new in fixes:
            edit_url = f"{BASE}/ckan-admin/vocabulary-management/tag/edit/{t_['id']}"
            tok = _open_form(s, edit_url, "label_el")
            if not _post(s, edit_url, tag_payload(dict(t_, order_index=new), vocab_id, tok), f"order {t_['name'][:40]} -> {new}"):
                failed += 1
                print("     first failure -- stopping.")
                break
            time.sleep(PACE_SECONDS)
    _, after = read_vocabulary()
    left = order_updates(after)
    print(f"\nCreated {created}, failed {failed}. The vocabulary now has {len(after)} tags (expected {len(tags) + len(to_add)}); tag order still to fix: {len(left)}.")
    return 0 if not failed and not left else 1


if __name__ == "__main__":
    sys.exit(main())
