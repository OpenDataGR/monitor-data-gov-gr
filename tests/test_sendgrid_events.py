"""Delivery tracking: SendGrid's event webhook (bounce / delivered ...) is matched to the mass-email recipient row."""
import email
import json

import pytest

import app as appmod
import config
from models import MassEmailJob, MassEmailRecipient, User, db
from tests.test_email_reply_to import _FakeSMTP


@pytest.fixture(autouse=True)
def _no_csrf(monkeypatch):
    monkeypatch.setattr(appmod.csrf, "protect", lambda **kw: None)
    monkeypatch.setattr(appmod.limiter, "enabled", False)


def _job(*addresses):
    job = MassEmailJob(subject="s", message_html="<p>x</p>", total=len(addresses), status="done")
    db.session.add(job)
    db.session.flush()
    rows = [MassEmailRecipient(job_id=job.id, email=a, status="sent") for a in addresses]
    db.session.add_all(rows)
    db.session.commit()
    return job, rows


def _client(app, superadmin=True):
    u = User(email="boss@x.gr", is_admin=True, is_superadmin=superadmin)
    db.session.add(u)
    db.session.commit()
    c = app.test_client()
    with c.session_transaction() as s:
        s.update(user_id=u.id, user_email=u.email, is_admin=True, is_superadmin=superadmin, allowed_tabs=None, org_scope=None)
    return c


def test_send_email_carries_the_recipient_id(monkeypatch):
    _FakeSMTP.sent = []
    for k, v in (("SMTP_USERNAME", "u"), ("SMTP_PASSWORD", "p"), ("SENDGRID_FROM_EMAIL", "no-reply@monitor.example.gr"), ("SMTP_PORT", 587)):
        monkeypatch.setattr(config, k, v)
    monkeypatch.setattr(appmod.smtplib, "SMTP", _FakeSMTP)
    appmod.send_email("to@x.gr", "s", "<p>hi</p>", unique_args={"rid": 42})
    msg = email.message_from_string(_FakeSMTP.sent[0])
    assert json.loads(msg["X-SMTPAPI"]) == {"unique_args": {"rid": "42"}}
    appmod.send_email("to@x.gr", "s", "<p>hi</p>")
    assert email.message_from_string(_FakeSMTP.sent[1])["X-SMTPAPI"] is None


def test_bounce_is_stored_with_its_reason(app):
    with app.app_context():
        job, (a, b) = _job("a@x.gr", "b@x.gr")
        n = appmod._apply_sendgrid_events([
            {"event": "bounce", "email": "A@x.gr", "rid": str(a.id), "reason": "550 5.1.1 no such user", "timestamp": 1760000000},
            {"event": "delivered", "email": "b@x.gr", "rid": str(b.id), "timestamp": 1760000001},
            {"event": "open", "email": "b@x.gr", "rid": str(b.id)},   # not a delivery outcome: ignored
        ])
        assert n == 2
        db.session.refresh(a), db.session.refresh(b)
        assert (a.delivery, a.delivery_detail) == ("bounce", "550 5.1.1 no such user")
        assert b.delivery == "delivered" and a.delivery_at is not None
        d = appmod._mass_email_job_dict(job, with_failures=True)
        assert d["bounced"] == 1 and d["delivered"] == 1
        assert d["bounces"] == [{"email": "a@x.gr", "kind": "bounce", "reason": "550 5.1.1 no such user"}]


def test_order_of_events_does_not_downgrade(app):
    with app.app_context():
        _, (a,) = _job("a@x.gr")
        ev = lambda name: {"event": name, "email": "a@x.gr", "rid": str(a.id)}
        appmod._apply_sendgrid_events([ev("delivered")])
        appmod._apply_sendgrid_events([ev("deferred")])           # late temporary delay must not hide the delivery
        db.session.refresh(a)
        assert a.delivery == "delivered"
        appmod._apply_sendgrid_events([ev("bounce")])             # an asynchronous bounce after "delivered" wins
        db.session.refresh(a)
        assert a.delivery == "bounce"


def test_unmatched_events_change_nothing(app):
    with app.app_context():
        _, (a,) = _job("a@x.gr")
        n = appmod._apply_sendgrid_events([
            {"event": "bounce", "email": "someone-else@x.gr", "rid": str(a.id)},   # address does not match the row
            {"event": "bounce", "email": "a@x.gr", "rid": "99999"},                # no such row
            {"event": "bounce", "email": "a@x.gr"},                                # no rid (not ours)
            "garbage", None,
        ])
        assert n == 0
        db.session.refresh(a)
        assert a.delivery is None


def test_webhook_needs_the_secret(app, monkeypatch):
    c = _client(app)
    monkeypatch.setattr(config, "SENDGRID_EVENT_SECRET", "")
    assert c.post("/api/email-sync/sendgrid-events/anything", json=[]).status_code == 404
    monkeypatch.setattr(config, "SENDGRID_EVENT_SECRET", "s3cret")
    assert c.post("/api/email-sync/sendgrid-events/wrong", json=[]).status_code == 404
    assert c.post("/api/email-sync/sendgrid-events/s3cret", json={"not": "a list"}).status_code == 400
    with app.app_context():
        _, (a,) = _job("a@x.gr")
        rid = a.id
    r = c.post("/api/email-sync/sendgrid-events/s3cret", json=[{"event": "dropped", "email": "a@x.gr", "rid": rid, "reason": "Bounced Address"}])
    assert r.status_code == 200 and r.get_json()["updated"] == 1


def test_tracking_info_is_superadmin_only(app, monkeypatch):
    monkeypatch.setattr(config, "SENDGRID_EVENT_SECRET", "s3cret")
    c = _client(app, superadmin=False)
    assert c.get("/api/admin/mass-email/delivery-tracking").status_code == 403


def test_tracking_info_gives_the_url(app, monkeypatch):
    c = _client(app)
    monkeypatch.setattr(config, "SENDGRID_EVENT_SECRET", "")
    assert c.get("/api/admin/mass-email/delivery-tracking").get_json() == {"configured": False, "url": None}
    monkeypatch.setattr(config, "SENDGRID_EVENT_SECRET", "s3cret")
    d = c.get("/api/admin/mass-email/delivery-tracking").get_json()
    assert d["configured"] and d["url"].endswith("/api/email-sync/sendgrid-events/s3cret")
    assert d["url"].startswith("https://")   # never the request's own (http behind the gateway) scheme
