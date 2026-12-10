"""Data-availability decisions per organization (portal "decision" packages + Diavgeia)."""
import app as appmod


def test_subject_filter_accepts_variants_and_rejects_noise():
    f = appmod._is_data_decision_subject
    assert f("ΑΠΟΦΑΣΗ ΔΙΑΘΕΣΗΣ ΔΕΔΟΜΕΝΩΝ")
    assert f("Απόφαση Διάθεσης Δεδομένων (data.gov.gr) & Ετήσιο Σχέδιο Δράσης")
    assert f("Διάθεση δεδομένων του Δήμου Ρεθύμνης – Καταγραφή συνόλων δεδομένων")
    assert not f("ΕΝΤΟΛΗ ΠΛΗΡΩΜΗΣ 5534-10/12/2026")
    assert not f("Προμήθεια υλικών")


def test_group_matches_by_normalized_title_and_keeps_unmatched():
    decs = [
        {"ada": "A1", "org_id": "1", "issued": 100},
        {"ada": "A2", "org_id": "1", "issued": 200},
        {"ada": "A3", "org_id": "2", "issued": 50},
    ]
    labels = {"1": "ΔΗΜΟΣ ΦΛΩΡΙΝΑΣ", "2": "ΑΓΝΩΣΤΟΣ ΦΟΡΕΑΣ"}
    by_org, unmatched = appmod._group_diavgeia_by_org(
        decs, {appmod._norm_org_text("Δήμος Φλώρινας"): "dimos-florinas"}, labels.get)
    assert [d["ada"] for d in by_org["dimos-florinas"]] == ["A2", "A1"]   # newest first
    assert [d["ada"] for d in unmatched] == ["A3"]
    assert unmatched[0]["org_label"] == "ΑΓΝΩΣΤΟΣ ΦΟΡΕΑΣ"


def test_attach_decisions_sources_fail_independently(monkeypatch):
    orgs = {"a": {"title": "A"}, "b": {"title": "B"}}
    monkeypatch.setattr(appmod, "_fetch_portal_decisions",
                        lambda: {"a": [{"title": "t", "url": "u", "modified": None}]})
    def boom(_o): raise RuntimeError("diavgeia down")
    monkeypatch.setattr(appmod, "_refresh_diavgeia", boom)
    monkeypatch.setitem(appmod._diavgeia_cache, "by_org", {})
    monkeypatch.setitem(appmod._diavgeia_cache, "fetched", 0.0)
    appmod._attach_decisions(orgs)
    assert "diavgeia" not in orgs["a"]            # never fetched = unknown, not "none"
    monkeypatch.setitem(appmod._diavgeia_cache, "fetched", 1.0)
    appmod._attach_decisions(orgs)
    assert len(orgs["a"]["decisions"]) == 1 and orgs["b"]["decisions"] == []
    assert orgs["a"]["diavgeia"] == []

    def portal_down(): raise RuntimeError("portal down")
    monkeypatch.setattr(appmod, "_fetch_portal_decisions", portal_down)
    monkeypatch.setattr(appmod, "_refresh_diavgeia", lambda o: None)
    monkeypatch.setitem(appmod._diavgeia_cache, "by_org", {"b": [{"ada": "X"}]})
    monkeypatch.setitem(appmod._diavgeia_cache, "fetched", 1.0)
    orgs2 = {"a": {"title": "A"}, "b": {"title": "B"}}
    appmod._attach_decisions(orgs2)
    assert "decisions" not in orgs2["a"]          # unknown, not "none"
    assert orgs2["b"]["diavgeia"] == [{"ada": "X"}]


