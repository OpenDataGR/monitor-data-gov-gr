"""One-dataset test: does the portal accept a LEAF (most precise) HVD category, and does its RDF export carry it?

DRY RUN BY DEFAULT: reads the dataset (read-only), prints the exact package_patch call it would make and the
RDF the export gives now. Nothing is written unless --apply is given AND CKAN_SYSADMIN_API_TOKEN is set.

    python tools/hvd_leaf_test.py <dataset-name> <leaf-concept-id>            # dry run
    python tools/hvd_leaf_test.py <dataset-name> <leaf-concept-id> --apply    # writes ONE dataset
    python tools/hvd_leaf_test.py <dataset-name> --restore '<json list>'       # put the original value back
    python tools/hvd_leaf_test.py <dataset-name> --check                       # re-read CKAN value + RDF only

The leaf must be a narrower concept of one of the dataset's current top-level categories (checked against the live
EU vocabulary). The original value is printed first so it can be restored.
"""
import argparse, json, os, re, sys
import requests

BASE = "https://data.gov.gr"
BNA = "http://data.europa.eu/bna/"


def show(name):
    r = requests.get(f"{BASE}/api/3/action/package_show", params={"id": name}, timeout=60)
    r.raise_for_status()
    return r.json()["result"]


def rdf_categories(name):
    r = requests.get(f"{BASE}/dataset/{name}.rdf", timeout=90)
    return r.status_code, sorted(set(re.findall(r'hvdCategory rdf:resource="([^"]+)"', r.text)))


def parents_of(leaf_url):
    import rdflib
    g = rdflib.Graph()
    g.parse(data=requests.get(leaf_url, headers={"Accept": "application/rdf+xml"}, timeout=60).content, format="xml")
    s = rdflib.URIRef(leaf_url)
    labels = [str(o) for o in g.objects(s, rdflib.namespace.SKOS.prefLabel) if getattr(o, "language", None) == "en"]
    return [str(o) for o in g.objects(s, rdflib.namespace.SKOS.broader)], labels[:1]


def patch(name, value, token):
    r = requests.post(f"{BASE}/api/3/action/package_patch", json={"id": name, "hvd_category": value},
                      headers={"Authorization": token}, timeout=90)
    print("HTTP", r.status_code, r.text[:600])
    return r.ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("name")
    ap.add_argument("leaf", nargs="?", help="concept id, e.g. c_3af3368c")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--restore", help="JSON list to write back as hvd_category")
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    token = os.environ.get("CKAN_SYSADMIN_API_TOKEN", "").strip()

    pkg = show(a.name)
    current = pkg.get("hvd_category")
    print("dataset      :", a.name, "|", pkg.get("title"))
    print("organization :", (pkg.get("organization") or {}).get("name"))
    print("CKAN value   :", json.dumps(current))
    print("RDF export   :", rdf_categories(a.name))
    if a.check:
        return

    if a.restore:
        value = json.loads(a.restore)
    else:
        if not a.leaf:
            sys.exit("give a leaf concept id")
        leaf = BNA + a.leaf
        parents, label = parents_of(leaf)
        print("leaf concept :", leaf, label, "narrower than", parents)
        if not parents or not any(p in (current or []) for p in parents):
            sys.exit("REFUSED: the leaf is not narrower than one of the dataset's current categories")
        value = [leaf if c in parents else c for c in current]   # replace the parent by its leaf, keep the rest

    print("\nWOULD CALL   : POST", f"{BASE}/api/3/action/package_patch")
    print("payload      :", json.dumps({"id": a.name, "hvd_category": value}))
    print("to undo      :", f"python tools/hvd_leaf_test.py {a.name} --apply --restore '{json.dumps(current)}'")
    if not a.apply:
        print("\nDRY RUN: nothing written. Add --apply to write this one dataset.")
        return
    if not token:
        sys.exit("CKAN_SYSADMIN_API_TOKEN is not set")
    if patch(a.name, value, token):
        print("\nafter        :", json.dumps(show(a.name).get("hvd_category")))
        print("RDF export   :", rdf_categories(a.name), "(the portal may cache it: run --check again later)")


if __name__ == "__main__":
    main()
