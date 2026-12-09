"""'Check this dataset again': an organization that fixed a dataset must see the result without waiting for a whole run. Drives real requests
through require_login; the SHACL validation itself (a spawn process in production) is replaced by a fake."""
import json

import pytest

import app as appmod
from models import DcatApCheckCache, DcatApDatasetCheckCache, HvdCheckCache, User, db
from tests.test_org_scope import MINE, OTHER, _login, _scoped


@pytest.fixture
def fakes(monkeypatch):
    state = {"listing": [], "result": None, "calls": []}

    def listing(fq=""):
        state["calls"].append(fq)
        return state["listing"]

    monkeypatch.setattr(appmod, "_list_packages", listing)
    monkeypatch.setattr(appmod, "_run_check_one_isolated", lambda ct, name: dict(state["result"], name=name))
    monkeypatch.setattr(appmod.limiter, "enabled", False)
    monkeypatch.setattr(appmod.csrf, "protect", lambda **kw: None)
    appmod._recheck_last.clear()
    return state


def _pkg(name, org=MINE):
    return {"name": name, "metadata_modified": "m2", "org_title": "Mine", "org_slug": org, "pkg_type": "dataset"}


def _dcat_blob(rows, conforms=1, checked=3):
    return {"summary": {"total": checked, "checked": checked, "conforms": conforms, "by_type": {"dataset": {"checked": checked, "conforms": conforms}}},
            "datasets": rows, "violation_properties": {"http://purl.org/dc/terms/format": {"violations": 2, "datasets": 2}}, "datasets_with_violations": 2,
            "finished_at": "x", "partial": False}


def _row(name, conforms, props=()):
    details = [{"severity": "violation", "path": p, "message": "m", "count": 1} for p in props]
    return {"name": name, "title": name, "org_slug": MINE, "org_title": "Mine", "pkg_type": "dataset", "conforms": conforms,
            "violation_count": len(details), "structural_issue": not conforms, "vocabulary_issue": False, "details": details}


def test_a_fixed_dataset_leaves_the_non_conforming_list_and_the_numbers_move(app, fakes):
    fmt = "http://purl.org/dc/terms/format"
    db.session.add(DcatApDatasetCheckCache(name="fixed-one", org_slug=MINE, metadata_modified="m1", result_json=json.dumps(
        {"_cache_version": appmod._DCAT_CHECK_VERSION, "result": _row("fixed-one", False, [fmt])})))
    db.session.add(DcatApCheckCache(id=1, data_json=json.dumps(_dcat_blob([appmod._slim_row(_row("fixed-one", False, [fmt])), appmod._slim_row(_row("other-bad", False, [fmt]))]))))
    db.session.commit()
    fakes["listing"] = [_pkg("fixed-one")]
    fakes["result"] = _row("fixed-one", True)

    c = app.test_client()
    _login(c, _scoped())
    r = c.post("/api/quality/dcat-check/recheck", json={"name": "fixed-one"})
    assert r.status_code == 200, r.get_data(as_text=True)[:300]
    assert r.get_json()["conforms"] is True and r.get_json()["title"] == "fixed-one"   # the UI names the dataset in its message

    blob = json.loads(DcatApCheckCache.query.get(1).data_json)
    assert [d["name"] for d in blob["datasets"]] == ["other-bad"]                     # conforming rows are not listed
    assert blob["summary"]["conforms"] == 2 and blob["summary"]["by_type"]["dataset"]["conforms"] == 2
    assert blob["violation_properties"][fmt] == {"violations": 1, "datasets": 1} and blob["datasets_with_violations"] == 1
    cached = json.loads(DcatApDatasetCheckCache.query.get("fixed-one").result_json)["result"]
    assert cached["conforms"] is True and DcatApDatasetCheckCache.query.get("fixed-one").metadata_modified == "m2"


def test_a_dataset_that_became_non_conforming_joins_the_list(app, fakes):
    db.session.add(DcatApCheckCache(id=1, data_json=json.dumps(_dcat_blob([], conforms=1, checked=1))))
    db.session.commit()
    fakes["listing"] = [_pkg("newly-bad")]
    fakes["result"] = _row("newly-bad", False, ["http://purl.org/dc/terms/format"])
    c = app.test_client()
    _login(c, _scoped())
    assert c.post("/api/quality/dcat-check/recheck", json={"name": "newly-bad"}).status_code == 200
    blob = json.loads(DcatApCheckCache.query.get(1).data_json)
    assert [d["name"] for d in blob["datasets"]] == ["newly-bad"] and blob["datasets"][0]["has_details"] and "details" not in blob["datasets"][0]


def test_another_organizations_dataset_is_refused_and_not_checked(app, fakes):
    called = []
    fakes["listing"] = [_pkg("theirs", org=OTHER)]
    fakes["result"] = _row("theirs", True)
    c = app.test_client()
    _login(c, _scoped())
    r = c.post("/api/quality/dcat-check/recheck", json={"name": "theirs"})
    assert r.status_code == 404 and "not part of this check" in r.get_json()["error"]
    fakes["listing"] = []                       # a name the portal does not know looks exactly the same
    assert c.post("/api/quality/dcat-check/recheck", json={"name": "nope"}).status_code == 404


def test_bad_names_are_refused_before_anything_is_asked(app, fakes):
    c = app.test_client()
    _login(c, _scoped())
    for bad in ("", "UPPER", 'a" OR name:"b', "../etc", "x" * 300):
        assert c.post("/api/quality/dcat-check/recheck", json={"name": bad}).status_code == 400
    assert fakes["calls"] == []


def test_the_same_dataset_cannot_be_rechecked_in_a_burst(app, fakes):
    db.session.add(DcatApCheckCache(id=1, data_json=json.dumps(_dcat_blob([]))))
    db.session.commit()
    fakes["listing"] = [_pkg("d1")]
    fakes["result"] = _row("d1", True)
    c = app.test_client()
    _login(c, _scoped())
    assert c.post("/api/quality/dcat-check/recheck", json={"name": "d1"}).status_code == 200
    assert c.post("/api/quality/dcat-check/recheck", json={"name": "d1"}).status_code == 429


def test_a_failed_validation_is_reported_and_changes_nothing(app, fakes, monkeypatch):
    db.session.add(DcatApCheckCache(id=1, data_json=json.dumps(_dcat_blob([]))))
    db.session.commit()
    before = DcatApCheckCache.query.get(1).data_json
    fakes["listing"] = [_pkg("d1")]
    monkeypatch.setattr(appmod, "_run_check_one_isolated", lambda ct, name: {"name": name, "error": "boom"})
    c = app.test_client()
    _login(c, _scoped())
    r = c.post("/api/quality/dcat-check/recheck", json={"name": "d1"})
    assert r.status_code == 502 and DcatApCheckCache.query.get(1).data_json == before
