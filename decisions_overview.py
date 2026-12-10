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
    ("license",     ("adeia", "license", "licence")),
    ("availability", ("kathestos", "anoikte", "tropos", "diathesi")),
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
    has_detail = any(r in cols for r in ("license", "availability", "format", "frequency", "hvd"))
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
        for role in ("description", "format", "license", "availability", "frequency", "owner", "hvd", "reason"):
            if role in cols:
                v = str(rec.get(cols[role]) or "").strip()
                row[role] = v[:DESC_MAX] if role in ("description", "reason") else v[:120]
        row["openness"] = classify_openness(row.get("license"), row.get("availability"), row.get("reason"))
        rows.append(row)
    return kind, rows


# Whether a listed dataset is meant to be OPEN data. Each decision lists open and non-open
# datasets; only the open ones are expected on the portal as open data, so only those are
# compared with what was published. The signal is the licence / availability wording, which
# is free text ("CC BY 4.0", "ΜΗ ΑΝΟΙΚΤΗ ΔΙΑΘΕΣΗ - περιέχει προσωπικά δεδομένα", "ΝΑΙ", "ΟΧΙ" ...).
_NON_OPEN = re.compile(
    r"(^|\s)[mμ]η\s+(ανοικτ|ανοιχτ|ανοκτ|διαθεσιμ)|(^|\s)μη$|^οχι$|δεν διατιθ|κατοπιν αιτ|ειδικ(ουσ|οι) ορ|υπο ορουσ|"
    r"διαυγεια|μη διαθεσ")
_OPEN = re.compile(r"\bcc|creative commons|\bodc\b|ανοικτ|ανοιχτ|ελευθερ|\bopen\b|^(ναι|nai)$|\bpdm\b")


def classify_openness(*texts) -> str:
    """'open', 'non_open' or 'unknown' (no wording to decide on). Non-open wording wins:
    'CC BY ... κατόπιν αιτήσεως' is on request, not open."""
    t = norm(" ".join(str(x) for x in texts if x))
    if not t:
        return "unknown"
    t = re.sub(r"^m", "μ", t)          # a Latin 'm' typed for the Greek 'μ' in "μη"
    if _NON_OPEN.search(t):
        return "non_open"
    if _OPEN.search(t):
        return "open"
    return "unknown"


def match_rows(rows, published) -> None:
    """Add `status` ('published' | 'probable' | 'missing') and, when found, `match`
    ({name, title}) to every row, in place. `published` = [{name, title}, ...] of the
    organization's own datasets. Exact title (normalised) = published; a very close
    title = probable; otherwise missing. A published dataset is matched once."""
    for r in rows:                   # only the open ones are compared with the portal
        o = r.get("openness", "open")
        if o != "open":
            r["status"] = o
    all_rows, rows = rows, [r for r in rows if r.get("openness", "open") == "open"]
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
    for r in rows:                   # copies of a title listed more than once (open rows)
        first = first_by_title[norm(r["title"])]
        if first is not r:
            r["status"], r["duplicate"] = first["status"], True
            if "match" in first:
                r["match"] = first["match"]


def count_statuses(rows) -> dict:
    """`listed` = the OPEN datasets compared with the portal; non-open and unspecified ones are
    counted apart (`non_open`, `unknown`) and are not part of any percentage."""
    c = {"listed": 0, "published": 0, "probable": 0, "missing": 0, "non_open": 0, "unknown": 0}
    for r in rows:
        st = r.get("status", "missing")
        c[st] = c.get(st, 0) + 1
        if st in ("published", "probable", "missing"):
            c["listed"] += 1
    return c


# ---- Excel export ------------------------------------------------------------------------
STATUS_LABEL = {
    "published": ("Published", "Δημοσιευμένο"),
    "probable":  ("Probable", "Πιθανό"),
    "missing":   ("Not found", "Δεν βρέθηκε"),
    "withheld":  ("Withheld", "Δεν διατίθεται"),
    "non_open":  ("Not open", "Μη ανοικτό"),
    "unknown":   ("Unspecified", "Μη προσδιορισμένο"),
}
_COLS = ("Decision / Απόφαση", "Dataset listed / Σύνολο δεδομένων", "Description / Περιγραφή", "Format / Μορφότυπος",
         "Licence / Άδεια", "Frequency / Συχνότητα", "Holder / Κάτοχος", "HVD",
         "Status", "Κατάσταση", "Matched portal dataset / Αντιστοιχισμένο σύνολο", "Link / Σύνδεσμος")


