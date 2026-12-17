import json
from datetime import datetime, timezone
from flask_sqlalchemy import SQLAlchemy

db = SQLAlchemy()


class HealthCheck(db.Model):
    __tablename__ = "health_checks"

    id               = db.Column(db.Integer, primary_key=True)
    timestamp        = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None), index=True)
    endpoint_name    = db.Column(db.String(100), nullable=False)
    endpoint_url     = db.Column(db.String(300))
    response_time_ms = db.Column(db.Float)
    status_code      = db.Column(db.Integer)
    is_up            = db.Column(db.Boolean, nullable=False)
    error_message    = db.Column(db.String(500))

    def to_dict(self):
        return {
            "id":               self.id,
            "timestamp":        self.timestamp.isoformat(),
            "endpoint_name":    self.endpoint_name,
            "endpoint_url":     self.endpoint_url,
            "response_time_ms": self.response_time_ms,
            "status_code":      self.status_code,
            "is_up":            self.is_up,
            "error_message":    self.error_message,
        }


class PortalSnapshot(db.Model):
    __tablename__ = "portal_snapshots"

    id                  = db.Column(db.Integer, primary_key=True)
    timestamp           = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None), index=True)
    total_datasets      = db.Column(db.Integer)
    total_organizations = db.Column(db.Integer)
    total_resources     = db.Column(db.Integer)
    total_services      = db.Column(db.Integer)

    def to_dict(self):
        return {
            "timestamp":           self.timestamp.isoformat(),
            "total_datasets":      self.total_datasets,
            "total_organizations": self.total_organizations,
            "total_resources":     self.total_resources,
            "total_services":      self.total_services,
        }


class DatasetGrowthCache(db.Model):
    """Persists the last computed weekly dataset-growth series (see app._do_refresh_dataset_growth)
    so a fresh process/restart can serve it immediately instead of re-paginating CKAN from scratch."""
    __tablename__ = "dataset_growth_cache"

    id         = db.Column(db.Integer, primary_key=True)
    weeks_json = db.Column(db.Text, nullable=False)
    fetched_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))

    def weeks(self):
        return json.loads(self.weeks_json)


class OrgsCache(db.Model):
    """Persists the last computed organizations list (with last_updated dates, see
    app._do_refresh_orgs) so a fresh process/restart can serve it immediately instead
    of re-paginating CKAN's full package list from scratch."""
    __tablename__ = "orgs_cache"

    id         = db.Column(db.Integer, primary_key=True)
    data_json  = db.Column(db.Text, nullable=False)
    fetched_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))

    def data(self):
        return json.loads(self.data_json)


class GeoDatasetsCache(db.Model):
    """Persists the last computed per-organization geospatial-dataset locations
    (see app._do_refresh_geo_datasets) so a fresh process/restart can serve the
    map immediately instead of re-querying CKAN for every organization."""
    __tablename__ = "geo_datasets_cache"

    id         = db.Column(db.Integer, primary_key=True)
    data_json  = db.Column(db.Text, nullable=False)
    fetched_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))

    def data(self):
        return json.loads(self.data_json)


class HvdCheckCache(db.Model):
    """Persists the last completed HVD SHACL compliance check result (see
    app._do_run_hvd_check) so it survives a process restart and doesn't need
    re-running (~1,105 datasets, several minutes) just to view it again."""
    __tablename__ = "hvd_check_cache"

    id         = db.Column(db.Integer, primary_key=True)
    data_json  = db.Column(db.Text, nullable=False)
    fetched_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))

    def data(self):
        return json.loads(self.data_json)


class HvdCheckStatus(db.Model):
    """Singleton row (id=1) holding the *live* status of an HVD check run
    in progress -- running/total/completed/cancel_requested/error. Gunicorn
    runs multiple worker processes, each with its own memory, so an
    in-memory dict here would let different requests (and different browser
    refreshes) see different, inconsistent progress depending on which
    worker happened to handle them. This table is the single shared source
    of truth every worker reads and writes instead."""
    __tablename__ = "hvd_check_status"

    id               = db.Column(db.Integer, primary_key=True)
    running          = db.Column(db.Boolean, nullable=False, default=False)
    started_at       = db.Column(db.String(64))
    total            = db.Column(db.Integer, default=0)
    completed        = db.Column(db.Integer, default=0)
    cancel_requested = db.Column(db.Boolean, nullable=False, default=False)
    error            = db.Column(db.Text)
    updated_at       = db.Column(db.DateTime)  # heartbeat, bumped on every progress update while running


class HvdDatasetCheckCache(db.Model):
    """Per-dataset cache for the HVD SHACL check, keyed by CKAN's own
    metadata_modified timestamp. A run only re-fetches and re-validates a
    dataset's RDF when it's new, previously failed, or its metadata_modified
    has actually changed since the last successful check -- everything else
    is served from here instead of hitting data.gov.gr again."""
    __tablename__ = "hvd_dataset_check_cache"

    name              = db.Column(db.String(300), primary_key=True)
    metadata_modified = db.Column(db.String(64))
    result_json       = db.Column(db.Text)  # last successful _hvd_check_one() result; None if never succeeded
    checked_at        = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    # CKAN org slug (matches OrgsCache's "name" field), kept in sync with the
    # dataset's *current* org on every check run -- not just re-derived when
    # the dataset itself gets re-checked -- so org-level rollups (app._do_
    # build_org_snapshots) stay accurate across org renames/transfers without
    # needing a full re-check. Nullable: rows written before this column
    # existed backfill on the next scheduled check run for their check type.
    org_slug          = db.Column(db.String(200), index=True)
    # CKAN package type of the row ('dataset' / 'data-service'; 'unlisted' = not in the check's current listing, e.g. a
    # decision or a package that lost its HVD tag). NULL = not stamped yet, counted as a dataset. Org rollups count datasets only.
    pkg_type          = db.Column(db.String(30))

    def result(self):
        return json.loads(self.result_json) if self.result_json else None


