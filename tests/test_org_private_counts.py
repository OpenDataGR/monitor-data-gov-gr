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
