"""Data-availability decisions: read the CSV tables attached to a decision and
match the datasets they list to what the organization has actually published.

Pure functions (no Flask, no network) so they can be tested on their own.

A decision on data.gov.gr carries a PDF and, usually, one or more CSV tables. The
important one lists the datasets the organization commits to make available
(title, description, format, licence, update frequency, holder, contact, HVD).
Column names are transliterated Greek and vary from one organization to the next
('Titlos', 'TITLOS', 'Titlos Sunolou', 'Titlos Sunolou Dedomenon' ...), so columns
are recognised by their stem, not by an exact name.
"""
import difflib
import re
import unicodedata

PROBABLE_RATIO = 0.88          # a close title: shown as "probable", never counted as published
DESC_MAX = 240

# role -> header stems (compared after lower-casing and dropping every non-letter)
_ROLE_STEMS = [
    ("reason",      ("aitologia", "aitiolog", "nomikeaitiolog", "reason", "justification")),
    ("title",       ("titlos", "title", "onoma", "sunolo", "synolo")),
    ("description", ("perigraph", "perigraf", "description")),
    ("format",      ("morphotyp", "morphotup", "morphotypos", "format", "morfotyp", "morphe", "tupos", "typos")),
    ("license",     ("adeia", "license", "licence", "kathestos", "anoikte")),
    ("frequency",   ("sukhn", "suknot", "sychn", "sixn", "frequency", "epikairopoi", "ruthmos", "rythmos")),
    ("owner",       ("katokh", "katoch", "foreas", "holder", "owner")),
    ("contact",     ("epikoin", "contact", "email")),
    ("hvd",         ("hvd",)),
]


def _letters(s) -> str:
    return re.sub(r"[^a-z]", "", str(s or "").lower())


def norm(s) -> str:
    """Accent/case/punctuation-insensitive key for comparing titles."""
    if not s:
        return ""
    s = unicodedata.normalize("NFD", str(s).strip().lower())
    s = "".join(c for c in s if not unicodedata.combining(c)).replace("ς", "σ")
    s = re.sub(r"[^\w\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def map_columns(field_ids) -> dict:
    """{role: field id} for the columns we recognise. A role is given to the first
    column whose stem matches; 'title' prefers a column that says 'titlos'."""
    out = {}
    for fid in field_ids:
        if fid == "_id":
            continue
        key = _letters(fid)
        if not key:
            continue
        for role, stems in _ROLE_STEMS:
            if role in out:
                continue
            if any(key.startswith(st) or (st in key and role in ("hvd", "reason")) for st in stems):
                out[role] = fid
                break
    return out


def table_kind(cols: dict) -> str:
    """'available' (datasets the body commits to publish), 'unavailable' (datasets it
    keeps back, with a reason) or 'other' (an action plan, a count ... -- not a listing)."""
    if "title" not in cols:
        return "other"
    has_detail = any(r in cols for r in ("license", "format", "frequency", "hvd"))
    if "reason" in cols and not has_detail:
        return "unavailable"       # a list of withheld datasets and why
    if has_detail or "description" in cols:
        return "available"         # (a per-row justification column on a table that also has licence/format stays here)
    return "other"


def parse_listing(fields, records) -> tuple:
    """-> (kind, rows). Each row: title, description, format, license, frequency, owner, hvd (+ reason)."""
    cols = map_columns([f["id"] if isinstance(f, dict) else f for f in fields])
    kind = table_kind(cols)
    if kind == "other":
        return kind, []
    rows = []
    for rec in records:
        title = str(rec.get(cols["title"]) or "").strip()
        if not title or norm(title) in ("", "-", "none"):
            continue
        row = {"title": title}
        for role in ("description", "format", "license", "frequency", "owner", "hvd", "reason"):
            if role in cols:
                v = str(rec.get(cols[role]) or "").strip()
                row[role] = v[:DESC_MAX] if role in ("description", "reason") else v[:120]
        rows.append(row)
    return kind, rows


def match_rows(rows, published) -> None:
    """Add `status` ('published' | 'probable' | 'missing') and, when found, `match`
    ({name, title}) to every row, in place. `published` = [{name, title}, ...] of the
    organization's own datasets. Exact title (normalised) = published; a very close
    title = probable; otherwise missing. A published dataset is matched once."""
    index = {}
    for p in published:
        index.setdefault(norm(p.get("title")), p)
    normed = [(norm(p.get("title")), p) for p in published]
    taken = set()
    pending = []
    first_by_title = {}              # a title listed twice is ONE dataset: later copies share the first one's verdict
    for r in rows:
        key = norm(r["title"])
        if key in first_by_title:
            continue
        first_by_title[key] = r
        hit = index.get(key)
        if hit and hit["name"] not in taken:
            taken.add(hit["name"])
            r["status"], r["match"] = "published", {"name": hit["name"], "title": hit["title"]}
        else:
            pending.append(r)
    for r in pending:
        key = norm(r["title"])
        best, best_ratio = None, 0.0
        for k, p in normed:
            if p["name"] in taken or not k:
                continue
            sm = difflib.SequenceMatcher(None, key, k)
            if sm.real_quick_ratio() < PROBABLE_RATIO or sm.quick_ratio() < PROBABLE_RATIO:
                continue
            ratio = sm.ratio()
            if ratio > best_ratio:
                best, best_ratio = p, ratio
        if best is not None and best_ratio >= PROBABLE_RATIO:
            taken.add(best["name"])
            r["status"], r["match"] = "probable", {"name": best["name"], "title": best["title"]}
        else:
            r["status"] = "missing"
    for r in rows:                   # copies of a title listed more than once
        first = first_by_title[norm(r["title"])]
        if first is not r:
            r["status"], r["duplicate"] = first["status"], True
            if "match" in first:
                r["match"] = first["match"]


def count_statuses(rows) -> dict:
    c = {"listed": len(rows), "published": 0, "probable": 0, "missing": 0}
    for r in rows:
        c[r.get("status", "missing")] += 1
    return c