class DcatApCheckCache(db.Model):
    """Persists the last completed DCAT-AP + MDR-vocabulary SHACL compliance
    check result (see app._do_run_dcat_check) -- same purpose as
    HvdCheckCache, for the check that covers every dataset on the portal
    rather than just the HVD-tagged subset."""
    __tablename__ = "dcat_ap_check_cache"

    id         = db.Column(db.Integer, primary_key=True)
    data_json  = db.Column(db.Text, nullable=False)
    fetched_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))

    def data(self):
        return json.loads(self.data_json)


class DcatApCheckStatus(db.Model):
    """Singleton row (id=1) holding the live status of a DCAT-AP check run --
    same DB-backed-status reasoning as HvdCheckStatus (shared across gunicorn
    worker processes)."""
    __tablename__ = "dcat_ap_check_status"

    id               = db.Column(db.Integer, primary_key=True)
    running          = db.Column(db.Boolean, nullable=False, default=False)
    started_at       = db.Column(db.String(64))
    total            = db.Column(db.Integer, default=0)
    completed        = db.Column(db.Integer, default=0)
    cancel_requested = db.Column(db.Boolean, nullable=False, default=False)
    error            = db.Column(db.Text)
    updated_at       = db.Column(db.DateTime)


class DcatApDatasetCheckCache(db.Model):
    """Per-dataset cache for the DCAT-AP check, keyed by CKAN's own
    metadata_modified timestamp -- same incremental-recheck reasoning as
    HvdDatasetCheckCache, just covering every dataset instead of only the
    HVD-tagged ones (~22,000+ rows rather than ~1,100)."""
    __tablename__ = "dcat_ap_dataset_check_cache"

    name              = db.Column(db.String(300), primary_key=True)
    metadata_modified = db.Column(db.String(64))
    result_json       = db.Column(db.Text)
    checked_at        = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    org_slug          = db.Column(db.String(200), index=True)  # see HvdDatasetCheckCache.org_slug
    # CKAN package type of the row ('dataset' / 'data-service'; 'unlisted' = not in the check's current listing, e.g. a
    # decision or a package that lost its HVD tag). NULL = not stamped yet, counted as a dataset. Org rollups count datasets only.
    pkg_type          = db.Column(db.String(30))

    def result(self):
        return json.loads(self.result_json) if self.result_json else None


class GeoDcatCheckCache(db.Model):
    """Persists the last completed GeoDCAT-AP SHACL compliance check result
    (see app._do_run_geodcat_check) -- same purpose as DcatApCheckCache, for
    the check scoped to geospatial-tagged datasets only."""
    __tablename__ = "geodcat_check_cache"

    id         = db.Column(db.Integer, primary_key=True)
    data_json  = db.Column(db.Text, nullable=False)
    fetched_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))

    def data(self):
        return json.loads(self.data_json)


class GeoDcatCheckStatus(db.Model):
    """Singleton row (id=1) holding the live status of a GeoDCAT-AP check
    run -- same DB-backed-status reasoning as HvdCheckStatus."""
    __tablename__ = "geodcat_check_status"

    id               = db.Column(db.Integer, primary_key=True)
    running          = db.Column(db.Boolean, nullable=False, default=False)
    started_at       = db.Column(db.String(64))
    total            = db.Column(db.Integer, default=0)
    completed        = db.Column(db.Integer, default=0)
    cancel_requested = db.Column(db.Boolean, nullable=False, default=False)
    error            = db.Column(db.Text)
    updated_at       = db.Column(db.DateTime)


class GeoDcatDatasetCheckCache(db.Model):
    """Per-dataset cache for the GeoDCAT-AP check, keyed by CKAN's own
    metadata_modified timestamp -- same incremental-recheck reasoning as
    HvdDatasetCheckCache, scoped to geospatial-tagged datasets."""
    __tablename__ = "geodcat_dataset_check_cache"

    name              = db.Column(db.String(300), primary_key=True)
    metadata_modified = db.Column(db.String(64))
    result_json       = db.Column(db.Text)
    checked_at        = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    org_slug          = db.Column(db.String(200), index=True)  # see HvdDatasetCheckCache.org_slug
    # CKAN package type of the row ('dataset' / 'data-service'; 'unlisted' = not in the check's current listing, e.g. a
    # decision or a package that lost its HVD tag). NULL = not stamped yet, counted as a dataset. Org rollups count datasets only.
    pkg_type          = db.Column(db.String(30))

    def result(self):
        return json.loads(self.result_json) if self.result_json else None


class MqaCache(db.Model):
    """Persists the last fetched data.europa.eu Metadata Quality Assessment
    (MQA) score for data.gov.gr's catalogue -- a periodic external API pull
    (see app._do_refresh_mqa), not something computed locally like the SHACL
    checks above."""
    __tablename__ = "mqa_cache"

    id         = db.Column(db.Integer, primary_key=True)
    data_json  = db.Column(db.Text, nullable=False)
    fetched_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))

    def data(self):
        return json.loads(self.data_json)


ORG_CATEGORIES = ("ministry", "municipality", "region", "decentralized_admin", "national_authority", "university", "company", "other")


