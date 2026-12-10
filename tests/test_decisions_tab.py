"""Decisions tab: reading the CSV tables of a decision and matching the datasets they
list to what the organization has published; the API and its org scoping."""
import json

import pytest

import app as appmod
import decisions_overview as do
from models import User, db


# ---- columns as the portal's real CSVs name them --------------------------------------
def test_recognises_the_common_header_variants():
    a = do.map_columns(["_id", "A/A", "Titlos", "Perigraphe", "Morphotupos", "Adeia", "Sukhnoteta", "Katokhos", "Epikoinonia", "HVD e PA"])
    assert a == {"title": "Titlos", "description": "Perigraphe", "format": "Morphotupos", "license": "Adeia",
                 "frequency": "Sukhnoteta", "owner": "Katokhos", "contact": "Epikoinonia", "hvd": "HVD e PA"}
    b = do.map_columns(["AA", "TITLOS", "PERIGRAPhE", "MORPhOTUPOS", "ADEIA", "SUKhNOTETA", "KATOKhOS", "EPIKOINONIA", "HVD/PA"])
    assert b["title"] == "TITLOS" and b["format"] == "MORPhOTUPOS" and b["frequency"] == "SUKhNOTETA"
    c = do.map_columns(["Titlos Sunolou Dedomenon", "Adeia / Kathestos Diatheses"])
    assert c["title"] == "Titlos Sunolou Dedomenon" and c["license"] == "Adeia / Kathestos Diatheses"
    d = do.map_columns(["A/A", "TITLOS", "PERIGRAPhE", "TUPOS ARKhEIOU", "RUThMOS ANANEOSES", "ANOIKTE DIAThESE", "AITIOLOGESE"])
    assert d["format"] == "TUPOS ARKhEIOU" and d["frequency"] == "RUThMOS ANANEOSES"


def test_only_dataset_listings_are_kept():
    # an action plan and a staff-count table are not listings
    assert do.parse_listing([{"id": "stoxos"}, {"id": "energeia"}], [{"stoxos": "x"}])[0] == "other"
    assert do.parse_listing([{"id": "Kategoria"}, {"id": "Sunolo"}], [{"Sunolo": "5"}])[0] == "other"
    kind, rows = do.parse_listing([{"id": "Titlos"}, {"id": "Adeia"}], [{"Titlos": "Δεδομένα Α", "Adeia": "CC BY"}, {"Titlos": "", "Adeia": "x"}])
    assert kind == "available" and [r["title"] for r in rows] == ["Δεδομένα Α"]
    kind, rows = do.parse_listing([{"id": "Titlos Sunolou"}, {"id": "Aitologia"}, {"id": "Foreas"}], [{"Titlos Sunolou": "Χ", "Aitologia": "νομικός λόγος"}])
    assert kind == "unavailable" and rows[0]["reason"] == "νομικός λόγος"


# ---- matching ---------------------------------------------------------------------------
def test_matching_exact_probable_missing():
    pub = [{"name": "a", "title": "Στατιστικά Κυκλοφορίας 2025"},
           {"name": "b", "title": "Δημοτικές εκλογές: αποτελέσματα"},
           {"name": "c", "title": "Ύδρευση"}]
    rows = [{"title": "ΣΤΑΤΙΣΤΙΚΑ ΚΥΚΛΟΦΟΡΙΑΣ 2025"},          # same title, other case/accents -> published
            {"title": "Δημοτικές εκλογές αποτελέσματα 2024"},   # close -> probable
            {"title": "Πληθυσμός"},                            # nothing like it -> missing
            {"title": "Ύδρευση"}, {"title": "Ύδρευση"}]       # a title listed twice is one dataset: both copies share its verdict
    do.match_rows(rows, pub)
    assert [r["status"] for r in rows] == ["published", "probable", "missing", "published", "published"]
    assert rows[0]["match"]["name"] == "a" and rows[1]["match"]["name"] == "b"
    assert do.count_statuses(rows) == {"listed": 5, "published": 3, "probable": 1, "missing": 1}


# ---- the build, with a faked portal ------------------------------------------------------
def _fake_ckan(monkeypatch, pkgs, published, tables):
    def ckan(action, params):
        if action == "package_search" and "decision" in params.get("fq", ""):
            return {"count": len(pkgs), "results": pkgs}
        if action == "package_search":
            slug = params["fq"].split('"')[1]
            rows = published.get(slug, [])
            return {"count": len(rows), "results": rows}
        if action == "datastore_search":
            return tables[params["resource_id"]]
        raise AssertionError(action)
    monkeypatch.setattr(appmod, "_ckan_get", ckan)


PKGS = [
    {"name": "dec-1", "title": "Απόφαση 1", "organization": {"name": "org-a"}, "metadata_modified": "2026-01-01T00:00:00",
     "resources": [{"id": "r1", "name": "Πίνακας", "format": "CSV", "datastore_active": True, "url": "http://x/r1.csv"},
                   {"id": "r2", "name": "PDF", "format": "PDF", "url": "http://x/r2.pdf"}]},
    {"name": "dec-2", "title": "Απόφαση 2", "organization": {"name": "org-b"}, "resources": []},
]
TABLES = {"r1": {"fields": [{"id": "_id"}, {"id": "Titlos"}, {"id": "Adeia"}], "total": 2,
                 "records": [{"Titlos": "Ύδρευση", "Adeia": "CC BY"}, {"Titlos": "Άλλο σύνολο", "Adeia": "CC BY"}]}}
