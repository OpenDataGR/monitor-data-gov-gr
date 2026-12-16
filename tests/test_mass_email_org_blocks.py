"""Per-organization text in a mass email ({{org_block}}): one send, each organization's people get their OWN text.
The text comes from an uploaded {slug: plain text} file; it is escaped (no markup from the file survives), only the
organizations in the file are written to, a person in several of them gets all of theirs, and a message that
disagrees with the file (field without text, or text without field) is refused rather than sent half-empty."""
import json

import pytest

import app as appmod
from models import MassEmailJob, MassEmailRecipient, db
from tests.test_mass_email_audience import _contact, _login, admin_client, mail, world  # noqa: F401  (shared fixtures)

BLOCKS = {"org-a": "Faults:\n- dataset one: certificate error\n- dataset two: HTTP 502", "org-b": "Nothing to fix <b>x</b>"}


def _aud(blocks=BLOCKS, **criteria):
    a = {"pools": ["contacts"], "criteria": criteria}
    if blocks is not None:
        a["org_blocks"] = blocks
    return a


def test_text_becomes_safe_html_bullets_and_paragraphs():
    html = appmod._block_text_to_html("Intro <script>x</script>\nline2\n\n- a & b\n- c")
    assert html == "<p>Intro &lt;script&gt;x&lt;/script&gt;<br>line2</p><ul><li>a &amp; b</li><li>c</li></ul>"
    assert "<b>" not in appmod._clean_org_blocks({"s": "<b>x</b>"})["s"]


def test_bad_block_files_are_dropped():
    assert appmod._clean_org_blocks(None) == {} and appmod._clean_org_blocks([1]) == {}
    assert appmod._clean_org_blocks({"a": "", "b": 5, "": "x", "c": "ok"}).keys() == {"c"}


def test_only_organizations_with_text_are_addressed_and_each_gets_its_own():
    _contact("a@x.gr", "Οργανισμός Α")
    _contact("b@x.gr", "Org B")
    _contact("c@x.gr", "Org C")                              # no text for org-c: must NOT be written to
    got = appmod._resolve_audience_with_blocks(_aud())
    by = {r["email"]: r for r in got["recipients"]}
    assert set(by) == {"a@x.gr", "b@x.gr"}
    assert "<li>dataset one: certificate error</li>" in by["a@x.gr"]["block_html"] and "dataset" not in by["b@x.gr"]["block_html"]
    assert "&lt;b&gt;x&lt;/b&gt;" in by["b@x.gr"]["block_html"]


def test_a_person_in_two_organizations_gets_both_texts_under_headings():
    _contact("both@x.gr", "Οργανισμός Α")
    _contact("both@x.gr", "Org B")
    r = appmod._resolve_audience_with_blocks(_aud())["recipients"][0]
    assert "<h4>Οργανισμός Α</h4>" in r["block_html"] and "<h4>Org B</h4>" in r["block_html"]


def test_organizations_in_the_file_with_no_recipient_are_reported_and_the_criteria_still_apply():
    _contact("a@x.gr", "Οργανισμός Α")
    got = appmod._resolve_audience_with_blocks(_aud(**{"orgs": ["org-a"]}))
    assert [r["email"] for r in got["recipients"]] == ["a@x.gr"]
    assert got["diagnostics"]["blocks_without_recipients"] == ["org-b"]
    none = appmod._resolve_audience_with_blocks(_aud(**{"orgs": ["org-d"]}))     # the chosen org has no text -> nobody
    assert none["recipients"] == []


def test_the_message_and_the_file_must_agree():
    with pytest.raises(appmod.MassEmailAudienceError):
        appmod._resolve_audience_with_blocks(_aud(blocks=None), require_block_in=("s", "<p>{{org_block}}</p>"))
    with pytest.raises(appmod.MassEmailAudienceError):
        appmod._resolve_audience_with_blocks(_aud(), require_block_in=("s", "<p>no field</p>"))
    appmod._resolve_audience_with_blocks(_aud(blocks=None), require_block_in=("s", "<p>plain</p>"))   # no blocks, no field: fine


def test_rendering_puts_the_block_in_unescaped_but_never_in_the_subject():
    v = {"name": "M", "org_block": "<ul><li>x</li></ul>"}
    assert appmod._render_mass_email("<p>{{org_block}}</p>", v) == "<p><ul><li>x</li></ul></p>"
    assert appmod._render_mass_email("Hi {{org_block}}", v, escape=False) == "Hi "


def test_preview_send_and_runner_end_to_end(admin_client, mail, monkeypatch):
    _contact("a@x.gr", "Οργανισμός Α", first="Eleni")
    _contact("b@x.gr", "Org B", first="Nikos")
    _contact("c@x.gr", "Org C")
    prev = admin_client.post("/api/admin/mass-email/audience", json={"pools": ["contacts"], "criteria": {}, "org_blocks": BLOCKS}).get_json()
    assert prev["total"] == 2 and prev["diagnostics"]["blocks_without_recipients"] == []

    ran = []
    real = appmod._run_mass_email_job
    monkeypatch.setattr(appmod, "_run_mass_email_job", lambda job_id: ran.append(job_id))
    msg = "<p>Dear {{first_name}},</p>{{org_block}}"
    r = admin_client.post("/api/admin/mass-email", json={"subject": "HVD check", "message": msg, "audience": _aud()})
    assert r.status_code == 200 and r.get_json()["total"] == 2
    job = MassEmailJob.query.get(r.get_json()["job_id"])
    assert {x.email: bool(x.block_html) for x in job.recipients} == {"a@x.gr": True, "b@x.gr": True}

    real(job.id)
    db.session.expire_all()
    sent = {to: html for to, _s, html in mail}
    assert set(sent) == {"a@x.gr", "b@x.gr"}                 # org C was never written to
    assert "Dear Eleni" in sent["a@x.gr"] and "certificate error" in sent["a@x.gr"] and "certificate" not in sent["b@x.gr"]

    refused = admin_client.post("/api/admin/mass-email", json={"subject": "s", "message": "<p>no field</p>", "audience": _aud()})
    assert refused.status_code == 400 and "org_block" in refused.get_json()["error"]


def test_test_send_uses_a_real_block_and_refuses_a_mismatch(admin_client, mail):
    _contact("a@x.gr", "Οργανισμός Α", first="Eleni")
    ok = admin_client.post("/api/admin/mass-email/test", json={"subject": "S", "message": "<p>{{org_block}}</p>", "audience": _aud()})
    assert ok.status_code == 200 and "certificate error" in mail[0][2] and mail[0][0] == "boss@d.gr"
    bad = admin_client.post("/api/admin/mass-email/test", json={"subject": "S", "message": "<p>x</p>", "audience": _aud()})
    assert bad.status_code == 400
