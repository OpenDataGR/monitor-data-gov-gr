"""Login with the data.gov.gr Keycloak: the full authorization-code round trip
against a faked Keycloak (self-signed RSA key, so the ID token's signature,
issuer, audience and nonce are really verified) and a faked CKAN."""
import json
import time
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

import app as appmod
import config
import keycloak_auth
from models import User, db

ISSUER = "https://auth.example/realms/data"
_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class _Resp:
    def __init__(self, payload, status=200):
        self._payload, self.status_code = payload, status

    def json(self):
        return self._payload


class _FakeHttp:
    def __init__(self):
        self.id_token_claims = {}
        self.ckan = {}            # action -> result | "notfound"
        self.ckan_down = False
        self.by_permission = {}     # organization_list_for_user result per permission asked for
        self.nonce = None

    def get(self, url, **kw):
        return _Resp({"issuer": ISSUER, "authorization_endpoint": ISSUER + "/auth", "token_endpoint": ISSUER + "/token",
                      "jwks_uri": ISSUER + "/certs", "end_session_endpoint": ISSUER + "/logout"})

    def post(self, url, **kw):
        if url == ISSUER + "/token":
            claims = {"iss": ISSUER, "aud": "crm", "exp": int(time.time()) + 300, "nonce": self.nonce, **self.id_token_claims}
            return _Resp({"id_token": jwt.encode(claims, _KEY, algorithm="RS256"), "access_token": "x"})
        action = url.rsplit("/", 1)[1]
        if self.ckan_down:
            raise keycloak_auth.requests.ConnectionError("down")
        result = self.ckan.get(action)
        perm = (kw.get("json") or {}).get("permission")
        if action == "organization_list_for_user" and perm in self.by_permission:
            result = self.by_permission[perm]
        if result == "notfound":
            return _Resp({"success": False, "error": {"__type": "Not Found Error"}})
        return _Resp({"success": True, "result": result})


@pytest.fixture
def kc(monkeypatch):
    monkeypatch.setattr(config, "KEYCLOAK_ISSUER", ISSUER)
    monkeypatch.setattr(config, "KEYCLOAK_CLIENT_ID", "crm")
    monkeypatch.setattr(config, "KEYCLOAK_CLIENT_SECRET", "secret")
    monkeypatch.setattr(config, "CKAN_SYSADMIN_API_TOKEN", "tok")
    monkeypatch.setattr(appmod.limiter, "enabled", False)  # 13 logins in a few seconds would trip 10/min
    fake = _FakeHttp()
    monkeypatch.setattr(keycloak_auth, "_http", fake)
    monkeypatch.setattr(keycloak_auth, "_signing_key", lambda token, uri: _KEY.public_key())
    keycloak_auth._discovery_cache.clear()
    fake.id_token_claims = {"sub": "abc", "preferred_username": "maria", "email": "Maria@Example.gr",
                            "email_verified": True, "name": "Maria P"}
    fake.ckan = {"user_show": {"state": "active", "sysadmin": False},
                 "organization_list_for_user": [{"name": "some-org"}]}
    return fake


_CKAN_NAME = keycloak_auth.CKAN_USERNAME_PREFIX + "abc"


def _members(rows):
    """What the portal-members cache holds (the organization_show data that reports each member's role)."""
    appmod._pm_cache["data"] = {"members": [{"state": "active", **r} for r in rows], "total": len(rows), "unmatched": []}


def _login(client, kc, state_override=None):
    r = client.get("/login/keycloak")
    assert r.status_code == 302
    q = parse_qs(urlparse(r.headers["Location"]).query)
    kc.nonce = q["nonce"][0]
    return client.get("/auth/callback", query_string={"code": "c", "state": state_override or q["state"][0]})


def test_disabled_without_config(app):
    c = app.test_client()
    assert "Sign in with data.gov.gr" not in c.get("/login").get_data(as_text=True)
    assert c.get("/login/keycloak").headers["Location"].endswith("/login")


def test_button_shown_when_enabled(app, kc):
    assert "Sign in with data.gov.gr" in app.test_client().get("/login").get_data(as_text=True)


def test_org_admin_is_created_tab_restricted(app, kc):
    c = app.test_client()
    r = _login(c, kc)
    assert r.status_code == 302 and not r.headers["Location"].endswith("/login")
    u = User.query.filter_by(email="maria@example.gr").one()
    assert u.ckan_sub == "abc" and not u.is_superadmin and not u.is_admin
    assert u.org_scoped and json.loads(u.ckan_orgs) == ["some-org"] and u.password_hash is None
    assert u.allowed_tabs == appmod._ORG_SCOPED_TABS and "comms" not in u.allowed_tabs.split(",")
    with c.session_transaction() as s:
        assert s["user_id"] == u.id


