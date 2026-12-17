"""send_email adds a Reply-To header only when EMAIL_REPLY_TO is set."""
import email

import app as appmod
import config


class _FakeSMTP:
    sent = []

    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self):
        pass

    def login(self, *a):
        pass

    def sendmail(self, frm, to, body):
        _FakeSMTP.sent.append(body)


def _send(monkeypatch, reply_to):
    _FakeSMTP.sent = []
    monkeypatch.setattr(config, "SMTP_USERNAME", "u")
    monkeypatch.setattr(config, "SMTP_PASSWORD", "p")
    monkeypatch.setattr(config, "SENDGRID_FROM_EMAIL", "no-reply@monitor.example.gr")
    monkeypatch.setattr(config, "EMAIL_REPLY_TO", reply_to)
    monkeypatch.setattr(appmod.smtplib, "SMTP", _FakeSMTP)
    monkeypatch.setattr(config, "SMTP_PORT", 587)
    appmod.send_email("to@x.gr", "s", "<p>hi</p>")
    return email.message_from_string(_FakeSMTP.sent[0])


def test_reply_to_header_set(monkeypatch):
    assert _send(monkeypatch, "datatech@mindigital.gr")["Reply-To"] == "datatech@mindigital.gr"


def test_no_reply_to_when_unset(monkeypatch):
    assert _send(monkeypatch, "")["Reply-To"] is None


# --- the superadmin setting (AppSetting `email_reply_to`) -------------------------------------------------------

import pytest

from models import User, db


def _client(app, superadmin=True):
    u = User(email="boss@x.gr", is_admin=True, is_superadmin=superadmin)
    db.session.add(u)
    db.session.commit()
    c = app.test_client()
    with c.session_transaction() as s:
        s.update(user_id=u.id, user_email=u.email, is_admin=True, is_superadmin=superadmin, allowed_tabs=None, org_scope=None)
    return c


@pytest.fixture(autouse=True)
def _no_csrf(monkeypatch):
    monkeypatch.setattr(appmod.csrf, "protect", lambda **kw: None)
    monkeypatch.setattr(appmod.limiter, "enabled", False)


def test_setting_beats_env_and_empty_means_none(app, monkeypatch):
    c = _client(app)
    monkeypatch.setattr(config, "EMAIL_REPLY_TO", "env@x.gr")
    assert c.get("/api/admin/mass-email/reply-to").get_json()["reply_to"] == "env@x.gr"
    r = c.post("/api/admin/mass-email/reply-to", json={"reply_to": "datatech@mindigital.gr"})
    assert r.status_code == 200 and r.get_json()["reply_to"] == "datatech@mindigital.gr"
    assert _send(monkeypatch, "env@x.gr")["Reply-To"] == "datatech@mindigital.gr"
    c.post("/api/admin/mass-email/reply-to", json={"reply_to": ""})
    assert _send(monkeypatch, "env@x.gr")["Reply-To"] is None


def test_bad_address_refused(app):
    c = _client(app)
    for bad in ("not-an-address", "a@b", "a@b.gr, c@d.gr", "Name <a@b.gr>"):
        assert c.post("/api/admin/mass-email/reply-to", json={"reply_to": bad}).status_code == 400


def test_reply_to_superadmin_only(app):
    c = _client(app, superadmin=False)
    assert c.get("/api/admin/mass-email/reply-to").status_code == 403
    assert c.post("/api/admin/mass-email/reply-to", json={"reply_to": "a@b.gr"}).status_code == 403
