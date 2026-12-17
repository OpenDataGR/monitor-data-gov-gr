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
