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
