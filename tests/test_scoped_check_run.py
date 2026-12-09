"""An organization admin's "check all my datasets" run: limited to their organizations, changed datasets only by default, capped, and one at a
time. The validation is faked; the background thread is made to run inline."""
import json
from datetime import datetime, timedelta, timezone

import pytest

import app as appmod
from models import DcatApCheckCache, DcatApDatasetCheckCache, DcatApCheckStatus, HvdCheckCache, ScopedCheckJob, User, db
from tests.test_org_scope import MINE, OTHER, _login, _scoped
from tests.test_recheck_dataset import _dcat_blob, _row


class _InlineThread:
    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self.target, self.args, self.kwargs = target, args, kwargs or {}

    def start(self):
        self.target(*self.args, **self.kwargs)


@pytest.fixture
def run(monkeypatch, app):
    state = {"listing": [], "checked": [], "fq": []}

    def listing(fq=""):
        state["fq"].append(fq)
        return state["listing"]

    def check_one(ct, name):
        state["checked"].append(name)
        return dict(_row(name, True), name=name)

    monkeypatch.setattr(appmod, "_list_packages", listing)
    monkeypatch.setattr(appmod, "_run_check_one_isolated", check_one)
    monkeypatch.setattr(appmod.threading, "Thread", _InlineThread)
    monkeypatch.setattr(appmod.limiter, "enabled", False)
    monkeypatch.setattr(appmod.csrf, "protect", lambda **kw: None)
    db.session.add(DcatApCheckCache(id=1, data_json=json.dumps(_dcat_blob([], conforms=0, checked=0))))
    db.session.commit()
    return state


def _pkg(name, mtime="m1", org=MINE):
    return {"name": name, "metadata_modified": mtime, "org_title": "Mine", "org_slug": org, "pkg_type": "dataset"}


def _cached(name, mtime="m1"):
    db.session.add(DcatApDatasetCheckCache(name=name, org_slug=MINE, metadata_modified=mtime, checked_at=datetime(2026, 1, 1), result_json=json.dumps(
        {"_cache_version": appmod._DCAT_CHECK_VERSION, "result": _row(name, True)})))
    db.session.commit()


def test_only_changed_or_unchecked_datasets_are_checked_and_only_in_their_organizations(app, run):
    _cached("unchanged"); _cached("changed", "old")
    run["listing"] = [_pkg("unchanged"), _pkg("changed", "m2"), _pkg("brand-new")]
    c = app.test_client(); _login(c, _scoped())
    r = c.post("/api/quality/dcat-check/mine", json={})
    assert r.status_code == 200 and r.get_json()["started"]
    assert sorted(run["checked"]) == ["brand-new", "changed"]
    assert f'organization:"{MINE}"' in run["fq"][0] and OTHER not in run["fq"][0]
    job = c.get("/api/quality/dcat-check/mine").get_json()["job"]
    assert job["status"] == "done" and job["total"] == 2 and job["completed"] == 2 and job["failed"] == 0 and job["now_ok"] == 2
    blob = json.loads(DcatApCheckCache.query.get(1).data_json)
    # only "brand-new" had no previous result, so only it is added to the totals ("changed" was already counted, and conformed before too)
    assert blob["summary"]["checked"] == 1 and blob["summary"]["conforms"] == 1


def test_a_forced_run_is_capped_and_then_limited_to_once_an_hour(app, run):
    run["listing"] = [_pkg(f"d{i:03d}") for i in range(150)]
    c = app.test_client(); _login(c, _scoped())
    assert c.post("/api/quality/dcat-check/mine", json={"force": True}).status_code == 200
    assert len(run["checked"]) == appmod._SCOPED_RUN_FORCE_MAX == 100
    r = c.post("/api/quality/dcat-check/mine", json={"force": True})
    assert r.status_code == 429 and r.get_json()["retry_after"] > 3000
    assert c.post("/api/quality/dcat-check/mine", json={}).status_code == 200        # a plain run is not blocked by it
    job = ScopedCheckJob.query.filter_by(force=True).first()
    job.created_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=2)
    db.session.commit()
    assert c.post("/api/quality/dcat-check/mine", json={"force": True}).status_code == 200


def test_a_forced_run_takes_the_least_recently_checked_first(app, run):
    for i in range(120):
        db.session.add(DcatApDatasetCheckCache(name=f"d{i:03d}", org_slug=MINE, metadata_modified="m1", checked_at=datetime(2026, 1, 1) + timedelta(days=i),
                                               result_json=json.dumps({"_cache_version": appmod._DCAT_CHECK_VERSION, "result": _row(f"d{i:03d}", True)})))
    db.session.commit()
    run["listing"] = [_pkg(f"d{i:03d}") for i in reversed(range(120))]
    c = app.test_client(); _login(c, _scoped())
    c.post("/api/quality/dcat-check/mine", json={"force": True})
    assert sorted(run["checked"]) == [f"d{i:03d}" for i in range(100)]


def test_refused_for_non_scoped_users(app, run, monkeypatch):
    u = User(email="admin@example.gr", is_admin=True, is_superadmin=True, allowed_tabs="quality")
    db.session.add(u); db.session.commit()
    c = app.test_client(); _login(c, u)
    assert c.post("/api/quality/dcat-check/mine", json={}).status_code == 403


def test_one_job_per_organization_none_during_the_full_run_and_a_global_cap(app, run):
    run["listing"] = [_pkg("d1", "m2")]
    c = app.test_client(); _login(c, _scoped())
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    running = ScopedCheckJob(check_type="dcat", orgs_json=json.dumps([MINE]), status="running", heartbeat_at=now)
    db.session.add(running); db.session.commit()
    assert c.post("/api/quality/dcat-check/mine", json={}).status_code == 409           # already running for this organization
    running.heartbeat_at = now - timedelta(seconds=appmod._SCOPED_RUN_STALE + 5); db.session.commit()
    assert c.get("/api/quality/dcat-check/mine").get_json()["job"]["status"] == "interrupted"
    appmod._set_check_status("dcat", running=True)
    assert c.post("/api/quality/dcat-check/mine", json={}).status_code == 409           # the full run keeps priority
    appmod._set_check_status("dcat", running=False)
    for i in range(appmod._SCOPED_RUN_MAX_GLOBAL):
        db.session.add(ScopedCheckJob(check_type="hvd", orgs_json=json.dumps([f"x{i}"]), status="running", heartbeat_at=now))
    db.session.commit()
    assert c.post("/api/quality/dcat-check/mine", json={}).status_code == 429          # too many organizations at once
    assert run["checked"] == []


def test_a_failing_dataset_is_counted_and_does_not_stop_the_run(app, run, monkeypatch):
    run["listing"] = [_pkg("good", "m2"), _pkg("bad", "m2")]
    monkeypatch.setattr(appmod, "_run_check_one_isolated", lambda ct, name: {"name": name, "error": "boom"} if name == "bad" else dict(_row(name, True), name=name))
    c = app.test_client(); _login(c, _scoped())
    c.post("/api/quality/dcat-check/mine", json={})
    job = c.get("/api/quality/dcat-check/mine").get_json()["job"]
    assert job["status"] == "done" and job["completed"] == 2 and job["failed"] == 1 and job["now_ok"] == 1
