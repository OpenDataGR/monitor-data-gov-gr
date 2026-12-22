import os
import sys
import re
import json
import unicodedata
from zoneinfo import ZoneInfo
from pathlib import Path
from dotenv import load_dotenv
load_dotenv(Path(__file__).parent / ".env")
import time
import threading
import queue
import multiprocessing
import redis
import requests
import smtplib
import contacts_sync
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email import policy as email_policy
from email.parser import Parser as EmailParser
from email.utils import parseaddr, getaddresses, formataddr
from html import unescape as html_unescape
from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import io
import secrets
import hashlib
from collections import OrderedDict
from html import escape as _html_escape
from urllib.parse import urlparse, quote, parse_qs
from flask import Flask, render_template, jsonify, request as freq, session, redirect, url_for, send_file, Response, g
from flask_compress import Compress
from flask_wtf import CSRFProtect
from flask_session import Session as _FlaskSession
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import generate_password_hash, check_password_hash
from models import db, HealthCheck, PortalSnapshot, Communication, CommunicationContact, Case, OrgContact, DatasetGrowthCache, OrgsCache, GeoDatasetsCache, HvdCheckCache, HvdCheckStatus, HvdDatasetCheckCache, DcatApCheckCache, DcatApCheckStatus, DcatApDatasetCheckCache, GeoDcatCheckCache, GeoDcatCheckStatus, GeoDcatDatasetCheckCache, MqaCache, MqaSnapshot, MqaViolationSummary, OrgClassification, OrgSnapshot, ORG_CATEGORIES, User, PasswordResetToken, WebAuthnCredential, MassEmailLog, MassEmailJob, MassEmailRecipient, ScopedCheckJob, InboundEmail, InboundEmailCommunication, UnmatchedEmailContact, ExcludedEmailAddress, InboundListenAddress, ApiToken, AppSetting
import rdflib
import pyshacl
import config
import keycloak_auth
import decisions_overview
import api_docs_data
from webauthn import (
    generate_registration_options, verify_registration_response,
    generate_authentication_options, verify_authentication_response,
    base64url_to_bytes,
)
from webauthn.helpers import bytes_to_base64url, options_to_json_dict
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria, ResidentKeyRequirement,
    UserVerificationRequirement, PublicKeyCredentialDescriptor,
)

app = Flask(__name__)


@app.context_processor
def _inject_current_year():
    return {"current_year": datetime.now(timezone.utc).year}
_db_url = config.DATABASE_URL or f"sqlite:///{Path(__file__).parent / 'instance' / 'dashboard.db'}"
if _db_url.startswith("postgres://"):  # normalize legacy Heroku-style prefix
    _db_url = _db_url.replace("postgres://", "postgresql://", 1)
app.config["SQLALCHEMY_DATABASE_URI"] = _db_url
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
# Sized against production's actual Postgres max_connections (100, 3 reserved
# for superuser -- 97 usable). 7 long-lived processes now share that budget:
# 6 gunicorn workers (-w 6) + background_worker.py's own main process --
# spawned SHACL-check pool workers hold zero DB connections (see
# _is_main_process gating above), so they don't factor in. 4 + 6 = 10 per
# process x 7 = 70 max, comfortably under 97 with headroom for psql/admin/
# anything else on the same instance. Harmless for local SQLite dev too.
app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"pool_size": 4, "max_overflow": 6}
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=14)  # absolute cap; see also the idle timeout in require_login
# Werkzeug 2.3+ caps any individual non-file multipart form field at 500KB
# (MAX_FORM_MEMORY_SIZE, a CVE-2023-46136 mitigation) and raises a 413 past
# that -- invisible to nginx's own access/error logs since Flask itself
# generates the response. SendGrid's Inbound Parse posts the raw forwarded
# email as a plain "email" form field (no filename=, so it doesn't count as
# a file part) via email_inbound_webhook() below; a real forwarded thread
# with an embedded signature image clears 500KB easily. 20MB matches nginx's
# own client_max_body_size headroom in deploy/nginx-monitor.conf.
app.config["MAX_FORM_MEMORY_SIZE"] = 20 * 1024 * 1024
# Flask's default cookie name ("session") is shared by countless other Flask
# apps -- on a WAF policy associated with 21+ sites (ours included), an
# exclusion scoped to "a cookie named session" would silently weaken SQLi
# inspection for every other app's same-named cookie too, not just this one.
# A unique name lets any future WAF exclusion target only this app's cookie.
app.config["SESSION_COOKIE_NAME"] = "monitor_session"
if not config.FLASK_SECRET_KEY:
    # Falling back silently would mean a misconfigured production deploy
    # signs sessions with a key that's sitting in plain sight in this file --
    # anyone could forge session["is_admin"] = True. This also gates
    # SESSION_COOKIE_SECURE/SESSION_COOKIE_SAMESITE below, so a missing key
    # quietly weakens several things at once. Warn loudly (stderr -> gunicorn
    # -> journalctl) rather than fail the process, since local dev relies on
    # this fallback and has no env file at all.
    print("WARNING: FLASK_SECRET_KEY is not set -- falling back to an insecure, "
          "hardcoded dev key. This must never happen in production.", file=sys.stderr)
app.secret_key = config.FLASK_SECRET_KEY or "insecure-dev-secret-key-change-me"
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

# Static assets are cache-busted with ?v={{ build_date }} in templates, so a
# year-long cache is safe -- a new deploy changes the URL, not the response.
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 31536000
# Gzip everything (HTML/JSON/JS/CSS) -- app.js alone is ~370KB unminified and
# the contacts/communications/organizations endpoints return large JSON arrays.
app.config["COMPRESS_MIMETYPES"] = [
    "text/html", "text/css", "text/javascript", "application/javascript",
    "application/json",
]
Compress(app)

# CSRF tokens are tied to the session and don't need their own separate
# expiry -- PERMANENT_SESSION_LIFETIME (14 days) already governs how long a
# session (and the token in it) stays valid. Without this, Flask-WTF's own
# default (1 hour) would 400 a perfectly normal session that's just been
# open in a browser tab for a while.
app.config["WTF_CSRF_TIME_LIMIT"] = None
# Checked explicitly in require_login() instead of automatically on every
# request -- that's what lets a Bearer-token-authenticated request skip the
# check entirely while a cookie-session request still gets exactly the same
# enforcement it always had (require_login() calls csrf.protect() itself
# for every non-token-authenticated request, public pre-login pages
# included -- see that function for the full reasoning).
app.config["WTF_CSRF_CHECK_DEFAULT"] = False
csrf = CSRFProtect(app)

# Production-only cookie hardening, gated on a real FLASK_SECRET_KEY being set
# (local dev never sets one, so this leaves local behavior untouched).
# SESSION_COOKIE_PATH is derived from PUBLIC_BASE_URL's path rather than
# hardcoded to "/" so this keeps working if the app is ever mounted at a
# subpath again, as it was on the old shared experiments.data.gov.gr host --
# there, Flask had no idea it was mounted at a subpath, so the session cookie
# defaulted to Path=/ (the whole shared domain) and mixed with cookie bloat
# from every other app on it, occasionally tripping a proxy's Cookie-header
# size limit as a 403. On monitor.data.gov.gr's own domain root, PUBLIC_BASE_URL
# has no path and this just resolves to "/".
if config.FLASK_SECRET_KEY:
    app.config["SESSION_COOKIE_PATH"] = urlparse(config.PUBLIC_BASE_URL).path or "/"
    app.config["SESSION_COOKIE_SECURE"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

# Server-side sessions (Redis-backed) instead of Flask's default signed
# cookie, which puts the entire serialized session payload in the cookie
# itself. That payload is exactly what tripped Azure WAF's SQLi-family
# rules (942210, previously 942450 -- see deploy/README.md's
# "403-until-cookie-clear" section): a compressed/signed blob whose bytes
# occasionally spell a substring like "or"/"and"/"between" purely by
# coincidence, and the more the app stashes in session[...] over time, the
# more bytes there are for that to happen in. Excluding one WAF rule at a
# time after each new false positive doesn't fix that; this does, because
# the cookie becomes a small fixed-size random ID (unrelated to how much
# session data exists) instead of the data itself.
# Only enabled when Redis is actually configured (production) -- local dev
# has no Redis and falls back to Flask's default cookie session unchanged.
# Note this makes Redis a hard dependency for staying logged in: if Redis
# is unreachable, session reads/writes fail outright rather than silently
# degrading (unlike _SharedCache's read-through-cache pattern elsewhere in
# this file), same tradeoff as RATELIMIT_STORAGE_URI already accepts.
if config.REDIS_URL:
    try:
        _session_redis_client = redis.from_url(config.REDIS_URL)  # raw bytes -- flask_session msgpack-decodes them itself
        _session_redis_client.ping()
        app.config["SESSION_TYPE"] = "redis"
        app.config["SESSION_REDIS"] = _session_redis_client
        app.config["SESSION_KEY_PREFIX"] = "flask_session:"
        app.config["SESSION_PERMANENT"] = True
        # Deprecated in flask-session 0.8 (one-time startup warning, flagged
        # for removal in a future minor release) but still the only guard
        # against an attacker setting an arbitrary chosen session id via a
        # forged cookie (classic session fixation) -- worth the warning
        # until flask-session ships a replacement mechanism.
        app.config["SESSION_USE_SIGNER"] = True
        _FlaskSession(app)
    except Exception as exc:
        print(f"WARNING: could not connect to Redis for server-side sessions, "
              f"falling back to signed-cookie sessions: {exc}", file=sys.stderr)

# storage_uri defaults to flask-limiter's own in-memory store (see
# config.RATELIMIT_STORAGE_URI) if RATELIMIT_STORAGE_URI isn't set -- fine
# for local dev, but production sets it to a shared store so limits are
# enforced across all gunicorn worker processes instead of per-process.
limiter = Limiter(key_func=get_remote_address, app=app, default_limits=["200 per minute"],
                   storage_uri=config.RATELIMIT_STORAGE_URI)

db.init_app(app)

_redis_conn = None
_redis_conn_attempted = False


def _redis_client():
    """Lazily constructed, shared client for config.REDIS_URL. Returns None
    if it's unset, which is what lets _SharedCache fall back to a plain
    per-process dict -- local dev needs no Redis at all."""
    global _redis_conn, _redis_conn_attempted
    if not _redis_conn_attempted:
        _redis_conn_attempted = True
        if config.REDIS_URL:
            _redis_conn = redis.from_url(config.REDIS_URL, decode_responses=True)
    return _redis_conn


class _SharedCache:
    """Dict-like cache backed by Redis (config.REDIS_URL) so all 4 gunicorn
    workers -- and background_worker.py, which is the only process that
    actually refreshes most of these now -- see one consistent, shared value
    instead of each process's own private in-memory copy going stale the
    moment any other process updates it. That staleness was real: these
    caches are only warmed from the DB once, at each process's own startup,
    so a gunicorn worker that never independently refreshes one (true for
    _dataset_growth_cache/_geo_datasets_cache since the background split)
    would otherwise keep serving whatever it had at boot indefinitely.

    Falls back to a plain per-process dict if Redis is unconfigured
    (local dev) or errors at read/write time (treated as soft-fail, same as
    everything else in this file that touches an external dependency --
    worse consistency, not a crashed request).
    """
    def __init__(self, name, defaults):
        self._name = f"cache:{name}"
        self._defaults = defaults
        self._local = dict(defaults)

    def __getitem__(self, key):
        if key not in self._defaults:
            raise KeyError(key)
        client = _redis_client()
        if client is not None:
            try:
                raw = client.hget(self._name, key)
                return json.loads(raw) if raw is not None else self._defaults[key]
            except Exception as exc:
                print(f"[{self._name}] Redis read error, falling back to local: {exc}")
        return self._local.get(key, self._defaults[key])

    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default

    def __setitem__(self, key, value):
        if key not in self._defaults:
            raise KeyError(key)
        self._local[key] = value  # kept as the fallback mirror even when Redis is up
        client = _redis_client()
        if client is not None:
            try:
                client.hset(self._name, key, json.dumps(value))
            except Exception as exc:
                print(f"[{self._name}] Redis write error, local-only for now: {exc}")


class _SharedQueryCache:
    """Like _SharedCache, but for a cache keyed by an open-ended set of query
    strings (e.g. one entry per Matomo report+params combination) rather than
    a small fixed set of named fields -- so there's no defaults dict to
    validate keys against.

    Every entry is its own Redis string with a real expiry (SET ... EX). It used to be ONE hash that only
    ever grew (HSET, no field expiry -- the TTL was checked on read, so stale fields stayed forever) and
    each process also kept an unbounded in-memory copy; with date-range keys that change every day, and
    reports of hundreds of KB, Redis reached 194 MB in 66 keys. The in-process dict is now only a small
    bounded fallback for when Redis is absent or erroring."""
    _LOCAL_MAX = 100

    def __init__(self, name):
        self._name = f"cache:{name}"
        self._local: dict = {}
        self._legacy_dropped = False

    def _redis_key(self, key):
        return f"{self._name}:{hashlib.sha1(key.encode('utf-8')).hexdigest()}"

    def get(self, key):
        client = _redis_client()
        if client is not None:
            try:
                raw = client.get(self._redis_key(key))
                return json.loads(raw) if raw is not None else None
            except Exception as exc:
                print(f"[{self._name}] Redis read error, falling back to local: {exc}")
        return self._local.get(key)

    def set(self, key, value, ttl=3600):
        client = _redis_client()
        if client is not None:
            try:
                if not self._legacy_dropped:
                    client.delete(self._name)  # the old never-expiring hash this replaces
                    self._legacy_dropped = True
                client.set(self._redis_key(key), json.dumps(value), ex=ttl)
                return
            except Exception as exc:
                print(f"[{self._name}] Redis write error, local-only for now: {exc}")
        while len(self._local) >= self._LOCAL_MAX:
            self._local.pop(next(iter(self._local)))
        self._local[key] = value


# Used for the HVD/DCAT-AP/GeoDCAT SHACL-validation pools (ProcessPoolExecutor
# below) instead of the default fork start method. background_worker.py is
# multi-threaded by the time a check runs (the background-loop thread is
# already up), and forking a multi-threaded process is unsafe -- if another
# thread holds a lock at the exact instant of fork, the child inherits it
# already-held with no thread that will ever release it, and deadlocks the
# moment it's needed. spawn starts each worker as a clean fresh interpreter
# instead, at the cost of re-importing app.py (and re-parsing the SHACL shape
# graphs) once per worker process -- fine, since pool workers are reused
# across every dataset in a run, not re-spawned per dataset.
_MP_SPAWN_CONTEXT = multiprocessing.get_context("spawn")


def _is_main_process() -> bool:
    """False inside a spawned ProcessPoolExecutor worker (see
    _MP_SPAWN_CONTEXT) -- those re-import this whole module fresh, which
    would otherwise also re-trigger the background-loop/SSE-poller startup
    checks below in every single worker process. Neither actually needs to
    run there: those pools only ever execute the pure _hvd_check_one /
    _dcat_check_one / _geodcat_check_one functions."""
    return multiprocessing.current_process().name == "MainProcess"


if not _is_main_process():
    # A spawned pool worker: let the parent ask for a stack dump on SIGUSR1 (see _ask_worker_where_it_is).
    try:
        import faulthandler
        import signal as _signal
        faulthandler.register(_signal.SIGUSR1, all_threads=True, chain=False)
    except (ImportError, AttributeError, ValueError, OSError):
        pass   # no SIGUSR1 (Windows)


if _is_main_process():
    with app.app_context():
        db.create_all()
        # Inline migrations: add columns that db.create_all() won't add to existing tables
        from sqlalchemy import text, inspect as sa_inspect
        _insp = sa_inspect(db.engine)
        _comm_cols = [c['name'] for c in _insp.get_columns('communications')]
        if 'contact_person' not in _comm_cols:
            db.session.execute(text('ALTER TABLE communications ADD COLUMN contact_person VARCHAR(200)'))
            db.session.commit()
        if 'medium' not in _comm_cols:
            db.session.execute(text('ALTER TABLE communications ADD COLUMN medium VARCHAR(50)'))
            db.session.commit()
        if 'source' not in _comm_cols:
            db.session.execute(text('ALTER TABLE communications ADD COLUMN source VARCHAR(20)'))
            db.session.commit()
        if 'direction' not in _comm_cols:
            db.session.execute(text('ALTER TABLE communications ADD COLUMN direction VARCHAR(10)'))
            db.session.commit()
        if 'email_received_at' not in _comm_cols:
            db.session.execute(text('ALTER TABLE communications ADD COLUMN email_received_at TIMESTAMP'))
            db.session.commit()
            # Backfill every already-auto-captured row from its InboundEmail's
            # own received_at -- these predate this column, so without this
            # they'd show created_at (when the row happened to be inserted,
            # not when the email actually arrived) until someone re-saved them.
            for _c in Communication.query.filter_by(source="email", email_received_at=None).all():
                _link = InboundEmailCommunication.query.filter_by(communication_id=_c.id).first()
                if _link and _link.inbound_email:
                    _c.email_received_at = _link.inbound_email.received_at
            db.session.commit()
        # One-time cleanup, not gated by column existence -- _auto_captured_
        # notes stopped prefixing every auto-captured row's notes with
        # "Auto-captured from inbound email." (redundant with the row's own
        # Auto badge in the UI), but every row logged before this change
        # still has it stored. Cheap (a single indexed-ish filter, bounded
        # to source="email" rows) and idempotent -- a no-op once every row's
        # notes no longer starts with it, safe to run on every startup
        # rather than tracking whether it's already run.
        _ac_prefix = "Auto-captured from inbound email."
        for _c in Communication.query.filter(Communication.source == "email",
                                              Communication.notes.like(f"{_ac_prefix}%")).all():
            if _c.notes == _ac_prefix:
                _c.notes = ""
            elif _c.notes.startswith(_ac_prefix + "\n\n"):
                _c.notes = _c.notes[len(_ac_prefix) + 2:]
        db.session.commit()
        if 'case_id' not in _comm_cols:
            db.session.execute(text('ALTER TABLE communications ADD COLUMN case_id INTEGER'))
            db.session.commit()
            # Backfill: every pre-existing communication becomes its own case
            for _c in Communication.query.filter(Communication.case_id.is_(None)).all():
                _case = Case(
                    org_name=_c.org_name,
                    org_title=_c.org_title,
                    subject=_c.subject,
                    status="Closed" if _c.status == "Uploaded" else "Open",
                    opened_at=_c.created_at,
                    closed_at=_c.created_at if _c.status == "Uploaded" else None,
                    created_at=_c.created_at,
                )
                db.session.add(_case)
                db.session.flush()
                _c.case_id = _case.id
            db.session.commit()
        _case_cols = [c['name'] for c in _insp.get_columns('cases')]
        if 'deadline' not in _case_cols:
            db.session.execute(text('ALTER TABLE cases ADD COLUMN deadline VARCHAR(10)'))
            db.session.commit()
        if 'org_codes' not in _case_cols:
            db.session.execute(text('ALTER TABLE cases ADD COLUMN org_codes TEXT'))
            db.session.commit()
        if 'publisher_type' not in [c['name'] for c in _insp.get_columns('org_classifications')]:
            db.session.execute(text('ALTER TABLE org_classifications ADD COLUMN publisher_type VARCHAR(200)'))
            db.session.commit()
        # Cleanup: a case whose last communication was deleted used to linger forever
        # with zero entries, still counted in the Communications tab's Total/Open/
        # Closed/stale summaries (communications_delete() now deletes the case itself
        # once it goes to zero entries, but this sweeps up any that already went
        # orphaned before that fix). Safe to run on every startup -- matches nothing
        # once existing orphans are gone.
        db.session.execute(text(
            "DELETE FROM cases WHERE id NOT IN (SELECT DISTINCT case_id FROM communications WHERE case_id IS NOT NULL)"
        ))
        db.session.commit()
        _contact_cols = [c['name'] for c in _insp.get_columns('org_contacts')]
        if 'contact_type' not in _contact_cols:
            db.session.execute(text('ALTER TABLE org_contacts ADD COLUMN contact_type VARCHAR(200)'))
            db.session.commit()
        if 'mobile' not in _contact_cols:
            db.session.execute(text('ALTER TABLE org_contacts ADD COLUMN mobile VARCHAR(50)'))
            db.session.commit()
        if 'org_codes' not in _contact_cols:
            db.session.execute(text('ALTER TABLE org_contacts ADD COLUMN org_codes TEXT'))
            db.session.commit()
        if 'created_at' not in _contact_cols:
            db.session.execute(text('ALTER TABLE org_contacts ADD COLUMN created_at TIMESTAMP'))
            db.session.commit()
        # Renamed contact-type value: "Data Officer" -> "Data Governance Officer".
        # Safe to run on every startup — after the first run no row contains the
        # old substring anymore, so the WHERE clause matches nothing.
        db.session.execute(text(
            "UPDATE org_contacts SET contact_type = REPLACE(contact_type, 'Data Officer', 'Data Governance Officer') "
            "WHERE contact_type LIKE '%Data Officer%'"
        ))
        db.session.commit()
        # Renamed contact-type values: "Portal Administrator/Editor/User" -> "Org Administrator/Editor/Member".
        # Same idempotent pattern as above.
        for _old, _new in (
            ("Portal Administrator", "Org Administrator"),
            ("Portal Editor", "Org Editor"),
            ("Portal User", "Org Member"),
        ):
            db.session.execute(text(
                f"UPDATE org_contacts SET contact_type = REPLACE(contact_type, '{_old}', '{_new}') "
                f"WHERE contact_type LIKE '%{_old}%'"
            ))
            db.session.commit()
        if db.engine.dialect.name == 'postgresql':
            try:
                db.session.execute(text('ALTER TABLE org_contacts ALTER COLUMN position TYPE TEXT'))
                db.session.commit()
            except Exception:
                db.session.rollback()
        _user_cols = [c['name'] for c in _insp.get_columns('users')]
        if 'allowed_tabs' not in _user_cols:
            db.session.execute(text('ALTER TABLE users ADD COLUMN allowed_tabs TEXT'))
            db.session.commit()
        if 'last_active_at' not in _user_cols:
            db.session.execute(text('ALTER TABLE users ADD COLUMN last_active_at TIMESTAMP'))
            db.session.commit()
        if 'is_superadmin' not in _user_cols:
            db.session.execute(text('ALTER TABLE users ADD COLUMN is_superadmin BOOLEAN NOT NULL DEFAULT FALSE'))
            db.session.commit()
        if 'ckan_sub' not in _user_cols:
            db.session.execute(text('ALTER TABLE users ADD COLUMN ckan_sub VARCHAR(80)'))
            db.session.execute(text('CREATE UNIQUE INDEX IF NOT EXISTS ix_users_ckan_sub ON users (ckan_sub)'))
            db.session.commit()
        if 'org_scoped' not in _user_cols:
            db.session.execute(text('ALTER TABLE users ADD COLUMN org_scoped BOOLEAN NOT NULL DEFAULT FALSE'))
            db.session.commit()
        if 'ckan_orgs' not in _user_cols:
            db.session.execute(text('ALTER TABLE users ADD COLUMN ckan_orgs TEXT'))
        if 'scope_manual' not in _user_cols:
            db.session.execute(text('ALTER TABLE users ADD COLUMN scope_manual BOOLEAN NOT NULL DEFAULT FALSE'))
            db.session.commit()
        _inbound_cols = [c['name'] for c in _insp.get_columns('inbound_emails')]
        if 'candidate_contact_ids' not in _inbound_cols:
            db.session.execute(text('ALTER TABLE inbound_emails ADD COLUMN candidate_contact_ids TEXT'))
            db.session.commit()
        if 'detected_name' not in _inbound_cols:
            db.session.execute(text('ALTER TABLE inbound_emails ADD COLUMN detected_name VARCHAR(200)'))
            db.session.commit()
        if 'detected_email' not in _inbound_cols:
            db.session.execute(text('ALTER TABLE inbound_emails ADD COLUMN detected_email VARCHAR(320)'))
            db.session.commit()
        if 'revision_count' not in _inbound_cols:
            db.session.execute(text('ALTER TABLE inbound_emails ADD COLUMN revision_count INTEGER NOT NULL DEFAULT 1'))
            db.session.commit()
        if 'matched_contact_ids' not in _inbound_cols:
            db.session.execute(text('ALTER TABLE inbound_emails ADD COLUMN matched_contact_ids TEXT'))
            db.session.commit()
        # data-service counts per quality check on the org-analytics snapshots (2026-11-12)
        _snap_cols = [c['name'] for c in _insp.get_columns('org_snapshots')] if _insp.has_table('org_snapshots') else None
        if _snap_cols is not None:
            for _k in ('hvd', 'dcat', 'geodcat'):
                for _suffix in ('checked', 'conforms'):
                    _col = f'{_k}_services_{_suffix}'
                    if _col not in _snap_cols:
                        db.session.execute(text(f'ALTER TABLE org_snapshots ADD COLUMN {_col} INTEGER NOT NULL DEFAULT 0'))
            db.session.commit()
        # index=True on a model column only creates the index for a table
        # db.create_all() creates fresh -- an already-existing table needs
        # it added by hand here. org_name is filtered on every inbound
        # email now (_resolve_case_for_contacts's Case.org_name.in_(...)
        # runs per email, not just per admin action) and cases.status is
        # filtered alongside it on that same hot path; communications.
        # org_name backs organization_detail's exact-match lookup. IF NOT
        # EXISTS makes this a no-op on repeat startups, and on whichever of
        # SQLite/Postgres this deploy is actually running.
        db.session.execute(text('CREATE INDEX IF NOT EXISTS ix_communications_org_name ON communications (org_name)'))
        db.session.execute(text('CREATE INDEX IF NOT EXISTS ix_cases_org_name ON cases (org_name)'))
        db.session.execute(text('CREATE INDEX IF NOT EXISTS ix_cases_status ON cases (status)'))
        db.session.commit()
        # org_slug added to the 3 per-dataset quality-check caches for
        # org-analytics rollups (app._do_build_org_snapshots) -- see
        # HvdDatasetCheckCache.org_slug's comment. Backfilled by _do_run_check
        # on each check type's next scheduled run, not here.
        for _tbl in ('hvd_dataset_check_cache', 'dcat_ap_dataset_check_cache', 'geodcat_dataset_check_cache'):
            _cols = [c['name'] for c in _insp.get_columns(_tbl)]
            if 'org_slug' not in _cols:
                db.session.execute(text(f'ALTER TABLE {_tbl} ADD COLUMN org_slug VARCHAR(200)'))
                db.session.commit()
            db.session.execute(text(f'CREATE INDEX IF NOT EXISTS ix_{_tbl}_org_slug ON {_tbl} (org_slug)'))
            if 'pkg_type' not in _cols:   # package type (dataset / data-service), stamped on every run -- see the model's comment
                db.session.execute(text(f'ALTER TABLE {_tbl} ADD COLUMN pkg_type VARCHAR(30)'))
        db.session.commit()
        if 'block_html' not in [c['name'] for c in _insp.get_columns('mass_email_recipients')]:
            db.session.execute(text('ALTER TABLE mass_email_recipients ADD COLUMN block_html TEXT'))   # per-organization text of a send
            db.session.commit()
        _mer_cols = [c['name'] for c in _insp.get_columns('mass_email_recipients')]
        for _col, _ddl in (('delivery', 'VARCHAR(20)'), ('delivery_detail', 'VARCHAR(300)'), ('delivery_at', 'TIMESTAMP')):
            if _col not in _mer_cols:   # SendGrid delivery events (bounce / delivered ...)
                db.session.execute(text(f'ALTER TABLE mass_email_recipients ADD COLUMN {_col} {_ddl}'))
                db.session.commit()


# ── Auth ──────────────────────────────────────────────────────────────────────

PASSWORD_LINK_VALID_HOURS = 24
_PUBLIC_PATHS = ("/login", "/logout", "/forgot-password", "/set-password", "/robots.txt",
                  "/webauthn/login/begin", "/webauthn/login/complete",
                  "/login/keycloak", "/auth/callback", "/health")
# The inbound-webhook path carries its own secret segment (see EMAIL_INBOUND_SECRET),
# so it's only public -- i.e. reachable at all -- once that secret is configured.
if config.EMAIL_INBOUND_SECRET:
    _PUBLIC_PATHS += (f"/api/email-sync/inbound-webhook/{config.EMAIL_INBOUND_SECRET}",)
# Same for SendGrid's Event Webhook (bounces / delivered), which has its own secret.
if config.SENDGRID_EVENT_SECRET:
    _PUBLIC_PATHS += (f"/api/email-sync/sendgrid-events/{config.SENDGRID_EVENT_SECRET}",)

# Dashboard sidebar tabs, in the order they appear. "overview" is the landing
# tab and is always included so a restricted user is never left with nothing.
ALL_TABS = ["overview", "comms", "contacts", "orgs", "health", "traffic", "datasets", "stats",
            "geo-insights", "temporal-insights", "quality", "org-analytics", "decisions"]


# API path prefixes -> the sidebar tab(s) whose UI legitimately calls them,
# used to enforce allowed_tabs server-side (it used to be UI-only: a
# restricted user's sidebar hid a tab, but nothing stopped them calling its
# API routes directly). Order matters -- more specific prefixes must come
# before broader ones they'd otherwise be shadowed by. A handful of routes
# are genuinely called from more than one tab's UI (shared widgets/detail
# panels); access is granted if the user has ANY of the listed tabs, not
# all of them. Anything not matched here (account/admin/auth routes, static
# files, etc.) has no tab restriction -- being logged in is enough, same as
# before this existed.
_TAB_ROUTE_RULES = [
    ("/api/contacts/summary",      ("orgs", "contacts")),
    ("/api/communications",        ("comms",)),
    ("/api/cases",                 ("comms",)),
    ("/api/inbound-emails",        ("comms",)),
    # New Communication modal's "add contact for this organization" button
    # (offered whenever no existing contact matches the picked org) saves
    # through here -- comms-only users need that too, without granting the
    # rest of /api/contacts (listing, export, id-based edits/delete, which
    # stay contacts-exclusive via the broader rule right below).
    ("/api/contacts/save",         ("contacts", "comms")),
    ("/api/contacts",              ("contacts",)),
    ("/api/portal-members",        ("contacts",)),
    ("/api/portal-user",           ("contacts",)),
    # HRMS public-sector org list -- the canonical org picker/autocomplete
    # data source for creating a communication, adding a contact, AND the
    # Organizations tab's own "All Public Sector" view. Not orgs-exclusive.
    ("/api/public-orgs",           ("orgs", "comms", "contacts")),
    # Catalog org filter dropdown also reads this, not just the Organizations
    # tab -- and org links/badges rendered inside other tabs' own panels
    # (Contacts' user/file panels, a dataset panel opened from Quality, the
    # Geospatial Insights map's marker click) all open the same org panel too.
    ("/api/organizations",         ("orgs", "datasets", "contacts", "quality", "stats", "geo-insights")),
    # loadOverview() -- runs for every user regardless of restriction, since
    # "overview" is always allowed -- also calls health/summary and
    # stats/latest+live for its own summary cards, not just the dedicated
    # Health/Insights tabs. Those three need "overview" too, or a restricted
    # user's own Overview tab breaks.
    ("/api/health/summary",        ("overview", "health")),
    ("/api/health/",               ("health",)),
    ("/api/stats/latest",          ("overview",)),
    ("/api/stats/live",            ("overview",)),
    ("/api/datasets/geo-locations", ("stats", "geo-insights")),
    ("/api/datasets/formats",      ("datasets", "stats")),
    # Same set as the dataset detail panel below -- "related datasets" is
    # part of that same panel, opened from every one of those tabs.
    ("/api/datasets/search",       ("datasets", "orgs", "quality", "traffic", "contacts")),
    # Dataset detail panel -- also opened from Traffic's "top datasets" list
    # and the Contacts user-panel's own Datasets/Activity sections, not just
    # Datasets/Organizations/Quality's own tables.
    ("/api/datasets/",             ("datasets", "orgs", "quality", "traffic", "contacts")),
    ("/api/matomo/live",           ("overview",)),
    ("/api/matomo/today",          ("overview",)),
    # These two back the same dataset detail panel's stats widget/analytics
    # link, not just Traffic's own view of it -- same tab set as
    # /api/datasets/ above, since that's exactly where this panel opens from.
    ("/api/matomo/dataset-stats",     ("datasets", "orgs", "quality", "traffic", "contacts")),
    ("/api/matomo/dataset-analytics", ("datasets", "orgs", "quality", "traffic", "contacts")),
    ("/api/matomo/",               ("traffic",)),
    ("/api/stats/",                ("stats",)),
    ("/api/quality/",              ("quality",)),
    ("/api/org-analytics/",        ("org-analytics",)),
    ("/api/decisions",             ("decisions",)),
]


def _tab_route_check(path, allowed_tabs):
    """None (unrestricted) always passes. Otherwise, find the first matching
    prefix rule and require the user to have at least one of its tabs; a path
    matching no rule is unrestricted (account/admin/auth routes etc.)."""
    if allowed_tabs is None:
        return True
    for prefix, tabs in _TAB_ROUTE_RULES:
        if path.startswith(prefix):
            return any(t in allowed_tabs for t in tabs)
    return True


def _parse_allowed_tabs(raw):
    tabs = [t for t in (raw or "").split(",") if t in ALL_TABS]
    if "overview" not in tabs:
        tabs.insert(0, "overview")
    return tabs


def _effective_allowed_tabs(user: "User"):
    """None means unrestricted (sees every tab) — true for admins and for any
    user who hasn't been given an explicit allow-list."""
    if not user or user.is_admin or not user.allowed_tabs:
        return None
    return _parse_allowed_tabs(user.allowed_tabs)


def _session_allowed_tabs():
    """Same as _effective_allowed_tabs(), but reads is_admin/allowed_tabs from
    the session cache (set at login) instead of hitting the DB on every single
    request -- require_login() calls this on every path. Like is_admin, this
    goes stale if an admin changes the user's tabs mid-session; refreshes on
    next login, same tradeoff the rest of the session cache already makes."""
    if session.get("is_admin") or not session.get("allowed_tabs"):
        return None
    if _session_org_scope() is not None:
        # The fixed set, not the value stored when the user was created: one created before a tab was
        # added to _ORG_SCOPED_TABS must be able to call that tab's (scoped) routes too.
        return _parse_allowed_tabs(_ORG_SCOPED_TABS)
    return _parse_allowed_tabs(session["allowed_tabs"])


# ── Org-scoped users (CKAN org admins who signed in through Keycloak) ──────────
# Such a user sees the stats of their own organizations and NOTHING else. That is
# enforced here, server-side, as a deny-by-default allowlist of API routes (below)
# plus per-route filtering of what an allowed route returns -- not by hiding tabs,
# and independently of allowed_tabs (a superadmin granting such a user an extra
# tab can't widen it).
_ORG_SCOPED_TABS = "overview,orgs,org-analytics,decisions,datasets,quality,traffic,stats,geo-insights"
_SLUG_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")

# (HTTP methods, path regex). Anything else is refused for an org-scoped user.
_ORG_SCOPE_ALLOWED = [
    (("GET",), re.compile(r"^/$")),
    (("GET", "POST"), re.compile(r"^/api/account/")),  # own name/password/passkeys
    (("GET", "POST"), re.compile(r"^/api/tokens(/\d+/revoke)?$")),  # own API tokens (same scope)
    (("GET",), re.compile(r"^/api/org-analytics/(categories|[^/]+/(scorecard|peer-comparison|trend))$")),
    (("GET",), re.compile(r"^/api/datasets/search$")),
    (("GET",), re.compile(r"^/api/datasets/formats$")),
    (("GET",), re.compile(r"^/api/datasets/geo-locations$")),   # scoped: their own geospatial datasets
    (("GET",), re.compile(r"^/api/stats/dataset-growth$")),     # scoped: their own datasets over time
    (("GET",), re.compile(r"^/api/datasets/(?!geo-locations$|formats$|search$)[^/]+$")),
    (("GET",), re.compile(r"^/api/quality/[a-z]+-check(/export|/details)?$")),
    (("GET", "POST"), re.compile(r"^/api/quality/(hvd|dcat|geodcat)-check/mine$")),    # "check all my datasets" (scoped to their organizations)
    (("POST",), re.compile(r"^/api/quality/(hvd|dcat|geodcat)-check/recheck$")),   # re-check one of THEIR datasets (the route verifies the organization)
    (("GET",), re.compile(r"^/api/organizations(/[^/]+)?$")),
    (("GET",), re.compile(r"^/api/organizations/[^/]+/private-datasets$")),   # their own organizations only (the route checks the scope)
    (("POST",), re.compile(r"^/api/organizations/[^/]+/diavgeia-refresh$")),
    (("GET",), re.compile(r"^/api/decisions(/[^/]+)?$")),   # filtered to their own organizations
    (("GET",), re.compile(r"^/api/matomo/(top-datasets|top-downloads|top-api-calls|dataset-stats|dataset-analytics)$")),
]


def _parse_ckan_orgs(raw):
    try:
        slugs = json.loads(raw) if raw else []
    except (TypeError, ValueError):
        return []
    return [s for s in slugs if isinstance(s, str) and _SLUG_RE.match(s)]


def _user_org_scope(user):
    """None = not org-scoped; otherwise the list of CKAN org slugs (possibly empty
    -- which means they see nothing)."""
    if not user or not user.org_scoped:
        return None
    return _parse_ckan_orgs(user.ckan_orgs)


def _session_org_scope():
    """The org slugs the current request is limited to, or None when unrestricted.
    Cached in the session at login like is_admin/allowed_tabs; a session that
    predates the cache is resolved from the DB (fails closed: a scoped user is
    never treated as unrestricted because a key is missing)."""
    if "org_scope" in session:
        return session["org_scope"]
    scope = _user_org_scope(User.query.get(session.get("user_id")))
    session["org_scope"] = scope
    return scope


def _org_in_scope(slug):
    scope = _session_org_scope()
    return scope is None or slug in scope


def _org_scope_route_ok(path, method):
    if _session_org_scope() is None:
        return True
    return any(method in methods and rx.match(path) for methods, rx in _ORG_SCOPE_ALLOWED)


def _scope_fq():
    """Solr fq clause limiting a CKAN package_search to the scoped orgs, or None
    when unrestricted. An empty scope matches nothing."""
    scope = _session_org_scope()
    if scope is None:
        return None
    return "organization:(" + " OR ".join(f'"{s}"' for s in scope) + ")" if scope else "-*:*"


def _send_password_link(user: "User", kind: str = "invite") -> str:
    """Create a fresh single-use token and email the user a set-password link.
    Returns the link too, so callers (e.g. the invite UI) can show/copy it as a
    fallback if the email doesn't arrive."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    token = secrets.token_urlsafe(32)
    db.session.add(PasswordResetToken(
        user_id=user.id, token=token,
        expires_at=now + timedelta(hours=PASSWORD_LINK_VALID_HOURS),
    ))
    db.session.commit()
    link = url_for("set_password", token=token, _external=True)
    if kind == "invite":
        subject = "You've been invited to data.gov.gr Monitor"
        html = (f"<p>You've been invited to the data.gov.gr Monitor dashboard.</p>"
                f"<p><a href=\"{link}\">Click here to set your password</a> "
                f"(link valid for {PASSWORD_LINK_VALID_HOURS} hours).</p>")
    else:
        subject = "Reset your data.gov.gr Monitor password"
        html = (f"<p>Click the link below to reset your password "
                f"(valid for {PASSWORD_LINK_VALID_HOURS} hours):</p>"
                f"<p><a href=\"{link}\">{link}</a></p>"
                f"<p>If you didn't request this, you can ignore this email.</p>")
    try:
        send_email(user.email, subject, html)
    except Exception as exc:
        print(f"[auth] failed to send {kind} email to {user.email}: {exc}")
    return link


def _require_admin():
    if not session.get("is_admin"):
        return jsonify({"error": "Admin access required"}), 403
    return None


def _require_superadmin():
    if not session.get("is_superadmin"):
        return jsonify({"error": "Superadmin access required"}), 403
    return None


def _user_dict_for_viewer(user):
    """Status/last-login/last-active are only meaningful to someone auditing
    the whole user base -- restrict them to superadmins so a plain admin
    can't see when their peers last signed in."""
    d = user.to_dict()
    if not session.get("is_superadmin"):
        d.pop("has_password", None)
        d.pop("has_passkey", None)
        d.pop("last_login_at", None)
        d.pop("last_active_at", None)
    return d


@app.after_request
def _purge_legacy_root_cookie(response):
    # Before the SESSION_COOKIE_PATH fix above, our session cookie was set at
    # Path=/ on the shared experiments.data.gov.gr domain. Changing the config
    # only affects cookies set from here on -- browsers that already had the
    # old Path=/ cookie keep sending it (same name, different path, so it
    # doesn't get overwritten) on top of the new properly-scoped one, still
    # contributing to the oversized combined Cookie header that trips a 403
    # at the proxy. Actively expire the old one so it stops accumulating.
    if config.FLASK_SECRET_KEY and app.config.get("SESSION_COOKIE_PATH", "/") != "/":
        response.set_cookie(
            app.config["SESSION_COOKIE_NAME"], "", expires=0, path="/",
            secure=True, httponly=True, samesite="Lax",
        )
    return response


@app.after_request
def _purge_legacy_session_cookie_name(response):
    # SESSION_COOKIE_NAME was renamed off Flask's default ("session") so a WAF
    # exclusion can target this app's session cookie by its own unique name,
    # without also matching every other Flask app's identically-named
    # "session" cookie on the same shared WAF policy (see git history for the
    # 403-until-cookie-clear incident this fixed). Same accumulation risk as
    # the legacy Path=/ cookie above -- browsers keep sending the old-named
    # cookie forever unless it's actively expired. Safe to remove this once
    # confident every regular user has hit the app at least once since the
    # rename (the 14-day PERMANENT_SESSION_LIFETIME above is a reasonable
    # floor to wait).
    response.set_cookie(
        "session", "", expires=0, path="/",
        secure=bool(config.FLASK_SECRET_KEY), httponly=True, samesite="Lax",
    )
    return response


@app.after_request
def no_cache(response):
    # Prevent caching of dynamic content -- HTML pages and JSON API responses.
    # Without this, a GET with no explicit cache header is fair game for a
    # browser's (or an intermediate proxy's) own heuristic caching, which is
    # how some users kept seeing stale communications/cases even after a
    # background refresh actually ran: the fetch never left the cache to hit
    # the network. Static assets (CSS/JS) are deliberately left alone so they
    # stay cacheable.
    ct = response.content_type or ""
    if ct.startswith("text/html") or ct.startswith("application/json"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
    # This dashboard has no business being in search results — tell every crawler
    # that respects the header to stay out, regardless of how it found a URL.
    response.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    # Defense-in-depth headers -- cheap, no functional cost.
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    # Same signal the cookie hardening above uses for "this is the production
    # deploy" (config.FLASK_SECRET_KEY is only ever unset locally) -- HSTS is
    # meaningless (and browsers ignore it) over plain HTTP local dev anyway,
    # but there's no reason to send it there. No includeSubDomains: left off
    # from the days this was a subpath on the shared experiments.data.gov.gr
    # host, not re-evaluated since -- monitor.data.gov.gr is our own domain now.
    if config.FLASK_SECRET_KEY:
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    return response


@app.route("/robots.txt")
def robots_txt():
    return Response("User-agent: *\nDisallow: /\n", mimetype="text/plain")


LAST_ACTIVE_THROTTLE_MINUTES = 5


def _touch_last_active(user_id):
    """Bump User.last_active_at, but at most once per throttle window per
    session — stashing the last write time in the (signed, client-side)
    session cookie means the throttle check itself never costs a DB read."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    last_write = session.get("_last_active_write")
    if last_write:
        try:
            if (now - datetime.fromisoformat(last_write)).total_seconds() < LAST_ACTIVE_THROTTLE_MINUTES * 60:
                return
        except ValueError:
            pass
    User.query.filter_by(id=user_id).update({"last_active_at": now})
    db.session.commit()
    session["_last_active_write"] = now.isoformat()


IDLE_TIMEOUT_MINUTES = 60


def _session_idle_seconds():
    """Seconds since this session's last request, from a per-request session
    marker (cheap — no DB) separate from the throttled last_active_at write."""
    last_seen = session.get("_last_seen")
    if not last_seen:
        return 0
    try:
        return (datetime.now(timezone.utc).replace(tzinfo=None) - datetime.fromisoformat(last_seen)).total_seconds()
    except ValueError:
        return 0


def _hash_api_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _generate_api_token() -> str:
    return "dgm_" + secrets.token_urlsafe(32)


def _authenticate_api_token():
    """Bearer-token auth for scripted/independent API callers (see
    /api/tokens below) -- returns the matching User and bumps that token's
    last_used_at, or None if there's no usable Authorization header. A
    token carries exactly the permissions of the user who created it,
    nothing separately scoped, so populating `session` from it (see
    require_login()) makes every existing session.get("is_admin")/
    session.get("allowed_tabs") check downstream work unchanged."""
    auth = freq.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        return None
    raw = auth[len("Bearer "):].strip()
    if not raw:
        return None
    token = ApiToken.query.filter_by(token_hash=_hash_api_token(raw), revoked_at=None).first()
    if not token:
        return None
    token.last_used_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.session.commit()
    return token.user


@app.after_request
def _skip_session_cookie_for_token_auth(response):
    """A Bearer-token request populates flask.session (see
    _authenticate_api_token/require_login) purely so downstream permission
    checks work unchanged -- it was never meant to also hand back a
    browser-storable session cookie. Without this, session.modified being
    True (from those writes) would make Flask set one anyway, and per
    SESSION_REFRESH_EACH_REQUEST (Flask's own default, True) it would keep
    being refreshed on every subsequent token-authenticated request even if
    nothing were written -- letting a script's cookie jar end up
    independently authenticated even after the token that created it is
    revoked. Runs after the view (unlike setting this inline in
    require_login), so it also catches a session write the view itself
    might make, not just the ones require_login makes up front."""
    if g.get("api_token_auth"):
        session.permanent = False
        session.modified = False
    return response


@app.before_request
def require_login():
    if freq.path.startswith("/static/"):
        return

    token_user = _authenticate_api_token()
    if token_user:
        # Same session keys a cookie login sets, so everything downstream
        # (is_admin checks, _tab_route_check, etc.) works unchanged -- see
        # _authenticate_api_token's docstring.
        session["user_id"]      = token_user.id
        session["user_name"]    = token_user.name or token_user.email
        session["user_email"]   = token_user.email
        session["is_admin"]     = token_user.is_admin
        session["is_superadmin"] = token_user.is_superadmin
        session["allowed_tabs"] = token_user.allowed_tabs
        session["org_scope"]    = _user_org_scope(token_user)
        g.api_token_auth = True
        _touch_last_active(token_user.id)
        if not _tab_route_check(freq.path, _session_allowed_tabs()) or not _org_scope_route_ok(freq.path, freq.method):
            return jsonify({"error": "Forbidden"}), 403
        # No csrf.protect() here on purpose -- CSRF protection exists to stop
        # a malicious page from silently riding the browser's own cookie
        # into a state-changing request. A Bearer token can't be attached
        # that way (the caller has to know it and set the header itself),
        # so it isn't vulnerable to what CSRF protection defends against.
        return

    # Every other request -- cookie-authenticated or not authenticated at
    # all yet, including the pre-login pages themselves (/login,
    # /forgot-password, etc., all of which submit a real csrf_token field
    # today) -- gets exactly the check Flask-WTF used to run automatically
    # before WTF_CSRF_CHECK_DEFAULT was turned off below. apply_exemptions
    # still honors @csrf.exempt (the inbound-email webhook).
    csrf.protect(apply_exemptions=True)

    if freq.path in _PUBLIC_PATHS:
        return
    user_id = session.get("user_id")
    if user_id:
        if _session_idle_seconds() > IDLE_TIMEOUT_MINUTES * 60:
            session.clear()
            if freq.path.startswith("/api/"):
                return jsonify({"error": "Session expired"}), 401
            return redirect(url_for("login", next=freq.script_root + freq.path))
        session["_last_seen"] = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
        _touch_last_active(user_id)
        if not _tab_route_check(freq.path, _session_allowed_tabs()) or not _org_scope_route_ok(freq.path, freq.method):
            return jsonify({"error": "Forbidden"}), 403
        return
    if freq.path.startswith("/api/"):
        return jsonify({"error": "Unauthorized"}), 401
    return redirect(url_for("login", next=freq.script_root + freq.path))


def _regenerate_session_id():
    """Rotates the session's server-side storage id on login.

    Only meaningful under the Redis-backed server-side session (see the
    SESSION_TYPE setup above) -- the default signed-cookie session has no
    separate id to rotate, so this is a no-op there. Without it, a session
    id an attacker got a victim to adopt beforehand (e.g. by planting a
    cookie via some other flaw) would still be valid to read after the
    victim actually logs in under it -- classic session fixation. The old
    signed-cookie session never had this risk since the whole payload lived
    in the cookie itself, with nothing server-side to fixate.
    """
    regenerate = getattr(app.session_interface, "regenerate", None)
    if regenerate:
        regenerate(session)


@app.route("/login", methods=["GET", "POST"])
@limiter.limit("10 per minute")
def login():
    if session.get("user_id"):
        return redirect(url_for("index"))
    error = None
    if freq.method == "POST":
        if (freq.form.get("hp_check") or "").strip():
            # Honeypot field only a bot would fill in — reject without touching the DB
            return render_template("login.html", error="Incorrect email or password.",
                                    next=freq.args.get("next", ""))
        email = (freq.form.get("email") or "").strip().lower()
        pw    = freq.form.get("password", "")
        user  = User.query.filter_by(email=email).first()
        if user and user.password_hash and check_password_hash(user.password_hash, pw):
            _regenerate_session_id()
            session.permanent      = True
            session["user_id"]    = user.id
            session["user_name"]  = user.name or user.email
            session["user_email"] = user.email
            session["is_admin"]   = user.is_admin
            session["is_superadmin"] = user.is_superadmin
            session["allowed_tabs"] = user.allowed_tabs
            session["org_scope"]    = _user_org_scope(user)
            user.last_login_at = datetime.now(timezone.utc).replace(tzinfo=None)
            db.session.commit()
            return redirect(freq.form.get("next") or url_for("index"))
        error = "Incorrect email or password."
    return render_template("login.html", error=error, next=freq.args.get("next", ""))


def _webauthn_rp_id_and_origin():
    """RP ID/origin derived live from the request rather than fixed config --
    this makes both localhost dev and the prod subpath deployment work
    automatically. RP ID is host-only (no port); origin keeps the port when
    present, since that's what the browser puts in clientDataJSON.

    Scheme is NOT taken from freq.scheme/X-Forwarded-Proto: in production the
    reverse proxy forwards X-Forwarded-Host but not X-Forwarded-Proto, so
    ProxyFix falls back to plain http even though the real request was https,
    which breaks WebAuthn's origin check. This app only ever runs as plain
    HTTP in local dev (localhost/127.0.0.1) and as HTTPS everywhere else, so
    that's a safe, self-contained way to get the scheme right regardless of
    what the proxy does or doesn't forward."""
    host = freq.host.split(":")[0]
    scheme = "http" if host in ("localhost", "127.0.0.1") else "https"
    origin = f"{scheme}://{freq.host}"
    return host, origin


@app.route("/webauthn/login/begin", methods=["POST"])
@limiter.limit("10 per minute")
def webauthn_login_begin():
    rp_id, _ = _webauthn_rp_id_and_origin()
    options = generate_authentication_options(rp_id=rp_id)  # allow_credentials omitted -> discoverable/usernameless
    session["webauthn_auth_challenge"] = options.challenge
    return jsonify(options_to_json_dict(options))


@app.route("/webauthn/login/complete", methods=["POST"])
@limiter.limit("10 per minute")
def webauthn_login_complete():
    challenge = session.pop("webauthn_auth_challenge", None)
    if not challenge:
        return jsonify({"error": "Login session expired, please try again"}), 400
    body = freq.get_json(force=True, silent=True) or {}
    raw_credential = body.get("credential") or {}
    cred_row = WebAuthnCredential.query.filter_by(credential_id=raw_credential.get("id", "")).first()
    if not cred_row:
        return jsonify({"error": "Passkey not recognized"}), 400
    rp_id, origin = _webauthn_rp_id_and_origin()
    try:
        verification = verify_authentication_response(
            credential=raw_credential,
            expected_challenge=challenge,
            expected_rp_id=rp_id,
            expected_origin=origin,
            credential_public_key=cred_row.public_key,
            credential_current_sign_count=cred_row.sign_count,
        )
    except Exception as exc:
        return jsonify({"error": f"Could not verify passkey: {exc}"}), 400

    user = User.query.get(cred_row.user_id)
    if not user:
        return jsonify({"error": "Account no longer exists"}), 400

    cred_row.sign_count = verification.new_sign_count
    cred_row.last_used_at = datetime.now(timezone.utc).replace(tzinfo=None)
    _regenerate_session_id()
    session.permanent      = True
    session["user_id"]    = user.id
    session["user_name"]  = user.name or user.email
    session["user_email"] = user.email
    session["is_admin"]   = user.is_admin
    session["is_superadmin"] = user.is_superadmin
    session["allowed_tabs"] = user.allowed_tabs
    session["org_scope"]    = _user_org_scope(user)
    user.last_login_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.session.commit()
    return jsonify({"ok": True, "redirect": freq.args.get("next") or url_for("index")})


@app.route("/forgot-password", methods=["GET", "POST"])
@limiter.limit("5 per hour")
def forgot_password():
    sent = False
    if freq.method == "POST":
        email = (freq.form.get("email") or "").strip().lower()
        user = User.query.filter_by(email=email).first()
        if user:
            _send_password_link(user, kind="reset")
        sent = True  # always show the same message so we don't leak which emails exist
    return render_template("forgot_password.html", sent=sent)


@app.route("/set-password", methods=["GET", "POST"])
@limiter.limit("20 per hour")
def set_password():
    token_str = freq.values.get("token", "")
    token = PasswordResetToken.query.filter_by(token=token_str).first()
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    valid = bool(token and not token.used_at and token.expires_at > now)
    error = None
    if freq.method == "POST":
        if not valid:
            error = "This link is invalid or has expired."
        else:
            pw1 = freq.form.get("password", "")
            pw2 = freq.form.get("password2", "")
            if len(pw1) < 8:
                error = "Password must be at least 8 characters."
            elif pw1 != pw2:
                error = "Passwords do not match."
            else:
                user = token.user
                user.password_hash = generate_password_hash(pw1)
                user.last_login_at = now
                token.used_at = now
                db.session.commit()
                _regenerate_session_id()
                session.permanent      = True
                session["user_id"]    = user.id
                session["user_name"]  = user.name or user.email
                session["user_email"] = user.email
                session["is_admin"]   = user.is_admin
                session["is_superadmin"] = user.is_superadmin
                session["allowed_tabs"] = user.allowed_tabs
                session["org_scope"]    = _user_org_scope(user)
                return redirect(url_for("index"))
    return render_template("set_password.html", valid=valid, error=error, token=token_str)


@app.context_processor
def _inject_keycloak_enabled():
    return {"keycloak_enabled": keycloak_auth.enabled()}


def _safe_next(url):
    """Only same-site relative paths: ``next`` is user-controlled, so an absolute
    or protocol-relative URL would make the login an open redirect."""
    url = url or ""
    return url if url.startswith("/") and not url.startswith("//") and "\\" not in url else ""


@app.route("/login/keycloak")
@limiter.limit("10 per minute")
def login_keycloak():
    if not keycloak_auth.enabled():
        return redirect(url_for("login"))
    try:
        return redirect(keycloak_auth.start(session, _safe_next(freq.args.get("next"))))
    except keycloak_auth.KeycloakError as exc:
        return render_template("login.html", error=str(exc), next="")


def _keycloak_user_for(ident):
    """The CRM User for a verified Keycloak identity, linking or creating one.
    Existing users keep their roles untouched; a new user is a superadmin when
    CKAN says sysadmin, otherwise an org-scoped user who sees only the stats of
    their own CKAN organizations (see _org_scope_route_ok). Every login refreshes
    ckan_orgs from CKAN, so org membership changes apply at the next sign-in."""
    user = User.query.filter_by(ckan_sub=ident.sub).first()
    if not user:
        user = User.query.filter_by(email=ident.email).first()
        if user:
            if not ident.email_verified:
                raise keycloak_auth.KeycloakError(
                    "Your email address is not verified in the login server, so it cannot be linked to the existing account.")
            user.ckan_sub = ident.sub
    if not user:
        user = User(email=ident.email, name=ident.name or ident.username, ckan_sub=ident.sub,
                    is_admin=ident.sysadmin, is_superadmin=ident.sysadmin,
                    org_scoped=not ident.sysadmin,
                    allowed_tabs=None if ident.sysadmin else _ORG_SCOPED_TABS)
        db.session.add(user)
    if not user.scope_manual:   # a superadmin's hand-picked organizations are not CKAN's to overwrite
        user.ckan_orgs = json.dumps(list(ident.organizations))
    db.session.flush()  # a new row has no id until flushed; the session needs it
    return user


# The roles (CKAN capacities) the portal has, as the CRM already knows them (see _PORTAL_ROLE_I18N_KEY in app.js, role_rank below).
# Anything else CKAN reports later is offered too (discovered from the portal-members cache). Not Contacts types.
_PORTAL_ROLES = ("central_admin", "admin", "editor", "dgo", "member")
_SIGNIN_DEFAULT_ROLES = ["admin", "dgo"]


def _signin_role_options():
    seen = {(m.get("capacity") or "").strip().lower() for m in ((_pm_cache["data"] or {}).get("members") or [])}
    extra = sorted(c for c in seen if c and c not in _PORTAL_ROLES and c != "user")
    return list(_PORTAL_ROLES) + extra


def _signin_policy():
    """Which portal roles may sign in with a data.gov.gr account, beyond sysadmins (who always may). Editable by a superadmin
    (/api/admin/signin-policy); missing or unreadable settings fall back to the defaults."""
    try:
        row = db.session.get(AppSetting, "signin_policy")
        raw = json.loads(row.value) if row and row.value else {}
    except Exception:
        return {"roles": list(_SIGNIN_DEFAULT_ROLES)}
    roles = raw.get("roles") if isinstance(raw, dict) else None
    if not isinstance(roles, list):
        return {"roles": list(_SIGNIN_DEFAULT_ROLES)}
    return {"roles": [r for r in roles if isinstance(r, str)]}


def _signin_role_orgs(ckan_username):
    """{role: [CKAN org slugs]} for one CKAN account, from the portal-members cache (the same organization_show data the Contacts tab
    shows: it is what reports a member's role). None while that cache is empty (a fetch is started): the login then fails closed.
    Membership changes apply once the cache refreshes (every 2 hours)."""
    data = _pm_cache["data"]
    if not data:
        if not _pm_cache["loading"]:
            threading.Thread(target=_do_fetch_portal_members, daemon=True).start()
        return None
    out = {}
    for m in data.get("members") or []:
        if m.get("username") == ckan_username and m.get("org_name") and (m.get("state") or "active") == "active":
            out.setdefault((m.get("capacity") or "").strip().lower(), []).append(m["org_name"])
    return out


@app.route("/api/admin/signin-policy", methods=["GET", "POST"])
def signin_policy_api():
    err = _require_superadmin()
    if err:
        return err
    options = _signin_role_options()
    if freq.method == "POST":
        body = freq.get_json(silent=True) or {}
        roles = body.get("roles")
        if not isinstance(roles, list) or any(r not in options for r in roles):
            return jsonify({"error": "roles must be a list of portal roles", "role_options": options}), 400
        value = json.dumps({"roles": sorted(set(roles), key=roles.index)})
        row = db.session.get(AppSetting, "signin_policy") or AppSetting(key="signin_policy")
        row.value, row.updated_by_user_id = value, session.get("user_id")
        row.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.session.add(row)
        db.session.commit()
        app.logger.warning("sign-in policy changed by user %s: %s", session.get("user_id"), value)
    members = (_pm_cache["data"] or {}).get("members") or []
    counts = {}
    for role in options:
        counts[role] = len({m.get("username") for m in members if (m.get("capacity") or "").strip().lower() == role and m.get("org_name")})
    return jsonify({"policy": _signin_policy(), "role_options": options, "role_counts": counts,
                    "members_loaded": bool(_pm_cache["data"])})


@app.route("/api/admin/signin-policy/members")
def signin_policy_members():
    """Who holds a portal role right now: one row per (person, organization), from the portal-members cache. Superadmin only."""
    err = _require_superadmin()
    if err:
        return err
    role = (freq.args.get("role") or "").strip().lower()
    if role not in _signin_role_options():
        return jsonify({"error": "unknown role"}), 400
    data = _pm_cache["data"]
    if not data:
        if not _pm_cache["loading"]:
            threading.Thread(target=_do_fetch_portal_members, daemon=True).start()
        return jsonify({"loading": True, "members": []}), 202
    rows = [{"username": m.get("username") or "", "name": m.get("display_name") or m.get("username") or "",
             "email": m.get("email") or "", "org_name": m.get("org_name") or "", "org_title": m.get("org_title") or m.get("org_name") or "",
             "state": m.get("state") or "active"}
            for m in data.get("members") or []
            if (m.get("capacity") or "").strip().lower() == role and m.get("org_name")]
    rows.sort(key=lambda r: (_search_normalize(r["org_title"]), _search_normalize(r["name"])))
    return jsonify({"role": role, "members": rows, "count": len({r["username"] for r in rows})})


@app.route("/auth/callback")
@limiter.limit("20 per minute")
def keycloak_callback():
    if not keycloak_auth.enabled():
        return redirect(url_for("login"))
    try:
        ident = keycloak_auth.finish(session, freq.args, policy={"roles": _signin_policy()["roles"], "role_orgs": _signin_role_orgs})
        user = _keycloak_user_for(ident)
    except keycloak_auth.KeycloakError as exc:
        db.session.rollback()
        return render_template("login.html", error=str(exc), next="")
    _regenerate_session_id()
    session.permanent      = True
    session["user_id"]    = user.id
    session["user_name"]  = user.name or user.email
    session["user_email"] = user.email
    session["is_admin"]   = user.is_admin
    session["is_superadmin"] = user.is_superadmin
    session["allowed_tabs"] = user.allowed_tabs
    session["org_scope"]    = _user_org_scope(user)
    session["kc_id_token"] = ident.id_token
    user.last_login_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.session.commit()
    return redirect(_safe_next(ident.next_url) or url_for("index"))


@app.route("/logout")
def logout():
    id_token = session.get("kc_id_token", "")
    session.clear()
    if id_token and keycloak_auth.enabled():
        end_url = keycloak_auth.logout_url(id_token)
        if end_url:
            return redirect(end_url)
    return redirect(url_for("login"))


@app.route("/admin/users")
def admin_users_page():
    if not session.get("is_admin"):
        return redirect(url_for("index"))
    inbound_webhook_url = (
        freq.url_root.rstrip("/") + url_for("email_inbound_webhook", secret=config.EMAIL_INBOUND_SECRET)
        if config.EMAIL_INBOUND_SECRET else None
    )
    return render_template("admin_users.html", current_user_id=session.get("user_id"),
                           current_user_is_superadmin=session.get("is_superadmin", False),
                           user_name=session.get("user_name"),
                           inbound_webhook_url=inbound_webhook_url,
                           build_date=_build_date(), git_sha=_BUILD_SHA)


# ── API docs & testing console ───────────────────────────────────────────────
# Any logged-in user can open these -- same permission as every other
# non-admin-gated tab. No new privilege is exposed: the console just fires
# fetch() calls with the browser's own session cookie, which the user could
# already do from devtools. An admin-only *route* still 403s a non-admin who
# tries it through the console, exactly as it would from the real dashboard.

@app.route("/api-docs")
def api_docs_page():
    return render_template("api_docs.html", user_name=session.get("user_name"),
                           is_admin=session.get("is_admin", False), build_date=_build_date())


@app.route("/api-console")
def api_console_page():
    return render_template("api_console.html", user_name=session.get("user_name"),
                           is_admin=session.get("is_admin", False), build_date=_build_date())


@app.route("/api/_meta/routes")
def api_meta_routes():
    return jsonify({"categories": api_docs_data.build_route_meta(app.url_map)})


@app.route("/api/tokens", methods=["GET"])
def api_tokens_list():
    """Every user manages only their own tokens -- there's no admin view of
    other users' tokens, same as no one else can see your password."""
    tokens = (ApiToken.query.filter_by(user_id=session["user_id"])
              .order_by(ApiToken.created_at.desc()).all())
    return jsonify([t.to_dict() for t in tokens])


@app.route("/api/tokens", methods=["POST"])
def api_tokens_create():
    body = _decode_payload()
    label = (body.get("label") or "").strip()
    if not label:
        return jsonify({"error": "label is required"}), 400
    raw = _generate_api_token()
    token = ApiToken(user_id=session["user_id"], token_hash=_hash_api_token(raw), label=label)
    db.session.add(token)
    db.session.commit()
    d = token.to_dict()
    d["token"] = raw  # only ever returned here -- the hash can't be reversed afterward
    return jsonify(d), 201


@app.route("/api/tokens/<int:token_id>/revoke", methods=["POST"])
def api_tokens_revoke(token_id):
    token = ApiToken.query.filter_by(id=token_id, user_id=session["user_id"]).first_or_404()
    token.revoked_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.session.commit()
    return jsonify({"ok": True})


def _clean_allowed_tabs(restricted, tabs):
    if not restricted:
        return None  # unrestricted — an empty tab list still means "restricted to Overview only"
    cleaned = [t for t in (tabs or []) if t in ALL_TABS and t != "overview"]
    return ",".join(cleaned) if cleaned else "overview"


@app.route("/api/users", methods=["GET", "POST"])
@limiter.limit("20 per hour", methods=["POST"])
def users_collection():
    err = _require_admin()
    if err:
        return err
    if freq.method == "POST":
        body = _decode_payload()
        email = (body.get("email") or "").strip().lower()
        name  = (body.get("name") or "").strip()
        if not email or "@" not in email:
            return jsonify({"error": "A valid email is required"}), 400
        user = User.query.filter_by(email=email).first()
        if not user:
            is_admin = bool(body.get("is_admin"))
            user = User(email=email, name=name or None, is_admin=is_admin)
            if not is_admin:
                user.allowed_tabs = _clean_allowed_tabs(body.get("restricted"), body.get("tabs"))
            db.session.add(user)
            db.session.commit()
        elif name and not user.name:
            user.name = name
            db.session.commit()
        link = _send_password_link(user, kind="invite")
        return jsonify({"ok": True, "user": _user_dict_for_viewer(user), "invite_link": link}), 201
    return jsonify([_user_dict_for_viewer(u) for u in User.query.order_by(User.created_at).all()])


@app.route("/api/users/<int:user_id>/resend-invite", methods=["POST"])
@limiter.limit("20 per hour")
def users_resend_invite(user_id):
    err = _require_admin()
    if err:
        return err
    user = User.query.get_or_404(user_id)
    link = _send_password_link(user, kind="invite" if not user.password_hash else "reset")
    return jsonify({"ok": True, "invite_link": link})


@app.route("/api/users/<int:user_id>/toggle-admin", methods=["POST"])
def users_toggle_admin(user_id):
    err = _require_superadmin()
    if err:
        return err
    if user_id == session.get("user_id"):
        return jsonify({"error": "You cannot change your own admin status"}), 400
    user = User.query.get_or_404(user_id)
    if user.is_superadmin:
        return jsonify({"error": "Superadmin status can only be changed by editing the database directly"}), 400
    user.is_admin = not user.is_admin
    db.session.commit()
    return jsonify({"ok": True, "user": _user_dict_for_viewer(user)})


@app.route("/api/users/<int:user_id>/tabs", methods=["POST"])
def users_set_tabs(user_id):
    err = _require_admin()
    if err:
        return err
    user = User.query.get_or_404(user_id)
    body = _decode_payload()
    user.allowed_tabs = _clean_allowed_tabs(body.get("restricted"), body.get("tabs"))
    db.session.commit()
    return jsonify({"ok": True, "user": _user_dict_for_viewer(user)})


@app.route("/api/users/<int:user_id>/scope", methods=["POST"])
def users_set_scope(user_id):
    """Superadmin: limit a (non-admin) user to the stats of the given CKAN organizations, or lift the limit. The limit is
    enforced server-side exactly like a Keycloak org admin's (see _org_scope_route_ok) and is cached in the session at sign-in,
    so it applies at the user's NEXT sign-in -- same as tab access. Hand-picked organizations are never overwritten by CKAN's
    list at a later Keycloak login (`scope_manual`)."""
    err = _require_superadmin()
    if err:
        return err
    if user_id == session.get("user_id"):
        return jsonify({"error": "You cannot change your own scope"}), 400
    user = User.query.get_or_404(user_id)
    if user.is_superadmin:
        return jsonify({"error": "A superadmin can never be limited to organizations"}), 400
    body = _decode_payload()
    if not body.get("org_scoped"):
        if user.scope_manual:
            user.ckan_orgs = None   # the hand-picked list goes with the limit; a Keycloak-created user's own list stays
        user.org_scoped = False
        user.scope_manual = False
        db.session.commit()
        return jsonify({"ok": True, "user": _user_dict_for_viewer(user)})
    if user.is_admin:
        return jsonify({"error": "An admin cannot be limited to organizations -- remove their admin role first"}), 400
    orgs = body.get("orgs")
    if not isinstance(orgs, list):
        return jsonify({"error": "orgs must be a list of organization slugs"}), 400
    slugs = sorted({s for s in orgs if isinstance(s, str) and _SLUG_RE.match(s)})
    if not slugs or len(slugs) != len({s for s in orgs if isinstance(s, str)}):
        return jsonify({"error": "Pick at least one organization (valid slugs only)"}), 400
    user.org_scoped = True
    user.scope_manual = True
    user.ckan_orgs = json.dumps(slugs)
    db.session.commit()
    return jsonify({"ok": True, "user": _user_dict_for_viewer(user)})


@app.route("/api/users/<int:user_id>/delete", methods=["POST"])
def users_delete(user_id):
    err = _require_superadmin()
    if err:
        return err
    if user_id == session.get("user_id"):
        return jsonify({"error": "You cannot delete your own account"}), 400
    user = User.query.get_or_404(user_id)
    if user.is_superadmin:
        return jsonify({"error": "Superadmin accounts cannot be deleted"}), 400
    db.session.delete(user)
    db.session.commit()
    return jsonify({"ok": True})


@app.route("/api/account/change-password", methods=["POST"])
@limiter.limit("10 per hour")
def change_password():
    user = User.query.get(session.get("user_id"))
    if not user:
        return jsonify({"error": "Unauthorized"}), 401
    body = _decode_payload()
    current  = body.get("current_password", "")
    new_pw   = body.get("new_password", "")
    new_pw2  = body.get("new_password2", "")
    if not user.password_hash or not check_password_hash(user.password_hash, current):
        return jsonify({"error": "Current password is incorrect"}), 403
    if len(new_pw) < 8:
        return jsonify({"error": "New password must be at least 8 characters"}), 400
    if new_pw != new_pw2:
        return jsonify({"error": "New passwords do not match"}), 400
    user.password_hash = generate_password_hash(new_pw)
    db.session.commit()
    return jsonify({"ok": True})


@app.route("/api/account/update-name", methods=["POST"])
def update_name():
    user = User.query.get(session.get("user_id"))
    if not user:
        return jsonify({"error": "Unauthorized"}), 401
    body = _decode_payload()
    name = (body.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Name is required"}), 400
    user.name = name
    db.session.commit()
    session["user_name"] = user.name
    return jsonify({"ok": True, "name": user.name})


@app.route("/api/account/passkeys", methods=["GET"])
def passkeys_list():
    user = User.query.get(session.get("user_id"))
    if not user:
        return jsonify({"error": "Unauthorized"}), 401
    creds = WebAuthnCredential.query.filter_by(user_id=user.id).order_by(WebAuthnCredential.created_at).all()
    return jsonify([c.to_dict() for c in creds])


@app.route("/api/account/passkeys/register/begin", methods=["POST"])
def passkeys_register_begin():
    user = User.query.get(session.get("user_id"))
    if not user:
        return jsonify({"error": "Unauthorized"}), 401
    rp_id, _ = _webauthn_rp_id_and_origin()
    existing = WebAuthnCredential.query.filter_by(user_id=user.id).all()
    options = generate_registration_options(
        rp_id=rp_id,
        rp_name="data.gov.gr Monitor",
        user_id=str(user.id).encode("utf-8"),
        user_name=user.email,
        user_display_name=user.name or user.email,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.PREFERRED,
        ),
        exclude_credentials=[
            PublicKeyCredentialDescriptor(id=base64url_to_bytes(c.credential_id))
            for c in existing
        ],
    )
    session["webauthn_reg_challenge"] = options.challenge
    return jsonify(options_to_json_dict(options))


@app.route("/api/account/passkeys/register/complete", methods=["POST"])
def passkeys_register_complete():
    user = User.query.get(session.get("user_id"))
    if not user:
        return jsonify({"error": "Unauthorized"}), 401
    challenge = session.pop("webauthn_reg_challenge", None)
    if not challenge:
        return jsonify({"error": "Registration session expired, please try again"}), 400
    body = _decode_payload()
    nickname = (body.get("nickname") or "").strip()[:100] or "Passkey"
    credential = body.get("credential") or {}
    rp_id, origin = _webauthn_rp_id_and_origin()
    try:
        verification = verify_registration_response(
            credential=credential,
            expected_challenge=challenge,
            expected_rp_id=rp_id,
            expected_origin=origin,
        )
    except Exception as exc:
        return jsonify({"error": f"Could not verify passkey: {exc}"}), 400
    cred = WebAuthnCredential(
        user_id=user.id,
        credential_id=bytes_to_base64url(verification.credential_id),
        public_key=verification.credential_public_key,
        sign_count=verification.sign_count,
        transports=",".join(credential.get("response", {}).get("transports") or []) or None,
        nickname=nickname,
    )
    db.session.add(cred)
    db.session.commit()
    return jsonify({"ok": True, "passkey": cred.to_dict()})


@app.route("/api/account/passkeys/<int:cred_id>/delete", methods=["POST"])
def passkeys_delete(cred_id):
    user = User.query.get(session.get("user_id"))
    if not user:
        return jsonify({"error": "Unauthorized"}), 401
    cred = WebAuthnCredential.query.filter_by(id=cred_id, user_id=user.id).first()
    if not cred:
        return jsonify({"error": "Not found"}), 404
    db.session.delete(cred)
    db.session.commit()
    return jsonify({"ok": True})


# ── Helpers ───────────────────────────────────────────────────────────────────

def _api_headers():
    h = {"User-Agent": "DataGovGR-Dashboard/1.0"}
    if config.TOKEN:
        h["Authorization"] = config.TOKEN  # CKAN uses the key directly, no prefix
    return h


def _reply_to_setting() -> str:
    """The Reply-To address for outgoing mail: a superadmin's saved value (AppSetting `email_reply_to`, Mass Email tab) wins over the
    EMAIL_REPLY_TO environment value (the fallback when nothing was ever saved). A saved empty value = no Reply-To header.
    Never raises: mail must still go out when the setting cannot be read (no app context, DB hiccup)."""
    try:
        row = db.session.get(AppSetting, "email_reply_to")
        if row is not None:
            return (row.value or "").strip()
    except Exception:
        pass
    return (getattr(config, "EMAIL_REPLY_TO", "") or "").strip()


def send_email(to: str, subject: str, html: str, text: str = None, unique_args: dict = None) -> None:
    """Send an email via SendGrid's SMTP relay. Raises on failure — callers decide
    whether that should surface to the user or just get logged. `unique_args` (strings) ride along in the X-SMTPAPI header
    and come back in SendGrid's event webhook, which is how a bounce is matched to the recipient row."""
    if not (config.SMTP_USERNAME and config.SMTP_PASSWORD and config.SENDGRID_FROM_EMAIL):
        raise RuntimeError("SMTP is not configured (SMTP_USERNAME / SMTP_PASSWORD / SENDGRID_FROM_EMAIL)")
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"]    = f"{config.SENDGRID_FROM_NAME} <{config.SENDGRID_FROM_EMAIL}>"
    msg["To"]      = to
    reply_to = _reply_to_setting()
    if reply_to:
        msg["Reply-To"] = reply_to
    if unique_args:
        msg["X-SMTPAPI"] = json.dumps({"unique_args": {str(k): str(v) for k, v in unique_args.items()}})
    msg.attach(MIMEText(text or re.sub("<[^<]+?>", "", html), "plain"))
    msg.attach(MIMEText(html, "html"))

    smtp_cls = smtplib.SMTP_SSL if config.SMTP_PORT == 465 else smtplib.SMTP
    with smtp_cls(config.SMTP_SERVER, config.SMTP_PORT, timeout=config.REQUEST_TIMEOUT) as server:
        if config.SMTP_PORT != 465:
            server.starttls()
        server.login(config.SMTP_USERNAME, config.SMTP_PASSWORD)
        server.sendmail(config.SENDGRID_FROM_EMAIL, [to], msg.as_string())


def _check_endpoint(ep: dict) -> dict:
    start = time.time()
    try:
        r = requests.get(ep["url"], timeout=config.REQUEST_TIMEOUT,
                         headers={"User-Agent": "DataGovGR-Dashboard/1.0"},
                         allow_redirects=True)
        ms = (time.time() - start) * 1000
        return {
            "endpoint_name":    ep["name"],
            "endpoint_url":     ep["url"],
            "response_time_ms": round(ms, 2),
            "status_code":      r.status_code,
            "is_up":            r.status_code < 400,
            "error_message":    None,
        }
    except requests.exceptions.Timeout:
        ms = (time.time() - start) * 1000
        return {
            "endpoint_name":    ep["name"],
            "endpoint_url":     ep["url"],
            "response_time_ms": round(ms, 2),
            "status_code":      None,
            "is_up":            False,
            "error_message":    "Timeout",
        }
    except Exception as exc:
        return {
            "endpoint_name":    ep["name"],
            "endpoint_url":     ep["url"],
            "response_time_ms": None,
            "status_code":      None,
            "is_up":            False,
            "error_message":    str(exc)[:500],
        }


def _parse_homepage_stats(text: str) -> dict:
    """Extract portal counters from the data.gov.gr homepage HTML.

    The homepage uses space-separated Greek numbers ("87 121") and Greek labels
    ("Πόροι Δεδομένων", "Σύνολα Δεδομένων", etc.).  Numbers may be separated
    from their label by arbitrary HTML tags, so we allow tag sequences between them.
    """
    results = {}
    # number pattern: digits optionally separated by spaces/nbsp in groups of 3
    num_pat = r'(\d[\d  ]*\d|\d{1,3})'
    tag_gap = r'(?:\s*<[^>]*>)*\s*'
    for keyword, key in [
        ("Σύνολα",    "total_datasets"),
        ("Οργανισμ",  "total_organizations"),
        ("Πόρ",       "total_resources"),
        ("Υπηρεσί",   "total_services"),
    ]:
        # number immediately before the keyword (most common layout)
        m = re.search(num_pat + tag_gap + re.escape(keyword), text)
        if m:
            raw = re.sub(r'[\s ]', '', m.group(1))
            try:
                results[key] = int(raw)
                continue
            except ValueError:
                pass
        # keyword before number (fallback)
        m = re.search(re.escape(keyword) + tag_gap + num_pat, text)
        if m:
            raw = re.sub(r'[\s ]', '', m.group(1))
            try:
                results[key] = int(raw)
            except ValueError:
                pass
    return results


def _fetch_portal_stats() -> dict:
    """Fetch current portal counters.

    Strategy:
    - Scrape homepage first — it is the authoritative source for resources and
      services (Greek labels, space-separated numbers like "87 121").
    - Override datasets and organizations with CKAN API counts (more precise).
    """
    h = {"User-Agent": "DataGovGR-Dashboard/1.0"}
    stats: dict = {}

    # ── 1. Homepage scrape (covers all four counters) ──────────────────────
    try:
        r = requests.get(config.PORTAL_BASE, timeout=config.REQUEST_TIMEOUT, headers=h)
        if r.status_code == 200:
            stats = _parse_homepage_stats(r.text)
    except Exception:
        pass

    # ── 2. API overrides for datasets and organizations ─────────────────────
    for fq, key in [("type:dataset", "total_datasets"), ("type:data-service", "total_services")]:
        try:
            r = requests.get(
                f"{config.PORTAL_BASE}/api/3/action/package_search",
                params={"rows": 0, "fq": fq},
                timeout=config.REQUEST_TIMEOUT, headers=h,
            )
            if r.status_code == 200:
                data = r.json()
                if data.get("success") and data["result"]["count"] > 0:
                    stats[key] = data["result"]["count"]
        except Exception:
            pass

    try:
        r = requests.post(
            f"{config.PORTAL_BASE}/api/3/action/organization_list",
            json={}, timeout=config.REQUEST_TIMEOUT, headers=h,
        )
        if r.status_code == 200:
            data = r.json()
            if data.get("success"):
                stats["total_organizations"] = len(data["result"])
    except Exception:
        pass

    return stats


def run_health_checks():
    with app.app_context():
        for ep in config.ENDPOINTS_TO_MONITOR:
            db.session.add(HealthCheck(**_check_endpoint(ep)))
        stats = _fetch_portal_stats()
        if stats:
            db.session.add(PortalSnapshot(**stats))
        db.session.commit()


_HRMS_CACHE = _SharedCache("hrms", {"data": None, "fetched_at": 0.0})
_HRMS_TTL = 24 * 3600  # refresh once per day

# Canonical contact-type values (norm'd Greek or English → stored value)
# Keys are already accent-stripped lowercase (output of _norm()).
_ROLE_MAP = {
    "διαχειριστης πυλης":       "Org Administrator",
    "διαχειριστης":             "Org Administrator",
    "συντακτης πυλης":          "Org Editor",
    "συντακτης":                "Org Editor",
    "χρηστης πυλης":            "Org Member",
    "χρηστης":                  "Org Member",
    "υπευθυνος δεδομενων":              "Data Governance Officer",
    "υπευθυνος διακυβερνησης δεδομενων": "Data Governance Officer",
    "θεματοφυλακας δεδομενων":          "Data Steward",
    "portal administrator":            "Org Administrator",
    "portal editor":                   "Org Editor",
    "portal user":                     "Org Member",
    "org administrator":               "Org Administrator",
    "org editor":                      "Org Editor",
    "org member":                      "Org Member",
    "data officer":                    "Data Governance Officer",
    "data governance officer":         "Data Governance Officer",
    "data steward":                    "Data Steward",
    "κεντρικος διαχειριστης οργανισμου": "Κεντρικός Διαχειριστής Οργανισμού",
    "κεντρικος διαχειριστης":           "Κεντρικός Διαχειριστής Οργανισμού",
    "org central administrator":       "Κεντρικός Διαχειριστής Οργανισμού",
    "central administrator":           "Κεντρικός Διαχειριστής Οργανισμού",
}


def _fix_tel_mobile(tel: str, mobile: str):
    """Move tel to mobile when the number is a Greek mobile (starts with 69 / +3069 / 003069)."""
    tel    = (tel    or "").strip()
    mobile = (mobile or "").strip()
    digits = re.sub(r"[\s\-\(\)\+]", "", tel)
    if digits.startswith("69") or digits.startswith("306") or digits.startswith("0069"):
        mobile = mobile or tel
        tel = ""
    return tel or None, mobile or None




@app.route("/api/public-orgs")
def public_orgs():
    if _HRMS_CACHE["data"] is None or time.time() - _HRMS_CACHE["fetched_at"] > _HRMS_TTL:
        try:
            r = requests.get(
                "https://hrms.gov.gr/api/public/organizations",
                timeout=15,
                headers={"User-Agent": "DataGovGR-Dashboard/1.0"},
            )
            if r.status_code == 200:
                raw = r.json()
                orgs = raw.get("data", raw) if isinstance(raw, dict) else raw
                _HRMS_CACHE["data"] = sorted(
                    [
                        {"code": o["code"], "label": o["preferredLabel"].strip('"').strip()}
                        for o in orgs
                        if o.get("preferredLabel") and o.get("code")
                    ],
                    key=lambda x: x["label"],
                )
                _HRMS_CACHE["fetched_at"] = time.time()
        except Exception as exc:
            if _HRMS_CACHE["data"] is None:
                return jsonify({"error": str(exc)}), 503
    return jsonify(_HRMS_CACHE["data"])


_ORGS_REFRESH_INTERVAL = 30 * 60  # refresh org cache every 30 minutes
_orgs_cache = _SharedCache("orgs", {"data": None, "fetched_at": None, "enriching": False})

if _is_main_process():
    with app.app_context():
        # Warm the in-memory cache from the DB so a fresh process (e.g. after a deploy)
        # serves last_updated dates immediately instead of showing blanks until a full
        # CKAN re-pagination completes. Skipped in a spawned SHACL-check pool worker --
        # it never reads _orgs_cache, so there's nothing to warm and no reason to hold
        # a DB connection open for it.
        _orgs_row = OrgsCache.query.get(1)
        if _orgs_row:
            _orgs_cache["data"]       = _orgs_row.data()
            _orgs_cache["fetched_at"] = _orgs_row.fetched_at.isoformat()


def _save_orgs_cache(data: list) -> None:
    with app.app_context():
        row = OrgsCache.query.get(1)
        if not row:
            row = OrgsCache(id=1, data_json="[]")
            db.session.add(row)
        row.data_json  = json.dumps(data)
        row.fetched_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.session.commit()


def _fetch_orgs_quick() -> None:
    """Fast path: org list only. Populates cache in ~2-3 s.
    Preserves any last_updated values already in cache so a Refresh
    doesn't wipe dates that background enrichment already filled in."""
    r = requests.post(
        f"{config.PORTAL_BASE}/api/3/action/organization_list",
        json={"all_fields": True, "include_dataset_count": True},
        timeout=config.REQUEST_TIMEOUT,
        headers={"User-Agent": "DataGovGR-Dashboard/1.0"},
    )
    if r.status_code != 200:
        raise RuntimeError(f"organization_list HTTP {r.status_code}")
    data = r.json()
    if not data.get("success"):
        raise RuntimeError(data.get("error", {}).get("message", "CKAN error"))
    existing_dates = {o["name"]: o.get("last_updated") for o in (_orgs_cache.get("data") or [])}
    existing_priv = {o["name"]: o.get("private_count") for o in (_orgs_cache.get("data") or [])}
    existing_pres = {o["name"]: o.get("private_resources") for o in (_orgs_cache.get("data") or [])}
    _orgs_cache["data"] = sorted(
        [
            {
                "name":          o.get("name"),
                "title":         o.get("title") or o.get("name"),
                "package_count": o.get("package_count", 0),
                "private_count": existing_priv.get(o.get("name")),
                "private_resources": existing_pres.get(o.get("name")),
                "last_updated":  existing_dates.get(o.get("name")),
            }
            for o in data["result"]
        ],
        key=lambda o: o["package_count"],
        reverse=True,
    )
    _orgs_cache["fetched_at"] = datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Data-availability decisions ("Απόφαση Διάθεσης Δεδομένων") per organization.
# Two sources, both read-only: the portal's own "decision" packages (exact link
# through owner_org) and Diavgeia (public open-data API; its organizations have
# their own ids, so they are matched to CKAN organizations by normalized title --
# the ones that do not match are kept in _diavgeia_cache["unmatched"]).
# Decisions are only DISPLAYED (they are not quality-checked, see CLAUDE.md).
# ---------------------------------------------------------------------------
_DIAVGEIA_API = "https://diavgeia.gov.gr/luminapi/opendata"
_DIAVGEIA_TYPES = {"\u0391.2", "2.4.7.1"}      # Α.2 and 2.4.7.1 -- how organizations file them
_DIAVGEIA_FROM = datetime(2021, 1, 1)           # law 4727/2020 (open data) came into force
_DIAVGEIA_REFRESH_S = 24 * 3600
_diavgeia_cache = {"fetched": 0.0, "by_org": {}, "unmatched": [], "orgs": {}}


def _is_data_decision_subject(subject) -> bool:
    """A Diavgeia subject that is a data-availability decision: mentions
    availability ('διαθεση/διαθεσης') of data ('δεδομενα/δεδομενων')."""
    n = _norm_org_text(subject)
    return "διαθεσ" in n and "δεδομεν" in n


def _fetch_portal_decisions() -> dict:
    """{org_slug: [decision, ...]} from the portal's package type "decision"."""
    out: dict = {}
    start = 0
    while True:
        r = requests.get(
            f"{config.PORTAL_BASE}/api/3/action/package_search",
            params={"fq": 'type:"decision"', "rows": 500, "start": start,
                    "sort": "metadata_modified desc"},
            timeout=config.REQUEST_TIMEOUT,
            headers={"User-Agent": "DataGovGR-Dashboard/1.0"},
        )
        if r.status_code != 200:
            break
        d = r.json()
        if not d.get("success"):
            break
        results = d["result"]["results"]
        for pkg in results:
            org = pkg.get("organization")
            slug = org.get("name") if isinstance(org, dict) else (org or None)
            if not slug:
                slug = (pkg.get("organization_card") or {}).get("name")
            if not slug:
                continue
            out.setdefault(slug, []).append({
                "title":    pkg.get("title") or pkg.get("name"),
                "url":      f"{config.PORTAL_BASE}/dataset/{pkg.get('name')}",
                "modified": pkg.get("metadata_modified"),
            })
        start += len(results)
        if not results or start >= d["result"].get("count", 0):
            break
    return out


def _diavgeia_get(path: str, params=None):
    r = requests.get(f"{_DIAVGEIA_API}/{path}", params=params, timeout=60,
                     headers={"User-Agent": "DataGovGR-Dashboard/1.0"})
    r.raise_for_status()
    return r.json()


def _diavgeia_windows(today=None):
    """(from, to) 180-day issue-date windows from 2021 to today."""
    today = today or datetime.now()
    out, lo = [], _DIAVGEIA_FROM
    while lo <= today:
        hi = min(lo + timedelta(days=179), today)
        out.append((lo, hi))
        lo = hi + timedelta(days=1)
    return out


def _diavgeia_window_decisions(lo, hi, org_id=None) -> list:
    found, page = [], 0
    while True:
        params = {
            "subject": "\u0394\u03b9\u03ac\u03b8\u03b5\u03c3\u03b7\u03c2 \u0394\u03b5\u03b4\u03bf\u03bc\u03ad\u03bd\u03c9\u03bd",
            "from_issue_date": lo.strftime("%Y-%m-%d"),
            "to_issue_date": hi.strftime("%Y-%m-%d"),
            "from_date": "2020-01-01",
            "size": 100, "page": page,
        }
        if org_id:
            params["org"] = org_id
        rows = _diavgeia_get("search.json", params).get("decisions") or []
        for x in rows:
            ada = x.get("ada")
            if (ada and x.get("decisionTypeId") in _DIAVGEIA_TYPES
                    and _is_data_decision_subject(x.get("subject"))):
                found.append({
                    "ada": ada, "subject": x.get("subject"),
                    "org_id": str(x.get("organizationId")),
                    "issued": x.get("issueDate"),
                    "url": x.get("documentUrl") or f"https://diavgeia.gov.gr/doc/{ada}",
                })
        if len(rows) < 100:
            return found
        page += 1


def _diavgeia_data_decisions(today=None, org_id=None, workers=1) -> list:
    """Every data-availability decision on Diavgeia since 2021 (of one organization
    when org_id is given). The API caps the issue-date range of one query at about
    six months, so walk 180-day windows -- `workers` of them at a time."""
    windows = _diavgeia_windows(today)
    if workers > 1:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=workers) as ex:
            parts = list(ex.map(lambda w: _diavgeia_window_decisions(w[0], w[1], org_id), windows))
    else:
        parts = [_diavgeia_window_decisions(lo, hi, org_id) for lo, hi in windows]
    found, seen = [], set()
    for part in parts:
        for d in part:
            if d["ada"] not in seen:
                seen.add(d["ada"])
                found.append(d)
    return found


# Diavgeia's organization register (~5,400 active bodies): name -> id for every body,
# not only the ones that already have a decision. Fetched at most daily.
_diavgeia_index = {"fetched": 0.0, "by_label": {}, "label_of": {}}


def _diavgeia_org_index() -> dict:
    if time.time() - _diavgeia_index["fetched"] > _DIAVGEIA_REFRESH_S:
        orgs = _diavgeia_get("organizations.json", {"status": "active"}).get("organizations") or []
        _diavgeia_index.update(
            fetched=time.time(),
            by_label={_norm_org_text(o.get("label")): str(o["uid"]) for o in orgs if o.get("uid") and o.get("label")},
            label_of={str(o["uid"]): o.get("label") or "" for o in orgs if o.get("uid")},
        )
    return _diavgeia_index


def _diavgeia_org_label(org_id: str):
    known = _diavgeia_index["label_of"].get(org_id)
    if known:
        return known
    cache = _diavgeia_cache["orgs"]
    if org_id not in cache:
        try:
            cache[org_id] = _diavgeia_get(f"organizations/{org_id}.json").get("label") or ""
        except Exception:
            cache[org_id] = ""
    return cache[org_id]


def _group_diavgeia_by_org(decisions: list, title_to_slug: dict, label_of) -> tuple:
    """-> ({slug: [decision]}, [unmatched decision]). Exact match on the normalized
    organization name; a name that matches no CKAN organization stays unmatched."""
    by_org: dict = {}
    unmatched = []
    for dec in decisions:
        label = label_of(dec["org_id"])
        slug = title_to_slug.get(_norm_org_text(label)) if label else None
        item = {**dec, "org_label": label}
        if slug:
            by_org.setdefault(slug, []).append(item)
        else:
            unmatched.append(item)
    for lst in by_org.values():
        lst.sort(key=lambda x: x.get("issued") or 0, reverse=True)
    return by_org, unmatched


def _refresh_diavgeia(orgs: dict) -> None:
    if time.time() - _diavgeia_cache["fetched"] < _DIAVGEIA_REFRESH_S:
        return
    try:
        _diavgeia_org_index()
    except Exception:
        app.logger.warning("Diavgeia organization register unavailable; labels one by one")
    title_to_slug = {_norm_org_text(o["title"]): slug for slug, o in orgs.items()}
    decisions = _diavgeia_data_decisions()
    by_org, unmatched = _group_diavgeia_by_org(decisions, title_to_slug, _diavgeia_org_label)
    _diavgeia_cache.update(fetched=time.time(), by_org=by_org, unmatched=unmatched)


_DIAVGEIA_ORG_TTL_S = 24 * 3600
_diavgeia_org_busy: set = set()
_diavgeia_org_busy_lock = threading.Lock()


def _diavgeia_id_for_org(org: dict):
    """The org's Diavgeia id: stored on it by the background refresh (which loads the
    ~20 s organization register), else the register if THIS process already has it,
    else the id of a decision already found for it. Never loads the register here."""
    if org.get("diavgeia_id"):
        return org["diavgeia_id"]
    found = _diavgeia_index["by_label"].get(_norm_org_text(org.get("title")))
    if found:
        return found
    for d in org.get("diavgeia") or []:
        if d.get("org_id"):
            return d["org_id"]
    return None


_DIAVGEIA_ORG_MIN_S = 300      # a manual refresh of one organization at most every 5 minutes


def _refresh_org_diavgeia(slug: str, force: bool = False):
    """Look ONE organization up on Diavgeia now (called when its card opens). Answers
    from the org's stored result while it is under 24 h old; one lookup per organization
    at a time. -> (decisions, matched, refreshed)."""
    data = list(_orgs_cache.get("data") or [])
    org = next((o for o in data if o.get("name") == slug), None)
    if org is None:
        return [], False, False
    now = time.time()
    if now - (org.get("diavgeia_checked") or 0) < (_DIAVGEIA_ORG_MIN_S if force else _DIAVGEIA_ORG_TTL_S):
        return org.get("diavgeia") or [], True, False
    with _diavgeia_org_busy_lock:
        if slug in _diavgeia_org_busy:
            return org.get("diavgeia") or [], True, False
        _diavgeia_org_busy.add(slug)
    try:
        org_id = _diavgeia_id_for_org(org)
        if not org_id:
            return org.get("diavgeia") or [], False, False
        label = _diavgeia_org_label(org_id)
        items = [{**d, "org_label": label}
                 for d in _diavgeia_data_decisions(org_id=org_id, workers=4)]
        items.sort(key=lambda x: x.get("issued") or 0, reverse=True)
        data = [dict(o, diavgeia=items, diavgeia_checked=now) if o.get("name") == slug else o
                for o in (_orgs_cache.get("data") or [])]
        _orgs_cache["data"] = data
        _save_orgs_cache(data)
        return items, True, True
    finally:
        with _diavgeia_org_busy_lock:
            _diavgeia_org_busy.discard(slug)


# ---------------------------------------------------------------------------
# Decisions tab: every portal decision with the datasets its CSV tables list, matched
# to what the organization has really published (decisions_overview.py). Built in the
# background (a few hundred read-only portal calls), shared through Redis.
# ---------------------------------------------------------------------------
_decisions_cache = _SharedCache("decisions", {"data": None, "fetched_at": None, "running_since": 0.0})
_DECISIONS_REFRESH_INTERVAL = 6 * 3600
_DECISIONS_MAX_ROWS = 1000


def _ckan_get(action: str, params: dict) -> dict:
    r = requests.get(f"{config.PORTAL_BASE}/api/3/action/{action}", params=params,
                     timeout=config.REQUEST_TIMEOUT, headers={"User-Agent": "DataGovGR-Dashboard/1.0"})
    r.raise_for_status()
    d = r.json()
    if not d.get("success"):
        raise RuntimeError(f"{action}: CKAN error")
    return d["result"]


def _decision_packages() -> list:
    out, start = [], 0
    while True:
        res = _ckan_get("package_search", {"fq": 'type:"decision"', "rows": 200, "start": start,
                                            "sort": "metadata_modified desc"})
        out += res["results"]
        start += len(res["results"])
        if not res["results"] or start >= res["count"]:
            return out


def _published_datasets(org_slug: str) -> list:
    """[{name, title}] of an organization's datasets (not its decisions)."""
    out, start = [], 0
    while True:
        res = _ckan_get("package_search", {"fq": f'organization:"{org_slug}" AND type:"dataset"', "rows": 500,
                                            "start": start, "fl": "name,title"})
        out += [{"name": r.get("name"), "title": r.get("title") or r.get("name")} for r in res["results"]]
        start += len(res["results"])
        if not res["results"] or start >= res["count"]:
            return out


def _build_decisions_overview() -> dict:
    from concurrent.futures import ThreadPoolExecutor
    packages = _decision_packages()
    orgs_by_slug = {o.get("name"): o for o in (_orgs_cache.get("data") or [])}

    def slug_of(p):
        o = p.get("organization")
        return (o.get("name") if isinstance(o, dict) else o) or (p.get("organization_card") or {}).get("name")

    slugs = sorted({slug_of(p) for p in packages if slug_of(p)})
    with ThreadPoolExecutor(max_workers=6) as ex:
        published = dict(zip(slugs, ex.map(lambda sl: _safe(_published_datasets, sl, default=[]), slugs)))

    jobs = []   # (package index, resource)
    for i, p in enumerate(packages):
        for r in p.get("resources") or []:
            if (r.get("format") or "").upper() == "CSV" and r.get("datastore_active"):
                jobs.append((i, r))

    def fetch(job):
        _i, r = job
        return _safe(_ckan_get, "datastore_search", {"resource_id": r["id"], "limit": _DECISIONS_MAX_ROWS}, default=None)

    with ThreadPoolExecutor(max_workers=6) as ex:
        results = list(ex.map(fetch, jobs))

    per_pkg: dict = {}
    for (i, r), res in zip(jobs, results):
        if not res:
            continue
        kind, rows = decisions_overview.parse_listing(res.get("fields") or [], res.get("records") or [])
        per_pkg.setdefault(i, []).append({"resource": r.get("name"), "url": r.get("url"), "kind": kind, "rows": rows,
                                          "total": res.get("total")})

    decisions = []
    for i, p in enumerate(packages):
        slug = slug_of(p)
        tables = per_pkg.get(i, [])
        pub = published.get(slug, [])
        seen, avail_rows = set(), []
        for t in tables:
            if t["kind"] == "available":
                decisions_overview.match_rows(t["rows"], pub)
                for row in t["rows"]:
                    key = decisions_overview.norm(row["title"])
                    if key not in seen:
                        seen.add(key)
                        avail_rows.append(row)
            elif t["kind"] == "unavailable":
                for row in t["rows"]:
                    row["status"] = "withheld"
        counts = decisions_overview.count_statuses(avail_rows)
        decisions.append({
            "name": p.get("name"), "title": p.get("title") or p.get("name"),
            "url": f"{config.PORTAL_BASE}/dataset/{p.get('name')}",
            "org": slug, "org_title": (orgs_by_slug.get(slug) or {}).get("title") or slug,
            "modified": p.get("metadata_modified"), "created": p.get("metadata_created"),
            "files": [{"name": r.get("name"), "format": r.get("format"), "url": r.get("url")} for r in p.get("resources") or []],
            "published_total": len(pub),
            "tables": [{"resource": t["resource"], "url": t["url"], "kind": t["kind"], "rows": t["rows"]}
                       for t in tables if t["kind"] != "other"],
            "has_csv": bool(tables), **counts,
        })
    return {"decisions": decisions}


def _safe(fn, *a, default=None):
    try:
        return fn(*a)
    except Exception as exc:
        app.logger.warning("decisions overview: %s failed: %s", getattr(fn, "__name__", fn), exc)
        return default


def _do_refresh_decisions() -> None:
    _decisions_cache["running_since"] = time.time()
    try:
        data = _build_decisions_overview()
        _decisions_cache["data"] = data
        _decisions_cache["fetched_at"] = datetime.now(timezone.utc).isoformat()
    finally:
        _decisions_cache["running_since"] = 0.0


def _decisions_running() -> bool:
    return time.time() - (_decisions_cache.get("running_since") or 0) < 30 * 60


def _ensure_decisions_overview() -> None:
    """Start a build in the background when nothing is cached yet."""
    if _decisions_cache.get("data") is None and not _decisions_running():
        threading.Thread(target=lambda: _safe(_do_refresh_decisions), daemon=True).start()


def _decisions_for_viewer() -> dict:
    data = _decisions_cache.get("data") or {"decisions": []}
    decs = [d for d in data["decisions"] if _org_in_scope(d.get("org"))]
    orgs = [o for o in (_orgs_cache.get("data") or []) if _org_in_scope(o.get("name"))]
    have = {d["org"] for d in decs}
    diav = [{"org": o["name"], "org_title": o.get("title"), "items": o.get("diavgeia") or []}
            for o in orgs if o.get("diavgeia")]
    without = [{"org": o["name"], "org_title": o.get("title"), "package_count": o.get("package_count", 0),
                "diavgeia": len(o.get("diavgeia") or [])}
               for o in orgs if o["name"] not in have]
    slim = [{k: v for k, v in d.items() if k != "tables"} for d in decs]
    tot = {k: sum(d.get(k, 0) for d in decs) for k in ("listed", "published", "probable", "missing", "non_open", "unknown")}
    return {
        "decisions": slim, "diavgeia": diav, "without": without,
        "summary": {"decisions": len(decs), "orgs_with": len(have), "orgs_total": len(orgs),
                    "with_csv": sum(1 for d in decs if d.get("has_csv")), **tot},
        "fetched_at": _decisions_cache.get("fetched_at"), "running": _decisions_running(),
        "ready": _decisions_cache.get("data") is not None,
    }


@app.route("/api/decisions")
def decisions_list():
    _ensure_decisions_overview()
    return jsonify(_decisions_for_viewer())


def _safe_filename(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|\s]+', "_", str(s or "")).strip("_")[:80] or "org"


@app.route("/api/decisions/export")
def decisions_export():
    """Excel per organization: ?org=<slug> (one file) or no org (a ZIP, one file per organization
    in the viewer's scope). ?status=missing,probable limits the Datasets sheet."""
    decs = [d for d in (_decisions_cache.get("data") or {}).get("decisions", []) if _org_in_scope(d.get("org"))]
    if not decs:
        return jsonify({"error": "Nothing to export yet"}), 404
    statuses = {x for x in (freq.args.get("status") or "").split(",") if x in ("published", "probable", "missing", "non_open", "unknown")} or None
    by_org: dict = {}
    for d in decs:
        by_org.setdefault(d["org"], []).append(d)
    org = freq.args.get("org")
    if org:
        if org not in by_org:
            return jsonify({"error": "Not found"}), 404
        data = decisions_overview.build_workbook(by_org[org][0].get("org_title") or org, by_org[org], statuses)
        return send_file(io.BytesIO(data), as_attachment=True, download_name=f"decisions_{_safe_filename(org)}.xlsx",
                         mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for slug, lst in sorted(by_org.items()):
            z.writestr(f"decisions_{_safe_filename(slug)}.xlsx",
                       decisions_overview.build_workbook(lst[0].get("org_title") or slug, lst, statuses))
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name="decisions_per_organization.zip", mimetype="application/zip")


@app.route("/api/decisions/<name>")
def decision_detail(name):
    d = next((x for x in (_decisions_cache.get("data") or {}).get("decisions", []) if x.get("name") == name), None)
    if d is None or not _org_in_scope(d.get("org")):
        return jsonify({"error": "Not found"}), 404
    return jsonify(d)


@app.route("/api/decisions/refresh", methods=["POST"])
def decisions_refresh():
    denied = _require_superadmin()
    if denied:
        return denied
    if _decisions_running():
        return jsonify({"started": False, "running": True})
    threading.Thread(target=lambda: _safe(_do_refresh_decisions), daemon=True).start()
    return jsonify({"started": True, "running": True})


def _attach_decisions(orgs: dict, with_diavgeia: bool = True) -> None:
    """Put `decisions` (portal) and `diavgeia` (Diavgeia) on each org dict. Each
    source fails on its own: a source that is down leaves the other intact.
    with_diavgeia=False reuses what Diavgeia returned last time (no slow walk)."""
    try:
        portal = _fetch_portal_decisions()
    except Exception:
        portal = None
    if with_diavgeia:
        try:
            _refresh_diavgeia(orgs)
        except Exception:
            app.logger.exception("Diavgeia decisions refresh failed")
    dv = _diavgeia_cache["by_org"]
    have_dv = _diavgeia_cache["fetched"] > 0
    prev = {o.get("name"): o for o in (_orgs_cache.get("data") or [])}
    for slug, o in orgs.items():
        if portal is not None:
            o["decisions"] = portal.get(slug, [])
        if have_dv:
            o["diavgeia"] = dv.get(slug, [])
        o_id = _diavgeia_index["by_label"].get(_norm_org_text(o.get("title")))
        old = prev.get(slug) or {}
        if o_id or old.get("diavgeia_id"):
            o["diavgeia_id"] = o_id or old.get("diavgeia_id")
        # a lookup made when the card was opened, newer than the bulk walk, is kept
        if (old.get("diavgeia_checked") or 0) > _diavgeia_cache["fetched"]:
            o["diavgeia"] = old.get("diavgeia") or []
            o["diavgeia_checked"] = old["diavgeia_checked"]


def _fetch_private_counts() -> dict | None:
    """{org slug: number of PRIVATE datasets} from one read-only package_search (rows=0, facet on organization),
    asked with the portal token and include_private. The public `package_count` never includes them. None when
    there is no token or the call fails (the caller then keeps the numbers it had)."""
    if not config.TOKEN:
        return None
    try:
        r = requests.get(
            f"{config.API_BASE}/package_search",
            params={"rows": 0, "include_private": "true", "fq": "capacity:private AND type:dataset",
                    "facet": "true", "facet.field": '["organization"]', "facet.limit": -1},
            headers=_api_headers(), timeout=config.REQUEST_TIMEOUT,
        )
        if r.status_code != 200:
            return None
        d = r.json()
        if not d.get("success"):
            return None
        items = ((d["result"].get("search_facets") or {}).get("organization") or {}).get("items") or []
        return {i["name"]: int(i.get("count") or 0) for i in items if i.get("name")}
    except Exception:
        return None


def _fetch_private_resources(slugs) -> dict | None:
    """{org slug: number of RESOURCES in its PRIVATE datasets}. One read-only package_search per organization
    (rows=0, facet on num_resources, summed as value x count) -- asking for `fl=num_resources` returned nothing usable.
    None when there is no token or any call fails (the caller keeps the old numbers)."""
    if not config.TOKEN:
        return None
    slugs = [s for s in slugs if s and re.fullmatch(r"[A-Za-z0-9_.-]+", s)]

    def one(slug):
        r = requests.get(
            f"{config.API_BASE}/package_search",
            params={"rows": 0, "include_private": "true",
                    "fq": f'organization:"{slug}" AND capacity:private AND type:dataset',
                    "facet": "true", "facet.field": '["num_resources"]', "facet.limit": -1},
            headers=_api_headers(), timeout=config.REQUEST_TIMEOUT,
        )
        if r.status_code != 200:
            raise RuntimeError(r.status_code)
        d = r.json()
        if not d.get("success"):
            raise RuntimeError("not success")
        items = ((d["result"].get("search_facets") or {}).get("num_resources") or {}).get("items") or []
        return slug, sum(int(i["name"]) * int(i.get("count") or 0) for i in items)

    try:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=4) as ex:
            return dict(ex.map(one, slugs))
    except Exception:
        return None


def _do_refresh_orgs() -> None:
    """Fetch all orgs with full package pagination for last_updated. Updates cache in-place."""
    r = requests.post(
        f"{config.PORTAL_BASE}/api/3/action/organization_list",
        json={"all_fields": True, "include_dataset_count": True},
        timeout=config.REQUEST_TIMEOUT,
        headers={"User-Agent": "DataGovGR-Dashboard/1.0"},
    )
    if r.status_code != 200:
        raise RuntimeError(f"organization_list HTTP {r.status_code}")
    data = r.json()
    if not data.get("success"):
        raise RuntimeError(data.get("error", {}).get("message", "CKAN error"))

    orgs = {
        o["name"]: {
            "name":          o.get("name"),
            "title":         o.get("title") or o.get("name"),
            "package_count": o.get("package_count", 0),
            "last_updated":  None,
        }
        for o in data["result"]
    }

    # Paginate all packages sorted newest-first; first hit per org = its latest update.
    # Runs in a background thread so there is no HTTP request timeout to worry about.
    try:
        start      = 0
        batch      = 500
        seen: set  = set()
        total_pkgs = None
        while True:
            r2 = requests.get(
                f"{config.PORTAL_BASE}/api/3/action/package_search",
                params={"rows": batch, "start": start, "sort": "metadata_modified desc"},
                timeout=config.REQUEST_TIMEOUT,
                headers={"User-Agent": "DataGovGR-Dashboard/1.0"},
            )
            if r2.status_code != 200:
                break
            d2 = r2.json()
            if not d2.get("success"):
                break
            results = d2["result"]["results"]
            if total_pkgs is None:
                total_pkgs = d2["result"]["count"]
            if not results:
                break
            for pkg in results:
                org_name = (pkg.get("organization") or {}).get("name")
                if org_name and org_name in orgs and org_name not in seen:
                    orgs[org_name]["last_updated"] = pkg.get("metadata_modified")
                    seen.add(org_name)
            start += batch
            if len(seen) >= len(orgs) or start >= (total_pkgs or 0):
                break
    except Exception:
        pass  # partial last_updated data is still useful

    # private datasets per org (display only); a failed call keeps the last known numbers
    priv = _fetch_private_counts()
    old_priv = {o.get("name"): o.get("private_count") for o in (_orgs_cache.get("data") or [])}
    for slug, o in orgs.items():
        o["private_count"] = priv.get(slug, 0) if priv is not None else old_priv.get(slug)
    priv_res = _fetch_private_resources([k for k, v in (priv or {}).items() if v])
    old_res = {o.get("name"): o.get("private_resources") for o in (_orgs_cache.get("data") or [])}
    for slug, o in orgs.items():
        o["private_resources"] = priv_res.get(slug, 0) if priv_res is not None else old_res.get(slug)

    _attach_decisions(orgs, with_diavgeia=False)   # portal decisions now; the slow Diavgeia walk below

    _orgs_cache["data"]      = sorted(orgs.values(), key=lambda o: o["package_count"], reverse=True)
    _orgs_cache["fetched_at"] = datetime.now(timezone.utc).isoformat()
    _orgs_cache["enriching"]  = False
    _save_orgs_cache(_orgs_cache["data"])

    # Diavgeia (a long walk, at most daily): attach and save again when it has new data.
    if time.time() - _diavgeia_cache["fetched"] >= _DIAVGEIA_REFRESH_S:
        _attach_decisions(orgs, with_diavgeia=True)
        _orgs_cache["data"] = sorted(orgs.values(), key=lambda o: o["package_count"], reverse=True)
        _save_orgs_cache(_orgs_cache["data"])


# Ordered keyword rules over _norm_org_text(title) -- Greek public-sector org
# names follow fairly consistent naming conventions, so a keyword match on
# the CKAN org title gets most orgs right for peer-group analytics without
# depending on HRMS exposing an explicit type field (unconfirmed either
# way). Misclassifications are expected at the edges (a subordinate body
# whose own name doesn't contain any of these words, region vs.
# decentralized-administration overlap) -- OrgClassification.is_override is
# the safety valve for those, not this list. Order matters: "αποκεντρωμενη
# διοικηση" must be checked before a bare "περιφερεια" test, since some
# decentralized-administration titles also mention περιφερειες they cover.
_ORG_CATEGORY_KEYWORDS = [
    ("decentralized_admin", ("αποκεντρωμενη διοικηση",)),
    ("ministry",            ("υπουργειο",)),
    ("municipality",        ("δημος", "δημου")),
    ("region",              ("περιφερεια",)),
    ("university",          ("πανεπιστημιο", "πολυτεχνειο")),
]


# CKAN's own `publishertype` on each organization (the ADMS publisher-type vocabulary DCAT-AP's dct:type uses) is the authority when an org has
# one. A National authority is split by title into the two kinds this dashboard already compared separately (a ministry, a decentralized
# administration); every other National authority is the new "national_authority" peer group. Types with no counterpart here are "other".
_PUBLISHERTYPE_CATEGORY = {
    "LocalAuthority": "municipality", "RegionalAuthority": "region", "Academia-ScientificOrganisation": "university",
    "Company": "company",
}


def _classify_org(org_title: str, publisher_type: str = None) -> str:
    """Peer-group category of an org. With CKAN's publisher type, that decides (see _PUBLISHERTYPE_CATEGORY); without one, a best-effort
    guess from the title alone -- see _ORG_CATEGORY_KEYWORDS's comment above. "other" when nothing matches."""
    norm = _norm_org_text(org_title)
    kind = (publisher_type or "").rstrip("/").rsplit("/", 1)[-1]
    if kind in _PUBLISHERTYPE_CATEGORY:
        return _PUBLISHERTYPE_CATEGORY[kind]
    if kind == "NationalAuthority":
        for category in ("ministry", "decentralized_admin"):
            if any(kw in norm for kw in dict(_ORG_CATEGORY_KEYWORDS)[category]):
                return category
        return "national_authority"
    if kind:
        return "other"
    for category, keywords in _ORG_CATEGORY_KEYWORDS:
        if any(kw in norm for kw in keywords):
            return category
    return "other"


_ORG_PUBLISHERTYPE_REFRESH = 24 * 3600
_org_publishertype = {"at": 0.0, "data": {}}      # {slug: IRI}; the list endpoint does not return the field, only organization_show does


def _refresh_org_publishertypes(force: bool = False) -> None:
    """Reads each org's `publishertype` from CKAN's organization_show (one GET per org, a few in parallel), at most once a day. An org whose
    call fails keeps the value it had. Run by the background loop just before _do_classify_orgs, never from a request."""
    if not force and time.time() - _org_publishertype["at"] < _ORG_PUBLISHERTYPE_REFRESH:
        return
    slugs = [o.get("name") for o in (_orgs_cache.get("data") or []) if o.get("name")]

    def one(slug):
        try:
            r = requests.get(f"{config.PORTAL_BASE}/api/3/action/organization_show", params={"id": slug},
                             timeout=config.REQUEST_TIMEOUT, headers={"User-Agent": "DataGovGR-Dashboard/1.0"})
            d = r.json()
            if d.get("success"):
                return slug, (d["result"].get("publishertype") or "")
        except Exception:
            pass
        return slug, None

    got = dict(_org_publishertype["data"])
    with ThreadPoolExecutor(max_workers=6) as pool:
        for slug, value in pool.map(one, slugs):
            if value is not None:
                got[slug] = value
    _org_publishertype["data"] = got
    _org_publishertype["at"] = time.time()


def _do_classify_orgs() -> None:
    """Upsert OrgClassification for every org currently in _orgs_cache.
    Called once at startup and on the same cadence as _do_refresh_orgs
    (right after it, since it reads _orgs_cache) so classification tracks
    whatever CKAN orgs actually exist. A manually overridden row
    (is_override=True) keeps its effective category untouched -- only
    heuristic_category is refreshed, so the admin override UI can still show
    "heuristic now says X" alongside the override without silently
    reapplying it."""
    orgs = _orgs_cache.get("data") or []
    if not orgs:
        return
    with app.app_context():
        existing = {row.org_slug: row for row in OrgClassification.query.all()}
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        for o in orgs:
            slug = o.get("name")
            if not slug:
                continue
            title = o.get("title") or slug
            row = existing.get(slug)
            ptype = _org_publishertype["data"].get(slug, row.publisher_type if row else None) or None
            heuristic = _classify_org(title, ptype)
            if not row:
                row = OrgClassification(
                    org_slug=slug, org_title=title, category=heuristic,
                    heuristic_category=heuristic, is_override=False, publisher_type=ptype,
                )
                db.session.add(row)
            else:
                row.org_title = title
                row.publisher_type = ptype
                row.heuristic_category = heuristic
                if not row.is_override:
                    row.category = heuristic
            row.classified_at = now
        db.session.commit()


_ORG_SNAPSHOT_INTERVAL = 24 * 3600  # daily, same cadence as the SHACL checks it rolls up


def _rollup_check_by_org(dataset_cache_model, pkg_type: str = "dataset") -> dict:
    """{org_slug: {"checked": n, "conforms": n}} from a per-dataset quality-
    check cache table's currently-cached results, grouped by org_slug.
    Skips rows with no org_slug yet (not backfilled -- see _do_run_check)
    and rows that have never had a successful check result (result_json is
    None until the first success, per each *DatasetCheckCache model's own
    docstring)."""
    counts: dict = {}
    rows = (dataset_cache_model.query
            .filter(dataset_cache_model.org_slug.isnot(None))
            .all())
    for row in rows:
        cached = row.result()
        if not cached or not isinstance(cached, dict):
            continue
        result = cached.get("result")
        if not result:
            continue
        if (getattr(row, "pkg_type", None) or result.get("pkg_type") or "dataset") != pkg_type:
            continue   # one package type at a time: blending data services into the dataset rate would skew an organization's figure
        c = counts.setdefault(row.org_slug, {"checked": 0, "conforms": 0})
        c["checked"] += 1
        if result.get("conforms"):
            c["conforms"] += 1
    return counts


def _do_build_org_snapshots() -> None:
    """Insert one OrgSnapshot row per org for "now", rolling up the current
    per-dataset quality-check cache rows (grouped by org_slug, see
    _rollup_check_by_org) plus the current OrgsCache dataset counts and
    OrgClassification categories. Called once at startup and daily
    thereafter (_ORG_SNAPSHOT_INTERVAL) -- reads whatever's currently
    cached rather than waiting on the independently-scheduled, hours-long
    SHACL checks to finish; each snapshot's three pass rates can therefore
    be somewhat out of sync with each other, same latency characteristic
    every other daily aggregate in this loop already has."""
    orgs = _orgs_cache.get("data") or []
    if not orgs:
        return
    with app.app_context():
        categories = {row.org_slug: row.category for row in OrgClassification.query.all()}
        hvd_counts     = _rollup_check_by_org(HvdDatasetCheckCache)
        dcat_counts    = _rollup_check_by_org(DcatApDatasetCheckCache)
        geodcat_counts = _rollup_check_by_org(GeoDcatDatasetCheckCache)
        svc = {"hvd": _rollup_check_by_org(HvdDatasetCheckCache, "data-service"),
               "dcat": _rollup_check_by_org(DcatApDatasetCheckCache, "data-service"),
               "geodcat": _rollup_check_by_org(GeoDcatDatasetCheckCache, "data-service")}
        none = {"checked": 0, "conforms": 0}

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        for o in orgs:
            slug = o.get("name")
            if not slug:
                continue
            hvd     = hvd_counts.get(slug, {"checked": 0, "conforms": 0})
            dcat    = dcat_counts.get(slug, {"checked": 0, "conforms": 0})
            geodcat = geodcat_counts.get(slug, {"checked": 0, "conforms": 0})
            db.session.add(OrgSnapshot(
                computed_at=now, org_slug=slug, org_title=o.get("title") or slug,
                org_category=categories.get(slug), dataset_count=o.get("package_count", 0),
                hvd_checked=hvd["checked"], hvd_conforms=hvd["conforms"],
                hvd_pass_rate=(hvd["conforms"] / hvd["checked"]) if hvd["checked"] else None,
                dcat_checked=dcat["checked"], dcat_conforms=dcat["conforms"],
                dcat_pass_rate=(dcat["conforms"] / dcat["checked"]) if dcat["checked"] else None,
                geodcat_checked=geodcat["checked"], geodcat_conforms=geodcat["conforms"],
                geodcat_pass_rate=(geodcat["conforms"] / geodcat["checked"]) if geodcat["checked"] else None,
                hvd_services_checked=svc["hvd"].get(slug, none)["checked"], hvd_services_conforms=svc["hvd"].get(slug, none)["conforms"],
                dcat_services_checked=svc["dcat"].get(slug, none)["checked"], dcat_services_conforms=svc["dcat"].get(slug, none)["conforms"],
                geodcat_services_checked=svc["geodcat"].get(slug, none)["checked"], geodcat_services_conforms=svc["geodcat"].get(slug, none)["conforms"],
            ))
        db.session.commit()


def _latest_org_snapshots() -> list:
    """Every OrgSnapshot row from the most recent completed batch -- all
    orgs from one _do_build_org_snapshots() run share the same computed_at,
    so grouping by the max timestamp (rather than each org's own latest row
    independently) avoids mixing rows from a run that crashed partway
    through with a more recent complete one."""
    with app.app_context():
        latest_ts = db.session.query(db.func.max(OrgSnapshot.computed_at)).scalar()
        if not latest_ts:
            return []
        return OrgSnapshot.query.filter_by(computed_at=latest_ts).all()


def _check_last_finished_epoch(check_type: str) -> float:
    """UTC epoch seconds when this SHACL check's stored result was last written (a completed run, or a deliberately
    cancelled partial one), or 0.0 if it never produced one -- which makes it due immediately. A run killed part-way
    (deploy, reboot) writes nothing, so it stays overdue and is started again, resuming from its saved batches."""
    try:
        with app.app_context():
            row = _QUALITY_CHECKS[check_type]["cache_model"].query.get(1)
            if row and row.fetched_at:
                return row.fetched_at.replace(tzinfo=timezone.utc).timestamp()
    except Exception as exc:
        print(f"[{check_type}-check] could not read when it last finished: {exc}")
    return 0.0


def _background_loop():
    # Run immediately on startup, then repeat every interval
    try:
        run_health_checks()
    except Exception as exc:
        print(f"[health-check] initial error: {exc}")
    try:
        _do_refresh_orgs()
    except Exception as exc:
        print(f"[orgs] initial error: {exc}")
    try:
        _refresh_org_publishertypes()
        _do_classify_orgs()
    except Exception as exc:
        print(f"[org-classify] initial error: {exc}")
    if not _load_mqa_cache():
        try:
            _do_refresh_mqa()
        except Exception as exc:
            print(f"[mqa] initial error: {exc}")
    try:
        _do_fetch_portal_members()
    except Exception as exc:
        print(f"[portal-members] initial error: {exc}")
    try:
        _do_build_org_snapshots()
    except Exception as exc:
        print(f"[org-snapshots] initial error: {exc}")

    last_orgs_refresh           = time.time()
    last_dataset_growth_refresh = time.time()
    last_geo_datasets_refresh   = time.time()
    # The three SHACL checks are due 24 h after they LAST FINISHED (the stored result's timestamp), not 24 h after this process
    # started: counting from process start meant every deploy/restart pushed the nightly checks back another day, so with
    # more than one deploy a day they never ran. A check that never finished is due at the first pass of the loop.
    last_hvd_check_refresh      = _check_last_finished_epoch("hvd")
    last_dcat_check_refresh     = _check_last_finished_epoch("dcat")
    last_geodcat_check_refresh  = _check_last_finished_epoch("geodcat")
    last_mqa_refresh            = time.time()
    last_pm_refresh             = time.time()
    last_org_snapshot_refresh   = time.time()
    last_decisions_refresh      = 0.0     # first build soon after boot (cheap enough, read-only)
    while True:
        time.sleep(config.CHECK_INTERVAL_SECONDS)
        try:
            run_health_checks()
        except Exception as exc:
            print(f"[health-check] error: {exc}")
        if time.time() - last_orgs_refresh >= _ORGS_REFRESH_INTERVAL:
            try:
                _do_refresh_orgs()
            except Exception as exc:
                print(f"[orgs] refresh error: {exc}")
            try:
                _refresh_org_publishertypes()
                _do_classify_orgs()
            except Exception as exc:
                print(f"[org-classify] refresh error: {exc}")
            last_orgs_refresh = time.time()
        if time.time() - last_dataset_growth_refresh >= _DATASET_GROWTH_REFRESH_INTERVAL:
            try:
                _dataset_growth_cache["enriching"] = True
                _do_refresh_dataset_growth()
            except Exception as exc:
                print(f"[dataset-growth] refresh error: {exc}")
            last_dataset_growth_refresh = time.time()
        if time.time() - last_geo_datasets_refresh >= _GEO_DATASETS_REFRESH_INTERVAL:
            try:
                _geo_datasets_cache["enriching"] = True
                _do_refresh_geo_datasets()
            except Exception as exc:
                print(f"[geo-datasets] refresh error: {exc}")
            last_geo_datasets_refresh = time.time()
        if time.time() - last_hvd_check_refresh >= _HVD_CHECK_REFRESH_INTERVAL:
            # Skip rather than queue behind it if an admin's manual run (or a
            # previous scheduled one) happens to still be in flight -- avoids
            # two concurrent full runs hammering the portal at once. Checked
            # against the DB-backed status, not an in-memory flag, since an
            # admin's manual run may have been started from either gunicorn
            # worker process, not necessarily this one.
            #
            # Spawned as its own thread rather than run inline -- this used to
            # run inline on the (mistaken) assumption that ~1,100 HVD-tagged
            # datasets is small enough to be quick, but it's exactly as
            # network/CPU-bound as the DCAT-AP/GeoDCAT-AP checks below, and a
            # slow run (many changed datasets, portal latency) blocked
            # run_health_checks() -- and every other scheduled refresh in this
            # loop -- for however long it took, producing hours-long gaps in
            # the health-check history.
            if not _get_hvd_status()["running"]:
                _set_hvd_status(running=True, started_at=datetime.now(timezone.utc).isoformat(),
                                 cancel_requested=False, total=0, completed=0, error=None)
                threading.Thread(target=_do_run_hvd_check, daemon=True).start()
            last_hvd_check_refresh = time.time()
        if time.time() - last_dcat_check_refresh >= _DCAT_CHECK_REFRESH_INTERVAL:
            # Spawned as its own thread rather than run inline -- same
            # reasoning as the HVD check above: a full DCAT-AP run covers
            # ~22,000+ datasets and can take hours on a first run.
            if not _get_dcat_status()["running"]:
                _set_dcat_status(running=True, started_at=datetime.now(timezone.utc).isoformat(),
                                  cancel_requested=False, total=0, completed=0, error=None)
                threading.Thread(target=_do_run_dcat_check, daemon=True).start()
            last_dcat_check_refresh = time.time()
        if time.time() - last_geodcat_check_refresh >= _GEODCAT_CHECK_REFRESH_INTERVAL:
            # Same reasoning as the DCAT-AP check above -- ~12,500 geospatial
            # datasets is still large enough that a first run can take a
            # long while, so this runs in its own thread too.
            if not _get_geodcat_status()["running"]:
                _set_geodcat_status(running=True, started_at=datetime.now(timezone.utc).isoformat(),
                                     cancel_requested=False, total=0, completed=0, error=None)
                threading.Thread(target=_do_run_geodcat_check, daemon=True).start()
            last_geodcat_check_refresh = time.time()
        if time.time() - last_mqa_refresh >= _MQA_REFRESH_INTERVAL:
            try:
                _do_refresh_mqa()
            except Exception as exc:
                print(f"[mqa] refresh error: {exc}")
            last_mqa_refresh = time.time()
        if time.time() - last_pm_refresh >= _PM_REFRESH_INTERVAL:
            try:
                _do_fetch_portal_members()
            except Exception as exc:
                print(f"[portal-members] refresh error: {exc}")
            last_pm_refresh = time.time()
        if time.time() - last_decisions_refresh >= _DECISIONS_REFRESH_INTERVAL:
            _safe(_do_refresh_decisions)
            last_decisions_refresh = time.time()
        if time.time() - last_org_snapshot_refresh >= _ORG_SNAPSHOT_INTERVAL:
            try:
                _do_build_org_snapshots()
            except Exception as exc:
                print(f"[org-snapshots] refresh error: {exc}")
            last_org_snapshot_refresh = time.time()


_singleton_lock_file = None  # kept open for the process lifetime; closing it releases the lock


def _try_acquire_singleton_lock() -> bool:
    """Best-effort cross-process lock so only one worker process runs the background
    loop. Under gunicorn every worker independently imports this module, so the
    debug/WERKZEUG_RUN_MAIN check alone isn't enough - it only guards against
    Flask's dev-server reloader fork, not multiple production worker processes."""
    global _singleton_lock_file
    lock_path = Path(__file__).parent / "instance" / "background_loop.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        lock_file = open(lock_path, "w")
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        _singleton_lock_file = lock_file  # keep the fd open; garbage collection would release the lock
        return True
    except OSError:
        return False


# In production this only starts in the dedicated background_worker.py process
# (config.BACKGROUND_WORKER), never in the gunicorn workers that serve HTTP --
# the HVD/DCAT-AP/GeoDCAT crawls this loop runs do real CPU-bound RDF/SHACL
# work and can take hours, and would otherwise compete for that worker's GIL
# with whatever live requests land on it. Local dev (app.debug) is unaffected
# -- there's no separate worker process there, so it keeps running inline like
# before. The file lock is kept as a defense-in-depth backstop in case two
# copies of background_worker.py are ever briefly running at once (e.g.
# during its own deploy restart), and also naturally excludes the Flask
# dev-reloader's watcher process, since the debug/WERKZEUG_RUN_MAIN check
# still runs first. Also skipped entirely in a spawned ProcessPoolExecutor
# worker (_is_main_process()) -- see its docstring.
if _is_main_process() and (app.debug or config.BACKGROUND_WORKER) and (not app.debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true") and _try_acquire_singleton_lock():
    threading.Thread(target=_background_loop, daemon=True).start()


# ── Routes ────────────────────────────────────────────────────────────────────

def _build_date() -> str:
    p = Path(__file__).parent / "build_date.txt"
    try:
        return p.read_text().strip()
    except FileNotFoundError:
        return "dev"


def _git_sha() -> str:
    try:
        import subprocess
        r = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True,
            cwd=Path(__file__).parent, timeout=3,
        )
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


_changelog_cache: dict = {"data": None, "fetched_at": 0}
_CHANGELOG_CACHE_TTL = 300  # git log is cheap, but no need to shell out on every footer click


def _get_changelog(limit: int = 40) -> list:
    now = time.time()
    if _changelog_cache["data"] is not None and now - _changelog_cache["fetched_at"] < _CHANGELOG_CACHE_TTL:
        return _changelog_cache["data"]
    try:
        import subprocess
        # \x1f (unit separator) as the field delimiter -- safe since commit
        # subjects routinely contain commas, pipes, colons, etc. but never
        # this control character.
        r = subprocess.run(
            ["git", "log", f"-{limit}", "--no-merges", "--date=short", "--pretty=format:%h\x1f%ad\x1f%s"],
            capture_output=True, text=True, encoding="utf-8",
            cwd=Path(__file__).parent, timeout=5,
        )
        entries = []
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                parts = line.split("\x1f")
                if len(parts) == 3:
                    entries.append({"sha": parts[0], "date": parts[1], "message": parts[2]})
        if r.returncode != 0:
            print(f"[changelog] git log failed ({r.returncode}): {r.stderr.strip()[:300]}", flush=True)
        if not entries:
            # a failure (or a repo mid-update during a deploy) must not stick for 5 minutes as "no entries"
            return _changelog_cache["data"] or []
        _changelog_cache["data"]       = entries
        _changelog_cache["fetched_at"] = now
        return entries
    except Exception:
        return _changelog_cache["data"] or []


@app.route("/api/changelog")
def changelog():
    return jsonify(_get_changelog())


_BUILD_SHA = _git_sha()


@app.route("/health")
def health():
    """Unauthenticated liveness + DB check for the deploy smoke test: systemd's
    is-active only proves gunicorn didn't crash, not that the app answers."""
    try:
        db.session.execute(text("SELECT 1"))
    except Exception:
        db.session.rollback()
        return jsonify({"status": "error"}), 503
    return jsonify({"status": "ok"})


def _index_allowed_tabs(user):
    """The sidebar's tab list. An org-scoped user's backend allowlist already
    refuses every portal-wide overview route, so Overview is dropped from their
    sidebar too (the UI should match what the server will actually answer)."""
    tabs = _effective_allowed_tabs(user)
    if _session_org_scope() is not None:
        # Fixed set, not the stored allowed_tabs: an org-scoped user created before a
        # tab was added to _ORG_SCOPED_TABS must get it too.
        return [t for t in _ORG_SCOPED_TABS.split(",") if t != "overview"]
    return tabs


@app.route("/")
def index():
    user = User.query.get(session.get("user_id"))
    return render_template("index.html",
                           endpoints=config.ENDPOINTS_TO_MONITOR,
                           has_token=bool(config.TOKEN),
                           build_date=_build_date(),
                           git_sha=_BUILD_SHA,
                           user_name=session.get("user_name"),
                           is_admin=session.get("is_admin", False),
                           is_superadmin=session.get("is_superadmin", False),
                           allowed_tabs=_index_allowed_tabs(user),
                           org_scoped=_session_org_scope() is not None,
                           carto_api_key=config.CARTO_API_KEY)


@app.route("/api/health/current")
def health_current():
    return jsonify([_check_endpoint(ep) for ep in config.ENDPOINTS_TO_MONITOR])


@app.route("/api/health/history")
def health_history():
    ep_name = freq.args.get("endpoint", config.ENDPOINTS_TO_MONITOR[0]["name"])
    hours   = int(freq.args.get("hours", 24))
    since   = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=hours)
    rows = (HealthCheck.query
            .filter(HealthCheck.timestamp >= since,
                    HealthCheck.endpoint_name == ep_name)
            .order_by(HealthCheck.timestamp)
            .all())
    return jsonify([r.to_dict() for r in rows])


@app.route("/api/health/summary")
def health_summary():
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=24)
    out = []
    for ep in config.ENDPOINTS_TO_MONITOR:
        rows = (HealthCheck.query
                .filter(HealthCheck.timestamp >= since,
                        HealthCheck.endpoint_name == ep["name"])
                .all())
        if rows:
            up     = sum(1 for r in rows if r.is_up)
            rt_ok  = [r.response_time_ms for r in rows if r.response_time_ms is not None]
            out.append({
                "name":            ep["name"],
                "url":             ep["url"],
                "critical":        ep.get("critical", False),
                "uptime_pct":      round(up / len(rows) * 100, 1),
                "avg_response_ms": round(sum(rt_ok) / len(rt_ok), 1) if rt_ok else None,
                "total_checks":    len(rows),
                "last_up":         next((r.timestamp.isoformat() for r in reversed(rows) if r.is_up), None),
            })
        else:
            out.append({
                "name":            ep["name"],
                "url":             ep["url"],
                "critical":        ep.get("critical", False),
                "uptime_pct":      None,
                "avg_response_ms": None,
                "total_checks":    0,
                "last_up":         None,
            })
    return jsonify(out)


@app.route("/api/stats/latest")
def stats_latest():
    snap = PortalSnapshot.query.order_by(PortalSnapshot.timestamp.desc()).first()
    if snap:
        return jsonify(snap.to_dict())
    return jsonify({"error": "No snapshot yet"}), 404


@app.route("/api/stats/live")
def stats_live():
    """Return current portal stats fetched live — no DB involved."""
    return jsonify(_fetch_portal_stats())


@app.route("/api/stats/history")
def stats_history():
    days  = int(freq.args.get("days", 30))
    step  = (freq.args.get("step") or "").strip().lower()  # "" | "week"
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)
    rows  = (PortalSnapshot.query
             .filter(PortalSnapshot.timestamp >= since)
             .order_by(PortalSnapshot.timestamp)
             .all())
    if step == "week":
        # keep the most recent snapshot seen in each ISO week (rows are ascending)
        weekly = {}
        for r in rows:
            weekly[r.timestamp.isocalendar()[:2]] = r
        rows = [weekly[k] for k in sorted(weekly)]
    return jsonify([r.to_dict() for r in rows])


_dataset_growth_cache = _SharedCache("dataset_growth", {"weeks": None, "fetched_at": None, "enriching": False})
_DATASET_GROWTH_REFRESH_INTERVAL = 24 * 3600  # rebuild once a day

if _is_main_process():
    with app.app_context():
        # Warm the in-memory cache from the DB so a fresh process serves the last known
        # series immediately instead of blocking on a full CKAN re-pagination. Skipped
        # in a spawned SHACL-check pool worker, same reasoning as the orgs cache above.
        _row = DatasetGrowthCache.query.get(1)
        if _row:
            _dataset_growth_cache["weeks"]      = _row.weeks()
            _dataset_growth_cache["fetched_at"] = _row.fetched_at.isoformat()


def _save_dataset_growth(weeks: list) -> None:
    with app.app_context():
        row = DatasetGrowthCache.query.get(1)
        if not row:
            row = DatasetGrowthCache(id=1, weeks_json="[]")
            db.session.add(row)
        row.weeks_json = json.dumps(weeks)
        row.fetched_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.session.commit()


def _weekly_dataset_counts(created_dates: list) -> list:
    """[{"week_start": Monday, "count": datasets that existed by the end of that week}] for the last
    12 months, from a list of metadata_created timestamps (any order)."""
    created_dates = sorted(created_dates)
    today  = datetime.now(timezone.utc).date()
    cursor = today - timedelta(days=365)
    cursor -= timedelta(days=cursor.weekday())  # align to Monday
    idx, n = 0, len(created_dates)
    weeks = []
    while cursor <= today:
        cutoff = (cursor + timedelta(days=7)).isoformat()
        while idx < n and created_dates[idx] < cutoff:
            idx += 1
        weeks.append({"week_start": cursor.isoformat(), "count": idx})
        cursor += timedelta(days=7)
    return weeks


_scope_growth_cache = {}  # tuple(scope) -> (fetched_at, {"weeks": [...], "summary": {...}})


def _scoped_dataset_growth(scope):
    """Weekly growth of the scoped user's OWN datasets plus a small summary, from CKAN
    metadata_created (package_search restricted to their orgs, paged), cached 10 minutes per scope."""
    key = tuple(sorted(scope))
    hit = _scope_growth_cache.get(key)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    created, start = [], 0
    while scope:
        r = requests.get(f"{config.API_BASE}/package_search",
                         params={"fq": _scope_fq(), "fl": "metadata_created", "rows": 1000, "start": start,
                                 "sort": "metadata_created asc"},
                         headers=_api_headers(), timeout=config.REQUEST_TIMEOUT)
        r.raise_for_status()
        page = r.json()["result"]["results"]
        created.extend(p["metadata_created"] for p in page if p.get("metadata_created"))
        if len(page) < 1000:
            break
        start += 1000
    month_ago = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    out = {
        "weeks": _weekly_dataset_counts(created),
        "summary": {"datasets": len(created), "organizations": len(scope),
                    "added_30d": sum(1 for c in created if c >= month_ago),
                    "last_added": max(created) if created else None},
    }
    if len(_scope_growth_cache) > 200:
        _scope_growth_cache.clear()
    _scope_growth_cache[key] = (time.time(), out)
    return out


def _do_refresh_dataset_growth() -> None:
    """Reconstruct weekly dataset-count history straight from CKAN's metadata_created
    dates, since our own PortalSnapshot history only covers the time this app has
    actually been running (often far less than the 12 months we want to chart).
    Persists the result so the next process start can serve it without delay."""
    try:
        created_dates = []
        start = 0
        batch = 1000
        total = None
        while True:
            r = requests.get(
                f"{config.API_BASE}/package_search",
                params={"rows": batch, "start": start, "sort": "metadata_created asc", "fl": "metadata_created"},
                headers=_api_headers(),
                timeout=30,
            )
            if r.status_code != 200:
                break
            d = r.json()
            if not d.get("success"):
                break
            results = d["result"]["results"]
            if total is None:
                total = d["result"]["count"]
            if not results:
                break
            for pkg in results:
                mc = pkg.get("metadata_created")
                if mc:
                    created_dates.append(mc)
            start += batch
            if start >= (total or 0):
                break
        weeks = _weekly_dataset_counts(created_dates)

        _dataset_growth_cache["weeks"]      = weeks
        _dataset_growth_cache["fetched_at"] = datetime.now(timezone.utc).isoformat()
        _save_dataset_growth(weeks)
    except Exception as exc:
        print(f"[dataset-growth] error: {exc}")
    finally:
        _dataset_growth_cache["enriching"] = False


@app.route("/api/stats/dataset-growth")
def stats_dataset_growth():
    scope = _session_org_scope()
    if scope is not None:
        # Their own datasets only -- never the shared portal-wide series.
        try:
            return jsonify({**_scoped_dataset_growth(scope), "fetched_at": None, "enriching": False})
        except Exception as exc:
            return jsonify({"error": str(exc)}), 503
    if _dataset_growth_cache["weeks"] is None and not _dataset_growth_cache["enriching"]:
        _dataset_growth_cache["enriching"] = True
        threading.Thread(target=_do_refresh_dataset_growth, daemon=True).start()
    return jsonify({
        "weeks":      _dataset_growth_cache["weeks"] or [],
        "fetched_at": _dataset_growth_cache["fetched_at"],
        "enriching":  _dataset_growth_cache["enriching"],
    })


_geo_datasets_cache = _SharedCache("geo_datasets", {"locations": None, "fetched_at": None, "enriching": False})
_GEO_DATASETS_REFRESH_INTERVAL = 24 * 3600  # organizations' locations barely change; once a day is plenty

if _is_main_process():
    # Warm the in-memory cache from the DB, same reasoning as the orgs/dataset-growth
    # caches above -- and skipped in a spawned SHACL-check pool worker for the same reason.
    with app.app_context():
        _geo_row = GeoDatasetsCache.query.get(1)
        if _geo_row:
            _geo_datasets_cache["locations"]  = _geo_row.data()
            _geo_datasets_cache["fetched_at"] = _geo_row.fetched_at.isoformat()


def _save_geo_datasets_cache(locations: list) -> None:
    with app.app_context():
        row = GeoDatasetsCache.query.get(1)
        if not row:
            row = GeoDatasetsCache(id=1, data_json="[]")
            db.session.add(row)
        row.data_json  = json.dumps(locations)
        row.fetched_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.session.commit()


def _pkg_centroid(pkg: dict):
    """(lat, lon) from a package's spatial_coverage — its centroid point if
    present, else the center of its bounding box; None if neither parses."""
    for sc in pkg.get("spatial_coverage") or []:
        for key in ("centroid", "bbox"):
            raw = sc.get(key)
            if not raw:
                continue
            try:
                geom = json.loads(raw)
                if geom.get("type") == "Point":
                    lon, lat = geom["coordinates"]
                    return float(lat), float(lon)
                if geom.get("type") == "Polygon":
                    ring = geom["coordinates"][0]
                    lons = [float(c[0]) for c in ring]
                    lats = [float(c[1]) for c in ring]
                    return (min(lats) + max(lats)) / 2, (min(lons) + max(lons)) / 2
            except Exception:
                continue
    return None


def _geo_org_location(org_name: str):
    """A representative (lat, lon) for one organization's geospatial datasets —
    the centroid of the first matching package that actually carries one."""
    r = requests.get(
        f"{config.API_BASE}/package_search",
        params={"rows": 5, "fq": f"organization:{org_name} AND dcat_type:*GEOSPATIAL*"},
        headers=_api_headers(), timeout=config.REQUEST_TIMEOUT,
    )
    r.raise_for_status()
    data = r.json()
    if not data.get("success"):
        return None
    for pkg in data["result"]["results"]:
        loc = _pkg_centroid(pkg)
        if loc:
            return loc
    return None


def _do_refresh_geo_datasets() -> None:
    """Rebuild the per-organization geospatial-dataset location list: one
    facet query for counts, then one representative-package lookup per
    organization (parallelized) for a lat/lon to plot it at."""
    try:
        r = requests.get(
            f"{config.API_BASE}/package_search",
            params={"rows": 0, "fq": "dcat_type:*GEOSPATIAL*", "facet": "true",
                    "facet.field": '["organization"]', "facet.limit": 1000},
            headers=_api_headers(), timeout=config.REQUEST_TIMEOUT,
        )
        r.raise_for_status()
        data = r.json()
        if not data.get("success"):
            return
        items = ((data["result"].get("search_facets") or {}).get("organization") or {}).get("items") or []
        items = [i for i in items if i.get("name") and i.get("count")]

        locations = []
        with ThreadPoolExecutor(max_workers=15) as pool:
            futures = {pool.submit(_geo_org_location, i["name"]): i for i in items}
            for fut in as_completed(futures):
                item = futures[fut]
                try:
                    loc = fut.result()
                except Exception:
                    loc = None
                if not loc:
                    continue
                locations.append({
                    "org_name":  item["name"],
                    "org_title": item.get("display_name") or item["name"],
                    "lat":       loc[0],
                    "lon":       loc[1],
                    "count":     item["count"],
                })

        locations.sort(key=lambda l: -l["count"])
        _geo_datasets_cache["locations"]  = locations
        _geo_datasets_cache["fetched_at"] = datetime.now(timezone.utc).isoformat()
        _save_geo_datasets_cache(locations)
    except Exception as exc:
        print(f"[geo-datasets] error: {exc}")
    finally:
        _geo_datasets_cache["enriching"] = False


_scope_geo_cache = {}  # tuple(scope) -> (fetched_at, [dataset points])


def _scoped_geo_locations(scope):
    """One point per GEOSPATIAL dataset of the scoped user's own orgs (the same centroid/bbox logic and
    dcat_type filter the portal-wide per-org map uses), cached 10 minutes per scope. Points carry the
    dataset's name/title so the map can open that dataset -- the shared per-org marker list is never used."""
    key = tuple(sorted(scope))
    hit = _scope_geo_cache.get(key)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    points, start = [], 0
    while scope:
        r = requests.get(f"{config.API_BASE}/package_search",
                         params={"fq": f"({_scope_fq()}) AND dcat_type:*GEOSPATIAL*", "rows": 100, "start": start},
                         headers=_api_headers(), timeout=config.REQUEST_TIMEOUT)
        r.raise_for_status()
        page = r.json()["result"]["results"]
        for pkg in page:
            loc = _pkg_centroid(pkg)
            if loc and pkg.get("name"):
                points.append({"dataset": pkg["name"], "org_title": pkg.get("title") or pkg["name"],
                               "lat": loc[0], "lon": loc[1], "count": 1})
        if len(page) < 100:
            break
        start += 100
    if len(_scope_geo_cache) > 200:
        _scope_geo_cache.clear()
    _scope_geo_cache[key] = (time.time(), points)
    return points


@app.route("/api/datasets/geo-locations")
def datasets_geo_locations():
    scope = _session_org_scope()
    if scope is not None:
        try:
            return jsonify({"locations": _scoped_geo_locations(scope), "fetched_at": None, "enriching": False})
        except Exception as exc:
            return jsonify({"error": str(exc)}), 503
    if _geo_datasets_cache["locations"] is None and not _geo_datasets_cache["enriching"]:
        _geo_datasets_cache["enriching"] = True
        threading.Thread(target=_do_refresh_geo_datasets, daemon=True).start()
    return jsonify({
        "locations":  _geo_datasets_cache["locations"] or [],
        "fetched_at": _geo_datasets_cache["fetched_at"],
        "enriching":  _geo_datasets_cache["enriching"],
    })


# Maps a column+direction the frontend can ask for to a CKAN/Solr sort clause.
# "resources" has no counterpart — CKAN's search index doesn't store a resource
# count field at all, so that column can't be sorted server-side.
_DATASET_SORT_MAP = {
    "title_asc":    "title_string asc",
    "title_desc":   "title_string desc",
    "org_asc":      "organization asc",
    "org_desc":     "organization desc",
    "modified_asc":  "metadata_modified asc",
    "modified_desc": "metadata_modified desc",
}


def _is_hvd(pkg: dict) -> bool:
    """True if the CKAN package carries an EU High-Value Dataset category
    (Implementing Regulation (EU) 2023/138) — data.gov.gr stores this as the
    `hvd_category` extra, indexed as a JSON-array-shaped string; "[]" or empty
    means the package isn't classified as an HVD."""
    val = pkg.get("hvd_category")
    if isinstance(val, str):
        return val.strip() not in ("", "[]")
    if isinstance(val, list):
        return len(val) > 0
    return bool(val)


def _is_geospatial(pkg: dict) -> bool:
    """True if the CKAN package is classified as geospatial data (DCAT-AP
    dataset-type authority table) -- data.gov.gr stores this as a list of
    authority-table URIs in the `dcat_type` field, one of which ends in
    GEOSPATIAL for spatial datasets (e.g. GIS layers, WMS/WFS services)."""
    val = pkg.get("dcat_type")
    if isinstance(val, list):
        return any("GEOSPATIAL" in v for v in val if isinstance(v, str))
    if isinstance(val, str):
        return "GEOSPATIAL" in val
    return False


def _harvest_source(pkg: dict):
    """The harvest source title if this package was imported by a CKAN
    harvester, else None if it was created directly on the portal. Harvested
    packages carry a `harvest_source_title` extra (ckanext-harvest)."""
    for extra in pkg.get("extras") or []:
        if extra.get("key") == "harvest_source_title":
            return extra.get("value")
    return None


def _package_count(q: str, fq_parts: list) -> int:
    """rows=0 package_search — just the match count, for summary cards."""
    params = {"rows": 0}
    if q:
        params["q"] = q
    if fq_parts:
        params["fq"] = " AND ".join(fq_parts)
    r = requests.get(f"{config.API_BASE}/package_search", params=params,
                      headers=_api_headers(), timeout=config.REQUEST_TIMEOUT)
    r.raise_for_status()
    return r.json()["result"]["count"]


@app.route("/api/datasets/search")
def datasets_search():
    q        = (freq.args.get("q") or "").strip()
    org      = (freq.args.get("org") or "").strip()
    fmt      = (freq.args.get("format") or "").strip()
    ds_type  = (freq.args.get("type") or "").strip()
    since    = (freq.args.get("since") or "").strip()
    hvd_filter = (freq.args.get("hvd") or "").strip()  # "1" = HVD only, "0" = non-HVD only, "" = all
    harvested_filter = (freq.args.get("harvested") or "").strip()  # "1" = harvested only, "0" = manual only, "" = all
    geo_filter = (freq.args.get("geo") or "").strip()  # "1" = geospatial only, "0" = non-geospatial only, "" = all
    sort_key = (freq.args.get("sort") or "").strip()
    rows     = min(max(int(freq.args.get("rows", 20) or 20), 1), 100)
    start    = max(int(freq.args.get("start", 0) or 0), 0)

    params = {"rows": rows, "start": start}
    if sort_key in _DATASET_SORT_MAP:
        params["sort"] = _DATASET_SORT_MAP[sort_key]
    elif q:
        params["sort"] = "score desc, metadata_modified desc"
    else:
        params["sort"] = "metadata_modified desc"
    if q:
        params["q"] = q

    # Filters shared by every summary-card row (org/format/since), kept
    # separate from the type/hvd/harvested clauses so each row's counts can be
    # scoped to "every other active filter, including the other rows'
    # selections, but not its own split" — see below.
    shared_fq_parts = []
    scope_fq = _scope_fq()
    if scope_fq is not None:
        # Org-scoped user: only their own orgs, whatever `org` asks for.
        if org and not _org_in_scope(org):
            return jsonify({"error": "Forbidden"}), 403
        # fmt/ds_type are interpolated inside quotes below; a quote in either could
        # break out of its clause and OR the scope away.
        if any('"' in v or "\\" in v for v in (fmt, ds_type)):
            return jsonify({"error": "Invalid filter"}), 400
        shared_fq_parts.append(scope_fq)
    if org:
        shared_fq_parts.append(f"organization:{org}")
    if fmt:
        shared_fq_parts.append(f'res_format:"{fmt}"')
    if since:
        try:
            solr_date = datetime.strptime(since, "%Y-%m-%d").strftime("%Y-%m-%dT00:00:00Z")
            shared_fq_parts.append(f"metadata_created:[{solr_date} TO NOW]")
        except ValueError:
            pass  # ignore a malformed date rather than failing the whole search

    type_fq      = f'type:"{ds_type}"'          if ds_type                else None
    hvd_fq       = '-hvd_category:"[]"'        if hvd_filter == "1"       else 'hvd_category:"[]"'          if hvd_filter == "0"       else None
    harvested_fq = "harvest_source_id:[* TO *]" if harvested_filter == "1" else "-harvest_source_id:[* TO *]" if harvested_filter == "0" else None
    geo_fq       = "dcat_type:*GEOSPATIAL*"     if geo_filter == "1"       else "-dcat_type:*GEOSPATIAL*"     if geo_filter == "0"       else None

    fq_parts = list(shared_fq_parts)
    if type_fq:
        fq_parts.append(type_fq)
    if hvd_fq:
        fq_parts.append(hvd_fq)
    if harvested_fq:
        fq_parts.append(harvested_fq)
    if geo_fq:
        fq_parts.append(geo_fq)
    if fq_parts:
        params["fq"] = " AND ".join(fq_parts)

    try:
        r = requests.get(
            f"{config.API_BASE}/package_search",
            params=params,
            headers=_api_headers(),
            timeout=config.REQUEST_TIMEOUT,
        )
        r.raise_for_status()
        data = r.json()
        if not data.get("success"):
            return jsonify({"error": data.get("error", {}).get("message", "CKAN error")}), 502
        result = data["result"]
        datasets = [{
            "name":              p.get("name"),
            "title":             p.get("title") or p.get("name"),
            "type":              p.get("type") or "dataset",
            "org_name":          (p.get("organization") or {}).get("name") or "",
            "org_title":         (p.get("organization") or {}).get("title") or "",
            "num_resources":     len(p.get("resources") or []),
            "metadata_modified": p.get("metadata_modified"),
            "is_hvd":            _is_hvd(p),
            "is_geospatial":     _is_geospatial(p),
            "harvest_source":    _harvest_source(p),
        } for p in result.get("results", [])]

        # Summary-card counts for the Type, HVD, Harvested, and Geospatial
        # rows. Each is scoped to the shared filters + the OTHER rows'
        # current selections, but not its own split, so all card counts stay
        # visible and consistent no matter which cards are currently active.
        # Only computed on a fresh search (start=0), not on infinite-scroll
        # pagination calls, since it can't have changed since the last page.
        type_counts = None
        hvd_count = non_hvd_count = harvested_count = manual_count = None
        geo_count = non_geo_count = None
        if start == 0:
            try:
                type_scope = shared_fq_parts + ([hvd_fq] if hvd_fq else []) + ([harvested_fq] if harvested_fq else []) + ([geo_fq] if geo_fq else [])
                type_params = {"rows": 0, "facet": "true", "facet.field": '["type"]', "facet.limit": 20}
                if q:
                    type_params["q"] = q
                if type_scope:
                    type_params["fq"] = " AND ".join(type_scope)

                def _fetch_type_counts():
                    r_types = requests.get(f"{config.API_BASE}/package_search", params=type_params,
                                            headers=_api_headers(), timeout=config.REQUEST_TIMEOUT)
                    r_types.raise_for_status()
                    items = ((r_types.json()["result"].get("search_facets") or {}).get("type") or {}).get("items") or []
                    return sorted(
                        [{"name": i["name"], "count": i["count"]} for i in items if i.get("name") and i.get("count")],
                        key=lambda x: -x["count"],
                    )

                hvd_scope     = shared_fq_parts + ([type_fq] if type_fq else []) + ([harvested_fq] if harvested_fq else []) + ([geo_fq] if geo_fq else [])
                harvest_scope = shared_fq_parts + ([type_fq] if type_fq else []) + ([hvd_fq] if hvd_fq else []) + ([geo_fq] if geo_fq else [])
                geo_scope     = shared_fq_parts + ([type_fq] if type_fq else []) + ([hvd_fq] if hvd_fq else []) + ([harvested_fq] if harvested_fq else [])

                # These 7 CKAN round-trips are each independent of the
                # others (no card's totals/split depend on another card's
                # result), so running them concurrently takes as long as the
                # slowest single one instead of the sum of all seven -- same
                # pattern already used for the Matomo multi-metric fetches
                # elsewhere in this file.
                with ThreadPoolExecutor(max_workers=7) as pool:
                    f_types         = pool.submit(_fetch_type_counts)
                    f_hvd_total     = pool.submit(_package_count, q, hvd_scope)
                    f_hvd           = pool.submit(_package_count, q, hvd_scope + ['-hvd_category:"[]"'])
                    f_harvest_total = pool.submit(_package_count, q, harvest_scope)
                    f_harvested     = pool.submit(_package_count, q, harvest_scope + ["harvest_source_id:[* TO *]"])
                    f_geo_total     = pool.submit(_package_count, q, geo_scope)
                    f_geo           = pool.submit(_package_count, q, geo_scope + ["dcat_type:*GEOSPATIAL*"])

                    type_counts = f_types.result()
                    hvd_scope_total = f_hvd_total.result()
                    hvd_count = f_hvd.result()
                    non_hvd_count = hvd_scope_total - hvd_count
                    harvest_scope_total = f_harvest_total.result()
                    harvested_count = f_harvested.result()
                    manual_count = harvest_scope_total - harvested_count
                    geo_scope_total = f_geo_total.result()
                    geo_count = f_geo.result()
                    non_geo_count = geo_scope_total - geo_count
            except Exception:
                pass  # summary cards just won't show counts this time

        return jsonify({
            "count":           result.get("count", 0),
            "datasets":        datasets,
            "type_counts":     type_counts,
            "hvd_count":       hvd_count,
            "non_hvd_count":   non_hvd_count,
            "harvested_count": harvested_count,
            "manual_count":    manual_count,
            "geo_count":       geo_count,
            "non_geo_count":   non_geo_count,
        })
    except Exception as exc:
        return jsonify({"error": str(exc)}), 503


# Shared for the same reason as _pm_cache above: a plain per-process dict
# meant each of the 6 gunicorn web workers independently re-queried CKAN's
# facet search on its own first hit instead of sharing one hour-long result.
_dataset_formats_cache = _SharedCache("dataset_formats", {"data": None, "ts": 0})


@app.route("/api/datasets/formats")
def dataset_formats():
    now = time.time()
    scope_fq = _scope_fq()
    if scope_fq is None and _dataset_formats_cache["data"] is not None and now - _dataset_formats_cache["ts"] < 3600:
        return jsonify(_dataset_formats_cache["data"])
    try:
        params = {"rows": 0, "facet": "true", "facet.field": '["res_format"]', "facet.limit": 100}
        if scope_fq is not None:
            params["fq"] = scope_fq  # org-scoped: only their own orgs' formats, never the shared portal-wide cache
        r = requests.get(
            f"{config.API_BASE}/package_search",
            params=params,
            headers=_api_headers(),
            timeout=config.REQUEST_TIMEOUT,
        )
        r.raise_for_status()
        data = r.json()
        if not data.get("success"):
            return jsonify({"error": data.get("error", {}).get("message", "CKAN error")}), 502
        items = ((data["result"].get("search_facets") or {}).get("res_format") or {}).get("items") or []
        formats = sorted(
            [{"name": i["name"], "count": i["count"]} for i in items if i.get("name") and i.get("count")],
            key=lambda x: -x["count"],
        )
        if scope_fq is None:
            _dataset_formats_cache["data"] = formats
            _dataset_formats_cache["ts"] = now
        return jsonify(formats)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 503


@app.route("/api/datasets/<name>")
def dataset_detail(name):
    try:
        r = requests.get(
            f"{config.API_BASE}/package_show",
            params={"id": name},
            headers=_api_headers(),
            timeout=config.REQUEST_TIMEOUT,
        )
        if r.status_code == 404:
            return jsonify({"error": "Dataset not found"}), 404
        r.raise_for_status()
        data = r.json()
        if not data.get("success"):
            return jsonify({"error": data.get("error", {}).get("message", "CKAN error")}), 502
        p = data["result"]
        if not _org_in_scope((p.get("organization") or {}).get("name") or ""):
            return jsonify({"error": "Dataset not found"}), 404
        ds_type = p.get("type") or "dataset"
        resources = [{
            "name":          res.get("name") or res.get("format") or "Resource",
            "format":        res.get("format") or "",
            "url":           res.get("url") or "",
            "last_modified": res.get("last_modified") or res.get("created") or "",
            "ckan_views":    (res.get("tracking_summary") or {}).get("total", 0),
        } for res in p.get("resources", [])]

        # Data services (DCAT-AP type "data-service") have no resources; instead
        # they expose one or more API/endpoint URLs and, sometimes, landing pages.
        endpoints, landing_pages, service_format = [], [], ""
        if ds_type == "data-service":
            raw_endpoints = p.get("endpoint_url") or []
            endpoints = [raw_endpoints] if isinstance(raw_endpoints, str) else list(raw_endpoints)
            raw_landing = p.get("landing_page") or []
            landing_pages = [raw_landing] if isinstance(raw_landing, str) else list(raw_landing)
            service_format = (p.get("format") or "").rstrip("/").rsplit("/", 1)[-1]

        return jsonify({
            "name":              p.get("name"),
            "title":             p.get("title") or p.get("name"),
            "type":              ds_type,
            "notes":             p.get("notes") or "",
            "org_name":          (p.get("organization") or {}).get("name") or "",
            "org_title":         (p.get("organization") or {}).get("title") or "",
            "license_title":     p.get("license_title") or "",
            "tags":              [tag.get("name") for tag in p.get("tags", []) if tag.get("name")],
            "metadata_created":  p.get("metadata_created"),
            "metadata_modified": p.get("metadata_modified"),
            "resources":         resources,
            "endpoints":         endpoints,
            "landing_pages":     landing_pages,
            "service_format":    service_format,
            "is_hvd":            _is_hvd(p),
            "is_geospatial":     _is_geospatial(p),
            "harvest_source":    _harvest_source(p),
            "ckan_views":        (p.get("tracking_summary") or {}).get("total", 0),
        })
    except Exception as exc:
        return jsonify({"error": str(exc)}), 503


# ── HVD compliance check (DCAT-AP-HVD SHACL) ─────────────────────────────────
# Whether a dataset is tagged hvd_category doesn't prove it actually meets
# Regulation (EU) 2023/138's requirements -- that's a self/harvester-declared
# CKAN field. This validates each HVD-tagged dataset's real DCAT-AP RDF export
# against the EU's own SHACL shapes for a genuine, EU-sanctioned structural compliance check.
# DCAT-AP HVD **3.0.1** (SEMIC Recommendation, 2026-10-30; the EU's HVD reporting tool uses it): the four official files are vendored
# unchanged in shacl/hvd-3.0.1/ and merged here. 3.0.1 vs the 3.0.0 this check used before: hvdCategory MUST be the most precise concept,
# Data Service endpointDescription / contactPoint / title are mandatory, a Distribution has EXACTLY ONE of accessService / downloadURL, an
# English title and description (and a bulk download) are WARNINGS, licence mappings are exactMatch / narrowMatch / sameAs only.
_HVD_SHAPES_GRAPH = rdflib.Graph()
for _hvd_part in ("base", "ranges", "usagenotes", "cv"):
    _HVD_SHAPES_GRAPH.parse(
        data=(Path(__file__).parent / "shacl" / "hvd-3.0.1" / f"hvd-SHACL-{_hvd_part}.ttl").read_text(encoding="utf-8"), format="turtle")

_DCATAP_NS = rdflib.Namespace("http://data.europa.eu/r5r/")
_DCAT_NS   = rdflib.Namespace("http://www.w3.org/ns/dcat#")
_DCT_NS    = rdflib.Namespace("http://purl.org/dc/terms/")
_SH_NS     = rdflib.Namespace("http://www.w3.org/ns/shacl#")
_FOAF_NS   = rdflib.Namespace("http://xmlns.com/foaf/0.1/")
_ADMS_NS   = rdflib.Namespace("http://www.w3.org/ns/adms#")
_VCARD_NS  = rdflib.Namespace("http://www.w3.org/2006/vcard/ns#")
_SKOS_NS   = rdflib.Namespace("http://www.w3.org/2004/02/skos/core#")

# DCAT-AP HVD 3.0.0 accepts only these two licence URIs as open (CC BY 4.0 and CC0); a national licence counts when it is mapped to one
# of them. Anything else -- another CC-BY version, CC BY-SA/NC/ND, ODC-By -- is not an HVD-compliant open licence, so the old substring
# markers ("cc_by", "creativecommons.org/licenses/by", ...) that also matched those are gone.
_HVD_OPEN_LICENCES = (
    "http://publications.europa.eu/resource/authority/licence/CC_BY_4_0",
    "http://publications.europa.eu/resource/authority/licence/CC0",
)
# DCAT-AP HVD 3.0.0 on mapping a national licence to the EU vocabulary: prefer skos:exactMatch or owl:sameAs, then skos:broadMatch or
# skos:narrowMatch; "skos:closeMatch is not recommended" and rdfs:seeAlso is not listed. We follow the SPECIFICATION, so those two do NOT
# make a licence open here, although the EU's HVD reporting tool accepts them.
# DCAT-AP HVD 3.0.1 (2026-10-30) then REMOVED broadMatch, closeMatch and seeAlso: only exactMatch, narrowMatch ("more permissive than") and
# owl:sameAs map a licence now.
_LICENCE_MAPPING_PROPS = (_SKOS_NS.exactMatch, _SKOS_NS.narrowMatch, rdflib.OWL.sameAs)

# Concept/service URI -> its parsed RDF graph (or None if unfetchable), kept
# for the process lifetime. HVD category codes repeat across hundreds of
# datasets, so after the first few checks this cache turns most lookups into
# a dict hit instead of a fresh HTTP request. Deliberately a plain
# per-process dict, not _SharedCache -- _hvd_check_one runs inside
# ProcessPoolExecutor workers (see _MP_SPAWN_CONTEXT), each with its own
# independent copy of this, so a handful of common vocab URIs end up fetched
# once per worker process rather than once total for the whole run. Small,
# bounded cost (one-time per worker, not per dataset) not worth adding a
# Redis round-trip to every one of the ~1,000+ per-dataset lookups to avoid.
_hvd_vocab_cache: dict = {}
_hvd_vocab_lock = threading.Lock()

_HVD_CHECK_REFRESH_INTERVAL = 24 * 3600  # scheduled nightly re-check, same cadence as the geo-datasets cache
# Lower than the other CKAN-facing pools (e.g. 15 for the geo-datasets refresh)
# since a full run can be 1,000+ requests rather than ~55 -- keep the burst
# gentle on data.gov.gr rather than maximizing our own throughput.
_HVD_CHECK_CONCURRENCY = 5
# More generous than config.REQUEST_TIMEOUT (used for time-sensitive things
# like health checks) since nothing in this background check is waiting on a
# live user request -- a slow-but-working response shouldn't get counted as
# a failure just because it took longer than a page load would tolerate.
_HVD_CHECK_TIMEOUT = 30
# Bump whenever _hvd_check_one()'s result schema/logic changes (a new field,
# a fixed classifier, etc.) -- metadata_modified alone can't detect "the code
# that produced this cached result is now stale", only "the dataset changed".
# A version bump forces every cached row to be treated as a miss once, so the
# next run re-populates everything with the new/fixed shape.
_HVD_CHECK_VERSION = 9   # 9: the dataset-level licence echo (raw SHACL text) is dropped. 8: rows carry eu_findings (the EU tool's own definitions, hvd_eu_tool.py). 7: judged by the official DCAT-AP HVD 3.0.1 shapes (warnings no longer fail a dataset). 6: rows carry no_bulk_download (a distribution with a dcat:downloadURL is required). 5: licences read the DCAT-AP HVD way (see _license_status); a missing licence no longer flags

def _save_hvd_check_cache(result: dict) -> None: _save_check_cache("hvd", result)
def _load_hvd_check_result(): return _load_check_result("hvd")


# The running check bumps its progress (and its heartbeat) roughly every
# time one dataset finishes -- bounded well under a minute even in the worst
# case (one _HVD_CHECK_TIMEOUT-limited fetch plus SHACL validation). If the
# worker that started a run dies (e.g. a deploy restart mid-run), nothing
# ever touches the heartbeat again, so a long silence reliably means
# "abandoned", not "still working" -- self-heal (see _get_check_status)
# rather than leaving every future run blocked looking like one is
# perpetually in progress.
_HVD_CHECK_STALE_AFTER = 10 * 60


# Thin delegators to the shared implementation (_get/_set/_bump_check_status,
# defined later in this file, in the "Shared quality-check status tracking"
# section) -- kept under their original names since routes and the run loop
# below call them by these names throughout.
def _get_hvd_status() -> dict: return _get_check_status("hvd")
def _set_hvd_status(**fields) -> None: _set_check_status("hvd", **fields)
def _bump_hvd_progress(completed: int) -> bool: return _bump_check_progress("hvd", completed)




def _fetch_vocab_graph(url: str):
    """The vocabulary document at `url` parsed into a graph, or None if it could not be fetched/parsed."""
    try:
        r = requests.get(url, timeout=_HVD_CHECK_TIMEOUT,
                          headers={"Accept": "application/rdf+xml", "User-Agent": "DataGovGR-Dashboard/1.0"})
        r.raise_for_status()
        g = rdflib.Graph()
        g.parse(data=r.text, format="xml")
        return g
    except Exception:
        return None


def _get_vocab_graph(url: str):
    """The WHOLE parsed document, cached for the life of the process. Only for the HVD check, which merges whole
    documents but touches a handful of distinct URLs (categories, API, licenses). The DCAT-AP / GeoDCAT-AP checks must
    not use it -- see _get_vocab_node_facts."""
    with _hvd_vocab_lock:
        if url in _hvd_vocab_cache:
            return _hvd_vocab_cache[url]
    g = _fetch_vocab_graph(url)
    with _hvd_vocab_lock:
        _hvd_vocab_cache[url] = g
    return g


# The DCAT-AP check dereferences a vocabulary document for every distinct language, license, theme, file type, place...
# a dataset mentions, but uses ONLY the triples about that one node. Caching each whole parsed document (some are whole
# concept schemes: file types, languages, countries, corporate bodies -- many MB as rdflib graphs) made each of the 5
# validation subprocesses grow ~11 MB a minute (190 -> 248 MB in 4.5 minutes, web service 1.87 -> 2.14 GB), which would have
# hit the unit's 5 GB limit well before the 23,000 datasets were done. So keep just the node's own triples, and bound it.
_vocab_facts_cache: "OrderedDict" = OrderedDict()
_VOCAB_FACTS_MAX = 20000


def _get_vocab_node_facts(ref: "rdflib.URIRef"):
    """The triples whose subject is `ref`, from its dereferenced document (None if it could not be fetched). The parsed
    document is dropped immediately; a failed lookup is remembered too, so it is not retried for every dataset."""
    url = str(ref)
    with _hvd_vocab_lock:
        if url in _vocab_facts_cache:
            _vocab_facts_cache.move_to_end(url)
            return _vocab_facts_cache[url]
    g = _fetch_vocab_graph(url)
    facts = tuple(g.triples((ref, None, None))) if g is not None else None
    del g
    with _hvd_vocab_lock:
        _vocab_facts_cache[url] = facts
        while len(_vocab_facts_cache) > _VOCAB_FACTS_MAX:
            _vocab_facts_cache.popitem(last=False)
    return facts


def _augment_with_vocab(graph: "rdflib.Graph") -> None:
    """Merge in the actual RDF for every hvdCategory/accessService/license URI
    this dataset references. Without this, SHACL validates those terms'
    *typing* blind: a dataset's own RDF export only references e.g. its HVD
    category or license by URI, so a legitimate EU category code or canonical
    license URI fails skos:Concept/skos:inScheme or license-vocabulary-match
    checks simply because its definition triples live in a separate document
    (confirmed by testing: this exact fix made real category-code violations
    disappear while leaving genuine gaps intact)."""
    refs = (set(graph.objects(None, _DCATAP_NS.hvdCategory))
            | set(graph.objects(None, _DCAT_NS.accessService))
            | set(graph.objects(None, _DCT_NS.license)))
    for ref in refs:
        if not isinstance(ref, rdflib.URIRef):
            continue
        vocab_graph = _get_vocab_graph(str(ref))
        if vocab_graph is not None:
            graph += vocab_graph


def _norm_iri(value) -> str:
    return str(value).strip().rstrip("/").lower().replace("https://", "http://", 1)


_HVD_OPEN_LICENCES_NORM = {_norm_iri(u) for u in _HVD_OPEN_LICENCES}


def _licence_is_open(graph: "rdflib.Graph", licence) -> bool:
    """True when `licence` is CC BY 4.0 / CC0, or is mapped to one of them (skos:exactMatch/narrowMatch/broadMatch, owl:sameAs --
    see _LICENCE_MAPPING_PROPS) -- up to three hops through the licence documents already merged into the graph."""
    seen, frontier = {_norm_iri(licence)}, [licence]
    for _ in range(4):
        nxt = []
        for node in frontier:
            if _norm_iri(node) in _HVD_OPEN_LICENCES_NORM:
                return True
            targets = [o for prop in _LICENCE_MAPPING_PROPS for o in graph.objects(node, prop)]
            targets += list(graph.subjects(rdflib.OWL.sameAs, node))
            for target in targets:
                if isinstance(target, rdflib.URIRef) and _norm_iri(target) not in seen:
                    seen.add(_norm_iri(target))
                    nxt.append(target)
        frontier = nxt
    return False


def _license_status(graph: "rdflib.Graph") -> str:
    """"open" / "non_open" / "missing", read the way DCAT-AP HVD 3.0.0 (and the EU's HVD reporting tool) read it:
      * only dct:license counts (dct:rights does not), and ONLY on a distribution or a data service -- a dataset's own licence is not read;
      * a distribution's licence matters when it is a bulk download (has a dcat:downloadURL): stated and not open -> "non_open";
      * a data service's own licence, else the licence of the distribution that points to it (dcat:accessService), likewise;
      * no licence anywhere is only "missing" -- a recommendation for a distribution and optional for a service, not a failure."""
    open_seen = False
    for dist in set(graph.subjects(rdflib.RDF.type, _DCAT_NS.Distribution)):
        bulk = any(True for _ in graph.objects(dist, _DCAT_NS.downloadURL))
        for lic in graph.objects(dist, _DCT_NS.license):
            if _licence_is_open(graph, lic):
                open_seen = True
            elif bulk:
                return "non_open"
    for service in set(graph.subjects(rdflib.RDF.type, _DCAT_NS.DataService)):
        own = list(graph.objects(service, _DCT_NS.license))
        if not own:
            own = [lic for dist in graph.subjects(_DCAT_NS.accessService, service) for lic in graph.objects(dist, _DCT_NS.license)]
        for lic in own:
            if _licence_is_open(graph, lic):
                open_seen = True
            else:
                return "non_open"
    return "open" if open_seen else "missing"


# Generic administrative words stripped before comparing a dataset's RDF
# dct:publisher name against CKAN's organization title -- without this,
# e.g. "Δήμος Ρόδου" vs "Δήμος Πειραιώς" would appear to match on "Δήμος"
# alone. Not exhaustive, just the terms common enough in Greek/EU public
# bodies to otherwise cause false negatives.
_PUBLISHER_MISMATCH_STOPWORDS = {
    "δημος", "δημου", "δημων", "περιφερεια", "περιφερειας", "περιφερειακη", "περιφερειακης",
    "υπουργειο", "υπουργειου", "γενικη", "γενικης", "γραμματεια", "γραμματειας",
    "διευθυνση", "διευθυνσης", "τμημα", "τμηματος", "οργανισμος", "οργανισμου",
    "εθνικο", "εθνικος", "εθνικη", "εθνικης", "κεντρο", "κεντρου", "αρχη", "αρχης",
    "φορεας", "φορεα", "and", "of", "the", "ministry", "general", "secretariat",
    "directorate", "department", "national", "organization", "authority",
}


def _publisher_mismatch(publisher_name: str, org_title: str) -> bool:
    """True when a dataset's RDF dct:publisher name shares no meaningful word
    with CKAN's own organization title -- catches metadata where a data
    owner typed a contact person's name into the publisher field instead of
    the organization's name (confirmed to happen on real data.gov.gr
    datasets: dct:publisher/foaf:name held a staff member's name while
    CKAN's organization record correctly showed "Περιφέρεια Νοτίου Αιγαίου").
    Token-overlap based rather than exact-match, since legitimate publisher
    names often differ from the org title in wording/case (e.g. a longer
    department name) without actually being wrong."""
    if not publisher_name or not org_title:
        return False

    def tokens(s):
        return {w for w in _search_normalize(s).split() if len(w) >= 3 and w not in _PUBLISHER_MISMATCH_STOPWORDS}

    pub_tokens, org_tokens = tokens(publisher_name), tokens(org_title)
    if not pub_tokens or not org_tokens:
        return False
    return pub_tokens.isdisjoint(org_tokens)


# Plain-language label for each RDF property the HVD shapes actually check,
# keyed by the property's local name -- used to translate a raw pySHACL
# result (which otherwise dumps SHACL jargon like "Node Kind" or a full
# property-path expression) into a sentence a non-technical reader can act
# on, without having to hand-write a mapping for every literal message text.
_HVD_PATH_LABELS = {
    "applicableLegislation": "the applicable EU legislation citation",
    "hvdCategory":           "the HVD category classification",
    "servesDataset":         "the link back to the dataset this API serves",
    "endpointURL":           "the API's endpoint URL",
    "endpointDescription":   "the API's endpoint documentation",
    "contactPoint":          "the contact point",
    "title":                 "the title",
    "description":           "the description",
    "page":                  "the documentation/reference page",
    "rights":                "the rights statement",
    "license":               "the license",
    "conformsTo":            "the standard/specification it conforms to",
    "distribution":          "at least one distribution (downloadable file/API)",
    "inSeries":               "the dataset series it belongs to",
    "hasEmail":               "the contact point's email address",
    "hasURL":                 "the contact point's web address",
    "inScheme":               "the vocabulary/scheme reference",
    "accessService":          "the linked API (access service)",
    "accessURL":              "the API's access URL",
}

# The license-vocabulary-match warning has no resultPath (it's a Node-level
# `sh:or` over several equivalence predicates), so it's recognised by these
# predicate names appearing together in pySHACL's generated message instead.
_LICENSE_VOCAB_MARKERS = ("skos:exactMatch", "owl:sameAs", "skos:narrowMatch")


def _generic_property_message(path_s: str, comp, path_labels: dict) -> str | None:
    """Fallback phrasing shared by every SHACL check: translate a constraint
    on a known property into a plain sentence based on which kind of
    constraint failed, using each check's own path->label dictionary. Returns
    None if the property isn't in path_labels, so the caller can fall back to
    the raw pySHACL message instead of a generic "Issue with None." string."""
    local = path_s.rsplit("#", 1)[-1].rsplit("/", 1)[-1] if path_s else ""
    label = path_labels.get(local)
    if not label:
        return None
    if comp == _SH_NS.MinCountConstraintComponent:
        return f"Missing {label}."
    if comp == _SH_NS.NodeKindConstraintComponent:
        return f"{label[0].upper()}{label[1:]} isn't a properly linked resource (a plain value instead of a URI)."
    if comp == _SH_NS.ClassConstraintComponent:
        return f"{label[0].upper()}{label[1:]} doesn't reference the expected type of resource."
    if comp == _SH_NS.DatatypeConstraintComponent:
        return f"{label[0].upper()}{label[1:]} has the wrong data type."
    return f"Issue with {label}."


def _friendly_shacl_message(path_s: str, comp, raw_msg: str) -> str:
    # --- DCAT-AP HVD 3.0.1 rules ---
    if comp == _SH_NS.XoneConstraintComponent and "downloadURL" in raw_msg:
        return ("A distribution must be EITHER a bulk download (it has a download URL) OR give access to an API (it has an access service) "
                "-- not both and not neither. Split it into two distributions.")
    if "most granular" in raw_msg or (path_s.endswith("hvdCategory") and comp == _SH_NS.NodeConstraintComponent):
        return "The HVD category isn't the most precise one: choose its most specific sub-category (a narrower category exists)."
    if comp == _SH_NS.QualifiedMinCountConstraintComponent and path_s.endswith(("title", "description")):
        which = "description" if path_s.endswith("description") else "title"
        return f"There is no English {which} (HVD reporting requires one; the EU's translation service can also add it)."
    if comp == _SH_NS.DatatypeConstraintComponent and path_s.endswith(("title", "description")):
        return "The text has no language tag (it must be a language-tagged text, e.g. @el or @en)."
    if comp == _SH_NS.OrConstraintComponent and (("license" in raw_msg and "rights" in raw_msg) or "LicenceShape" in raw_msg):
        return "No licence and no rights statement: HVD requires legal information on every distribution and API."
    if comp == _SH_NS.OrConstraintComponent and ("hasEmail" in raw_msg or "hasURL" in raw_msg):
        return "The contact point has neither an email address nor a web address (recommended)."

    if "applicableLegislation" in path_s:
        if comp == _SH_NS.ClassConstraintComponent:
            return ("The cited legislation isn't linked to a recognized EU legal "
                     "resource (ELI) — likely plain text instead of the official reference.")
        return "The applicable HVD legislation isn't cited as a properly linked legal resource."

    if "accessService" in path_s or "accessService" in raw_msg:
        if comp == _SH_NS.MinCountConstraintComponent:
            return "No API (data access service) is linked to this dataset, as HVD rules require."
        if comp == _SH_NS.ClassConstraintComponent:
            return "An API is linked, but it isn't described as a proper dcat:DataService."
        if comp == _SH_NS.NodeKindConstraintComponent:
            return "An API is linked, but only inline — it has no stable web address of its own."

    if any(marker in raw_msg for marker in _LICENSE_VOCAB_MARKERS):
        return "The dataset's license couldn't be matched to a known open-license entry in the EU's vocabulary."

    return _generic_property_message(path_s, comp, _HVD_PATH_LABELS) or raw_msg or "Unrecognized SHACL validation issue."


def _dedupe_shacl_details(entries: list) -> list:
    """Collapses identical (severity, friendly message) entries -- the same
    underlying gap is often reported once per RDF node it's missing from
    (e.g. once for the dataset, once for its distribution), which would
    otherwise show as several literally-identical bullet points. Shared by
    every SHACL-based check (HVD, DCAT-AP), not HVD-specific despite the
    entries' shape coming from HVD's classifier originally."""
    deduped, index = [], {}
    for e in entries:
        key = (e["severity"], e["message"], e.get("category"))
        if key in index:
            index[key]["count"] += 1
        else:
            entry = dict(e, count=1)
            index[key] = entry
            deduped.append(entry)
    return deduped


import hvd_eu_tool   # the EU HVD reporting tool's own findings (a second, tool-definition view beside the spec-based one)

# The EU authority licence documents are merged into the graph so a licence can be recognised (_augment_with_vocab); DCAT-AP HVD 3.0.1's own
# LicenseDocument shape then objects to THE EU'S document (it carries two skos:exactMatch, targets that are not typed skos:Concept). That is
# vocabulary data we merged, not the provider's metadata, so results about those nodes are dropped.
_EU_LICENCE_AUTHORITY = "http://publications.europa.eu/resource/authority/licence/"


def _hvd_shape_owner(shape) -> str:
    """The node shape a result's source shape belongs to (dcat:DatasetShape, dcat:DistributionShape, ...), found through sh:property. In 3.0.1
    the property shapes are blank nodes or named like `...#dcat:DatasetShape/API`, so a plain suffix test on the shape does not work; a
    node-level shape (an sh:or / sh:xone one) has no owner and is returned as is."""
    node = shape
    if isinstance(node, rdflib.URIRef) and "/.well-known/genid/" in str(node):
        node = node.de_skolemize()   # pyshacl may hand a blank-node shape back as a skolemized IRI
    owner = _HVD_SHAPES_GRAPH.value(predicate=_SH_NS.property, object=node)
    return str(owner if owner is not None else shape)


def _classify_shacl_results(results_graph: "rdflib.Graph"):
    """-> (violations, warnings, legal_citation_issue, no_api_access). A Warning (DCAT-AP HVD 3.0.1: no English title or description, no
    distribution at all, contact point / licence-mapping recommendations) is reported but never fails a dataset."""
    violations, warnings = [], []
    legal_citation_issue = False
    no_api_access = False
    for r in results_graph.subjects(rdflib.RDF.type, _SH_NS.ValidationResult):
        if str(results_graph.value(r, _SH_NS.focusNode) or "").startswith(_EU_LICENCE_AUTHORITY):
            continue   # about the EU's own licence document, which we merged in -- not the provider's data
        if "most granular" in str(results_graph.value(r, _SH_NS.resultMessage) or ""):
            continue   # the nested detail of the hvdCategory node check: the outer result on the dataset/API already reports it, once
        sev   = results_graph.value(r, _SH_NS.resultSeverity)
        msg   = results_graph.value(r, _SH_NS.resultMessage)
        path  = results_graph.value(r, _SH_NS.resultPath)
        shape = results_graph.value(r, _SH_NS.sourceShape)
        comp  = results_graph.value(r, _SH_NS.sourceConstraintComponent)
        path_s  = str(path) if isinstance(path, rdflib.URIRef) else ""
        owner_s = _hvd_shape_owner(shape)
        raw_msg = str(msg) if msg else ""
        entry = {
            "severity":    "violation" if sev == _SH_NS.Violation else "warning",
            "path":        path_s or None,
            "message":     _friendly_shacl_message(path_s, comp, raw_msg),
            "raw_message": raw_msg,
        }
        if sev == _SH_NS.Violation:
            violations.append(entry)
            # DataServiceShape carries its own, separate applicableLegislation
            # requirement (the accompanying API must independently cite the
            # regulation) -- a real violation, but a different one from "this
            # dataset cites legislation as free text instead of a linked
            # resource". Only DatasetShape/DistributionShape violations on
            # this path mean the dataset's OWN citation is malformed;
            # confirmed against a real dataset with a properly-linked
            # eli:LegalResource citation that was wrongly flagged before this
            # fix, solely because its accompanying DataService lacked one.
            if path_s.endswith("applicableLegislation") and (owner_s.endswith("dcat:DatasetShape") or owner_s.endswith("dcat:DistributionShape")):
                legal_citation_issue = True
            # The MinCount("has an accessService, or is served by one") check
            # uses a compound SHACL property-path as resultPath (not a plain
            # URI), so it's matched by its stable shape name instead. That
            # same shape also carries a separate NodeKind(IRI) constraint,
            # which fires when an accessService *is* present but expressed as
            # a blank node rather than its own IRI (common in practice --
            # e.g. an API described inline instead of minted its own stable
            # URI). That's a real but distinct metadata gap, not "no API
            # access" -- only the MinCount failure means one is genuinely
            # absent, confirmed against a real dataset that has an inline
            # (blank-node) API and was wrongly flagged before this fix.
            # (3.0.1: that compound-path property shape is a blank node, so it is recognised by its path being a blank node + MinCount.)
            if isinstance(path, rdflib.BNode) and comp == _SH_NS.MinCountConstraintComponent and owner_s.endswith("dcat:DatasetShape"):
                no_api_access = True
        else:
            warnings.append(entry)
    # The Dataset's own "some distribution/service carries legal information" shape (an sh:or over the *LicenceShape shapes) fires on top of the
    # per-distribution/API result for the same gap and, unrecognised, showed as raw SHACL text ("Node <...> must conform to one or more shapes in
    # [...ServiceLicenceShape...]"). When the per-node results already report it, drop the dataset-level echo; on its own it stays (friendly wording).
    _LIC = "No licence and no rights statement"
    for bucket in (violations, warnings):
        echoes = [e for e in bucket if e["message"].startswith(_LIC) and "LicenceShape" in e["raw_message"]]
        if echoes and any(e["message"].startswith(_LIC) and e not in echoes for e in bucket):
            for e in echoes:
                bucket.remove(e)
    return violations, warnings, legal_citation_issue, no_api_access


def _fetch_dataset_rdf_graph(name: str, timeout: int) -> "rdflib.Graph":
    """Fetches and parses one dataset's RDF/XML export, retrying once (after
    a short pause) on any failure before giving up. Confirmed in practice
    during a full recrawl: a batch of datasets failing to fetch on the first
    pass all succeeded when the check was simply run again -- data.gov.gr
    itself getting momentarily overwhelmed by the burst, not a real per
    -dataset problem. One retry here means that self-heals automatically
    instead of needing someone to notice and manually re-run the check."""
    url = f"{config.PORTAL_BASE}/dataset/{name}.rdf"
    last_exc = None
    for attempt in range(2):
        try:
            r = requests.get(url, timeout=timeout,
                              headers={"Accept": "application/rdf+xml", "User-Agent": "DataGovGR-Dashboard/1.0"})
            r.raise_for_status()
            graph = rdflib.Graph()
            graph.parse(data=r.text, format="xml")
            return graph
        except Exception as exc:
            last_exc = exc
            if attempt == 0:
                time.sleep(2)
    raise last_exc


def _hvd_check_one(name: str) -> dict:
    """Never raises -- returns {"name": name, "error": ...} instead of letting
    an exception cross the ProcessPoolExecutor process boundary. A malformed
    literal elsewhere in a dataset's RDF (or in a shared vocabulary resource
    _augment_with_vocab merges in, cached per pool-worker-process) can make
    rdflib/pyshacl raise while casting/validating -- confirmed against a real
    dataset pulling in a shared vocab reference with a 5-digit-year xsd:date
    ("52026-10-13") instead of a normal 4-digit one. Catching it here, not
    just at the caller, means it can only ever fail *this* dataset's check --
    not risk leaving anything (this worker's own state, its vocab cache)
    corrupted for whatever other dataset the same pool worker checks next."""
    try:
        graph = _fetch_dataset_rdf_graph(name, _HVD_CHECK_TIMEOUT)
        _augment_with_vocab(graph)

        _conforms, results_graph, _ = pyshacl.validate(
            graph, shacl_graph=_HVD_SHAPES_GRAPH, advanced=True, inference="rdfs", debug=False,
        )
        violations, warnings, legal_citation_issue, no_api_access = _classify_shacl_results(results_graph)
        conforms = not violations   # pyshacl's own flag would also fail the dataset for a Warning

        title = None
        for t in graph.objects(None, _DCT_NS.title):
            title = str(t)
            break

        publisher_name = None
        for publisher in graph.objects(None, _DCT_NS.publisher):
            name_lit = graph.value(publisher, _FOAF_NS.name)
            if name_lit:
                publisher_name = str(name_lit)
                break

        # DCAT-AP HVD: "Bulk downloads should be encoded as a Distribution" -- a STRONG RECOMMENDATION. The shapes only warn when a dataset has no
        # distribution AT ALL (and require every distribution to be a bulk download OR an API, exactly one); a dataset none of whose distributions
        # has a dcat:downloadURL is reported here (a warning entry, a card, an icon, a filter, the export) but is NOT made non-compliant.
        no_bulk_download = not any(True for _ in graph.subjects(_DCAT_NS.downloadURL, None))
        # The same dataset judged by the EU HVD reporting tool's OWN definitions (hvd_eu_tool.py): what the tool will report, beside the spec-based result.
        eu_findings = {k: v for k, v in hvd_eu_tool.evaluate(graph).items() if v}
        details = _dedupe_shacl_details(violations + warnings)
        if no_bulk_download:
            details.append({"severity": "warning", "path": str(_DCAT_NS.downloadURL), "count": 1,
                            "message": "No bulk download (recommended): none of the distributions has a download URL; the HVD specification strongly recommends offering one.",
                            "raw_message": "no dcat:downloadURL on any distribution"})
        return {
            "name":                 name,
            "title":                title or name,
            "publisher_name":       publisher_name or "",
            "conforms":             conforms,
            "violation_count":      len(violations),
            "warning_count":        len(warnings) + (1 if no_bulk_download else 0),
            "legal_citation_issue": legal_citation_issue,
            "no_api_access":        no_api_access,
            "no_bulk_download":     no_bulk_download,
            "eu_findings":          eu_findings,
            "license_status":       _license_status(graph),
            "details":              details,
        }
    except Exception as exc:
        return {"name": name, "error": str(exc)}


def _org_title_by_slug() -> dict:
    """{org slug: title} from the orgs cache (filled from CKAN's organization_list if it is
    still cold) -- the quality checks' dataset listers need it because a package_search
    restricted with `fl` returns the organization as a bare slug, not an object."""
    if not _orgs_cache.get("data"):
        try:
            _fetch_orgs_quick()
        except Exception:
            pass
    return {o["name"]: o.get("title") or o["name"] for o in (_orgs_cache.get("data") or []) if o.get("name")}


def _package_org(p: dict, titles: dict):
    """(org slug, org title) of a package_search result, whichever shape CKAN used: the full
    `organization` object, or -- when the query restricts fields with `fl` -- just the
    organization's slug as a string (which is what crashed the checks with "'str' object has
    no attribute 'get'")."""
    org = p.get("organization")
    if isinstance(org, dict):
        return org.get("name") or "", org.get("title") or ""
    slug = org if isinstance(org, str) else ""
    return slug, titles.get(slug, slug)


# The portal holds three CKAN package types: "dataset", "data-service" and "decision" (2026-11-12: 22,952 / 127 / 110). The
# quality checks cover datasets AND data services -- each is told apart in the results (`pkg_type`) and reported on its own,
# never blended into one pass rate -- and skip decisions (not a DCAT class). package_search does not return a package's `type`
# through `fl`, so each type is listed with its own `fq` and tagged from the query that found it.
_CHECKED_PACKAGE_TYPES = ("dataset", "data-service")


def _list_packages(extra_fq: str = "") -> list:
    """[{"name", "metadata_modified", "org_title", "org_slug", "pkg_type"}, ...] for every checked package type, optionally
    narrowed by `extra_fq` (a Solr filter such as the HVD or geospatial one). A name is listed once (CKAN's paging can shift
    while we read it)."""
    items, seen = [], set()
    titles = _org_title_by_slug()
    for pkg_type in _CHECKED_PACKAGE_TYPES:
        fq = f'type:"{pkg_type}"' + (f" AND {extra_fq}" if extra_fq else "")
        start, batch = 0, 100
        while True:
            r = requests.get(
                f"{config.API_BASE}/package_search",
                params={"rows": batch, "start": start, "fq": fq, "fl": "name,metadata_modified,organization"},
                headers=_api_headers(), timeout=config.REQUEST_TIMEOUT,
            )
            r.raise_for_status()
            data = r.json()
            if not data.get("success"):
                break
            results = data["result"]["results"]
            if not results:
                break
            for p in results:
                if not p.get("name") or p["name"] in seen:
                    continue
                seen.add(p["name"])
                slug, title = _package_org(p, titles)
                items.append({"name": p["name"], "metadata_modified": p.get("metadata_modified"),
                              "org_title": title, "org_slug": slug, "pkg_type": pkg_type})
            start += batch
            if start >= data["result"]["count"]:
                break
    return items


def _list_hvd_datasets() -> list:
    """Every currently HVD-tagged dataset or data service -- one bulk paginated listing, used both to know what to check and
    to detect which ones actually changed since the last check. org_title/org_slug come from CKAN's own organization
    record, NOT from the dataset's dct:publisher RDF field -- that field is free text set by each data owner and is often
    wrong (e.g. a contact person's name instead of the organization), so it's unusable for grouping."""
    return _list_packages('-hvd_category:"[]"')


# The two hooks below are HVD's contribution to the shared _do_run_check
# engine (see the "Shared quality-check status tracking + routes" section):
# every checked dataset (cache-reused or freshly fetched) needs its
# publisher_mismatch recomputed against the *current* org_title (an org
# rename shouldn't require a full re-check to be reflected), and HVD keeps
# every checked dataset -- not just non-conforming ones -- so the UI can
# offer a "show compliant datasets" toggle, with `flagged` marking which
# ones actually have an issue (DCAT-AP/GeoDCAT-AP only ever show flagged
# datasets, so they don't need either of these).
def _hvd_augment_row(result: dict, d: dict) -> None:
    result["org_title"] = d.get("org_title", "")
    result["org_slug"] = d.get("org_slug", "")
    result["pkg_type"] = d.get("pkg_type") or "dataset"
    result["publisher_mismatch"] = _publisher_mismatch(result.get("publisher_name", ""), result["org_title"])


def _hvd_summary_extra(checked: list) -> dict:
    """{"eu_tool": {finding id: {"items": n, "datasets": m}}}: the EU HVD reporting tool's own findings (hvd_eu_tool.py) summed over the run --
    `items` in the tool's unit (datasets / distributions / APIs), `datasets` = how many dataset rows carry the finding."""
    eu: dict = {}
    for r in checked:
        for fid, n in (r.get("eu_findings") or {}).items():
            e = eu.setdefault(fid, {"items": 0, "datasets": 0})
            e["items"] += n
            e["datasets"] += 1
    return {"eu_tool": eu}


def _eu_findings_text(d: dict) -> str:
    """The row's EU-tool findings as readable text, in the tool's own order (for the Excel export)."""
    found = d.get("eu_findings") or {}
    return "; ".join(f"{label}" + (f" (x{found[fid]})" if found[fid] > 1 else "")
                     for fid, _scope, label in hvd_eu_tool.FINDINGS if found.get(fid))


def _hvd_finalize_datasets(checked: list) -> list:
    for r in checked:
        r["flagged"] = bool(
            r["legal_citation_issue"] or r["no_api_access"] or r["license_status"] == "non_open"
            or not r["conforms"]
        )   # publisher_mismatch is only an advisory (our own heuristic, not a rule of the spec): it does not flag a dataset
    checked.sort(key=lambda r: (not r["flagged"], -r["violation_count"]))
    return checked


def _do_run_hvd_check() -> None: _do_run_check("hvd")


_HVD_EXPORT_PREDICATES = {
    "compliant":            lambda d: not d.get("flagged", True),
    "non_conforming":       lambda d: not d.get("conforms"),
    "legal_citation_issue": lambda d: bool(d.get("legal_citation_issue")),
    "no_api_access":        lambda d: bool(d.get("no_api_access")),
    "no_bulk_download":     lambda d: bool(d.get("no_bulk_download")),
    "license_missing":      lambda d: d.get("license_status") == "missing",
    "license_non_open":     lambda d: d.get("license_status") == "non_open",
    "publisher_mismatch":   lambda d: bool(d.get("publisher_mismatch")),
    "data_service":         lambda d: d.get("pkg_type") == "data-service",
}
_HVD_LICENSE_STATUS_LABELS = {"missing": "Missing", "non_open": "Not confirmed open", "open": "Open"}


# ── DCAT-AP compliance check (base DCAT-AP + MDR vocabulary SHACL) ──────────
# Unlike the HVD check above (only the ~1,100 HVD-tagged datasets against
# HVD-specific rules), this validates *every* dataset on the portal
# (~22,600+) against the EU's baseline DCAT-AP structural shapes plus the
# MDR controlled-vocabulary shapes (both vendored from SEMICeu's
# dcat-ap_shacl repo) -- the same rules data.europa.eu itself checks
# harvested metadata against. Same incremental-caching/background-check/
# DB-backed-status architecture as the HVD check, just scoped to the whole
# catalog instead of one tag.
_DCAT_SHAPES_GRAPH = rdflib.Graph()
_DCAT_SHAPES_GRAPH.parse(
    data=(Path(__file__).parent / "shacl" / "dcat-ap.shapes.ttl").read_text(encoding="utf-8"), format="turtle")
# The controlled-vocabulary (MDR) shapes are parsed on their own and every node in them is marked, so a validation
# result can be told apart by the shape it came from. Their property shapes are blank nodes, so the old test (an
# "mdrcv" substring in the shape's IRI) never matched: NO dataset was ever flagged vocabulary_issue and every
# vocabulary finding was reported as structural (found 2026-11-02: 23,001 structural / 0 vocabulary).
_VOCAB_SHAPE_MARK = rdflib.URIRef("urn:monitor:from-mdr-vocabulary-shapes")
_mdr_vocab_shapes = rdflib.Graph()
_mdr_vocab_shapes.parse(
    data=(Path(__file__).parent / "shacl" / "dcat-ap-mdr-vocabularies.shapes.ttl").read_text(encoding="utf-8"), format="turtle")
for _node in set(_mdr_vocab_shapes.subjects()):
    _mdr_vocab_shapes.add((_node, _VOCAB_SHAPE_MARK, rdflib.Literal(True)))
_DCAT_SHAPES_GRAPH += _mdr_vocab_shapes
# SEMIC's DCAT-AP shapes name each node shape after the class it describes (dcat:Dataset, dcat:Distribution, ...)
# and get their target from the DCAT ontology's own `a rdfs:Class` (SHACL's implicit class target). That
# ontology isn't vendored, so as shipped NONE of the shapes had a target and the whole check validated nothing:
# it reported every dataset as conforming -- even one with no title -- while data.europa.eu, running the same
# rules, flagged ~158k violations (found by comparing the two on the MQA tab, 2026-10-22). State the targets.
for _shape in (_DCAT_NS.Catalog, _DCAT_NS.CatalogRecord, _DCAT_NS.Dataset, _DCAT_NS.Distribution):
    _DCAT_SHAPES_GRAPH.add((_shape, _SH_NS.targetClass, _shape))

# Four node-kind rules data.europa.eu's DCAT-AP validation applies and the vendored SEMIC shapes do not state (found 2026-11-12 by
# sampling the EU's own violation list for our catalogue, 30,000 of its 161,554 rows). Each message below is the EU's, with a real value:
#   dcatap:applicableLegislation   NodeKind[IRI]            Expected IRI for "ν.4270/2014"                 (~1,900 findings: a law cited as text)
#   dct:identifier                 NodeKind[Literal]        Expected Literal for <http://semantics.gr/..>  (an IRI where text belongs)
#   dct:language (distribution)    NodeKind[BlankNodeOrIRI] Expected BlankNodeOrIRI for "el"               (text where an IRI belongs)
#   dcat:mediaType                 NodeKind[BlankNodeOrIRI] Expected BlankNodeOrIRI for "cif/ xml"
# All four are structural (a wrong kind of value, like dct:format), so they count toward compliance.
_DCATAP_NS_APPLICABLE = rdflib.URIRef("http://data.europa.eu/r5r/applicableLegislation")
for _cls, _path, _kind, _what in (
    (_DCAT_NS.Dataset,      _DCATAP_NS_APPLICABLE,        _SH_NS.IRI,             "the applicable legislation must be an IRI (a link to the law), not text"),
    (_DCAT_NS.Distribution, _DCATAP_NS_APPLICABLE,        _SH_NS.IRI,             "the applicable legislation must be an IRI (a link to the law), not text"),
    (_DCAT_NS.Dataset,      rdflib.URIRef("http://purl.org/dc/terms/identifier"), _SH_NS.Literal, "the identifier must be a literal, not an IRI"),
    (_DCAT_NS.Distribution, rdflib.URIRef("http://purl.org/dc/terms/language"),   _SH_NS.BlankNodeOrIRI, "the language must be a resource (an EU language IRI), not text"),
    (_DCAT_NS.CatalogRecord, rdflib.URIRef("http://purl.org/dc/terms/language"),  _SH_NS.BlankNodeOrIRI, "the language must be a resource (an EU language IRI), not text"),
    (_DCAT_NS.Distribution, _DCAT_NS.mediaType,           _SH_NS.BlankNodeOrIRI,  "the media type must be a resource (an IANA media-type IRI), not text"),
):
    _ps = rdflib.BNode()
    _DCAT_SHAPES_GRAPH.add((_cls, _SH_NS.property, _ps))
    _DCAT_SHAPES_GRAPH.add((_ps, _SH_NS.path, _path))
    _DCAT_SHAPES_GRAPH.add((_ps, _SH_NS.nodeKind, _kind))
    _DCAT_SHAPES_GRAPH.add((_ps, _SH_NS.severity, _SH_NS.Violation))
    _DCAT_SHAPES_GRAPH.add((_ps, _SH_NS.message, rdflib.Literal(_what, lang="en")))

# The vendored SEMIC file has NO dcat:DataService shape (the HVD and GeoDCAT-AP files do), so a data service had nothing to be
# checked against. The DCAT-AP 3 mandatory properties of a data service are its title and its endpoint URL; those are stated here
# and used ONLY for a graph whose top-level resource is a data service (see _export_root_kind) -- not for the data services nested
# in a dataset's graph (dcat:accessService), which keep being judged the way they always were.
_DCAT_SERVICE_SHAPES_GRAPH = rdflib.Graph()
_DCAT_SERVICE_SHAPES_GRAPH += _DCAT_SHAPES_GRAPH
_DCAT_SERVICE_SHAPES_GRAPH.parse(format="turtle", data="""
@prefix sh:   <http://www.w3.org/ns/shacl#> .
@prefix dcat: <http://www.w3.org/ns/dcat#> .
@prefix dct:  <http://purl.org/dc/terms/> .
<urn:monitor:dcat-ap-3:DataServiceShape> a sh:NodeShape ;
    sh:targetClass dcat:DataService ;
    sh:property [ sh:path dct:title ; sh:minCount 1 ; sh:severity sh:Violation ;
                  sh:message "A data service must have a title (dct:title)."@en ] ;
    sh:property [ sh:path dcat:endpointURL ; sh:minCount 1 ; sh:severity sh:Violation ;
                  sh:message "A data service must have an endpoint URL (dcat:endpointURL)."@en ] .
""")


def _export_root_kind(graph: "rdflib.Graph"):
    """What the portal's RDF export says the package IS: "dataset" if the graph describes a dcat:Dataset (or series),
    "data-service" if its top-level resource is a dcat:DataService (one that no dataset points to through dcat:accessService),
    else None. On 2026-11-12 the portal exported its CKAN data-service packages as plain dcat:Dataset with no endpoint at all,
    so a service is only checked as a service once the export says it is one."""
    if any(graph.subjects(rdflib.RDF.type, _DCAT_NS.Dataset)) or any(graph.subjects(rdflib.RDF.type, _DCAT_NS.DatasetSeries)):
        return "dataset"
    pointed_at = set(graph.objects(None, _DCAT_NS.accessService))
    if any(s not in pointed_at for s in graph.subjects(rdflib.RDF.type, _DCAT_NS.DataService)):
        return "data-service"
    return None

_DCAT_CHECK_REFRESH_INTERVAL = 24 * 3600
_DCAT_CHECK_CONCURRENCY = 5   # same conservative pool as the HVD check -- gentle on data.gov.gr, not maximizing throughput
_DCAT_CHECK_TIMEOUT = 30
# Bump whenever _dcat_check_one()'s result schema/logic changes -- see
# _HVD_CHECK_VERSION's comment, same reasoning.
_DCAT_CHECK_VERSION = 5  # v5: four more node-kind rules the EU applies (applicableLegislation, identifier, language, mediaType) -- full re-run. v4: compliance = structural findings only (the EU's scoring); vocabulary/type/blank-node findings are advisories.
                          # v3: the shapes had no targets, so every cached result said "conforms" -- all had to be re-checked.
                          # (v2: vocabulary augmentation now dereferences vcard:hasEmail/dct:format
                          # and follows one more hop to each concept's own skos:ConceptScheme,
                          # instead of merging whole fetched documents in (which caused false
                          # positives on unrelated sibling vocabulary entries -- see
                          # _merge_vocab_node_facts)
_DCAT_CHECK_STALE_AFTER = 10 * 60


def _save_dcat_check_cache(result: dict) -> None: _save_check_cache("dcat", result)
def _load_dcat_check_result(): return _load_check_result("dcat")


# Thin delegators to the shared implementation (_get/_set/_bump_check_status,
# defined later in this file, in the "Shared quality-check status tracking"
# section) -- kept under their original names since routes and the run loop
# below call them by these names throughout.
def _get_dcat_status() -> dict: return _get_check_status("dcat")
def _set_dcat_status(**fields) -> None: _set_check_status("dcat", **fields)
def _bump_dcat_progress(completed: int) -> bool: return _bump_check_progress("dcat", completed)


# Every property the base DCAT-AP + MDR vocabulary shapes (and GeoDCAT-AP's
# own, larger shape set) check against an EU controlled vocabulary
# (skos:Concept/skos:inScheme, or a class like dct:LicenseDocument/vcard:Email)
# -- without dereferencing these reference URIs, the definition triples that
# make that check pass live in a separate document from the dataset's own
# RDF export, so the shapes validate blind. Same fix as _augment_with_vocab,
# generalized to every vocabulary these checks touch instead of just
# hvdCategory/accessService.
_DCAT_VOCAB_PROPS = [
    _DCT_NS.language, _DCAT_NS.theme, _DCT_NS.accrualPeriodicity, _DCT_NS.publisher,
    _DCT_NS.spatial, _ADMS_NS.status, _DCT_NS.license, _DCT_NS.type,
    _DCT_NS.accessRights, _DCATAP_NS.hvdCategory, _DCAT_NS.accessService,
    _VCARD_NS.hasEmail, _DCT_NS.format,
]


def _merge_vocab_node_facts(graph: "rdflib.Graph", ref: "rdflib.URIRef") -> None:
    """Dereference `ref` and merge in only the triples asserting facts about
    that exact node (its own type/scheme/label) -- not every sibling
    resource mentioned in the same fetched document (e.g. a whole
    concept-scheme's member listing), which would otherwise become spurious
    extra validation targets of their own (confirmed by testing: merging
    the whole document in produced false-positive violations on unrelated
    vocabulary entries that were never actually part of the dataset)."""
    for triple in _get_vocab_node_facts(ref) or ():
        graph.add(triple)


def _augment_with_dcat_vocab(graph: "rdflib.Graph") -> None:
    refs = set()
    for prop in _DCAT_VOCAB_PROPS:
        refs |= set(graph.objects(None, prop))
    for ref in refs:
        if not isinstance(ref, rdflib.URIRef):
            continue
        _merge_vocab_node_facts(graph, ref)
        # A SKOS concept's own document typically doesn't also assert
        # "<its scheme> a skos:ConceptScheme" -- that triple lives in the
        # scheme's own document, one more hop away. Without it, every
        # dataset using a perfectly valid EU vocabulary term would fail the
        # "is the scheme a real skos:ConceptScheme" check identically.
        for scheme in list(graph.objects(ref, _SKOS_NS.inScheme)):
            if isinstance(scheme, rdflib.URIRef):
                _merge_vocab_node_facts(graph, scheme)


# Plain-language label for each RDF property the DCAT-AP + MDR vocabulary
# shapes check, same idea as _HVD_PATH_LABELS.
_DCAT_PATH_LABELS = {
    "title":               "the title",
    "description":         "the description",
    "publisher":           "the publisher",
    "language":            "the language",
    "theme":               "the theme/category classification",
    "accrualPeriodicity":  "the update frequency",
    "spatial":             "the geographic coverage",
    "license":             "the license",
    "type":                "the resource type",
    "accessRights":        "the access rights statement",
    "status":              "the distribution's status",
    "format":               "the file format",
    "mediaType":            "the media type",
    "contactPoint":         "the contact point",
    "distribution":         "at least one distribution (downloadable file/API)",
    "accessService":        "the linked API (access service)",
    "hasEmail":             "the contact point's email address",
    "hasURL":               "the contact point's web address",
}


def _friendly_dcat_message(path_s: str, comp, raw_msg: str) -> str:
    return _generic_property_message(path_s, comp, _DCAT_PATH_LABELS) or raw_msg or "Unrecognized SHACL validation issue."


# How a DCAT-AP validation finding is judged. data.europa.eu scores "DCAT-AP compliance" on the STRUCTURAL rules: its report
# counts dct:format as plain text where a node is required (82,556), dcat:byteSize not xsd:decimal (74,203), missing mandatory
# properties -- and none of what our stricter run also reported: the 22,389 publisher / 21,952 spatial findings, the
# controlled-vocabulary findings, class-membership findings. SEMIC's own validator separates the same layers (core shapes,
# vocabulary shapes, "background knowledge" -- the ontologies that make class checks pass), and its core-only case excludes
# "range class membership constraints and controlled vocabulary usage". So only `structural` findings make a dataset
# non-compliant; the rest stay visible in the details as advisories:
#   structural   - counts (missing mandatory property, wrong datatype, a plain-text value where a resource is required)
#   vocabulary   - raised by a controlled-vocabulary (MDR) shape: a value is not in an EU list, or the list could not be looked up
#   type         - a class-membership / nested-shape check, which needs the ontologies the EU validates with
#   blank_node   - nodeKind says IRI but the value is a blank node; the EU's rule is "blank node or IRI" (its report says
#                  NodeKind[BlankNodeOrIRI]), so a blank-node publisher/spatial is not an error there
_FINDING_COUNTS = "structural"


def _dcat_finding_category(results_graph, r, shape, comp) -> str:
    if (shape, _VOCAB_SHAPE_MARK, None) in _DCAT_SHAPES_GRAPH or "mdrcv" in str(shape or ""):
        return "vocabulary"
    if comp in (_SH_NS.ClassConstraintComponent, _SH_NS.NodeConstraintComponent):
        return "type"
    if comp == _SH_NS.NodeKindConstraintComponent:
        value = results_graph.value(r, _SH_NS.value)
        # Only a BLANK NODE where an IRI was expected is the advisory case (the EU accepts BlankNodeOrIRI). An IRI where a literal
        # belongs (dct:identifier) is a wrong kind of value and counts, like text where a resource belongs.
        if isinstance(value, rdflib.BNode):
            return "blank_node"
    return "structural"


def _classify_dcat_results(results_graph: "rdflib.Graph"):
    """-> (violations, warnings, vocabulary_issue, structural_issue). `violations` are only the findings that count
    toward compliance (see _FINDING_COUNTS); every other finding is a warning (an advisory) carrying its `category`."""
    violations, warnings = [], []
    vocabulary_issue = False
    for r in results_graph.subjects(rdflib.RDF.type, _SH_NS.ValidationResult):
        sev   = results_graph.value(r, _SH_NS.resultSeverity)
        msg   = results_graph.value(r, _SH_NS.resultMessage)
        path  = results_graph.value(r, _SH_NS.resultPath)
        shape = results_graph.value(r, _SH_NS.sourceShape)
        comp  = results_graph.value(r, _SH_NS.sourceConstraintComponent)
        path_s  = str(path) if path is not None else ""
        raw_msg = str(msg) if msg else ""
        category = _dcat_finding_category(results_graph, r, shape, comp) if sev == _SH_NS.Violation else "warning"
        entry = {
            "severity":    "violation" if category == _FINDING_COUNTS else "warning",
            "category":    category,
            "path":        path_s or None,
            "message":     _friendly_dcat_message(path_s, comp, raw_msg),
            "raw_message": raw_msg,
        }
        if category == _FINDING_COUNTS:
            violations.append(entry)
        else:
            warnings.append(entry)
            if category == "vocabulary":
                vocabulary_issue = True
    return violations, warnings, vocabulary_issue, bool(violations)


def _dcat_result_for_graph(name: str, graph: "rdflib.Graph") -> dict:
    """Validates one dataset's (vocabulary-augmented) RDF graph and builds its result row. A dataset conforms when it
    has no structural violations -- pySHACL's own `conforms` would also fail it for the advisory findings."""
    exported_as = _export_root_kind(graph)
    _conforms, results_graph, _ = pyshacl.validate(
        graph, shacl_graph=_DCAT_SERVICE_SHAPES_GRAPH if exported_as == "data-service" else _DCAT_SHAPES_GRAPH,
        inference="rdfs", debug=False,
    )
    violations, warnings, vocabulary_issue, structural_issue = _classify_dcat_results(results_graph)

    title = None
    for t in graph.objects(None, _DCT_NS.title):
        title = str(t)
        break

    return {
        "name":             name,
        "title":            title or name,
        "exported_as":      exported_as,
        "conforms":         not violations,
        "violation_count":  len(violations),
        "warning_count":    len(warnings),
        "vocabulary_issue": vocabulary_issue,
        "structural_issue": structural_issue,
        "details":          _dedupe_shacl_details(violations + warnings),
    }


def _dcat_check_one(name: str) -> dict:
    """Never raises -- see _hvd_check_one's docstring for why."""
    try:
        graph = _fetch_dataset_rdf_graph(name, _DCAT_CHECK_TIMEOUT)
        _augment_with_dcat_vocab(graph)
        return _dcat_result_for_graph(name, graph)
    except Exception as exc:
        return {"name": name, "error": str(exc)}


def _list_all_datasets() -> list:
    """Every dataset and data service on the portal (decisions are not DCAT and are not checked). Without a `type` filter
    package_search also returned the 110 decisions on 2026-11-12, and all 237 non-datasets went through the dataset shapes."""
    return _list_packages()


def _do_run_dcat_check() -> None: _do_run_check("dcat")


_DCAT_EXPORT_PREDICATES = {
    "non_conforming":   lambda d: not d.get("conforms"),
    "vocabulary_issue": lambda d: bool(d.get("vocabulary_issue")),
    "structural_issue": lambda d: bool(d.get("structural_issue")),
    "data_service":     lambda d: d.get("pkg_type") == "data-service",
}


# ── GeoDCAT-AP compliance check (geospatial extension SHACL) ────────────────
# Scoped to only the datasets CKAN classifies as geospatial (dcat_type
# authority code GEOSPATIAL, same _is_geospatial() test the Geospatial
# Insights tab uses) -- ~12,500 of the ~22,600 total, a standalone shape set
# (not combined with the base DCAT-AP shapes -- GeoDCAT-AP's own shapes
# already redeclare dcat:Dataset/Distribution/DataService etc. themselves).
_GEODCAT_SHAPES_GRAPH = rdflib.Graph()
_GEODCAT_SHAPES_GRAPH.parse(
    data=(Path(__file__).parent / "shacl" / "geodcat-ap.shapes.ttl").read_text(encoding="utf-8"), format="turtle")

_GEODCAT_CHECK_REFRESH_INTERVAL = 24 * 3600
_GEODCAT_CHECK_CONCURRENCY = 5
_GEODCAT_CHECK_TIMEOUT = 30
_GEODCAT_CHECK_VERSION = 2   # 2: only structural findings count (class-membership ones are advisories)
_GEODCAT_CHECK_STALE_AFTER = 10 * 60


def _save_geodcat_check_cache(result: dict) -> None: _save_check_cache("geodcat", result)
def _load_geodcat_check_result(): return _load_check_result("geodcat")


# Thin delegators to the shared implementation (_get/_set/_bump_check_status,
# defined later in this file, in the "Shared quality-check status tracking"
# section) -- kept under their original names since routes and the run loop
# below call them by these names throughout.
def _get_geodcat_status() -> dict: return _get_check_status("geodcat")
def _set_geodcat_status(**fields) -> None: _set_check_status("geodcat", **fields)
def _bump_geodcat_progress(completed: int) -> bool: return _bump_check_progress("geodcat", completed)


def _geodcat_result_for_graph(name: str, graph: "rdflib.Graph") -> dict:
    """Same layering as the DCAT-AP check (_classify_dcat_results): only structural findings (a missing mandatory property,
    a wrong datatype, a plain-text value where a resource is required) make a dataset non-conforming; class-membership
    findings ("value does not have class skos:Concept", ...) need the ontologies the EU validates with and stay visible as
    advisories. Before 2026-11-12 pySHACL's own `conforms` decided, and every one of ~12,162 datasets failed on those class
    findings alone (0% conforming), which hid the real gaps (dct:format as text, spdx:Checksum without spdx:algorithm)."""
    _conforms, results_graph, _ = pyshacl.validate(
        graph, shacl_graph=_GEODCAT_SHAPES_GRAPH, inference="rdfs", debug=False,
    )
    violations, warnings, _vocab, _structural = _classify_dcat_results(results_graph)
    exported_as = _export_root_kind(graph)

    title = None
    for t in graph.objects(None, _DCT_NS.title):
        title = str(t)
        break

    return {
        "name":            name,
        "title":           title or name,
        "exported_as":     exported_as,
        "conforms":        not violations,
        "violation_count": len(violations),
        "warning_count":   len(warnings),
        "details":         _dedupe_shacl_details(violations + warnings),
    }


def _geodcat_check_one(name: str) -> dict:
    """Never raises -- see _hvd_check_one's docstring for why."""
    try:
        graph = _fetch_dataset_rdf_graph(name, _GEODCAT_CHECK_TIMEOUT)
        _augment_with_dcat_vocab(graph)
        return _geodcat_result_for_graph(name, graph)
    except Exception as exc:
        return {"name": name, "error": str(exc)}


def _list_geo_datasets() -> list:
    """Same as _list_all_datasets, filtered server-side to packages CKAN's own dcat_type facet marks as geospatial (GIS
    layers, WMS/WFS services, etc.) -- the identical test _is_geospatial() applies client-side to a single package,
    expressed as a Solr fq so we don't have to paginate the entire catalog just to filter it down here."""
    return _list_packages("dcat_type:*GEOSPATIAL*")


def _do_run_geodcat_check() -> None: _do_run_check("geodcat")


# ── Shared quality-check status tracking + routes ────────────────────────────
# HVD/DCAT-AP/GeoDCAT-AP each had byte-identical get/set/bump-progress status
# functions and near-identical start/status/cancel/clear/export routes (only
# the model classes, run function, and export column/row definitions
# differed) -- consolidated here behind a per-check config registry. The old
# per-check function names (_get_hvd_status, etc.) stay as thin delegators
# (see each check's own section) so the run loop below -- not yet
# consolidated, that's a later stage -- doesn't need to change in this pass.
#
# GeoDCAT-AP's export_predicates has one entry where the original code just
# had a single hardcoded `filters == "non_conforming"` string check -- since
# a generic export route needs one uniform filtering mechanism, giving it the
# same predicate-dict shape as the other two here is the smallest change
# that lets it fit; it produces identical filtering for the one case that
# existed before.
def _default_augment_row(result: dict, d: dict) -> None:
    result["org_title"] = d.get("org_title", "")
    result["org_slug"] = d.get("org_slug", "")
    result["pkg_type"] = d.get("pkg_type") or "dataset"


def _typed_augment_row(result: dict, d: dict) -> None:
    """_default_augment_row + the package-type verdict. A CKAN data-service whose export is a dcat:Dataset is NOT compliant:
    the portal says it is something else than it is (no endpoint, no service class). Idempotent -- a cached row is
    augmented again on every run."""
    _default_augment_row(result, d)
    if result["pkg_type"] == "data-service" and result.get("exported_as") == "dataset" and not result.get("type_mismatch"):
        entry = {"severity": "violation", "category": "structural", "path": str(rdflib.RDF.type), "count": 1,
                 "message": "This is a data service but the export describes it as a dcat:Dataset (it should be a dcat:DataService with an endpoint URL).",
                 "raw_message": "data-service package exported as dcat:Dataset"}
        result["details"] = (result.get("details") or []) + [entry]
        result["violation_count"] = (result.get("violation_count") or 0) + 1
        result["conforms"] = False
        if "structural_issue" in result:
            result["structural_issue"] = True
        result["type_mismatch"] = True


def _nonconforming_finalize_datasets(checked: list) -> list:
    flagged = [r for r in checked if not r["conforms"]]
    flagged.sort(key=lambda r: -r["violation_count"])
    return flagged


_QUALITY_CHECKS = {
    "hvd": {
        "status_model": HvdCheckStatus, "stale_after": _HVD_CHECK_STALE_AFTER,
        "cache_model": HvdCheckCache, "dataset_cache_model": HvdDatasetCheckCache,
        "run_fn": _do_run_hvd_check,
        "list_datasets": _list_hvd_datasets, "scope_fq": '-hvd_category:"[]"', "check_one": _hvd_check_one,
        "check_version": _HVD_CHECK_VERSION, "concurrency": _HVD_CHECK_CONCURRENCY,
        "augment_row": _hvd_augment_row, "finalize_datasets": _hvd_finalize_datasets,
        "summary_flag_fields": [
            ("legal_citation_issue", lambda r: r["legal_citation_issue"]),
            ("no_api_access",        lambda r: r["no_api_access"]),
            ("no_bulk_download",     lambda r: bool(r.get("no_bulk_download"))),
            ("license_missing",      lambda r: r["license_status"] == "missing"),
            ("license_non_open",     lambda r: r["license_status"] == "non_open"),
            ("publisher_mismatch",   lambda r: r["publisher_mismatch"]),
        ],
        "export_predicates": _HVD_EXPORT_PREDICATES,
        "export_default_exclude_compliant": True,
        "export_no_results_label": "HVD",
        "export_sheet_name": "Datasets",
        "export_filename_prefix": "hvd_compliance",
        "export_total_label": "Total HVD-tagged datasets",
        "export_extra_summary_rows": [
            ("Legal citation issue", "legal_citation_issue"),
            ("No API access", "no_api_access"),
            ("No bulk download", "no_bulk_download"),
            ("License missing", "license_missing"),
            ("License not confirmed open", "license_non_open"),
            ("Publisher mismatch", "publisher_mismatch"),
        ],
        "export_extra_columns": [
            ("legal_citation_issue", "Legal citation issue", lambda d: "Yes" if d.get("legal_citation_issue") else "No"),
            ("no_api_access",        "No API access",        lambda d: "Yes" if d.get("no_api_access") else "No"),
            ("no_bulk_download",     "No bulk download",     lambda d: "Yes" if d.get("no_bulk_download") else "No"),
            ("license_status",       "License status",       lambda d: _HVD_LICENSE_STATUS_LABELS.get(d.get("license_status"), d.get("license_status") or "")),
            ("publisher_mismatch",   "Publisher mismatch",   lambda d: "Yes" if d.get("publisher_mismatch") else "No"),
            ("pkg_type",             "Type",                 lambda d: "Data service" if d.get("pkg_type") == "data-service" else "Dataset"),
            ("eu_findings",          "EU tool findings",     _eu_findings_text),
        ],
        "summary_extra": _hvd_summary_extra,
    },
    "dcat": {
        "status_model": DcatApCheckStatus, "stale_after": _DCAT_CHECK_STALE_AFTER,
        "cache_model": DcatApCheckCache, "dataset_cache_model": DcatApDatasetCheckCache,
        "run_fn": _do_run_dcat_check,
        "list_datasets": _list_all_datasets, "scope_fq": "", "check_one": _dcat_check_one,
        "check_version": _DCAT_CHECK_VERSION, "concurrency": _DCAT_CHECK_CONCURRENCY,
        "augment_row": _typed_augment_row, "finalize_datasets": _nonconforming_finalize_datasets,
        "records_export_kind": True,
        "slim_blob": True, "aggregate_violations": True,
        "summary_flag_fields": [
            ("vocabulary_issue", lambda r: r["vocabulary_issue"]),
            ("structural_issue", lambda r: r["structural_issue"]),
        ],
        "export_predicates": _DCAT_EXPORT_PREDICATES,
        "export_default_exclude_compliant": False,
        "export_no_results_label": "DCAT-AP",
        "export_sheet_name": "Flagged Datasets",
        "export_filename_prefix": "dcat_ap_compliance",
        "export_total_label": "Total datasets",
        "export_extra_summary_rows": [
            ("Vocabulary issues", "vocabulary_issue"),
            ("Structural issues", "structural_issue"),
        ],
        "export_extra_columns": [
            ("vocabulary_issue", "Vocabulary issue", lambda d: "Yes" if d.get("vocabulary_issue") else "No"),
            ("structural_issue", "Structural issue", lambda d: "Yes" if d.get("structural_issue") else "No"),
            ("pkg_type", "Type", lambda d: "Data service" if d.get("pkg_type") == "data-service" else "Dataset"),
        ],
    },
    "geodcat": {
        "status_model": GeoDcatCheckStatus, "stale_after": _GEODCAT_CHECK_STALE_AFTER,
        "cache_model": GeoDcatCheckCache, "dataset_cache_model": GeoDcatDatasetCheckCache,
        "run_fn": _do_run_geodcat_check,
        "list_datasets": _list_geo_datasets, "scope_fq": "dcat_type:*GEOSPATIAL*", "check_one": _geodcat_check_one,
        "check_version": _GEODCAT_CHECK_VERSION, "concurrency": _GEODCAT_CHECK_CONCURRENCY,
        "augment_row": _typed_augment_row, "finalize_datasets": _nonconforming_finalize_datasets,
        "records_export_kind": True,
        "slim_blob": True,
        "summary_flag_fields": [],
        "export_predicates": {"non_conforming": lambda d: not d.get("conforms"),
                              "data_service": lambda d: d.get("pkg_type") == "data-service"},
        "export_default_exclude_compliant": False,
        "export_no_results_label": "GeoDCAT-AP",
        "export_sheet_name": "Flagged Datasets",
        "export_filename_prefix": "geodcat_ap_compliance",
        "export_total_label": "Total geospatial datasets",
        "export_extra_summary_rows": [],
        "export_extra_columns": [
            ("pkg_type", "Type", lambda d: "Data service" if d.get("pkg_type") == "data-service" else "Dataset"),
        ],
    },
}


def _check_status_row(check_type: str):
    model = _QUALITY_CHECKS[check_type]["status_model"]
    row = model.query.get(1)
    if not row:
        row = model(id=1, running=False, total=0, completed=0, cancel_requested=False)
        db.session.add(row)
        db.session.commit()
    return row


def _get_check_status(check_type: str) -> dict:
    with app.app_context():
        row = _check_status_row(check_type)
        if row.running and row.updated_at:
            stale_after = _QUALITY_CHECKS[check_type]["stale_after"]
            stale = (datetime.now(timezone.utc).replace(tzinfo=None) - row.updated_at).total_seconds() > stale_after
            if stale:
                row.running          = False
                row.cancel_requested = False
                row.error            = "Abandoned run (the worker that started it never finished, likely a restart)."
                db.session.commit()
        return {
            "running":          row.running,
            "started_at":       row.started_at,
            "total":            row.total,
            "completed":        row.completed,
            "cancel_requested": row.cancel_requested,
            "error":            row.error,
        }


def _set_check_status(check_type: str, **fields) -> None:
    with app.app_context():
        row = _check_status_row(check_type)
        for key, value in fields.items():
            setattr(row, key, value)
        row.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.session.commit()


def _bump_check_progress(check_type: str, completed: int) -> bool:
    """Updates the shared completed count and heartbeat, and returns whether
    cancellation has been requested -- in one DB round trip, since this is
    called once per dataset from each check's run loop."""
    with app.app_context():
        row = _check_status_row(check_type)
        row.completed  = completed
        row.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.session.commit()
        return row.cancel_requested


def _load_check_result(check_type: str):
    with app.app_context():
        row = _QUALITY_CHECKS[check_type]["cache_model"].query.get(1)
        return row.data() if row else None


def _load_check_result_for_user(check_type: str):
    """_load_check_result, narrowed to the current user's organizations when they
    are org-scoped (datasets filtered by org_slug, summary recomputed from only
    those organizations' own rows). A dataset row without an org_slug is dropped
    -- it can't be shown to anyone who is scoped."""
    result = _load_check_result(check_type)
    scope = _session_org_scope()
    if scope is None or not result:
        return result
    cfg = _QUALITY_CHECKS[check_type]
    datasets = [d for d in (result.get("datasets") or []) if d.get("org_slug") in scope]
    model = cfg["dataset_cache_model"]
    rows = model.query.filter(model.org_slug.in_(scope)).all() if scope else []
    checked_rows = []
    for row in rows:
        cached = row.result() if row.result_json else None
        if isinstance(cached, dict) and cached.get("_cache_version") == cfg["check_version"] and isinstance(cached.get("result"), dict):
            checked_rows.append(cached["result"])
    summary = {
        "total":             len(rows),
        "checked":           len(checked_rows),
        "failed_to_fetch":   len(rows) - len(checked_rows),
        "reused_from_cache": 0,
        "conforms":          sum(1 for r in checked_rows if r.get("conforms")),
        "by_type":           _summary_by_type(checked_rows),
    }
    for key, predicate in cfg["summary_flag_fields"]:
        summary[key] = sum(1 for r in datasets if predicate(r))
    if cfg.get("summary_extra"):
        summary.update(cfg["summary_extra"](checked_rows))
    scoped = {**result, "summary": summary, "datasets": datasets}
    # Portal-wide extras of the stored result are not theirs to see: the names of datasets that failed to fetch (any organization) and the
    # catalogue-wide per-property totals. The UI counts properties from the user's own rows instead.
    for k in ("failed", "violation_properties", "datasets_with_violations"):
        scoped.pop(k, None)
    return scoped


def _save_check_cache(check_type: str, result: dict) -> None:
    with app.app_context():
        model = _QUALITY_CHECKS[check_type]["cache_model"]
        row = model.query.get(1)
        if not row:
            row = model(id=1, data_json="{}")
            db.session.add(row)
        row.data_json  = json.dumps(result)
        row.fetched_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.session.commit()


# Freshly validated datasets are written to the per-dataset cache this many at a time WHILE a run is
# still going, not once at the very end. A full run is hours long and the worker can die under it (a
# deploy, a reboot, the unit's MemoryMax), and the cache is exactly what makes the next run skip every
# dataset already done (same check version + unchanged metadata_modified) -- so persisting as we go is
# what makes an interrupted run resumable instead of starting from zero.
_CHECK_CHECKPOINT_EVERY = 200
_POOL_REAP_GRACE = 60   # seconds a finished run's pool workers get to exit on their own before they are killed
_CHECK_DATASETS_PER_WORKER = 15   # a spawn worker re-imports the whole app (~110 MB, several seconds): not worth it for fewer datasets


def _pool_workers(concurrency: int, to_fetch: int) -> int:
    """Pool size for a run: the configured concurrency, but no more workers than the work can keep busy. The nightly
    runs mostly re-validate a few dozen changed datasets, and 5 freshly spawned workers for 40 datasets cost more
    memory and start-up than the validation itself (and some of them were still alive a minute after the run)."""
    return max(1, min(concurrency, -(-to_fetch // _CHECK_DATASETS_PER_WORKER)))


def _ask_worker_where_it_is(p) -> None:
    """Before a straggler is killed, make it print its Python stack (faulthandler, registered in every spawned worker
    at import) and log its OS state, so the journal says WHAT it was doing a minute after its run ended -- the cause of
    the daily 'outlived their run' warnings is still unknown (a worker boots in ~0.6 s on the VM, so it is not slow boot)."""
    # Every step logs what happened, including WHY it could not do its job: the first version swallowed its errors, and on
    # 2026-11-12 it killed two workers without a single line (deployed, yet silent) -- so nobody could tell a worker that
    # was stuck from one that simply exited in the second between is_alive() and the /proc read.
    pid = getattr(p, "pid", None)
    try:
        app.logger.warning("quality-check pool: straggler pid %s alive=%s exitcode=%s", pid, p.is_alive(), getattr(p, "exitcode", None))
    except Exception as exc:
        app.logger.warning("quality-check pool: straggler pid %s (state unreadable: %s)", pid, exc)
    if not pid:
        return
    try:
        stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        ticks = os.sysconf("SC_CLK_TCK")
        app.logger.warning("quality-check pool: straggler pid %s state=%s cpu=%.1fs", pid, stat[0], (int(stat[11]) + int(stat[12])) / ticks)
    except Exception as exc:
        app.logger.warning("quality-check pool: straggler pid %s: /proc not readable (%s: %s) -- not Linux, or it exited just now",
                           pid, type(exc).__name__, exc)
    try:
        import signal as _signal
        os.kill(pid, _signal.SIGUSR1)   # the worker's faulthandler writes every thread's stack to its stderr (the journal)
        time.sleep(1)
    except Exception as exc:
        app.logger.warning("quality-check pool: straggler pid %s: could not signal it (%s: %s)", pid, type(exc).__name__, exc)


def _worker_exited(p, timeout: float) -> bool:
    """True when the pool worker `p` has exited within `timeout` seconds. It waits on the process's own SENTINEL (readable once it exits),
    NOT on join()/is_alive(): those poll with waitpid, and the pool's manager thread is blocked in waitpid on the very same child, so
    when the child exits the two threads race -- one collects the status, the other gets ECHILD, and multiprocessing reads that as "still
    running". Seen on the VM on 2026-11-13: `straggler pid N alive=True exitcode=None`, then `alive=True exitcode=0` and `alive=False
    exitcode=0` in the same line, /proc/N gone, `exitcode after terminate = 0` -- workers that had exited cleanly and were reported as
    "outlived their run" on EVERY run (since the reaper was added), a false alarm. Fakes without a sentinel fall back to join/is_alive."""
    timeout = max(0.0, timeout)
    try:
        sentinel = p.sentinel
    except Exception:
        sentinel = None
    if sentinel is None:
        p.join(timeout)
        return not p.is_alive()
    from multiprocessing.connection import wait as _mp_wait
    return bool(_mp_wait([sentinel], timeout))


def _reap_pool_processes(procs, grace=None):
    """Make sure a finished run's spawn workers are really gone. On the VM (2026-11-04) 15 idle workers (0 CPU, ~110 MB
    each, up to 20 h old) were still alive in the worker unit after their runs had ended: shutdown(wait=False) hands
    the exit to the pool's manager thread, and when that does not finish the job nothing else ever reaps the children
    -- about 1.6 GB, the unexplained ~1.5 GB/day growth. Runs in a daemon thread so the run is not held up."""
    procs = [p for p in procs if p is not None]
    if not procs:
        return None
    deadline = time.monotonic() + (_POOL_REAP_GRACE if grace is None else grace)

    def reap():
        stragglers = 0
        for p in procs:
            try:
                if _worker_exited(p, deadline - time.monotonic()):
                    continue   # it left on its own, in time
                stragglers += 1
                _ask_worker_where_it_is(p)
                p.terminate()
                if not _worker_exited(p, 5):
                    p.kill()
                    _worker_exited(p, 5)
                # exitcode: 0 = it left on its own just late, -15 = our terminate() ended it, -9 = it needed the kill
                app.logger.warning("quality-check pool: straggler pid %s exitcode after terminate = %s", getattr(p, "pid", None), getattr(p, "exitcode", None))
            except Exception as exc:
                app.logger.warning("quality-check pool: reaping a worker raised %s: %s", type(exc).__name__, exc)
        if stragglers:
            app.logger.warning("quality-check pool: terminated %d worker process(es) that outlived their run", stragglers)

    t = threading.Thread(target=reap, name="pool-reaper", daemon=True)
    t.start()
    return t


def _persist_checked_rows(cfg: dict, slug_by_name: dict, newly_checked: list) -> None:
    """Writes (name, metadata_modified, result-or-None-if-failed) tuples into the check's
    per-dataset cache table."""
    if not newly_checked:
        return
    with app.app_context():
        dataset_cache_model = cfg["dataset_cache_model"]
        for name, mtime, result in newly_checked:
            row = dataset_cache_model.query.get(name)
            if not row:
                row = dataset_cache_model(name=name)
                db.session.add(row)
            row.checked_at = datetime.now(timezone.utc).replace(tzinfo=None)
            row.org_slug = slug_by_name.get(name) or row.org_slug
            if result is not None:
                row.pkg_type = result.get("pkg_type") or row.pkg_type
                # Only overwrite on success -- a transient fetch
                # failure shouldn't erase a known-good cached result;
                # leaving metadata_modified stale means it's simply
                # retried again next run instead of wrongly reused.
                row.metadata_modified = mtime
                row.result_json = json.dumps({"_cache_version": cfg["check_version"], "result": result})
        db.session.commit()


def _slim_row(row: dict) -> dict:
    """A result row without its violation `details` (about 6 KB of the 6.3 KB a DCAT-AP row averages), flagged
    so the UI knows to fetch them when a row is expanded. The whole-run result is ONE json blob parsed by a web
    worker on every view; with details it was 141 MB for DCAT-AP, which ballooned workers and the response. The
    per-dataset cache rows keep the details."""
    slim = {k: v for k, v in row.items() if k != "details"}
    slim["has_details"] = bool(row.get("details"))
    if row.get("details"):
        # which properties the dataset fails (violations only, same as violation_properties): lets the UI list a property's datasets without
        # fetching every row's details. A few IRIs per failing dataset, not the 6 KB of messages.
        slim["props"] = sorted({e.get("path") for e in row["details"] if e.get("severity") == "violation" and e.get("path")})
    return slim


def _new_violation_agg() -> dict:
    return {"props": {}, "datasets_with": 0}


def _accumulate_violation_props(agg: dict, details) -> None:
    """Folds one dataset's violation entries into {"props": {property IRI: {"violations", "datasets"}},
    "datasets_with": n} -- what the EU comparison needs, computed while the details are still in hand."""
    seen = set()
    for e in details or []:
        if e.get("severity") != "violation":
            continue
        path = e.get("path") or ""
        p = agg["props"].setdefault(path, {"violations": 0, "datasets": 0})
        p["violations"] += e.get("count", 1)
        if path not in seen:
            p["datasets"] += 1
            seen.add(path)
    if seen:
        agg["datasets_with"] += 1


def _load_check_details(cfg: dict, names: list) -> dict:
    """{dataset name: details list} read from the per-dataset cache rows (500 at a time)."""
    out, model = {}, cfg["dataset_cache_model"]
    for i in range(0, len(names), 500):
        for row in model.query.filter(model.name.in_(names[i:i + 500])).all():
            try:
                out[row.name] = (json.loads(row.result_json).get("result") or {}).get("details") or []
            except (TypeError, ValueError):
                out[row.name] = []
    return out


def _summary_by_type(checked: list) -> dict:
    """{pkg_type: {"checked": n, "conforms": n}} -- datasets and data services get their own pass rate; blending them
    would let ~127 services move (or hide in) the dataset figure."""
    out: dict = {}
    for r in checked:
        t = out.setdefault(r.get("pkg_type") or "dataset", {"checked": 0, "conforms": 0})
        t["checked"] += 1
        if r.get("conforms"):
            t["conforms"] += 1
    return out


def _do_run_check(check_type: str) -> None:
    cfg = _QUALITY_CHECKS[check_type]
    cancelled = False
    slim = bool(cfg.get("slim_blob"))
    agg = _new_violation_agg() if cfg.get("aggregate_violations") else None
    try:
        datasets = cfg["list_datasets"]()
        _set_check_status(check_type, total=len(datasets))
        slug_by_name = {d["name"]: d.get("org_slug") for d in datasets}
        type_by_name = {d["name"]: d.get("pkg_type") or "dataset" for d in datasets}

        with app.app_context():
            cached_rows = {row.name: row for row in cfg["dataset_cache_model"].query.all()}
            # Keep org_slug in sync with each dataset's *current* org for
            # every already-cached row -- including ones about to be reused
            # as-is this run -- so org-level rollups (_do_build_org_
            # snapshots) reflect an org rename/transfer without requiring a
            # full re-check. list_datasets() already returns org info for
            # every dataset on every run at zero extra CKAN-call cost.
            for _name, _row in cached_rows.items():
                _slug = slug_by_name.get(_name)
                if _slug and _row.org_slug != _slug:
                    _row.org_slug = _slug
                _type = type_by_name.get(_name, "unlisted")
                if _row.pkg_type != _type:
                    _row.pkg_type = _type
            db.session.commit()
            # Plain copies of what the loop below needs, taken while the session is still
            # open: the commit above expires every cached ORM row, and once this app context
            # closes they are detached, so touching them later raises "Instance <...> is not
            # bound to a Session" and fails the whole run.
            cached_snap = {name: (row.result_json, row.metadata_modified) for name, row in cached_rows.items()}

        # A dataset is reused as-is only if we have a previously *successful*
        # result, from the current check version, AND CKAN's metadata_modified
        # hasn't changed since then -- otherwise (new, previously failed,
        # actually modified, or cached under an older schema/logic version)
        # it's re-fetched and re-validated for real.
        to_fetch, rows = [], []
        for d in datasets:
            # pop, not get: the raw json strings are freed as they are consumed instead of all living to the end
            result_json, cached_mtime = cached_snap.pop(d["name"], (None, None))
            cached = json.loads(result_json) if result_json else None
            if (cached and isinstance(cached, dict) and cached.get("_cache_version") == cfg["check_version"]
                    and cached_mtime == d["metadata_modified"]
                    # a data service cached before the export was recorded (`exported_as`) has no verdict yet
                    # (only for checks whose rows record it -- HVD rows never do, and would be re-fetched on every run)
                    and not (cfg.get("records_export_kind") and d.get("pkg_type") == "data-service"
                             and "exported_as" not in (cached.get("result") or {}))):
                cached_result = cached["result"]
                cfg["augment_row"](cached_result, d)
                if agg is not None:
                    _accumulate_violation_props(agg, cached_result.get("details"))
                rows.append(_slim_row(cached_result) if slim else cached_result)
            else:
                to_fetch.append(d)
        _bump_check_progress(check_type, len(rows))

        newly_checked = []  # (name, metadata_modified, result-or-None-if-failed)
        # ProcessPoolExecutor, not threads: check_one's rdflib parsing and
        # pyshacl validation are real CPU-bound work, not I/O -- threads
        # would only ever run one of them at a time regardless of count
        # (GIL), capping this at one core no matter how many vCPUs exist.
        # Separate processes each get their own GIL, so this actually uses
        # multiple cores. See _MP_SPAWN_CONTEXT's comment for why spawn, not
        # the default fork.
        pool = ProcessPoolExecutor(max_workers=_pool_workers(cfg["concurrency"], len(to_fetch)), mp_context=_MP_SPAWN_CONTEXT)
        try:
            futures = {pool.submit(cfg["check_one"], d["name"]): d for d in to_fetch}
            for fut in as_completed(futures):
                d = futures[fut]
                try:
                    result = fut.result()
                except Exception as exc:
                    # check_one itself never raises (see its docstring) --
                    # this only catches the pool worker process dying outright.
                    result = {"name": d["name"], "error": str(exc)}
                if "error" in result:
                    rows.append(result)
                    newly_checked.append((d["name"], d["metadata_modified"], None))
                else:
                    cfg["augment_row"](result, d)
                    if agg is not None:
                        _accumulate_violation_props(agg, result.get("details"))
                    rows.append(_slim_row(result) if slim else result)
                    newly_checked.append((d["name"], d["metadata_modified"], result))   # full row: the cache keeps details
                if len(newly_checked) >= _CHECK_CHECKPOINT_EVERY:
                    _persist_checked_rows(cfg, slug_by_name, newly_checked)
                    newly_checked = []
                if _bump_check_progress(check_type, len(rows)):
                    cancelled = True
                    break
        finally:
            # Drop any not-yet-started work immediately; already-running
            # requests in other threads finish on their own (Python can't
            # forcibly kill a thread mid-request) but their results are
            # simply not collected -- don't block the cancel on them.
            pool_procs = list((getattr(pool, "_processes", None) or {}).values())
            pool.shutdown(wait=False, cancel_futures=True)
            _reap_pool_processes(pool_procs)

        _persist_checked_rows(cfg, slug_by_name, newly_checked)  # the remainder after the last checkpoint

        checked = [r for r in rows if "error" not in r]
        failed  = [r for r in rows if "error" in r]
        summary = {
            "total":             len(datasets),
            "checked":           len(checked),
            "failed_to_fetch":   len(failed),
            "reused_from_cache": len(datasets) - len(to_fetch),
            "conforms":          sum(1 for r in checked if r["conforms"]),
            "by_type":           _summary_by_type(checked),
        }
        for key, predicate in cfg["summary_flag_fields"]:
            summary[key] = sum(1 for r in checked if predicate(r))
        if cfg.get("summary_extra"):
            summary.update(cfg["summary_extra"](checked))

        result = {
            "summary":     summary,
            "datasets":    cfg["finalize_datasets"](checked),
            "partial":     cancelled,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            # which datasets were skipped and why (the summary only has the count)
            "failed":      [{"name": r.get("name"), "error": str(r.get("error"))[:160]} for r in failed[:100]],
        }
        if agg is not None:
            result["violation_properties"] = agg["props"]
            result["datasets_with_violations"] = agg["datasets_with"]
        _save_check_cache(check_type, result)
        _set_check_status(check_type, error=None)
    except Exception as exc:
        _set_check_status(check_type, error=str(exc))
    finally:
        _set_check_status(check_type, running=False, cancel_requested=False)


@app.route("/api/quality/<check_type>-check", methods=["POST"])
def start_check(check_type):
    cfg = _QUALITY_CHECKS.get(check_type)
    if not cfg:
        return jsonify({"error": "Unknown check type"}), 404
    err = _require_admin()
    if err:
        return err
    if _get_check_status(check_type)["running"]:
        return jsonify({"started": False, "already_running": True})
    _set_check_status(check_type, running=True, started_at=datetime.now(timezone.utc).isoformat(),
                       cancel_requested=False, total=0, completed=0, error=None)
    threading.Thread(target=cfg["run_fn"], daemon=True).start()
    return jsonify({"started": True})


@app.route("/api/quality/<check_type>-check/cancel", methods=["POST"])
def cancel_check(check_type):
    cfg = _QUALITY_CHECKS.get(check_type)
    if not cfg:
        return jsonify({"error": "Unknown check type"}), 404
    err = _require_admin()
    if err:
        return err
    if not _get_check_status(check_type)["running"]:
        return jsonify({"cancelled": False, "reason": "not_running"})
    _set_check_status(check_type, cancel_requested=True)
    return jsonify({"cancelled": True})


@app.route("/api/quality/<check_type>-check")
def get_check(check_type):
    cfg = _QUALITY_CHECKS.get(check_type)
    if not cfg:
        return jsonify({"error": "Unknown check type"}), 404
    status = _get_check_status(check_type)
    return jsonify({
        "running":    status["running"],
        "started_at": status["started_at"],
        "error":      status["error"],
        "result":     _load_check_result_for_user(check_type),
        "total":      status["total"],
        "completed":  status["completed"],
        "cancelling": status["cancel_requested"],
    })


@app.route("/api/quality/<check_type>-check/details")
def check_dataset_details(check_type):
    """One dataset's violation list, read from its per-dataset cache row -- the whole-run result no longer
    carries them. An org-scoped user gets only their own organizations' datasets (404 otherwise)."""
    cfg = _QUALITY_CHECKS.get(check_type)
    if not cfg:
        return jsonify({"error": "Unknown check type"}), 404
    name = (freq.args.get("name") or "").strip()
    row = cfg["dataset_cache_model"].query.get(name) if name else None
    if not row or not row.result_json:
        return jsonify({"error": "No details for that dataset"}), 404
    scope = _session_org_scope()
    if scope is not None and row.org_slug not in scope:
        return jsonify({"error": "No details for that dataset"}), 404
    try:
        details = (json.loads(row.result_json).get("result") or {}).get("details") or []
    except (TypeError, ValueError):
        details = []
    return jsonify({"name": name, "details": details})


# ── Re-check ONE dataset (the owner's "I fixed it" button) ────────────────────────────────────────────────────────────────
# The whole-run result is only rebuilt by a run (hours; HVD/DCAT-AP start 24 h after the last finish). So an organization that fixes a dataset
# cannot see it. This validates just that dataset, refreshes its per-dataset cache row and patches its row (and the headline numbers) in the
# stored result. The validation runs in a short-lived spawn process, like a run's workers, so a web worker never grows by a SHACL run.
_RECHECK_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,199}$")
_RECHECK_COOLDOWN = 30        # seconds between re-checks of the same dataset by the same user
_RECHECK_MAX_INFLIGHT = 2     # per web worker
_RECHECK_TIMEOUT = 150
_recheck_lock = threading.Lock()
_recheck_last: dict = {}
_recheck_inflight = 0


def _run_check_one_isolated(check_type: str, name: str) -> dict:
    """check_one(name) in a one-shot spawn process (so SHACL's memory never lands in a web worker); {"error": ...} on failure."""
    cfg = _QUALITY_CHECKS[check_type]
    pool = ProcessPoolExecutor(max_workers=1, mp_context=_MP_SPAWN_CONTEXT)
    procs = []
    try:
        fut = pool.submit(cfg["check_one"], name)
        procs = list((getattr(pool, "_processes", None) or {}).values())
        return fut.result(timeout=_RECHECK_TIMEOUT)
    except Exception as exc:
        return {"name": name, "error": str(exc) or exc.__class__.__name__}
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
        _reap_pool_processes(procs)


def _props_of(details) -> dict:
    agg = _new_violation_agg()
    _accumulate_violation_props(agg, details)
    return agg


def _patch_check_blob_many(check_type: str, cfg: dict, items: list) -> None:
    """Puts freshly checked rows -- [(row, previous result or None)] -- into the stored whole-run result and moves the headline numbers by
    their deltas. HVD keeps every row; DCAT-AP / GeoDCAT-AP keep only non-conforming ones, so a row that now conforms leaves the list and
    one that no longer does joins it. One read and one write for the whole batch (the blob is large)."""
    if not items:
        return
    with app.app_context():
        rec = cfg["cache_model"].query.get(1)
        if not rec:
            return
        data = rec.data()
        datasets = data.get("datasets") or []
        summary = data.setdefault("summary", {})
        for row, old_result in items:
            datasets = [d for d in datasets if d.get("name") != row["name"]]
            new_row = dict(row)
            kept = cfg["finalize_datasets"]([new_row])
            if kept:
                datasets.append(_slim_row(kept[0]) if cfg.get("slim_blob") else kept[0])
            pkg = row.get("pkg_type") or "dataset"
            was, now = bool(old_result and old_result.get("conforms")), bool(row.get("conforms"))
            if old_result is None:
                summary["checked"] = summary.get("checked", 0) + 1
            if was != now:
                summary["conforms"] = max(0, summary.get("conforms", 0) + (1 if now else -1))
                bt = (summary.get("by_type") or {}).get(pkg)
                if bt is not None:
                    bt["conforms"] = max(0, bt.get("conforms", 0) + (1 if now else -1))
            if data.get("violation_properties") is not None:
                old_p, new_p = _props_of((old_result or {}).get("details")), _props_of(row.get("details"))
                vp = data["violation_properties"]
                for path in set(old_p["props"]) | set(new_p["props"]):
                    e = vp.setdefault(path, {"violations": 0, "datasets": 0})
                    for k in ("violations", "datasets"):
                        e[k] += new_p["props"].get(path, {}).get(k, 0) - old_p["props"].get(path, {}).get(k, 0)
                    if e["violations"] <= 0 and e["datasets"] <= 0:
                        del vp[path]
                data["datasets_with_violations"] = max(0, data.get("datasets_with_violations", 0) + new_p["datasets_with"] - old_p["datasets_with"])
        data["datasets"] = datasets
        for key, predicate in cfg["summary_flag_fields"]:
            summary[key] = sum(1 for r in datasets if predicate(r))
        if cfg.get("summary_extra"):
            summary.update(cfg["summary_extra"](datasets))
        rec.data_json = json.dumps(data)
        db.session.commit()


def _patch_check_blob(check_type: str, cfg: dict, row: dict, old_result: dict | None) -> None:
    _patch_check_blob_many(check_type, cfg, [(row, old_result)])


def _recheck_one(check_type: str, cfg: dict, d: dict):
    """Validates one listed package (d = a _list_packages item) in an isolated process and refreshes its per-dataset cache row.
    -> (result, previous result or None, error text or None). The stored whole-run result is patched by the caller."""
    prior = cfg["dataset_cache_model"].query.get(d["name"])
    old_result = None
    if prior and prior.result_json:
        cached = prior.result()
        if isinstance(cached, dict) and isinstance(cached.get("result"), dict):
            old_result = cached["result"]
    result = _run_check_one_isolated(check_type, d["name"])
    if "error" in result:
        return None, old_result, str(result["error"])[:160]
    cfg["augment_row"](result, d)
    _persist_checked_rows(cfg, {d["name"]: d["org_slug"]}, [(d["name"], d["metadata_modified"], result)])
    return result, old_result, None


@app.route("/api/quality/<check_type>-check/recheck", methods=["POST"])
def recheck_dataset(check_type):
    global _recheck_inflight
    cfg = _QUALITY_CHECKS.get(check_type)
    if not cfg:
        return jsonify({"error": "Unknown check type"}), 404
    body = freq.get_json(silent=True) or {}
    name = str(body.get("name") or "").strip()
    if not _RECHECK_NAME.match(name):
        return jsonify({"error": "Invalid dataset name"}), 400
    scope = _session_org_scope()
    try:
        found = [d for d in _list_packages(f'name:"{name}"' + (f' AND {cfg["scope_fq"]}' if cfg["scope_fq"] else "")) if d["name"] == name]
    except Exception:
        return jsonify({"error": "The portal could not be reached; try again in a minute."}), 502
    # not theirs and not part of this check look the same: never confirm that another organization's dataset exists
    if not found or (scope is not None and found[0]["org_slug"] not in scope):
        return jsonify({"error": "That dataset is not part of this check."}), 404
    d = found[0]
    who = session.get("user_id") or session.get("email") or "anon"
    now = time.time()
    with _recheck_lock:
        if now - _recheck_last.get((who, check_type, name), 0) < _RECHECK_COOLDOWN or _recheck_inflight >= _RECHECK_MAX_INFLIGHT:
            return jsonify({"error": "Please wait a moment before checking again."}), 429
        _recheck_last[(who, check_type, name)] = now
        _recheck_inflight += 1
        for k in [k for k, v in _recheck_last.items() if now - v > 600]:
            del _recheck_last[k]
    try:
        result, old_result, err = _recheck_one(check_type, cfg, d)
    finally:
        with _recheck_lock:
            _recheck_inflight -= 1
    if err:
        return jsonify({"error": "The dataset could not be checked right now: " + err}), 502
    _patch_check_blob(check_type, cfg, result, old_result)
    return jsonify({"ok": True, "name": name, "title": result.get("title") or name, "conforms": bool(result.get("conforms")), "violation_count": result.get("violation_count", 0)})


# ── "Check all my datasets": an org admin's own run ─────────────────────────────────────────────────────────────────────────
# Same validation as the nightly run, limited to the user's organizations, in the background with a live count. Limits (decided 2026-12-09):
# by default only datasets whose metadata changed since their last check (max _SCOPED_RUN_MAX_DATASETS); "re-check all" (force) max
# _SCOPED_RUN_FORCE_MAX datasets and once an hour per organization; one running job per organization, at most _SCOPED_RUN_MAX_GLOBAL at once
# system-wide, and none while the full run of that check is going (it keeps priority).
_SCOPED_RUN_MAX_DATASETS = 300
_SCOPED_RUN_FORCE_MAX = 100
_SCOPED_RUN_FORCE_COOLDOWN = 3600     # seconds between forced runs of the same organization
_SCOPED_RUN_MAX_GLOBAL = 2
_SCOPED_RUN_STALE = 120               # seconds without a heartbeat = the job was killed (deploy / restart)
_SCOPED_RUN_CHECKPOINT = 20           # datasets between writes to the stored result
_ORG_SLUG = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


def _scoped_job_orgs(job) -> set:
    try:
        return set(json.loads(job.orgs_json))
    except (TypeError, ValueError):
        return set()


def _scoped_job_fresh(job) -> bool:
    return job.status == "running" and bool(job.heartbeat_at) and \
        (datetime.now(timezone.utc).replace(tzinfo=None) - job.heartbeat_at).total_seconds() < _SCOPED_RUN_STALE


def _scoped_job_dict(job) -> dict | None:
    if not job:
        return None
    status = job.status
    if status == "running" and not _scoped_job_fresh(job):
        status = "interrupted"
    return {"id": job.id, "status": status, "force": bool(job.force), "total": job.total, "completed": job.completed,
            "failed": job.failed, "now_ok": job.now_ok, "error": job.error,
            "finished_at": job.finished_at.isoformat() if job.finished_at else None}


def _scoped_targets(cfg: dict, orgs: list, force: bool) -> list:
    """The listed packages of these organizations that a run should (re)check."""
    org_q = " OR ".join(f'organization:"{o}"' for o in orgs)
    fq = f"({org_q})" + (f' AND {cfg["scope_fq"]}' if cfg["scope_fq"] else "")
    listed = _list_packages(fq)
    model = cfg["dataset_cache_model"]
    cached = {r.name: r for r in model.query.filter(model.name.in_([d["name"] for d in listed])).all()} if listed else {}

    def stale(d):
        row = cached.get(d["name"])
        if not row or not row.result_json or row.metadata_modified != d.get("metadata_modified"):
            return True
        try:
            return json.loads(row.result_json).get("_cache_version") != cfg["check_version"]
        except (TypeError, ValueError):
            return True

    if force:   # the least recently checked first, so repeated forced runs walk through a big organization
        listed.sort(key=lambda d: (cached[d["name"]].checked_at if d["name"] in cached and cached[d["name"]].checked_at else datetime.min))
        return listed[:_SCOPED_RUN_FORCE_MAX]
    return [d for d in listed if stale(d)][:_SCOPED_RUN_MAX_DATASETS]


def _run_scoped_check_job(job_id: int) -> None:
    with app.app_context():
        job = ScopedCheckJob.query.get(job_id)
        cfg = _QUALITY_CHECKS[job.check_type]
        pending = []
        def beat(**fields):
            j = ScopedCheckJob.query.get(job_id)
            for k, v in fields.items():
                setattr(j, k, v)
            j.heartbeat_at = datetime.now(timezone.utc).replace(tzinfo=None)
            db.session.commit()
        try:
            targets = _scoped_targets(cfg, sorted(_scoped_job_orgs(job)), bool(job.force))
            beat(total=len(targets))
            done = failed = now_ok = 0
            for d in targets:
                result, old_result, err = _recheck_one(job.check_type, cfg, d)
                done += 1
                if err:
                    failed += 1
                else:
                    pending.append((result, old_result))
                    now_ok += 1 if result.get("conforms") else 0
                if len(pending) >= _SCOPED_RUN_CHECKPOINT:
                    _patch_check_blob_many(job.check_type, cfg, pending)
                    pending = []
                beat(completed=done, failed=failed, now_ok=now_ok)
            _patch_check_blob_many(job.check_type, cfg, pending)
            beat(status="done", finished_at=datetime.now(timezone.utc).replace(tzinfo=None))
        except Exception as exc:
            try:
                _patch_check_blob_many(job.check_type, cfg, pending)
            except Exception:
                pass
            beat(status="error", error=str(exc)[:300], finished_at=datetime.now(timezone.utc).replace(tzinfo=None))


@app.route("/api/quality/<check_type>-check/mine", methods=["GET", "POST"])
def scoped_check_run(check_type):
    cfg = _QUALITY_CHECKS.get(check_type)
    if not cfg:
        return jsonify({"error": "Unknown check type"}), 404
    scope = _session_org_scope()
    if scope is None:
        return jsonify({"error": "This is for organization users; use the full check."}), 403
    orgs = sorted(o for o in scope if isinstance(o, str) and _ORG_SLUG.match(o))
    if not orgs:
        return jsonify({"error": "No organizations in your scope."}), 400
    mine = [j for j in ScopedCheckJob.query.filter_by(check_type=check_type).order_by(ScopedCheckJob.id.desc()).limit(50).all()
            if _scoped_job_orgs(j) & set(orgs)]
    if freq.method == "GET":
        return jsonify({"job": _scoped_job_dict(mine[0] if mine else None)})

    force = bool((freq.get_json(silent=True) or {}).get("force"))
    if any(_scoped_job_fresh(j) for j in mine):
        return jsonify({"error": "A check of your organizations is already running.", "job": _scoped_job_dict(next(j for j in mine if _scoped_job_fresh(j)))}), 409
    if _get_check_status(check_type)["running"]:
        return jsonify({"error": "The full check is running right now; try again when it has finished."}), 409
    if sum(1 for j in ScopedCheckJob.query.filter_by(status="running").all() if _scoped_job_fresh(j)) >= _SCOPED_RUN_MAX_GLOBAL:
        return jsonify({"error": "Several organizations are checking at the moment; try again in a few minutes."}), 429
    if force:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        last = next((j for j in mine if j.force and j.created_at), None)
        if last and (now - last.created_at).total_seconds() < _SCOPED_RUN_FORCE_COOLDOWN:
            wait = int(_SCOPED_RUN_FORCE_COOLDOWN - (now - last.created_at).total_seconds())
            return jsonify({"error": f"A full re-check of your datasets can be started once an hour; try again in {wait // 60 + 1} minutes.", "retry_after": wait}), 429
    job = ScopedCheckJob(check_type=check_type, user_id=session.get("user_id"), orgs_json=json.dumps(orgs), force=force, status="running",
                         heartbeat_at=datetime.now(timezone.utc).replace(tzinfo=None))
    db.session.add(job)
    db.session.commit()
    threading.Thread(target=_run_scoped_check_job, args=(job.id,), daemon=True).start()
    return jsonify({"started": True, "job": _scoped_job_dict(job)})


@app.route("/api/quality/<check_type>-check/export")
def check_export(check_type):
    cfg = _QUALITY_CHECKS.get(check_type)
    if not cfg:
        return jsonify({"error": "Unknown check type"}), 404

    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment

    result = _load_check_result_for_user(check_type)
    if not result:
        return jsonify({"error": f"No {cfg['export_no_results_label']} check results to export yet."}), 404

    datasets = result.get("datasets") or []

    # Mirrors the on-screen summary-card filters and search box exactly, so
    # exporting after narrowing the table down produces a file with just
    # what's currently shown. HVD excludes compliant (zero-issue) datasets by
    # default, same as its on-screen table -- unless "compliant" itself is an
    # active filter, an explicit ask to include them; DCAT-AP/GeoDCAT-AP never
    # excluded anything by default.
    predicates = cfg["export_predicates"]
    filters = [f for f in (freq.args.get("filters") or "").split(",") if f in predicates]
    if cfg["export_default_exclude_compliant"] and "compliant" not in filters:
        datasets = [d for d in datasets if d.get("flagged", True)]
    if filters:
        datasets = [d for d in datasets if all(predicates[f](d) for f in filters)]
    q = _search_normalize((freq.args.get("q") or "").strip())
    if q:
        datasets = [
            d for d in datasets
            if q in _search_normalize(d.get("title", "")) or q in _search_normalize(d.get("org_title", ""))
        ]
    datasets = sorted(datasets, key=lambda d: (d.get("org_title") or "", -(d.get("violation_count") or 0)))

    # Rows in the stored result carry no violation details (see _slim_row): read them from the per-dataset cache.
    pending = [d["name"] for d in datasets if d.get("has_details") and "details" not in d]
    details_by_name = _load_check_details(cfg, pending) if pending else {}

    wb = Workbook()

    summary_ws = wb.active
    summary_ws.title = "Summary"
    s = result.get("summary") or {}
    summary_rows = [
        (cfg["export_total_label"], s.get("total")),
        ("Checked", s.get("checked")),
        ("Could not be fetched", s.get("failed_to_fetch")),
        ("Reused from cache", s.get("reused_from_cache")),
        ("Conforms to SHACL shapes", s.get("conforms")),
    ] + [(label, s.get(key)) for label, key in cfg["export_extra_summary_rows"]] + [
        ("Run finished at", result.get("finished_at")),
        ("Partial run (cancelled early)", "Yes" if result.get("partial") else "No"),
    ]
    hdr_font = Font(bold=True, color="FFFFFF")
    hdr_fill = PatternFill("solid", fgColor="2563EB")
    for row_idx, (label, value) in enumerate(summary_rows, 1):
        summary_ws.cell(row_idx, 1, label).font = Font(bold=True)
        summary_ws.cell(row_idx, 2, value)
    summary_ws.column_dimensions["A"].width = 32
    summary_ws.column_dimensions["B"].width = 24

    ws = wb.create_sheet(cfg["export_sheet_name"])
    columns = [
        ("org_title",       "Organization", lambda d: d.get("org_title") or ""),
        ("title",           "Dataset",      lambda d: d.get("title") or d.get("name") or ""),
        ("url",             "URL",          lambda d: f"{config.PORTAL_BASE}/dataset/{d.get('name', '')}"),
        ("conforms",        "Conforms",     lambda d: "Yes" if d.get("conforms") else "No"),
        ("violation_count", "Violations",   lambda d: d.get("violation_count") or 0),
        ("warning_count",   "Warnings",     lambda d: d.get("warning_count") or 0),
    ] + list(cfg["export_extra_columns"]) + [
        ("issues", "Issues", lambda d: "\n".join(
            f"[{v.get('severity')}] {v.get('message')}" + (f" (×{v['count']})" if v.get("count", 1) > 1 else "")
            for v in (d.get("details") or details_by_name.get(d.get("name")) or [])
        )),
    ]
    for col_idx, (_key, header, _getter) in enumerate(columns, 1):
        cell = ws.cell(1, col_idx, header)
        cell.font = hdr_font
        cell.fill = hdr_fill
        cell.alignment = Alignment(horizontal="center")

    for ri, d in enumerate(datasets, 2):
        for col_idx, (key, _header, getter) in enumerate(columns, 1):
            cell = ws.cell(ri, col_idx, getter(d))
            if key == "issues":
                cell.alignment = Alignment(wrap_text=True, vertical="top")

    for col in ws.columns:
        width = max((len(str(cell.value or "").split("\n")[0]) for cell in col), default=0)
        ws.column_dimensions[col[0].column_letter].width = min(width + 2, 60)

    if datasets:
        ws.auto_filter.ref = ws.dimensions
        ws.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return send_file(
        buf,
        as_attachment=True,
        download_name=f"{cfg['export_filename_prefix']}_{today}.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.route("/api/quality/<check_type>-check/clear", methods=["POST"])
def clear_check_cache(check_type):
    cfg = _QUALITY_CHECKS.get(check_type)
    if not cfg:
        return jsonify({"error": "Unknown check type"}), 404
    err = _require_admin()
    if err:
        return err
    if _get_check_status(check_type)["running"]:
        return jsonify({"cleared": False, "reason": "running"})
    cfg["dataset_cache_model"].query.delete()
    cfg["cache_model"].query.delete()
    db.session.commit()
    _set_check_status(check_type, error=None, started_at=None, total=0, completed=0)
    return jsonify({"cleared": True})


# ── EU Metadata Quality Assessment (MQA) score ──────────────────────────────
# Not a SHACL check we run ourselves -- data.europa.eu already continuously
# computes this for every national catalogue it harvests (FAIR+ dimensions:
# findability, accessibility, interoperability, reusability, contextuality)
# and publishes it via a small public JSON API. We just fetch and cache it
# periodically; there's nothing to run/cancel and no admin gate on reading it.
_MQA_CATALOGUE_ID = "data-gov-gr"
_MQA_REFRESH_INTERVAL = 24 * 3600  # data.europa.eu recomputes this periodically, not in real time
_mqa_lock = threading.Lock()


def _save_mqa_cache(result: dict) -> None:
    with app.app_context():
        row = MqaCache.query.get(1)
        if not row:
            row = MqaCache(id=1, data_json="{}")
            db.session.add(row)
        row.data_json  = json.dumps(result)
        row.fetched_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.session.commit()


def _normalize_mqa(data):
    """data.europa.eu's MQA API (metricsVersion 2.x) no longer publishes per-dimension
    scores -- only an overall {value, max}, entity counts, and per-metric coverage with
    each metric's weight and dimension. Reshape that into what the page renders: the
    official overall score, plus per-dimension *weighted metric coverage* computed here
    (sum of weight x coverage over that dimension's metrics, across datasets/distributions/
    data services). Idempotent, so it also repairs a row cached in the raw v2 shape."""
    if not isinstance(data, dict) or "dimensions" in data or not isinstance(data.get("score"), dict):
        return data
    dims = {}
    for entity, metrics in ((data.get("coverage") or {}).get("value") or {}).items():
        for m in metrics or []:
            cov, weight, dim = m.get("coverage"), m.get("weight"), m.get("dimension")
            if cov is None or not weight or not dim or not m.get("evaluated"):
                continue
            d = dims.setdefault(dim, {"points": 0.0, "max": 0.0, "metrics": 0})
            d["points"] += weight * cov / 100
            d["max"] += weight
            d["metrics"] += 1
    for d in dims.values():
        d["percentage"] = round(100 * d["points"] / d["max"]) if d["max"] else 0
        d["points"], d["max"] = round(d["points"], 2), round(d["max"], 2)
    return {
        "score": data["score"].get("value"), "max_score": data["score"].get("max"),
        "date": data["score"].get("date"),
        "counts": (data.get("counts") or {}).get("value") or {},
        "dimensions": dims,
    }


def _record_mqa_snapshot(data) -> bool:
    """Append this MQA reading to the history -- unless it's the same published score
    (same date and value) as the last one, since we re-fetch daily but data.europa.eu
    recomputes far less often."""
    if not isinstance(data, dict) or data.get("score") is None:
        return False
    with app.app_context():
        last = MqaSnapshot.query.order_by(MqaSnapshot.id.desc()).first()
        if last and last.score_date == data.get("date") and last.score == data["score"]:
            return False
        db.session.add(MqaSnapshot(
            score_date=data.get("date"), score=data["score"], max_score=data.get("max_score"),
            counts_json=json.dumps(data.get("counts") or {}), dimensions_json=json.dumps(data.get("dimensions") or {}),
        ))
        db.session.commit()
        return True


def _load_mqa_cache():
    with app.app_context():
        row = MqaCache.query.get(1)
        cached = row.data() if row else None
        if cached and "data" in cached:
            cached["data"] = _normalize_mqa(cached["data"])
        return cached


def _do_refresh_mqa() -> dict:
    with _mqa_lock:
        r = requests.get(
            f"https://data.europa.eu/api/mqa/cache/catalogues/{_MQA_CATALOGUE_ID}",
            headers={"User-Agent": "DataGovGR-Dashboard/1.0"}, timeout=30,
        )
        r.raise_for_status()
        data = r.json()
        results = ((data or {}).get("result") or {}).get("results") or []
        if not results:
            raise ValueError("data.europa.eu returned no MQA results for this catalogue")
        result = {"data": _normalize_mqa(results[0]), "fetched_at": datetime.now(timezone.utc).isoformat()}
        _save_mqa_cache(result)
        if _record_mqa_snapshot(result["data"]):
            # A newly published score: refresh their violation list too (slow -- background).
            threading.Thread(target=_fetch_mqa_violation_summary, daemon=True).start()
        return result


@app.route("/api/quality/mqa")
def get_mqa():
    cached = _load_mqa_cache()
    return jsonify({"result": cached})


# ── data.europa.eu's DCAT-AP violations vs our own DCAT-AP check ─────────────────
# Their endpoint pages by `offset`, and a deep offset is slow and erratic (measured: ~1 s at the start of
# the list, 8-25 s for even a 1000-row page past offset 80k, and one 20k-row page deep in exceeded 180 s).
# So: modest pages, a long timeout, several retries -- and a page that still fails is skipped and the
# result is marked partial, rather than throwing away everything fetched so far.
_MQA_VIOLATIONS_PAGE = 5000
_MQA_VIOLATIONS_TIMEOUT = 240
_MQA_VIOLATIONS_ATTEMPTS = 4
# The fetch stamps a heartbeat on every page/attempt. A "running" flag whose heartbeat is older than this is
# a fetch that died (e.g. a deploy restarted the process mid-pull), not a live one -- longest legitimate gap is
# one request timeout plus a retry sleep.
_MQA_VIOLATIONS_HEARTBEAT_STALE = 330
_mqa_viol_status = _SharedCache("mqa_violations", {
    "status": {"running": False, "started_at": None, "heartbeat": None, "fetched": 0, "total": 0,
               "attempt": 0, "retrying": None, "error": None}})
_mqa_viol_lock = threading.Lock()


def _mqa_viol_get() -> dict:
    return dict(_mqa_viol_status["status"])


def _mqa_viol_set(**kw) -> None:
    st = _mqa_viol_get()
    st.update(kw)
    st["heartbeat"] = time.time()
    _mqa_viol_status["status"] = st


def _mqa_viol_running(st=None) -> bool:
    st = st or _mqa_viol_get()
    return bool(st.get("running") and st.get("heartbeat") and time.time() - st["heartbeat"] < _MQA_VIOLATIONS_HEARTBEAT_STALE)


def _aggregate_eu_violations(rows, agg: dict) -> None:
    """Folds one page of their violation rows into agg: per-property violation/dataset/severity/
    constraint counts, and a violation count per dataset (keyed by their dataset id)."""
    for r in rows:
        path = r.get("resultPath") or ""
        prop = agg["properties"].setdefault(path, {"violations": 0, "datasets": set(), "severities": {}, "constraints": {}})
        prop["violations"] += 1
        ref = (r.get("reference") or "").rsplit("/", 1)[-1]
        if ref:
            prop["datasets"].add(ref)
            agg["per_dataset"][ref] = agg["per_dataset"].get(ref, 0) + 1
        sev = (r.get("resultSeverity") or "").rsplit("#", 1)[-1] or "Unknown"
        prop["severities"][sev] = prop["severities"].get(sev, 0) + 1
        constraint = (r.get("resultMessage") or "").split(" : ", 1)[0].strip()[:80] or "Unknown"
        prop["constraints"][constraint] = prop["constraints"].get(constraint, 0) + 1


def _finish_eu_violation_summary(agg: dict, total: int, rows_seen=None, skipped_pages=0) -> dict:
    props = [{"path": path, "violations": p["violations"], "datasets": len(p["datasets"]),
              "severities": p["severities"], "constraints": p["constraints"]}
             for path, p in agg["properties"].items()]
    props.sort(key=lambda p: -p["violations"])
    return {"total": total, "rows_seen": total if rows_seen is None else rows_seen,
            "complete": not skipped_pages, "skipped_pages": skipped_pages,
            "datasets_with_violations": len(agg["per_dataset"]),
            "properties": props, "per_dataset": agg["per_dataset"]}


def _fetch_mqa_violation_summary() -> bool:
    """Pulls data.europa.eu's full DCAT-AP violation list for our catalogue (paged), aggregates it
    as it goes, and stores the summary. Runs in a background thread; progress/errors live in the
    shared status so every worker can show them. Returns whether a summary was stored."""
    with _mqa_viol_lock:
        if _mqa_viol_running():
            return False
        _mqa_viol_set(running=True, started_at=time.time(), fetched=0, total=0, attempt=0, retrying=None, error=None)
    try:
        url = f"https://data.europa.eu/api/mqa/cache/catalogues/{_MQA_CATALOGUE_ID}/violations"
        headers = {"User-Agent": "DataGovGR-Dashboard/1.0"}
        agg = {"properties": {}, "per_dataset": {}}
        # One cheap request first: it gives the total (so the page can show "0 / 158,700" at once instead of
        # "0 / 0" until the first big page lands) and fails fast if data.europa.eu can't be reached at all.
        last_error = None
        total = None
        for attempt in range(_MQA_VIOLATIONS_ATTEMPTS):
            try:
                _mqa_viol_set(attempt=attempt + 1)
                r = requests.get(url, params={"limit": 1, "offset": 0}, headers=headers, timeout=60)
                r.raise_for_status()
                total = r.json()["result"]["count"]
                _mqa_viol_set(total=total, retrying=None)
                break
            except Exception as exc:
                last_error = exc
                _mqa_viol_set(retrying=str(exc)[:160])
                if attempt < _MQA_VIOLATIONS_ATTEMPTS - 1:
                    time.sleep(5 * (attempt + 1))
        if total is None:
            raise last_error
        offset, rows_seen, skipped = 0, 0, 0
        while offset < total:
            rows = None
            for attempt in range(_MQA_VIOLATIONS_ATTEMPTS):
                try:
                    _mqa_viol_set(attempt=attempt + 1)
                    r = requests.get(url, params={"limit": _MQA_VIOLATIONS_PAGE, "offset": offset},
                                     headers=headers, timeout=_MQA_VIOLATIONS_TIMEOUT)
                    r.raise_for_status()
                    body = r.json()["result"]
                    rows, total = body["results"], body["count"]
                    _mqa_viol_set(retrying=None)
                    break
                except Exception as exc:
                    last_error = exc
                    _mqa_viol_set(retrying=str(exc)[:160])
                    if attempt < _MQA_VIOLATIONS_ATTEMPTS - 1:
                        time.sleep(10 * (attempt + 1))
            if rows is None:
                skipped += 1          # this page won't come: carry on with the rest, mark the result partial
                offset += _MQA_VIOLATIONS_PAGE
                continue
            if not rows:
                break
            _aggregate_eu_violations(rows, agg)
            offset += _MQA_VIOLATIONS_PAGE
            rows_seen += len(rows)
            _mqa_viol_set(fetched=rows_seen, total=total or 0)
        if not rows_seen:
            raise last_error or RuntimeError("data.europa.eu returned no violations")
        summary = _finish_eu_violation_summary(agg, total or rows_seen, rows_seen, skipped)
        cached = _load_mqa_cache()
        score_date = ((cached or {}).get("data") or {}).get("date")
        with app.app_context():
            db.session.add(MqaViolationSummary(score_date=score_date, total_violations=summary["total"],
                                               data_json=json.dumps(summary)))
            db.session.commit()
            for old in MqaViolationSummary.query.order_by(MqaViolationSummary.id.desc()).offset(5).all():
                db.session.delete(old)
            db.session.commit()
        _mqa_viol_set(running=False, retrying=None)
        return True
    except Exception as exc:
        _mqa_viol_set(running=False, retrying=None, error=str(exc)[:300])
        return False


def _our_dcat_violations():
    """Our own DCAT-AP check's violations, grouped the same way (by property IRI), or None if it has
    never produced a result. Warnings are left out -- they are not what the EU side counts."""
    result = _load_check_result("dcat")
    if not result:
        return None
    if result.get("violation_properties") is not None:
        props, datasets_with = result["violation_properties"], result.get("datasets_with_violations", 0)
    else:                                   # a result stored before rows were slimmed still carries details
        agg = _new_violation_agg()
        for d in result.get("datasets") or []:
            _accumulate_violation_props(agg, d.get("details"))
        props, datasets_with = agg["props"], agg["datasets_with"]
    summary = result.get("summary") or {}
    return {"properties": props, "violations": sum(p["violations"] for p in props.values()),
            "datasets_with_violations": datasets_with, "checked": summary.get("checked"),
            "total": summary.get("total"), "finished_at": result.get("finished_at"), "partial": result.get("partial")}


def _mqa_viol_status_for_ui() -> dict:
    st = _mqa_viol_get()
    running = _mqa_viol_running(st)
    st["running"] = running
    st["elapsed"] = int(time.time() - st["started_at"]) if running and st.get("started_at") else 0
    return st


@app.route("/api/quality/mqa/comparison")
def get_mqa_comparison():
    latest = MqaViolationSummary.query.order_by(MqaViolationSummary.id.desc()).first()
    eu_summary = latest.data() if latest else None
    ours = _our_dcat_violations()
    cached = _load_mqa_cache()
    assessed = (((cached or {}).get("data") or {}).get("counts") or {}).get("datasets")
    eu_by_path = {p["path"]: p for p in (eu_summary or {}).get("properties", [])}
    our_by_path = (ours or {}).get("properties", {})
    rows = []
    for path in set(eu_by_path) | set(our_by_path):
        eu, our = eu_by_path.get(path), our_by_path.get(path)
        rows.append({
            "path": path,
            "eu_violations": eu["violations"] if eu else 0, "eu_datasets": eu["datasets"] if eu else 0,
            "eu_constraints": eu["constraints"] if eu else {},
            "our_violations": our["violations"] if our else 0, "our_datasets": our["datasets"] if our else 0,
        })
    rows.sort(key=lambda r: -max(r["eu_violations"], r["our_violations"]))
    return jsonify({
        "eu": None if not latest else {
            "fetched_at": latest.fetched_at.isoformat() if latest.fetched_at else None, "score_date": latest.score_date,
            "violations": eu_summary["total"], "datasets_with_violations": eu_summary["datasets_with_violations"],
            "datasets_assessed": assessed, "complete": eu_summary.get("complete", True),
            "rows_seen": eu_summary.get("rows_seen", eu_summary["total"])},
        "ours": None if not ours else {k: v for k, v in ours.items() if k != "properties"},
        "rows": rows,
        "status": _mqa_viol_status_for_ui(),
        "can_refresh": bool(session.get("is_admin")),
    })


@app.route("/api/quality/mqa/violations/refresh", methods=["POST"])
@limiter.limit("5 per hour")
def refresh_mqa_violations():
    err = _require_admin()
    if err:
        return err
    if _mqa_viol_running():
        return jsonify({"started": False, "already_running": True})
    threading.Thread(target=_fetch_mqa_violation_summary, daemon=True).start()
    return jsonify({"started": True})


@app.route("/api/quality/mqa/history")
def get_mqa_history():
    if not MqaSnapshot.query.first():
        # History starts the first time anyone asks after this shipped, from whatever is
        # already cached, instead of waiting for the next daily refresh.
        cached = _load_mqa_cache()
        if cached:
            _record_mqa_snapshot(cached.get("data"))
    rows = MqaSnapshot.query.order_by(MqaSnapshot.id).limit(1000).all()
    return jsonify({"history": [r.to_dict() for r in rows]})


@app.route("/api/quality/mqa/refresh", methods=["POST"])
def refresh_mqa():
    err = _require_admin()
    if err:
        return err
    try:
        result = _do_refresh_mqa()
        return jsonify({"refreshed": True, "result": result})
    except Exception as exc:
        return jsonify({"refreshed": False, "error": str(exc)}), 502


@app.route("/api/trigger-check", methods=["POST"])
@limiter.limit("10 per hour")
def trigger_check():
    threading.Thread(target=run_health_checks, daemon=True).start()
    return jsonify({"ok": True, "timestamp": datetime.now(timezone.utc).isoformat()})


@app.route("/api/debug/portal")
def debug_portal():
    h = {"User-Agent": "DataGovGR-Dashboard/1.0"}
    results = {}
    get_calls = [
        ("package_search",        f"{config.PORTAL_BASE}/api/3/action/package_search",  {"rows": 0}),
        ("package_search_types",  f"{config.PORTAL_BASE}/api/3/action/package_search",  {"rows": 0, "facet.field": '["type"]', "facet.limit": 50}),
        ("resource_search",       f"{config.PORTAL_BASE}/api/3/action/resource_search", {"query": "name:", "limit": 0}),
        ("status_show",           f"{config.PORTAL_BASE}/api/3/action/status_show",     {}),
    ]
    post_calls = [
        ("organization_list", f"{config.PORTAL_BASE}/api/3/action/organization_list", {}),
    ]
    for name, url, params in get_calls:
        try:
            r = requests.get(url, params=params, headers=h, timeout=config.REQUEST_TIMEOUT)
            try:
                body = r.json()
            except Exception:
                body = r.text[:500]
            results[name] = {"status": r.status_code, "body": body}
        except Exception as exc:
            results[name] = {"error": str(exc)}
    for name, url, payload in post_calls:
        try:
            r = requests.post(url, json=payload, headers=h, timeout=config.REQUEST_TIMEOUT)
            try:
                body = r.json()
            except Exception:
                body = r.text[:500]
            results[name] = {"status": r.status_code, "body": body}
        except Exception as exc:
            results[name] = {"error": str(exc)}
    return jsonify(results)


@app.route("/api/organizations", methods=["GET", "POST"])
@limiter.limit("10 per hour", methods=["POST"])
def organizations():
    if freq.method == "POST" or _orgs_cache["data"] is None:
        # Quick fetch returns data immediately (org list only, no last_updated).
        try:
            _fetch_orgs_quick()
        except Exception as exc:
            return jsonify({"error": str(exc)}), 503
        # Full enrichment (package pagination for last_updated) runs in background.
        _orgs_cache["enriching"] = True
        threading.Thread(target=_do_refresh_orgs, daemon=True).start()

    scope = _session_org_scope()
    orgs = _orgs_cache["data"] if scope is None else [o for o in (_orgs_cache["data"] or []) if o.get("name") in scope]
    return jsonify({
        "data":      orgs,
        "fetched_at": _orgs_cache["fetched_at"],
        "enriching":  _orgs_cache["enriching"],
    })


def _norm_org_text(s):
    """Accent/case/punctuation-insensitive key for matching an HRMS org label
    against a CKAN org title (e.g. 'ΥΠΟΥΡΓΕΙΟ ΜΕΤΑΝΑΣΤΕΥΣΗΣ ΚΑΙ ΑΣΥΛΟΥ' vs
    'Υπουργείο Μετανάστευσης και Ασύλου')."""
    if not s:
        return ""
    s = unicodedata.normalize("NFD", str(s).strip())
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = re.sub(r"[^\w\s]", " ", s.lower())
    return re.sub(r"\s+", " ", s).strip()


@app.route("/api/organizations/<org_name>/diavgeia-refresh", methods=["POST"])
def organization_diavgeia_refresh(org_name):
    if not _org_in_scope(org_name):
        return jsonify({"error": "Forbidden"}), 403
    try:
        items, matched, refreshed = _refresh_org_diavgeia(org_name, force=True)
    except Exception as exc:
        app.logger.warning("Diavgeia lookup for %s failed: %s", org_name, exc)
        return jsonify({"error": "Diavgeia unavailable"}), 503
    cached = next((o for o in (_orgs_cache.get("data") or []) if o.get("name") == org_name), None) or {}
    return jsonify({"diavgeia": items, "matched": matched, "refreshed": refreshed,
                    "checked": cached.get("diavgeia_checked")})


@app.route("/api/organizations/<org_name>/private-datasets")
def organization_private_datasets(org_name):
    """The organization's PRIVATE datasets (read-only list for the Organizations tab): title, name, last change, resource
    count, link. Needs the portal token (private datasets are invisible without it). Optional q (title search), start, rows (<= 100)."""
    if not _org_in_scope(org_name):
        return jsonify({"error": "Forbidden"}), 403
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", org_name or ""):
        return jsonify({"error": "Bad organization"}), 400
    if not config.TOKEN:
        return jsonify({"error": "Portal token not configured"}), 503
    try:
        start = max(0, int(freq.args.get("start", 0)))
        rows = min(100, max(1, int(freq.args.get("rows", 50))))
    except ValueError:
        return jsonify({"error": "Bad paging"}), 400
    params = {"rows": rows, "start": start, "include_private": "true", "sort": "metadata_modified desc",
              "fq": f'organization:"{org_name}" AND capacity:private AND type:dataset'}
    q = (freq.args.get("q") or "").strip()
    if q:
        params["q"] = q[:200]
    try:
        r = requests.get(f"{config.API_BASE}/package_search", params=params, headers=_api_headers(),
                         timeout=config.REQUEST_TIMEOUT)
        d = r.json() if r.status_code == 200 else {}
    except Exception:
        return jsonify({"error": "Portal unavailable"}), 503
    if not d.get("success"):
        return jsonify({"error": "Portal unavailable"}), 503
    res = d["result"]
    return jsonify({
        "count": res.get("count", 0), "start": start,
        "results": [{
            "name": p.get("name"),
            "title": p.get("title") or p.get("name"),
            "metadata_modified": p.get("metadata_modified"),
            "num_resources": p.get("num_resources", len(p.get("resources") or [])),
            "url": f"{config.PORTAL_BASE}/dataset/{p.get('name')}",
        } for p in (res.get("results") or [])],
    })


@app.route("/api/organizations/<org_name>")
def organization_detail(org_name):
    if not _org_in_scope(org_name):
        return jsonify({"error": "Forbidden"}), 403
    headers = {"User-Agent": "DataGovGR-Dashboard/1.0"}
    result = {}

    # This route only requires "orgs" or "datasets" access (see
    # _TAB_ROUTE_RULES) -- but some of what it returns (member emails,
    # comms_summary) is otherwise gated behind "contacts"/"comms"
    # specifically, so a requester without those still needs those pieces
    # left out below rather than just being handed them because they came
    # along for the ride on an allowed route.
    _allowed_tabs = _session_allowed_tabs()
    _has_contacts_access = _allowed_tabs is None or "contacts" in _allowed_tabs
    _has_comms_access = _allowed_tabs is None or "comms" in _allowed_tabs
    _has_quality_access = _allowed_tabs is None or "quality" in _allowed_tabs

    try:
        r = requests.get(
            f"{config.PORTAL_BASE}/api/3/action/organization_show",
            params={"id": org_name},
            timeout=config.REQUEST_TIMEOUT,
            headers=headers,
        )
        if r.status_code == 200:
            data = r.json()
            if data.get("success"):
                org = data["result"]
                result["org"] = {
                    "name":          org.get("name"),
                    "title":         org.get("title") or org.get("name"),
                    "description":   (org.get("description") or "").strip(),
                    "image_url":     org.get("image_display_url") or org.get("image_url") or "",
                    "package_count": org.get("package_count", 0),
                    "created":       org.get("created"),
                    "state":         org.get("state"),
                    "members":       [],
                }
    except Exception as exc:
        return jsonify({"error": str(exc)}), 503

    if not result.get("org"):
        return jsonify({"error": "Organization not found"}), 404

    try:
        r = requests.get(
            f"{config.PORTAL_BASE}/api/3/action/package_search",
            params={"fq": f"organization:{org_name}", "rows": 6, "sort": "metadata_modified desc"},
            timeout=config.REQUEST_TIMEOUT,
            headers=headers,
        )
        if r.status_code == 200:
            data = r.json()
            if data.get("success"):
                result["recent_datasets"] = [
                    {
                        "name":              pkg.get("name"),
                        "title":             pkg.get("title") or pkg.get("name"),
                        "metadata_modified": pkg.get("metadata_modified"),
                        "num_resources":     sum(
                            1 for r in (pkg.get("resources") or [])
                            if r.get("name") != "Όλα τα δεδομένα πόρων"
                        ),
                        "notes":             (pkg.get("notes") or "")[:300].strip(),
                    }
                    for pkg in data["result"]["results"]
                ]
    except Exception:
        result["recent_datasets"] = []

    # Data-availability decisions (portal "decision" packages + Diavgeia), from
    # the orgs cache -- display only.
    _cached = next((o for o in (_orgs_cache.get("data") or []) if o.get("name") == org_name), None) or {}
    result["org"]["private_resources"] = _cached.get("private_resources")
    result["org"]["private_count"] = _cached.get("private_count")   # None = not known (no token / call failed)
    result["decisions"] = _cached.get("decisions") or []
    result["diavgeia"] = _cached.get("diavgeia") or []
    result["diavgeia_checked"] = _cached.get("diavgeia_checked")
    result["diavgeia_matched"] = bool(_diavgeia_id_for_org(_cached)) if _cached else False

    # Members — requires auth; silently skipped if token absent or API fails
    if config.TOKEN:
        try:
            auth_headers = {**headers, "Authorization": config.TOKEN}
            r = requests.get(
                f"{config.PORTAL_BASE}/api/3/action/organization_show",
                params={"id": org_name, "include_users": True},
                timeout=config.REQUEST_TIMEOUT,
                headers=auth_headers,
            )
            if r.status_code == 200:
                data = r.json()
                if data.get("success"):
                    raw_users = data["result"].get("users") or []

                    # Email/state per username already sit in _pm_cache --
                    # populated by _do_fetch_portal_members's single bulk
                    # user_list call -- so look them up there instead of a
                    # user_show call per member (this route fires on every
                    # openOrgPanel() click; an org with 20-50 members used to
                    # mean 20-50 synchronous outbound CKAN calls just to
                    # render one side panel). Any occurrence of a username is
                    # fine as the lookup source: email/state come from the
                    # same per-user user_list entry regardless of which org
                    # membership row it's attached to.
                    pm_members = (_pm_cache["data"] or {}).get("members") or []
                    user_info_by_name = {}
                    for m in pm_members:
                        uname = m.get("username")
                        if uname and uname not in user_info_by_name:
                            user_info_by_name[uname] = m
                    # Cold cache (never fetched yet) -- kick off the same
                    # background fetch /api/portal-members uses so it's warm
                    # next time, without blocking this response on it.
                    if not _pm_cache["data"] and not _pm_cache["loading"]:
                        threading.Thread(target=_do_fetch_portal_members, daemon=True).start()

                    members = []
                    for u in raw_users:
                        uname = u.get("name", "")
                        info = user_info_by_name.get(uname, {})
                        members.append({
                            "name":         uname,
                            "display_name": u.get("display_name") or u.get("fullname") or uname,
                            "capacity":     u.get("capacity", "member"),
                            "email":        info.get("email", "") if _has_contacts_access else "",
                            "state":        u.get("state") or info.get("state", "active"),
                        })

                    result["org"]["members"] = members
        except Exception:
            pass

    # Communications summary for this org -- this route only requires "orgs"
    # or "datasets" access (see _TAB_ROUTE_RULES), not "comms", so skip the
    # query entirely (rather than just hiding the result) for a requester who
    # doesn't actually have Communications access. Same reasoning as the
    # member-email gate above.
    if _has_comms_access:
        try:
            comms = Communication.query.filter(Communication.org_name == org_name).all()
            if not comms:
                # org_name is a free-text field (see models.Communication) -- some rows
                # were saved with an HRMS org code/label picked via a contact instead of
                # the CKAN slug, so the exact match above misses them. Only worth the
                # full-table scan when the fast path found nothing.
                org_title_key = _norm_org_text(result["org"]["title"])
                if org_title_key:
                    comms = [
                        c for c in Communication.query.filter(Communication.org_title.isnot(None)).all()
                        if _norm_org_text(c.org_title) == org_title_key
                    ]
            status_counts = {}
            latest_date = None
            for c in comms:
                status_counts[c.status] = status_counts.get(c.status, 0) + 1
                if latest_date is None or c.contact_date > latest_date:
                    latest_date = c.contact_date
            result["comms_summary"] = {
                "total":       len(comms),
                "by_status":   status_counts,
                "latest_date": latest_date,
            }
        except Exception:
            result["comms_summary"] = {"total": 0, "by_status": {}, "latest_date": None}

    # Data-quality summary for this org (org-analytics) -- gated on "quality"
    # access the same way comms_summary above is gated on "comms", since
    # this route is reachable from several tabs that don't imply quality
    # access (see _TAB_ROUTE_RULES's own gating of /api/quality/).
    if _has_quality_access:
        try:
            cls_row = OrgClassification.query.get(org_name)
            latest = next((s for s in _latest_org_snapshots() if s.org_slug == org_name), None)
            result["quality_summary"] = {
                "category": cls_row.category if cls_row else None,
                "snapshot": latest.to_dict() if latest else None,
            }
        except Exception:
            result["quality_summary"] = {"category": None, "snapshot": None}

    return jsonify(result)


@app.route("/api/org-analytics/categories")
def org_analytics_categories():
    latest = _latest_org_snapshots()
    by_cat: dict = {}
    for s in latest:
        by_cat.setdefault(s.org_category or "other", []).append(s)

    def _avg(rows, attr):
        vals = [getattr(r, attr) for r in rows if getattr(r, attr) is not None]
        return sum(vals) / len(vals) if vals else None

    categories = [
        {
            "category":              cat,
            "org_count":             len(rows),
            "dataset_count_avg":     _avg(rows, "dataset_count"),
            "hvd_pass_rate_avg":     _avg(rows, "hvd_pass_rate"),
            "dcat_pass_rate_avg":    _avg(rows, "dcat_pass_rate"),
            "geodcat_pass_rate_avg": _avg(rows, "geodcat_pass_rate"),
        }
        for cat, rows in sorted(by_cat.items())
    ]
    return jsonify({
        "categories":  categories,
        "computed_at": latest[0].computed_at.isoformat() if latest else None,
    })


@app.route("/api/org-analytics/<org_slug>/scorecard")
def org_analytics_scorecard(org_slug):
    if not _org_in_scope(org_slug):
        return jsonify({"error": "Forbidden"}), 403
    latest = _latest_org_snapshots()
    mine = next((s for s in latest if s.org_slug == org_slug), None)
    if not mine:
        return jsonify({"error": "No analytics snapshot yet for this organization"}), 404

    def _avg(rates):
        vals = [r for r in rates if r is not None]
        return sum(vals) / len(vals) if vals else None

    def _percentile(rates, mine_rate):
        if mine_rate is None:
            return None
        vals = sorted(r for r in rates if r is not None)
        if not vals:
            return None
        below_or_equal = sum(1 for v in vals if v <= mine_rate)
        return round(100 * below_or_equal / len(vals), 1)

    hvd_rates     = [s.hvd_pass_rate for s in latest]
    dcat_rates    = [s.dcat_pass_rate for s in latest]
    geodcat_rates = [s.geodcat_pass_rate for s in latest]
    dataset_counts = [s.dataset_count for s in latest]

    return jsonify({
        "snapshot": mine.to_dict(),
        "portal_avg": {
            "dataset_count":  _avg(dataset_counts),
            "hvd_pass_rate":  _avg(hvd_rates),
            "dcat_pass_rate": _avg(dcat_rates),
            "geodcat_pass_rate": _avg(geodcat_rates),
        },
        "percentile": {
            "dataset_count":  _percentile(dataset_counts, mine.dataset_count),
            "hvd_pass_rate":  _percentile(hvd_rates, mine.hvd_pass_rate),
            "dcat_pass_rate": _percentile(dcat_rates, mine.dcat_pass_rate),
            "geodcat_pass_rate": _percentile(geodcat_rates, mine.geodcat_pass_rate),
        },
    })


@app.route("/api/org-analytics/<org_slug>/peer-comparison")
def org_analytics_peer_comparison(org_slug):
    if not _org_in_scope(org_slug):
        return jsonify({"error": "Forbidden"}), 403
    latest = _latest_org_snapshots()
    mine = next((s for s in latest if s.org_slug == org_slug), None)
    if not mine:
        return jsonify({"error": "No analytics snapshot yet for this organization"}), 404
    peers = [s for s in latest if s.org_slug != org_slug and s.org_category == mine.org_category]

    def _avg(attr):
        vals = [getattr(s, attr) for s in peers if getattr(s, attr) is not None]
        return sum(vals) / len(vals) if vals else None

    return jsonify({
        "category":  mine.org_category,
        "peer_count": len(peers),
        "mine":      mine.to_dict(),
        "peer_avg": {
            "dataset_count":  _avg("dataset_count"),
            "hvd_pass_rate":  _avg("hvd_pass_rate"),
            "dcat_pass_rate": _avg("dcat_pass_rate"),
            "geodcat_pass_rate": _avg("geodcat_pass_rate"),
        },
    })


@app.route("/api/org-analytics/<org_slug>/trend")
def org_analytics_trend(org_slug):
    if not _org_in_scope(org_slug):
        return jsonify({"error": "Forbidden"}), 403
    rows = (OrgSnapshot.query.filter_by(org_slug=org_slug)
            .order_by(OrgSnapshot.computed_at).all())
    return jsonify({"trend": [r.to_dict() for r in rows]})


@app.route("/api/org-analytics/classifications")
def org_analytics_classifications():
    err = _require_superadmin()
    if err:
        return err
    rows = OrgClassification.query.order_by(OrgClassification.org_title).all()
    return jsonify([r.to_dict() for r in rows])


@app.route("/api/org-analytics/classifications/<org_slug>/override", methods=["POST"])
def org_analytics_set_override(org_slug):
    err = _require_superadmin()
    if err:
        return err
    body = freq.get_json(silent=True) or {}
    category = body.get("category")
    if category not in ORG_CATEGORIES:
        return jsonify({"error": f"category must be one of {', '.join(ORG_CATEGORIES)}"}), 400
    row = OrgClassification.query.get(org_slug)
    if not row:
        return jsonify({"error": "Unknown organization"}), 404
    row.category               = category
    row.is_override            = True
    row.overridden_by_user_id  = session.get("user_id")
    row.overridden_at          = datetime.now(timezone.utc).replace(tzinfo=None)
    db.session.commit()
    return jsonify(row.to_dict())


@app.route("/api/org-analytics/classifications/<org_slug>/override", methods=["DELETE"])
def org_analytics_clear_override(org_slug):
    err = _require_superadmin()
    if err:
        return err
    row = OrgClassification.query.get(org_slug)
    if not row:
        return jsonify({"error": "Unknown organization"}), 404
    row.category               = row.heuristic_category or "other"
    row.is_override            = False
    row.overridden_by_user_id  = None
    row.overridden_at          = None
    db.session.commit()
    return jsonify(row.to_dict())


VALID_STATUSES   = {"Initial Contact", "Intermediate Contact", "Positive Response", "Negative Response", "No Response"}
VALID_MEDIUMS    = {"Telephone", "Email", "In Person", "Other"}
VALID_DIRECTIONS = {"Inbound", "Outbound"}


def _default_deadline(contact_date_str, days=14):
    try:
        d = datetime.strptime(contact_date_str, "%Y-%m-%d").date()
        return (d + timedelta(days=days)).isoformat()
    except (ValueError, TypeError):
        return None


_COMM_STATUS_ORDER = {"Initial Contact": 0, "Intermediate Contact": 1, "Positive Response": 2, "Negative Response": 3, "No Response": 4}


@app.route("/api/communications", methods=["GET"])
def communications_list():
    """Server-side pagination/search/filter/sort for the Communications tab,
    mirroring /api/portal-members's design -- but simpler in one respect:
    there's no slow external fetch to warm a cache for (this queries the DB
    directly, which even at thousands of rows is fast), so unlike Portal
    Members there's no cold-cache/202-polling dance here at all.

    Query params (all optional, freely combinable):
    - q: search text, matched against org_title/org_name/subject/notes.
    - case_status: 'Open' | 'Closed' (the row's *case*, not the row itself).
    - stale: '1' | '0' (the row's case's computed Case.is_stale).
    - status: one of VALID_STATUSES (the row's own status).
    - case_id / org / day: pin the result to one specific group's rows --
      how a group gets "expanded" client-side (see group_by below). `org`
      compares against the same org_title-or-org_name key group_by=org
      groups by; `day` against contact_date verbatim.
    - group_by: '' (default, flat paginated rows) | 'case' | 'org' | 'day'
      -- returns lightweight per-group counts instead of rows; a group's
      actual rows are fetched by re-calling this route with that group's
      case_id/org/day pin set and group_by omitted, exactly the same
      relationship /api/portal-members's org groups have to their expand.
    - sort: 'contact_date' (default) | 'org_title' | 'subject' | 'status'
      -- only meaningful for the flat/expand row response.
    - dir: 'asc' | 'desc' (default 'desc').
    - rows / start: page size (default 50, max 200) / offset -- for the
      flat/expand row response and for group_by's own group listing alike.

    Facet counts (case_status_counts/stale_counts/status_counts) are cross-
    scoped the same way the Contacts tab's summary cards are -- each is
    scoped by the *other* two filter dimensions, not its own -- and are
    computed once per fresh (start=0) call only, mirroring Portal Members'
    role_counts/state_counts/file_counts.
    """
    q_raw    = (freq.args.get("q") or "").strip()
    q        = _search_normalize(q_raw)
    case_status_f = (freq.args.get("case_status") or "").strip()
    stale_f       = (freq.args.get("stale") or "").strip()
    status_f      = (freq.args.get("status") or "").strip()
    case_id_pin   = freq.args.get("case_id")
    org_pin       = freq.args.get("org")
    day_pin       = freq.args.get("day")
    sort_key = (freq.args.get("sort") or "contact_date").strip()
    sort_dir = (freq.args.get("dir") or "desc").strip()
    group_by = (freq.args.get("group_by") or "").strip()
    rows     = min(max(int(freq.args.get("rows", 50) or 50), 1), 200)
    start    = max(int(freq.args.get("start", 0) or 0), 0)

    def matches_q(c):
        if not q:
            return True
        hay = _search_normalize(" ".join(filter(None, [c.org_title, c.org_name, c.subject, c.notes])))
        return q in hay

    sort_map = {
        "org_title": lambda c: _search_normalize(c.org_title or c.org_name or ""),
        "subject":   lambda c: _search_normalize(c.subject or ""),
        "status":    lambda c: _COMM_STATUS_ORDER.get(c.status, 99),
    }

    def sort_and_page(comms):
        if sort_key in sort_map:
            comms.sort(key=sort_map[sort_key], reverse=(sort_dir == "desc"))
        else:
            comms.sort(key=lambda c: (c.contact_date, c.created_at), reverse=(sort_dir != "asc"))
        return comms[start:start + rows]

    # Fast path for a single case's own rows -- how the Cases view's expand
    # (and its own quiet background refresh) actually work, see
    # _fetchCommsCaseRows in app.js. That's the single most frequent call
    # this route gets (once per already-expanded case on every 20s poll AND
    # every SSE new_communication push), yet it only ever needs one case's
    # handful of rows -- there's no reason it should load every Case and
    # every Communication in the database first, the way the general path
    # below does. Facets are skipped here too: a pinned response's facets
    # were never read by any caller (confirmed against _fetchCommsCaseRows,
    # which only reads data.rows) even before this fast path existed, so
    # they were already wasted work, not just slow work.
    if case_id_pin is not None and org_pin is None and day_pin is None and not group_by:
        query = Communication.query.filter(Communication.case_id == case_id_pin).options(
            db.selectinload(Communication.contact_links).joinedload(CommunicationContact.org_contact)
        )
        if status_f:
            query = query.filter(Communication.status == status_f)
        pinned = query.all()
        if case_status_f or stale_f:
            case = Case.query.get(case_id_pin)
            case_ok = (not case_status_f or (case.status if case else None) == case_status_f) and \
                      (not stale_f or ((case.is_stale if case else False) == (stale_f == "1")))
            pinned = pinned if case_ok else []
        if q:
            pinned = [c for c in pinned if matches_q(c)]
        page = sort_and_page(pinned)
        no_facets = {"case_status_counts": None, "stale_counts": None, "status_counts": None}
        return jsonify({"rows": [c.to_dict() for c in page], "total": len(pinned), **no_facets})

    # Eager-load every case's communications FIRST so every row's
    # Communication.to_dict()/`.case.is_stale` access below resolves from
    # SQLAlchemy's identity map (same session) instead of a fresh query per
    # case -- avoids an N+1 across however many distinct cases this page's
    # rows happen to touch. Same reasoning for contact_links/org_contact --
    # to_dict()'s new "contacts" list would otherwise fire two more queries
    # per row (the link rows, then each one's OrgContact).
    cases = Case.query.options(db.selectinload(Case.communications)).all()
    all_comms = Communication.query.options(
        db.selectinload(Communication.contact_links).joinedload(CommunicationContact.org_contact)
    ).all()

    def matches_dims(c):
        cs = c.case
        if case_status_f and (cs.status if cs else None) != case_status_f:
            return False
        if stale_f and ((cs.is_stale if cs else False) != (stale_f == "1")):
            return False
        if status_f and c.status != status_f:
            return False
        return True

    def matches_pins(c):
        if case_id_pin is not None and str(c.case_id) != str(case_id_pin):
            return False
        if org_pin is not None and (c.org_title or c.org_name or "") != org_pin:
            return False
        if day_pin is not None and c.contact_date != day_pin:
            return False
        return True

    filtered = [c for c in all_comms if matches_q(c) and matches_dims(c) and matches_pins(c)]

    # Cross-scoped facet counts -- only computed on a fresh (first-page)
    # call, same convention as Portal Members' role_counts/etc. case_status
    # and stale are CASE-level counts (one per case, not per communication),
    # matching the client's previous _casesData-based computation; status is
    # a communication-level count scoped by the two case-level filters (but
    # never by q, matching the old client behavior where the search box
    # never affected the summary cards).
    case_status_counts = stale_counts = status_counts = None
    if start == 0:
        def case_matches_status_scope(case):
            if not status_f:
                return True
            return any(cm.status == status_f for cm in case.communications)

        case_scope_for_case_status = [cs for cs in cases
                                       if (not stale_f or cs.is_stale == (stale_f == "1"))
                                       and case_matches_status_scope(cs)]
        case_scope_for_stale = [cs for cs in cases
                                 if (not case_status_f or cs.status == case_status_f)
                                 and case_matches_status_scope(cs)]
        case_status_counts = {
            "total": len(case_scope_for_case_status),
            "Open": sum(1 for cs in case_scope_for_case_status if cs.status == "Open"),
            "Closed": sum(1 for cs in case_scope_for_case_status if cs.status == "Closed"),
        }
        stale_counts = {
            "total": len(case_scope_for_stale),
            "1": sum(1 for cs in case_scope_for_stale if cs.is_stale),
            "0": sum(1 for cs in case_scope_for_stale if not cs.is_stale),
        }
        entry_scope = [c for c in all_comms
                       if (not case_status_f or (c.case.status if c.case else None) == case_status_f)
                       and (not stale_f or ((c.case.is_stale if c.case else False) == (stale_f == "1")))]
        status_counts = {"total": len(entry_scope)}
        for key in ("Initial Contact", "Intermediate Contact", "Positive Response", "Negative Response"):
            status_counts[key] = sum(1 for c in entry_scope if c.status == key)

    facets = {"case_status_counts": case_status_counts, "stale_counts": stale_counts, "status_counts": status_counts}

    if group_by == "case":
        case_ids = {c.case_id for c in filtered if c.case_id is not None}
        group_cases = [cs for cs in cases if cs.id in case_ids]
        group_cases.sort(key=lambda cs: cs.opened_at or datetime.min, reverse=True)
        page = group_cases[start:start + rows]
        return jsonify({"groups": [cs.to_dict() for cs in page], "total_groups": len(group_cases), **facets})

    if group_by == "org":
        groups = {}
        for c in filtered:
            key = c.org_title or c.org_name or ""
            g = groups.setdefault(key, {"org_title": key, "org_name": c.org_name, "count": 0,
                                         "latest_date": None, "latest_status": None, "has_open_case": False})
            g["count"] += 1
            if g["latest_date"] is None or c.contact_date > g["latest_date"]:
                g["latest_date"] = c.contact_date
                g["latest_status"] = c.status
            if c.case and c.case.status == "Open":
                g["has_open_case"] = True
        group_list = sorted(groups.values(), key=lambda g: g["latest_date"] or "", reverse=True)
        page = group_list[start:start + rows]
        return jsonify({"groups": page, "total_groups": len(group_list), **facets})

    if group_by == "day":
        counts = {}
        for c in filtered:
            counts[c.contact_date] = counts.get(c.contact_date, 0) + 1
        group_list = sorted(counts.items(), key=lambda kv: kv[0], reverse=True)
        page = group_list[start:start + rows]
        return jsonify({"groups": [{"day": d, "count": n} for d, n in page], "total_groups": len(group_list), **facets})

    page = sort_and_page(filtered)
    return jsonify({"rows": [c.to_dict() for c in page], "total": len(filtered), **facets})


@app.route("/api/communications/subjects", methods=["GET"])
def communications_subjects():
    """Distinct historical subjects, newest-first, for the 'add communication'
    modal's autocomplete datalist. Split out as its own lightweight endpoint
    because that datalist genuinely needs every subject ever logged, not just
    the current page -- the one place in this tab that still wants an
    unpaginated view of the data, so it gets its own minimal query instead of
    forcing /api/communications back into returning everything."""
    rows = Communication.query.with_entities(Communication.subject, Communication.contact_date).all()
    rows.sort(key=lambda r: r[1] or "", reverse=True)
    seen = set()
    subjects = []
    for subj, _ in rows:
        subj = (subj or "").strip()
        if not subj:
            continue
        key = subj.lower()
        if key in seen:
            continue
        seen.add(key)
        subjects.append(subj)
    return jsonify(subjects)


def _sync_communication_contacts(comm, contact_ids):
    """Replaces comm's linked contacts (see CommunicationContact) with
    exactly the given OrgContact ids. None/absent leaves it untouched (used
    by the update endpoint, where the field is optional); an explicit empty
    list clears every link. Silently drops anything that isn't a real
    OrgContact id rather than erroring -- this is always populated from the
    same picker that only ever offers real contacts for the comm's own org
    in the first place, never free-typed."""
    if contact_ids is None:
        return
    CommunicationContact.query.filter_by(communication_id=comm.id).delete()
    seen = set()
    for cid in contact_ids:
        try:
            cid = int(cid)
        except (TypeError, ValueError):
            continue
        if cid in seen or not OrgContact.query.get(cid):
            continue
        seen.add(cid)
        db.session.add(CommunicationContact(communication_id=comm.id, org_contact_id=cid))


@app.route("/api/communications", methods=["POST"])
def communications_create():
    body = _decode_payload()
    org_name  = (body.get("org_name") or "").strip()
    subject   = (body.get("subject") or "").strip()
    contact_date = (body.get("contact_date") or "").strip()
    if not org_name or not subject or not contact_date:
        return jsonify({"error": "org_name, subject and contact_date are required"}), 400
    status = body.get("status", "Initial Contact")
    if status not in VALID_STATUSES:
        return jsonify({"error": f"status must be one of {sorted(VALID_STATUSES)}"}), 400
    medium = (body.get("medium") or "").strip()
    if medium and medium not in VALID_MEDIUMS:
        return jsonify({"error": f"medium must be one of {sorted(VALID_MEDIUMS)}"}), 400
    direction = (body.get("direction") or "").strip()
    if direction and direction not in VALID_DIRECTIONS:
        return jsonify({"error": f"direction must be one of {sorted(VALID_DIRECTIONS)}"}), 400
    org_title = (body.get("org_title") or "").strip() or None
    deadline  = (body.get("deadline") or "").strip() or None

    case_id = body.get("case_id")
    if case_id:
        if status == "Initial Contact":
            return jsonify({"error": "Initial Contact is reserved for the entry that opens a case"}), 400
        case = Case.query.get_or_404(int(case_id))
        if deadline:
            case.deadline = deadline
        if status in ("Positive Response", "Negative Response"):  # a resolution closes the case
            case.status = "Closed"
            case.closed_at = datetime.now(timezone.utc).replace(tzinfo=None)
        elif case.status == "Closed":  # any other new entry implies the case is active again
            case.status = "Open"
            case.closed_at = None
    else:
        status = "Initial Contact"  # the entry that opens a case is always its initial contact
        case = Case(
            org_name=org_name, org_title=org_title, subject=subject, status="Open",
            deadline=deadline or _default_deadline(contact_date),
        )
        db.session.add(case)
        db.session.flush()

    comm = Communication(
        case_id=case.id,
        contact_date=contact_date,
        org_name=org_name,
        org_title=org_title,
        subject=subject,
        status=status,
        notes=(body.get("notes") or "").strip() or None,
        contact_person=(body.get("contact_person") or "").strip() or None,
        medium=medium or None,
        direction=direction or None,
    )
    db.session.add(comm)
    db.session.flush()  # need comm.id before linking contacts below
    _sync_communication_contacts(comm, body.get("contact_ids"))
    db.session.commit()
    return jsonify(comm.to_dict()), 201


@app.route("/api/communications/<int:comm_id>", methods=["GET", "PATCH", "POST"])
def communications_update(comm_id):
    comm = Communication.query.get_or_404(comm_id)
    body = _decode_payload()
    if "contact_date" in body:
        comm.contact_date = (body["contact_date"] or "").strip()
    if "org_name" in body:
        comm.org_name = (body["org_name"] or "").strip()
    if "org_title" in body:
        comm.org_title = (body["org_title"] or "").strip() or None
    if ("org_name" in body or "org_title" in body) and comm.status == "Initial Contact" and comm.case:
        # A case can now span more than one org across its own entries (see
        # the multi-org case redesign) -- org_name/org_title must stay this
        # entry's OWN value and never spread to sibling entries. This used
        # to also overwrite every other Communication on the case to match
        # whichever one was just saved, which is exactly backwards: the
        # frontend always sends org_name/org_title on every save (not just
        # when the org actually changed), so editing ANY field on ANY entry
        # of a multi-org case silently collapsed every other entry onto
        # that one entry's org. Only the case's own back-compat org_name/
        # org_title (its single-value display fields, distinct from the
        # full org_codes list) still track the Initial Contact entry that
        # originally opened it -- same "only when this is that entry"
        # condition the subject sync right below already uses.
        comm.case.org_name = comm.org_name
        comm.case.org_title = comm.org_title
    if "subject" in body:
        comm.subject = (body["subject"] or "").strip()
        if comm.status == "Initial Contact" and comm.case:
            # the case's own subject is set once, from this same entry, at
            # the moment it opens the case (see communications_create) -- if
            # this is that entry, keep the case's header/subject-match text
            # in sync the same way org already does above, instead of
            # leaving it silently stuck on the original (possibly wrong)
            # wording forever.
            comm.case.subject = comm.subject
    if "status" in body:
        if body["status"] not in VALID_STATUSES:
            return jsonify({"error": f"status must be one of {sorted(VALID_STATUSES)}"}), 400
        if comm.status == "Initial Contact" and body["status"] != "Initial Contact":
            return jsonify({"error": "Initial Contact is reserved for the entry that opens a case and cannot be changed"}), 400
        comm.status = body["status"]
    if "notes" in body:
        comm.notes = (body["notes"] or "").strip() or None
    if "contact_person" in body:
        comm.contact_person = (body["contact_person"] or "").strip() or None
    if "contact_ids" in body:
        _sync_communication_contacts(comm, body["contact_ids"] or [])
    if "medium" in body:
        medium = (body["medium"] or "").strip()
        if medium and medium not in VALID_MEDIUMS:
            return jsonify({"error": f"medium must be one of {sorted(VALID_MEDIUMS)}"}), 400
        comm.medium = medium or None
    if "direction" in body:
        direction = (body["direction"] or "").strip()
        if direction and direction not in VALID_DIRECTIONS:
            return jsonify({"error": f"direction must be one of {sorted(VALID_DIRECTIONS)}"}), 400
        comm.direction = direction or None
    if "deadline" in body and comm.case:
        comm.case.deadline = (body["deadline"] or "").strip() or None
    db.session.commit()
    return jsonify(comm.to_dict())


@app.route("/api/communications/<int:comm_id>/delete", methods=["DELETE", "POST"])
def communications_delete(comm_id):
    comm = Communication.query.get_or_404(comm_id)
    case_id = comm.case_id
    # An auto-captured/attached Communication can be referenced by one or more
    # InboundEmail rows (catch-all-contacts can produce several Communications
    # for the same email, and InboundEmailCommunication is the complete set --
    # communication_id is just the first/legacy one) -- clear every link first
    # and park each affected email back in the review queue, instead of
    # leaving a dangling foreign key, which the database otherwise rejects the
    # whole delete over.
    linked_inbound_ids = {row.inbound_email_id for row in InboundEmailCommunication.query.filter_by(communication_id=comm.id).all()}
    linked_inbound_ids.update(row.id for row in InboundEmail.query.filter_by(communication_id=comm.id).all())
    InboundEmailCommunication.query.filter_by(communication_id=comm.id).delete()
    for inbound in InboundEmail.query.filter(InboundEmail.id.in_(linked_inbound_ids)).all():
        inbound.communication_id = None
        inbound.status = "pending_review"
        inbound.reason = "communication_deleted"
    db.session.delete(comm)
    db.session.commit()
    # A case with no communications left serves no purpose -- it's already
    # invisible in every comms view (they're all grouped by iterating entries)
    # and leaving it around only inflates the Total/Open/Closed/stale counts.
    if case_id and not Communication.query.filter_by(case_id=case_id).first():
        case = Case.query.get(case_id)
        if case:
            db.session.delete(case)
            db.session.commit()
    return jsonify({"ok": True})


@app.route("/api/communications/<int:comm_id>/reassign-case", methods=["POST"])
def communication_reassign_case(comm_id):
    """Superadmin-only correction tool for a Communication the automatic
    matcher put on the wrong case -- moves just this one entry. The
    "Initial Contact" entry stays put; reassigning it would leave its case
    without an opening entry, which is what case_merge is for instead."""
    err = _require_superadmin()
    if err:
        return err
    comm = Communication.query.get_or_404(comm_id)
    if comm.status == "Initial Contact":
        return jsonify({"error": "Initial Contact can't be reassigned -- use case merge instead"}), 400
    body = _decode_payload()
    case_id = body.get("case_id")
    if not case_id:
        return jsonify({"error": "case_id is required"}), 400
    new_case = Case.query.get_or_404(int(case_id))
    if new_case.id == comm.case_id:
        return jsonify({"error": "already on that case"}), 400
    old_case_id = comm.case_id
    comm.case = new_case  # via the relationship, not the raw column -- see case_merge's own note on why
    db.session.commit()
    # Same empty-case cleanup communications_delete already applies above.
    if old_case_id and not Communication.query.filter_by(case_id=old_case_id).first():
        old_case = Case.query.get(old_case_id)
        if old_case:
            db.session.delete(old_case)
            db.session.commit()
    return jsonify(comm.to_dict())


# ── Cases ─────────────────────────────────────────────────────────────────────

@app.route("/api/cases", methods=["GET"])
def cases_list():
    status_filter = (freq.args.get("status") or "").strip()
    q = Case.query
    if status_filter:
        q = q.filter(Case.status == status_filter)
    cases = q.order_by(Case.opened_at.desc()).all()
    return jsonify([c.to_dict() for c in cases])


@app.route("/api/cases/<int:case_id>", methods=["GET"])
def case_detail(case_id):
    case = Case.query.get_or_404(case_id)
    return jsonify(case.to_dict(include_communications=True))


@app.route("/api/cases/<int:case_id>", methods=["PATCH", "POST"])
def case_update(case_id):
    case = Case.query.get_or_404(case_id)
    body = _decode_payload()
    if "subject" in body:
        subject = (body["subject"] or "").strip()
        if not subject:
            return jsonify({"error": "subject cannot be empty"}), 400
        case.subject = subject
    if "org_codes" in body or "org_name" in body or "org_title" in body:
        # Additive superadmin gate, per the standing rule that superadmin is
        # always a strict superset -- nothing today calls this branch as a
        # regular user (no frontend PATCH exists yet), so this doesn't take
        # away a capability anyone already has.
        err = _require_superadmin()
        if err:
            return err
        if "org_codes" in body:
            raw = body["org_codes"] if isinstance(body["org_codes"], list) else []
            seen, orgs = set(), []
            for o in raw:
                code = isinstance(o, dict) and (o.get("code") or "").strip()
                if code and code not in seen:
                    seen.add(code)
                    orgs.append({"code": code, "label": (o.get("label") or code).strip() or code})
            if not orgs:
                return jsonify({"error": "org_codes must be a non-empty list"}), 400
            case.org_codes = json.dumps(orgs)
            case.org_name, case.org_title = orgs[0]["code"], orgs[0]["label"]
        else:
            if "org_name" in body:
                case.org_name = (body["org_name"] or "").strip()
            if "org_title" in body:
                case.org_title = (body["org_title"] or "").strip() or None
    if "deadline" in body:
        case.deadline = (body["deadline"] or "").strip() or None
    db.session.commit()
    return jsonify(case.to_dict())


@app.route("/api/cases/<int:case_id>/close", methods=["POST"])
def case_close(case_id):
    case = Case.query.get_or_404(case_id)
    case.status = "Closed"
    case.closed_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.session.commit()
    return jsonify(case.to_dict())


@app.route("/api/cases/<int:case_id>/reopen", methods=["POST"])
def case_reopen(case_id):
    case = Case.query.get_or_404(case_id)
    case.status = "Open"
    case.closed_at = None
    db.session.commit()
    return jsonify(case.to_dict())


@app.route("/api/cases/<int:case_id>/delete", methods=["DELETE", "POST"])
def case_delete(case_id):
    case = Case.query.get_or_404(case_id)
    db.session.delete(case)  # cascades to its communications
    db.session.commit()
    return jsonify({"ok": True})


@app.route("/api/cases/<int:case_id>/merge", methods=["POST"])
def case_merge(case_id):
    """Superadmin-only: folds one case entirely into another, for when the
    automatic matcher opened two cases that turn out to be the same
    conversation. Every Communication moves onto the target case (the
    source's own Initial Contact demotes to Intermediate, since the target
    already has its own opening entry); the target's org_codes absorbs
    whatever orgs the source covered that it didn't already; the source
    case is then deleted."""
    err = _require_superadmin()
    if err:
        return err
    source = Case.query.get_or_404(case_id)
    body = _decode_payload()
    into_case_id = body.get("into_case_id")
    if not into_case_id:
        return jsonify({"error": "into_case_id is required"}), 400
    target = Case.query.get_or_404(int(into_case_id))
    if target.id == source.id:
        return jsonify({"error": "cannot merge a case into itself"}), 400
    for comm in list(source.communications):
        if comm.status == "Initial Contact":
            comm.status = "Intermediate Contact"
        # Reassign via the relationship (comm.case = target), not the raw
        # comm.case_id column -- Case.communications carries
        # cascade="all, delete-orphan" (models.py), which tracks membership
        # off the in-memory collection, not the FK value. Setting case_id
        # directly would leave `comm` sitting in source.communications'
        # already-loaded collection, so deleting source below would cascade
        # -delete it despite its FK now pointing at target.
        comm.case = target
    db.session.flush()
    seen = {o["code"] for o in _case_org_list(target)}
    target_orgs = _case_org_list(target) + [o for o in _case_org_list(source) if o["code"] not in seen]
    target.org_codes = json.dumps(target_orgs)
    if target_orgs:
        target.org_name, target.org_title = target_orgs[0]["code"], target_orgs[0]["label"]
    db.session.delete(source)
    db.session.commit()
    return jsonify(target.to_dict(include_communications=True))


# ── Email sync (auto-captured communications) ────────────────────────────────

# Webmail clients tag a signature's own wrapper element distinctly from the
# message body -- Gmail's "gmail_signature" class, Apple Mail's
# "AppleMailSignature" id, Outlook web's "Signature"/"OutlookSignature" --
# and forwarding/quoting normally preserves that markup verbatim, so this
# catches a quoted older message's own signature too, not just the newest
# one. A much more reliable signal than trying to guess from plain text
# alone once this structure is gone (see _SIG_DELIM_RE below for that case).
_SIGNATURE_CONTAINER_RE = re.compile(
    r'<(div|span|table)\b[^>]*(?:class|id)\s*=\s*["\'][^"\']*'
    r'(?:gmail_signature|applemailsignature|outlooksignature|ms-outlook-mobile-signature)'
    r'[^"\']*["\'][^>]*>',
    re.IGNORECASE,
)


def _strip_html_signature_blocks(html: str) -> str:
    """Marks every known-signature container with a plain '--' delimiter
    line right before it -- the same convention _strip_signature_delimiter
    below already recognizes for a native plain-text signature -- instead
    of deleting it outright. Keeping the signature's own text right where
    it was (rather than moving or dropping it) matters for two reasons:
    _extract_thread_messages later slices the whole body into one span per
    quoted message by header position, so a signature has to stay inside
    its own message's span to end up attributed to the right one; and the
    phone/position/org guesses in the Mail Parser admin panel need the
    actual text to mine, not just a signal that "there was a signature
    here." The '--' marker is enough on its own for the *other* consumer,
    the empty/signature-only thread-message display filter, to still treat
    it as "signature, not real content" without needing the text gone.
    Tracks nested same-name tags so a signature with its own internal divs
    doesn't get truncated at the first closing tag."""
    out = []
    pos = 0
    for m in _SIGNATURE_CONTAINER_RE.finditer(html):
        if m.start() < pos:
            continue  # inside a block already marked by an earlier match
        out.append(html[pos:m.start()])
        out.append("\n--\n")
        tag = m.group(1)
        open_re = re.compile(rf"<{tag}\b", re.IGNORECASE)
        close_re = re.compile(rf"</{tag}\s*>", re.IGNORECASE)
        depth, i = 1, m.end()
        while depth > 0:
            next_close = close_re.search(html, i)
            if not next_close:
                i = len(html)
                break
            next_open = open_re.search(html, i, next_close.start())
            if next_open:
                depth += 1
                i = next_open.end()
            else:
                depth -= 1
                i = next_close.end()
        out.append(html[m.start():i])  # keep the signature's own content, right where it was
        pos = i
    out.append(html[pos:])
    return "".join(out)


# The classic plain-text signature delimiter (a line that's just "--"),
# understood by most mail clients even if they don't all insert it
# automatically -- the only signature signal a genuinely plain-text body
# ever has, and also what _strip_html_signature_blocks above inserts itself
# once it finds a known HTML signature container, so both paths end up
# recognized the same way downstream.
_SIG_DELIM_RE = re.compile(r"^--\s*$", re.MULTILINE)


def _strip_signature_delimiter(text: str) -> str:
    m = _SIG_DELIM_RE.search(text or "")
    return text[:m.start()] if m else (text or "")


def _extract_email_body(raw_mime: str) -> str:
    """Best-effort plain-text body from SendGrid's raw MIME 'email' field.
    Prefers text/plain; falls back to a crude tag-strip of text/html when
    that's all the message has."""
    if not raw_mime:
        return ""
    try:
        msg = EmailParser(policy=email_policy.default).parsestr(raw_mime)
        part = msg.get_body(preferencelist=("plain", "html"))
        if part is None:
            return ""
        content = part.get_content()
        if part.get_content_type() == "text/html":
            content = _strip_html_signature_blocks(content)
            content = html_unescape(re.sub(r"<[^>]+>", " ", content))
        return re.sub(r"[ \t]+", " ", content).strip()
    except Exception:
        return ""


_REPLY_PREFIX_RE = re.compile(
    r"^\s*(re|fw|fwd|απ|απαντηση|απάντηση|προωθηση|προώθηση)\s*:\s*", re.IGNORECASE
)


def _strip_reply_prefixes(subject: str) -> str:
    """Strip leading Re:/Fwd:/Απ:/Προώθηση: markers, repeatedly (mail clients
    chain them: 'Re: Fwd: Re: ...'), so a reply's subject can be compared
    against the original case's subject."""
    s = subject or ""
    while True:
        stripped = _REPLY_PREFIX_RE.sub("", s)
        if stripped == s:
            return s.strip()
        s = stripped


# Backlogged historical comms get manually forwarded to the parser to be
# captured, but a forward's own From/To only ever names the forwarder (a
# staff member) -- the actual correspondent is quoted inside the body
# instead, as one or more mail-client-inserted header blocks (Outlook: "From:
# / Sent: / To: / Subject:", one per message in the thread, newest first) or
# a single-line "On <date>, <name> <email> wrote:" (Gmail/Apple Mail style).
# Mail clients often keep these auto-inserted labels in whatever language the
# client itself is set to -- English or Greek -- regardless of the language
# the correspondence is actually written in, so both are matched.
_QUOTE_FROM_RE    = re.compile(r"^(?:From|Από)[ \t]*:[ \t]*(.+)$", re.MULTILINE)
_QUOTE_SENT_RE    = re.compile(r"^(?:Sent|Date|Στάλθηκε|Απεστάλη|Ημερομηνία)[ \t]*:[ \t]*(.+)$", re.MULTILINE)
_QUOTE_SUBJECT_RE = re.compile(r"^(?:Subject|Θέμα)[ \t]*:[ \t]*(.*)$", re.MULTILINE)
_QUOTE_ONWROTE_RE = re.compile(
    r"^(?:On|Στις) .{0,80}?([\w.+-]+@[\w-]+\.[\w.-]+).{0,40}?(?:wrote|έγραψε)[ \t]*:[ \t]*$",
    re.MULTILINE | re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")

_QUOTED_SENT_DATE_FORMATS = [
    "%A, %B %d, %Y %H:%M",
    "%A, %B %d, %Y %I:%M %p",
    "%a, %d %b %Y %H:%M:%S",
    "%B %d, %Y %H:%M",
    "%B %d, %Y %I:%M %p",
    "%d/%m/%Y %H:%M",
]

# strptime's %A/%B/%p are locale-dependent (C locale = English names only),
# so a Greek-language client's "Στάλθηκε: Τρίτη, 4 Αυγούστου 2026 12:07 μμ"
# can never match any %-format above -- Greek month names, and "day month"
# order (not "month day"), not just different weekday/AM-PM words. Handled
# as a separate regex fallback below instead of via strptime.
_GREEK_MONTHS = {
    "ιανουαρίου": 1, "φεβρουαρίου": 2, "μαρτίου": 3, "απριλίου": 4,
    "μαΐου": 5, "μαιου": 5, "ιουνίου": 6, "ιουλίου": 7, "αυγούστου": 8,
    "σεπτεμβρίου": 9, "οκτωβρίου": 10, "νοεμβρίου": 11, "δεκεμβρίου": 12,
}
_GREEK_QUOTED_DATE_RE = re.compile(
    r"(\d{1,2})\s+([Α-Ωα-ωΆΈΉΊΌΎΏάέήίόύώϊϋΐΰ]+)\s+(\d{4})\s+(\d{1,2}):(\d{2})\s*(π\.?μ\.?|μ\.?μ\.?)?",
    re.IGNORECASE,
)


def _parse_greek_quoted_sent_date(cleaned):
    m = _GREEK_QUOTED_DATE_RE.search(cleaned)
    if not m:
        return None
    day, month_name, year, hour, minute, meridiem = m.groups()
    month = _GREEK_MONTHS.get(month_name.lower())
    if not month:
        return None
    hour = int(hour)
    if meridiem:
        meridiem = meridiem.lower().replace(".", "")
        if meridiem == "μμ" and hour != 12:
            hour += 12
        elif meridiem == "πμ" and hour == 12:
            hour = 0
    try:
        return datetime(int(year), month, int(day), hour, int(minute))
    except ValueError:
        return None


_ATHENS_TZ = ZoneInfo("Europe/Athens")


def _athens_local_to_naive_utc(dt):
    """A quoted "Sent:"/"Στάλθηκε:" header's date/time is written in the
    SENDER's own mail client's local timezone (Athens for every real-world
    sender this app has ever seen), not UTC -- but every other naive
    datetime in this app that represents a precise moment (created_at,
    InboundEmail.received_at, Communication.email_received_at, etc.) is
    naive-UTC by convention, and the frontend always converts by appending
    'Z' before parsing. Only for callers that need a real timestamp
    (email_received_at/sent_at) -- Communication.contact_date is a plain
    calendar date with no timezone concept of its own (models.py), so
    callers that only need .date() should use _parse_quoted_sent_date's
    return value directly, UNconverted, or a late-night local time would
    silently roll back to the previous UTC calendar day."""
    return dt.replace(tzinfo=_ATHENS_TZ).astimezone(ZoneInfo("UTC")).replace(tzinfo=None)


def _parse_quoted_sent_date(raw):
    """Returns the full parsed datetime, in the sender's own local (Athens)
    wall-clock time exactly as written in the quoted header -- NOT UTC (see
    _athens_local_to_naive_utc, which callers needing a real timestamp
    should apply themselves). Every format in _QUOTED_SENT_DATE_FORMATS
    includes a time), not just the date -- callers that only need
    contact_date convert with .date().isoformat() themselves; the time
    component also becomes a per-split-message Communication's own
    email_received_at (see _extract_thread_messages), instead of every
    message in a split thread sharing the one webhook-arrival timestamp."""
    if not raw:
        return None
    cleaned = re.sub(r"\s+", " ", raw).strip()
    for fmt in _QUOTED_SENT_DATE_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
    return _parse_greek_quoted_sent_date(cleaned)


def _extract_quoted_thread_info(body: str):
    """Best-effort parse of quoted header blocks embedded in a forwarded or
    replied-to body. Returns None if nothing looks like a quoted message,
    otherwise every email address found across all quoted messages (so
    matching can find the real correspondent, not just the forwarder), the
    newest quoted message's subject/sent-date for context, and the (name,
    email) of every quoted "From:" line in order of appearance -- unlike
    addrs (a flat set), this keeps names attached, for display purposes when
    nothing resolves to a registered contact."""
    if not body:
        return None

    addrs = set()
    named_from = []
    from_matches = list(_QUOTE_FROM_RE.finditer(body))
    for m in from_matches:
        # To:/Cc: recipient lists can run long and wrap across lines, so
        # rather than parsing them line-by-line, just sweep every address in
        # the span from this "From:" up through its "Subject:" line.
        subj_match = _QUOTE_SUBJECT_RE.search(body, m.start())
        end = subj_match.end() if subj_match else min(len(body), m.start() + 600)
        addrs.update(a.lower() for a in _EMAIL_RE.findall(body[m.start():end]))

        name, email = parseaddr(m.group(1))
        if email:
            named_from.append((name.strip(), email.lower()))

    addrs.update(a.lower() for a in _QUOTE_ONWROTE_RE.findall(body))
    if not addrs:
        return None

    subject_at_top = None
    sent_date_at_top = None
    if from_matches:
        subj_match = _QUOTE_SUBJECT_RE.search(body, from_matches[0].start())
        sent_match = _QUOTE_SENT_RE.search(body, from_matches[0].start())
        subject_at_top = subj_match.group(1).strip() if subj_match else None
        # This caller only ever wants a plain date (feeds Communication.
        # contact_date / Case.opened_at, both date-only) -- the time is
        # only kept where it's actually used, see _extract_thread_messages.
        _sent_dt = _parse_quoted_sent_date(sent_match.group(1)) if sent_match else None
        sent_date_at_top = _sent_dt.date().isoformat() if _sent_dt else None

    return {"addrs": addrs, "subject": subject_at_top, "sent_date": sent_date_at_top, "named_from": named_from}


def _extract_thread_messages(body: str):
    """Like _extract_quoted_thread_info, but splits a forwarded/replied-to
    body into its individual quoted messages instead of collapsing them
    into one flat set -- newest first, each with its own sender/date/
    subject and, unlike that function, its own body text slice (the span
    between its own header block and the next one's, or end of body for
    the oldest message).

    Only Outlook-style "From:/Sent:/To:/Subject:" header blocks get split
    out -- the Gmail/Apple Mail-style single-line "On <date>, <name> wrote:"
    marker (_QUOTE_ONWROTE_RE) has no block boundary to slice a body out
    of, so it isn't handled here; _extract_quoted_thread_info's flat
    addrs/named_from stay the only way that style contributes to matching.

    Each message's own Subject:/Sent: search is bounded to its own span
    (up to the *next* message's From: line, not just "somewhere later in
    the body") -- _extract_quoted_thread_info's equivalent search has no
    such bound since it only ever looks at the first block, so this is a
    correctness improvement only possible once every block's position is
    known up front.

    Returns [] if nothing looks like a quoted message at all.
    """
    from_matches = list(_QUOTE_FROM_RE.finditer(body))
    if not from_matches:
        return []

    messages = []
    for i, m in enumerate(from_matches):
        block_end = from_matches[i + 1].start() if i + 1 < len(from_matches) else len(body)
        subj_match = _QUOTE_SUBJECT_RE.search(body, m.start(), block_end)
        sent_match = _QUOTE_SENT_RE.search(body, m.start(), block_end)
        # To:/Cc: recipient lists can run long and wrap across lines, so
        # rather than parsing them line-by-line, just sweep every address
        # up through this block's own Subject: line (or a fixed window when
        # there isn't one nearby).
        header_end = subj_match.end() if subj_match else min(block_end, m.start() + 600)
        addrs = {a.lower() for a in _EMAIL_RE.findall(body[m.start():header_end])}

        name, email = parseaddr(m.group(1))
        sent_dt = _parse_quoted_sent_date(sent_match.group(1)) if sent_match else None
        messages.append({
            "from_name": name.strip() or None,
            "from_email": (email or "").lower() or None,
            "addrs": addrs,
            "subject": subj_match.group(1).strip() if subj_match else None,
            "sent_date": sent_dt.date().isoformat() if sent_dt else None,  # Communication.contact_date is date-only,
                                                                            # kept in local (Athens) calendar terms
            "sent_at": _athens_local_to_naive_utc(sent_dt) if sent_dt else None,  # full datetime, incl. time,
                                                                                   # converted to naive UTC -- this
                                                                                   # message's own Communication.
                                                                                   # email_received_at
            "body": body[header_end:block_end].strip(),
        })
    return messages


# Re-run-every-deploy repair (not gated by column existence like the
# email_received_at migration above, near the top of this file) -- re-
# derives each split message's email_received_at AND contact_date from a
# fresh _extract_thread_messages call, so any parser improvement (e.g. the
# Greek Στάλθηκε:/μμ/πμ fallback in _parse_quoted_sent_date) automatically
# repairs already-ingested rows on next deploy, not just future emails.
# Must live down here, not in that earlier block, since it needs
# _extract_thread_messages -- not yet defined at that point in the module.
# Bounded to inbound emails with more than one linked Communication (a
# genuine split) and cheap enough to just run on every startup rather than
# tracking whether it's already run -- a no-op once every row already
# matches its re-derived value.
def _norm_for_repair_match(text):
    # Local, minimal copy of _normalize_for_dedup (defined much further
    # down the module, after this import-time block already needs to have
    # run) -- collapses whitespace/case/quote-markers so a fresh re-parse
    # compares equal to what got stored even after a mail client's own
    # light reformatting.
    text = re.sub(r"^>+\s?", "", text or "", flags=re.MULTILINE)
    return re.sub(r"\s+", " ", text).strip().lower()


def _repair_split_thread_communications():
    """Body of the re-run-every-deploy repair -- pulled into its own
    function (called once by the _is_main_process() block below) purely so
    it has something a test can invoke directly against a seeded DB rather
    than only being exercisable by importing the whole app module."""
    _split_inbound_ids = [
        row[0] for row in
        db.session.query(InboundEmailCommunication.inbound_email_id)
                  .group_by(InboundEmailCommunication.inbound_email_id)
                  .having(db.func.count(InboundEmailCommunication.communication_id) > 1)
                  .all()
    ]
    for _inbound_id in _split_inbound_ids:
        _inbound = InboundEmail.query.get(_inbound_id)
        if not _inbound or not _inbound.body_text:
            continue
        _msgs = _extract_thread_messages(_inbound.body_text)
        if not _msgs:
            continue
        _links = (InboundEmailCommunication.query
                  .filter_by(inbound_email_id=_inbound_id)
                  .order_by(InboundEmailCommunication.id).all())
        # Matched by CONTENT, not position -- an earlier version of this
        # repair zipped existing links against a FRESH, UNFILTERED
        # _extract_thread_messages call by position, trusting that equal
        # counts meant equal alignment. But the ORIGINAL creation loop
        # (_apply_inbound_match) only ever created a Communication for a
        # message with both a meaningful body AND at least one matched
        # org contact -- a strictly smaller, filtered set. Once a thread
        # grows new replies (more raw blocks, e.g. an empty "Fwd:"
        # header with nothing else), the two counts can coincidentally
        # end up equal again while no longer being the SAME messages in
        # the SAME order, silently stamping one Communication with a
        # completely unrelated message's date/time. Communication.notes
        # is exactly the source message's own body[:2000]
        # (_auto_captured_notes), so matching each existing row back to
        # whichever freshly-parsed message has the same body content is
        # immune to the thread having grown or reordered since.
        _by_body = {}
        for _msg in _msgs:
            _key = _norm_for_repair_match((_msg.get("body") or "")[:2000])
            if _key:
                _by_body.setdefault(_key, _msg)
        for _link in _links:
            _comm = _link.communication
            if not _comm:
                continue
            _msg = _by_body.get(_norm_for_repair_match(_comm.notes or ""))
            if not _msg:
                continue
            _sent_at = _msg.get("sent_at")
            if _sent_at and _comm.email_received_at != _sent_at:
                _comm.email_received_at = _sent_at
            # contact_date (Communication.contact_date, the date shown
            # in the main dashboard's Comms tab) was derived from this
            # same per-message parse at creation time -- a header this
            # parser couldn't read back then (e.g. before the Greek
            # Στάλθηκε:/μμ/πμ fallback existed) fell all the way back to
            # the INBOUND EMAIL's own webhook-arrival date instead of
            # this message's real date, same bug as email_received_at.
            _sent_date = _msg.get("sent_date")
            if _sent_date and _comm.contact_date != _sent_date:
                _comm.contact_date = _sent_date
    db.session.commit()


if _is_main_process():
    with app.app_context():
        _repair_split_thread_communications()


def _load_excluded_matchers():
    """Admin-managed addresses/domains that should never count as "the
    contact" -- staff forwarding a backlog thread appear as the forwarder and
    often as a participant quoted in the body too. Returns (addrs, domains).

    Also folds in InboundListenAddress: whatever's configured there is by
    definition our own receiving address, which shows up on every single
    email (it's always in To/Cc) and is never a real correspondent -- same
    "never counts as the contact" rule, no separate admin entry needed."""
    addrs, domains = set(), set()
    for row in ExcludedEmailAddress.query.all():
        (domains if "@" not in row.value else addrs).add(row.value)
    for row in InboundListenAddress.query.all():
        (domains if "@" not in row.value else addrs).add(row.value)
    return addrs, domains


def _is_excluded_address(addr, excluded_addrs, excluded_domains):
    """Generic "does addr match one of these addresses/domains" check --
    despite the name, also reused as-is by _recipient_is_listened below for
    InboundListenAddress, since the shape (a set of exact addresses plus a
    set of bare domains) is identical either way."""
    domain = addr.rsplit("@", 1)[-1] if "@" in addr else ""
    return addr in excluded_addrs or domain in excluded_domains


def _filter_excluded(candidate_addrs, excluded_addrs, excluded_domains):
    return {a for a in candidate_addrs if not _is_excluded_address(a, excluded_addrs, excluded_domains)}


def _load_listen_matchers():
    """Admin-managed recipient addresses/domains the inbound webhook actually
    processes. Returns (addrs, domains); both empty means listen to
    everything (the default -- see _recipient_is_listened)."""
    addrs, domains = set(), set()
    for row in InboundListenAddress.query.all():
        (domains if "@" not in row.value else addrs).add(row.value)
    return addrs, domains


def _recipient_is_listened(to_field, cc_field, listen_addrs, listen_domains):
    """True if nothing's configured (listen to everything) or at least one
    To/Cc address on this email matches a configured listen address/domain."""
    if not listen_addrs and not listen_domains:
        return True
    recipients = {addr.lower() for _, addr in getaddresses([to_field or "", cc_field or ""]) if addr}
    return any(_is_excluded_address(a, listen_addrs, listen_domains) for a in recipients)


def _org_identifiers_for_contacts(contacts):
    """Every org code/normalized-label a set of contacts is affiliated with --
    a contact can belong to more than one org."""
    org_codes, org_labels = set(), set()
    for c in contacts:
        org_codes.add(c.org_code)
        if c.org_label:
            org_labels.add(_norm_org_text(c.org_label))
        try:
            for o in json.loads(c.org_codes or "[]"):
                if o.get("code"):
                    org_codes.add(o["code"])
                if o.get("label"):
                    org_labels.add(_norm_org_text(o["label"]))
        except Exception:
            pass
    return org_codes, org_labels


def _case_org_list(case):
    """A case's own {code, label} org list -- mirrors OrgContact.to_dict()'s
    same parse-with-fallback exactly, so a pre-migration case (org_codes
    still NULL) resolves correctly from its legacy org_name/org_title
    columns with no backfill needed."""
    try:
        orgs = json.loads(case.org_codes or "[]")
    except Exception:
        orgs = []
    if not orgs and case.org_name:
        orgs = [{"code": case.org_name, "label": case.org_title or case.org_name}]
    return orgs


def _org_list_from_contacts(contacts):
    """Every {code, label} org this set of contacts is affiliated with,
    de-duped by code (first label seen wins) -- primary org_code/org_label
    first, then each contact's own secondary org_codes. Same shape as
    OrgContact.org_codes, used to seed a new Case's own org_codes so a case
    opened for a multi-org email/thread carries every org involved instead
    of just the first contact's."""
    seen, orgs = set(), []
    for c in contacts:
        pairs = [(c.org_code, c.org_label)]
        try:
            pairs += [(o.get("code"), o.get("label")) for o in json.loads(c.org_codes or "[]") if o.get("code")]
        except Exception:
            pass
        for code, label in pairs:
            if code and code not in seen:
                seen.add(code)
                orgs.append({"code": code, "label": label or code})
    return orgs


def _case_matches_org_identifiers(case, org_codes, org_labels):
    """Does any of this case's own orgs match one of the given candidate
    codes/normalized labels -- the multi-org-aware replacement for the old
    single-value Case.org_name/org_title comparison."""
    return any(
        o.get("code") in org_codes or (o.get("label") and _norm_org_text(o["label"]) in org_labels)
        for o in _case_org_list(case)
    )


def _case_last_activity(case):
    """ISO date of this case's most recent Communication, or '' if it has
    none -- ISO YYYY-MM-DD strings sort correctly as plain strings, so this
    is usable directly as a max() key."""
    dates = [c.contact_date for c in case.communications if c.contact_date]
    return max(dates) if dates else ""


def _resolve_case_for_contacts(contacts, subject: str = "", contact_date: str = None):
    """Given one or more confidently-matched contacts -- possibly spanning
    more than one org, since _match_inbound_email now resolves the case
    ONCE across every org named on an email/thread instead of once per org
    -- find the Open case this belongs to, or open a new one when none
    looks related. Always returns a case; there is no longer a human-review
    ambiguity outcome here (see the multiple-subject-match branch below).

    One signal decides it: does the case's own subject, or any Communication
    already logged under it, normalize (Re:/Fwd:-stripped) to a string that
    either contains or is contained by this email's own subject.

      - Exactly one match -> attach.
      - More than one match -> auto-resolved: prefer whichever candidate(s)
        also have prior Communication history with one of these same
        contacts (a much narrower, safer use of history than treating it as
        an alternative matching signal -- it only ever tie-breaks among
        cases that already passed the subject-match bar); if still tied,
        the most recently active one wins.
      - No match at all -> always open a new case. A contact having open
        history on some other case is completely normal and never enough
        on its own to attach to it -- only subject text (as tie-broken
        above) ever decides an attach.

    A fresh case's primary org_name/org_title (the back-compat columns)
    come from contacts[0]; its full org_codes list covers every org among
    every contact passed in, via _org_list_from_contacts."""
    org_codes, org_labels = _org_identifiers_for_contacts(contacts)

    # Eager-loading both up front means the checks below are answered from
    # what's already in memory, not an N+1 of lazy queries (one per case,
    # then one per communication) fired while checking each candidate.
    _open_case_opts = (db.selectinload(Case.communications).selectinload(Communication.contact_links),)
    open_cases = Case.query.options(*_open_case_opts).filter(Case.status == "Open").all()
    open_cases = [c for c in open_cases if _case_matches_org_identifiers(c, org_codes, org_labels)]

    norm_subject = _norm_org_text(_strip_reply_prefixes(subject))
    contact_ids = {c.id for c in contacts}

    def _subject_matches(case):
        if not norm_subject:
            return False
        case_subjects = {case.subject} | {c.subject for c in case.communications}
        for s in case_subjects:
            ns = s and _norm_org_text(_strip_reply_prefixes(s))
            if ns and (ns in norm_subject or norm_subject in ns):
                return True
        return False

    def _has_contact_history(case):
        return any(
            cc.org_contact_id in contact_ids
            for comm in case.communications
            for cc in comm.contact_links
        )

    subject_candidates = [c for c in open_cases if _subject_matches(c)]
    if len(subject_candidates) == 1:
        return {"case": subject_candidates[0], "reason": None, "created": False}
    if len(subject_candidates) > 1:
        history_hits = [c for c in subject_candidates if _has_contact_history(c)]
        pool = history_hits or subject_candidates
        winner = max(pool, key=_case_last_activity)
        return {"case": winner, "reason": None, "created": False}

    # No case's subject matches anything -- always open a new case.
    first = contacts[0]
    contact_name = f"{first.first_name or ''} {first.last_name or ''}".strip()
    # Stripped of Re:/Fwd:/Απ: prefixes for a cleaner title -- whichever
    # message happens to trigger a new case (per _match_inbound_email,
    # thread messages are resolved newest-first, so a reply can easily be
    # the one that does) shouldn't leave the case itself looking like a
    # reply to something that, from the case's own perspective, doesn't
    # exist yet.
    fallback_subject = _strip_reply_prefixes((subject or "").strip()) or contact_name or "(no subject)"
    case = Case(
        org_name=first.org_code, org_title=first.org_label,
        org_codes=json.dumps(_org_list_from_contacts(contacts)),
        subject=fallback_subject, status="Open", deadline=_default_deadline(contact_date),
    )
    db.session.add(case)
    db.session.flush()
    return {"case": case, "reason": None, "created": True}


def _detect_email_direction(outer_from_addr, quoted, used_quoted_fallback, excluded_addrs, excluded_domains):
    """Outbound if the message's actual sender is one of ours (an admin-
    managed excluded staff address/domain), Inbound otherwise -- checked
    against whichever sender is actually relevant to what got matched:

    - A live reply resolved from the outer envelope (staff CC'd/BCC'd the
      parser on an outgoing reply, or a contact's reply-all still carries
      it): the outer From is the real sender, so check that directly.
    - A backlog thread forwarded straight to the parser for processing
      (resolved via the quoted-thread fallback instead): the outer From
      only ever names whoever did the forwarding, never the actual
      correspondence -- check the *newest* quoted message's own From
      instead, the same message _resolved_contact_date already prefers for
      this entry's date.

    Returns None (left unset, not guessed) when there's no named sender to
    check at all -- e.g. the quoted fallback matched via an address swept
    in from a To:/Cc: line rather than an actual quoted "From:" line.
    """
    if used_quoted_fallback:
        named_from = quoted.get("named_from") if quoted else []
        sender = named_from[0][1] if named_from else None
    else:
        sender = outer_from_addr
    if not sender:
        return None
    return "Outbound" if _is_excluded_address(sender, excluded_addrs, excluded_domains) else "Inbound"


def _direction_for_resolved_inbound(inbound: "InboundEmail", contact):
    """Same signal as _detect_email_direction, re-derived for an InboundEmail
    being resolved by a human after the fact (pick-contact / manual attach)
    rather than at webhook-receipt time -- cc was never persisted on the
    row, so this can't just re-run _match_inbound_email verbatim.

    used_quoted_fallback's stand-in here is "was this a live exchange, not a
    pure forward-for-parsing": the resolved contact's own address showing up
    in the stored From/To settles it directly when there is a contact; with
    none at all (e.g. this was a no_contact_match the human is attaching by
    hand), fall back to whether the outer recipient itself looks like a
    genuine external party rather than just our own receiving address."""
    excluded_addrs, excluded_domains = _load_excluded_matchers()
    outer_from_addr = (inbound.from_email or "").lower()
    outer_to_addr = (inbound.to_email or "").lower()
    contact_email = (contact.email or "").lower() if contact else ""
    live_exchange = (
        (contact_email and contact_email in {outer_from_addr, outer_to_addr})
        or (not contact_email and outer_to_addr and not _is_excluded_address(outer_to_addr, excluded_addrs, excluded_domains))
    )
    quoted = None if live_exchange else _extract_quoted_thread_info(inbound.body_text or "")
    return _detect_email_direction(outer_from_addr, quoted, not live_exchange, excluded_addrs, excluded_domains)


def _quoted_participant_pairs(quoted):
    """(name, email) for every address a quoted thread mentions -- quoted
    only ever tracks names for actual "From:" lines (named_from), so
    anything only ever seen in a swept-in To:/Cc: span has no name to
    offer; email-only in that case, same as a To:/Cc: address on the outer
    envelope with no display name set."""
    name_by_email = {email: name for name, email in quoted.get("named_from", [])}
    return [(name_by_email.get(addr), addr) for addr in quoted.get("addrs", [])]


def _split_matched_contacts(pairs, excluded_addrs, excluded_domains):
    """pairs: (name_or_none, email) for every participant found on one
    email/thread. Drops excluded (staff) addresses and de-dupes by email,
    then splits into (registered OrgContacts, unmatched (name, email)
    pairs) -- the latter is everyone left over who isn't one."""
    filtered, seen = [], set()
    for name, email in pairs:
        email = (email or "").lower()
        if not email or email in seen or _is_excluded_address(email, excluded_addrs, excluded_domains):
            continue
        seen.add(email)
        filtered.append((name, email))
    addr_set = {email for _, email in filtered}
    contacts = OrgContact.query.filter(db.func.lower(OrgContact.email).in_(addr_set)).all() if addr_set else []
    matched_emails = {c.email.lower() for c in contacts if c.email}
    unmatched = [(name, email) for name, email in filtered if email not in matched_emails]
    return contacts, unmatched


def _match_inbound_email(from_field: str, to_field: str, cc_field: str, subject: str = "", body_text: str = ""):
    """Resolve every org contact named in an inbound email's From/To/Cc
    headers, grouped by org (one Communication ends up representing one
    org, same as a manually-logged one -- several people from the same org
    on one email all land on the one entry for it; people from different
    orgs each get their own), plus whoever else was on the email/thread but
    isn't a registered contact at all.

    Excluded addresses/domains (admin-managed -- see ExcludedEmailAddress)
    are dropped first, since staff forwarding a backlog thread appear as
    the forwarder and often as a participant quoted in the body too, and
    neither is a real case correspondent. Only when none of what's left in
    the outer From/To/Cc resolves to a known contact does this fall back to
    the body's quoted history.

    That fallback has two forms. When the body has real Outlook-style
    "From:/Sent:/To:/Subject:" quoted blocks (_extract_thread_messages), each
    individual message is resolved and logged separately -- own subject, own
    date, own body, own direction -- instead of collapsing an entire
    back-and-forth into one blob Communication naming whoever happened to be
    matched anywhere in it. A message with no meaningful content of its own
    (signature-only, empty) is skipped, same bar the admin panel's thread
    display already uses. Only when there's no such block structure at all
    (e.g. Gmail/Apple Mail's single-line "On <date>, <name> wrote:" style,
    which has no block boundary to slice a per-message body out of) does
    this fall back further to the older flat, whole-body matching -- a
    genuine live reply's own headers resolving directly never needs any of
    this in the first place.

    The case itself is resolved ONCE per email/thread, across every
    contact matched anywhere in it regardless of org -- an email or backlog
    thread always ends up on exactly one case, however many orgs or
    messages it touches (see _resolve_case_for_contacts). Each org (or
    org-per-message) still gets its own Communication, all pointed at that
    one shared case. Returns "reason" (for the caller's pending_review
    bookkeeping) only when literally nothing could be attached to anything.
    """
    excluded_addrs, excluded_domains = _load_excluded_matchers()
    outer_from_addr = (parseaddr(from_field)[1] or "").lower()

    outer_pairs = list(getaddresses([from_field or "", to_field or "", cc_field or ""]))
    contacts, unmatched = _split_matched_contacts(outer_pairs, excluded_addrs, excluded_domains)

    quoted = None
    used_quoted_fallback = False
    per_message_groups = None  # set below only when the Outlook-style multi-block path fires

    if not contacts:
        thread_msgs = _extract_thread_messages(body_text)
        if thread_msgs:
            per_message_groups = []
            all_contacts, seen_contact_ids = [], set()
            # Seeded from the outer envelope's own leftovers (set above by
            # the initial _split_matched_contacts call) rather than starting
            # fresh -- an outer To/Cc address that never reappears in any
            # individual quoted message's own headers would otherwise
            # silently vanish instead of still being flagged unmatched.
            seen_unmatched = {email for _, email in unmatched}
            msg_infos = []  # (msg, msg_subject, m_contacts) for messages with at least one matched contact
            for msg in thread_msgs:
                msg_body = msg.get("body") or ""
                if not _MEANINGFUL_BODY_RE.search(_strip_signature_delimiter(msg_body)):
                    continue
                msg_from = msg.get("from_email")
                pairs = [(msg.get("from_name"), msg_from)] + [(None, a) for a in (msg.get("addrs") or set()) if a != msg_from]
                m_contacts, m_unmatched = _split_matched_contacts(pairs, excluded_addrs, excluded_domains)
                for c in m_contacts:
                    if c.id not in seen_contact_ids:
                        seen_contact_ids.add(c.id)
                        all_contacts.append(c)
                for name, email in m_unmatched:
                    if email not in seen_unmatched:
                        seen_unmatched.add(email)
                        unmatched.append((name, email))
                if not m_contacts:
                    continue
                msg_infos.append((msg, msg.get("subject") or subject, m_contacts))
            contacts = all_contacts

            # One shared case for the whole thread -- an email/thread always
            # attaches to exactly one case, never splits across several,
            # however many messages or orgs it touches. Resolved once here
            # using every contact named anywhere in the thread, then reused
            # below for every individual message's own per-org groups.
            _thread_date_fallback = (_extract_quoted_thread_info(body_text) or {}).get("sent_date")
            shared = _resolve_case_for_contacts(all_contacts, subject, contact_date=_thread_date_fallback) if all_contacts else None
            # The Initial Contact entry must be whoever first reached out,
            # i.e. the chronologically OLDEST message -- NOT whichever
            # message happens to be processed first, which follows
            # thread_msgs' own newest-quoted-first nesting order (email
            # clients paste the most recent message at the TOP of the body,
            # older ones further down), the exact opposite of chronological.
            def _msg_sort_key(entry):
                msg = entry[0]
                if msg.get("sent_at"):
                    return msg["sent_at"].isoformat()
                if msg.get("sent_date"):
                    return msg["sent_date"] + "T00:00:00"
                return "9999-12-31T23:59:59"  # undated -- never wins "oldest" over a dated message
            _oldest_msg = min(msg_infos, key=_msg_sort_key)[0] if msg_infos else None
            _case_opened = False
            for msg, msg_subject, m_contacts in msg_infos:
                msg_groups_by_org = {}
                for c in m_contacts:
                    msg_groups_by_org.setdefault(c.org_code, []).append(c)
                for org_contacts in msg_groups_by_org.values():
                    # Only the very first group belonging to the oldest
                    # message opens the case as its Initial Contact entry --
                    # every other group (that message's other orgs, or any
                    # other message) is a follow-up on that same,
                    # already-open case.
                    created_now = bool(shared and shared["created"] and not _case_opened and msg is _oldest_msg)
                    _case_opened = _case_opened or created_now
                    per_message_groups.append({
                        "contacts": org_contacts, "case": shared["case"] if shared else None,
                        "reason": shared["reason"] if shared else None,
                        "created": created_now, "subject": msg_subject, "contact_date": msg.get("sent_date"),
                        "sent_at": msg.get("sent_at"),
                        "body": msg.get("body") or "", "is_thread_message": True,
                        "direction": _detect_email_direction(msg.get("from_email") or "", None, False, excluded_addrs, excluded_domains),
                    })
        else:
            quoted = _extract_quoted_thread_info(body_text)
            if quoted:
                q_contacts, q_unmatched = _split_matched_contacts(_quoted_participant_pairs(quoted), excluded_addrs, excluded_domains)
                if q_contacts:
                    contacts, unmatched = q_contacts, q_unmatched
                    used_quoted_fallback = True
                else:
                    # Neither pool resolved a registered contact -- merge both
                    # pools' leftovers (deduped) so a forward like this still
                    # surfaces everyone found, not just whichever pool happened
                    # to be checked.
                    seen = {email for _, email in unmatched}
                    unmatched = unmatched + [(n, e) for n, e in q_unmatched if e not in seen]

    direction = _detect_email_direction(outer_from_addr, quoted, used_quoted_fallback, excluded_addrs, excluded_domains)

    # A backlog thread's own quoted "Sent:"/"Date:" line, when there is one,
    # so a case opened from it gets a deadline counted from when the
    # conversation actually happened -- not from today, which is just
    # whenever this got forwarded. quoted is already populated above when
    # the flat quoted-thread fallback fired; only re-extract when it didn't
    # (contacts resolved directly from the outer headers -- the per-message
    # path above has already resolved its own shared case by this point).
    quoted_for_date = quoted if quoted is not None else _extract_quoted_thread_info(body_text)
    contact_date_fallback = (quoted_for_date and quoted_for_date.get("sent_date")) or None

    if per_message_groups is not None:
        match_groups = per_message_groups
    else:
        groups_by_org = {}
        for c in contacts:
            groups_by_org.setdefault(c.org_code, []).append(c)

        # One shared case for the whole email, however many orgs it
        # touches -- resolved once across every matched contact, then
        # reused for each org's own Communication group below (only the
        # first group opens the case as its Initial Contact entry).
        shared = _resolve_case_for_contacts(contacts, subject, contact_date=contact_date_fallback) if contacts else None
        match_groups = []
        for i, org_contacts in enumerate(groups_by_org.values()):
            match_groups.append({
                "contacts": org_contacts,
                "case": shared["case"] if shared else None,
                "reason": shared["reason"] if shared else None,
                "created": bool(shared and shared["created"] and i == 0),
            })

    resolved_groups = [g for g in match_groups if g["case"]]
    # A best-effort org guess for whoever's unmatched -- only when every
    # contact that *did* resolve (across every group -- there can be more
    # than one now even for a single org, one per message) converged on the
    # same org, otherwise there's no single answer to guess.
    distinct_orgs = {g["contacts"][0].org_code for g in match_groups if g["contacts"]}
    guess_org_code = guess_org_label = None
    if len(distinct_orgs) == 1:
        only = next(g["contacts"][0] for g in match_groups if g["contacts"])
        guess_org_code, guess_org_label = only.org_code, only.org_label

    # _resolve_case_for_contacts always returns a case now, so a group only
    # ever comes back case-less when there were no matched contacts to
    # resolve in the first place. "no_open_case" and "multiple_open_cases"
    # are both legacy reasons that can still appear on rows written before
    # this design, but new processing can never produce either anymore.
    overall_reason = "no_contact_match" if not match_groups else None

    return {
        "match_groups": resolved_groups,
        # Every registered contact this email named, regardless of whether
        # their org had an Open case to attach to -- _apply_inbound_match
        # uses this so a pending_review row (no_open_case, etc.) still shows
        # who was actually recognized instead of leaving matched_contact/
        # matched_org blank just because nothing could be auto-attached yet.
        "all_contacts": contacts,
        "unmatched": [{"name": name, "email": email, "org_code": guess_org_code, "org_label": guess_org_label} for name, email in unmatched],
        "direction": direction,
        "reason": overall_reason,
    }


def _auto_captured_notes(body_text: str) -> str:
    # No longer prefixed with "Auto-captured from inbound email." -- that
    # boilerplate is already conveyed by the row's own autoEmailBadge/
    # comms-case-pill "Auto" badge in the UI, so repeating it as the first
    # line of every single entry's notes was pure noise. _thread_already_
    # logged/_thread_message_already_logged used to split on the blank line
    # after it to compare just the real body; they now compare notes as-is.
    return body_text[:2000] if body_text else ""


def _resolved_contact_date(inbound: "InboundEmail") -> str:
    """A forwarded backlog email's own receipt date is "whenever someone got
    around to forwarding it" -- prefer the newest quoted message's own
    Sent:/Date: line when one was found, so historical comms land on the
    case with their real date instead of today's."""
    quoted = _extract_quoted_thread_info(inbound.body_text or "")
    return (
        (quoted and quoted.get("sent_date"))
        or (inbound.received_at.date().isoformat() if inbound.received_at else None)
        or datetime.now(timezone.utc).date().isoformat()
    )


def _create_email_communication(inbound: "InboundEmail", case: "Case", contacts, comm_status: str, contact_date: str = None,
                                 direction: str = None, subject: str = None, notes_body: str = None,
                                 sent_at: "datetime" = None) -> "Communication":
    """contacts: every registered OrgContact this entry should credit (all
    from the same org as `case`, per _match_inbound_email's own grouping) --
    possibly more than one when several people from that org were on the
    same email, possibly empty for a manual pending-review attach where no
    contact ever resolved at all.

    subject/notes_body default to the whole email's own subject/body when
    not given -- _match_inbound_email's per-thread-message groups pass
    that specific message's own subject/body instead, so each message in a
    split thread gets its own accurately-dated, accurately-worded entry
    rather than every message in the thread sharing one blob. sent_at is
    the same idea for email_received_at: a per-thread-message group passes
    that specific message's own parsed "Sent:" timestamp (see
    _extract_thread_messages), so a 5-message backlog thread shows 5
    different times instead of all 5 sharing the one webhook-arrival
    timestamp; falls back to inbound.received_at (the actual email this
    Communication came from, not a quoted one inside it) when there's no
    per-message timestamp to use -- the normal case for a single, unsplit
    email.

    org_name/org_title come from `contacts[0]` (every contact passed in is
    already grouped under the same org, per _match_inbound_email's own
    grouping), NOT from `case.org_name` -- a case can now span more than
    one org, so its own primary org would mislabel a Communication crediting
    a DIFFERENT one of its orgs. Falls back to the case's org only when
    contacts is empty (a manual pending-review attach where nothing ever
    resolved to a real contact at all)."""
    contact_names = ", ".join(" ".join(p for p in [c.first_name, c.last_name] if p) for c in contacts if c.first_name or c.last_name)
    org_name  = contacts[0].org_code if contacts else case.org_name
    org_title = (contacts[0].org_label if contacts else case.org_title) or org_name
    comm = Communication(
        case_id=case.id,
        contact_date=contact_date or _resolved_contact_date(inbound),
        org_name=org_name,
        org_title=org_title,
        subject=subject or inbound.subject or case.subject,
        status=comm_status,
        medium="Email",
        contact_person=contact_names or inbound.from_name or None,
        notes=_auto_captured_notes(notes_body if notes_body is not None else (inbound.body_text or "")),
        source="email",
        direction=direction,  # see _detect_email_direction -- None (left unset) when there's no named sender to check
        email_received_at=sent_at or inbound.received_at,
    )
    db.session.add(comm)
    db.session.flush()  # need comm.id before linking contacts below
    _sync_communication_contacts(comm, [c.id for c in contacts])
    return comm


_MEANINGFUL_BODY_RE = re.compile(r"[^\W\d_]{3,}")  # 3+ consecutive letters -- rejects a body that's just whitespace/separator (e.g. an Outlook "____" divider) or a stripped-out attachment placeholder


def _thread_messages_json(body_text: str):
    """JSON-safe, display-filtered form of _extract_thread_messages -- addrs
    is a set there, which the JSON encoder can't serialize as-is, and a
    forwarded chain often includes messages with nothing but a divider line,
    blank space, or just a signature for a body, none of which is worth
    showing as its own entry. The "is this worth showing" check looks past
    a trailing "--" signature delimiter (_strip_signature_delimiter) when
    deciding, but the returned body keeps the signature intact -- a message
    that *does* have real content above its signature should still show
    that signature when expanded, this only hides messages that are
    nothing else. Each message keeps its own "index" (its position in the
    FULL, unfiltered list _extract_thread_messages returns) so
    thread-messages/<index>/attach -- which re-derives that same full list
    straight from body_text -- still lines up correctly even though empty
    ones are missing here."""
    messages = _extract_thread_messages(body_text or "")
    result = []
    for idx, m in enumerate(messages):
        m["addrs"] = sorted(m["addrs"])
        m["index"] = idx
        # sent_at is a raw datetime here (other callers write it straight
        # into Communication.email_received_at, a DateTime column) --
        # jsonify would otherwise render it as an HTTP-date string instead
        # of ISO like every other timestamp field in this app, so convert
        # only at this JSON-response boundary.
        m["sent_at"] = m["sent_at"].isoformat() if m.get("sent_at") else None
        meaningful_body = _strip_signature_delimiter(m.get("body") or "")
        if _MEANINGFUL_BODY_RE.search(meaningful_body):
            result.append(m)
    return result


def _normalize_for_dedup(text: str) -> str:
    """Collapses whitespace and strips leading '>' quote markers so two
    copies of the same underlying content compare equal even after a mail
    client's own light reformatting (extra quote markers, reflowed blank
    lines) -- used only for the substring check below, never stored."""
    text = re.sub(r"^>+\s?", "", text, flags=re.MULTILINE)
    return re.sub(r"\s+", " ", text).strip().lower()


def _same_conversation(subject_a: str, subject_b: str) -> bool:
    """True only when both subjects are non-empty and match once Re:/Fwd:
    prefixes and case/accents/punctuation are stripped -- required
    alongside the body-substring check below, not instead of it. Without
    this, two completely unrelated emails that merely share the
    organization's own standard disclaimer footer (present verbatim in
    nearly every outgoing email, easily 150+ characters on its own) could
    satisfy the substring check purely on that shared boilerplate, with
    nothing to do with either email's actual subject -- a real false match
    this produced in production once an old, thin-content row's entire
    body was effectively just that disclaimer, making it match anything."""
    a, b = _norm_org_text(_strip_reply_prefixes(subject_a or "")), _norm_org_text(_strip_reply_prefixes(subject_b or ""))
    return bool(a) and a == b


def _thread_already_logged(existing_comms, subject: str, body_text: str) -> bool:
    """True if this email's content is already fully contained in one of
    existing_comms's notes (the case's own already-logged, source="email"
    Communications -- see _apply_inbound_match's per-case cache, which is
    what lets several groups sharing one case query for these only once
    instead of once per group) -- i.e. it's the same underlying thread with
    one more re-forward wrapped on top, not new correspondence. A forward
    only ever adds to a thread's body, never rewrites what's already in it,
    so the previous entry's own captured text reappearing verbatim (give or
    take quoting noise) inside the new, larger body is a reliable "nothing
    new here" signal -- but only once _same_conversation also agrees it's
    the same subject (see there for why the substring check alone isn't
    enough)."""
    if not body_text:
        return False
    norm_new = _normalize_for_dedup(body_text)
    if len(norm_new) < 200:
        return False
    for c in existing_comms:
        if not c.notes or not _same_conversation(subject, c.subject):
            continue
        snippet = c.notes  # _auto_captured_notes no longer prefixes this with any boilerplate
        norm_old = _normalize_for_dedup(snippet)
        if len(norm_old) > 150 and norm_old in norm_new:
            return True
    return False


def _thread_message_already_logged(existing_comms, subject: str, msg_body: str) -> bool:
    """Same idea as _thread_already_logged, tuned for one individual thread
    message's own body rather than a whole raw email. That function's
    200/150-character floors exist to avoid false positives when comparing
    a short *unrelated* snippet against a WHOLE email's much larger body --
    but a genuine single message is very often shorter than 200 characters
    on its own (a two-line reply, say), so reusing those floors here would
    silently let a short message keep getting re-logged every time its
    containing thread gets re-forwarded with more piled on top. Comparing
    in both directions (old-in-new or new-in-old) covers the message being
    quoted with either more or less surrounding noise stripped than last
    time. Still requires _same_conversation, same false-match reason as
    the function above."""
    norm_new = _normalize_for_dedup(msg_body or "")
    if not norm_new:
        return False
    for c in existing_comms:
        if not c.notes or not _same_conversation(subject, c.subject):
            continue
        norm_old = _normalize_for_dedup(c.notes)  # _auto_captured_notes no longer prefixes this with any boilerplate
        if norm_old and (norm_old in norm_new or norm_new in norm_old):
            return True
    return False


def _find_mergeable_inbound(subject: str, body_text: str):
    """An already-recorded InboundEmail whose entire (normalized) body is
    already contained in this new one -- i.e. the same thread with one more
    forward wrapped on top, not a genuinely new message. Merging into that
    row (see email_inbound_webhook) instead of inserting a fresh one is what
    keeps Parsed Emails from growing one row per re-forward of the same
    conversation. None means this is new content worth its own row.

    Requires _same_conversation to agree on the subject too, not just the
    body-substring check -- see that function's docstring for the false
    match (an unrelated new thread silently absorbed into an old row that
    happened to share the org's own disclaimer footer) this is fixing.

    Scoped to the most recently received rows only -- a growing thread's
    latest forward always arrives well before hundreds of other unrelated
    emails do, so anything further back is never actually a merge target,
    just needless comparison work as the table grows."""
    if not body_text:
        return None
    norm_new = _normalize_for_dedup(body_text)
    if len(norm_new) < 200:
        return None
    for old in InboundEmail.query.filter(InboundEmail.body_text.isnot(None)).order_by(InboundEmail.received_at.desc()).limit(200).all():
        if not _same_conversation(subject, old.subject):
            continue
        norm_old = _normalize_for_dedup(old.body_text)
        if len(norm_old) > 150 and norm_old in norm_new:
            return old
    return None


def _apply_inbound_match(inbound: "InboundEmail", match, *, replace_pending_unmatched: bool = False):
    """Shared by the webhook (a brand-new row) and the admin "re-run
    matching" action (an existing pending_review row being reprocessed, e.g.
    after fixing a config gap or registering a contact that was previously
    unmatched): create one Communication per resolved group, flag whoever's
    left over, and set the row's own status/reason accordingly. A group is
    normally one per org, but _match_inbound_email's per-thread-message path
    (see there) produces one per (org, message) instead -- either way, each
    group here is handled identically.

    replace_pending_unmatched=True (rematch only) clears this row's existing
    *pending* UnmatchedEmailContact rows before recomputing -- a fresh row
    never has any, so this is a no-op there -- so a repeat rematch doesn't
    pile up duplicate pending entries for the same participant; already
    dropped/created ones are left alone since those are resolved decisions.

    Each resolved group is skipped (no Communication created for it) if
    its case already has this same content -- _thread_message_already_logged
    for a per-message group, _thread_already_logged (whole-email) otherwise --
    the growing-thread-forwarded-repeatedly case this whole function exists
    to stop re-logging. A group with a genuinely new reply on an otherwise
    stale thread still gets logged normally.
    """
    # Captured before the loop below can add fresh links of its own -- a row
    # email_inbound_webhook merged new content into (see _find_mergeable_
    # inbound) can already be "attached" from an earlier forward; if this
    # round's content turns out to be fully covered too, that earlier
    # success must not be overwritten with a misleading dismissed/pending
    # status just because there was nothing further to add this time.
    had_existing_comms = InboundEmailCommunication.query.filter_by(inbound_email_id=inbound.id).first() is not None

    # Record who was actually recognized even when nothing could be
    # auto-attached (no Open case, etc.) -- see _match_inbound_email's
    # "all_contacts" -- so the admin panel can show "contact found, just no
    # open case" instead of leaving matched_contact/matched_org blank next
    # to an opaque no_open_case reason. Only overwritten when this round
    # actually found someone, so a rematch that turns up nothing new doesn't
    # blank out an earlier match.
    all_contacts = match.get("all_contacts") or []
    display_contact = all_contacts[0] if all_contacts else None
    if display_contact:
        inbound.matched_contact_id = display_contact.id
        inbound.matched_org_code = display_contact.org_code
        inbound.matched_org_label = display_contact.org_label
        inbound.matched_contact_ids = json.dumps([c.id for c in all_contacts])
    else:
        # Nobody resolved to a registered contact at all (no_contact_match)
        # -- these columns exist specifically so the attach UI isn't a
        # totally blank "who is this" for a human, but nothing has actually
        # been setting them, so that hint has been silently empty this
        # whole time. The first unmatched participant is the best
        # available answer to "who sent this" in this situation. Only
        # overwritten when this round actually found someone to show, same
        # "don't blank out an earlier answer" reasoning as matched_contact
        # above.
        first_unmatched = (match.get("unmatched") or [None])[0]
        if first_unmatched:
            inbound.detected_name = (first_unmatched.get("name") or "")[:200] or None
            inbound.detected_email = (first_unmatched.get("email") or "")[:320] or None

    match_groups = match["match_groups"]
    created_comms = []
    any_duplicate = False
    # Per-case cache of already-logged source="email" Communications --
    # the per-thread-message split can put several groups on the SAME case
    # (a multi-message backlog thread all from one org), and each used to
    # re-run this exact query from scratch per group. Appended to as new
    # Communications are created below so a later group on the same case
    # within this same call still sees them, same as a fresh query would.
    _existing_comms_cache = {}

    def _existing_comms_for(case_id):
        if case_id not in _existing_comms_cache:
            _existing_comms_cache[case_id] = Communication.query.filter_by(case_id=case_id, source="email").all()
        return _existing_comms_cache[case_id]

    for group in match_groups:
        existing = _existing_comms_for(group["case"].id)
        # A per-thread-message group (see _match_inbound_email) carries its
        # own subject/body/direction and needs the message-tuned dedup
        # check; a whole-email group (today's flat path, or a manual attach)
        # uses the email-level ones exactly as before.
        if group.get("is_thread_message"):
            is_dup = _thread_message_already_logged(existing, group["subject"], group["body"])
        else:
            is_dup = _thread_already_logged(existing, inbound.subject or "", inbound.body_text or "")
        if is_dup:
            any_duplicate = True
            continue
        comm_status = "Initial Contact" if group.get("created") else "Intermediate Contact"
        comm = _create_email_communication(
            inbound, group["case"], group["contacts"], comm_status,
            contact_date=group.get("contact_date"), direction=group.get("direction", match.get("direction")),
            subject=group.get("subject"), notes_body=group.get("body"), sent_at=group.get("sent_at"),
        )
        existing.append(comm)
        created_comms.append(comm)
        db.session.add(InboundEmailCommunication(inbound_email_id=inbound.id, communication_id=comm.id))

    if created_comms:
        inbound.status = "attached"
        inbound.communication_id = inbound.communication_id or created_comms[0].id
        inbound.reason = None
    elif had_existing_comms:
        pass  # already succeeded earlier and this round added nothing new -- leave status/reason as they were
    elif any_duplicate:
        # Every resolved group turned out to already be covered -- nothing
        # went wrong, there's just nothing new to review, same spirit as the
        # not_listening_address dismissal.
        inbound.status = "dismissed"
        inbound.reason = "duplicate_thread"
    else:
        inbound.status = "pending_review"
        inbound.reason = match["reason"]

    if replace_pending_unmatched:
        UnmatchedEmailContact.query.filter_by(inbound_email_id=inbound.id, status="pending").delete()
    already = {u.email.lower() for u in UnmatchedEmailContact.query.filter_by(inbound_email_id=inbound.id).all() if u.email}

    # Whoever showed up on this email/thread but isn't a registered contact --
    # independent of whether the loop above succeeded for everyone else, see
    # UnmatchedEmailContact.
    for u in match["unmatched"]:
        email = (u.get("email") or "")[:320] or None
        if email and email.lower() in already:
            continue
        db.session.add(UnmatchedEmailContact(
            inbound_email_id=inbound.id,
            name=(u.get("name") or "")[:200] or None,
            email=email,
            org_code=(u.get("org_code") or "")[:200] or None,
            org_label=(u.get("org_label") or "")[:300] or None,
        ))
    return created_comms


# SendGrid can't sign or authenticate Inbound Parse POSTs, so the secret path
# segment (EMAIL_INBOUND_SECRET) is the only thing gating this endpoint --
# update SendGrid's configured destination URL to match if this ever rotates.
@app.route("/api/email-sync/inbound-webhook/<secret>", methods=["POST"])
@csrf.exempt
def email_inbound_webhook(secret):
    if not config.EMAIL_INBOUND_SECRET or not secrets.compare_digest(secret, config.EMAIL_INBOUND_SECRET):
        return jsonify({"error": "not found"}), 404

    from_field = freq.form.get("from", "")
    to_field   = freq.form.get("to", "")
    cc_field   = freq.form.get("cc", "")
    # Truncated to fit their columns -- SendGrid's fields are attacker/sender
    # controlled and otherwise unbounded (a long "Re: Re: Fwd: ..." subject
    # line is entirely plausible), and Postgres raises a hard DataError on
    # any INSERT past a varchar's declared length rather than truncating
    # like SQLite does.
    subject    = (freq.form.get("subject") or "").strip()[:500]
    from_name, from_addr = parseaddr(from_field)
    from_name  = (from_name or "")[:200]
    from_addr  = (from_addr or "")[:320]
    to_field   = to_field[:320]

    # Opt-in narrowing (see InboundListenAddress) -- SendGrid's Inbound
    # Parse is configured per (sub)domain, so it hands us mail sent to *any*
    # address on that domain by default, not just the one actually in use.
    # Still recorded (dismissed, not silently dropped) so it shows up on the
    # Mail Parser dashboard rather than just vanishing -- skips the body
    # extraction and contact/case matching below since none of that matters
    # for something that's getting dismissed regardless.
    listen_addrs, listen_domains = _load_listen_matchers()
    if not _recipient_is_listened(to_field, cc_field, listen_addrs, listen_domains):
        db.session.add(InboundEmail(
            from_email=from_addr or None, from_name=from_name or None, to_email=to_field or None,
            subject=subject or None, status="dismissed", reason="not_listening_address",
        ))
        db.session.commit()
        return jsonify({"ok": True}), 200

    body_text  = _extract_email_body(freq.form.get("email", ""))

    try:
        match = _match_inbound_email(from_field, to_field, cc_field, subject, body_text)

        # A re-forward of an already-seen thread (see _find_mergeable_inbound)
        # updates that same row instead of inserting a new one, so re-
        # forwarding a growing conversation doesn't pile up one Parsed
        # Emails row per forward -- revision_count is what the admin panel
        # uses to flag that this row was just refreshed, not brand new.
        merge_target = _find_mergeable_inbound(subject, body_text)
        if merge_target:
            inbound = merge_target
            inbound.from_email = from_addr or inbound.from_email
            inbound.from_name = from_name or inbound.from_name
            inbound.to_email = to_field or inbound.to_email
            inbound.subject = subject or inbound.subject
            inbound.body_text = body_text or inbound.body_text
            inbound.received_at = datetime.now(timezone.utc).replace(tzinfo=None)
            inbound.revision_count = (inbound.revision_count or 1) + 1
        else:
            inbound = InboundEmail(
                from_email=from_addr or None,
                from_name=from_name or None,
                to_email=to_field or None,
                subject=subject or None,
                body_text=body_text or None,
            )
            db.session.add(inbound)
            db.session.flush()  # need inbound.id for the link/unmatched rows below

        # One Communication per resolved org group -- see _match_inbound_email
        # (catch-all-contacts). communication_id keeps pointing at the first
        # one for whatever still only reads that single column; the full set
        # is InboundEmailCommunication, one row per Communication produced.
        _apply_inbound_match(inbound, match)

        db.session.commit()
    except Exception as exc:
        # Matching/insert blowing up must never mean the email just vanishes --
        # that's exactly the "silently mis-file/lose a reply" outcome this
        # whole pending_review design exists to prevent. Roll back whatever
        # partial state the failed attempt left, and queue a bare-bones row
        # so a human still sees it, instead of a swallowed 500 with nothing
        # to show for it but a server log line.
        db.session.rollback()
        print(f"[email-sync] webhook FAILED to process -- from={from_addr!r} subject={subject!r} error={exc!r}", flush=True)
        try:
            inbound = InboundEmail(
                from_email=from_addr or None, from_name=from_name or None, to_email=to_field or None,
                subject=subject or None, body_text=body_text or None,
                status="pending_review", reason="processing_error",
            )
            db.session.add(inbound)
            db.session.commit()
        except Exception as exc2:
            db.session.rollback()
            print(f"[email-sync] webhook fallback insert ALSO failed -- {exc2!r}", flush=True)
        return jsonify({"ok": True}), 200

    print(f"[email-sync] webhook hit -- from={from_addr!r} subject={subject!r} "
          f"status={inbound.status!r} reason={inbound.reason!r} comm_id={inbound.communication_id}", flush=True)
    return jsonify({"ok": True}), 200


@app.route("/api/inbound-emails", methods=["GET"])
def inbound_emails_list():
    status_filter = (freq.args.get("status") or "").strip()
    q = InboundEmail.query.order_by(InboundEmail.received_at.desc())
    if status_filter:
        q = q.filter(InboundEmail.status == status_filter)
    rows = []
    for e in q.limit(200).all():
        d = e.to_dict()
        d["thread_messages"] = _thread_messages_json(e.body_text)
        rows.append(d)
    return jsonify(rows)


@app.route("/api/inbound-emails/<int:inbound_id>/rematch", methods=["POST"])
def inbound_email_rematch(inbound_id):
    """Reprocess a pending_review email against the current contact registry
    and excluded/listen config -- useful after fixing a config gap (like a
    listening address wrongly showing up as a participant) or registering a
    contact that was previously flagged unmatched, without waiting for a new
    email to arrive. Only pending_review rows qualify: an already-attached
    row has real Communications a blind rematch could duplicate, and a
    dismissed row never had its body extracted in the first place."""
    err = _require_superadmin()
    if err:
        return err
    inbound = InboundEmail.query.get_or_404(inbound_id)
    if inbound.status != "pending_review":
        return jsonify({"error": "only pending_review emails can be re-matched"}), 400

    from_field = formataddr((inbound.from_name or "", inbound.from_email or "")) if inbound.from_email else ""
    match = _match_inbound_email(from_field, inbound.to_email or "", "", inbound.subject or "", inbound.body_text or "")
    _apply_inbound_match(inbound, match, replace_pending_unmatched=True)
    db.session.commit()
    d = inbound.to_dict()
    d["thread_messages"] = _thread_messages_json(inbound.body_text)
    return jsonify(d)


@app.route("/api/inbound-emails/<int:inbound_id>", methods=["DELETE"])
def inbound_email_delete(inbound_id):
    """Permanently removes a Parsed Emails row -- cascades to its
    InboundEmailCommunication/UnmatchedEmailContact rows only, never to any
    Communication it produced (those have their own lifecycle, see
    communications_delete)."""
    err = _require_superadmin()
    if err:
        return err
    inbound = InboundEmail.query.get_or_404(inbound_id)
    db.session.delete(inbound)
    db.session.commit()
    return jsonify({"ok": True})


@app.route("/api/inbound-emails/<int:inbound_id>/communications/<int:comm_id>", methods=["DELETE"])
def inbound_email_detach_communication(inbound_id, comm_id):
    """Un-links a Communication from this email without deleting the
    Communication itself -- for when auto/manual matching credited the wrong
    email with producing an entry that's otherwise legitimate. Reverts the
    email back to pending_review if that was its only remaining link."""
    err = _require_superadmin()
    if err:
        return err
    link = InboundEmailCommunication.query.filter_by(inbound_email_id=inbound_id, communication_id=comm_id).first_or_404()
    db.session.delete(link)
    inbound = InboundEmail.query.get_or_404(inbound_id)
    if inbound.communication_id == comm_id:
        remaining = InboundEmailCommunication.query.filter(
            InboundEmailCommunication.inbound_email_id == inbound_id,
            InboundEmailCommunication.communication_id != comm_id,
        ).first()
        inbound.communication_id = remaining.communication_id if remaining else None
    remaining_count = InboundEmailCommunication.query.filter(
        InboundEmailCommunication.inbound_email_id == inbound_id,
        InboundEmailCommunication.communication_id != comm_id,
    ).count()
    if remaining_count == 0 and inbound.status == "attached":
        inbound.status = "pending_review"
        inbound.reason = "communication_detached"
    db.session.commit()
    d = inbound.to_dict()
    d["thread_messages"] = _thread_messages_json(inbound.body_text)
    return jsonify(d)


_stream_subscribers = set()       # one queue.Queue per open SSE connection on this process
_stream_subscribers_lock = threading.Lock()

_COMMS_STREAM_CHANNEL = "comms_stream_events"  # Redis Pub/Sub channel used by the fanout below


def _stream_broadcast_local(events):
    """Fan events out to this process's own open SSE connections."""
    if not events:
        return
    with _stream_subscribers_lock:
        subscribers = list(_stream_subscribers)
    for q in subscribers:
        for evt in events:
            q.put(evt)


def _stream_poller_loop():
    """Polls the DB for new inbound emails / communications and delivers the
    resulting SSE events to /api/communications/stream connections.

    Runs in one of two roles depending on whether config.REDIS_URL is set
    (see the startup gates below):

    - Redis configured: starts ONLY in the dedicated background_worker.py
      process, as the sole DB poller for the whole fleet -- it publishes
      each event to _COMMS_STREAM_CHANNEL instead of delivering locally,
      since that process never serves HTTP and has no local SSE connections
      anyway. Every gunicorn worker instead runs
      _stream_subscriber_relay_loop, which relays published events into its
      own local subscriber queues. This cuts DB polling from once per
      gunicorn worker (4x in production) down to once for the whole fleet.
    - Redis unconfigured (local dev, or Redis down): runs in every worker
      process independently and delivers straight to that process's own
      local subscribers -- the original, pre-Pub/Sub design, kept as a
      correctness-preserving fallback since there's no shared channel to
      coordinate through.

    Polls the DB once per tick no matter how many connections (local, in the
    no-Redis role) exist, then fans the same delta out. This replaced an
    older design where every open tab ran an identical poll loop of its own,
    so DB load scaled with open-connection count instead of worker count --
    at ~100 open tabs that was ~66 extra queries/sec just from polling, on
    top of however many threads each connection separately tied up for up
    to 55s.

    Each baseline is the highest id that exists at all (any status/source),
    not just the subset that gets announced -- ids only ever go up and rows
    are never deleted, so this is guaranteed to never decrease. Baselining on
    "highest *announced-worthy* id" instead would be wrong: resolving the
    current highest-id pending email (or the highest id happening to be an
    auto-captured Communication) would lower that number, making already-seen
    older rows look new again and re-firing stale toasts.

    An auto-captured Communication that was already announced once as a
    pending inbound email (and only got created later once a human resolved
    it) can end up producing a second, separate toast for the same
    underlying email -- accepted as harmless; the alternative would need
    tracking whether a resolved InboundEmail ever passed through
    pending_review, which its final state doesn't preserve.

    A re-forward that merges into an existing row (see _find_mergeable_
    inbound) never gets a new id, so the id > inbound_baseline check alone
    would never announce it -- merge_baseline (a timestamp, not an id) is
    the second, independent watermark that catches those: any row with
    revision_count > 1 (i.e. merged into at least once) whose received_at
    advanced past the last tick. Scoped to still-pending_review rows only,
    same as the id-based path, so a merge that resolved to "nothing new"
    on an already-attached row stays silent rather than re-announcing.
    """
    client = _redis_client()
    with app.app_context():
        inbound_baseline = db.session.query(db.func.max(InboundEmail.id)).scalar() or 0
        comm_baseline    = db.session.query(db.func.max(Communication.id)).scalar() or 0
        merge_baseline   = datetime.now(timezone.utc).replace(tzinfo=None)

    last_logged_count = 0
    while True:
        time.sleep(3)

        # Logged only on change, not every tick, so a slow climb toward a
        # worker's thread ceiling shows up in the logs before it becomes an
        # outage instead of only being inferrable after the fact. Meaningless
        # in the Redis-publish role (this process never has local
        # subscribers), so skipped there.
        if client is None:
            with _stream_subscribers_lock:
                current_count = len(_stream_subscribers)
            if current_count != last_logged_count:
                print(f"[comms-stream] open connections on this worker: {current_count}")
                last_logged_count = current_count

        try:
            events = []
            with app.app_context():
                new_inbound = InboundEmail.query.filter(InboundEmail.id > inbound_baseline).order_by(InboundEmail.id).all()
                if new_inbound:
                    inbound_baseline = max(r.id for r in new_inbound)

                merged = InboundEmail.query.filter(
                    InboundEmail.revision_count > 1,
                    InboundEmail.received_at > merge_baseline,
                ).order_by(InboundEmail.received_at).all()
                if merged:
                    merge_baseline = max(r.received_at for r in merged)

                pending_announce = [r for r in new_inbound if r.status == "pending_review"] \
                    + [r for r in merged if r.status == "pending_review"]
                if pending_announce:
                    payload = json.dumps([
                        {"id": r.id, "from_name": r.from_name or "", "from_email": r.from_email or "", "subject": r.subject or ""}
                        for r in pending_announce
                    ])
                    events.append(f"event: new_inbound_email\ndata: {payload}\n\n")

                new_comms = Communication.query.filter(Communication.id > comm_baseline).order_by(Communication.id).all()
                if new_comms:
                    comm_baseline = max(r.id for r in new_comms)
                    payload = json.dumps([
                        {"id": r.id, "org_title": r.org_title or r.org_name, "subject": r.subject,
                         "contact_person": r.contact_person or ""}
                        for r in new_comms
                    ])
                    events.append(f"event: new_communication\ndata: {payload}\n\n")
        except Exception as exc:
            print(f"[comms-stream] poller error: {exc}")
            continue

        if not events:
            continue
        if client is not None:
            try:
                for evt in events:
                    client.publish(_COMMS_STREAM_CHANNEL, evt)
            except Exception as exc:
                print(f"[comms-stream] publish error: {exc}")
        else:
            _stream_broadcast_local(events)


def _stream_subscriber_relay_loop():
    """Companion to _stream_poller_loop's Redis-publish role: subscribes to
    _COMMS_STREAM_CHANNEL and relays each published event into this gunicorn
    worker's own local _stream_subscribers queues, exactly like
    _stream_poller_loop's local-delivery branch would have done itself.
    Started only when Redis is configured (see the gates below) -- otherwise
    each worker runs _stream_poller_loop directly instead, polling the DB
    itself as before.

    Reconnects with a short backoff on any Redis error (dropped connection,
    restart, etc.) rather than letting the thread die silently -- a
    permanently-dead relay thread would look identical to "no new comms
    right now", which is much harder to notice than a log line every few
    seconds.
    """
    client = _redis_client()
    last_logged_count = 0
    while True:
        try:
            pubsub = client.pubsub()
            pubsub.subscribe(_COMMS_STREAM_CHANNEL)
            print("[comms-stream] subscribed to Redis channel")
            for message in pubsub.listen():
                if message.get("type") != "message":
                    continue
                with _stream_subscribers_lock:
                    current_count = len(_stream_subscribers)
                if current_count != last_logged_count:
                    print(f"[comms-stream] open connections on this worker: {current_count}")
                    last_logged_count = current_count
                _stream_broadcast_local([message["data"]])
        except Exception as exc:
            print(f"[comms-stream] relay error, reconnecting in 3s: {exc}")
            time.sleep(3)


# Gate A: the singleton DB-poller-and-publisher role. Same process selection
# as the background loop's gate above (background_worker.py in production,
# the single dev process under app.debug) -- only meaningful when Redis is
# configured, since that's what lets one process's polling reach every
# gunicorn worker's connections. No extra file-lock guard the way
# _try_acquire_singleton_lock protects _background_loop: a brief
# double-publish during a deploy overlap just means a duplicate toast
# client-side (already an accepted, harmless outcome -- see the "second
# toast for the same email" note in _stream_poller_loop's docstring), not a
# correctness problem worth extra machinery for.
if (_is_main_process() and (app.debug or config.BACKGROUND_WORKER)
        and (not app.debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true")
        and _redis_client() is not None):
    threading.Thread(target=_stream_poller_loop, daemon=True).start()

# Gate B/C: the per-worker role that actually delivers to this process's own
# SSE connections. Skipped entirely in background_worker.py -- that process
# never serves HTTP, so it never has local subscribers to deliver to
# regardless of which sub-role would otherwise apply. Also skipped in a
# spawned ProcessPoolExecutor worker (_is_main_process()) for the same
# reason as the background loop above.
if (_is_main_process() and (app.debug or not config.BACKGROUND_WORKER)
        and (not app.debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true")):
    if _redis_client() is not None:
        # Redis configured: relay from the single publisher in Gate A
        # instead of every worker polling the DB itself.
        threading.Thread(target=_stream_subscriber_relay_loop, daemon=True).start()
    else:
        # No Redis (local dev, or Redis down): fall back to the original
        # per-worker behavior -- this worker polls the DB and delivers
        # locally, same as every other worker independently doing the same.
        threading.Thread(target=_stream_poller_loop, daemon=True).start()


@app.route("/api/communications/stream")
def communications_stream():
    """Server-Sent Events stream that pushes a notification the moment a new
    inbound email needing review arrives, or a new Communication is logged --
    by hand or auto-captured -- instead of the client polling for either. One
    connection covers both so an open dashboard tab never needs more than
    this single stream. The actual DB polling lives in _stream_poller_loop;
    this route just registers a queue and relays whatever lands in it.

    Bounded to ~55s per connection so it can never pin a worker indefinitely --
    the browser's EventSource auto-reconnects the instant the stream ends
    (that's a normal, un-erroring close, not a failure), making this a
    self-renewing "hanging poll" rather than a truly permanent connection.
    """
    def _events():
        q = queue.Queue()
        with _stream_subscribers_lock:
            _stream_subscribers.add(q)
        try:
            deadline = time.time() + 55
            while True:
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                try:
                    evt = q.get(timeout=min(remaining, 3))
                except queue.Empty:
                    yield ": heartbeat\n\n"
                    continue
                yield evt
        finally:
            with _stream_subscribers_lock:
                _stream_subscribers.discard(q)

    return Response(_events(), mimetype="text/event-stream", headers={
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",  # disable reverse-proxy buffering so events aren't delayed
    })


@app.route("/api/inbound-emails/<int:inbound_id>/pick-contact", methods=["POST"])
def inbound_email_pick_contact(inbound_id):
    """Resolve a multiple_contacts_match email once a human says which of the
    candidates is the real correspondent -- mirrors what _match_inbound_email
    does automatically for an unambiguous single-contact match: attach to
    whichever Open case actually looks related (subject or prior
    correspondence), opening a new one if none does, otherwise fall through
    to the normal pending state (multiple_open_cases) for the existing
    case-picker UI to handle."""
    inbound = InboundEmail.query.get_or_404(inbound_id)
    if inbound.status == "attached":
        return jsonify({"error": "already attached"}), 400
    body = _decode_payload()
    try:
        contact_id = int(body.get("contact_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "contact_id is required"}), 400
    candidate_ids = set(json.loads(inbound.candidate_contact_ids or "[]"))
    if contact_id not in candidate_ids:
        return jsonify({"error": "contact_id is not one of this email's candidates"}), 400
    contact = OrgContact.query.get_or_404(contact_id)

    inbound.matched_contact_id = contact.id
    inbound.matched_org_code   = contact.org_code
    inbound.matched_org_label  = contact.org_label
    inbound.matched_contact_ids = json.dumps([contact.id])
    inbound.candidate_contact_ids = None

    result = _resolve_case_for_contacts([contact], inbound.subject or "", contact_date=_resolved_contact_date(inbound))
    if result["case"]:
        comm_status = "Initial Contact" if result["created"] else "Intermediate Contact"
        comm = _create_email_communication(inbound, result["case"], [contact], comm_status,
                                            direction=_direction_for_resolved_inbound(inbound, contact))
        db.session.add(InboundEmailCommunication(inbound_email_id=inbound.id, communication_id=comm.id))
        inbound.status = "attached"
        inbound.communication_id = comm.id
        inbound.reason = None
    else:
        inbound.reason = result["reason"]

    db.session.commit()
    return jsonify(inbound.to_dict())


@app.route("/api/inbound-emails/<int:inbound_id>/attach", methods=["POST"])
def inbound_email_attach(inbound_id):
    inbound = InboundEmail.query.get_or_404(inbound_id)
    if inbound.status == "attached":
        return jsonify({"error": "already attached"}), 400
    body = _decode_payload()
    case_id = body.get("case_id")
    contact = inbound.matched_contact
    contact_date = _resolved_contact_date(inbound)

    if case_id:
        case = Case.query.get_or_404(int(case_id))
        comm_status = "Intermediate Contact"
        if case.status == "Closed":  # same reopen-on-new-entry rule communications_create() applies --
            case.status = "Open"     # the case dropdown only offers Open cases at modal-open time, but
            case.closed_at = None    # another admin may have closed it in the meantime (concurrent editing)
    else:
        # No existing case picked -> open a new one, using the email itself as
        # its Initial Contact entry (mirrors communications_create's own
        # case_id-less path). org/subject default from what the email already
        # resolved, but can be overridden -- needed when reason is
        # no_contact_match, since there's no matched org to default from.
        org_name  = (body.get("org_name") or inbound.matched_org_code or "").strip()
        org_title = (body.get("org_title") or inbound.matched_org_label or "").strip() or None
        subject   = (body.get("subject") or inbound.subject or "").strip()
        if not org_name or not subject:
            return jsonify({"error": "org_name and subject are required to open a new case"}), 400
        case = Case(
            org_name=org_name, org_title=org_title, subject=subject, status="Open",
            deadline=_default_deadline(contact_date),
        )
        db.session.add(case)
        db.session.flush()
        comm_status = "Initial Contact"

    comm = _create_email_communication(inbound, case, [contact] if contact else [], comm_status, contact_date,
                                        direction=_direction_for_resolved_inbound(inbound, contact))
    db.session.add(InboundEmailCommunication(inbound_email_id=inbound.id, communication_id=comm.id))
    inbound.status = "attached"
    inbound.communication_id = comm.id
    db.session.commit()
    return jsonify(inbound.to_dict())


@app.route("/api/inbound-emails/<int:inbound_id>/dismiss", methods=["POST"])
def inbound_email_dismiss(inbound_id):
    inbound = InboundEmail.query.get_or_404(inbound_id)
    if inbound.status == "attached":
        return jsonify({"error": "already attached"}), 400
    inbound.status = "dismissed"
    db.session.commit()
    return jsonify(inbound.to_dict())


@app.route("/api/inbound-emails/<int:inbound_id>/restore", methods=["POST"])
def inbound_email_restore(inbound_id):
    """Undoes a manual dismiss -- puts the row back in pending_review, exactly
    where it sat before someone dismissed it, so it re-enters the review
    queue (and can be attached, rematched, or dismissed again) instead of
    being stuck as dismissed forever. Same permission level as dismiss
    itself (no superadmin gate) since it's just that action's inverse."""
    inbound = InboundEmail.query.get_or_404(inbound_id)
    if inbound.status != "dismissed":
        return jsonify({"error": "not dismissed"}), 400
    inbound.status = "pending_review"
    db.session.commit()
    return jsonify(inbound.to_dict())


@app.route("/api/unmatched-contacts", methods=["GET"])
def unmatched_contacts_list():
    """Flat, cross-email queue of every unmatched participant -- the
    Contacts-to-Review page's own list. Nothing before this route exposed
    UnmatchedEmailContact independent of its parent email; explicitly
    superadmin-gated here rather than relying on tab rules the way GET
    /api/inbound-emails does, since this page is meant to be superadmin-only
    from the start."""
    err = _require_superadmin()
    if err:
        return err
    status_filter = (freq.args.get("status") or "pending").strip()
    q = UnmatchedEmailContact.query.options(db.joinedload(UnmatchedEmailContact.inbound_email))
    if status_filter:
        q = q.filter(UnmatchedEmailContact.status == status_filter)
    rows = []
    for u in q.order_by(UnmatchedEmailContact.created_at.desc()).all():
        d = u.to_dict()
        e = u.inbound_email
        d["inbound_email"] = {
            "id": e.id, "subject": e.subject or "", "from_email": e.from_email or "",
            "from_name": e.from_name or "", "received_at": e.received_at.isoformat() if e.received_at else None,
        } if e else None
        d["thread_messages"] = _thread_messages_json(e.body_text) if e else []
        rows.append(d)
    return jsonify(rows)


@app.route("/api/unmatched-contacts/<int:unmatched_id>/drop", methods=["POST"])
def unmatched_contact_drop(unmatched_id):
    err = _require_superadmin()
    if err:
        return err
    row = UnmatchedEmailContact.query.get_or_404(unmatched_id)
    if row.status != "pending":
        return jsonify({"error": "already resolved"}), 400
    row.status = "dropped"
    db.session.commit()
    return jsonify(row.to_dict())


def _retroactively_credit_unmatched(row: "UnmatchedEmailContact", contact: "OrgContact", org_code: str):
    """Credits `contact` on every Communication this same email already
    produced for `org_code` -- so registering someone late still reflects
    them on whatever was already logged, instead of waiting for their next
    email to show up."""
    for link in row.inbound_email.email_communications:
        comm = link.communication
        if comm and comm.org_name == org_code:
            existing_ids = [cc.org_contact_id for cc in comm.contact_links]
            _sync_communication_contacts(comm, existing_ids + [contact.id])


def _finish_unmatched_resolution(row: "UnmatchedEmailContact", contact: "OrgContact", org_code: str):
    """Case matching/creation/logging is fully automatic once a contact is
    identified -- _retroactively_credit_unmatched above only updates a
    Communication this email already produced for `org_code`, which is a
    no-op for a no_contact_match email (nothing matched at all, so nothing
    was created). If that's the case here, resolve/open a case and log a
    fresh Communication for this one org now. If _retroactively_credit_
    unmatched already found and updated an existing entry for this org,
    skip creating a new one -- the contact's already credited, and a second
    Communication would double-log the same participant on the same org.

    Only ever handles the ONE org this specific resolution concerns (the
    row's own flagged org, or whichever org an admin explicitly picked when
    approving it) -- a newly-registered contact CAN separately span more
    than one org on their own profile, but that doesn't mean this one
    inbound email is about all of them; nothing here fabricates a
    Communication for an org this email never actually named.

    Deliberately does NOT just re-run the ordinary email-based matcher
    (_match_inbound_email) -- that matches purely by scanning the email's
    own From/To/Cc/body for addresses that happen to already be registered,
    which fails exactly when it matters most here: merging into an existing
    contact registered under a DIFFERENT email than whichever address this
    participant actually sent from (the whole point of "merge into an
    existing contact" as opposed to "register a new one"). Since the
    contact is already known directly, resolve/create a case for them
    directly instead -- mirrors inbound_email_attach's own manual-attach
    path, just triggered automatically instead of by a human click.

    Not gated on the email's current status -- an email naming unmatched
    participants from more than one org can have each one resolved
    separately (at different times, via different actions), and each
    resolution should independently produce its own Communication for its
    own org/case regardless of whether some other participant's resolution
    already flipped the email to "attached"."""
    inbound = row.inbound_email
    if not inbound:
        return
    already_covered = any(
        link.communication and link.communication.org_name == org_code
        for link in inbound.email_communications
    )
    if not already_covered:
        result = _resolve_case_for_contacts([contact], inbound.subject or "", contact_date=_resolved_contact_date(inbound))
        comm_status = "Initial Contact" if result["created"] else "Intermediate Contact"
        comm = _create_email_communication(inbound, result["case"], [contact], comm_status,
                                            direction=_direction_for_resolved_inbound(inbound, contact))
        db.session.add(InboundEmailCommunication(inbound_email_id=inbound.id, communication_id=comm.id))
        inbound.communication_id = inbound.communication_id or comm.id
    inbound.status = "attached"
    inbound.reason = None


@app.route("/api/unmatched-contacts/<int:unmatched_id>/create", methods=["POST"])
def unmatched_contact_create(unmatched_id):
    """Registers a flagged unmatched participant as a real OrgContact --
    same fields as the regular contacts_create(), just seeded from what was
    detected on the email and routed through UnmatchedEmailContact's own
    pending/dropped/created bookkeeping instead. Also retroactively credits
    the new contact on any Communication this same email already produced
    for the same org, so it doesn't take a second email from them before
    they're actually reflected on the case."""
    err = _require_superadmin()
    if err:
        return err
    row = UnmatchedEmailContact.query.get_or_404(unmatched_id)
    if row.status != "pending":
        return jsonify({"error": "already resolved"}), 400
    body = _decode_payload()
    org_codes_raw = body.get("org_codes")
    orgs = [o for o in org_codes_raw if isinstance(o, dict) and o.get("code")] \
           if isinstance(org_codes_raw, list) else []
    org_code = (orgs[0]["code"] if orgs else (body.get("org_code") or row.org_code or "")).strip()
    if not org_code:
        return jsonify({"error": "org_code is required"}), 400
    org_label = ((orgs[0].get("label") if orgs else None) or body.get("org_label") or row.org_label or "").strip() or None

    contact = OrgContact(
        org_code=org_code,
        org_label=org_label,
        org_codes=json.dumps(orgs) if orgs else None,
        first_name=(body.get("first_name") or "").strip() or None,
        last_name=(body.get("last_name") or "").strip() or None,
        position=(body.get("position") or "").strip() or None,
        contact_type=(body.get("contact_type") or "").strip() or None,
        email=(body.get("email") or row.email or "").strip() or None,
        tel=(body.get("tel") or "").strip() or None,
        mobile=(body.get("mobile") or "").strip() or None,
    )
    db.session.add(contact)
    db.session.flush()
    row.status = "created"
    row.resolved_contact_id = contact.id
    for org in (orgs or [{"code": org_code}]):
        _retroactively_credit_unmatched(row, contact, org["code"])
    _finish_unmatched_resolution(row, contact, org_code)
    db.session.commit()
    return jsonify(row.to_dict()), 201


@app.route("/api/unmatched-contacts/<int:unmatched_id>/resolve", methods=["POST"])
def unmatched_contact_resolve(unmatched_id):
    """Like /create, but for when the real OrgContact was already created
    elsewhere (e.g. saved via the regular /api/contacts/save, or picked from
    the Contacts-to-Review queue's own merge-into-existing-contact search)
    -- points this flagged participant at that existing contact and runs
    the same retroactive Communication-crediting, instead of building a
    second, duplicate OrgContact record."""
    err = _require_superadmin()
    if err:
        return err
    row = UnmatchedEmailContact.query.get_or_404(unmatched_id)
    if row.status != "pending":
        return jsonify({"error": "already resolved"}), 400
    body = _decode_payload()
    contact_id = body.get("contact_id")
    if not contact_id:
        return jsonify({"error": "contact_id is required"}), 400
    contact = OrgContact.query.get_or_404(int(contact_id))
    # "merged" rather than "created" -- this row's participant turned out to
    # already be an existing contact, distinct from /create's brand-new one.
    row.status = "merged"
    row.resolved_contact_id = contact.id
    _retroactively_credit_unmatched(row, contact, contact.org_code)
    _finish_unmatched_resolution(row, contact, contact.org_code)
    db.session.commit()
    return jsonify(row.to_dict())


@app.route("/api/contacts/check-email")
def contacts_check_email():
    """Lightweight duplicate check for a brand-new contact form -- looks up
    a single OrgContact by email directly instead of requiring a big
    preloaded client-side cache, so any page can call it (see the Mail
    Parser admin panel's Register Contact modal)."""
    email = (freq.args.get("email") or "").strip().lower()
    if not email:
        return jsonify({"found": None})
    contact = OrgContact.query.filter(db.func.lower(OrgContact.email) == email).first()
    if not contact:
        return jsonify({"found": None})
    return jsonify({"found": {
        "id": contact.id,
        "label": " ".join(p for p in [contact.first_name, contact.last_name] if p) or contact.email,
        "org": contact.org_label or contact.org_code,
    }})


@app.route("/api/contacts/guess-org-by-domain")
def contacts_guess_org_by_domain():
    """Best-effort org guess for a brand-new contact form: if anyone else
    with the same email domain is already a registered contact, reuse their
    org -- far more reliable than scanning free text for a matching word,
    and doesn't depend on a signature surviving at all (see Mail Parser's
    Register Contact modal)."""
    email = (freq.args.get("email") or "").strip().lower()
    domain = email.rsplit("@", 1)[-1] if "@" in email else ""
    if not domain:
        return jsonify({"found": None})
    contact = OrgContact.query.filter(db.func.lower(OrgContact.email).like(f"%@{domain}")).first()
    if not contact:
        return jsonify({"found": None})
    return jsonify({"found": {"code": contact.org_code, "label": contact.org_label or contact.org_code}})


@app.route("/api/communications/export", methods=["GET"])
def communications_export():
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment

    status_filter      = (freq.args.get("status") or "").strip()
    case_status_filter = (freq.args.get("case_status") or "").strip()
    stale_filter        = (freq.args.get("stale") or "").strip()  # "1" = stale only, "0" = not-stale only, "" = all
    q = (freq.args.get("q") or "").strip().lower()

    rows = Communication.query.order_by(
        Communication.contact_date.desc(), Communication.created_at.desc()
    ).all()

    if status_filter:
        rows = [r for r in rows if r.status == status_filter]
    if case_status_filter:
        rows = [r for r in rows if r.case and r.case.status == case_status_filter]
    if stale_filter == "1":
        rows = [r for r in rows if r.case and r.case.is_stale]
    elif stale_filter == "0":
        rows = [r for r in rows if not (r.case and r.case.is_stale)]
    if q:
        rows = [r for r in rows if any(
            q in (v or "").lower()
            for v in [r.org_title, r.org_name, r.subject, r.notes, r.status, r.medium]
        )]

    wb = Workbook()
    ws = wb.active
    ws.title = "Communications"

    headers = ["Case ID", "Date", "Organization", "Subject", "Status", "Medium", "Case Status", "Notes", "Created At"]
    header_fill = PatternFill("solid", fgColor="1E3A5F")
    header_font = Font(bold=True, color="FFFFFF")
    col_widths  = [10, 14, 36, 42, 16, 14, 14, 48, 22]

    for col_idx, (header, width) in enumerate(zip(headers, col_widths), start=1):
        cell = ws.cell(row=1, column=col_idx, value=header)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")
        ws.column_dimensions[cell.column_letter].width = width

    ws.row_dimensions[1].height = 20

    for row_idx, r in enumerate(rows, start=2):
        ws.cell(row=row_idx, column=1, value=r.case_id)
        ws.cell(row=row_idx, column=2, value=r.contact_date)
        ws.cell(row=row_idx, column=3, value=r.org_title or r.org_name)
        ws.cell(row=row_idx, column=4, value=r.subject)
        ws.cell(row=row_idx, column=5, value=r.status)
        ws.cell(row=row_idx, column=6, value=r.medium or "")
        ws.cell(row=row_idx, column=7, value=r.case.status if r.case else "")
        ws.cell(row=row_idx, column=8, value=r.notes or "")
        ws.cell(row=row_idx, column=9, value=(
            r.created_at.strftime("%Y-%m-%d %H:%M") if r.created_at else ""
        ))
        for col_idx in range(1, 10):
            ws.cell(row=row_idx, column=col_idx).alignment = Alignment(wrap_text=True, vertical="top")

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    filename = f"communications_{today}.xlsx"
    return send_file(
        buf,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        as_attachment=True,
        download_name=filename,
    )





_CONTACTS_IMPORT_MAX_BYTES = 5 * 1024 * 1024  # 5MB -- generous for a contacts spreadsheet


@app.route("/api/contacts/import", methods=["POST"])
def contacts_import():
    err = _require_admin()
    if err:
        return err

    import unicodedata
    from openpyxl import load_workbook

    file = freq.files.get("file")
    if not file:
        return jsonify({"error": "No file provided"}), 400
    if not (file.filename or "").lower().endswith(".xlsx"):
        return jsonify({"error": "Only .xlsx files are accepted"}), 400

    try:
        raw = file.read(_CONTACTS_IMPORT_MAX_BYTES + 1)
        if len(raw) > _CONTACTS_IMPORT_MAX_BYTES:
            return jsonify({"error": "File too large (max 5MB)"}), 413
        buf = io.BytesIO(raw)

        def _norm(s):
            if not s:
                return ""
            s = unicodedata.normalize("NFD", str(s).strip().strip('"'))
            s = "".join(c for c in s if not unicodedata.combining(c))
            s = re.sub(r"[^\w\s]", " ", s.lower())
            return re.sub(r"\s+", " ", s).strip()

        # Build HRMS lookup: normalised label -> code
        # Fetch HRMS data live if the cache hasn't been populated yet
        hrms_orgs = _HRMS_CACHE.get("data") or []
        if not hrms_orgs:
            try:
                r = requests.get(
                    "https://hrms.gov.gr/api/public/organizations",
                    timeout=15,
                    headers={"User-Agent": "DataGovGR-Dashboard/1.0"},
                )
                if r.status_code == 200:
                    raw = r.json()
                    orgs = raw.get("data", raw) if isinstance(raw, dict) else raw
                    hrms_orgs = [
                        {"code": o["code"], "label": o["preferredLabel"]}
                        for o in orgs
                        if o.get("preferredLabel") and o.get("code")
                    ]
                    _HRMS_CACHE["data"] = hrms_orgs
                    _HRMS_CACHE["fetched_at"] = time.time()
            except Exception:
                pass

        hrms_lookup = {}
        for o in hrms_orgs:
            key = _norm(o.get("label", ""))
            if key:
                hrms_lookup[key] = o.get("code", o.get("label", ""))

        wb = load_workbook(buf, read_only=True, data_only=True)
        # Pick the sheet whose name contains STAGING, fall back to last sheet
        sheet_name = next(
            (s for s in wb.sheetnames if "STAGING" in s.upper()),
            wb.sheetnames[-1],
        )
        ws = wb[sheet_name]

        # Pre-load existing (org_code, email) pairs for dedup
        existing = set()
        for row in db.session.query(OrgContact.org_code, OrgContact.email).all():
            existing.add((row[0], (row[1] or "").strip().lower()))

        imported = skipped = 0
        errors = []

        # Expected columns (matches export format):
        # A=Organization  B=First Name  C=Last Name  D=Position
        # E=Contact Type  F=Email  G=Tel  H=Mobile
        for row_idx, row in enumerate(ws.iter_rows(min_row=2, max_col=9, values_only=True), start=2):
            try:
                org_label   = str(row[0] or "").strip()
                first_name  = str(row[1] or "").strip()
                last_name   = str(row[2] or "").strip()
                position    = str(row[3] or "").strip()
                portal_role = str(row[4] or "").strip()
                email       = str(row[5] or "").strip()
                tel_raw     = row[6]
                tel         = str(int(tel_raw)) if isinstance(tel_raw, (int, float)) else str(tel_raw or "").strip()
                mob_raw     = row[7] if len(row) > 7 else None
                mobile      = str(int(mob_raw)) if isinstance(mob_raw, (int, float)) else str(mob_raw or "").strip()
                tel, mobile = _fix_tel_mobile(tel, mobile)

                if not org_label or (not first_name and not last_name):
                    skipped += 1
                    continue

                # Map portal_role (Greek or English) → canonical contact_type
                contact_type = _ROLE_MAP.get(_norm(portal_role)) if portal_role else None

                # Match to HRMS code
                org_code = hrms_lookup.get(_norm(org_label), org_label)

                # Deduplicate by (org_code, email)
                email_key = email.lower()
                if (org_code, email_key) in existing:
                    skipped += 1
                    continue
                existing.add((org_code, email_key))

                db.session.add(OrgContact(
                    org_code     = org_code,
                    org_label    = org_label,
                    first_name   = first_name    or None,
                    last_name    = last_name     or None,
                    position     = position      or None,
                    contact_type = contact_type  or None,
                    email        = email         or None,
                    tel          = tel           or None,
                    mobile       = mobile        or None,
                ))
                imported += 1
            except Exception as exc:
                errors.append(f"Row {row_idx}: {exc}")

        db.session.commit()
        return jsonify({"imported": imported, "skipped": skipped, "errors": errors[:20]})

    except Exception as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), 500


def _hrms_label_lookup():
    """normalised HRMS label -> code (fetches the register when the cache is empty, like the importer)."""
    hrms_orgs = _HRMS_CACHE.get("data") or []
    if not hrms_orgs:
        try:
            r = requests.get("https://hrms.gov.gr/api/public/organizations", timeout=15,
                             headers={"User-Agent": "DataGovGR-Dashboard/1.0"})
            if r.status_code == 200:
                raw = r.json()
                orgs = raw.get("data", raw) if isinstance(raw, dict) else raw
                hrms_orgs = [{"code": o["code"], "label": o["preferredLabel"]} for o in orgs
                             if o.get("preferredLabel") and o.get("code")]
                _HRMS_CACHE["data"] = hrms_orgs
                _HRMS_CACHE["fetched_at"] = time.time()
        except Exception:
            pass
    return {contacts_sync.norm(o.get("label", "")): o.get("code") for o in hrms_orgs if contacts_sync.norm(o.get("label", ""))}


@app.route("/api/contacts/sync", methods=["POST"])
def contacts_sync_route():
    """Superadmin: merge a cleaned contact workbook (tools/build_contacts_sync.py) into the Contacts directory.
    Form fields: file (.xlsx, sheet 'Contacts'), apply ('1' to write; anything else = PREVIEW, nothing is changed).
    Adds missing people, fills EMPTY fields and adds contact types/organizations of the ones already there; a differing non-empty value is
    reported as a conflict and never overwritten (see contacts_sync.py)."""
    err = _require_superadmin()
    if err:
        return err
    from openpyxl import load_workbook
    file = freq.files.get("file")
    if not file or not (file.filename or "").lower().endswith(".xlsx"):
        return jsonify({"error": "Upload the cleaned .xlsx file"}), 400
    raw = file.read(_CONTACTS_IMPORT_MAX_BYTES + 1)
    if len(raw) > _CONTACTS_IMPORT_MAX_BYTES:
        return jsonify({"error": "File too large (max 5MB)"}), 413
    try:
        wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
        incoming = contacts_sync.clean_workbook_rows(wb["Contacts"] if "Contacts" in wb.sheetnames else wb[wb.sheetnames[0]])
    except Exception as exc:
        return jsonify({"error": f"Could not read the file: {exc}"}), 400
    lookup = _hrms_label_lookup()
    existing = []
    for c in OrgContact.query.all():
        d = c.to_dict()
        d["org_codes"] = d.get("org_codes") or []
        existing.append(d)
    result = contacts_sync.plan(existing, incoming, lambda label: lookup.get(contacts_sync.norm(label), ""))
    applied = {"added": 0, "updated": 0}
    if (freq.form.get("apply") or "") == "1":
        by_id = {c["id"]: c for c in existing}
        try:
            for row in result["add"]:
                tel, mobile = _fix_tel_mobile(row.get("tel"), row.get("mobile"))
                db.session.add(OrgContact(
                    org_code=row["org_code"], org_label=row.get("org_label") or None,
                    first_name=row.get("first_name") or None, last_name=row.get("last_name") or None,
                    position=row.get("position") or None, contact_type=row.get("contact_type") or None,
                    email=row["email"], tel=tel, mobile=mobile))
                applied["added"] += 1
            for ch in result["update"]:
                obj = db.session.get(OrgContact, ch["id"])
                if obj is None:
                    continue
                vals = contacts_sync.updated_values(by_id[ch["id"]], ch)
                for k, v in vals.items():
                    if k == "org_codes":
                        obj.org_codes = json.dumps(v, ensure_ascii=False)
                    else:
                        setattr(obj, k, v)
                if "tel" in vals or "mobile" in vals:
                    obj.tel, obj.mobile = _fix_tel_mobile(obj.tel, obj.mobile)
                applied["updated"] += 1
            db.session.commit()
        except Exception as exc:
            db.session.rollback()
            app.logger.exception("contacts sync failed")
            return jsonify({"error": str(exc)}), 500
        app.logger.warning("contacts sync applied by user %s: %s", session.get("user_id"), applied)
    return jsonify({
        "applied": (freq.form.get("apply") or "") == "1", "done": applied,
        "counts": {"in_file": len(incoming), "add": len(result["add"]), "update": len(result["update"]),
                   "conflicts": len(result["conflicts"]), "ambiguous": len(result["ambiguous"]),
                   "unchanged": result["unchanged"], "skipped": len(result["skipped"])},
        "add": [{k: r.get(k, "") for k in ("email", "first_name", "last_name", "org_label", "contact_type", "position", "tel", "mobile")}
                for r in result["add"][:2000]],
        "update": result["update"][:2000], "conflicts": result["conflicts"][:2000],
        "ambiguous": result["ambiguous"][:500], "skipped": result["skipped"][:500],
    })


@app.route("/api/contacts/fix-org-codes", methods=["POST"])
def contacts_fix_org_codes():
    """Re-map org_code for all contacts using their stored org_label + HRMS lookup.
    Needed when contacts were imported before the HRMS cache was populated."""
    import unicodedata

    def _norm(s):
        if not s:
            return ""
        s = unicodedata.normalize("NFD", str(s).strip().strip('"'))
        s = "".join(c for c in s if not unicodedata.combining(c))
        s = re.sub(r"[^\w\s]", " ", s.lower())
        return re.sub(r"\s+", " ", s).strip()

    hrms_orgs = _HRMS_CACHE.get("data") or []
    if not hrms_orgs:
        try:
            r = requests.get(
                "https://hrms.gov.gr/api/public/organizations",
                timeout=15,
                headers={"User-Agent": "DataGovGR-Dashboard/1.0"},
            )
            if r.status_code == 200:
                raw = r.json()
                orgs = raw.get("data", raw) if isinstance(raw, dict) else raw
                hrms_orgs = [
                    {"code": o["code"], "label": o["preferredLabel"]}
                    for o in orgs
                    if o.get("preferredLabel") and o.get("code")
                ]
                _HRMS_CACHE["data"] = hrms_orgs
                _HRMS_CACHE["fetched_at"] = time.time()
        except Exception as exc:
            return jsonify({"error": f"Could not fetch HRMS data: {exc}"}), 503

    # Build lookup: normalized_label → clean display label (NOT numeric code)
    # so contacts end up keyed the same way the UI looks them up (by o.label)
    hrms_label_lookup = {}
    for o in hrms_orgs:
        clean_label = o.get("label", "").strip('"').strip()
        key = _norm(clean_label)
        if key:
            hrms_label_lookup[key] = clean_label

    # Build acronym reverse index: initial letters of non-stop words → HRMS label
    # e.g. "ΑΝΩΤΑΤΟ ΣΥΜΒΟΥΛΙΟ ΕΠΙΛΟΓΗΣ ΠΡΟΣΩΠΙΚΟΥ" → "ασεπ"
    _STOPS = {
        'και', 'η', 'τα', 'το', 'της', 'του', 'των', 'την', 'τον',
        'τις', 'τους', 'για', 'με', 'απο', 'εως', 'ως', 'προς', 'εκ',
        'εις', 'εν', 'στο', 'στη', 'στα', 'στον', 'στην', 'στους', 'στις',
    }

    def _make_acro(norm_lbl):
        words = norm_lbl.split()
        letters = [w[0] for w in words if w and w not in _STOPS and len(w) > 1]
        return ''.join(letters) if len(letters) >= 3 else ''

    hrms_acro_lookup = {}
    for norm_key, lbl in hrms_label_lookup.items():
        acro = _make_acro(norm_key)
        if acro:
            hrms_acro_lookup.setdefault(acro, lbl)

    fixed = 0
    contacts = OrgContact.query.all()

    # Pass 1: exact normalized label match
    for c in contacts:
        if c.org_label:
            new_code = hrms_label_lookup.get(_norm(c.org_label))
            if new_code and new_code != c.org_code:
                c.org_code = new_code
                fixed += 1

    # Pass 2: strip parenthetical acronyms then re-match; also try acronym index
    for c in contacts:
        if not c.org_label:
            continue
        if hrms_label_lookup.get(_norm(c.org_label)):
            continue  # already covered by pass 1

        norm_label = _norm(c.org_label)

        # 2a: strip (ΕΚΤ) / «...» / [...] parenthetical suffixes and retry
        stripped = re.sub(r'\s*[\(\[«][^\)\]»]*[\)\]»]\s*', ' ', c.org_label).strip()
        if stripped != c.org_label:
            new_code = hrms_label_lookup.get(_norm(stripped))
            if new_code and new_code != c.org_code:
                c.org_code = new_code
                fixed += 1
                continue

        # 2b: contact label is itself an acronym (e.g. ΑΣΕΠ, ΕΕΤΤ)
        new_code = hrms_acro_lookup.get(norm_label)
        if new_code and new_code != c.org_code:
            c.org_code = new_code
            fixed += 1

    # Pass 3: match remaining unmatched contacts against CKAN org titles/slugs,
    # then cross-reference back to HRMS so they appear in both dashboard views.
    ckan_orgs = _orgs_cache.get("data") or []
    if not ckan_orgs:
        try:
            r = requests.post(
                f"{config.PORTAL_BASE}/api/3/action/organization_list",
                json={"all_fields": True, "include_dataset_count": True},
                timeout=15,
                headers={"User-Agent": "DataGovGR-Dashboard/1.0"},
            )
            if r.status_code == 200 and r.json().get("success"):
                ckan_orgs = [
                    {"name": o.get("name"), "title": o.get("title") or o.get("name")}
                    for o in r.json()["result"]
                ]
        except Exception:
            pass  # CKAN unavailable — skip Pass 3

    if ckan_orgs:
        ckan_norm_lookup: dict = {}
        for org in ckan_orgs:
            title = (org.get("title") or "").strip()
            name = (org.get("name") or "").strip()
            if title:
                ckan_norm_lookup.setdefault(_norm(title), {"name": name, "title": title})
            if name:
                ckan_norm_lookup.setdefault(_norm(name.replace("-", " ")), {"name": name, "title": title})

        hrms_labels_set = set(hrms_label_lookup.values())

        for c in contacts:
            if not c.org_label:
                continue
            if c.org_code in hrms_labels_set:
                continue  # already resolved to an HRMS label in passes 1/2

            # Build candidate label variants to try: full, paren-stripped, dash-stripped
            candidates = [c.org_label]
            paren_stripped = re.sub(r'\s*[\(\[«][^\)\]»]*[\)\]»]\s*', ' ', c.org_label).strip()
            if paren_stripped != c.org_label:
                candidates.append(paren_stripped)
            for dash in (' - ', ' – ', ' — '):
                if dash in c.org_label:
                    candidates.append(c.org_label.split(dash)[0].strip())
                    break

            matched_code = None
            for candidate in candidates:
                norm_cand = _norm(candidate)

                # Retry HRMS label (catches variants missed by passes 1/2)
                hrms_code = hrms_label_lookup.get(norm_cand)
                if hrms_code:
                    matched_code = hrms_code
                    break

                # Retry HRMS acronym
                acro = hrms_acro_lookup.get(norm_cand)
                if acro:
                    matched_code = acro
                    break

                # Try CKAN title / slug
                ckan_match = ckan_norm_lookup.get(norm_cand)
                if ckan_match:
                    # Cross-reference: prefer HRMS label when CKAN title is also in HRMS
                    hrms_from_ckan = hrms_label_lookup.get(_norm(ckan_match.get("title", "")))
                    matched_code = hrms_from_ckan if hrms_from_ckan else ckan_match["name"]
                    break

            if matched_code and matched_code != c.org_code:
                c.org_code = matched_code
                fixed += 1

    db.session.commit()
    return jsonify({"fixed": fixed, "total": len(contacts)})


@app.route("/api/contacts/fix-contact-types", methods=["POST"])
def contacts_fix_contact_types():
    """Backfill contact_type from [role] suffixes left in the position field by old imports."""
    import unicodedata

    def _norm(s):
        if not s:
            return ""
        s = unicodedata.normalize("NFD", str(s).strip().strip('"'))
        s = "".join(c for c in s if not unicodedata.combining(c))
        s = re.sub(r"[^\w\s]", " ", s.lower())
        return re.sub(r"\s+", " ", s).strip()

    fixed = 0
    contacts = OrgContact.query.all()
    for c in contacts:
        # Extract [role] suffix from position (e.g. "Προϊστάμενος [Διαχειριστής]")
        role_in_pos = None
        clean_pos = c.position or ""
        m = re.search(r'\[([^\]]+)\]\s*$', clean_pos)
        if m:
            role_in_pos = m.group(1).strip()
            clean_pos = clean_pos[:m.start()].strip()

        canonical = _ROLE_MAP.get(_norm(role_in_pos)) if role_in_pos else None

        changed = False
        if canonical and not c.contact_type:
            c.contact_type = canonical
            changed = True
        if role_in_pos and clean_pos != (c.position or ""):
            c.position = clean_pos or None
            changed = True
        if changed:
            fixed += 1

    db.session.commit()
    return jsonify({"fixed": fixed, "total": len(contacts)})


@app.route("/api/contacts/fix-tel-mobile", methods=["POST"])
def contacts_fix_tel_mobile():
    """Move any tel that starts with 69 (Greek mobile prefix) into the mobile field."""
    contacts = OrgContact.query.filter(OrgContact.tel.isnot(None)).all()
    fixed = 0
    for c in contacts:
        new_tel, new_mobile = _fix_tel_mobile(c.tel, c.mobile)
        if new_tel != c.tel or new_mobile != c.mobile:
            c.tel    = new_tel
            c.mobile = new_mobile
            fixed += 1
    db.session.commit()
    return jsonify({"fixed": fixed, "total": len(contacts)})


# ── Org Contacts ─────────────────────────────────────────────────────────────

# Mirrors CONTACT_TYPE_CLS's keys in app.js -- the fixed vocabulary
# contact_type is drawn from (comma-separated, a contact can hold several).
_CONTACT_TYPE_VALUES = [
    "Org Administrator", "Org Editor", "Org Member",
    "Data Governance Officer", "Data Steward",
    "Κεντρικός Διαχειριστής Οργανισμού",
]


def _org_contacts_portal_link_info():
    """(contact_id -> username, {linked emails}) from the portal-members
    cache -- used to classify a file contact as portal-linked the same way
    the Contacts tab already did client-side (see the old _fileContactIsLinked
    in app.js): by contact_id when a specific portal-member row carries it,
    falling back to email-set membership for the case where a duplicate-email
    OrgContact row lost that attachment (contact_by_email in
    _do_fetch_portal_members keeps only the last one per email). Returns
    empty structures if the portal-members cache hasn't warmed yet -- same
    "not linked until we know otherwise" behavior as before."""
    data = _pm_cache["data"]
    if not data:
        return {}, set()
    by_contact_id = {}
    emails = set()
    for m in (data.get("members") or []):
        cid = m.get("contact_id")
        if cid and cid not in by_contact_id:
            by_contact_id[cid] = m.get("username", "")
        if m.get("email"):
            emails.add(m["email"].lower().strip())
    return by_contact_id, emails


@app.route("/api/contacts", methods=["GET"])
# Exempt from the blanket 200/minute default: this is an authenticated,
# read-only GET hit on every search keystroke (debounced, but still),
# sort/filter click, AND "Expand All" on the grouped view -- which fires
# one request per distinct organization, so a large org count alone can
# legitimately burst well past 200 in a minute. Getting rate-limited here
# doesn't protect anything (no write, no external side effect) and the
# frontend has no graceful handling for a 429 -- it just breaks.
@limiter.exempt
def contacts_all():
    """Paginated, searchable, filterable list of file contacts (org_contacts
    rows) backing the Contacts tab's File Contacts scope -- mirrors the
    Dataset Catalog's /api/datasets/search contract: rows/start pagination,
    facet counts returned only on the first page (start=0) since they can't
    have changed since, and a group_by=org mode returning per-organization
    counts only (no rows) for the grouped view's collapsed-by-default cards.

    File contacts are few enough (hundreds, not tens of thousands) that
    filtering/sorting in Python after one query is simpler and plenty fast --
    unlike the Catalog, there's no need to push every clause into SQL.
    """
    q        = _search_normalize((freq.args.get("q") or "").strip())
    # None = no org filter; "" (param present but empty) = filter to contacts
    # with NO org, for the "(no organization)" group's lazy expand; anything
    # else = exact org_code. Collapsing "" into "no filter" (the pattern
    # every other param here uses) silently ignored the no-org filter
    # entirely and returned every contact instead -- exactly the bug where
    # expanding "(no organization)" showed everyone.
    org = freq.args.get("org")
    if org is not None:
        org = org.strip()
    type_f   = (freq.args.get("type") or "").strip()
    linked_f = (freq.args.get("linked") or "").strip()  # '1' linked, '0' unlinked, '' = either
    sort_key = (freq.args.get("sort") or "name").strip()
    sort_dir = (freq.args.get("dir") or "asc").strip()
    group_by = (freq.args.get("group_by") or "").strip()
    rows     = min(max(int(freq.args.get("rows", 30) or 30), 1), 200)
    start    = max(int(freq.args.get("start", 0) or 0), 0)

    query = OrgContact.query
    if org is not None:
        if org == "":
            query = query.filter(db.or_(OrgContact.org_code.is_(None), OrgContact.org_code == ""))
        else:
            query = query.filter(OrgContact.org_code == org)
    all_contacts = query.all()

    contact_id_to_username, portal_emails = _org_contacts_portal_link_info()

    def is_linked(c):
        return c.id in contact_id_to_username or (c.email or "").lower().strip() in portal_emails

    def has_type(c, ty):
        return ty in [t.strip() for t in (c.contact_type or "").split(",") if t.strip()]

    def matches_q(c):
        if not q:
            return True
        hay = _search_normalize(" ".join(filter(None, [
            c.first_name, c.last_name, c.org_label, c.position, c.email,
        ])))
        return q in hay

    shared = [c for c in all_contacts if matches_q(c)]  # org + search already applied above

    if group_by == "org":
        scoped = [c for c in shared
                  if (not type_f or has_type(c, type_f))
                  and (not linked_f or (("1" if is_linked(c) else "0") == linked_f))]
        groups = {}
        for c in scoped:
            key = c.org_code or ""
            g = groups.setdefault(key, {"org_code": c.org_code or "", "org_label": c.org_label or c.org_code or "", "count": 0})
            g["count"] += 1
        return jsonify({"groups": sorted(groups.values(), key=lambda g: _search_normalize(g["org_label"]))})

    # Each facet's counts are scoped to the OTHER facet's current selection
    # (but not its own), same cross-scoping the Contacts tab's summary cards
    # already used -- so picking a Type updates what Linked's numbers mean.
    type_scope   = [c for c in shared if not linked_f or (("1" if is_linked(c) else "0") == linked_f)]
    linked_scope = [c for c in shared if not type_f or has_type(c, type_f)]
    filtered     = [c for c in shared
                    if (not type_f or has_type(c, type_f))
                    and (not linked_f or (("1" if is_linked(c) else "0") == linked_f))]

    type_counts = None
    linked_counts = None
    if start == 0:
        tc = {ty: 0 for ty in _CONTACT_TYPE_VALUES}
        for c in type_scope:
            for ty in [t.strip() for t in (c.contact_type or "").split(",") if t.strip()]:
                if ty in tc:
                    tc[ty] += 1
        type_counts = {"total": len(type_scope), "items": [{"name": ty, "count": tc[ty]} for ty in _CONTACT_TYPE_VALUES]}
        has_n = sum(1 for c in linked_scope if is_linked(c))
        linked_counts = {"total": len(linked_scope), "has": has_n, "none": len(linked_scope) - has_n}

    sort_map = {
        "name":  lambda c: _search_normalize(f"{c.first_name or ''} {c.last_name or ''}"),
        "org":   lambda c: _search_normalize(c.org_label or c.org_code or ""),
        "type":  lambda c: _search_normalize(c.contact_type or ""),
        "email": lambda c: (c.email or "").lower(),
    }
    filtered.sort(key=sort_map.get(sort_key, sort_map["name"]), reverse=(sort_dir == "desc"))

    def serialize(c):
        d = c.to_dict()
        d["linked_username"] = contact_id_to_username.get(c.id)
        d["is_linked"] = is_linked(c)
        return d

    page = filtered[start:start + rows]
    return jsonify({
        "count":          len(filtered),
        "contacts":       [serialize(c) for c in page],
        "type_counts":    type_counts,
        "linked_counts":  linked_counts,
    })


def _search_normalize(s):
    import unicodedata
    s = unicodedata.normalize("NFD", str(s or ""))
    return "".join(ch for ch in s if not unicodedata.combining(ch)).lower()


_CONTACT_EXPORT_ROLE_LABELS = {"admin": "Org Administrator", "editor": "Org Editor", "member": "Org Member", "user": "User"}


def _contact_export_role(m):
    if m.get("sysadmin"):
        return "Sysadmin"
    return _CONTACT_EXPORT_ROLE_LABELS.get(m.get("capacity"), m.get("capacity") or "")


# Canonical export columns: key -> (header, value getter over a portal-member dict).
# Order here is the order columns appear in the workbook regardless of ?columns= order.
_CONTACT_EXPORT_COLUMNS = [
    ("org",          "Organization",   lambda m: m.get("org_title") or m.get("org_name") or ""),
    # contact_first_name/contact_last_name only exist when this portal account was
    # matched to a contact-file entry by email; most accounts have no such match,
    # so fall back to the CKAN account's own display name (what the Contacts tab
    # itself shows for every row) rather than leaving the export blank.
    ("first_name",   "First Name",     lambda m: m.get("contact_first_name") or m.get("display_name") or m.get("username", "")),
    ("last_name",    "Last Name",      lambda m: m.get("contact_last_name", "")),
    ("position",     "Position",       lambda m: m.get("contact_position", "")),
    ("role",         "Role",           _contact_export_role),
    ("state",        "State",          lambda m: (m.get("state") or "active").capitalize()),
    ("username",     "Portal Username", lambda m: m.get("username", "")),
    ("email",        "Email",          lambda m: m.get("email", "")),
    ("tel",          "Tel",            lambda m: m.get("contact_tel", "")),
    ("mobile",       "Mobile",         lambda m: m.get("contact_mobile", "")),
    ("created_at",   "Registered On",  lambda m: (m.get("created") or "")[:10]),
]
_CONTACT_EXPORT_COLUMN_KEYS = {key for key, _, _ in _CONTACT_EXPORT_COLUMNS}
_CONTACT_EXPORT_ANONYMIZABLE_KEYS = {"first_name", "last_name", "email", "tel", "mobile"}


def _mask_personal_value(s):
    """Keep the first and last character, blank out the rest — e.g. "Kostas" -> "K____s"."""
    s = str(s or "").strip()
    if len(s) <= 1:
        return "_" if s else ""
    if len(s) == 2:
        return s[0] + "_"
    return s[0] + "_" * (len(s) - 2) + s[-1]


@app.route("/api/contacts/export", methods=["GET"])
def contacts_export():
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment

    search        = _search_normalize(freq.args.get("search", "").strip())
    role_filter   = (freq.args.get("role") or "").strip()   # admin | editor | member | sysadmin
    state_filter  = (freq.args.get("state") or "").strip()  # active | pending | deleted
    anonymize     = (freq.args.get("anonymize") or "").strip() in ("1", "true", "yes")
    requested_cols = [c.strip() for c in freq.args.getlist("columns") if c.strip() in _CONTACT_EXPORT_COLUMN_KEYS]
    columns = [col for col in _CONTACT_EXPORT_COLUMNS if col[0] in requested_cols] if requested_cols else _CONTACT_EXPORT_COLUMNS
    if anonymize:
        columns = [
            (key, header, (lambda m, g=getter: _mask_personal_value(g(m))) if key in _CONTACT_EXPORT_ANONYMIZABLE_KEYS else getter)
            for key, header, getter in columns
        ]

    # The export mirrors the Contacts tab exactly: every active.gov.gr portal
    # account (not just the ones with a contact-file entry), deduped by
    # username and filtered the same way the on-screen summary cards/search
    # filter it, so the row count always matches whatever's selected there.
    if _pm_cache["data"] is None:
        if not _pm_cache["loading"]:
            _do_fetch_portal_members()
        else:
            for _ in range(20):  # another request is already fetching — wait up to ~10s for it
                if not _pm_cache["loading"]:
                    break
                time.sleep(0.5)
    members = (_pm_cache["data"] or {}).get("members") or []

    # Dedupe by username, keeping the highest-ranked role per user — same rule
    # as the frontend's _dedupeContacts so counts always match the dashboard.
    role_rank = {"central_admin": 3.5, "admin": 3, "editor": 2, "dgo": 1.5, "member": 1}
    def _rank(m):
        return 4 if m.get("sysadmin") else role_rank.get(m.get("capacity"), 0)
    by_username = {}
    for m in members:
        uname = m.get("username")
        if not uname:
            continue
        prev = by_username.get(uname)
        if not prev or _rank(m) > _rank(prev):
            by_username[uname] = m
    rows = list(by_username.values())

    if search:
        rows = [
            m for m in rows
            if search in _search_normalize(m.get("org_title", ""))
            or search in _search_normalize(m.get("display_name", ""))
            or search in _search_normalize(m.get("username", ""))
            or search in _search_normalize(m.get("email", ""))
            or search in _search_normalize(m.get("contact_position", ""))
            or search in _search_normalize(m.get("about", ""))
        ]
    if role_filter:
        if role_filter == "sysadmin":
            rows = [m for m in rows if m.get("sysadmin")]
        else:
            rows = [m for m in rows if not m.get("sysadmin") and m.get("capacity") == role_filter]
    if state_filter:
        rows = [m for m in rows if (m.get("state") or "active") == state_filter]

    # Newest-registered first; accounts with no known registration date (no CKAN
    # match) sort to the very end regardless of direction since "" < any date string.
    rows.sort(key=lambda m: (m.get("created") or ""), reverse=True)

    wb = Workbook()
    ws = wb.active
    ws.title = "Contacts"

    hdr_font = Font(bold=True, color="FFFFFF")
    hdr_fill = PatternFill("solid", fgColor="2563EB")
    for col_idx, (_key, header, _getter) in enumerate(columns, 1):
        cell = ws.cell(row=1, column=col_idx, value=header)
        cell.font = hdr_font
        cell.fill = hdr_fill
        cell.alignment = Alignment(horizontal="center")

    for ri, m in enumerate(rows, 2):
        for col_idx, (_key, _header, getter) in enumerate(columns, 1):
            ws.cell(ri, col_idx, getter(m))

    for col in ws.columns:
        width = max((len(str(cell.value or "")) for cell in col), default=0)
        ws.column_dimensions[col[0].column_letter].width = min(width + 2, 55)

    if rows:
        ws.auto_filter.ref = ws.dimensions
        ws.freeze_panes = "A2"

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(
        buf,
        as_attachment=True,
        download_name="contacts_export.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.route("/api/contacts/id/<int:contact_id>/usage", methods=["GET"])
def contacts_usage(contact_id):
    """Lightweight pre-delete check -- how many Communications this contact
    is currently credited on, so the delete confirmation can warn about that
    attribution going away instead of silently severing it (see the FK
    cleanup in /api/contacts/remove and /api/contacts/id/<id>/delete)."""
    count = CommunicationContact.query.filter_by(org_contact_id=contact_id).count()
    return jsonify({"communication_count": count})


@app.route("/api/contacts/summary", methods=["GET"])
def contacts_summary():
    from sqlalchemy import func
    rows = db.session.query(OrgContact.org_code, func.count(OrgContact.id)).group_by(OrgContact.org_code).all()
    return jsonify({code: cnt for code, cnt in rows})


@app.route("/api/contacts/<path:org_code>", methods=["GET"])
def contacts_list(org_code):
    result = []
    for c in OrgContact.query.all():
        if c.org_code == org_code:
            result.append(c.to_dict())
            continue
        if c.org_codes:
            try:
                if any(o.get("code") == org_code for o in json.loads(c.org_codes)):
                    result.append(c.to_dict())
            except Exception:
                pass
    return jsonify(result)


@app.route("/api/contacts/<path:org_code>", methods=["POST"])
def contacts_create(org_code):
    body = freq.get_json(force=True) or {}
    contact = OrgContact(
        org_code=org_code,
        org_label=(body.get("org_label") or "").strip() or None,
        first_name=(body.get("first_name") or "").strip() or None,
        last_name=(body.get("last_name") or "").strip() or None,
        position=(body.get("position") or "").strip() or None,
        contact_type=(body.get("contact_type") or "").strip() or None,
        email=(body.get("email") or "").strip() or None,
        tel=(body.get("tel") or "").strip() or None,
        mobile=(body.get("mobile") or "").strip() or None,
    )
    db.session.add(contact)
    db.session.commit()
    return jsonify(contact.to_dict()), 201


@app.route("/api/contacts/id/<int:contact_id>", methods=["PATCH", "POST"])
def contacts_update(contact_id):
    contact = OrgContact.query.get_or_404(contact_id)
    body = freq.get_json(force=True) or {}
    for field in ("first_name", "last_name", "position", "contact_type", "email", "tel", "mobile", "org_label"):
        if field in body:
            setattr(contact, field, (body[field] or "").strip() or None)
    if "org_codes" in body and isinstance(body.get("org_codes"), list):
        orgs = [o for o in body["org_codes"] if isinstance(o, dict) and o.get("code")]
        if orgs:
            contact.org_codes = json.dumps(orgs)
            contact.org_code  = orgs[0]["code"].strip()
            contact.org_label = (orgs[0].get("label") or orgs[0]["code"]).strip() or None
    db.session.commit()
    return jsonify(contact.to_dict())


@app.route("/api/contacts/id/<int:contact_id>/delete", methods=["DELETE", "POST"])
def contacts_delete(contact_id):
    contact = OrgContact.query.get_or_404(contact_id)
    # Same FK cleanup as /api/contacts/remove -- see that route for why.
    CommunicationContact.query.filter_by(org_contact_id=contact.id).delete(synchronize_session=False)
    InboundEmail.query.filter_by(matched_contact_id=contact.id).update(
        {"matched_contact_id": None}, synchronize_session=False)
    for u_row in UnmatchedEmailContact.query.filter_by(resolved_contact_id=contact.id).all():
        u_row.resolved_contact_id = None
        u_row.status = "pending"
    db.session.delete(contact)
    db.session.commit()
    return jsonify({"ok": True})


def _decode_payload():
    """Decode a base64-encoded JSON payload from ?d=... or fall back to JSON/form/query params."""
    import base64 as _b64, json as _json
    raw = freq.args.get("d") or freq.form.get("d") or ""
    if raw:
        try:
            padded = raw + "=" * (-len(raw) % 4)
            return _json.loads(_b64.b64decode(padded).decode("utf-8"))
        except Exception:
            pass
    return freq.get_json(force=True, silent=True) or freq.form.to_dict() or freq.args.to_dict()


def _pm_cache_sync_contact(contact_dict, removed=False):
    """Keep the CKAN-derived _pm_cache["data"] in sync with an OrgContact
    edit/removal from /api/contacts/save|remove -- the Portal Members table
    is now served straight from this 2h-cached snapshot (see
    portal_members_all's paginated path) rather than from a client-side
    copy the browser used to patch in place itself, so without this the
    table would keep showing a just-deleted/edited contact's old file info
    until the next full CKAN refresh, even though /api/contacts (File
    Contacts, backed by the live DB) would show it correctly right away.
    """
    data = _pm_cache["data"]
    if not data:
        return
    cid = contact_dict.get("id")
    members = data.get("members") or []
    for m in members:
        if m.get("contact_id") == cid:
            m["contact_id"] = None
            m["contact_position"] = m["contact_type"] = m["contact_tel"] = ""
            m["contact_mobile"] = m["contact_name"] = m["contact_first_name"] = ""
            m["contact_last_name"] = m["contact_email"] = ""
            m["contact_org_codes"] = []
    if not removed:
        email = (contact_dict.get("email") or "").lower().strip()
        if email:
            for m in members:
                if (m.get("email") or "").lower().strip() == email:
                    m["contact_id"]         = cid
                    m["contact_position"]   = contact_dict.get("position") or ""
                    m["contact_type"]       = contact_dict.get("contact_type") or ""
                    m["contact_tel"]        = contact_dict.get("tel") or ""
                    m["contact_mobile"]     = contact_dict.get("mobile") or ""
                    m["contact_name"]       = f"{contact_dict.get('first_name') or ''} {contact_dict.get('last_name') or ''}".strip()
                    m["contact_first_name"] = contact_dict.get("first_name") or ""
                    m["contact_last_name"]  = contact_dict.get("last_name") or ""
                    m["contact_email"]      = contact_dict.get("email") or ""
                    m["contact_org_codes"]  = contact_dict.get("org_codes") or []

    unmatched = [c for c in (data.get("unmatched") or []) if c.get("id") != cid]
    if not removed:
        email = (contact_dict.get("email") or "").lower().strip()
        member_emails = {(m.get("email") or "").lower().strip() for m in members if m.get("email")}
        if not email or email not in member_emails:
            unmatched.append(contact_dict)
    data["unmatched"] = unmatched
    # _pm_cache is Redis-backed (_SharedCache) -- __getitem__ round-trips
    # through JSON, so `data` above is a fresh deserialized copy on every
    # call, not a live reference. Mutating it in place is a no-op across
    # gunicorn workers unless explicitly written back here.
    _pm_cache["data"] = data


@app.route("/api/contacts/save", methods=["POST", "PATCH"])
def contacts_save():
    body = _decode_payload()
    contact_id = body.get("id") or None
    if contact_id and str(contact_id) not in ("", "null", "undefined"):
        contact = OrgContact.query.get_or_404(int(contact_id))
        for field in ("first_name", "last_name", "position", "contact_type", "email", "tel", "mobile", "org_label"):
            if field in body:
                setattr(contact, field, (body[field] or "").strip() or None)
        if "org_codes" in body and isinstance(body.get("org_codes"), list):
            orgs = [o for o in body["org_codes"] if isinstance(o, dict) and o.get("code")]
            if orgs:
                contact.org_codes = json.dumps(orgs)
                contact.org_code  = orgs[0]["code"].strip()
                contact.org_label = (orgs[0].get("label") or orgs[0]["code"]).strip() or None
        contact.tel, contact.mobile = _fix_tel_mobile(contact.tel, contact.mobile)
        db.session.commit()
        _pm_cache_sync_contact(contact.to_dict())
        return jsonify(contact.to_dict())
    else:
        org_codes_raw = body.get("org_codes")
        orgs = [o for o in org_codes_raw if isinstance(o, dict) and o.get("code")] \
               if isinstance(org_codes_raw, list) else []
        if orgs:
            org_code  = orgs[0]["code"].strip()
            org_label = (orgs[0].get("label") or org_code).strip()
        else:
            org_code  = (body.get("org_code") or "").strip()
            org_label = (body.get("org_label") or "").strip()
            if org_code:
                orgs = [{"code": org_code, "label": org_label or org_code}]
        if not org_code:
            return jsonify({"error": "org_code required"}), 400
        tel, mobile = _fix_tel_mobile(body.get("tel"), body.get("mobile"))
        contact = OrgContact(
            org_code=org_code,
            org_label=org_label or None,
            org_codes=json.dumps(orgs) if orgs else None,
            first_name=(body.get("first_name") or "").strip() or None,
            last_name=(body.get("last_name") or "").strip() or None,
            position=(body.get("position") or "").strip() or None,
            contact_type=(body.get("contact_type") or "").strip() or None,
            email=(body.get("email") or "").strip() or None,
            tel=tel,
            mobile=mobile,
        )
        db.session.add(contact)
        db.session.commit()
        _pm_cache_sync_contact(contact.to_dict())
        return jsonify(contact.to_dict()), 201


@app.route("/api/contacts/remove", methods=["POST", "DELETE"])
def contacts_remove():
    body = _decode_payload()
    contact_id = body.get("id")
    if not contact_id:
        return jsonify({"error": "id required"}), 400
    contact = OrgContact.query.get_or_404(int(contact_id))
    contact_snapshot = contact.to_dict()
    # None of the three FKs below cascade on the OrgContact side (only
    # Communication -> its own contact_links does), so deleting a contact
    # credited on a Communication, auto-matched on an inbound email, or
    # resolved from a Mail Parser participant used to just hit a raw
    # FK-constraint error instead of actually deleting anything. Clear those
    # references first -- same "unlink before delete rather than leaving a
    # dangling foreign key" approach communications_delete already uses for
    # InboundEmail links. The Communications themselves are untouched
    # (contact_person's own frozen text survives), a matched email just goes
    # back to showing no matched_contact, and any participant this contact
    # had resolved goes back to pending instead of silently pointing at a
    # contact that no longer exists.
    CommunicationContact.query.filter_by(org_contact_id=contact.id).delete(synchronize_session=False)
    InboundEmail.query.filter_by(matched_contact_id=contact.id).update(
        {"matched_contact_id": None}, synchronize_session=False)
    for u_row in UnmatchedEmailContact.query.filter_by(resolved_contact_id=contact.id).all():
        u_row.resolved_contact_id = None
        u_row.status = "pending"
    db.session.delete(contact)
    db.session.commit()
    _pm_cache_sync_contact(contact_snapshot, removed=True)
    return jsonify({"ok": True})


# ── Portal User detail ───────────────────────────────────────────────────────

@app.route("/api/portal-user")
def portal_user_detail():
    # Username is a query param, not a path segment -- a CKAN username that's
    # a personal email (very common: gmail.com/hotmail.com/etc. accounts) ends
    # in ".com", and Azure Application Gateway's WAF (shared across 21+ sites)
    # runs a restricted-file-extension check against the request's last PATH
    # segment specifically (CRS rule 920440 -- ".com" is on its list as a
    # legacy DOS/Windows executable extension), blocking the request with an
    # empty-body 403 before it ever reaches this route. Query-string values
    # aren't inspected by that same basename-extension rule, so this sidesteps
    # it entirely -- no WAF policy change needed, unlike the earlier session
    # cookie false positive.
    username = (freq.args.get("username") or "").strip()
    if not username:
        return jsonify({"error": "username is required"}), 400
    if not config.TOKEN:
        return jsonify({"error": "No API token configured"}), 503
    auth_headers = {"User-Agent": "DataGovGR-Dashboard/1.0", "Authorization": config.TOKEN}
    try:
        r = requests.get(
            f"{config.PORTAL_BASE}/api/3/action/user_show",
            params={"id": username, "include_datasets": False},
            headers=auth_headers,
            timeout=10,
        )
        if r.status_code != 200:
            return jsonify({"error": f"CKAN returned {r.status_code}"}), 502
        d = r.json()
        if not d.get("success"):
            return jsonify({"error": d.get("error", {}).get("message", "CKAN error")}), 502
        u = d["result"]
        contact = None
        email = (u.get("email") or "").lower().strip()
        if email:
            try:
                c = OrgContact.query.filter(
                    db.func.lower(OrgContact.email) == email
                ).first()
                if c:
                    contact = c.to_dict()
            except Exception:
                pass
        return jsonify({
            "id":           u.get("id", ""),
            "username":     u.get("name", ""),
            "display_name": (u.get("display_name") or u.get("fullname") or u.get("name", "")).strip(),
            "email":        email,
            "state":        u.get("state", "active"),
            "sysadmin":     u.get("sysadmin", False),
            "created":      u.get("created", ""),
            "last_active":  u.get("last_active", ""),
            "about":        u.get("about") or "",
            "num_packages": u.get("number_created_packages", 0),
            "num_edits":    u.get("number_of_edits", 0),
            "contact":      contact,
        })
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/portal-user/<username>/datasets")
def portal_user_datasets(username):
    if not config.TOKEN:
        return jsonify({"error": "No API token configured"}), 503
    auth_headers = {"User-Agent": "DataGovGR-Dashboard/1.0", "Authorization": config.TOKEN}
    try:
        # Resolve user_id
        r = requests.get(
            f"{config.PORTAL_BASE}/api/3/action/user_show",
            params={"id": username, "include_datasets": False},
            headers=auth_headers, timeout=10,
        )
        if not r.ok:
            return jsonify({"error": f"user_show returned {r.status_code}"}), 502
        ud = r.json()
        if not ud.get("success"):
            return jsonify({"error": "user not found"}), 404
        user_id = ud["result"].get("id", "")

        # Fetch datasets created by this user, including private ones (token is sysadmin-scoped)
        r2 = requests.get(
            f"{config.PORTAL_BASE}/api/3/action/package_search",
            params={"fq": f"creator_user_id:{user_id}", "rows": 100, "sort": "metadata_modified desc",
                    "include_private": True},
            headers=auth_headers, timeout=15,
        )
        if not r2.ok:
            return jsonify({"error": f"package_search returned {r2.status_code}"}), 502
        pd = r2.json()
        if not pd.get("success"):
            return jsonify({"error": "package_search failed"}), 502

        datasets = [
            {
                "name":          p.get("name", ""),
                "title":         p.get("title") or p.get("name", ""),
                "org":           (p.get("organization") or {}).get("title") or "",
                "modified":      p.get("metadata_modified", ""),
                "num_resources": p.get("num_resources", 0),
                "private":       bool(p.get("private", False)),
            }
            for p in (pd["result"].get("results") or [])
        ]
        return jsonify({"datasets": datasets, "total": pd["result"].get("count", len(datasets))})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/portal-user/<username>/activity")
def portal_user_activity(username):
    if not config.TOKEN:
        return jsonify({"error": "No API token configured"}), 503
    auth_headers = {"User-Agent": "DataGovGR-Dashboard/1.0", "Authorization": config.TOKEN}
    try:
        limit = min(int(freq.args.get("limit", 50)), 100)
        r = requests.get(
            f"{config.PORTAL_BASE}/api/3/action/user_activity_list",
            params={"id": username, "limit": limit, "offset": 0},
            headers=auth_headers,
            timeout=15,
        )
        if not r.ok:
            return jsonify({"error": f"CKAN returned {r.status_code}"}), 502
        d = r.json()
        if not d.get("success"):
            return jsonify({"error": d.get("error", {}).get("message", "CKAN error")}), 502

        activities = []
        for a in (d.get("result") or []):
            pkg = (a.get("data") or {}).get("package") or {}
            activities.append({
                "timestamp":     a.get("timestamp", ""),
                "activity_type": a.get("activity_type", ""),
                "package_name":  pkg.get("name", ""),
                "package_title": pkg.get("title") or pkg.get("name", ""),
                "private":       bool(pkg.get("private", False)),
            })
        return jsonify({"activities": activities})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


# ── Portal Members (all orgs) ─────────────────────────────────────────────────

# Shared (not a plain per-process dict): this crawl covers every org on the
# portal and can take a while on a cold cache, and background_worker.py's
# proactive refresh below (_PM_REFRESH_INTERVAL) runs in a separate process
# from all 6 gunicorn web workers -- with a plain dict that refresh only ever
# warmed its own copy, never any web worker's, so whichever worker a real
# request happened to land on still did the full crawl itself the first time.
_pm_cache = _SharedCache("portal_members", {"data": None, "ts": 0, "loading": False, "error": None, "progress": None})
_PM_REFRESH_INTERVAL = 90 * 60  # refresh proactively before the 2h cache below goes stale


_pm_fetch_lock = threading.Lock()


def _pm_claim_fetch():
    """Atomically claims the right to run _do_fetch_portal_members.

    Every caller of _do_fetch_portal_members already does its own "if not
    _pm_cache['loading']: ..." check first, but that check-then-act is
    racy: two requests landing close together (e.g. the Contacts tab's
    full=1 cache warmer and its own paginated table load, which now both
    fire at once on a fresh tab-open -- see loadContactsTab in app.js) can
    each observe loading=False before either has set it, so both spawn a
    fetch. That doubles the CKAN request volume (slower) and, worse, both
    fetches independently write to _pm_cache["progress"], stomping on each
    other's counters -- which is what made the progress bar visibly jump
    backward. Those callers' own pre-checks are left as harmless
    optimizations; this is the actual guard, so it doesn't matter if a
    caller's stale check spawns a redundant thread -- it'll just claim
    nothing and return immediately here.

    Redis SETNX makes this atomic across gunicorn worker processes too
    (each has its own Python interpreter, so a plain threading.Lock only
    protects same-process races); the thread lock is the fallback when
    Redis isn't configured (local dev).
    """
    client = _redis_client()
    if client is not None:
        try:
            got = bool(client.set("cache:portal_members:fetch_lock", "1", nx=True, ex=600))
            if got:
                _pm_cache["loading"] = True
            return got
        except Exception:
            pass  # Redis errored -- fall through to the in-process lock below
    with _pm_fetch_lock:
        if _pm_cache["loading"]:
            return False
        _pm_cache["loading"] = True
        return True


def _pm_release_fetch():
    client = _redis_client()
    if client is not None:
        try:
            client.delete("cache:portal_members:fetch_lock")
        except Exception:
            pass
    _pm_cache["loading"] = False


def _do_fetch_portal_members():
    """Fetch all portal members in a background thread and populate _pm_cache."""
    if not _pm_claim_fetch():
        return
    _pm_cache["error"] = None
    _pm_cache["progress"] = {"phase": "orgs", "done": 0, "total": 0}
    base_headers = {"User-Agent": "DataGovGR-Dashboard/1.0"}
    auth_headers = {**base_headers, "Authorization": config.TOKEN} if config.TOKEN else base_headers
    try:
        # Step 1 – fire organization_list and user_list in parallel
        def _get_org_list():
            r = requests.post(
                f"{config.PORTAL_BASE}/api/3/action/organization_list",
                json={"all_fields": True},
                headers=auth_headers, timeout=20,
            )
            r.raise_for_status()
            return r.json().get("result") or []

        def _get_user_list():
            r = requests.get(
                f"{config.PORTAL_BASE}/api/3/action/user_list",
                params={"all_fields": True},
                headers=auth_headers, timeout=30,
            )
            if r.status_code == 200:
                d = r.json()
                if d.get("success"):
                    return d["result"]
            return []

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_orgs  = pool.submit(_get_org_list)
            f_users = pool.submit(_get_user_list)
            org_list   = f_orgs.result()
            all_users  = f_users.result()

        # Build email + display_name map from user_list (single bulk fetch replaces user_show per user)
        user_info: dict = {}
        for u in all_users:
            uname = u.get("name", "")
            if uname:
                user_info[uname] = {
                    "display_name": (u.get("display_name") or u.get("fullname") or uname).strip(),
                    "email":        (u.get("email") or "").lower().strip(),
                    "state":        u.get("state", "active"),
                    "sysadmin":     bool(u.get("sysadmin", False)),
                    "about":        (u.get("about") or "").strip(),
                    "created":      u.get("created", ""),
                }

        # Step 2 – fetch org memberships in parallel
        def _fetch_org_members(org):
            if isinstance(org, str):
                slug, title = org, org
            else:
                slug  = org.get("name", "")
                title = org.get("title") or org.get("display_name") or slug
            if not slug:
                return []
            # organization_show occasionally times out or errors transiently
            # under this fetch's own concurrency (20 orgs in flight at once,
            # 12s timeout each) -- silently returning [] on the very first
            # failure used to just drop that org's members from the whole
            # snapshot. Since Step 4 below still adds anyone not found in an
            # org as a bare "User, no org", a transient failure here didn't
            # error out visibly -- it just made that org's members flip to
            # looking like plain unaffiliated users for that one fetch cycle,
            # and the overall total count jitter by however many orgs failed.
            # Only noticeable on a full re-fetch (Reload button, or the 2h/
            # 90min cache expiring), which is exactly why it looked like it
            # was "repeating after a few reloads." Retry before giving up.
            for attempt in range(3):
                try:
                    r2 = requests.get(
                        f"{config.PORTAL_BASE}/api/3/action/organization_show",
                        params={"id": slug, "include_users": True},
                        headers=auth_headers, timeout=12,
                    )
                    d = r2.json()
                    if d.get("success"):
                        return [
                            {
                                "org_name":  slug,
                                "org_title": title,
                                "username":  u.get("name", ""),
                                "capacity":  u.get("capacity", "member"),
                            }
                            for u in (d["result"].get("users") or [])
                        ]
                except Exception:
                    pass
                if attempt < 2:
                    time.sleep(0.5 * (attempt + 1))
            return []

        raw_members: list = []
        total_orgs = len(org_list)
        _pm_cache["progress"] = {"phase": "members", "done": 0, "total": total_orgs}
        with ThreadPoolExecutor(max_workers=20) as pool:
            futs = {pool.submit(_fetch_org_members, org): org for org in org_list}
            for i, fut in enumerate(as_completed(futs), start=1):
                try:
                    raw_members.extend(fut.result())
                except Exception:
                    pass
                _pm_cache["progress"] = {"phase": "members", "done": i, "total": total_orgs}

        # Step 3 – enrich org members with user_info (no extra API calls)
        all_members = []
        for m in raw_members:
            ui = user_info.get(m["username"], {})
            all_members.append({
                "org_name":     m["org_name"],
                "org_title":    m["org_title"],
                "username":     m["username"],
                "display_name": ui.get("display_name", m["username"]),
                "capacity":     m["capacity"],
                "email":        ui.get("email", ""),
                "state":        ui.get("state", "active"),
                "sysadmin":     ui.get("sysadmin", False),
                "about":        ui.get("about", ""),
                "created":      ui.get("created", ""),
            })

        # Step 4 – add users not in any org
        org_usernames = {m["username"] for m in all_members}
        for u in all_users:
            uname = u.get("name", "")
            if uname and uname not in org_usernames:
                ui = user_info.get(uname, {})
                all_members.append({
                    "org_name":     "",
                    "org_title":    "",
                    "username":     uname,
                    "display_name": ui.get("display_name", uname),
                    "capacity":     "user",  # no org membership = no assigned org role; just a plain portal User
                    "email":        ui.get("email", ""),
                    "state":        ui.get("state", "active"),
                    "sysadmin":     ui.get("sysadmin", False),
                    "about":        ui.get("about", ""),
                    "created":      ui.get("created", ""),
                })

        # Enrich with OrgContact data matched by email; collect unmatched contacts
        unmatched = []
        try:
            with app.app_context():
                # Ordered so that when two OrgContact rows share an email (data-entry
                # duplicates), the tie-break below is deterministic -- the most
                # recently created row wins -- rather than depending on the DB's
                # unspecified default return order, which could otherwise make the
                # attached contact_id (and its position/tel/etc.) flip between
                # refreshes for no visible reason.
                all_contacts = OrgContact.query.order_by(OrgContact.id).all()
            member_emails = {m.get("email", "") for m in all_members if m.get("email")}
            contact_by_email = {}
            for c in all_contacts:
                e = (c.email or "").lower().strip()
                if e:
                    contact_by_email[e] = c  # last write (highest id) wins -- see ordering above
            for m in all_members:
                c = contact_by_email.get(m.get("email", ""))
                if c:
                    m["contact_id"]         = c.id
                    m["contact_position"]   = c.position or ""
                    m["contact_type"]       = c.contact_type or ""
                    m["contact_tel"]        = c.tel or ""
                    m["contact_mobile"]     = c.mobile or ""
                    m["contact_name"]       = f"{c.first_name or ''} {c.last_name or ''}".strip()
                    m["contact_first_name"] = c.first_name or ""
                    m["contact_last_name"]  = c.last_name or ""
                    m["contact_email"]      = c.email or ""
                    _orgs = []
                    if c.org_codes:
                        try: _orgs = json.loads(c.org_codes)
                        except Exception: pass
                    if not _orgs and c.org_code:
                        _orgs = [{"code": c.org_code, "label": c.org_label or c.org_code}]
                    m["contact_org_codes"]  = _orgs
            # Contacts with no matching portal member
            for c in all_contacts:
                e = (c.email or "").lower().strip()
                if not e or e not in member_emails:
                    unmatched.append(c.to_dict())
        except Exception:
            pass

        _pm_cache["data"] = {"members": all_members, "total": len(all_members), "unmatched": unmatched}
        _pm_cache["ts"]   = time.time()
    except Exception as exc:
        _pm_cache["error"] = str(exc)
    finally:
        _pm_release_fetch()
        _pm_cache["progress"] = None


def _pm_display_name(m):
    file_name = f"{(m.get('contact_first_name') or '').strip()} {(m.get('contact_last_name') or '').strip()}".strip()
    return file_name or m.get("display_name") or m.get("username") or ""


def _dedupe_portal_members(rows):
    """Keep the highest-ranked role per username -- mirrors _dedupeContacts in
    app.js exactly (sysadmin > admin > editor > member > user/other), ties
    keeping whichever row was encountered first. A user with multiple org
    memberships collapses to one row here; which org "wins" is exactly the
    org this picks, which is why group_by=org's per-org counts and an
    expanded org's actual rows both filter *after* this, not before --
    otherwise the two could disagree about who belongs to which org."""
    rank = {"admin": 3, "editor": 2, "member": 1}
    def _rank(m):
        return 4 if m.get("sysadmin") else rank.get(m.get("capacity"), 0)
    seen = {}
    for m in rows:
        uname = m.get("username")
        prev = seen.get(uname)
        if not prev or _rank(m) > _rank(prev):
            seen[uname] = m
    return list(seen.values())


@app.route("/api/portal-members", methods=["GET", "POST"])
# Exempt from the blanket 200/minute default -- same reasoning as
# /api/contacts above: an authenticated, mostly read-only endpoint hit by
# search/filter/sort, "Expand All" (one request per organization -- 482 of
# them here), and the cold-load retry poll (every 5s for up to ~3min while
# _pm_cache warms). All of that is legitimate, expected traffic from a
# single dashboard session, not abuse; a 429 here just breaks the UI since
# the frontend has no graceful handling for a non-JSON error response.
@limiter.exempt
def portal_members_all():
    """Portal users across every CKAN organisation -- the underlying fetch
    (organization_list + user_list + one organization_show per org) is still
    computed once and cached for 2 hours server-side (_do_fetch_portal_members);
    what's paginated/filtered/sorted here is just how much of that cached list
    gets serialized to the client per request, same relationship as the
    Dataset Catalog's /api/datasets/search has to its own cache.

    Returns immediately while cold -- fetches in a background thread on first
    call or after cache expiry, client receives {loading: true} (HTTP 202) and
    should poll until it gets a 200 response. POST forces a fresh fetch,
    bypassing the 2-hour cache (used by the Contacts tab's Reload button).
    """
    now = time.time()
    force = freq.method == "POST"
    if not force and _pm_cache["error"] and not _pm_cache["loading"]:
        return jsonify({"error": _pm_cache["error"]}), 500

    is_cold = force or not _pm_cache["data"] or now - _pm_cache["ts"] >= 7200
    if is_cold:
        if not _pm_cache["loading"]:
            threading.Thread(target=_do_fetch_portal_members, daemon=True).start()
        return jsonify({"loading": True, "members": [], "count": 0, "progress": _pm_cache["progress"]}), 202

    data = _pm_cache["data"]
    all_members = data.get("members") or []
    unmatched = data.get("unmatched") or []

    # A handful of other features (Comms contact picker, org-contacts panel,
    # the user-detail side panel, edit/save syncing) all depend on holding
    # the COMPLETE raw per-org-membership list client-side, unfiltered and
    # undeduped, to search/cross-reference locally -- exactly what this route
    # always returned before pagination existed. Keep serving them that
    # verbatim shape rather than making them cope with a paginated response
    # they were never written to expect.
    if (freq.args.get("full") or "").strip():
        return jsonify({"members": all_members, "total": len(all_members), "unmatched": unmatched})

    q        = _search_normalize((freq.args.get("q") or "").strip())
    role_f   = (freq.args.get("role") or "").strip()        # admin|editor|member|user|sysadmin
    state_f  = (freq.args.get("state") or "").strip()       # active|pending|deleted
    file_f   = (freq.args.get("file_info") or "").strip()   # has|none
    # None = no org filter; "" (param present but empty) = filter to members
    # with NO org, for the "(no organization)" group's lazy expand; anything
    # else = exact org_name. Collapsing "" into "no filter" (via `or ""`,
    # like every other param above) silently ignored the no-org filter
    # entirely and returned every member instead -- exactly the bug where
    # expanding "(no organization)" showed everyone.
    org = freq.args.get("org")
    if org is not None:
        org = org.strip()
    sort_key = (freq.args.get("sort") or "name").strip()
    sort_dir = (freq.args.get("dir") or "asc").strip()
    group_by = (freq.args.get("group_by") or "").strip()
    rows     = min(max(int(freq.args.get("rows", 30) or 30), 1), 200)
    start    = max(int(freq.args.get("start", 0) or 0), 0)

    def matches_q(m):
        if not q:
            return True
        hay = _search_normalize(" ".join(filter(None, [
            m.get("org_title"), m.get("display_name"), m.get("contact_first_name"),
            m.get("contact_last_name"), m.get("username"), m.get("email"),
            m.get("contact_position"), m.get("about"),
        ])))
        return q in hay

    def is_role(m, r):
        return bool(m.get("sysadmin")) if r == "sysadmin" else (not m.get("sysadmin") and m.get("capacity") == r)

    def has_file(m):
        return bool(m.get("contact_id"))

    # Order matters: search on the raw per-membership rows first (same as the
    # client did), *then* dedupe -- a user matching search only via one of
    # their org memberships should be judged on that membership's role, not
    # a different, non-matching one. group_by/org-scoping happen after
    # dedupe too, so a group's count and its expanded rows never disagree
    # about who "belongs" to it.
    deduped = _dedupe_portal_members([m for m in all_members if matches_q(m)])
    if org is not None:
        deduped = [m for m in deduped if (m.get("org_name") or "") == org]

    if group_by == "org":
        scoped = [m for m in deduped
                  if (not role_f or is_role(m, role_f))
                  and (not state_f or (m.get("state") or "active") == state_f)
                  and (not file_f or (("has" if has_file(m) else "none") == file_f))]
        groups = {}
        for m in scoped:
            key = m.get("org_name") or ""
            g = groups.setdefault(key, {"org_code": key, "org_label": m.get("org_title") or key, "count": 0})
            g["count"] += 1
        return jsonify({"groups": sorted(groups.values(), key=lambda g: _search_normalize(g["org_label"]))})

    # Each facet's counts are scoped to the OTHER two facets' current
    # selections (but not its own) -- same cross-scoping the Contacts tab's
    # summary cards already used.
    role_scope  = [m for m in deduped if (not state_f or (m.get("state") or "active") == state_f)
                                      and (not file_f or (("has" if has_file(m) else "none") == file_f))]
    state_scope = [m for m in deduped if (not role_f or is_role(m, role_f))
                                      and (not file_f or (("has" if has_file(m) else "none") == file_f))]
    file_scope  = [m for m in deduped if (not role_f or is_role(m, role_f))
                                      and (not state_f or (m.get("state") or "active") == state_f)]
    filtered    = [m for m in deduped
                   if (not role_f or is_role(m, role_f))
                   and (not state_f or (m.get("state") or "active") == state_f)
                   and (not file_f or (("has" if has_file(m) else "none") == file_f))]

    role_counts = state_counts = file_counts = None
    if start == 0:
        rc = {"admin": 0, "editor": 0, "member": 0, "user": 0, "sysadmin": 0}
        other = {}                                   # capacities CKAN reports that this code has never heard of (roles added later)
        for m in role_scope:
            cap = m.get("capacity")
            if m.get("sysadmin"):
                rc["sysadmin"] += 1
            elif cap in rc:
                rc[cap] += 1
            elif cap:
                other[cap] = other.get(cap, 0) + 1
        role_counts = {"total": len(role_scope), **rc, "other": dict(sorted(other.items()))}
        sc = {"active": 0, "pending": 0, "deleted": 0}
        for m in state_scope:
            st = m.get("state") or "active"
            sc[st] = sc.get(st, 0) + 1
        state_counts = {"total": len(state_scope), **sc}
        has_n = sum(1 for m in file_scope if has_file(m))
        file_counts = {"total": len(file_scope), "has": has_n, "none": len(file_scope) - has_n}

    sort_map = {
        "name":  lambda m: _search_normalize(_pm_display_name(m)),
        "org":   lambda m: _search_normalize(m.get("org_title") or m.get("org_name") or ""),
        "type":  lambda m: 0 if m.get("sysadmin") else {"central_admin": 0.5, "admin": 1, "editor": 2, "dgo": 2.5, "member": 3}.get(m.get("capacity"), 4),
        "state": lambda m: m.get("state") or "active",
        "email": lambda m: (m.get("email") or "").lower(),
    }
    filtered.sort(key=sort_map.get(sort_key, sort_map["name"]), reverse=(sort_dir == "desc"))

    # Every org membership row for a username (unfiltered by search/facets,
    # same as the client's own orgsByUsername lookup) -- the flat/grouped rows
    # show a user's *other* org memberships as badges even though dedupe only
    # keeps one row per user.
    orgs_by_username = {}
    for m in all_members:
        if not m.get("org_name"):
            continue
        orgs_by_username.setdefault(m.get("username"), []).append(
            {"org_name": m["org_name"], "org_title": m.get("org_title") or m["org_name"]}
        )

    def serialize(m):
        d = dict(m)  # shallow copy -- avoid mutating the shared, cached member dicts
        d["org_memberships"] = orgs_by_username.get(m.get("username"), [])
        return d

    page = filtered[start:start + rows]
    return jsonify({
        "count":         len(filtered),
        "members":       [serialize(m) for m in page],
        "unmatched":     unmatched,  # full list -- still needed elsewhere (comm modal picker, org contacts panel)
        "role_counts":   role_counts,
        "state_counts":  state_counts,
        "file_counts":   file_counts,
    })


# ── Matomo Analytics ─────────────────────────────────────────────────────────

# Shared for the same reason as _pm_cache/_dataset_formats_cache: a plain
# per-process dict meant each of the 6 web workers independently re-queried
# Matomo on its own first hit for a given report+params combination, instead
# of sharing one hour-long cached result.
_MATOMO_CACHE = _SharedQueryCache("matomo")
_MATOMO_CACHE_TTL = 3600  # 1 hour


def _matomo_get(method: str, params: dict, cache: bool = True):
    """cache=False for the big raw reports (per-day page lists, the whole-portal downloads and API-event
    lists): their callers cache a compact result themselves, and keeping hundreds of KB of raw rows per
    date-range key in Redis is what grew it to 194 MB."""
    import json as _json
    key = method + "|" + _json.dumps(params, sort_keys=True)
    entry = _MATOMO_CACHE.get(key) if cache else None
    if entry and time.time() - entry["ts"] < _MATOMO_CACHE_TTL:
        return entry["data"]
    full = {
        "module": "API", "method": method,
        "idSite": config.MATOMO_SITE_ID, "format": "JSON",
        "token_auth": config.MATOMO_TOKEN,
        **params,
    }
    # The "real visitors" segment is archived by Matomo on first use, day by day, which takes longer than a normal
    # report (the first loads time out and each retry finds more days done). nginx cuts a request at 60 s.
    timeout = 50 if params.get("segment") == _HUMANS_SEGMENT else 20
    r = requests.post(config.MATOMO_URL, data=full, timeout=timeout,
                      headers={"User-Agent": "DataGovGR-Dashboard/1.0"})
    r.raise_for_status()
    data = r.json()
    if isinstance(data, dict) and data.get("result") == "error":
        raise RuntimeError(data.get("message", "Matomo API error"))
    if cache:
        _MATOMO_CACHE.set(key, {"data": data, "ts": time.time()}, ttl=_MATOMO_CACHE_TTL)
    return data


def _matomo_date_range(days: int):
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days - 1)
    return start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d")


def _matomo_resolve_range(default_days=30, max_days=365):
    """Resolves the effective (days, start, end) for a Matomo query — prefers an
    explicit ?start=&end= (YYYY-MM-DD) range from the Traffic tab's custom date
    picker over the ?days= preset buttons, so both share the same code path."""
    start = (freq.args.get("start") or "").strip()
    end   = (freq.args.get("end") or "").strip()
    if start and end:
        try:
            d_start = datetime.strptime(start, "%Y-%m-%d")
            d_end   = datetime.strptime(end, "%Y-%m-%d")
            if d_end >= d_start:
                return (d_end - d_start).days + 1, start, end
        except ValueError:
            pass
    days = min(int(freq.args.get("days", default_days)), max_days)
    s, e = _matomo_date_range(days)
    return days, s, e


# "Real visitors only" (Traffic tab switch, off by default): Matomo has no bot flag for the scripts, headless
# browsers and scrapers that make up almost all of the portal's visits. Checked 2026-12-22 (tools/matomo_*.py on the
# VM): Headless Chrome + Python urllib are ~2/3 of a week's visits, and ONE scraper -- GNU/Linux + Chrome +
# 1920x1080 (all 'new visitors', 96% faked 'search engine' referrers, US-heavy) -- is ~90% of everything: 47k of
# 52.9k visits on 5 Nov, 474k of 481k on the 12 Dec flood. Without them the portal has ~800-2,100 visits a day.
# Segment: ";" is AND, "," is OR (binds tighter), so the last clause is NOT (Linux AND 1920x1080 AND Chrome). It also
# drops a few real Linux/Chrome/1080p desktop users; scrapers that look different stay in. NOT "one action and 0
# seconds": Matomo cannot time a single-action visit, so that would also drop real people who read one page.
# After a change of the scraper's fingerprint re-run tools/matomo_signature_check.py.
_HUMANS_SEGMENT = ("browserName!=Headless Chrome;browserName!=Python urllib;"
                   "operatingSystemCode!=LIN,resolution!=1920x1080,browserName!=Chrome")


def _humans_segment() -> str:
    """The bot-excluding segment when the request asks for it (?humans=1), else ''."""
    return _HUMANS_SEGMENT if freq.args.get("humans") == "1" else ""


def _seg(**extra) -> dict:
    """{'segment': ...} to merge into a Matomo call's params; empty when the switch is off."""
    seg = _humans_segment()
    return {"segment": seg, **extra} if seg else dict(extra)


@app.route("/api/matomo/summary")
def matomo_summary():
    if not config.MATOMO_TOKEN:
        return jsonify({"error": "MATOMO_TOKEN not configured"}), 503
    days, start, end = _matomo_resolve_range()
    try:
        data = _matomo_get("VisitsSummary.get", {"period": "range", "date": f"{start},{end}", **_seg()})
        visits    = data.get("nb_visits", 0) or 0
        pageviews = data.get("nb_pageviews") or data.get("nb_actions") or 0

        # nb_uniq_visitors is not computed by Matomo for range periods; sum daily instead
        uniq = data.get("nb_uniq_visitors") or 0
        uniq_approx = False
        if not uniq:
            try:
                daily = _matomo_get("VisitsSummary.get", {"period": "day", "date": f"{start},{end}", **_seg()})
                uniq = sum(v.get("nb_uniq_visitors", 0) or 0 for v in daily.values() if isinstance(v, dict))
                uniq_approx = True
            except Exception:
                pass

        # nb_downloads in VisitsSummary may be 0; Actions.getDownloads is authoritative
        downloads = data.get("nb_downloads") or 0
        if not downloads:
            try:
                dl = _matomo_get("Actions.getDownloads", {
                    "period": "range", "date": f"{start},{end}", "filter_limit": 500, **_seg(),
                })
                if isinstance(dl, list):
                    downloads = sum(item.get("nb_visits", 0) or 0 for item in dl)
            except Exception:
                pass

        return jsonify({
            "visits":          visits,
            "unique_visitors": uniq,
            "unique_approx":   uniq_approx,
            "pageviews":       pageviews,
            "downloads":       downloads,
            "period_days":     days,
            "humans_only":     bool(_humans_segment()),
            "start":           start,
            "end":             end,
        })
    except Exception as exc:
        return jsonify({"error": str(exc)}), 503


@app.route("/api/matomo/visits-history")
def matomo_visits_history():
    if not config.MATOMO_TOKEN:
        return jsonify({"error": "MATOMO_TOKEN not configured"}), 503
    days, start, end = _matomo_resolve_range()
    try:
        data = _matomo_get("VisitsSummary.get", {"period": "day", "date": f"{start},{end}", **_seg()})

        # nb_downloads in VisitsSummary is often 0; use Actions.getDownloads per day
        dl_by_date: dict = {}
        try:
            dl_raw = _matomo_get("Actions.getDownloads", {
                "period": "day", "date": f"{start},{end}", "filter_limit": 500, **_seg(),
            })
            if isinstance(dl_raw, dict):
                for date_str, items in dl_raw.items():
                    if isinstance(items, list):
                        dl_by_date[date_str] = sum(item.get("nb_visits", 0) or 0 for item in items)
        except Exception:
            pass

        result = [
            {
                "date":            date_str,
                "visits":          v.get("nb_visits", 0) if isinstance(v, dict) else 0,
                "unique_visitors": v.get("nb_uniq_visitors", 0) if isinstance(v, dict) else 0,
                "pageviews":       (v.get("nb_pageviews") or v.get("nb_actions") or 0) if isinstance(v, dict) else 0,
                "downloads":       dl_by_date.get(date_str, v.get("nb_downloads", 0) if isinstance(v, dict) else 0),
            }
            for date_str, v in data.items()
        ]
        return jsonify(result)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 503


def _matomo_flat_pages(method: str, days: int, extra: dict, start: str = None, end: str = None) -> list:
    """Fetch aggregated page/keyword data.

    With an explicit start/end (custom date range from the Traffic tab), queries
    that exact range directly. Otherwise maps the requested day count to standard
    periods (week/month) that Matomo always has pre-archived — faster than a
    range query, but only for the preset Last 7/30/90 days buttons. For
    multi-month requests, merges the per-month lists by label and sums visits.
    """
    if start and end:
        period, date_str = "range", f"{start},{end}"
    elif days <= 10:
        period, date_str = "week", "last1"
    elif days <= 35:
        period, date_str = "month", "last1"
    else:
        months = max(2, (days + 29) // 30)
        period, date_str = "month", f"last{months}"

    raw = _matomo_get(method, {"period": period, "date": date_str, **extra})

    if isinstance(raw, list):
        return raw

    if isinstance(raw, dict):
        merged: dict = {}
        for period_data in raw.values():
            if not isinstance(period_data, list):
                continue
            for item in period_data:
                key = item.get("label", "")
                if key not in merged:
                    merged[key] = dict(item)
                    merged[key]["nb_visits"] = 0
                    merged[key]["nb_uniq_visitors"] = 0
                    merged[key]["nb_events"] = 0
                merged[key]["nb_visits"]        += item.get("nb_visits", 0) or 0
                merged[key]["nb_uniq_visitors"] += item.get("nb_uniq_visitors", 0) or 0
                merged[key]["nb_events"]        += item.get("nb_events", 0) or 0
        return sorted(merged.values(), key=lambda x: x.get("nb_visits", 0), reverse=True)

    return []


def _dataset_org_slug(name):
    """The CKAN org slug a dataset belongs to, or None when it can't be told
    (unknown dataset or CKAN unreachable -- callers treat that as 'not yours')."""
    try:
        r = requests.get(f"{config.API_BASE}/package_show", params={"id": name},
                         headers=_api_headers(), timeout=config.REQUEST_TIMEOUT)
        data = r.json()
        if r.status_code == 200 and data.get("success"):
            return (data["result"].get("organization") or {}).get("name") or None
    except Exception:
        pass
    return None


_scope_dataset_names_cache = {}  # tuple(scope) -> (fetched_at, set of dataset names)


def _scope_dataset_names(scope):
    """Names of every dataset in the given orgs (CKAN package_search, paged),
    cached for 10 minutes per scope."""
    key = tuple(sorted(scope))
    hit = _scope_dataset_names_cache.get(key)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    names, start = set(), 0
    while scope:
        r = requests.get(f"{config.API_BASE}/package_search",
                         params={"fq": _scope_fq(), "fl": "name", "rows": 1000, "start": start},
                         headers=_api_headers(), timeout=config.REQUEST_TIMEOUT)
        r.raise_for_status()
        page = r.json()["result"]["results"]
        names.update(p["name"] for p in page if p.get("name"))
        if len(page) < 1000:
            break
        start += 1000
    _scope_dataset_names_cache[key] = (time.time(), names)
    return names


_scope_resources_cache = {}  # tuple(scope) -> (fetched_at, ({download key: dataset name}, {dataset name: title}))


def _download_key(url):
    """A resource/download URL reduced to what Matomo and CKAN agree on: no scheme (Matomo's
    download labels often have none, CKAN's resource URLs have http:// or https://) and no
    trailing slash."""
    return re.sub(r"^https?://", "", (url or "").strip()).rstrip("/")


def _scope_resource_index(scope):
    """{"by_url": {download key: dataset name}, "titles": {dataset name: title}, "ids": {dataset name /
    dataset id / resource id: dataset name}} for every dataset of the given orgs, from CKAN package_search
    (full package dicts, 100 per page), cached 10 minutes per scope. This is how a scoped user's downloads
    and API calls are attributed to their own datasets."""
    key = tuple(sorted(scope))
    hit = _scope_resources_cache.get(key)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    by_url, titles, ids, start = {}, {}, {}, 0
    while scope:
        r = requests.get(f"{config.API_BASE}/package_search",
                         params={"fq": _scope_fq(), "rows": 100, "start": start},
                         headers=_api_headers(), timeout=config.REQUEST_TIMEOUT)
        r.raise_for_status()
        page = r.json()["result"]["results"]
        for pkg in page:
            name = pkg.get("name")
            if not name:
                continue
            titles[name] = pkg.get("title") or name
            ids[name] = name
            if pkg.get("id"):
                ids[pkg["id"]] = name
            for res in pkg.get("resources") or []:
                if res.get("url"):
                    by_url[_download_key(res["url"])] = name
                if res.get("id"):
                    ids[res["id"]] = name
        if len(page) < 100:
            break
        start += 100
    out = {"by_url": by_url, "titles": titles, "ids": ids}
    _scope_resources_cache[key] = (time.time(), out)
    return out


_all_downloads_cache = {}  # (start, end) -> (fetched_at, {download label: hits})


def _matomo_all_downloads(start, end, seg=""):
    """Hits per downloaded file over the WHOLE portal ({label: hits}), not just Matomo's top few --
    an organization's files rarely rank in the portal-wide top 20. Compact result cached 10 minutes."""
    key = (start, end, seg)
    hit = _all_downloads_cache.get(key)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    items = _matomo_get("Actions.getDownloads", {
        "period": "range", "date": f"{start},{end}", "flat": 1, "filter_limit": 100000,
        **({"segment": seg} if seg else {}),
    }, cache=False)
    out = {}
    for item in items if isinstance(items, list) else []:
        label = item.get("label", "")
        if not label or " - " in label:   # skip empty / Matomo aggregation rows
            continue
        out[label] = out.get(label, 0) + (item.get("nb_visits", 0) or item.get("nb_hits", 0) or 0)
    if len(_all_downloads_cache) > 40:
        _all_downloads_cache.clear()
    _all_downloads_cache[key] = (time.time(), out)
    return out


_DOWNLOAD_DATASET_RE = re.compile(r"/dataset/([^/?#\s]+)/resource/", re.IGNORECASE)


def _scoped_top_downloads(scope, start, end, limit, seg=""):
    """Downloads of the scoped user's OWN datasets' files only: a file counts when its URL is one
    of their datasets' resource URLs, or is a portal file link under /dataset/<their dataset>/resource/.
    Anything else -- every other org's files, or files this can't attribute -- is never listed."""
    index = _scope_resource_index(scope)
    by_url, titles = index["by_url"], index["titles"]
    rows = {}
    for label, hits in _matomo_all_downloads(start, end, seg).items():
        name = by_url.get(_download_key(label))
        if not name:
            # Portal file links are /dataset/<name OR uuid>/resource/...: real ones use the dataset's uuid.
            m = _DOWNLOAD_DATASET_RE.search(label)
            name = index["ids"].get(m.group(1)) if m else None
        if not name:
            continue
        url = label if label.startswith("http") else f"https://{label}"
        row = rows.setdefault(url, {"url": url, "visits": 0, "dataset": name, "dataset_title": titles.get(name, name)})
        row["visits"] += hits
    return sorted(rows.values(), key=lambda r: r["visits"], reverse=True)[:limit]


_all_api_events_cache = {}  # (start, end) -> (fetched_at, [(action, event name, count)])
_CKAN_ACTION_RE = re.compile(r"^[a-z][a-z0-9_]+$")


def _matomo_all_api_events(start, end, seg=""):
    """Every tracked CKAN API call over the range as (action, event name, count). The event NAME is the
    full API URL (e.g. .../api/action/package_show?id=<dataset>), which is what lets a call be attributed to a
    dataset. Matomo's non-API events (ClickStatTile, Open, ...) are dropped by the action-name shape.
    Compact result cached 10 minutes."""
    key = (start, end, seg)
    hit = _all_api_events_cache.get(key)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    items = _matomo_get("Events.getAction", {
        "period": "range", "date": f"{start},{end}", "secondaryDimension": "eventName",
        "flat": 1, "filter_limit": 100000, **({"segment": seg} if seg else {}),
    }, cache=False)
    out = []
    for item in items if isinstance(items, list) else []:
        action, sep, name = (item.get("label") or "").partition(" - ")
        if sep and _CKAN_ACTION_RE.match(action):
            out.append((action, name, item.get("nb_events", 0) or item.get("nb_visits", 0) or 0))
    if len(_all_api_events_cache) > 40:
        _all_api_events_cache.clear()
    _all_api_events_cache[key] = (time.time(), out)
    return out


def _api_call_dataset(name, ids):
    """The dataset an API-call event URL is about -- its ?id= (dataset name/uuid, or a resource uuid) or
    ?resource_id= -- if that is one of `ids`; None for any other call (another org's, or a search)."""
    try:
        q = parse_qs(urlparse(name).query)
    except ValueError:
        return None
    for param in ("id", "resource_id"):
        for value in q.get(param, []):
            if value in ids:
                return ids[value]
    return None


def _scoped_api_calls(scope, start, end, limit, seg=""):
    """API calls aimed at the scoped user's OWN datasets (or their resources) only: the total, the calls per
    CKAN action, and the calls per dataset. Raw URLs/query strings (which can hold other people's search
    terms) are never returned -- only the dataset's title and counts."""
    index = _scope_resource_index(scope)
    ids, titles = index["ids"], index["titles"]
    total, by_action, by_dataset = 0, {}, {}
    for action, name, count in _matomo_all_api_events(start, end, seg):
        dataset = _api_call_dataset(name, ids)
        if not dataset:
            continue
        total += count
        by_action[action] = by_action.get(action, 0) + count
        by_dataset[dataset] = by_dataset.get(dataset, 0) + count
    return {
        "total": total,
        "endpoints": [{"path": a, "visits": n} for a, n in sorted(by_action.items(), key=lambda x: -x[1])][:limit],
        "datasets": [{"dataset": d, "dataset_title": titles.get(d, d), "visits": n}
                     for d, n in sorted(by_dataset.items(), key=lambda x: -x[1])][:limit],
    }


_DATASET_PAGE_RE = re.compile(r"/dataset/([^/?#\s]+)(/[^?#\s]*)?(?:[?#].*)?$", re.IGNORECASE)
_dataset_page_visits_cache = {}  # (days, start, end) -> (fetched_at, {slug: {"visits", "unique_visitors", "label"}})


_dataset_day_cache = {}  # ISO day -> (fetched_at, {slug: {"visits", "unique_visitors", "label"}})
_PAGE_VISITS_MAX_DAYS = 120


def _dataset_page_visits_for_day(day, seg=""):
    """Visits per dataset page on ONE day. Matomo's flat page report for a whole range exhausts its 512 MB PHP
    memory limit ("Allowed memory size ... exhausted", HTTP 500) -- one day's fits (about a second) -- so the
    range is built from days. A past day no longer changes, so it is cached for a week; yesterday and today for
    10 minutes. Only each day's top 1000 page rows exist at all (Matomo folds the rest into an "Others" row)."""
    recent = day >= (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()
    ckey = (day, seg)
    hit = _dataset_day_cache.get(ckey)
    if hit and time.time() - hit[0] < (600 if recent else 7 * 24 * 3600):
        return hit[1]
    pages = _matomo_get("Actions.getPageUrls", {"period": "day", "date": day, "flat": 1, "filter_limit": 1000,
                                                **({"segment": seg} if seg else {})}, cache=False)
    out = {}
    for page in pages if isinstance(pages, list) else []:
        label = page.get("label", "")
        if not label or "dataset" not in label.lower():
            continue
        path = "/" + "/".join(p.strip().lstrip("/") for p in label.split(" > "))
        m = _DATASET_PAGE_RE.search(path)
        if not m or (m.group(2) or "/") != "/":
            continue  # not the dataset's own page (e.g. a resource sub-page)
        row = out.setdefault(m.group(1), {"visits": 0, "unique_visitors": 0, "label": label})
        row["visits"] += page.get("nb_visits", 0) or 0
        row["unique_visitors"] += page.get("nb_uniq_visitors", 0) or 0
    if len(_dataset_day_cache) > 500:
        _dataset_day_cache.clear()
    _dataset_day_cache[ckey] = (time.time(), out)
    return out


def _matomo_dataset_page_visits(days, start, end, seg=""):
    """Visits per dataset page ({slug: {...}}) over the range, summed from per-day reports (see
    _dataset_page_visits_for_day for why not one range query). A dataset's own page only -- not its
    resource sub-pages, which would count the same visit again -- with its /el/ and /en/ variants added
    together. A day Matomo fails on is skipped; every day failing raises. Cached 10 minutes per range."""
    key = (days, start, end, seg)
    hit = _dataset_page_visits_cache.get(key)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    d0, d1 = datetime.strptime(start, "%Y-%m-%d").date(), datetime.strptime(end, "%Y-%m-%d").date()
    day_list = [(d0 + timedelta(days=n)).isoformat() for n in range((d1 - d0).days + 1)]
    if len(day_list) > _PAGE_VISITS_MAX_DAYS:
        raise ValueError(f"Top dataset pages covers at most {_PAGE_VISITS_MAX_DAYS} days -- pick a shorter range.")

    def one(day):
        try:
            return _dataset_page_visits_for_day(day, seg)
        except Exception as exc:
            print(f"[matomo] page visits for {day} failed: {exc}")
            return None

    with ThreadPoolExecutor(max_workers=6) as pool:
        per_day = list(pool.map(one, day_list))
    if per_day and all(d is None for d in per_day):
        raise RuntimeError("Matomo did not answer for any day of the range.")
    out = {}
    for day_rows in per_day:
        for slug, row in (day_rows or {}).items():
            agg = out.setdefault(slug, {"visits": 0, "unique_visitors": 0, "label": row["label"]})
            agg["visits"] += row["visits"]
            agg["unique_visitors"] += row["unique_visitors"]   # summed over days: an upper bound, like Matomo's own range sum
    if len(_dataset_page_visits_cache) > 40:
        _dataset_page_visits_cache.clear()
    _dataset_page_visits_cache[key] = (time.time(), out)
    return out


@app.route("/api/matomo/top-datasets")
def matomo_top_datasets():
    if not config.MATOMO_TOKEN:
        return jsonify({"error": "MATOMO_TOKEN not configured"}), 503
    limit = min(int(freq.args.get("limit", 20)), 100)
    days, start, end = _matomo_resolve_range()
    try:
        scope = _session_org_scope()
        own_names = _scope_dataset_names(scope) if scope is not None else None  # None = the whole portal
        result = []
        for slug, row in _matomo_dataset_page_visits(days, start, end, _humans_segment()).items():
            if own_names is not None and slug not in own_names:
                continue  # org-scoped: only THEIR datasets
            result.append({"slug": slug, "label": row["label"], "visits": row["visits"],
                           "unique_visitors": row["unique_visitors"]})
        result.sort(key=lambda x: x["visits"], reverse=True)
        top = result[:limit]
        # Matomo only knows the URL slug — look up the real (Greek) title from
        # CKAN in one batched query rather than showing the transliterated slug.
        if top:
            slugs = [item["slug"] for item in top]
            fq = "name:(" + " OR ".join(f'"{s}"' for s in slugs) + ")"
            try:
                r2 = requests.get(
                    f"{config.API_BASE}/package_search",
                    params={"fq": fq, "rows": len(slugs)},
                    headers=_api_headers(),
                    timeout=config.REQUEST_TIMEOUT,
                )
                r2.raise_for_status()
                titles = {
                    p.get("name"): p.get("title") or p.get("name")
                    for p in r2.json().get("result", {}).get("results", [])
                }
            except Exception:
                titles = {}
            for item in top:
                item["title"] = titles.get(item["slug"], item["slug"])
        return jsonify(top)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": str(exc)}), 503


# The portal's front-page theme buttons (Health, Environment, etc.) don't
# fire a real search -- they build a CKAN field-scoped query literally
# shaped like `theme:*ENVI*` (a wildcard match against the EU MDR
# "data-theme" controlled vocabulary code), and Matomo logs that raw query
# string as a site-search keyword, indistinguishable in shape from someone
# actually typing a search. Confirmed against the live Matomo dashboard:
# every one of the 13 EU data-theme codes (AGRI/ECON/EDUC/ENER/ENVI/GOVE/
# HEAL/INTR/JUST/REGI/SOCI/TECH/TRAN) shows up as exactly `theme:*CODE*`,
# nothing else. An earlier version of this filter tried to match against
# human-readable theme labels instead (first guessing CKAN group names,
# then EU vocabulary translations) -- both wrong, since the logged keyword
# was never a label at all, just the literal query syntax.
_THEME_SEARCH_RE = re.compile(r"^theme:\*[a-z]+\*$", re.IGNORECASE)


@app.route("/api/matomo/top-searches")
def matomo_top_searches():
    if not config.MATOMO_TOKEN:
        return jsonify({"error": "MATOMO_TOKEN not configured"}), 503
    limit = min(int(freq.args.get("limit", 20)), 100)
    days, start, end = _matomo_resolve_range()
    try:
        # Fetch a bigger pool than requested -- filtering out theme-button
        # hits below shrinks the list, and without this a page dominated by
        # themes could come back with fewer than `limit` real searches.
        items = _matomo_flat_pages("Actions.getSiteSearchKeywords", days,
                                   {"filter_limit": limit * 4, **_seg()}, start=start, end=end)
        result = []
        for item in items:
            keyword = item.get("label", "")
            if _THEME_SEARCH_RE.match(keyword.strip()):
                continue
            result.append({
                "keyword": keyword,
                "searches": item.get("nb_visits", 0) or item.get("nb_searches", 0),
            })
            if len(result) >= limit:
                break
        return jsonify(result)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 503


@app.route("/api/matomo/top-downloads")
def matomo_top_downloads():
    if not config.MATOMO_TOKEN:
        return jsonify({"error": "MATOMO_TOKEN not configured"}), 503
    limit = min(int(freq.args.get("limit", 20)), 100)
    days, start, end = _matomo_resolve_range()
    try:
        scope = _session_org_scope()
        if scope is not None:
            return jsonify(_scoped_top_downloads(scope, start, end, limit, _humans_segment()))
        items = _matomo_get("Actions.getDownloads", {
            "period": "range",
            "date": f"{start},{end}",
            "flat": 1,
            "filter_limit": limit * 2,
            **_seg(),
        })
        if not isinstance(items, list):
            items = []
        result = []
        for item in items:
            label = item.get("label", "")
            if not label or " - " in label:   # skip empty / Matomo aggregation rows ("Άλλα" etc.)
                continue
            url = label if label.startswith("http") else f"https://{label}"
            visits = item.get("nb_visits", 0) or item.get("nb_hits", 0)
            result.append({"url": url, "visits": visits})
        result.sort(key=lambda x: x["visits"], reverse=True)
        return jsonify(result[:limit])
    except Exception as exc:
        return jsonify({"error": str(exc)}), 503


@app.route("/api/matomo/dataset-stats")
def matomo_dataset_stats():
    """Page views and resource downloads for a single dataset, for the detail
    panel.

    Scoped with a pageUrl segment rather than scanning Actions.getPageUrls'
    site-wide top-N list (filter_limit=300) for a matching row -- with
    thousands of dataset pages on the portal, anything below the top 300
    (or top 1000, for downloads) silently came back as 0 even though it had
    real traffic. The segment restricts the whole query to just this one
    page's visits, so it's exact regardless of how that dataset ranks
    against every other page on the site."""
    if not config.MATOMO_TOKEN:
        return jsonify({"error": "MATOMO_TOKEN not configured"}), 503
    name = (freq.args.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name is required"}), 400
    if _session_org_scope() is not None and not _org_in_scope(_dataset_org_slug(name)):
        return jsonify({"error": "Forbidden"}), 403
    resource_urls = set(freq.args.getlist("resource_url"))
    # A pageUrl segment is unique per dataset, so Matomo never has it
    # pre-archived -- every request forces an on-demand computation that
    # scans every visit to the whole portal in the requested range, not just
    # this dataset's own (comparatively tiny) traffic. Even a 12-month
    # window still blew the request timeout in practice; 30 days is what
    # actually comes back reliably. CKAN's tracking_summary alongside this
    # (no live query, always instant) is what covers the genuine all-time
    # count.
    start, end = _matomo_date_range(30)
    page_url = f"{config.PORTAL_BASE}/dataset/{name}"
    segment = "pageUrl==" + quote(page_url, safe="")
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            # period=range doesn't reliably compute nb_visits/nb_uniq_visitors
            # at all once a segment is involved (the same Matomo quirk
            # matomo_summary already works around for nb_uniq_visitors) --
            # period=day does, so sum the daily buckets instead.
            summary_future = pool.submit(_matomo_get, "VisitsSummary.get", {
                "period": "day", "date": f"{start},{end}", "segment": segment,
            })
            downloads_future = pool.submit(_matomo_get, "Actions.getDownloads", {
                "period": "range", "date": f"{start},{end}", "segment": segment,
                "flat": 1, "filter_limit": 1000,
            }) if resource_urls else None
            summary_by_day = summary_future.result() or {}
            items = downloads_future.result() if downloads_future else None

        visits, unique_visitors = 0, 0
        if isinstance(summary_by_day, dict):
            for day_stats in summary_by_day.values():
                if isinstance(day_stats, dict):
                    visits          += day_stats.get("nb_visits", 0) or 0
                    unique_visitors += day_stats.get("nb_uniq_visitors", 0) or 0

        downloads = 0
        if isinstance(items, list):
            for item in items:
                label = item.get("label", "")
                url = label if label.startswith("http") else f"https://{label}"
                if url in resource_urls:
                    downloads += item.get("nb_visits", 0) or item.get("nb_hits", 0)

        return jsonify({"visits": visits, "unique_visitors": unique_visitors, "downloads": downloads})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 503


@app.route("/api/matomo/dataset-analytics")
def matomo_dataset_analytics():
    """Views-over-time, visitor country, referrer, and per-resource download
    breakdown for a single dataset -- the privacy-safe alternative to
    per-visitor identity (no IP, no individual visit log): every number
    here is an aggregate across all of a dataset's visitors, the same kind
    of rollup Matomo's own UI shows.

    Matomo's country/referrer reports aren't inherently page-scoped like
    Actions.getPageUrls, so this uses a segment (pageUrl==<dataset URL>) to
    restrict an otherwise site-wide report to just this dataset's visits --
    the standard Matomo technique for "analytics for one specific page".

    Bounded to the last 30 days, same reasoning as dataset-stats: this
    segment is unique per dataset, so Matomo can never have it pre-archived
    -- every request scans every visit to the whole portal in the range,
    not just this dataset's own traffic, and even a 12-month window still
    blew the request timeout in practice."""
    if not config.MATOMO_TOKEN:
        return jsonify({"error": "MATOMO_TOKEN not configured"}), 503
    name = (freq.args.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name is required"}), 400
    if _session_org_scope() is not None and not _org_in_scope(_dataset_org_slug(name)):
        return jsonify({"error": "Forbidden"}), 403
    resource_urls = set(freq.args.getlist("resource_url"))
    start, end = _matomo_date_range(30)
    page_url = f"{config.PORTAL_BASE}/dataset/{name}"
    segment = "pageUrl==" + quote(page_url, safe="")
    try:
        # Daily buckets now that the range is bounded to 30 days -- weekly
        # would only give ~4 points, and running all three concurrently
        # means the request takes as long as the slowest one instead of the
        # sum of all three.
        with ThreadPoolExecutor(max_workers=4) as pool:
            series_future     = pool.submit(_matomo_get, "VisitsSummary.get", {
                "period": "day", "date": f"{start},{end}", "segment": segment,
            })
            countries_future  = pool.submit(_matomo_get, "UserCountry.getCountry", {
                "period": "range", "date": f"{start},{end}", "segment": segment,
            })
            referrers_future  = pool.submit(_matomo_get, "Referrers.getReferrerType", {
                "period": "range", "date": f"{start},{end}", "segment": segment,
            })
            downloads_future  = pool.submit(_matomo_get, "Actions.getDownloads", {
                "period": "range", "date": f"{start},{end}", "segment": segment,
                "flat": 1, "filter_limit": 1000,
            }) if resource_urls else None
            series_raw    = series_future.result()
            countries_raw = countries_future.result()
            referrers_raw = referrers_future.result()
            downloads_raw = downloads_future.result() if downloads_future else None

        time_series = []
        if isinstance(series_raw, dict):
            for date_label, stats in sorted(series_raw.items()):
                if isinstance(stats, dict):
                    time_series.append({
                        "date": date_label,
                        "visits": stats.get("nb_visits", 0) or 0,
                        "unique_visitors": stats.get("nb_uniq_visitors", 0) or 0,
                    })

        countries = []
        if isinstance(countries_raw, list):
            for c in countries_raw:
                if c.get("nb_visits"):
                    countries.append({
                        "name": c.get("label", ""),
                        "code": (c.get("code") or "").lower(),
                        "visits": c.get("nb_visits", 0),
                    })
        countries.sort(key=lambda x: x["visits"], reverse=True)

        referrers = []
        if isinstance(referrers_raw, list):
            for r in referrers_raw:
                if r.get("nb_visits"):
                    referrers.append({"type": r.get("label", ""), "visits": r.get("nb_visits", 0)})
        referrers.sort(key=lambda x: x["visits"], reverse=True)

        downloads = []
        if isinstance(downloads_raw, list):
            by_url = {}
            for item in downloads_raw:
                label = item.get("label", "")
                url = label if label.startswith("http") else f"https://{label}"
                if url in resource_urls:
                    by_url[url] = by_url.get(url, 0) + (item.get("nb_visits", 0) or item.get("nb_hits", 0))
            downloads = [{"url": url, "downloads": n} for url, n in by_url.items() if n]
        downloads.sort(key=lambda x: x["downloads"], reverse=True)

        return jsonify({
            "time_series": time_series, "countries": countries[:15],
            "referrers": referrers, "downloads": downloads,
        })
    except Exception as exc:
        return jsonify({"error": str(exc)}), 503


@app.route("/api/matomo/top-api-calls")
def matomo_top_api_calls():
    """CKAN API calls tracked as Matomo events (category=API, action=ckan_action_name)."""
    if not config.MATOMO_TOKEN:
        return jsonify({"error": "MATOMO_TOKEN not configured"}), 503
    limit = min(int(freq.args.get("limit", 20)), 100)
    days, start, end = _matomo_resolve_range()
    try:
        scope = _session_org_scope()
        if scope is not None:
            return jsonify(_scoped_api_calls(scope, start, end, limit, _humans_segment()))
        # Total from the "API" event category
        cats = _matomo_flat_pages("Events.getCategory", days, {"filter_limit": 50, **_seg()}, start=start, end=end)
        api_total = next(
            (c.get("nb_events", 0) or c.get("nb_visits", 0) for c in cats if c.get("label") == "API"),
            0,
        )

        # Per-action breakdown — CKAN actions are always lowercase_with_underscores;
        # filter out non-API event actions (e.g. "Open", "ClickStatTile") that leak in
        _ckan_action = re.compile(r'^[a-z][a-z0-9_]+$')
        actions = _matomo_flat_pages("Events.getAction", days, {"filter_limit": limit * 2, **_seg()}, start=start, end=end)
        result = [
            {
                "path":   a.get("label", ""),
                "visits": a.get("nb_events", 0) or a.get("nb_visits", 0),
            }
            for a in actions
            if a.get("label") and _ckan_action.match(a.get("label", ""))
        ]
        result.sort(key=lambda x: x["visits"], reverse=True)
        return jsonify({"total": api_total, "endpoints": result[:limit]})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 503


@app.route("/api/matomo/today")
def matomo_today():
    if not config.MATOMO_TOKEN:
        return jsonify({"error": "MATOMO_TOKEN not configured"}), 503
    try:
        data = _matomo_get("VisitsSummary.get", {"period": "day", "date": "today"})
        visits    = data.get("nb_visits", 0) or 0
        pageviews = data.get("nb_pageviews") or data.get("nb_actions") or 0
        uniq      = data.get("nb_uniq_visitors", 0) or 0
        downloads = data.get("nb_downloads", 0) or 0
        if not downloads:
            try:
                dl = _matomo_get("Actions.getDownloads", {
                    "period": "day", "date": "today", "filter_limit": 500,
                })
                if isinstance(dl, list):
                    downloads = sum(item.get("nb_visits", 0) or 0 for item in dl)
            except Exception:
                pass
        return jsonify({
            "visits":          visits,
            "unique_visitors": uniq,
            "pageviews":       pageviews,
            "downloads":       downloads,
        })
    except Exception as exc:
        return jsonify({"error": str(exc)}), 503


def _matomo_live_call(method: str, extra: dict):
    """Uncached Matomo API call — _matomo_get's 1-hour cache would defeat the
    purpose of a "live" view."""
    r = requests.post(config.MATOMO_URL, data={
        "module": "API", "method": method,
        "idSite": config.MATOMO_SITE_ID, "format": "JSON",
        "token_auth": config.MATOMO_TOKEN,
        **extra,
    }, timeout=15, headers={"User-Agent": "DataGovGR-Dashboard/1.0"})
    r.raise_for_status()
    data = r.json()
    if isinstance(data, dict) and data.get("result") == "error":
        raise RuntimeError(data.get("message", "Matomo API error"))
    return data


@app.route("/api/matomo/live")
def matomo_live():
    if not config.MATOMO_TOKEN:
        return jsonify({"error": "MATOMO_TOKEN not configured"}), 503
    limit   = min(int(freq.args.get("limit", 20)), 50)
    minutes = min(int(freq.args.get("minutes", 30)), 1440)
    try:
        counters = _matomo_live_call("Live.getCounters", {"lastMinutes": minutes})
        counters = (counters[0] if isinstance(counters, list) and counters else counters) or {}

        visits = _matomo_live_call("Live.getLastVisitsDetails", {
            "period": "day", "date": "today", "filter_limit": limit,
            "language": "en",  # otherwise device/browser labels come back localized to Matomo's UI language
        })
        def _to_float(x):
            try:
                return float(x)
            except (TypeError, ValueError):
                return None

        out = []
        for v in (visits or []):
            actions = v.get("actionDetails") or []
            # Keep the actual pageview actions as their own dicts (not just
            # collapsed title-or-url strings) so the last one's real URL is
            # still available for linking, alongside its title for display.
            page_actions = [a for a in actions if a.get("type") == "action"]
            entry_action = page_actions[0] if page_actions else None
            last_action  = page_actions[-1] if page_actions else None
            out.append({
                "id_visit":        v.get("idVisit"),
                "time_pretty":     v.get("lastActionDateTime") or v.get("serverTimePretty") or "",
                "timestamp":       v.get("lastActionTimestamp") or v.get("serverTimestamp"),
                "country":         v.get("country") or "",
                "country_code":    (v.get("countryCode") or "").lower(),
                "city":            v.get("city") or "",
                "lat":             _to_float(v.get("latitude")),
                "lon":             _to_float(v.get("longitude")),
                "device_type":     v.get("deviceType") or "",
                "browser":         v.get("browserName") or "",
                "os":              v.get("operatingSystem") or "",
                "actions":         v.get("actions") or len(actions),
                "duration_pretty": v.get("visitDurationPretty") or "",
                "referrer_type":   v.get("referrerType") or "",
                "referrer_name":   v.get("referrerName") or "",
                "entry_page":      (entry_action.get("pageTitle") or entry_action.get("url") or "") if entry_action else "",
                "last_page":       (last_action.get("pageTitle") or last_action.get("url") or "") if last_action else "",
                "last_page_url":   (last_action.get("url") or "") if last_action else "",
            })
        return jsonify({
            "active_visits":   counters.get("visits", 0) or 0,
            "active_visitors": counters.get("visitors", 0) or 0,
            "active_actions":  counters.get("actions", 0) or 0,
            "minutes":         minutes,
            "visits":          out,
        })
    except Exception as exc:
        return jsonify({"error": str(exc)}), 503


@app.route("/api/matomo/debug-pages")
def matomo_debug_pages():
    """Return top 30 raw page labels from Matomo — for diagnosing missing data."""
    if not config.MATOMO_TOKEN:
        return jsonify({"error": "MATOMO_TOKEN not configured"}), 503
    days = min(int(freq.args.get("days", 30)), 365)
    try:
        pages = _matomo_flat_pages("Actions.getPageUrls", days,
                                   {"flat": 1, "filter_limit": 500})
        sample = [{"label": p.get("label", ""), "visits": p.get("nb_visits", 0)}
                  for p in pages[:30]]
        return jsonify({"total_returned": len(pages), "sample": sample})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 503


@app.route("/api/admin/reset", methods=["GET", "POST"])
@limiter.limit("10 per hour")
def admin_reset():
    err = _require_admin()
    if err:
        return err
    user = User.query.get(session.get("user_id"))
    body = _decode_payload()
    if not user or not user.password_hash or not check_password_hash(user.password_hash, body.get("password", "")):
        return jsonify({"error": "Incorrect password"}), 403
    db.session.query(HealthCheck).delete()
    db.session.query(PortalSnapshot).delete()
    db.session.commit()
    threading.Thread(target=run_health_checks, daemon=True).start()
    return jsonify({"ok": True, "message": "All data cleared, fresh check started"})


@app.route("/api/admin/test-email", methods=["POST"])
@limiter.limit("10 per hour")
def admin_test_email():
    """One-off endpoint to confirm the SendGrid credentials work end-to-end."""
    err = _require_admin()
    if err:
        return err
    body = _decode_payload()
    to = (body.get("to") or "").strip()
    if not to:
        return jsonify({"error": "to is required"}), 400
    try:
        send_email(
            to,
            "data.gov.gr Monitor — test email",
            "<p>This is a test email from the data.gov.gr Monitor dashboard.</p>"
            "<p>If you received this, SendGrid is configured correctly.</p>",
        )
    except Exception as exc:
        return jsonify({"error": str(exc)}), 502
    return jsonify({"ok": True})


# ── Mass email by audience: who it can reach, preview, test send, background send ───────────────────────────────
# Recipients come from up to three pools mapped to one shape ({email, name, first_name, orgs, roles}): the Contacts
# directory (OrgContact), the portal's member accounts (the cached CKAN fetch behind Contacts > Portal Members) and the
# dashboard's own users. Four criteria narrow them and are ANDed: organization(s), role, organization category and
# data-quality status. A person who appears in several pools is addressed once.
#
# Organizations are matched on the CKAN slug. Contacts are stored against HRMS organization labels, not slugs, so they
# are matched to a CKAN organization by normalized title (the same match the rest of the app uses); a contact whose
# organization cannot be matched is NEVER selected by an organization-level criterion and is counted in the preview.
_MASS_EMAIL_MAX_RECIPIENTS = 5000
_MASS_EMAIL_POOLS = ("contacts", "members", "users")
_MASS_EMAIL_ROLES = ("org_central_admin", "org_admin", "org_editor", "org_member", "data_governance_officer", "data_steward",
                     "portal_sysadmin", "dashboard_admin", "dashboard_superadmin")
_MASS_EMAIL_QUALITY = ("hvd_issues", "hvd_all_compliant", "no_hvd_checked", "dcat_pass_below")
_MASS_EMAIL_MERGE_FIELDS = ("name", "first_name", "last_name", "organization", "org_block")
_MASS_EMAIL_STALE_AFTER = 120   # seconds without a heartbeat before a "running" job is treated as killed
_EMAIL_ADDRESS_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_CONTACT_TYPE_ROLE = {
    "Org Administrator": "org_admin", "Κεντρικός Διαχειριστής Οργανισμού": "org_central_admin",
    "Org Editor": "org_editor", "Org Member": "org_member",
    "Data Governance Officer": "data_governance_officer", "DGO": "data_governance_officer", "Data Steward": "data_steward",
}
_CAPACITY_ROLE = {"admin": "org_admin", "editor": "org_editor", "member": "org_member"}


# CKAN's spellings of the portal's two newer roles (Κεντρικός Διαχειριστής = central administrator, above Διαχειριστής; ΥΧΔ - DGO). The exact
# capacity strings were not seen on the live portal: a capacity not listed here still shows up by itself as its own role (never merged with "admin").
_CAPACITY_ALIASES = {"central_admin": "org_central_admin", "org_central_admin": "org_central_admin", "central_org_admin": "org_central_admin",
                     "dgo": "data_governance_officer", "data_governance_officer": "data_governance_officer"}


def _capacity_role(capacity):
    """The mass-email role of a CKAN organization capacity. The three classic ones have fixed ids; any other capacity CKAN
    reports (a role the portal added later) becomes `org_<capacity>`, so new portal roles need no code change. "user" is a
    plain portal account without an organization role."""
    cap = (capacity or "").strip().lower()
    if not cap or cap == "user":
        return None
    slug = re.sub(r"[^a-z0-9]+", "_", cap).strip("_")
    if slug in _CAPACITY_ALIASES:
        return _CAPACITY_ALIASES[slug]
    if slug in _MASS_EMAIL_ROLES and not slug.startswith("org_"):   # e.g. a CKAN "data_steward" capacity IS the Data steward role
        return slug
    return _CAPACITY_ROLE.get(cap) or "org_" + slug


def _roles_by_pool(extra: dict) -> dict:
    """Which roles each registry can actually produce, so the panel can show them under the registry they belong to."""
    order = {r: i for i, r in enumerate(_MASS_EMAIL_ROLES)}
    contacts = set(_CONTACT_TYPE_ROLE.values())
    members = set(_CAPACITY_ROLE.values()) | set(_CAPACITY_ALIASES.values()) | set(extra) | {"portal_sysadmin"}
    users = {"org_admin", "dashboard_admin", "dashboard_superadmin"}          # org_admin = a CKAN org admin who signed in through Keycloak
    key = lambda r: (order.get(r, len(order)), r)
    return {"contacts": sorted(contacts, key=key), "members": sorted(members, key=key), "users": sorted(users, key=key)}


def _discovered_capacity_roles() -> dict:
    """{role id: the capacity as CKAN spells it} for capacities present in the loaded portal members and not built in."""
    out = {}
    for m in ((_pm_cache.get("data") or {}).get("members") or []):
        cap = (m.get("capacity") or "").strip()
        role = _capacity_role(cap)
        if role and role not in _MASS_EMAIL_ROLES and role not in out:
            out[role] = cap
    return out


class MassEmailAudienceError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _slug_by_norm_title() -> dict:
    return {_norm_org_text(t): slug for slug, t in _org_title_by_slug().items() if _norm_org_text(t)}


def _mass_email_contact_candidates(slug_by_title: dict, title_by_slug: dict) -> list:
    out = []
    for c in OrgContact.query.all():
        entries = []
        if c.org_codes:
            try:
                entries = json.loads(c.org_codes) or []
            except (TypeError, ValueError):
                entries = []
        if not entries and (c.org_code or c.org_label):
            entries = [{"code": c.org_code, "label": c.org_label or c.org_code}]
        orgs = []
        for e in entries:
            label = (e.get("label") or e.get("code") or "").strip()
            slug = slug_by_title.get(_norm_org_text(label), "")
            orgs.append((slug, title_by_slug.get(slug) or label))
        roles = {_CONTACT_TYPE_ROLE[t.strip()] for t in (c.contact_type or "").split(",") if t.strip() in _CONTACT_TYPE_ROLE}
        out.append({"email": (c.email or "").strip(), "pool": "contacts", "roles": roles, "orgs": orgs,
                    "name": f"{c.first_name or ''} {c.last_name or ''}".strip(), "first_name": (c.first_name or "").strip()})
    return out


def _mass_email_member_candidates() -> list:
    data = _pm_cache["data"]
    if not data:
        if not _pm_cache["loading"]:
            threading.Thread(target=_do_fetch_portal_members, daemon=True).start()
        raise MassEmailAudienceError("The portal's member accounts are still loading -- try again in a minute or two.", 409)
    out = []
    for m in data.get("members") or []:
        if (m.get("state") or "active") != "active":
            continue
        name = _pm_display_name(m)
        first = (m.get("contact_first_name") or (name.split(" ")[0] if name and " " in name else "")).strip()
        role = _capacity_role(m.get("capacity"))
        orgs = [(m["org_name"], m.get("org_title") or m["org_name"])] if m.get("org_name") else []
        out.append({"email": (m.get("email") or "").strip(), "pool": "members", "roles": ({role} if role else set()) | ({"portal_sysadmin"} if m.get("sysadmin") else set()),
                    "orgs": orgs, "name": name, "first_name": first})
    return out


def _mass_email_user_candidates(title_by_slug: dict) -> list:
    out = []
    for u in User.query.all():
        roles = set()
        if u.is_superadmin:
            roles.add("dashboard_superadmin")
        if u.is_admin:
            roles.add("dashboard_admin")
        if u.org_scoped:
            roles.add("org_admin")              # a CKAN org admin who signed in through Keycloak
        orgs = [(slug, title_by_slug.get(slug) or slug) for slug in _parse_ckan_orgs(u.ckan_orgs)]
        name = (u.name or "").strip()
        out.append({"email": (u.email or "").strip(), "pool": "users", "roles": roles, "orgs": orgs,
                    "name": name, "first_name": name.split(" ")[0] if name else ""})
    return out


def _orgs_with_quality(status: str, threshold) -> set:
    """Slugs of the organizations whose LATEST snapshot matches the status. Pass rates are fractions (0..1)."""
    snaps = {s_.org_slug: s_ for s_ in _latest_org_snapshots()}
    if status == "no_hvd_checked":
        return {slug for slug in _org_title_by_slug() if slug not in snaps or not snaps[slug].hvd_checked}
    if status == "hvd_issues":
        return {slug for slug, s_ in snaps.items() if s_.hvd_checked and s_.hvd_conforms < s_.hvd_checked}
    if status == "hvd_all_compliant":
        return {slug for slug, s_ in snaps.items() if s_.hvd_checked and s_.hvd_conforms >= s_.hvd_checked}
    try:
        limit = max(0.0, min(100.0, float(threshold if threshold is not None else 50))) / 100.0
    except (TypeError, ValueError):
        limit = 0.5
    return {slug for slug, s_ in snaps.items() if s_.dcat_checked and s_.dcat_pass_rate is not None and s_.dcat_pass_rate < limit}


def _mass_email_org_filter(criteria: dict):
    """The organization slugs that satisfy ALL org-level criteria (organizations, category, data-quality status), or
    None when none of them is set."""
    sets = []
    orgs = {o for o in (criteria.get("orgs") or []) if isinstance(o, str) and o}
    if orgs:
        sets.append(orgs)
    cats = [c for c in (criteria.get("categories") or []) if c in ORG_CATEGORIES]
    if cats:
        sets.append({r.org_slug for r in OrgClassification.query.filter(OrgClassification.category.in_(cats)).all()})
    q = criteria.get("quality")
    if isinstance(q, dict) and q.get("status") in _MASS_EMAIL_QUALITY:
        sets.append(_orgs_with_quality(q["status"], q.get("threshold")))
    return set.intersection(*sets) if sets else None


def _resolve_mass_email_audience(pools, criteria) -> dict:
    """-> {"recipients": [{email, name, first_name, orgs, pools}], "diagnostics": {...}}, deduplicated by address."""
    pools = [p for p in (pools or []) if p in _MASS_EMAIL_POOLS]
    if not pools:
        raise MassEmailAudienceError("Pick at least one group of people.")
    criteria = criteria if isinstance(criteria, dict) else {}
    roles_wanted = {r for r in (criteria.get("roles") or []) if r in _MASS_EMAIL_ROLES or re.fullmatch(r"org_[a-z0-9_]+", str(r))}
    org_filter = _mass_email_org_filter(criteria)

    title_by_slug = _org_title_by_slug() if ({"contacts", "users"} & set(pools)) else {}
    candidates = []
    if "contacts" in pools:
        candidates += _mass_email_contact_candidates(_slug_by_norm_title(), title_by_slug)
    if "members" in pools:
        candidates += _mass_email_member_candidates()
    if "users" in pools:
        candidates += _mass_email_user_candidates(title_by_slug)

    diag = {"by_pool": {p: 0 for p in pools}, "no_valid_email": 0, "no_matching_org": 0, "role_filtered": 0, "org_filtered": 0}
    merged = {}
    for c in candidates:
        email = c["email"].lower()
        if not _EMAIL_ADDRESS_RE.match(email):
            diag["no_valid_email"] += 1
            continue
        if roles_wanted and not (c["roles"] & roles_wanted):
            diag["role_filtered"] += 1
            continue
        if org_filter is not None:
            slugs = {slug for slug, _t in c["orgs"] if slug}
            if not slugs:
                diag["no_matching_org"] += 1       # no portal organization could be identified for this person
                continue
            if not (slugs & org_filter):
                diag["org_filtered"] += 1
                continue
        diag["by_pool"][c["pool"]] += 1
        cur = merged.setdefault(email, {"email": email, "name": "", "first_name": "", "orgs": [], "pools": [], "roles": set()})
        cur["roles"] |= c["roles"]
        if len(c["name"]) > len(cur["name"]):
            cur["name"] = c["name"]
        if len(c["first_name"]) > len(cur["first_name"]):
            cur["first_name"] = c["first_name"]
        for o in c["orgs"]:
            if o not in cur["orgs"]:
                cur["orgs"].append(o)
        if c["pool"] not in cur["pools"]:
            cur["pools"].append(c["pool"])
    recipients = sorted(merged.values(), key=lambda r: r["email"])
    for r in recipients:
        r["roles"] = sorted(r["roles"])
    diag["total"] = len(recipients)
    return {"recipients": recipients, "diagnostics": diag}


_MAX_ORG_BLOCKS, _MAX_ORG_BLOCK_CHARS = 500, 20000


def _block_text_to_html(text: str) -> str:
    """Plain text from an uploaded per-organization file -> safe HTML: everything is escaped; a run of lines starting
    with "- " becomes a bulleted list, other lines are joined with <br>. No markup from the file survives."""
    out, items, para = [], [], []

    def flush_para():
        if para:
            out.append("<p>" + "<br>".join(para) + "</p>")
            para.clear()

    def flush_items():
        if items:
            out.append("<ul>" + "".join(f"<li>{i}</li>" for i in items) + "</ul>")
            items.clear()
    for line in str(text or "").replace("\r\n", "\n").split("\n"):
        line = line.strip()
        if line.startswith("- "):
            flush_para()
            items.append(_html_escape(line[2:].strip()))
        elif line:
            flush_items()
            para.append(_html_escape(line))
        else:
            flush_items()
            flush_para()
    flush_items()
    flush_para()
    return "".join(out)


def _clean_org_blocks(raw) -> dict:
    """{slug: plain text} from the admin panel -> {slug: safe HTML}; empty / invalid entries are dropped."""
    if not isinstance(raw, dict):
        return {}
    blocks = {}
    for slug, text in list(raw.items())[:_MAX_ORG_BLOCKS]:
        if isinstance(slug, str) and slug.strip() and isinstance(text, str) and text.strip():
            blocks[slug.strip()] = _block_text_to_html(text[:_MAX_ORG_BLOCK_CHARS])
    return blocks


def _resolve_audience_with_blocks(audience: dict, require_block_in=()) -> dict:
    """_resolve_mass_email_audience plus the optional per-organization text. With `org_blocks` the audience is narrowed
    to the organizations that HAVE a block, and each recipient gets `block_html` (the blocks of their organizations;
    several are headed by the organization's title). Diagnostics gain `blocks_without_recipients` (slugs).
    Raises MassEmailAudienceError when the message uses {{org_block}} without blocks, or blocks without the field."""
    blocks = _clean_org_blocks(audience.get("org_blocks"))
    uses_field = any(re.search(r"\{\{\s*org_block\s*(?:\|[^}]*)?\}\}", t or "") for t in require_block_in)
    if require_block_in and uses_field and not blocks:
        raise MassEmailAudienceError("The message contains {{org_block}} but no per-organization text was loaded.")
    if require_block_in and blocks and not uses_field:
        raise MassEmailAudienceError("Per-organization text is loaded but the message does not contain {{org_block}}.")
    criteria = dict(audience.get("criteria") or {}) if isinstance(audience.get("criteria"), dict) else {}
    if blocks:
        chosen = {o for o in (criteria.get("orgs") or []) if isinstance(o, str) and o}
        wanted = (set(blocks) & chosen) if chosen else set(blocks)
        criteria["orgs"] = sorted(wanted) or ["\0none"]      # an empty list would mean "no organization filter"
    resolved = _resolve_mass_email_audience(audience.get("pools"), criteria)
    if blocks:
        titles = _org_title_by_slug()
        reached = set()
        for r in resolved["recipients"]:
            mine = [(s, t) for s, t in r["orgs"] if s in blocks and (not criteria.get("orgs") or s in criteria["orgs"])]
            reached |= {s for s, _t in mine}
            r["block_html"] = "".join((f"<h4>{_html_escape(t or titles.get(s, s))}</h4>" if len(mine) > 1 else "") + blocks[s] for s, t in mine)
        resolved["diagnostics"]["blocks_without_recipients"] = sorted(set(blocks) - reached)
        resolved["diagnostics"]["organizations_with_block"] = len(blocks)
    return resolved


_MERGE_FIELD_RE = re.compile(r"\{\{\s*([A-Za-z_]+)\s*(?:\|([^}]*))?\}\}")


def _render_mass_email(text: str, values: dict, escape: bool = True) -> str:
    """Fills {{name}}, {{first_name}} and {{organization}}. {{name|colleague}} falls back to "colleague" when the
    person has no name; with no fallback an empty value becomes empty text. Unknown {{fields}} are left as written."""
    def sub(m):
        key = m.group(1).lower()
        if key not in _MASS_EMAIL_MERGE_FIELDS:
            return m.group(0)
        if key == "org_block":      # already-safe HTML built by _org_blocks_html; meaningless in a plain-text subject
            return (values.get(key) or "") if escape else ""
        val = (values.get(key) or "").strip() or (m.group(2) or "").strip()
        return _html_escape(val) if escape else val
    return _MERGE_FIELD_RE.sub(sub, text or "")


def _unknown_merge_fields(*texts) -> list:
    return sorted({m.group(1).lower() for t in texts for m in _MERGE_FIELD_RE.finditer(t or "")
                   if m.group(1).lower() not in _MASS_EMAIL_MERGE_FIELDS})


def _merge_values_for(rec) -> dict:
    """The merge-field values of a resolved recipient dict or a MassEmailRecipient row."""
    if isinstance(rec, dict):
        orgs = rec.get("orgs") or []
        name, first, org = rec.get("name") or "", rec.get("first_name") or "", orgs[0][1] if orgs else ""
        block = rec.get("block_html") or ""
    else:
        name, first, org = rec.name or "", rec.first_name or "", rec.org_title or ""
        block = rec.block_html or ""
    # the last name is what follows the first name in the full name (exact for contacts, whose name is first + last)
    last = name[len(first):].strip() if first and name.startswith(first) else ""
    return {"name": name, "first_name": first, "last_name": last, "organization": org, "org_block": block}


def _mass_email_job_dict(job, with_failures: bool = False) -> dict:
    counts = dict(db.session.query(MassEmailRecipient.status, db.func.count())
                  .filter(MassEmailRecipient.job_id == job.id).group_by(MassEmailRecipient.status).all())
    stale = (job.status in ("running", "cancelling") and job.heartbeat_at is not None
             and (datetime.now(timezone.utc).replace(tzinfo=None) - job.heartbeat_at).total_seconds() > _MASS_EMAIL_STALE_AFTER)
    out = {
        "id": job.id, "subject": job.subject, "status": job.status, "total": job.total,
        "sent": counts.get("sent", 0), "failed": counts.get("failed", 0), "pending": counts.get("pending", 0),
        "interrupted": bool(stale), "log_comms": bool(job.log_comms),
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
    }
    dcounts = dict(db.session.query(MassEmailRecipient.delivery, db.func.count())
                   .filter(MassEmailRecipient.job_id == job.id, MassEmailRecipient.delivery.isnot(None))
                   .group_by(MassEmailRecipient.delivery).all())
    out["delivered"] = dcounts.get("delivered", 0)
    out["bounced"] = dcounts.get("bounce", 0) + dcounts.get("dropped", 0)
    out["spam_reports"] = dcounts.get("spamreport", 0)
    out["deferred"] = dcounts.get("deferred", 0)
    if with_failures:
        out["failures"] = [{"email": r.email, "error": r.error}
                           for r in MassEmailRecipient.query.filter_by(job_id=job.id, status="failed").limit(100).all()]
        out["bounces"] = [{"email": r.email, "kind": r.delivery, "reason": r.delivery_detail}
                          for r in MassEmailRecipient.query.filter(
                              MassEmailRecipient.job_id == job.id, MassEmailRecipient.delivery.in_(("bounce", "dropped")))
                          .order_by(MassEmailRecipient.email).limit(500).all()]
    return out


# SendGrid event -> (rank, stored value). A later event only replaces an earlier one of LOWER OR EQUAL rank: a temporary
# "deferred" never hides a "delivered", and a late "bounce" (asynchronous bounces arrive after "delivered") beats it.
_SG_EVENT_RANK = {"deferred": (1, "deferred"), "delivered": (2, "delivered"), "dropped": (3, "dropped"),
                  "bounce": (3, "bounce"), "spamreport": (4, "spamreport")}


def _apply_sendgrid_events(events) -> int:
    """Stores the delivery outcome of each event on its MassEmailRecipient (matched by the `rid` unique arg we send, and the
    address as a cross-check). Returns how many rows changed. Unknown / unmatched / irrelevant events (open, click, ...) are ignored."""
    changed = 0
    for ev in events if isinstance(events, list) else []:
        if not isinstance(ev, dict):
            continue
        rank = _SG_EVENT_RANK.get(str(ev.get("event") or ""))
        try:
            rid = int(str(ev.get("rid")))
        except (TypeError, ValueError):
            continue
        if not rank:
            continue
        r = db.session.get(MassEmailRecipient, rid)
        if r is None or (ev.get("email") or "").strip().lower() != (r.email or "").strip().lower():
            continue
        current = _SG_EVENT_RANK.get(r.delivery or "", (0, None))[0]
        if rank[0] < current:
            continue
        detail = str(ev.get("reason") or ev.get("response") or ev.get("type") or "")[:300] or None
        r.delivery, r.delivery_detail = rank[1], detail
        try:
            ts = int(ev.get("timestamp"))
            r.delivery_at = datetime.fromtimestamp(ts, timezone.utc).replace(tzinfo=None)
        except (TypeError, ValueError, OverflowError, OSError):
            r.delivery_at = datetime.now(timezone.utc).replace(tzinfo=None)
        changed += 1
    db.session.commit()
    return changed


@app.route("/api/email-sync/sendgrid-events/<secret>", methods=["POST"])
@csrf.exempt
def sendgrid_events_webhook(secret):
    """SendGrid's Event Webhook (delivered / bounce / dropped / deferred / spamreport). Like the inbound-parse webhook it is gated
    only by a secret path segment (SENDGRID_EVENT_SECRET); unset = 404. A batch is a JSON array, up to a few hundred events."""
    if not config.SENDGRID_EVENT_SECRET or not secrets.compare_digest(secret, config.SENDGRID_EVENT_SECRET):
        return jsonify({"error": "not found"}), 404
    events = freq.get_json(silent=True)
    if not isinstance(events, list):
        return jsonify({"error": "expected a JSON array of events"}), 400
    n = _apply_sendgrid_events(events[:5000])
    return jsonify({"ok": True, "updated": n})


@app.route("/api/admin/mass-email/delivery-tracking", methods=["GET"])
def admin_mass_email_delivery_tracking():
    """Superadmin: the URL to paste into SendGrid's Event Webhook (Settings > Mail Settings), or configured=false."""
    err = _require_superadmin()
    if err:
        return err
    if not config.SENDGRID_EVENT_SECRET:
        return jsonify({"configured": False, "url": None})
    # PUBLIC_BASE_URL (https), not request.url_root: behind the gateway the app sees plain http, and a webhook POST to an http URL
    # would be redirected to https and arrive as a GET.
    return jsonify({"configured": True, "url": config.PUBLIC_BASE_URL + url_for(
        "sendgrid_events_webhook", secret=config.SENDGRID_EVENT_SECRET)})


def _log_mass_email_communications(job) -> None:
    """One Communication entry per organization that had at least one recipient reached (no case: an announcement is
    not a request awaiting an answer). A person with no identified organization is simply not logged."""
    per_org = {}
    for r in MassEmailRecipient.query.filter_by(job_id=job.id, status="sent").all():
        try:
            orgs = json.loads(r.orgs_json or "[]")
        except (TypeError, ValueError):
            orgs = []
        for slug, title in orgs:
            per_org.setdefault(slug or title, {"slug": slug, "title": title, "n": 0})["n"] += 1
    today = datetime.now(timezone.utc).date().isoformat()
    for key, o in per_org.items():
        db.session.add(Communication(
            contact_date=today, org_name=o["slug"] or o["title"], org_title=o["title"],
            subject=f"Mass email: {job.subject}"[:500], status="Intermediate Contact", medium="Email",
            direction="Outbound", source="mass-email",
            notes=f"Sent by mass email to {o['n']} recipient(s) of this organization."))
    db.session.commit()


def _run_mass_email_job(job_id: int) -> None:
    """Sends a job's pending recipients one at a time, saving each result. Stops at the next recipient when the job is
    cancelled; a killed worker leaves the rest 'pending' (see _mass_email_job_dict's `interrupted`, and /resume)."""
    with app.app_context():
        job = MassEmailJob.query.get(job_id)
        if not job:
            return
        try:
            while True:
                db.session.refresh(job)
                if job.status == "cancelling":
                    job.status = "cancelled"
                    db.session.commit()
                    return
                r = MassEmailRecipient.query.filter_by(job_id=job_id, status="pending").order_by(MassEmailRecipient.id).first()
                if r is None:
                    break
                values = _merge_values_for(r)
                try:
                    send_email(r.email, _render_mass_email(job.subject, values, escape=False),
                               _render_mass_email(job.message_html, values), unique_args={"rid": r.id})
                    r.status, r.sent_at = "sent", datetime.now(timezone.utc).replace(tzinfo=None)
                except Exception as exc:
                    r.status, r.error = "failed", str(exc)[:300]
                job.heartbeat_at = datetime.now(timezone.utc).replace(tzinfo=None)
                db.session.commit()
            counts = _mass_email_job_dict(job, with_failures=False)
            failed = [r.email for r in MassEmailRecipient.query.filter_by(job_id=job_id, status="failed").all()]
            db.session.add(MassEmailLog(
                sent_by_user_id=job.created_by_user_id, sent_by_name=job.created_by_name, subject=job.subject,
                message_html=job.message_html, recipient_count=job.total, success_count=counts["sent"],
                failed_emails=",".join(failed) or None))
            job.status, job.finished_at = "done", datetime.now(timezone.utc).replace(tzinfo=None)
            db.session.commit()
            if job.log_comms:
                _log_mass_email_communications(job)
        except Exception as exc:
            print(f"[mass-email] job {job_id} stopped: {exc}")


def _email_configured() -> bool:
    return bool(config.SMTP_USERNAME and config.SMTP_PASSWORD and config.SENDGRID_FROM_EMAIL)


def _quota_settings():
    """(limit, reserve) of the monthly mass-email quota. A superadmin's saved setting (AppSetting `email_quota`, edited in the
    Mass Email tab) wins over the EMAIL_MONTHLY_LIMIT / EMAIL_MONTHLY_RESERVE environment values, which are only the fallback
    when nothing was ever saved. A saved limit of 0 means 'no cap'."""
    try:
        row = db.session.get(AppSetting, "email_quota")
        raw = json.loads(row.value) if row and row.value else None
        if isinstance(raw, dict):
            return max(0, int(raw.get("limit") or 0)), max(0, int(raw.get("reserve") or 0))
    except Exception:
        pass
    return max(0, config.EMAIL_MONTHLY_LIMIT), max(0, config.EMAIL_MONTHLY_RESERVE)


@app.route("/api/admin/mass-email/quota", methods=["GET", "POST"])
def admin_mass_email_quota():
    """Superadmin: read or set the monthly mass-email cap. GET/POST return the saved values plus this month's usage."""
    err = _require_superadmin()
    if err:
        return err
    if freq.method == "POST":
        body = freq.get_json(silent=True) or {}
        try:
            limit, reserve = int(body.get("limit")), int(body.get("reserve") or 0)
        except (TypeError, ValueError):
            return jsonify({"error": "limit and reserve must be whole numbers"}), 400
        if limit < 0 or reserve < 0 or limit > 10_000_000:
            return jsonify({"error": "limit and reserve must be 0 or more (limit 0 = no cap)"}), 400
        if limit and reserve >= limit:
            return jsonify({"error": "the reserve must be smaller than the limit"}), 400
        value = json.dumps({"limit": limit, "reserve": reserve})
        row = db.session.get(AppSetting, "email_quota") or AppSetting(key="email_quota")
        row.value, row.updated_by_user_id = value, session.get("user_id")
        row.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.session.add(row)
        db.session.commit()
        app.logger.warning("email quota changed by user %s: %s", session.get("user_id"), value)
    limit, reserve = _quota_settings()
    return jsonify({"limit": limit, "reserve": reserve, "quota": _email_quota()})


_REPLY_TO_RE = re.compile(r"^[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+$")


@app.route("/api/admin/mass-email/reply-to", methods=["GET", "POST"])
def admin_mass_email_reply_to():
    """Superadmin: read or set the Reply-To address of every mail the monitor sends. POST {reply_to}: one address, or empty for none."""
    err = _require_superadmin()
    if err:
        return err
    if freq.method == "POST":
        value = str((freq.get_json(silent=True) or {}).get("reply_to") or "").strip()
        if value and not _REPLY_TO_RE.match(value):
            return jsonify({"error": "enter one valid email address (or leave it empty for none)"}), 400
        row = db.session.get(AppSetting, "email_reply_to") or AppSetting(key="email_reply_to")
        row.value, row.updated_by_user_id = value, session.get("user_id")
        row.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.session.add(row)
        db.session.commit()
        app.logger.warning("email reply-to changed by user %s: %s", session.get("user_id"), value or "(none)")
    return jsonify({"reply_to": _reply_to_setting()})


def _email_quota():
    """The mass-email quota of the current calendar month (UTC), or None when no cap is configured (EMAIL_MONTHLY_LIMIT=0):
    {"limit", "reserve", "used", "remaining", "resets_at"}. `used` counts what the mass-email tools actually sent this month -- the
    recipients of audience sends marked sent plus the successes of the older pick-users sends. Mail the app sends on its own
    (invites, resets) is not counted: keep EMAIL_MONTHLY_RESERVE for it."""
    limit, reserve = _quota_settings()
    if limit <= 0:
        return None
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    nxt = start.replace(year=start.year + 1, month=1) if start.month == 12 else start.replace(month=start.month + 1)
    used = MassEmailRecipient.query.filter(MassEmailRecipient.status == "sent", MassEmailRecipient.sent_at >= start).count()
    used += int(db.session.query(db.func.coalesce(db.func.sum(MassEmailLog.success_count), 0))
                .filter(MassEmailLog.sent_at >= start).scalar() or 0)
    return {"limit": limit, "reserve": reserve, "used": used, "remaining": max(0, limit - reserve - used),
            "resets_at": nxt.isoformat()}


def _quota_refusal(count: int):
    """A (response, 409) when sending `count` emails would not fit in what is left of this month's quota, else None."""
    q = _email_quota()
    if q is None or count <= q["remaining"]:
        return None
    return jsonify({"error": f"That is {count} emails but only {q['remaining']} are left of this month's quota "
                             f"({q['used']} sent of {q['limit']}" + (f", {q['reserve']} kept in reserve" if q["reserve"] else "") +
                             f"). Narrow the audience, or wait until {q['resets_at'][:10]}.",
                    "quota": q}), 409


def _start_mass_email_job(subject: str, html: str, audience: dict, log_comms: bool):
    if not _email_configured():
        # Otherwise a job would be created and then fail for every single recipient.
        return jsonify({"error": "Email sending is not configured (SMTP_USERNAME / SMTP_PASSWORD / SENDGRID_FROM_EMAIL)."}), 503
    running = MassEmailJob.query.filter(MassEmailJob.status.in_(("running", "cancelling"))).all()
    for j in running:
        if not _mass_email_job_dict(j)["interrupted"]:
            return jsonify({"error": "Another mass email is still being sent -- wait for it to finish."}), 409
    try:
        resolved = _resolve_audience_with_blocks(audience, require_block_in=(subject, html))
    except MassEmailAudienceError as exc:
        return jsonify({"error": str(exc)}), exc.status
    recipients = resolved["recipients"]
    if not recipients:
        return jsonify({"error": "No one matches those criteria."}), 400
    if len(recipients) > _MASS_EMAIL_MAX_RECIPIENTS:
        return jsonify({"error": f"That is {len(recipients)} recipients; the limit is {_MASS_EMAIL_MAX_RECIPIENTS} per send. Narrow the criteria."}), 400
    refused = _quota_refusal(len(recipients))
    if refused:
        return refused
    unknown = _unknown_merge_fields(subject, html)
    if unknown:
        return jsonify({"error": "Unknown merge field(s): " + ", ".join("{{" + u + "}}" for u in unknown)}), 400

    admin = User.query.get(session.get("user_id"))
    job = MassEmailJob(created_by_user_id=session.get("user_id"), created_by_name=(admin.name or admin.email) if admin else None,
                       subject=subject, message_html=html, audience_json=json.dumps(audience), log_comms=log_comms,
                       status="running", total=len(recipients), heartbeat_at=datetime.now(timezone.utc).replace(tzinfo=None))
    db.session.add(job)
    db.session.flush()
    for r in recipients:
        db.session.add(MassEmailRecipient(
            job_id=job.id, email=r["email"], name=r["name"], first_name=r["first_name"],
            org_title=r["orgs"][0][1] if r["orgs"] else "", orgs_json=json.dumps(r["orgs"]), pools=",".join(r["pools"]),
            block_html=r.get("block_html") or None))
    db.session.commit()
    threading.Thread(target=_run_mass_email_job, args=(job.id,), daemon=True).start()
    return jsonify({"ok": True, "job_id": job.id, "total": len(recipients)})


@app.route("/api/admin/mass-email/options", methods=["GET"])
def admin_mass_email_options():
    err = _require_admin()
    if err:
        return err
    orgs = sorted(({"slug": slug, "title": title} for slug, title in _org_title_by_slug().items()), key=lambda o: o["title"].lower())
    extra = _discovered_capacity_roles()
    return jsonify({"pools": list(_MASS_EMAIL_POOLS), "roles": list(_MASS_EMAIL_ROLES) + sorted(extra), "role_labels": extra, "role_groups": _roles_by_pool(extra),
                    "categories": list(ORG_CATEGORIES),
                    "quality": list(_MASS_EMAIL_QUALITY), "merge_fields": list(_MASS_EMAIL_MERGE_FIELDS),
                    "max_recipients": _MASS_EMAIL_MAX_RECIPIENTS, "orgs": orgs})


@app.route("/api/admin/mass-email/audience", methods=["POST"])
@limiter.limit("120 per hour")
def admin_mass_email_audience():
    """Preview: how many people the pools + criteria select (deduplicated), a sample, and what was left out and why."""
    err = _require_admin()
    if err:
        return err
    body = _decode_payload()
    try:
        resolved = _resolve_audience_with_blocks({"pools": body.get("pools"), "criteria": body.get("criteria"), "org_blocks": body.get("org_blocks")})
    except MassEmailAudienceError as exc:
        return jsonify({"error": str(exc)}), exc.status
    recs = resolved["recipients"]
    row = lambda r: {"email": r["email"], "name": r["name"], "organization": r["orgs"][0][1] if r["orgs"] else "",
                     "organizations": [t for _slug, t in r["orgs"]], "pools": r["pools"], "roles": r["roles"]}
    out = {"total": len(recs), "diagnostics": resolved["diagnostics"], "max_recipients": _MASS_EMAIL_MAX_RECIPIENTS,
           "quota": _email_quota(), "sample": [row(r) for r in recs[:20]]}
    if body.get("full"):                     # the whole list, for the panel's searchable "view all" (never more than the audience itself)
        out["recipients"] = [row(r) for r in recs]
    return jsonify(out)


@app.route("/api/admin/mass-email/test", methods=["POST"])
@limiter.limit("20 per hour")
def admin_mass_email_test():
    """Sends the message, merge fields filled from the first selected person (or a made-up one), to the ADMIN's own
    address only, with [TEST] in the subject."""
    err = _require_admin()
    if err:
        return err
    body = _decode_payload()
    subject = (body.get("subject") or "").strip()
    html = (body.get("message") or "").strip()
    if not subject or not re.sub("<[^<]+?>", "", html).strip():
        return jsonify({"error": "Subject and message are required"}), 400
    unknown = _unknown_merge_fields(subject, html)
    if unknown:
        return jsonify({"error": "Unknown merge field(s): " + ", ".join("{{" + u + "}}" for u in unknown)}), 400
    sample = {"name": "Maria Papadopoulou", "first_name": "Maria", "orgs": [("", "Example Organization")]}
    audience = body.get("audience")
    if isinstance(audience, dict):
        try:
            recs = _resolve_audience_with_blocks(audience, require_block_in=(subject, html))["recipients"]
            sample = recs[0] if recs else sample
        except MassEmailAudienceError as exc:
            if "org_block" in str(exc):          # the per-organization text and the message disagree: say so
                return jsonify({"error": str(exc)}), exc.status
    me = User.query.get(session.get("user_id"))
    if not me or not me.email:
        return jsonify({"error": "Your account has no email address"}), 400
    values = _merge_values_for(sample)
    try:
        send_email(me.email, "[TEST] " + _render_mass_email(subject, values, escape=False), _render_mass_email(html, values))
    except Exception as exc:
        return jsonify({"error": str(exc)}), 502
    return jsonify({"ok": True, "sent_to": me.email, "rendered_for": values})


@app.route("/api/admin/mass-email/jobs/latest", methods=["GET"])
def admin_mass_email_job_latest():
    """The most recent audience send (or null), so the panel can show its progress again after a page reload."""
    err = _require_admin()
    if err:
        return err
    job = MassEmailJob.query.order_by(MassEmailJob.id.desc()).first()
    return jsonify(_mass_email_job_dict(job, with_failures=True) if job else None)


@app.route("/api/admin/mass-email/jobs/<int:job_id>", methods=["GET"])
def admin_mass_email_job(job_id):
    err = _require_admin()
    if err:
        return err
    job = MassEmailJob.query.get_or_404(job_id)
    return jsonify(_mass_email_job_dict(job, with_failures=True))


@app.route("/api/admin/mass-email/jobs/<int:job_id>/cancel", methods=["POST"])
def admin_mass_email_job_cancel(job_id):
    err = _require_admin()
    if err:
        return err
    job = MassEmailJob.query.get_or_404(job_id)
    if job.status == "running":
        job.status = "cancelling"
        db.session.commit()
    return jsonify(_mass_email_job_dict(job))


@app.route("/api/admin/mass-email/jobs/<int:job_id>/resume", methods=["POST"])
def admin_mass_email_job_resume(job_id):
    """Continues a send that was killed (deploy, reboot) or cancelled: only its still-pending recipients are sent."""
    err = _require_admin()
    if err:
        return err
    job = MassEmailJob.query.get_or_404(job_id)
    d = _mass_email_job_dict(job)
    if job.status == "done" or d["pending"] == 0:
        return jsonify({"error": "Nothing left to send."}), 400
    if job.status == "running" and not d["interrupted"]:
        return jsonify({"error": "This send is still running."}), 409
    refused = _quota_refusal(d["pending"])
    if refused:
        return refused
    job.status = "running"
    job.heartbeat_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.session.commit()
    threading.Thread(target=_run_mass_email_job, args=(job.id,), daemon=True).start()
    return jsonify(_mass_email_job_dict(job))


@app.route("/api/admin/mass-email", methods=["POST"])
@limiter.limit("5 per hour")
def admin_mass_email():
    """Send an announcement to some or all dashboard users. Sent one at a time
    (this user base is small) so one bad address doesn't fail the whole batch."""
    err = _require_admin()
    if err:
        return err
    body = _decode_payload()
    subject = (body.get("subject") or "").strip()
    html = (body.get("message") or "").strip()  # rich-text HTML from the admin panel's Quill editor
    user_ids = body.get("user_ids")
    if not subject or not re.sub("<[^<]+?>", "", html).strip():
        return jsonify({"error": "Subject and message are required"}), 400
    if isinstance(body.get("audience"), dict):
        # By audience (pools + criteria): resolved once, stored, and sent in the background -- see _start_mass_email_job.
        return _start_mass_email_job(subject, html, body["audience"], bool(body.get("log_comms")))
    if not isinstance(user_ids, list) or not user_ids:
        return jsonify({"error": "Select at least one recipient"}), 400

    recipients = User.query.filter(User.id.in_(user_ids)).all()
    if not recipients:
        return jsonify({"error": "No matching recipients"}), 400
    refused = _quota_refusal(len(recipients))
    if refused:
        return refused

    sent, failed = 0, []
    for u in recipients:
        try:
            send_email(u.email, subject, html)
            sent += 1
        except Exception as exc:
            failed.append({"email": u.email, "error": str(exc)})

    admin = User.query.get(session.get("user_id"))
    db.session.add(MassEmailLog(
        sent_by_user_id=session.get("user_id"),
        sent_by_name=(admin.name or admin.email) if admin else None,
        subject=subject,
        message_html=html,
        recipient_count=len(recipients),
        success_count=sent,
        failed_emails=",".join(f["email"] for f in failed) or None,
    ))
    db.session.commit()

    return jsonify({"ok": True, "sent": sent, "failed": failed})


@app.route("/api/admin/mass-email/history", methods=["GET"])
def admin_mass_email_history():
    err = _require_admin()
    if err:
        return err
    logs = MassEmailLog.query.order_by(MassEmailLog.sent_at.desc()).all()
    return jsonify([l.to_dict() for l in logs])


@app.route("/api/admin/excluded-emails", methods=["GET", "POST"])
def admin_excluded_emails():
    err = _require_superadmin()
    if err:
        return err
    if freq.method == "POST":
        body = _decode_payload()
        value = (body.get("value") or "").strip().lower()
        if not value or "." not in value.rsplit("@", 1)[-1]:
            return jsonify({"error": "Enter a full address (user@domain.tld) or a bare domain (domain.tld)"}), 400
        if not ExcludedEmailAddress.query.filter_by(value=value).first():
            db.session.add(ExcludedEmailAddress(value=value))
            db.session.commit()
        return jsonify({"ok": True}), 201
    rows = ExcludedEmailAddress.query.order_by(ExcludedEmailAddress.value).all()
    return jsonify([r.to_dict() for r in rows])


@app.route("/api/admin/excluded-emails/<int:excl_id>/delete", methods=["POST"])
def admin_excluded_email_delete(excl_id):
    err = _require_superadmin()
    if err:
        return err
    row = ExcludedEmailAddress.query.get_or_404(excl_id)
    db.session.delete(row)
    db.session.commit()
    return jsonify({"ok": True})


@app.route("/api/admin/listen-addresses", methods=["GET", "POST"])
def admin_listen_addresses():
    err = _require_superadmin()
    if err:
        return err
    if freq.method == "POST":
        body = _decode_payload()
        value = (body.get("value") or "").strip().lower()
        if not value or "." not in value.rsplit("@", 1)[-1]:
            return jsonify({"error": "Enter a full address (user@domain.tld) or a bare domain (domain.tld)"}), 400
        if not InboundListenAddress.query.filter_by(value=value).first():
            db.session.add(InboundListenAddress(value=value))
            db.session.commit()
        return jsonify({"ok": True}), 201
    rows = InboundListenAddress.query.order_by(InboundListenAddress.value).all()
    return jsonify([r.to_dict() for r in rows])


@app.route("/api/admin/listen-addresses/<int:listen_id>/delete", methods=["POST"])
def admin_listen_address_delete(listen_id):
    err = _require_superadmin()
    if err:
        return err
    row = InboundListenAddress.query.get_or_404(listen_id)
    db.session.delete(row)
    db.session.commit()
    return jsonify({"ok": True})


if __name__ == "__main__":
    app.run(debug=True, use_reloader=True)
# deploy-restart marker (auth system live)