class OrgClassification(db.Model):
    """One row per CKAN org (keyed by its CKAN slug, matching OrgsCache's
    "name" field), classifying it into a peer group for org-analytics
    comparisons (see app._classify_org / app._do_classify_orgs). heuristic_
    category is kept separate from the effective category so re-running the
    keyword classifier never clobbers a manual superadmin override -- it's
    only informational once is_override is set, shown side-by-side in the
    admin UI as "heuristic says X, overridden to Y"."""
    __tablename__ = "org_classifications"

    org_slug              = db.Column(db.String(200), primary_key=True)
    org_title             = db.Column(db.String(300))  # denormalized, for the admin override UI
    category              = db.Column(db.String(30), nullable=False)  # effective category, one of ORG_CATEGORIES
    heuristic_category     = db.Column(db.String(30))  # what _classify_org currently computes, independent of any override
    publisher_type         = db.Column(db.String(200))  # the org's own `publishertype` in CKAN (an ADMS publisher-type IRI), when it has one
    is_override            = db.Column(db.Boolean, nullable=False, default=False)
    overridden_by_user_id  = db.Column(db.Integer)  # plain column, no FK -- same reasoning as MassEmailLog.sent_by_user_id
    overridden_at          = db.Column(db.DateTime)
    classified_at          = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))

    def to_dict(self):
        return {
            "org_slug":          self.org_slug,
            "org_title":         self.org_title or self.org_slug,
            "category":          self.category,
            "heuristic_category": self.heuristic_category,
            "publisher_type":    self.publisher_type,
            "is_override":       self.is_override,
            "overridden_at":     self.overridden_at.isoformat() if self.overridden_at else None,
            "classified_at":     self.classified_at.isoformat() if self.classified_at else None,
        }


class MqaSnapshot(db.Model):
    """Append-only history of data.europa.eu's MQA score for the catalogue, one row per
    distinct published score (see app._record_mqa_snapshot) -- MqaCache keeps only the
    latest value, so without this there is nothing to compare a new score against.
    Overall score and max are data.europa.eu's own; dimensions_json holds this app's
    weighted metric coverage per dimension (app._normalize_mqa), not an official score."""
    __tablename__ = "mqa_snapshots"

    id              = db.Column(db.Integer, primary_key=True)
    recorded_at     = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None), index=True)
    score_date      = db.Column(db.String(16))   # the date data.europa.eu stamped on the score
    score           = db.Column(db.Float)
    max_score       = db.Column(db.Float)
    counts_json     = db.Column(db.Text)
    dimensions_json = db.Column(db.Text)

    def to_dict(self):
        return {
            "recorded_at": self.recorded_at.isoformat() if self.recorded_at else None,
            "score_date":  self.score_date,
            "score":       self.score,
            "max_score":   self.max_score,
            "percentage":  round(100 * self.score / self.max_score, 1) if self.score is not None and self.max_score else None,
            "counts":      json.loads(self.counts_json) if self.counts_json else {},
            "dimensions":  json.loads(self.dimensions_json) if self.dimensions_json else {},
        }


class MqaViolationSummary(db.Model):
    """What data.europa.eu's MQA reports as DCAT-AP (SHACL) violations for our catalogue,
    boiled down to counts: their endpoint lists every single violation (~160k rows, ~70 MB),
    so app._fetch_mqa_violation_summary pulls it in the background and keeps only per-property
    totals plus a violation count per dataset. Compared with our own DCAT-AP check on the MQA
    tab. One row per fetch; only the latest few are kept."""
    __tablename__ = "mqa_violation_summaries"

    id               = db.Column(db.Integer, primary_key=True)
    fetched_at       = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None), index=True)
    score_date       = db.Column(db.String(16))   # the MQA score date current when this was fetched
    total_violations = db.Column(db.Integer)
    data_json        = db.Column(db.Text, nullable=False)

    def data(self):
        return json.loads(self.data_json)


class OrgSnapshot(db.Model):
    """Append-only time series, one row per org per background-loop run (see
    app._do_build_org_snapshots) -- mirrors PortalSnapshot's shape rather
    than a singleton cache, since the whole point is a queryable history for
    per-org trend charts. org_category is denormalized from OrgClassification
    at snapshot time so past history isn't silently rewritten if an org's
    classification changes later. A check's *_checked count can be 0 (org has
    no datasets of that check's scope yet, e.g. no geospatial datasets) --
    the corresponding *_pass_rate is left null rather than a misleading 0."""
    __tablename__ = "org_snapshots"

    id             = db.Column(db.Integer, primary_key=True)
    computed_at    = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None), index=True)
    org_slug       = db.Column(db.String(200), nullable=False, index=True)
    org_title      = db.Column(db.String(300))
    org_category   = db.Column(db.String(30))
    dataset_count  = db.Column(db.Integer, nullable=False, default=0)

    hvd_checked    = db.Column(db.Integer, nullable=False, default=0)
    hvd_conforms   = db.Column(db.Integer, nullable=False, default=0)
    hvd_pass_rate  = db.Column(db.Float)

    dcat_checked   = db.Column(db.Integer, nullable=False, default=0)
    dcat_conforms  = db.Column(db.Integer, nullable=False, default=0)
    dcat_pass_rate = db.Column(db.Float)

    geodcat_checked    = db.Column(db.Integer, nullable=False, default=0)
    geodcat_conforms   = db.Column(db.Integer, nullable=False, default=0)
    geodcat_pass_rate  = db.Column(db.Float)

    # The same three checks for the organization's DATA SERVICES, kept apart from the dataset figures above (never blended: a few
    # services would otherwise move, or hide in, an organization's dataset rate). Added 2026-11-12, so older rows read 0 / 0.
    hvd_services_checked      = db.Column(db.Integer, nullable=False, default=0)
    hvd_services_conforms     = db.Column(db.Integer, nullable=False, default=0)
    dcat_services_checked     = db.Column(db.Integer, nullable=False, default=0)
    dcat_services_conforms    = db.Column(db.Integer, nullable=False, default=0)
    geodcat_services_checked  = db.Column(db.Integer, nullable=False, default=0)
    geodcat_services_conforms = db.Column(db.Integer, nullable=False, default=0)

    __table_args__ = (db.Index("ix_org_snapshots_org_slug_computed_at", "org_slug", "computed_at"),)

    def to_dict(self):
        return {
            "computed_at":   self.computed_at.isoformat() if self.computed_at else None,
            "org_slug":      self.org_slug,
            "org_title":     self.org_title or self.org_slug,
            "org_category":  self.org_category,
            "dataset_count": self.dataset_count,
            "hvd":     {"checked": self.hvd_checked, "conforms": self.hvd_conforms, "pass_rate": self.hvd_pass_rate},
            "dcat":    {"checked": self.dcat_checked, "conforms": self.dcat_conforms, "pass_rate": self.dcat_pass_rate},
            "geodcat": {"checked": self.geodcat_checked, "conforms": self.geodcat_conforms, "pass_rate": self.geodcat_pass_rate},
            "services": {k: {"checked": getattr(self, f"{k}_services_checked") or 0, "conforms": getattr(self, f"{k}_services_conforms") or 0}
                         for k in ("hvd", "dcat", "geodcat")},
        }


