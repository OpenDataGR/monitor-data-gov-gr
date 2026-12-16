"""tools/hvd_vocab_add_tags.py: the planning (what is added / skipped) and the form payload. No network."""
import csv
import importlib.util
import os

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("hvd_vocab_add_tags", os.path.join(HERE, "tools", "hvd_vocab_add_tags.py"))
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def _rows():
    return mod.read_rows(mod.DEFAULT_CSV)


def test_csv_is_the_25_third_level_concepts_with_clean_tag_names():
    rows = _rows()
    assert len(rows) == 25
    assert len({r["value_uri"] for r in rows}) == 25 and len({r["tag_name"] for r in rows}) == 25
    for r in rows:
        assert r["value_uri"].startswith("http://data.europa.eu/bna/c_")
        assert r["tag_name"] == r["tag_name"].upper() and len(r["tag_name"]) <= 100
        assert r["label_el_suggested"].startswith(r["suggested_number"] + " ")
        assert r["suggested_number"].startswith("6.1.")
    # the third level sits between 6.1 (70) and 6.2 (96): orders 71..95, consecutive, in number order
    assert [int(r["suggested_order_index"]) for r in rows] == list(range(71, 96))
    assert [r["suggested_number"] for r in rows] == [f"6.1.{i}" for i in range(1, 26)]


def test_plan_skips_what_the_vocabulary_already_has_so_a_rerun_adds_nothing():
    rows = _rows()
    tags = [{"name": rows[0]["tag_name"], "value_uri": "x"}, {"name": "OTHER", "value_uri": rows[1]["value_uri"]}]
    to_add, skipped = mod.plan(rows, tags)
    assert len(to_add) == 23 and len(skipped) == 2
    everything = [{"name": r["tag_name"], "value_uri": r["value_uri"]} for r in rows]
    assert mod.plan(rows, everything)[0] == []


def test_plan_flags_duplicates_inside_the_csv():
    r = _rows()[0]
    to_add, skipped = mod.plan([r, dict(r)], [])
    assert len(to_add) == 1 and "duplicated" in skipped[0][1]


def test_form_payload_carries_every_field_the_admin_form_reads():
    r = _rows()[0]
    d = mod.form_payload(r, "VID", "TOK")
    assert d["name"] == r["tag_name"] and d["vocabulary_id"] == "VID" and d["value_uri"] == r["value_uri"]
    assert d["label_en"] == r["label_en"] and d["label_el"] == r["label_el_suggested"]
    assert d["order_index"] == r["suggested_order_index"] and d["_csrf_token"] == "TOK" and d["is_active"] == "true"
    assert "_csrf_token" not in mod.form_payload(r, "VID", None)


def test_csrf_token_is_found_in_either_attribute_order():
    assert mod.csrf_token('<input type="hidden" name="_csrf_token" value="abc123">') == "abc123"
    assert mod.csrf_token('<input value="x&amp;y" name="_csrf_token">') == "x&y"
    assert mod.csrf_token("<form></form>") is None


def test_targets_are_production_by_default_and_staging_on_request(monkeypatch, capsys):
    assert mod.PRODUCTION == "https://data.gov.gr" and mod.STAGING == "https://staging.data.gov.gr"
    seen = {}

    def fake_vocab(session=None, base=None):
        seen["base"] = base or mod.BASE
        return "VID", [{"name": "X", "value_uri": "u", "vocabulary_id": "VID"}]
    monkeypatch.setattr(mod, "read_vocabulary", fake_vocab)
    for argv, want in ((["x"], mod.PRODUCTION), (["x", "--staging"], mod.STAGING), (["x", "--base", "https://h.example/"], "https://h.example")):
        monkeypatch.setattr(mod.sys, "argv", argv)
        assert mod.main() == 0
        assert seen["base"] == want and f"TARGET: {want}" in capsys.readouterr().out
    # a staging preview never writes: no --apply, no session was even built
    monkeypatch.setattr(mod, "make_session", lambda: (_ for _ in ()).throw(AssertionError("must not authenticate in a preview")))
    monkeypatch.setattr(mod.sys, "argv", ["x", "--staging"])
    assert mod.main() == 0


def _tag(name, uri, **kw):
    d = {"id": "id-" + name, "name": name, "value_uri": uri, "label_el": "1. A", "label_en": "A", "description_el": None,
         "description_en": None, "order_index": 1, "is_active": True}
    d.update(kw)
    return d