PUBLISHED = {"org-a": [{"name": "ydrefsi", "title": "Ύδρευση"}], "org-b": []}


def test_build_overview_end_to_end(app, monkeypatch):
    _fake_ckan(monkeypatch, PKGS, PUBLISHED, TABLES)
    monkeypatch.setitem(appmod._orgs_cache._local, "data", [{"name": "org-a", "title": "Φορέας Α"}, {"name": "org-b", "title": "Φορέας Β"}])
    monkeypatch.setattr(appmod, "_redis_client", lambda: None)
    out = appmod._build_decisions_overview()["decisions"]
    d1 = next(d for d in out if d["name"] == "dec-1")
    assert (d1["listed"], d1["published"], d1["missing"]) == (2, 1, 1) and d1["org_title"] == "Φορέας Α"
    assert d1["tables"][0]["rows"][0]["match"]["name"] == "ydrefsi"
    d2 = next(d for d in out if d["name"] == "dec-2")
    assert d2["has_csv"] is False and d2["listed"] == 0


def test_one_failing_resource_does_not_lose_the_rest(app, monkeypatch):
    _fake_ckan(monkeypatch, PKGS, PUBLISHED, {})          # datastore_search raises KeyError
    monkeypatch.setattr(appmod, "_redis_client", lambda: None)
    out = appmod._build_decisions_overview()["decisions"]
    assert len(out) == 2 and all(d["listed"] == 0 for d in out)


# ---- the API and org scoping -------------------------------------------------------------
@pytest.fixture
def seeded(monkeypatch):
    monkeypatch.setattr(appmod, "_redis_client", lambda: None)
    appmod._decisions_cache["data"] = {"decisions": [
        {"name": "dec-a", "title": "A", "org": "org-a", "org_title": "Α", "listed": 4, "published": 1, "probable": 0, "missing": 3,
         "has_csv": True, "tables": [{"kind": "available", "rows": []}]},
        {"name": "dec-b", "title": "B", "org": "org-b", "org_title": "Β", "listed": 2, "published": 2, "probable": 0, "missing": 0,
         "has_csv": True, "tables": []}]}
    appmod._decisions_cache["fetched_at"] = "2026-12-10T00:00:00+00:00"
    appmod._orgs_cache["data"] = [{"name": "org-a", "title": "Α", "package_count": 5},
                                  {"name": "org-b", "title": "Β", "package_count": 7},
                                  {"name": "org-c", "title": "Γ", "package_count": 9, "diavgeia": [{"ada": "X"}]}]


def _login(client, user):
    with client.session_transaction() as s:
        s.update(user_id=user.id, user_email=user.email, is_admin=user.is_admin, is_superadmin=user.is_superadmin,
                 allowed_tabs=user.allowed_tabs, org_scope=appmod._user_org_scope(user))


def test_admin_sees_everything_and_scoped_user_only_their_orgs(app, seeded, monkeypatch):
    monkeypatch.setattr(appmod.limiter, "enabled", False)
    monkeypatch.setattr(appmod.csrf, "protect", lambda **kw: None)
    admin = User(email="a@x.gr", is_admin=True, is_superadmin=True); db.session.add(admin); db.session.commit()
    c = app.test_client(); _login(c, admin)
    j = c.get("/api/decisions").get_json()
    assert j["summary"]["decisions"] == 2 and j["summary"]["listed"] == 6 and j["summary"]["published"] == 3
    assert [o["org"] for o in j["without"]] == ["org-c"] and j["diavgeia"][0]["org"] == "org-c"
    assert "tables" not in j["decisions"][0]
    assert c.get("/api/decisions/dec-a").status_code == 200

    scoped = User(email="s@x.gr", org_scoped=True, ckan_orgs=json.dumps(["org-a"]), allowed_tabs=appmod._ORG_SCOPED_TABS)
    db.session.add(scoped); db.session.commit()
    c2 = app.test_client(); _login(c2, scoped)
    j2 = c2.get("/api/decisions").get_json()
    assert [d["name"] for d in j2["decisions"]] == ["dec-a"] and j2["without"] == [] and j2["diavgeia"] == []
    assert c2.get("/api/decisions/dec-a").status_code == 200
    assert c2.get("/api/decisions/dec-b").status_code == 404          # another org's decision
    assert c2.post("/api/decisions/refresh").status_code == 403        # refresh is not theirs


def test_refresh_is_superadmin_only(app, seeded, monkeypatch):
    monkeypatch.setattr(appmod.limiter, "enabled", False)
    monkeypatch.setattr(appmod.csrf, "protect", lambda **kw: None)
    plain = User(email="p@x.gr", is_admin=True, is_superadmin=False); db.session.add(plain); db.session.commit()
    c = app.test_client(); _login(c, plain)
    assert c.post("/api/decisions/refresh").status_code == 403


def test_a_title_listed_twice_is_one_dataset_with_one_verdict():
    pub = [{"name": "a", "title": "Αρχείο Αριστείων"}]
    rows = [{"title": "ΑΡΧΕΙΟ ΑΡΙΣΤΕΙΩΝ", "format": "ΨΗΦΙΑΚΟ"}, {"title": "Αρχείο Αριστείων", "format": "URL"},
            {"title": "Άλλο"}, {"title": "άλλο"}]
    do.match_rows(rows, pub)
    assert [r["status"] for r in rows] == ["published", "published", "missing", "missing"]
    assert rows[1]["match"]["name"] == "a" and rows[1]["duplicate"] and "duplicate" not in rows[0]