class User(db.Model):
    __tablename__ = "users"

    id            = db.Column(db.Integer, primary_key=True)
    email         = db.Column(db.String(255), unique=True, nullable=False, index=True)
    name          = db.Column(db.String(255))
    password_hash = db.Column(db.String(255))  # null until the invite/reset link is used
    is_admin      = db.Column(db.Boolean, nullable=False, default=False)
    is_superadmin = db.Column(db.Boolean, nullable=False, default=False)
    created_at    = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    last_login_at = db.Column(db.DateTime)
    last_active_at = db.Column(db.DateTime)  # updated (throttled) on any authenticated request
    allowed_tabs  = db.Column(db.Text)  # comma-separated tab keys; NULL/empty = unrestricted (all tabs)
    ckan_sub      = db.Column(db.String(80), unique=True, index=True)  # Keycloak subject, set on first Keycloak login
    # An org admin who signed in through Keycloak: sees ONLY the stats of the CKAN
    # organizations in ckan_orgs (JSON list of org slugs, refreshed from CKAN at every
    # Keycloak login) and nothing else -- enforced server-side, see _org_scope_route_ok.
    org_scoped    = db.Column(db.Boolean, nullable=False, default=False)
    ckan_orgs     = db.Column(db.Text)
    # True when a superadmin chose the organizations by hand (POST /api/users/<id>/scope): the Keycloak login must then
    # NOT overwrite ckan_orgs with CKAN's own list, or the admin's choice would vanish at the user's next sign-in.
    scope_manual  = db.Column(db.Boolean, nullable=False, default=False)

    reset_tokens = db.relationship(
        "PasswordResetToken", backref="user", cascade="all, delete-orphan",
    )

    def to_dict(self):
        return {
            "id":            self.id,
            "email":         self.email,
            "name":          self.name or self.email,
            "is_admin":      self.is_admin,
            "is_superadmin": self.is_superadmin,
            "has_password":  bool(self.password_hash),
            "has_passkey":   bool(self.webauthn_credentials),
            "created_at":    self.created_at.isoformat() if self.created_at else None,
            "last_login_at": self.last_login_at.isoformat() if self.last_login_at else None,
            "last_active_at": self.last_active_at.isoformat() if self.last_active_at else None,
            "allowed_tabs":  self.allowed_tabs.split(",") if self.allowed_tabs else None,
            "org_scoped":    bool(self.org_scoped),
            "ckan_orgs":     json.loads(self.ckan_orgs) if self.ckan_orgs else [],
            "scope_manual":  bool(self.scope_manual),
        }


class PasswordResetToken(db.Model):
    """Single-use, time-limited token backing both the invite and forgot-password flows."""
    __tablename__ = "password_reset_tokens"

    id         = db.Column(db.Integer, primary_key=True)
    user_id    = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    token      = db.Column(db.String(64), unique=True, nullable=False, index=True)
    expires_at = db.Column(db.DateTime, nullable=False)
    used_at    = db.Column(db.DateTime)


class WebAuthnCredential(db.Model):
    """A passkey (WebAuthn/FIDO2 discoverable credential) bound to a user account."""
    __tablename__ = "webauthn_credentials"

    id            = db.Column(db.Integer, primary_key=True)
    user_id       = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    credential_id = db.Column(db.String(255), unique=True, nullable=False, index=True)  # base64url text, as sent by the browser
    public_key    = db.Column(db.LargeBinary, nullable=False)  # raw COSE-encoded public key bytes
    sign_count    = db.Column(db.Integer, nullable=False, default=0)
    transports    = db.Column(db.String(100))  # comma-joined, e.g. "internal,hybrid" -- UI hint only
    nickname      = db.Column(db.String(100), nullable=False)
    created_at    = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    last_used_at  = db.Column(db.DateTime)

    user = db.relationship("User", backref=db.backref("webauthn_credentials", cascade="all, delete-orphan"))

    def to_dict(self):
        return {
            "id":           self.id,
            "nickname":     self.nickname,
            "created_at":   self.created_at.isoformat() if self.created_at else None,
            "last_used_at": self.last_used_at.isoformat() if self.last_used_at else None,
        }


class ApiToken(db.Model):
    """A personal access token for calling the API without a browser session
    (Authorization: Bearer <raw token>) -- see require_login() in app.py.
    Carries exactly the permissions of the user who created it (their own
    is_admin/allowed_tabs), never a separately scoped subset. Only token_hash
    is stored; the raw value is shown once at creation and never again."""
    __tablename__ = "api_tokens"

    id           = db.Column(db.Integer, primary_key=True)
    user_id      = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    token_hash   = db.Column(db.String(64), unique=True, nullable=False, index=True)  # sha256 hex digest
    label        = db.Column(db.String(100), nullable=False)
    created_at   = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    last_used_at = db.Column(db.DateTime)
    revoked_at   = db.Column(db.DateTime)

    user = db.relationship("User", backref=db.backref("api_tokens", cascade="all, delete-orphan"))

    def to_dict(self):
        return {
            "id":           self.id,
            "label":        self.label,
            "created_at":   self.created_at.isoformat() if self.created_at else None,
            "last_used_at": self.last_used_at.isoformat() if self.last_used_at else None,
            "revoked":      self.revoked_at is not None,
        }


