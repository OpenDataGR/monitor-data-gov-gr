"""One-dataset test: give a dataset's datastore resource a REAL data-service record (with an endpoint description) instead of
the one the portal generates automatically.

Why: the portal's export builds an anonymous data service for every datastore resource (no endpoint description, untagged
title). A real `data-service` record has an `endpoint_description` field, and a resource can point at it through its
`access_services` field. NOTE (read from ckanext-dcat, 2026-12-10): the dataset's export copies only title, description and
endpoint URL from the record and never writes endpointDescription, so this stores the information but the EU will not see
it until the export is changed. The test shows what the export does with a linked record.

DRY RUN BY DEFAULT (read-only): prints the two calls it would make. Nothing is written unless --apply and
CKAN_SYSADMIN_API_TOKEN is set.

    python tools/hvd_service_test.py <dataset-name>            # dry run
    python tools/hvd_service_test.py <dataset-name> --apply    # creates ONE data-service record + links ONE resource
    python tools/hvd_service_test.py <dataset-name> --undo     # unlinks the resource and deletes the record
    python tools/hvd_service_test.py <dataset-name> --check    # prints the RDF service node as exported now
"""
import argparse, json, os, re, sys
import requests

BASE = "https://data.gov.gr"
API = BASE + "/api/3/action/"
DOCS = "https://docs.ckan.org/en/2.11/maintaining/datastore.html#the-data-api"
ELI = "http://data.europa.eu/eli/reg_impl/2023/138/oj"


def show(name):
    r = requests.get(API + "package_show", params={"id": name}, timeout=60)
    r.raise_for_status()
    return r.json()["result"]


def call(action, payload, token):
    r = requests.post(API + action, json=payload, headers={"Authorization": token}, timeout=90)
    print(action, "-> HTTP", r.status_code, r.text[:500])
    return r.ok


def datastore_resource(pkg):
    res = [r for r in pkg.get("resources", []) if r.get("datastore_active")]
    if not res:
        sys.exit("no datastore-enabled resource in this dataset")
    return res[0]


def service_name(dataset):
    return f"{dataset}-datastore-api"


def build_payload(pkg, res):
    rid = res["id"]
    return {
        "type": "data-service",
        "name": service_name(pkg["name"]),
        "title": f"Υπηρεσία διάθεσης δεδομένων: {pkg.get('title') or pkg['name']}",
        "notes": f"Πρόσβαση μέσω API (datastore_search) στα δεδομένα του πόρου {rid} του συνόλου δεδομένων {pkg['name']}.",
        "owner_org": pkg["owner_org"],
        "endpoint_url": [f"{BASE}/api/action/datastore_search?resource_id={rid}&limit=5"],
        "endpoint_description": [DOCS],
        "documentation": [DOCS],
        "applicable_legislation": [ELI],
        "hvd_category": pkg.get("hvd_category") or [],
        "license": "http://publications.europa.eu/resource/authority/licence/CC_BY_4_0",
        "access_rights": "http://publications.europa.eu/resource/authority/access-right/PUBLIC",
        "format": "http://publications.europa.eu/resource/authority/file-type/JSON",
        "contact": pkg.get("contact") or [],
        "publisher": pkg.get("publisher") or [],
    }


def rdf_service_node(name):
    txt = requests.get(f"{BASE}/dataset/{name}.rdf", timeout=90).text
    for m in re.finditer(r"<dcat:DataService.*?</dcat:DataService>", txt, re.S):
        print(m.group(0)[:1800], "\n---")
    if "<dcat:DataService" not in txt:
        print("(no inline dcat:DataService element found)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("name")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--undo", action="store_true")
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    token = os.environ.get("CKAN_SYSADMIN_API_TOKEN", "").strip()

    pkg = show(a.name)
    res = datastore_resource(pkg)
    print("dataset      :", a.name, "|", pkg.get("title"))
    print("organization :", (pkg.get("organization") or {}).get("name"))
    print("resource     :", res["id"], "| access_services now:", res.get("access_services"))
    if a.check:
        rdf_service_node(a.name)
        return

    # the portal wants a LIST OF DICTS here (a JSON string is refused: "Only lists of dicts can be placed against subschema")
    link = {"id": res["id"], "access_services": [{"data_service_id": service_name(a.name)}]}
    if a.undo:
        print("\nWOULD CALL   : resource_patch", json.dumps({"id": res["id"], "access_services": []}))
        print("WOULD CALL   : package_delete", json.dumps({"id": service_name(a.name)}))
        if not a.apply:
            print("\nDRY RUN: add --apply to undo.")
            return
        if not token:
            sys.exit("CKAN_SYSADMIN_API_TOKEN is not set")
        call("resource_patch", {"id": res["id"], "access_services": []}, token)
        call("package_delete", {"id": service_name(a.name)}, token)
        return

    payload = build_payload(pkg, res)
    print("\nWOULD CALL   : package_create (skipped if the record already exists)")
    print(json.dumps(payload, ensure_ascii=False, indent=1))
    print("\nWOULD CALL   : resource_patch", json.dumps(link))
    print("to undo      :", f"python tools/hvd_service_test.py {a.name} --undo --apply")
    if not a.apply:
        print("\nDRY RUN: nothing written. Add --apply to write.")
        return
    if not token:
        sys.exit("CKAN_SYSADMIN_API_TOKEN is not set")
    exists = requests.get(API + "package_show", params={"id": service_name(a.name)}, timeout=60).json().get("success")
    if exists:
        print("the data-service record already exists: not creating it again")
    elif not call("package_create", payload, token):
        return
    if call("resource_patch", link, token):
        print("\nNow re-read the export with --check (the portal may cache it).")


if __name__ == "__main__":
    main()