def test_source_is_production_plus_only_the_csv_tags_it_lacks():
    rows = _rows()
    prod = [_tag("P1", "http://x/p1")]
    assert len(mod.source_tags(prod, rows)) == 26
    with_one = prod + [_tag("W", rows[0]["value_uri"])]
    assert len(mod.source_tags(with_one, rows)) == 2 + 24


def test_sync_plan_creates_updates_and_leaves_extras_alone():
    src = [_tag("A", "u1"), _tag("B", "u2", label_el="2. B", order_index=5), _tag("C", "u3")]
    tgt = [_tag("A", "u1"), _tag("B", "u2", label_el="B", order_index=None), _tag("ONLY", "u9")]
    create, update, extra = mod.plan_sync(src, tgt)
    assert [c["name"] for c in create] == ["C"]
    assert [u[0]["name"] for u in update] == ["B"] and set(update[0][2]) == {"label_el", "order_index"}
    assert [e["name"] for e in extra] == ["ONLY"]
    # identical (None vs "" and True vs missing count as equal) -> nothing to do
    assert mod.plan_sync([_tag("A", "u1", description_en="")], [_tag("A", "u1", description_en=None, is_active=None)]) == ([], [], [])


def test_tag_payload_copies_description_order_and_active_flag():
    d = mod.tag_payload(_tag("A", "u1", description_en="d", order_index=None, is_active=False), "VID", "T")
    assert d["description_en"] == "d" and d["order_index"] == "" and d["is_active"] == "false" and d["_csrf_token"] == "T"


def test_copy_production_refuses_production_as_the_target(monkeypatch):
    import pytest
    monkeypatch.setattr(mod.sys, "argv", ["x", "--copy-production"])
    with pytest.raises(SystemExit):
        mod.main()


def test_tag_order_puts_the_third_level_between_6_1_and_6_2():
    rows = _rows()
    o61, o62 = (mod.ORDER_FIXES["http://data.europa.eu/bna/c_b151a0ba"], mod.ORDER_FIXES["http://data.europa.eu/bna/c_4b74ea13"])
    orders = [int(r["suggested_order_index"]) for r in rows]
    assert o61 < min(orders) and max(orders) < o62 and (o61, o62) == (70, 96)


def test_order_updates_only_for_the_tags_that_are_not_in_order_yet():
    t61 = _tag("W", "http://data.europa.eu/bna/c_b151a0ba", order_index=None)
    t62 = _tag("T", "http://data.europa.eu/bna/c_4b74ea13", order_index=96)
    other = _tag("O", "http://x/o")
    assert [(t["name"], n) for t, n in mod.order_updates([t61, t62, other])] == [("W", 70)]
    assert mod.order_updates([dict(t61, order_index=70), t62]) == []


def test_copy_source_carries_the_intended_order_even_when_production_is_not_fixed_yet():
    prod = [_tag("W", "http://data.europa.eu/bna/c_b151a0ba", order_index=None), _tag("T", "http://data.europa.eu/bna/c_4b74ea13", order_index=None)]
    src = {t["name"]: t["order_index"] for t in mod.source_tags(prod, _rows())}
    assert src["W"] == 70 and src["T"] == 96 and len(src) == 2 + 25
    assert prod[0]["order_index"] is None          # the input is not mutated


class _Resp:
    def __init__(self, status, text, headers=None):
        self.status_code, self.text, self.headers = status, text, headers or {}


def test_diagnose_tells_ckan_from_a_firewall():
    ckan = _Resp(403, "<html><title>403 Forbidden - CKAN</title>Need to be system administrator to administer</html>", {"Server": "nginx"})
    assert "SYSADMIN" in mod.diagnose(ckan)
    waf = _Resp(403, "<html><title>403 Forbidden</title>Request blocked</html>", {"Server": "Microsoft-Azure-Application-Gateway/v2", "x-azure-ref": "1"})
    assert "firewall" in mod.diagnose(waf)
    assert "could not tell" in mod.diagnose(_Resp(500, "oops"))


def test_check_access_writes_nothing_and_reports_refusal(monkeypatch, capsys):
    class S:
        headers = {}

        def get(self, url, timeout=0):
            return _Resp(403, "<title>403</title>", {"Server": "x"})

        def post(self, *a, **k):
            raise AssertionError("--check-access must never POST")
    monkeypatch.setattr(mod, "make_session", lambda: (S(), True))
    monkeypatch.setattr(mod.sys, "argv", ["x", "--check-access"])
    assert mod.main() == 1 and "ACCESS REFUSED" in capsys.readouterr().out