class MassEmailLog(db.Model):
    """A record of one admin-sent mass email, for the Mass Email tab's send history.
    sent_by_user_id is deliberately a plain column (no ForeignKey) -- deleting the
    sending admin's account later must not be blocked by, or cascade into, old logs."""
    __tablename__ = "mass_email_logs"

    id              = db.Column(db.Integer, primary_key=True)
    sent_by_user_id = db.Column(db.Integer)
    sent_by_name    = db.Column(db.String(255))
    subject         = db.Column(db.String(500), nullable=False)
    message_html    = db.Column(db.Text, nullable=False)
    recipient_count = db.Column(db.Integer, nullable=False, default=0)
    success_count   = db.Column(db.Integer, nullable=False, default=0)
    failed_emails   = db.Column(db.Text)  # comma-separated
    sent_at         = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))

    def to_dict(self):
        return {
            "id":              self.id,
            "sent_by_name":    self.sent_by_name,
            "subject":         self.subject,
            "message_html":    self.message_html,
            "recipient_count": self.recipient_count,
            "success_count":   self.success_count,
            "failed_emails":   self.failed_emails.split(",") if self.failed_emails else [],
            "sent_at":         self.sent_at.isoformat() if self.sent_at else None,
        }


class ScopedCheckJob(db.Model):
    """An organization admin's "check all my datasets" run (hvd / dcat / geodcat) -- the same validation as the nightly run, limited to
    their own organizations. State lives in the DB, not in a worker, because the status is polled from whichever web worker answers; a
    'running' job whose heartbeat is stale was killed (deploy) and no longer blocks a new one. user_id is a plain column, like MassEmailJob's."""
    __tablename__ = "scoped_check_jobs"

    id           = db.Column(db.Integer, primary_key=True)
    check_type   = db.Column(db.String(20), nullable=False, index=True)
    user_id      = db.Column(db.Integer)
    orgs_json    = db.Column(db.Text, nullable=False)       # the CKAN org slugs this run covers
    force        = db.Column(db.Boolean, nullable=False, default=False)
    status       = db.Column(db.String(20), nullable=False, default="running", index=True)   # running | done | error
    total        = db.Column(db.Integer, nullable=False, default=0)
    completed    = db.Column(db.Integer, nullable=False, default=0)
    failed       = db.Column(db.Integer, nullable=False, default=0)
    now_ok       = db.Column(db.Integer, nullable=False, default=0)    # datasets that ended with no findings
    error        = db.Column(db.Text)
    created_at   = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    heartbeat_at = db.Column(db.DateTime)
    finished_at  = db.Column(db.DateTime)


class MassEmailJob(db.Model):
    """One audience-based mass email (see app.admin_mass_email). The recipients are resolved ONCE, when the send is
    confirmed, and stored as MassEmailRecipient rows -- so what was previewed is exactly what is sent, the send runs in
    the background with a live count, and a send killed part-way (deploy, reboot) can be resumed: its unsent recipients
    are still 'pending'. created_by_user_id is a plain column (no ForeignKey), like MassEmailLog.sent_by_user_id."""
    __tablename__ = "mass_email_jobs"

    id                 = db.Column(db.Integer, primary_key=True)
    created_by_user_id = db.Column(db.Integer)
    created_by_name    = db.Column(db.String(255))
    subject            = db.Column(db.String(500), nullable=False)
    message_html       = db.Column(db.Text, nullable=False)
    audience_json      = db.Column(db.Text)            # the pools + criteria this was resolved from, for the record
    log_comms          = db.Column(db.Boolean, nullable=False, default=False)
    status             = db.Column(db.String(20), nullable=False, default="running", index=True)  # running | cancelling | cancelled | done
    total              = db.Column(db.Integer, nullable=False, default=0)
    created_at         = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    heartbeat_at       = db.Column(db.DateTime)          # touched after every recipient: a 'running' job whose heartbeat is stale was killed
    finished_at        = db.Column(db.DateTime)

    recipients = db.relationship("MassEmailRecipient", backref="job", cascade="all, delete-orphan", lazy="dynamic")


class MassEmailRecipient(db.Model):
    __tablename__ = "mass_email_recipients"

    id         = db.Column(db.Integer, primary_key=True)
    job_id     = db.Column(db.Integer, db.ForeignKey("mass_email_jobs.id"), nullable=False, index=True)
    email      = db.Column(db.String(255), nullable=False)
    name       = db.Column(db.String(255))
    first_name = db.Column(db.String(120))
    org_title  = db.Column(db.String(300))     # the first / primary organization, for {{organization}}
    orgs_json = db.Column(db.Text)            # [[slug, title], ...] every organization, for logging in Communications
    pools      = db.Column(db.String(60))      # contacts,members,users (comma-separated)
    block_html = db.Column(db.Text)            # this recipient's per-organization text for {{org_block}} (safe HTML, see app._org_blocks_html)
    status     = db.Column(db.String(12), nullable=False, default="pending", index=True)  # pending | sent | failed
    error      = db.Column(db.String(300))
    sent_at    = db.Column(db.DateTime)
    # What SendGrid reported AFTER accepting the mail (event webhook, see app.sendgrid_events_webhook): NULL = nothing heard,
    # else deferred | delivered | bounce | dropped | spamreport. `status` above is only "SendGrid accepted it".
    delivery        = db.Column(db.String(20), index=True)
    delivery_detail = db.Column(db.String(300))
    delivery_at     = db.Column(db.DateTime)


STALE_CASE_DAYS = 14  # an open case idle this many days is flagged as stale (treated as "No Response")


