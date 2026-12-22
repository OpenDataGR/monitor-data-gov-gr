"""Traffic tab switch "Real visitors only": ?humans=1 adds a Matomo segment that leaves out headless browsers and
Python scripts; without it nothing changes (the switch is off by default)."""
import app as appmod


def _capture(monkeypatch):
    calls = []

    def fake(method, params, **kw):
        calls.append((method, dict(params)))
        if method == "VisitsSummary.get":
            return {"nb_visits": 5, "nb_uniq_visitors": 3, "nb_actions": 9}
        return []

    monkeypatch.setattr(appmod.config, "MATOMO_TOKEN", "tok")
    monkeypatch.setattr(appmod, "_matomo_get", fake)
    return calls


def _login_admin(app):
    from models import db, User
    u = User(email="a@x.gr", name="A", is_admin=True, is_superadmin=True)
    u.set_password("pw") if hasattr(u, "set_password") else None
    db.session.add(u); db.session.commit()
    c = app.test_client()
    with c.session_transaction() as s:
        s["user_id"] = u.id
        s["org_scope"] = None
    return c


def test_segment_is_off_by_default_and_browser_based(app, monkeypatch):
    calls = _capture(monkeypatch)
    c = _login_admin(app)
    assert c.get("/api/matomo/summary?days=7").get_json()["humans_only"] is False
    assert all("segment" not in p for _, p in calls)
    assert "Headless Chrome" in appmod._HUMANS_SEGMENT and "Python urllib" in appmod._HUMANS_SEGMENT
    assert "actions" not in appmod._HUMANS_SEGMENT      # one-action visits include real people
    # the scraper's fingerprint is excluded as a NOT-(AND) written with OR: ';' = AND, ',' = OR (binds tighter)
    assert "operatingSystemCode!=LIN,resolution!=1920x1080,browserName!=Chrome" in appmod._HUMANS_SEGMENT


def test_humans_only_adds_the_segment_to_every_traffic_report(app, monkeypatch):
    calls = _capture(monkeypatch)
    appmod._dataset_day_cache.clear(); appmod._dataset_page_visits_cache.clear()
    appmod._all_downloads_cache.clear(); appmod._all_api_events_cache.clear()
    c = _login_admin(app)
    assert c.get("/api/matomo/summary?days=7&humans=1").get_json()["humans_only"] is True
    for url in ("visits-history", "top-datasets", "top-searches", "top-api-calls", "top-downloads"):
        assert c.get(f"/api/matomo/{url}?days=2&humans=1").status_code == 200, url
    assert calls
    assert all(p.get("segment") == appmod._HUMANS_SEGMENT for _, p in calls), [m for m, p in calls if "segment" not in p]


def test_humans_and_normal_results_are_cached_apart(monkeypatch):
    seen = []
    monkeypatch.setattr(appmod, "_matomo_get", lambda m, p, **kw: seen.append(p.get("segment")) or [])
    appmod._dataset_day_cache.clear()
    appmod._dataset_page_visits_for_day("2026-01-05")
    appmod._dataset_page_visits_for_day("2026-01-05", appmod._HUMANS_SEGMENT)
    appmod._dataset_page_visits_for_day("2026-01-05", appmod._HUMANS_SEGMENT)   # cached
    assert seen == [None, appmod._HUMANS_SEGMENT]


def test_the_humans_segment_gets_a_longer_matomo_timeout(monkeypatch):
    seen = []

    class R:
        status_code = 200
        def raise_for_status(self): pass
        def json(self): return {}

    monkeypatch.setattr(appmod.requests, "post", lambda url, data=None, timeout=None, **kw: seen.append(timeout) or R())
    monkeypatch.setattr(appmod._MATOMO_CACHE, "get", lambda k: None)
    monkeypatch.setattr(appmod._MATOMO_CACHE, "set", lambda *a, **k: None)
    appmod._matomo_get("VisitsSummary.get", {"period": "day", "date": "2026-01-01"})
    appmod._matomo_get("VisitsSummary.get", {"period": "day", "date": "2026-01-01", "segment": appmod._HUMANS_SEGMENT})
    assert seen == [20, 50]