def test_diavgeia_walks_windows_and_filters(monkeypatch):
    from datetime import datetime
    calls = []
    def fake_get(path, params=None):
        calls.append(params)
        row = {"ada": "ADA%d" % len(calls), "decisionTypeId": "2.4.7.1", "organizationId": 7,
               "subject": "Απόφαση διάθεσης δεδομένων", "issueDate": 1}
        noise = {"ada": "N%d" % len(calls), "decisionTypeId": "Β.2.2", "organizationId": 7,
                 "subject": "διάθεση δεδομένων", "issueDate": 1}
        return {"decisions": [row, noise]}
    monkeypatch.setattr(appmod, "_diavgeia_get", fake_get)
    out = appmod._diavgeia_data_decisions(today=datetime(2022, 1, 1))
    assert len(out) == len(calls) and all(d["ada"].startswith("ADA") for d in out)
    assert len(calls) == 3                                  # a year = three 180-day windows
    assert all((datetime.fromisoformat(p["to_issue_date"]) - datetime.fromisoformat(p["from_issue_date"])).days < 183 for p in calls)


def _seed_org(monkeypatch, **extra):
    saved = {}
    org = {"name": "dimos-x", "title": "Δήμος Χ", **extra}
    store = {"data": [org, {"name": "other", "title": "Άλλος"}]}
    class C(dict):
        pass
    monkeypatch.setattr(appmod, "_orgs_cache", C(store))
    monkeypatch.setattr(appmod, "_save_orgs_cache", lambda d: saved.setdefault("d", d))
    return saved


def test_org_refresh_uses_cache_within_a_day(monkeypatch):
    import time
    _seed_org(monkeypatch, diavgeia=[{"ada": "OLD"}], diavgeia_checked=time.time() - 60)
    monkeypatch.setattr(appmod, "_diavgeia_data_decisions", lambda **k: (_ for _ in ()).throw(AssertionError("must not call")))
    items, matched, refreshed = appmod._refresh_org_diavgeia("dimos-x")
    assert items == [{"ada": "OLD"}] and matched and not refreshed


def test_org_refresh_fetches_when_stale_and_stores(monkeypatch):
    saved = _seed_org(monkeypatch, diavgeia_id="42")
    monkeypatch.setattr(appmod, "_diavgeia_org_label", lambda i: "ΔΗΜΟΣ Χ")
    seen = {}
    def fake(**k):
        seen.update(k)
        return [{"ada": "A", "issued": 1}, {"ada": "B", "issued": 9}]
    monkeypatch.setattr(appmod, "_diavgeia_data_decisions", fake)
    items, matched, refreshed = appmod._refresh_org_diavgeia("dimos-x")
    assert seen == {"org_id": "42", "workers": 4}
    assert [d["ada"] for d in items] == ["B", "A"] and refreshed and matched
    stored = next(o for o in saved["d"] if o["name"] == "dimos-x")
    assert stored["diavgeia_checked"] > 0 and len(stored["diavgeia"]) == 2


def test_org_refresh_without_a_diavgeia_match(monkeypatch):
    _seed_org(monkeypatch)
    monkeypatch.setattr(appmod, "_diavgeia_index", {"fetched": 0.0, "by_label": {}, "label_of": {}})
    items, matched, refreshed = appmod._refresh_org_diavgeia("dimos-x")
    assert (items, matched, refreshed) == ([], False, False)


def test_manual_refresh_respects_a_five_minute_floor(monkeypatch):
    import time
    _seed_org(monkeypatch, diavgeia_id="42", diavgeia=[{"ada": "OLD"}], diavgeia_checked=time.time() - 60)
    monkeypatch.setattr(appmod, "_diavgeia_data_decisions", lambda **k: (_ for _ in ()).throw(AssertionError("too soon")))
    assert appmod._refresh_org_diavgeia("dimos-x", force=True)[2] is False       # 1 min ago: answered from the store
    monkeypatch.setattr(appmod, "_diavgeia_org_label", lambda i: "X")
    monkeypatch.setattr(appmod, "_diavgeia_data_decisions", lambda **k: [{"ada": "NEW", "issued": 1}])
    _seed_org(monkeypatch, diavgeia_id="42", diavgeia_checked=time.time() - 600)
    items, _m, refreshed = appmod._refresh_org_diavgeia("dimos-x", force=True)
    assert refreshed and items[0]["ada"] == "NEW"