class Case(db.Model):
    __tablename__ = "cases"

    id         = db.Column(db.Integer, primary_key=True)
    org_name   = db.Column(db.String(200), nullable=False, index=True)
    org_title  = db.Column(db.String(200))
    org_codes  = db.Column(db.Text)  # JSON: [{code, label}, ...] -- a case can span more than one org
    subject    = db.Column(db.String(500), nullable=False)
    status     = db.Column(db.String(20), nullable=False, default="Open", index=True)  # Open | Closed
    deadline   = db.Column(db.String(10))  # ISO date; past this with no follow-up -> treated as No Response
    opened_at  = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    closed_at  = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None), index=True)

    communications = db.relationship(
        "Communication", backref="case", order_by="Communication.contact_date",
        cascade="all, delete-orphan",
    )

    @property
    def is_stale(self):
        entries = sorted(self.communications, key=lambda c: (c.contact_date, c.created_at))
        last_entry = entries[-1] if entries else None
        last_update = last_entry.contact_date if last_entry else None
        if self.status != "Open" or not last_entry:
            return False
        if last_entry.status == "No Response":
            return True  # the latest logged attempt itself went unanswered
        if self.deadline:
            try:
                return datetime.now(timezone.utc).date() > datetime.strptime(self.deadline, "%Y-%m-%d").date()
            except ValueError:
                return False
        # legacy case with no deadline set - fall back to the old idle-time rule
        try:
            idle_days = (datetime.now(timezone.utc).date() - datetime.strptime(last_update, "%Y-%m-%d").date()).days
            return idle_days >= STALE_CASE_DAYS
        except ValueError:
            return False

    def to_dict(self, include_communications=False):
        entries = sorted(self.communications, key=lambda c: (c.contact_date, c.created_at))
        last_entry = entries[-1] if entries else None
        orgs = []
        if self.org_codes:
            try:
                orgs = json.loads(self.org_codes)
            except Exception:
                pass
        if not orgs and self.org_name:
            orgs = [{"code": self.org_name, "label": self.org_title or self.org_name}]
        d = {
            "id":          self.id,
            "org_name":    self.org_name,
            "org_title":   self.org_title or self.org_name,
            "org_codes":   orgs,
            "subject":     self.subject,
            "status":      self.status,
            "deadline":    self.deadline,
            "opened_at":   self.opened_at.isoformat() if self.opened_at else None,
            "closed_at":   self.closed_at.isoformat() if self.closed_at else None,
            "entry_count": len(entries),
            "last_update": last_entry.contact_date if last_entry else None,
            "is_stale":    self.is_stale,
            "has_auto_entry": any(c.source == "email" for c in entries),
        }
        if include_communications:
            d["communications"] = [c.to_dict() for c in entries]
        return d


class Communication(db.Model):
    __tablename__ = "communications"

    id           = db.Column(db.Integer, primary_key=True)
    case_id      = db.Column(db.Integer, db.ForeignKey("cases.id"), index=True)
    created_at   = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None), index=True)
    contact_date = db.Column(db.String(10), nullable=False)   # ISO date YYYY-MM-DD
    org_name     = db.Column(db.String(200), nullable=False, index=True)  # slug or free text
    org_title    = db.Column(db.String(200))
    subject      = db.Column(db.String(500), nullable=False)
    status       = db.Column(db.String(50), nullable=False, default="Initial Contact")
    notes          = db.Column(db.Text)
    contact_person = db.Column(db.String(200))
    medium         = db.Column(db.String(50))
    source         = db.Column(db.String(20))  # None = logged manually; "email" = auto-captured from an inbound email
    direction      = db.Column(db.String(10))  # "Inbound" | "Outbound" -- who this specific entry was from, independent of status. Nullable: pre-existing rows are left unset rather than guessed.
    # The actual email-received timestamp (InboundEmail.received_at) for a
    # source="email" row -- created_at is when THIS Communication got
    # inserted, which for backfilled/older rows can differ from when the
    # email itself actually arrived. Only ever set for auto-captured rows;
    # a manual entry has no InboundEmail to pull this from, so the UI falls
    # back to created_at there.
    email_received_at = db.Column(db.DateTime)

    def to_dict(self):
        linked_contacts = [link.org_contact.to_dict() for link in self.contact_links if link.org_contact]
        return {
            "id":           self.id,
            "case_id":      self.case_id,
            "case_status":  self.case.status if self.case else None,
            "case_is_stale": self.case.is_stale if self.case else False,
            "created_at":   self.created_at.isoformat(),
            "email_received_at": self.email_received_at.isoformat() if self.email_received_at else None,
            "contact_date": self.contact_date,
            "org_name":     self.org_name,
            "org_title":    self.org_title or self.org_name,
            "subject":      self.subject,
            "status":       self.status,
            "notes":           self.notes or "",
            "contact_person":  self.contact_person or "",
            "contacts":        linked_contacts,  # real linked OrgContact(s) -- see CommunicationContact. Empty for rows that predate this/never got one.
            "medium":          self.medium or "",
            "source":          self.source or "",
            "direction":       self.direction or "",
        }


class CommunicationContact(db.Model):
    """Links a Communication to the real OrgContact(s) it credits. A
    Communication is scoped to one org/case (via case_id) but can genuinely
    involve more than one person from that org -- several people CC'd on
    the same email, for instance -- and the same contact can show up on
    more than one Communication over time, hence many-to-many rather than a
    single extra FK column on Communication.

    Communication.contact_person predates this table and stays as a frozen-
    at-creation-time display name for rows that never got a real link (nor
    ever will, retroactively) -- to_dict()'s "contacts" list is empty for
    those, and callers fall back to the plain contact_person string."""
    __tablename__ = "communication_contacts"

    id               = db.Column(db.Integer, primary_key=True)
    communication_id = db.Column(db.Integer, db.ForeignKey("communications.id"), nullable=False, index=True)
    org_contact_id   = db.Column(db.Integer, db.ForeignKey("org_contacts.id"), nullable=False, index=True)
    created_at       = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))

    communication = db.relationship("Communication", backref=db.backref("contact_links", cascade="all, delete-orphan"))
    org_contact   = db.relationship("OrgContact")

    __table_args__ = (db.UniqueConstraint("communication_id", "org_contact_id", name="uq_communication_contact"),)


