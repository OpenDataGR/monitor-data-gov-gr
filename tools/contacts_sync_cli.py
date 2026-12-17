"""Preview (or apply) the contacts sync through the monitor's API, and write the preview to an Excel report for review.

    set MONITOR_API_TOKEN=<a superadmin's API token>      (PowerShell: $env:MONITOR_API_TOKEN = "...")
    python tools/contacts_sync_cli.py contacts_sync.xlsx report.xlsx                    # PREVIEW: nothing is written
    python tools/contacts_sync_cli.py contacts_sync.xlsx report.xlsx --apply            # writes (asks first)

The token is read from the environment only (never a command-line argument, never printed). TLS verification stays on.
Base URL: --base (default https://monitor.data.gov.gr).
"""
import argparse
import os
import sys

import requests


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("workbook")
    ap.add_argument("report")
    ap.add_argument("--base", default="https://monitor.data.gov.gr")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    token = os.environ.get("MONITOR_API_TOKEN", "").strip()
    if not token:
        sys.exit("Set MONITOR_API_TOKEN first (a superadmin's API token).")

    def call(apply):
        with open(a.workbook, "rb") as f:
            r = requests.post(a.base.rstrip("/") + "/api/contacts/sync", headers={"Authorization": f"Bearer {token}"},
                              files={"file": (os.path.basename(a.workbook), f)}, data={"apply": "1" if apply else "0"}, timeout=300)
        if r.status_code != 200:
            sys.exit(f"HTTP {r.status_code}: {r.text[:300]}")
        return r.json()

    d = call(False)
    c = d["counts"]
    print("PREVIEW:", ", ".join(f"{k} {v}" for k, v in c.items()))
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "To add"
    ws.append(["Email", "First name", "Last name", "Organization", "Contact type", "Position", "Tel", "Mobile"])
    for x in d["add"]:
        ws.append([x[k] for k in ("email", "first_name", "last_name", "org_label", "contact_type", "position", "tel", "mobile")])
    ws = wb.create_sheet("To update")
    ws.append(["Id", "Email", "Name", "Organization", "Fill empty fields", "Add types", "Add organization"])
    for x in d["update"]:
        ws.append([x["id"], x["email"], x["name"], x["org"], "; ".join(f"{k}={v}" for k, v in x["fill"].items()),
                   ", ".join(x["add_types"]), (x["add_org"] or {}).get("label", "")])
    ws = wb.create_sheet("Conflicts (not applied)")
    ws.append(["Id", "Email", "Name", "Field", "In the CRM", "In the file"])
    for x in d["conflicts"]:
        ws.append([x["id"], x["email"], x["name"], x["field"], x["current"], x["file"]])
    ws = wb.create_sheet("Ambiguous + skipped")
    ws.append(["Email", "Why"])
    for x in d["ambiguous"]:
        ws.append([x["email"], f"one e-mail on several contacts: {x['ids']}"])
    for x in d["skipped"]:
        ws.append([x["email"], x["reason"]])
    wb.save(a.report)
    print("report:", a.report)
    if a.apply:
        if input(f"Add {c['add']} and update {c['update']} contacts? Type yes: ").strip().lower() != "yes":
            sys.exit("Cancelled, nothing written.")
        print("APPLIED:", call(True)["done"])


if __name__ == "__main__":
    main()
