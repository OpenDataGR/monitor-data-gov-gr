"""Merge a cleaned contact list into the Contacts directory (OrgContact), with a preview first.

Pure functions (no Flask, no DB) so the rules are testable:

* ``clean_workbook_rows``  -- read the cleaned workbook (sheet "Contacts") into dicts.
* ``plan``                 -- compare incoming rows with the existing contacts and say what WOULD change.
* ``apply_update``         -- the new values for one existing contact (only what ``plan`` listed).

Rules (decided with the user, 2026-12-17):
  - the match key is the e-mail address (case-insensitive);
  - a person not in the directory is ADDED;
  - a person already there is UPDATED only by FILLING EMPTY fields (first/last name, position, tel, mobile), by ADDING contact
    types they do not have yet, and by ADDING the organization to ``org_codes`` when it is a new one;
  - a non-empty value that differs from the file is NEVER overwritten: it is reported as a conflict for a human to decide;
  - an e-mail that matches several existing contacts is "ambiguous" unless exactly one of them is in the same organization.
"""
import re
import unicodedata

FILL_FIELDS = ("first_name", "last_name", "position", "tel", "mobile")
_EMAIL_RE = re.compile(r"^[^@\s,;<>&]+@[^@\s,;<>&]+\.[^@\s,;<>&]+$")


def norm(s) -> str:
    """Accent-, case- and punctuation-insensitive text for comparing names and labels."""
    if not s:
        return ""
    s = unicodedata.normalize("NFD", str(s).strip().strip('"'))
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"[^\w\s]", " ", s.lower())
    return re.sub(r"\s+", " ", s).strip()


def _digits(s) -> str:
    return re.sub(r"\D", "", str(s or ""))


def norm_email(s) -> str:
    return str(s or "").strip().lower()


def valid_email(s) -> bool:
    return bool(_EMAIL_RE.match(norm_email(s)))


def split_types(s) -> list:
    return [t.strip() for t in str(s or "").split(",") if t.strip()]


def join_types(types) -> str:
    seen, out = set(), []
    for t in types:
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return ",".join(out)


def clean_workbook_rows(ws) -> list:
    """Rows of the cleaned workbook's 'Contacts' sheet as dicts. Header names (not positions) decide the columns."""
    rows = ws.iter_rows(values_only=True)
    header = [norm(h) for h in next(rows, ())]
    idx = {name: header.index(key) for name, key in (
        ("org_label", "organization"), ("first_name", "first name"), ("last_name", "last name"), ("position", "position"),
        ("contact_type", "contact type"), ("email", "email"), ("tel", "tel"), ("mobile", "mobile")) if key in header}
    if "email" not in idx or "org_label" not in idx:
        raise ValueError("the sheet needs at least the columns 'Organization' and 'Email'")
    out = []
    for r in rows:
        d = {k: ("" if r[i] is None else str(r[i]).strip()) for k, i in idx.items()}
        if any(d.values()):
            out.append(d)
    return out


def plan(existing: list, incoming: list, org_code_for) -> dict:
    """``existing``: dicts {id, org_code, org_label, org_codes: [{code,label}], first_name, last_name, position, contact_type,
    email, tel, mobile}. ``incoming``: dicts from ``clean_workbook_rows``. ``org_code_for(label) -> code``.

    Returns {add: [row...], update: [{id, email, name, org, fill: {field: value}, add_types: [..], add_org: {code,label}|None}],
    conflicts: [{id, email, name, field, current, file}], ambiguous: [{email, ids}], unchanged: n, skipped: [{email, reason}]}."""
    by_email = {}
    for c in existing:
        by_email.setdefault(norm_email(c.get("email")), []).append(c)
    res = {"add": [], "update": [], "conflicts": [], "ambiguous": [], "unchanged": 0, "skipped": []}
    seen = set()
    for row in incoming:
        email = norm_email(row.get("email"))
        if not valid_email(email):
            res["skipped"].append({"email": row.get("email", ""), "reason": "not a valid email address"})
            continue
        if email in seen:
            res["skipped"].append({"email": email, "reason": "listed twice in the file"})
            continue
        seen.add(email)
        label = (row.get("org_label") or "").strip()
        code = org_code_for(label) if label else ""
        matches = by_email.get(email, [])
        if not matches:
            if not label or not (row.get("first_name") or row.get("last_name")):
                res["skipped"].append({"email": email, "reason": "no organization or no name"})
                continue
            res["add"].append({**row, "email": email, "org_code": code or label})
            continue
        target = matches[0] if len(matches) == 1 else next(
            (m for m in matches if code and m.get("org_code") == code), None)
        if target is None:
            res["ambiguous"].append({"email": email, "ids": [m["id"] for m in matches]})
            continue
        name = " ".join(p for p in (target.get("first_name"), target.get("last_name")) if p)
        fill, conflicts = {}, []
        for f in FILL_FIELDS:
            new, cur = (row.get(f) or "").strip(), (target.get(f) or "").strip()
            if not new:
                continue
            if not cur:
                fill[f] = new
            elif f == "tel" and _digits(new) and _digits(new) in _digits(cur):
                continue  # the CRM kept several numbers in one cell and the file's is one of them: not a difference
            elif norm(new) != norm(cur):
                conflicts.append({"id": target["id"], "email": email, "name": name, "field": f, "current": cur, "file": new})
        have = set(split_types(target.get("contact_type")))
        add_types = [t for t in split_types(row.get("contact_type")) if t not in have]
        known = {o.get("code") for o in (target.get("org_codes") or [])} | {target.get("org_code")}
        known_labels = {norm(o.get("label")) for o in (target.get("org_codes") or [])} | {norm(target.get("org_label"))}
        # the same organization stored under another code (HRMS code vs the label typed at import) is NOT a new organization
        add_org = ({"code": code or label, "label": label}
                   if label and (code or label) not in known and norm(label) not in known_labels else None)
        res["conflicts"].extend(conflicts)
        if fill or add_types or add_org:
            res["update"].append({"id": target["id"], "email": email, "name": name, "org": target.get("org_label") or "",
                                  "fill": fill, "add_types": add_types, "add_org": add_org})
        else:
            res["unchanged"] += 1
    return res


def updated_values(contact: dict, change: dict) -> dict:
    """The column values for one existing contact after ``change`` (an item of plan()['update'])."""
    out = dict(change["fill"])
    if change["add_types"]:
        out["contact_type"] = join_types(split_types(contact.get("contact_type")) + change["add_types"])
    if change["add_org"]:
        orgs = list(contact.get("org_codes") or [])
        if not orgs and contact.get("org_code"):
            orgs = [{"code": contact["org_code"], "label": contact.get("org_label") or contact["org_code"]}]
        orgs.append(change["add_org"])
        out["org_codes"] = orgs
    return out