def test_sysadmin_becomes_superadmin(app, kc):
    kc.ckan["user_show"] = {"state": "active", "sysadmin": True}
    _login(app.test_client(), kc)
    u = User.query.filter_by(email="maria@example.gr").one()
    assert u.is_superadmin and u.is_admin and u.allowed_tabs is None


def test_existing_user_linked_and_roles_untouched(app, kc):
    db.session.add(User(email="maria@example.gr", is_admin=True, allowed_tabs="overview,comms"))
    db.session.commit()
    _login(app.test_client(), kc)
    u = User.query.filter_by(email="maria@example.gr").one()
    assert u.ckan_sub == "abc" and u.is_admin and not u.is_superadmin and u.allowed_tabs == "overview,comms"
    assert User.query.count() == 1


def test_unverified_email_not_linked_to_existing_user(app, kc):
    db.session.add(User(email="maria@example.gr", is_superadmin=True))
    db.session.commit()
    kc.id_token_claims["email_verified"] = False
    r = _login(app.test_client(), kc)
    assert r.status_code == 200 and "not verified" in r.get_data(as_text=True)
    assert User.query.one().ckan_sub is None


def test_plain_ckan_member_refused(app, kc):
    kc.ckan["organization_list_for_user"] = []
    _members([{"username": _CKAN_NAME, "org_name": "o1", "capacity": "member"}])
    c = app.test_client()
    r = _login(c, kc)
    assert r.status_code == 200 and "not one of those allowed" in r.get_data(as_text=True)
    assert User.query.count() == 0
    with c.session_transaction() as s:
        assert "user_id" not in s


def test_no_ckan_account_refused(app, kc):
    kc.ckan["user_show"] = "notfound"
    assert "no account in CKAN" in _login(app.test_client(), kc).get_data(as_text=True)


def test_fails_closed_when_ckan_down(app, kc):
    kc.ckan_down = True
    r = _login(app.test_client(), kc)
    assert r.status_code == 200 and User.query.count() == 0


def test_state_mismatch_refused(app, kc):
    r = _login(app.test_client(), kc, state_override="forged")
    assert r.status_code == 200 and User.query.count() == 0


def test_wrong_nonce_refused(app, kc):
    c = app.test_client()
    c.get("/login/keycloak")
    kc.nonce = "not-the-one"
    with c.session_transaction() as s:
        state = s["kc_tx"]["state"]
    r = c.get("/auth/callback", query_string={"code": "c", "state": state})
    assert r.status_code == 200 and User.query.count() == 0


def test_open_redirect_next_is_ignored(app, kc):
    c = app.test_client()
    r = c.get("/login/keycloak?next=//evil.example")
    q = parse_qs(urlparse(r.headers["Location"]).query)
    kc.nonce = q["nonce"][0]
    r = c.get("/auth/callback", query_string={"code": "c", "state": q["state"][0]})
    assert "evil.example" not in r.headers["Location"]


def test_logout_ends_keycloak_session(app, kc):
    c = app.test_client()
    _login(c, kc)
    r = c.get("/logout")
    assert r.headers["Location"].startswith(ISSUER + "/logout") and "id_token_hint=" in r.headers["Location"]


# ---- who may sign in is a superadmin setting: PORTAL ROLES (CKAN capacities), not Contacts -----------------------------------

def _policy(c, roles):
    return c.post("/api/admin/signin-policy", json={"roles": roles})


def _superadmin_client(app):
    u = User(email="boss@x.gr", is_admin=True, is_superadmin=True)
    db.session.add(u)
    db.session.commit()
    c = app.test_client()
    with c.session_transaction() as s:
        s.update(user_id=u.id, user_email=u.email, is_admin=True, is_superadmin=True, allowed_tabs=None,
                 org_scope=appmod._user_org_scope(u))
    return c


@pytest.fixture
def _open(monkeypatch):
    monkeypatch.setattr(appmod.csrf, "protect", lambda **kw: None)
    monkeypatch.setattr(appmod, "_do_fetch_portal_members", lambda: None)     # never a real fetch from a test


@pytest.fixture(autouse=True)
def _clean_members_cache():
    appmod._pm_cache["data"] = None
    yield
    appmod._pm_cache["data"] = None


def test_defaults_options_and_superadmin_only(app, _open):
    assert appmod._signin_policy() == {"roles": ["admin", "dgo"]}
    c = _superadmin_client(app)
    _members([{"username": "u", "org_name": "o", "capacity": "data_steward"}])          # a role the portal adds later is offered
    opts = c.get("/api/admin/signin-policy").get_json()["role_options"]
    assert opts[:5] == ["central_admin", "admin", "editor", "dgo", "member"] and "data_steward" in opts
    plain = app.test_client()
    with plain.session_transaction() as s:
        s.update(user_id=99, is_admin=True, is_superadmin=False)
    assert plain.get("/api/admin/signin-policy").status_code == 403 and _policy(plain, ["admin"]).status_code == 403


