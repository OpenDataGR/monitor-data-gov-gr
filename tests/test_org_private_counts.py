"""Each organization also shows how many PRIVATE datasets it holds (display only; `package_count` stays public-only)."""
import app as appmod


class _Resp:
    def __init__(self, body, status=200):
        self._b, self.status_code = body, status

    def json(self):
        return self._b


def _facet(items):
    return {"success": True, "result": {"count": 0, "results": [],
            "search_facets": {"organization": {"items": items}}}}


def test_private_counts_come_from_one_facet_call_with_include_private(monkeypatch):
    seen = {}

    def fake_get(url, params=None, **kw):
        seen["url"], seen["params"] = url, params
        return _Resp(_facet([{"name": "org-a", "count": 5}, {"name": "org-b", "count": 2}]))

    monkeypatch.setattr(appmod.config, "TOKEN", "tok")
    monkeypatch.setattr(appmod.requests, "get", fake_get)
    assert appmod._fetch_private_counts() == {"org-a": 5, "org-b": 2}
    assert seen["params"]["include_private"] == "true"
    assert "capacity:private" in seen["params"]["fq"]
    assert seen["params"]["rows"] == 0


def test_no_token_or_failed_call_means_unknown_not_zero(monkeypatch):
    monkeypatch.setattr(appmod.config, "TOKEN", "")
    assert appmod._fetch_private_counts() is None
    monkeypatch.setattr(appmod.config, "TOKEN", "tok")
    monkeypatch.setattr(appmod.requests, "get", lambda *a, **k: _Resp({}, 500))
    assert appmod._fetch_private_counts() is None

    def boom(*a, **k):
        raise RuntimeError("down")
    monkeypatch.setattr(appmod.requests, "get", boom)
    assert appmod._fetch_private_counts() is None


# ── the click-through list ───────────────────────────────────────────────────
import json

import pytest

import config
from models import User, db


def _login(client, user):
    with client.session_transaction() as s:
        s["user_id"], s["user_email"] = user.id, user.email
        s["is_admin"], s["is_superadmin"] = user.is_admin, user.is_superadmin
        s["allowed_tabs"] = user.allowed_tabs
        s["org_scope"] = appmod._user_org_scope(user)


@pytest.fixture
def portal(monkeypatch):
    calls = []

    def fake_get(url, params=None, **kw):
        calls.append(dict(params or {}))
        return _Resp({"success": True, "result": {"count": 3, "results": [
            {"name": "ds-1", "title": "First", "metadata_modified": "2026-12-01T00:00:00", "num_resources": 2}]}})

    monkeypatch.setattr(appmod.requests, "get", fake_get)
    monkeypatch.setattr(appmod.limiter, "enabled", False)
    monkeypatch.setattr(config, "TOKEN", "tok")
    return calls


def _user(scoped):
    u = User(email="u@example.gr", is_admin=not scoped, is_superadmin=not scoped, org_scoped=scoped,
             ckan_orgs=json.dumps(["mine"]) if scoped else None,
             allowed_tabs=appmod._ORG_SCOPED_TABS if scoped else None)
    db.session.add(u)
    db.session.commit()
    return u


def test_private_list_asks_for_private_datasets_of_that_org_only(app, portal):
    c = app.test_client()
    _login(c, _user(False))
    d = c.get("/api/organizations/some-org/private-datasets?rows=500&q=water").get_json()
    p = portal[-1]
    assert p["include_private"] == "true" and p["rows"] == 100          # rows capped
    assert 'organization:"some-org"' in p["fq"] and "capacity:private" in p["fq"] and p["q"] == "water"
    assert d["count"] == 3 and d["results"][0]["url"].endswith("/dataset/ds-1")


def test_scoped_user_gets_only_their_own_org(app, portal):
    c = app.test_client()
    _login(c, _user(True))
    assert c.get("/api/organizations/mine/private-datasets").status_code == 200
    assert c.get("/api/organizations/other/private-datasets").status_code == 403


def test_org_slug_cannot_break_out_of_the_query(app, portal):
    c = app.test_client()
    _login(c, _user(False))
    assert c.get('/api/organizations/a"%20OR%20capacity:public/private-datasets').status_code == 400
    assert portal == []


def test_no_token_is_a_clear_error_not_an_empty_list(app, portal, monkeypatch):
    monkeypatch.setattr(config, "TOKEN", "")
    c = app.test_client()
    _login(c, _user(False))
    assert c.get("/api/organizations/some-org/private-datasets").status_code == 503


def test_private_resources_are_summed_from_the_num_resources_facet(monkeypatch):
    # org-a: 2 datasets with 3 resources + 1 with 1 resource = 7; org-b: 4 datasets with 0 resources = 0
    facets = {"org-a": [{"name": "3", "count": 2}, {"name": "1", "count": 1}], "org-b": [{"name": "0", "count": 4}]}
    seen = []

    def fake_get(url, params=None, **kw):
        seen.append(params)
        slug = params["fq"].split('"')[1]
        return _Resp({"success": True, "result": {"count": 0, "results": [],
                      "search_facets": {"num_resources": {"items": facets[slug]}}}})

    monkeypatch.setattr(appmod.config, "TOKEN", "tok")
    monkeypatch.setattr(appmod.requests, "get", fake_get)
    assert appmod._fetch_private_resources(["org-a", "org-b", 'bad"slug']) == {"org-a": 7, "org-b": 0}
    assert len(seen) == 2    # the quote-breaking slug is never sent
    assert all(p["include_private"] == "true" and "capacity:private" in p["fq"] for p in seen)


def test_private_resources_unknown_without_token_or_on_failure(monkeypatch):
    monkeypatch.setattr(appmod.config, "TOKEN", "")
    assert appmod._fetch_private_resources(["a"]) is None
    monkeypatch.setattr(appmod.config, "TOKEN", "tok")
    monkeypatch.setattr(appmod.requests, "get", lambda *a, **k: _Resp({}, 500))
    assert appmod._fetch_private_resources(["a"]) is None
