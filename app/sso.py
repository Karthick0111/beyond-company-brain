"""Single sign-on with OpenID Connect (authorization code flow + PKCE).

Works with any standards-compliant provider: Google Workspace, Okta, Microsoft
Entra ID, Auth0, Keycloak, ... The provider proves who the person is; Company
Brain then issues its own session token exactly as it does for password login,
so everything downstream (access control, audit) is unchanged.

Optionally the provider is also the source of truth for teams (a "groups"
claim) and job role (a role claim), re-applied on every sign-in.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import sqlite3
import time
from urllib.parse import urlencode

import httpx
import jwt

from . import audit, reporting
from .config import settings

CALLBACK_PATH = "/api/auth/sso/callback"
STATE_COOKIE = "cb_sso_state"
_STATE_TTL = 600
_discovery: dict | None = None


class SSOError(Exception):
    """Sign-in was refused. The message is safe to show to the person signing in."""


def enabled() -> bool:
    return bool(settings.oidc_issuer and settings.oidc_client_id and settings.public_url)


def redirect_uri() -> str:
    return settings.public_url + CALLBACK_PATH


# --- HTTP seams (replaced in tests) ---

def http_get_json(url: str) -> dict:
    r = httpx.get(url, timeout=10)
    r.raise_for_status()
    return r.json()


def http_post_form(url: str, data: dict) -> dict:
    r = httpx.post(url, data=data, timeout=10, headers={"Accept": "application/json"})
    r.raise_for_status()
    return r.json()


def _provider() -> dict:
    global _discovery
    if _discovery is None:
        doc = http_get_json(settings.oidc_issuer + "/.well-known/openid-configuration")
        if doc.get("issuer", "").rstrip("/") != settings.oidc_issuer:
            raise SSOError("The sign-in provider's configuration does not match CB_OIDC_ISSUER.")
        _discovery = doc
    return _discovery


def begin() -> tuple[str, str]:
    """Start a sign-in. Returns (URL to send the browser to, value for the state cookie)."""
    state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    url = _provider()["authorization_endpoint"] + "?" + urlencode(
        {
            "response_type": "code",
            "client_id": settings.oidc_client_id,
            "redirect_uri": redirect_uri(),
            "scope": settings.oidc_scopes,
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
    )
    cookie = jwt.encode(
        {"state": state, "nonce": nonce, "verifier": verifier, "exp": int(time.time()) + _STATE_TTL},
        settings.secret_key,
        algorithm="HS256",
    )
    return url, cookie


def _verify_id_token(id_token: str, nonce: str) -> dict:
    provider = _provider()
    try:
        kid = jwt.get_unverified_header(id_token).get("kid")
        keys = http_get_json(provider["jwks_uri"]).get("keys", [])
        jwk = next((k for k in keys if k.get("kid") == kid), None) or (keys[0] if len(keys) == 1 and not kid else None)
        if jwk is None:
            raise SSOError("Could not verify the sign-in response (unknown signing key).")
        claims = jwt.decode(
            id_token,
            jwt.PyJWK(jwk).key,
            algorithms=["RS256", "ES256", "PS256"],  # never "none" or HS*: the key is public
            audience=settings.oidc_client_id,
            issuer=provider["issuer"],
            options={"require": ["exp", "iat", "sub"]},
        )
    except jwt.PyJWTError as exc:
        raise SSOError("Could not verify the sign-in response.") from exc
    if not hmac.compare_digest(str(claims.get("nonce", "")), nonce):
        raise SSOError("Could not verify the sign-in response (nonce mismatch).")
    return claims


def finish(conn: sqlite3.Connection, code: str, state: str, cookie: str) -> int:
    """Complete a sign-in. Returns the local user id, or raises SSOError."""
    try:
        saved = jwt.decode(cookie or "", settings.secret_key, algorithms=["HS256"])
    except jwt.PyJWTError as exc:
        raise SSOError("Your sign-in attempt expired. Please try again.") from exc
    if not state or not hmac.compare_digest(saved["state"], state):
        raise SSOError("Sign-in could not be verified. Please try again.")

    try:
        tokens = http_post_form(
            _provider()["token_endpoint"],
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri(),
                "client_id": settings.oidc_client_id,
                "client_secret": settings.oidc_client_secret,
                "code_verifier": saved["verifier"],
            },
        )
    except httpx.HTTPError as exc:
        raise SSOError("The sign-in provider rejected the request.") from exc
    if "id_token" not in tokens:
        raise SSOError("The sign-in provider did not return an identity.")
    claims = _verify_id_token(tokens["id_token"], saved["nonce"])
    return _resolve_user(conn, claims)


def _resolve_user(conn: sqlite3.Connection, claims: dict) -> int:
    email = str(claims.get("email", "")).strip().lower()
    if not email or "@" not in email:
        raise SSOError("Your account has no email address, so it cannot be used here.")
    # An unverified email could be set by the user to impersonate a colleague.
    if settings.oidc_require_verified_email and claims.get("email_verified") is not True:
        raise SSOError("Your email address is not verified with the sign-in provider.")
    if settings.oidc_allowed_domains and email.rsplit("@", 1)[1] not in settings.oidc_allowed_domains:
        audit.log(conn, None, "sso_rejected", email=email, reason="domain not allowed")
        raise SSOError("Accounts from your email domain are not allowed here.")

    subject = f"{claims['iss']}|{claims['sub']}"
    user = conn.execute("SELECT * FROM users WHERE sso_subject = ?", (subject,)).fetchone()
    if user is None:
        user = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if user is not None:
            if user["sso_subject"]:  # that email is already tied to a different identity
                audit.log(conn, user["id"], "sso_rejected", email=email, reason="subject mismatch")
                raise SSOError("This email is linked to a different sign-in identity. Contact your administrator.")
            conn.execute("UPDATE users SET sso_subject = ? WHERE id = ?", (subject, user["id"]))
        elif not settings.oidc_auto_provision:
            audit.log(conn, None, "sso_rejected", email=email, reason="no account")
            raise SSOError("You don't have a Company Brain account yet. Ask your administrator.")
        else:
            role = settings.oidc_default_role
            conn.execute(
                "INSERT OR IGNORE INTO roles (name, clearance, description) VALUES (?, 1, 'Default role for new SSO users')",
                (role,),
            )
            cur = conn.execute(
                # "!" can never match a password hash, so this account is SSO-only.
                "INSERT INTO users (email, name, password_hash, role, sso_subject) VALUES (?, ?, '!', ?, ?)",
                (email, str(claims.get("name") or email.split("@")[0]), role, subject),
            )
            audit.log(conn, cur.lastrowid, "user_provisioned_by_sso", email=email, role=role)
        user = conn.execute("SELECT * FROM users WHERE sso_subject = ?", (subject,)).fetchone()
    if not user["active"]:
        raise SSOError("Your account has been deactivated.")

    _sync_role_and_teams(conn, user, claims)
    conn.commit()
    audit.log(conn, user["id"], "login", method="sso")
    return user["id"]


def _sync_role_and_teams(conn: sqlite3.Connection, user: sqlite3.Row, claims: dict) -> None:
    """When configured, the identity provider decides role and team membership."""
    if settings.oidc_role_claim and claims.get(settings.oidc_role_claim):
        wanted = claims[settings.oidc_role_claim]
        wanted = wanted[0] if isinstance(wanted, list) and wanted else wanted
        known = conn.execute("SELECT name FROM roles WHERE lower(name) = lower(?)", (str(wanted),)).fetchone()
        if known and known["name"] != user["role"]:
            conn.execute("UPDATE users SET role = ? WHERE id = ?", (known["name"], user["id"]))
            audit.log(conn, user["id"], "role_set_by_sso", role=known["name"])

    if settings.oidc_manager_claim and settings.oidc_manager_claim in claims:
        # The identity provider names the manager by email. Someone we do not know (yet) means no manager,
        # so nobody gains a view of this person's work by accident.
        named = str(claims[settings.oidc_manager_claim] or "").strip().lower()
        manager = conn.execute("SELECT id FROM users WHERE email = ?", (named,)).fetchone() if named else None
        wanted_id = manager["id"] if manager else None
        if wanted_id != user["manager_id"]:
            try:
                reporting.set_manager(conn, user["id"], wanted_id)
            except reporting.ReportingError:
                reporting.set_manager(conn, user["id"], None)
                wanted_id = None
            audit.log(conn, user["id"], "manager_set_by_sso", manager_id=wanted_id)

    if settings.oidc_groups_claim and settings.oidc_groups_claim in claims:
        groups = claims[settings.oidc_groups_claim]
        groups = [groups] if isinstance(groups, str) else list(groups or [])
        # Match on existing team names only; unknown groups are ignored rather than created.
        team_ids = set()
        for g in groups:
            row = conn.execute("SELECT id FROM teams WHERE lower(name) = lower(?)", (str(g),)).fetchone()
            if row:
                team_ids.add(row["id"])
        current = {r["team_id"] for r in conn.execute("SELECT team_id FROM user_teams WHERE user_id = ?", (user["id"],))}
        if team_ids != current:
            conn.execute("DELETE FROM user_teams WHERE user_id = ?", (user["id"],))
            conn.executemany("INSERT INTO user_teams (user_id, team_id) VALUES (?, ?)", [(user["id"], t) for t in team_ids])
            audit.log(conn, user["id"], "teams_set_by_sso", team_ids=sorted(team_ids))
