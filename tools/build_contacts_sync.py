"""Build the cleaned contact file for the CRM's "Contacts sync" from the team's To_DO list workbook.

    python tools/build_contacts_sync.py "To_DO list.xlsx" contacts_sync.xlsx

Reads the sheets ΔΙΑΧΕΙΡΙΣΤΕΣ STAGING (portal administrators/editors) and ΥΧΔ (data governance officers), makes ONE row per e-mail
address (a person on both sheets gets both contact types), and writes two sheets:

  * "Contacts"  -- Organization | First name | Last name | Position | Contact type | Email | Tel | Mobile | Source
  * "To fix"    -- rows left out (an e-mail cell with two addresses or a note in it, no name) and phone cells it could not read

Role mapping (user, 2026-12-17): Κεντρικός Διαχειριστής / Αν. Κεντρικός Διαχειριστής -> Κεντρικός Διαχειριστής Οργανισμού;
Διαχειριστής -> Org Administrator; Συντάκτης -> Org Editor; ΥΧΔ / Αναπληρωτής ΥΧΔ -> Data Governance Officer; "Διαχειριστής και
Συντάκτης" -> both; any other role (Αναρτητής, Σημείο Επαφής, ...) -> no type, listed in "To fix" as a note. Nothing is guessed: a cell
this script cannot read is reported, not repaired. The input is read-only; run it on a COPY of the file in its own folder.
"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import contacts_sync as cs  # noqa: E402

CENTRAL = "Κεντρικός Διαχειριστής Οργανισμού"
ROLE_TYPES = {
    "κεντρικος διαχειριστης": [CENTRAL],
    "αν κεντρικος διαχειριστης": [CENTRAL],
    "αναπληρωτης κεντρικος διαχειριστης": [CENTRAL],
    "διαχειριστης": ["Org Administrator"],
    "συντακτης": ["Org Editor"],
    "διαχειριστης και συντακτης": ["Org Administrator", "Org Editor"],
    "υχδ": ["Data Governance Officer"],
    "αναπληρωτης υχδ": ["Data Governance Officer"],
}


def phones(cell):
    """(tel, mobile, unreadable_note). Landline = 10 digits starting 2; mobile = 10 digits starting 69; +30/0030 prefixes dropped."""
    text = str(cell or "").strip()
    if not text:
        return "", "", ""
    nums = []
    for tok in re.split(r"[,;/&\n]|\s-\s|\s{2,}|\sκαι\s", text):
        d = re.sub(r"[^\d+]", "", tok)
        d = re.sub(r"^(\+30|0030)", "", d)
        if d:
            nums.append(d)
    tel = next((n for n in nums if re.fullmatch(r"2\d{9}", n)), "")
    mob = next((n for n in nums if re.fullmatch(r"69\d{8}", n)), "")
    rest = [n for n in nums if n not in (tel, mob)]
    note = ""
    if rest or (text and not (tel or mob)):
        note = f"phone cell not fully read: {text!r}"
    return tel, mob, note


def main(src, dst):
    import openpyxl
    from openpyxl.styles import Font, PatternFill

    wb = openpyxl.load_workbook(src, data_only=True, read_only=True)
    staging = next(n for n in wb.sheetnames if "STAGING" in n.upper())
    dgo = next(n for n in wb.sheetnames if "ΥΧΔ" in n)
    # (sheet, org, first, last, position, role, tel, email)
    layouts = [(staging, 1, 2, 3, 4, 5, 6, 7), (dgo, 1, 2, 3, 5, 4, 6, 7)]

    people, fix, order = {}, [], []
    for sheet, o, f, l, p, r, t, e in layouts:
        ws = wb[sheet]
        for n, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
            cell = lambda i: ("" if i >= len(row) or row[i] is None else str(row[i]).strip())
            if not any(cell(i) for i in (o, f, l, e)):
                continue
            email = cell(e).lower()
            where = f"{sheet} row {n}"
            if not cs.valid_email(email):
                fix.append((where, cell(o), f"{cell(f)} {cell(l)}".strip(), cell(e).replace("\n", " ")[:120], "email cell is not one address"))
                continue
            if not (cell(f) or cell(l)):
                fix.append((where, cell(o), "", email, "no name"))
                continue
            role = cell(r)
            types = ROLE_TYPES.get(cs.norm(role))
            if types is None:
                fix.append((where, cell(o), f"{cell(f)} {cell(l)}".strip(), email, f"role not mapped to a contact type: {role!r}"))
                types = []
            tel, mob, note = phones(cell(t))
            if note:
                fix.append((where, cell(o), f"{cell(f)} {cell(l)}".strip(), email, note))
            org = re.sub(r"\s+", " ", cell(o))
            rec = people.get(email)
            if rec is None:
                people[email] = rec = {"org": org, "first": cell(f), "last": cell(l), "position": re.sub(r"\s+", " ", cell(p)),
                                       "types": [], "tel": tel, "mobile": mob, "src": []}
                order.append(email)
            else:
                if org and rec["org"] and cs.norm(org) != cs.norm(rec["org"]):
                    fix.append((where, org, f"{cell(f)} {cell(l)}".strip(), email,
                                f"same e-mail on another organization ({rec['org']}); kept the first"))
                rec["position"] = rec["position"] or re.sub(r"\s+", " ", cell(p))
                rec["tel"] = rec["tel"] or tel
                rec["mobile"] = rec["mobile"] or mob
            rec["types"] = [t_ for t_ in dict.fromkeys(rec["types"] + types)]
            if sheet not in rec["src"]:
                rec["src"].append(sheet)

    out = openpyxl.Workbook()
    ws = out.active
    ws.title = "Contacts"
    ws.append(["Organization", "First name", "Last name", "Position", "Contact type", "Email", "Tel", "Mobile", "Source"])
    for em in order:
        r = people[em]
        ws.append([r["org"], r["first"], r["last"], r["position"], cs.join_types(r["types"]), em, r["tel"], r["mobile"], " + ".join(r["src"])])
    wf = out.create_sheet("To fix")
    wf.append(["Where", "Organization", "Name", "Email / cell", "Problem"])
    for x in fix:
        wf.append(list(x))
    for sh in (ws, wf):
        for c in sh[1]:
            c.font = Font(bold=True, color="FFFFFF")
            c.fill = PatternFill("solid", fgColor="1E3A5F")
        sh.freeze_panes = "A2"
        for col in sh.columns:
            sh.column_dimensions[col[0].column_letter].width = min(48, max(12, max(len(str(c.value or "")) for c in col[:80]) + 2))
    out.save(dst)
    typed = sum(1 for r in people.values() if r["types"])
    print(f"{len(people)} people written ({typed} with a contact type), {len(fix)} lines in 'To fix' -> {dst}")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2])