class OrgContact(db.Model):
    __tablename__ = "org_contacts"

    id         = db.Column(db.Integer, primary_key=True)
    org_code   = db.Column(db.String(200), nullable=False, index=True)  # HRMS code
    org_label  = db.Column(db.String(300))
    first_name   = db.Column(db.String(100))
    last_name    = db.Column(db.String(100))
    position     = db.Column(db.Text)
    contact_type = db.Column(db.String(200))  # comma-separated: Org Administrator | Org Editor | Org Member | Data Governance Officer | Data Steward
    email        = db.Column(db.String(200))
    tel          = db.Column(db.String(50))
    mobile       = db.Column(db.String(50))
    org_codes    = db.Column(db.Text)  # JSON: [{code, label}, ...]
    created_at   = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))

    def to_dict(self):
        orgs = []
        if self.org_codes:
            try:
                orgs = json.loads(self.org_codes)
            except Exception:
                pass
        if not orgs and self.org_code:
            orgs = [{"code": self.org_code, "label": self.org_label or self.org_code}]
        return {
            "id":           self.id,
            "org_code":     self.org_code,
            "org_label":    self.org_label or "",
            "org_codes":    orgs,
            "first_name":   self.first_name or "",
            "last_name":    self.last_name or "",
            "position":     self.position or "",
            "contact_type": self.contact_type or "",
            "email":        self.email or "",
            "tel":          self.tel or "",
            "mobile":       self.mobile or "",
            "created_at":   self.created_at.isoformat() if self.created_at else None,
        }


class InboundEmail(db.Model):
    """A record of every email SendGrid's Inbound Parse handed to the webhook.

    On a confident contact match, this also produces a Communication, linked
    via communication_id -- attached to an existing Open case when one of the
    org's Open cases actually looks related (same subject, or the contact has
    already corresponded on it), otherwise a brand-new case is opened on the
    spot (see _resolve_case_for_contacts). Only genuine ambiguity still lands
    here with status 'pending_review' for a human to resolve by hand: an
    unknown sender (no_contact_match), a sender tied to more than one
    registered contact (multiple_contacts_match), or more than one of the
    org's Open cases looking equally related (multiple_open_cases) -- cases
    where guessing risks silently mis-filing a reply against the wrong one.
    """
    __tablename__ = "inbound_emails"

    id             = db.Column(db.Integer, primary_key=True)
    received_at    = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None), index=True)
    from_email     = db.Column(db.String(320))
    from_name      = db.Column(db.String(200))
    to_email       = db.Column(db.String(320))
    subject        = db.Column(db.String(500))
    body_text      = db.Column(db.Text)
    matched_contact_id = db.Column(db.Integer, db.ForeignKey("org_contacts.id"))
    matched_org_code   = db.Column(db.String(200))
    matched_org_label  = db.Column(db.String(300))
    # Every registered contact this email actually named, across every org
    # involved -- matched_contact_id/_org_code/_org_label above only ever
    # point at the first one, kept for the FK relationship and existing
    # single-contact call sites. This is the full list, so an email naming
    # contacts from more than one org (e.g. two orgs, neither with an Open
    # case) can still show all of them instead of just the first.
    matched_contact_ids = db.Column(db.Text)  # JSON list of OrgContact ids
    candidate_contact_ids = db.Column(db.Text)  # JSON list of OrgContact ids -- only set when reason == multiple_contacts_match
    detected_name  = db.Column(db.String(200))  # display-only hint: best-guess correspondent name/email found in a
    detected_email = db.Column(db.String(320))  # quoted thread when nothing resolved to a registered contact
    status         = db.Column(db.String(20), nullable=False, default="pending_review")  # attached | pending_review | dismissed
    # why pending/dismissed: no_contact_match | multiple_contacts_match | multiple_open_cases | communication_deleted |
    # processing_error | not_listening_address | duplicate_thread. no_open_case can still appear on old rows written
    # before _resolve_case_for_contacts started opening a new case instead of leaving this reason for a human -- new
    # processing never sets it anymore.
    reason         = db.Column(db.String(50))
    communication_id = db.Column(db.Integer, db.ForeignKey("communications.id"))
    revision_count = db.Column(db.Integer, nullable=False, default=1)  # bumped each time a re-forward of this same thread merges into this row instead of creating a new one -- see _find_mergeable_inbound

    matched_contact = db.relationship("OrgContact")
    communication   = db.relationship("Communication")

    def to_dict(self):
        candidate_contacts = []
        if self.candidate_contact_ids:
            try:
                ids = json.loads(self.candidate_contact_ids)
                rows = {c.id: c for c in OrgContact.query.filter(OrgContact.id.in_(ids)).all()}
                candidate_contacts = [rows[i].to_dict() for i in ids if i in rows]
            except Exception:
                pass
        matched_contacts = []
        if self.matched_contact_ids:
            try:
                ids = json.loads(self.matched_contact_ids)
                rows = {c.id: c for c in OrgContact.query.filter(OrgContact.id.in_(ids)).all()}
                matched_contacts = [rows[i].to_dict() for i in ids if i in rows]
            except Exception:
                pass
        # Every Communication this email actually produced -- catch-all-
        # contacts can create more than one (one per distinct org among its
        # matched contacts), not just the single primary one communication_id
        # points at for backward compatibility.
        all_comms = [link.communication.to_dict() for link in self.email_communications if link.communication]
        return {
            "id":             self.id,
            "received_at":    self.received_at.isoformat() if self.received_at else None,
            "from_email":     self.from_email or "",
            "from_name":      self.from_name or "",
            "to_email":       self.to_email or "",
            "subject":        self.subject or "",
            "body_text":      self.body_text or "",
            "matched_contact": self.matched_contact.to_dict() if self.matched_contact else None,
            "matched_org_code":  self.matched_org_code or "",
            "matched_org_label": self.matched_org_label or "",
            "matched_contacts": matched_contacts,
            "candidate_contacts": candidate_contacts,
            "detected_name":  self.detected_name or "",
            "detected_email": self.detected_email or "",
            "unmatched_contacts": [u.to_dict() for u in self.unmatched_contacts],
            "status":         self.status,
            "reason":         self.reason or "",
            "communication_id": self.communication_id,
            "communications":    all_comms,
            "direction":      self.communication.direction if self.communication else None,
            "revision_count": self.revision_count or 1,
        }