def test_save_validates_against_the_portal_roles(app, _open):
    c = _superadmin_client(app)
    assert _policy(c, ["admin", "editor"]).get_json()["policy"] == {"roles": ["admin", "editor"]}
    assert appmod._signin_policy() == {"roles": ["admin", "editor"]}
    assert _policy(c, ["Data Steward"]).status_code == 400          # a Contacts type, not a portal role
    assert _policy(c, "admin").status_code == 400


def test_a_dgo_signs_in_scoped_to_the_organizations_where_they_hold_the_role(app, kc, _open):
    kc.ckan["organization_list_for_user"] = []
    _members([{"username": _CKAN_NAME, "org_name": "dgo-org", "capacity": "dgo"},
              {"username": _CKAN_NAME, "org_name": "just-member-org", "capacity": "member"},
              {"username": "someone-else", "org_name": "other-org", "capacity": "dgo"}])
    assert _login(app.test_client(), kc).status_code == 302
    u = User.query.one()
    assert u.org_scoped and not u.is_admin and json.loads(u.ckan_orgs) == ["dgo-org"]


def test_a_role_that_is_not_allowed_is_refused_and_can_be_allowed(app, kc, _open):
    kc.ckan["organization_list_for_user"] = []
    _members([{"username": _CKAN_NAME, "org_name": "o1", "capacity": "editor"}])
    boss = _superadmin_client(app)
    assert "not one of those allowed" in _login(app.test_client(), kc).get_data(as_text=True) and User.query.count() == 1   # only the boss
    _policy(boss, ["admin", "dgo", "editor"])
    assert _login(app.test_client(), kc).status_code == 302
    _policy(boss, ["admin"])                                                 # and withdrawn again
    User.query.filter_by(email="maria@example.gr").delete()
    db.session.commit()
    assert "not an administrator" in _login(app.test_client(), kc).get_data(as_text=True)


def test_members_list_still_loading_fails_closed(app, kc, _open):
    kc.ckan["organization_list_for_user"] = []
    r = _login(app.test_client(), kc)                                       # cache empty
    assert "still loading" in r.get_data(as_text=True) and User.query.count() == 0


def test_unticking_admin_stops_org_admins_but_never_sysadmins(app, kc, _open):
    _policy(_superadmin_client(app), ["dgo"])
    kc.ckan["organization_list_for_user"] = [{"name": "admin-org"}]
    _members([])
    assert "not one of those allowed" in _login(app.test_client(), kc).get_data(as_text=True)
    kc.ckan["user_show"] = {"state": "active", "sysadmin": True}
    assert _login(app.test_client(), kc).status_code == 302


def test_only_active_memberships_count(app, kc, _open):
    kc.ckan["organization_list_for_user"] = []
    _members([{"username": _CKAN_NAME, "org_name": "o1", "capacity": "dgo", "state": "pending"}])
    assert "not one of those allowed" in _login(app.test_client(), kc).get_data(as_text=True)


def test_members_of_a_role_are_listed_with_their_organizations_and_emails(app, _open):
    c = _superadmin_client(app)
    _members([{"username": "u1", "display_name": "Άννα", "email": "anna@o1.gr", "org_name": "o1", "org_title": "Org One", "capacity": "dgo"},
              {"username": "u1", "display_name": "Άννα", "email": "anna@o1.gr", "org_name": "o2", "org_title": "Org Two", "capacity": "dgo"},
              {"username": "u2", "display_name": "Bob", "email": "bob@o1.gr", "org_name": "o1", "org_title": "Org One", "capacity": "member"},
              {"username": "u3", "display_name": "No org", "email": "n@x.gr", "org_name": "", "capacity": "dgo"}])
    d = c.get("/api/admin/signin-policy/members?role=dgo").get_json()
    assert d["count"] == 1 and [(r["email"], r["org_title"]) for r in d["members"]] == [("anna@o1.gr", "Org One"), ("anna@o1.gr", "Org Two")]
    assert c.get("/api/admin/signin-policy").get_json()["role_counts"]["dgo"] == 1
    assert c.get("/api/admin/signin-policy/members?role=nonsense").status_code == 400


def test_member_list_is_superadmin_only_and_says_loading_when_cold(app, _open):
    plain = app.test_client()
    with plain.session_transaction() as s:
        s.update(user_id=99, is_admin=True, is_superadmin=False)
    assert plain.get("/api/admin/signin-policy/members?role=dgo").status_code == 403
    r = _superadmin_client(app).get("/api/admin/signin-policy/members?role=dgo")
    assert r.status_code == 202 and r.get_json()["loading"] is True
