"""Contacts sync: preview first, then apply. Fill empty fields only, add missing types/orgs, never overwrite a different value."""
import io

import pytest
from openpyxl import Workbook

import app as appmod
import contacts_sync as cs
from models import OrgContact, User, db


def _existing(**kw):
    base = dict(id=1, org_code="A", org_label="Org A", org_codes=[], first_name="Ann", last_name="Lee", position="",
                contact_type="Org Editor", email="ann@x.gr", tel="", mobile="")
    base.update(kw)
    return base


def _row(**kw):
    base = dict(org_label="Org A", first_name="Ann", last_name="Lee", position="Head", contact_type="Org Administrator",
                email="Ann@X.gr", tel="2101234567", mobile="")
    base.update(kw)
    return base


def test_new_person_is_added_and_bad_rows_are_skipped():
    r = cs.plan([], [_row(email="new@x.gr"), _row(email="a@b"), _row(email="new@x.gr")], lambda l: "CODE")
    assert [x["email"] for x in r["add"]] == ["new@x.gr"] and r["add"][0]["org_code"] == "CODE"
    assert {s["reason"] for s in r["skipped"]} == {"not a valid email address", "listed twice in the file"}


def test_existing_person_fills_empty_fields_and_adds_types():
    r = cs.plan([_existing()], [_row()], lambda l: "A")
    (u,) = r["update"]
    assert u["fill"] == {"position": "Head", "tel": "2101234567"}
    assert u["add_types"] == ["Org Administrator"] and u["add_org"] is None
    assert cs.updated_values(_existing(), u)["contact_type"] == "Org Editor,Org Administrator"


def test_different_value_is_a_conflict_not_an_overwrite():
    r = cs.plan([_existing(position="Director", tel="2109999999")], [_row(contact_type="Org Editor")], lambda l: "A")
    assert {c["field"] for c in r["conflicts"]} == {"position", "tel"}
    assert r["update"] == [] and r["unchanged"] == 1


def test_accents_and_case_are_not_conflicts():
    r = cs.plan([_existing(first_name="Άννα")], [_row(first_name="ΑΝΝΑ", contact_type="Org Editor", position="", tel="")], lambda l: "A")
    assert r["conflicts"] == [] and r["unchanged"] == 1


def test_new_organization_is_added_to_org_codes():
    r = cs.plan([_existing()], [_row(org_label="Org B", contact_type="Org Editor", position="", tel="")], lambda l: "B")
    (u,) = r["update"]
    assert u["add_org"] == {"code": "B", "label": "Org B"}
    assert [o["code"] for o in cs.updated_values(_existing(), u)["org_codes"]] == ["A", "B"]


def test_same_organization_under_another_code_is_not_added_twice():
    r = cs.plan([_existing(org_code="Org A", org_label="Org A")], [_row(contact_type="Org Editor", position="", tel="")], lambda l: "HRMS-1")
    assert r["update"] == [] and r["unchanged"] == 1


def test_several_numbers_in_one_cell_are_not_a_conflict_and_the_mobile_is_filled():
    r = cs.plan([_existing(tel="2131319189 - 6952008893")],
                [_row(tel="2131319189", mobile="6952008893", contact_type="Org Editor", position="")], lambda l: "A")
    assert r["conflicts"] == [] and r["update"][0]["fill"] == {"mobile": "6952008893"}


def test_one_email_on_two_contacts_is_ambiguous_unless_org_matches():
    two = [_existing(id=1), _existing(id=2, org_code="B")]
    assert cs.plan(two, [_row()], lambda l: "Z")["ambiguous"] == [{"email": "ann@x.gr", "ids": [1, 2]}]
    r = cs.plan(two, [_row()], lambda l: "B")
    assert r["ambiguous"] == [] and r["update"][0]["id"] == 2


# --- the route ---------------------------------------------------------------------------------------------------

def _client(app, superadmin=True):
    u = User(email="boss@x.gr", is_admin=True, is_superadmin=superadmin)
    db.session.add(u)
    db.session.commit()
    c = app.test_client()
    with c.session_transaction() as s:
        s.update(user_id=u.id, user_email=u.email, is_admin=True, is_superadmin=superadmin, allowed_tabs=None, org_scope=None)
    return c


def _xlsx(rows):
    wb = Workbook()
    ws = wb.active
    ws.title = "Contacts"
    ws.append(["Organization", "First name", "Last name", "Position", "Contact type", "Email", "Tel", "Mobile", "Source"])
    for r in rows:
        ws.append(r)
    b = io.BytesIO()
    wb.save(b)
    b.seek(0)
    return b


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(appmod.csrf, "protect", lambda **kw: None)
    monkeypatch.setattr(appmod.limiter, "enabled", False)
    monkeypatch.setattr(appmod, "_hrms_label_lookup", lambda: {"org a": "A"})


def test_preview_changes_nothing_and_apply_does(app):
    c = _client(app)
    db.session.add(OrgContact(org_code="A", org_label="Org A", first_name="Ann", last_name="Lee", contact_type="Org Editor", email="ann@x.gr"))
    db.session.commit()
    rows = [["Org A", "Ann", "Lee", "Head", "Org Administrator", "ann@x.gr", "2101234567", "", ""],
            ["Org A", "Bob", "Ray", "", "Data Governance Officer", "bob@x.gr", "", "6912345678", ""]]
    r = c.post("/api/contacts/sync", data={"file": (_xlsx(rows), "c.xlsx"), "apply": "0"}, content_type="multipart/form-data")
    d = r.get_json()
    assert r.status_code == 200 and d["counts"]["add"] == 1 and d["counts"]["update"] == 1 and d["applied"] is False
    assert OrgContact.query.count() == 1 and OrgContact.query.first().position is None

    r = c.post("/api/contacts/sync", data={"file": (_xlsx(rows), "c.xlsx"), "apply": "1"}, content_type="multipart/form-data")
    assert r.get_json()["done"] == {"added": 1, "updated": 1}
    ann = OrgContact.query.filter_by(email="ann@x.gr").one()
    assert ann.position == "Head" and ann.tel == "2101234567" and ann.contact_type == "Org Editor,Org Administrator"
    bob = OrgContact.query.filter_by(email="bob@x.gr").one()
    assert bob.mobile == "6912345678" and bob.org_code == "A"
    again = c.post("/api/contacts/sync", data={"file": (_xlsx(rows), "c.xlsx"), "apply": "0"}, content_type="multipart/form-data").get_json()
    assert again["counts"]["add"] == 0 and again["counts"]["update"] == 0


def test_superadmin_only(app):
    c = _client(app, superadmin=False)
    assert c.post("/api/contacts/sync", data={}, content_type="multipart/form-data").status_code == 403