def export_rows(decisions, statuses=None, portal_base="https://data.gov.gr"):
    """Rows of the 'available' tables of the given decisions, one per dataset (a title
    listed twice appears once), optionally only those whose status is in `statuses`."""
    out = []
    for d in decisions:
        seen = set()
        for tb in d.get("tables") or []:
            if tb.get("kind") != "available":
                continue
            for r in tb.get("rows") or []:
                key = norm(r.get("title"))
                if key in seen:
                    continue
                seen.add(key)
                st = r.get("status", "missing")
                if statuses and st not in statuses:
                    continue
                m = r.get("match") or {}
                out.append([d.get("title"), r.get("title"), r.get("description"), r.get("format"), r.get("license"),
                            r.get("frequency"), r.get("owner"), r.get("hvd"), *STATUS_LABEL.get(st, (st, st)),
                            m.get("title") or "", f"{portal_base}/dataset/{m['name']}" if m.get("name") else ""])
    return out


def build_workbook(org_title, decisions, statuses=None, portal_base="https://data.gov.gr") -> bytes:
    """One organization's decisions as an .xlsx: Summary, Datasets (listed + status), Withheld."""
    import io
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    def head(ws, cols, widths):
        ws.append(list(cols))
        for c in ws[1]:
            c.font = Font(bold=True, color="FFFFFF")
            c.fill = PatternFill("solid", fgColor="1F4E79")
            c.alignment = Alignment(wrap_text=True, vertical="top")
        for i, w in enumerate(widths):
            ws.column_dimensions[chr(65 + i)].width = w
        ws.freeze_panes = "A2"

    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    rows = export_rows(decisions, None, portal_base)
    counts = {k: sum(1 for r in rows if r[8] == STATUS_LABEL[k][0]) for k in ("published", "probable", "missing")}
    for line in (["Organization / Φορέας", org_title],
                 ["Decisions / Αποφάσεις", len(decisions)],
                 ["Open datasets compared / Ανοικτά σύνολα που συγκρίνονται", sum(counts.values())],
                ["Not open / Μη ανοικτά", sum(1 for r in rows if r[8] == STATUS_LABEL["non_open"][0])],
                ["Unspecified / Μη προσδιορισμένα", sum(1 for r in rows if r[8] == STATUS_LABEL["unknown"][0])],
                 ["Published / Δημοσιευμένα", counts["published"]],
                 ["Probable / Πιθανά", counts["probable"]],
                 ["Not found / Δεν βρέθηκαν", counts["missing"]],
                 ["Note", "Only the datasets a decision marks as open are compared. Published = the listed title equals a dataset of the organization on the portal; Probable = a very similar title (not counted)."]):
        ws.append(line)
    ws.column_dimensions["A"].width = 38
    ws.column_dimensions["B"].width = 90
    for r in ws.iter_rows():
        r[0].font = Font(bold=True)
        r[1].alignment = Alignment(wrap_text=True, vertical="top")

    ws2 = wb.create_sheet("Datasets")
    head(ws2, _COLS, (34, 44, 50, 16, 20, 16, 28, 10, 12, 14, 40, 44))
    for r in export_rows(decisions, statuses, portal_base):
        ws2.append(r)
    for row in ws2.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(wrap_text=True, vertical="top")
        if row[11].value:
            row[11].hyperlink = row[11].value

    withheld = [(d.get("title"), r) for d in decisions for tb in d.get("tables") or []
                if tb.get("kind") == "unavailable" for r in tb.get("rows") or []]
    if withheld:
        ws3 = wb.create_sheet("Withheld")
        head(ws3, ("Decision / Απόφαση", "Dataset / Σύνολο", "Description / Περιγραφή", "Reason / Αιτιολογία", "Holder / Κάτοχος"),
             (34, 44, 50, 50, 28))
        for dt, r in withheld:
            ws3.append([dt, r.get("title"), r.get("description"), r.get("reason"), r.get("owner")])
        for row in ws3.iter_rows(min_row=2):
            for c in row:
                c.alignment = Alignment(wrap_text=True, vertical="top")
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