class InboundEmailCommunication(db.Model):
    """Every Communication one inbound email actually produced -- catch-all-
    contacts groups an email's matched contacts by org and can create one
    Communication per distinct org, not just the single one
    InboundEmail.communication_id has room for. That column stays as the
    first/primary one (existing readers of it keep working unchanged); this
    table is the complete set."""
    __tablename__ = "inbound_email_communications"

    id                = db.Column(db.Integer, primary_key=True)
    inbound_email_id  = db.Column(db.Integer, db.ForeignKey("inbound_emails.id"), nullable=False, index=True)
    communication_id  = db.Column(db.Integer, db.ForeignKey("communications.id"), nullable=False, index=True)

    inbound_email = db.relationship("InboundEmail", backref=db.backref("email_communications", cascade="all, delete-orphan"))
    communication = db.relationship("Communication")

    __table_args__ = (db.UniqueConstraint("inbound_email_id", "communication_id", name="uq_inbound_email_communication"),)


class UnmatchedEmailContact(db.Model):
    """A participant on a processed inbound email (its own From/To/Cc, or a
    quoted thread when it fell back to that) who doesn't match any
    registered OrgContact -- flagged for a human to either register as a
    real contact or explicitly drop, rather than silently vanishing.
    Independent of whether the same email otherwise succeeded: an email can
    be fully attached for its other, already-registered participants while
    still carrying one of these waiting on a decision.

    org_code/org_label are only a best guess (the org every other matched
    contact on the same email converged on, when there was exactly one) --
    genuinely unknown, not authoritative, since this person isn't a
    registered contact of any org yet."""
    __tablename__ = "unmatched_email_contacts"

    id                = db.Column(db.Integer, primary_key=True)
    inbound_email_id  = db.Column(db.Integer, db.ForeignKey("inbound_emails.id"), nullable=False, index=True)
    name              = db.Column(db.String(200))
    email             = db.Column(db.String(320))
    org_code          = db.Column(db.String(200))
    org_label         = db.Column(db.String(300))
    status            = db.Column(db.String(20), nullable=False, default="pending")  # pending | dropped | created | merged
    resolved_contact_id = db.Column(db.Integer, db.ForeignKey("org_contacts.id"))
    created_at        = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))

    inbound_email     = db.relationship("InboundEmail", backref=db.backref("unmatched_contacts", cascade="all, delete-orphan"))
    resolved_contact  = db.relationship("OrgContact")

    def to_dict(self):
        return {
            "id":              self.id,
            "inbound_email_id": self.inbound_email_id,
            "name":            self.name or "",
            "email":           self.email or "",
            "org_code":        self.org_code or "",
            "org_label":       self.org_label or "",
            "status":          self.status,
            "resolved_contact": self.resolved_contact.to_dict() if self.resolved_contact else None,
            "created_at":      self.created_at.isoformat() if self.created_at else None,
        }


class ExcludedEmailAddress(db.Model):
    """Addresses/domains that should never be treated as the "contact" for an
    inbound email -- staff forwarding a backlog thread appear as the
    forwarder and often as a participant quoted in the body too, and neither
    is a real case correspondent. A bare domain (no "@") excludes every
    address on it; a full address excludes just that one."""
    __tablename__ = "excluded_email_addresses"

    id         = db.Column(db.Integer, primary_key=True)
    value      = db.Column(db.String(320), nullable=False, unique=True)  # "user@domain.tld" or "domain.tld"
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))

    def to_dict(self):
        return {
            "id":         self.id,
            "value":      self.value,
            "is_domain":  "@" not in self.value,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class InboundListenAddress(db.Model):
    """Restricts which recipient address(es) the inbound webhook actually
    processes -- e.g. SendGrid's Inbound Parse is configured per (sub)domain,
    so it accepts mail sent to *any* address on that domain by default, not
    just the one intentionally in use. Empty table (the default) means
    listen to everything, same as before this existed -- entries here are an
    opt-in narrowing, not a requirement. Same "bare domain vs full address"
    shape as ExcludedEmailAddress."""
    __tablename__ = "inbound_listen_addresses"

    id         = db.Column(db.Integer, primary_key=True)
    value      = db.Column(db.String(320), nullable=False, unique=True)  # "user@domain.tld" or "domain.tld"
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))

    def to_dict(self):
        return {
            "id":         self.id,
            "value":      self.value,
            "is_domain":  "@" not in self.value,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class AppSetting(db.Model):
    """Small superadmin-editable settings (JSON text per key), e.g. who may sign in with a data.gov.gr account."""
    __tablename__ = "app_settings"
    key = db.Column(db.String(100), primary_key=True)
    value = db.Column(db.Text, nullable=False, default="{}")
    updated_by_user_id = db.Column(db.Integer)
    updated_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
