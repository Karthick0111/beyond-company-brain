"""SSO sign-in against a fake OpenID Connect provider."""
import json
import time
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app import sso

ISSUER = "https://idp.test"


class FakeIdP:
    def __init__(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.claims: dict = {}
        self.signing_key = self.key
        self.token_requests: list[dict] = []

    def jwks(self):
        jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
        return {"keys": [{**jwk, "kid": "k1", "use": "sig", "alg": "RS256"}]}

    def get(self, url):
        if url.endswith("/.well-known/openid-configuration"):
            return {"issuer": ISSUER, "authorization_endpoint": ISSUER + "/authorize",
                    "token_endpoint": ISSUER + "/token", "jwks_uri": ISSUER + "/jwks"}
        if url.endswith("/jwks"):
            return self.jwks()
        raise AssertionError(url)

    def post(self, url, data):
        self.token_requests.append(data)
        now = int(time.time())
        claims = {"iss": ISSUER, "aud": "company-brain", "iat": now, "exp": now + 300, **self.claims}
        return {"id_token": jwt.encode(claims, self.signing_key, algorithm="RS256", headers={"kid": "k1"})}


@pytest.fixture()
def idp(monkeypatch):
    fake = FakeIdP()
    monkeypatch.setattr(sso, "http_get_json", fake.get)
    monkeypatch.setattr(sso, "http_post_form", fake.post)
    monkeypatch.setattr(sso, "_discovery", None)
    return fake


def sign_in(client, idp, *, tamper_state=False, **claims):
    """Drive the full browser flow. Returns the final redirect's fragment as a dict."""
    client.cookies.clear()
    r = client.get("/api/auth/sso/login", follow_redirects=False)
    assert r.status_code == 302
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["code_challenge_method"] == ["S256"] and q["redirect_uri"] == ["http://testserver/api/auth/sso/callback"]
    idp.claims = {"nonce": q["nonce"][0], "email_verified": True, **claims}
    state = "wrong" if tamper_state else q["state"][0]
    r = client.get(f"/api/auth/sso/callback?code=abc&state={state}", follow_redirects=False)
    assert r.status_code == 302
    return {k: v[0] for k, v in parse_qs(urlparse(r.headers["location"]).fragment).items()}


def test_new_user_is_provisioned_with_teams_and_role_from_idp(client, idp, conn):
    out = sign_in(client, idp, sub="u-100", email="Frank@Acme.test", name="Frank Moreau",
                  groups=["Engineering", "no-such-team"], job_role="engineer")
    assert "sso_token" in out, out
    me = client.get("/api/me", headers={"Authorization": "Bearer " + out["sso_token"]}).json()
    assert me["email"] == "frank@acme.test" and me["role"] == "engineer" and me["teams"] == ["engineering"]
    assert idp.token_requests[-1]["code_verifier"]  # PKCE verifier was sent
    # SSO accounts have no usable password.
    assert client.post("/api/auth/login", json={"email": "frank@acme.test", "password": "!"}).status_code == 401


def test_group_changes_apply_on_next_sign_in(client, idp):
    sign_in(client, idp, sub="u-101", email="gina@acme.test", groups=["finance"])
    out = sign_in(client, idp, sub="u-101", email="gina@acme.test", groups=["sales"])
    me = client.get("/api/me", headers={"Authorization": "Bearer " + out["sso_token"]}).json()
    assert me["teams"] == ["sales"] and me["role"] == "employee"


def test_existing_account_is_linked_then_pinned_to_that_identity(client, idp, who):
    before = who("carol")
    out = sign_in(client, idp, sub="u-carol", email="carol@acme.test")
    me = client.get("/api/me", headers={"Authorization": "Bearer " + out["sso_token"]}).json()
    assert me["id"] == before.id and me["teams"] == list(before.team_names)  # no groups claim: teams untouched
    # A different identity later claiming Carol's email is refused.
    assert "sso_error" in sign_in(client, idp, sub="u-impostor", email="carol@acme.test")


@pytest.mark.parametrize(
    "claims",
    [
        {"sub": "x1", "email": "eve@evil.test"},                           # domain not allowed
        {"sub": "x2", "email": "eve@acme.test", "email_verified": False},  # unverified email
        {"sub": "x3", "email": "eve@acme.test", "aud": "another-app"},     # token minted for someone else
        {"sub": "x4", "email": "eve@acme.test", "iss": "https://evil.test"},
        {"sub": "x5", "email": "eve@acme.test", "nonce": "replayed"},
        {"sub": "x6", "email": "eve@acme.test", "exp": 1},                 # expired
        {"sub": "x7"},                                                     # no email
    ],
)
def test_bad_identity_tokens_are_rejected(client, idp, conn, claims):
    out = sign_in(client, idp, **claims)
    assert "sso_error" in out and "sso_token" not in out
    assert conn.execute("SELECT 1 FROM users WHERE email LIKE 'eve@%'").fetchone() is None


def test_forged_signature_is_rejected(client, idp):
    idp.signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)  # attacker's key
    assert "sso_error" in sign_in(client, idp, sub="x8", email="eve@acme.test")


def test_state_must_match(client, idp):
    assert "sso_error" in sign_in(client, idp, tamper_state=True, sub="x9", email="eve@acme.test")
    client.cookies.clear()  # callback with no prior login step (CSRF)
    r = client.get("/api/auth/sso/callback?code=abc&state=anything", follow_redirects=False)
    assert "sso_error" in r.headers["location"]


def test_deactivated_user_cannot_sign_in_with_sso(client, idp, conn):
    sign_in(client, idp, sub="u-102", email="hank@acme.test")
    conn.execute("UPDATE users SET active = 0 WHERE email = 'hank@acme.test'")
    conn.commit()
    assert "sso_error" in sign_in(client, idp, sub="u-102", email="hank@acme.test")


def test_auth_config(client):
    assert client.get("/api/auth/config").json() == {
        "company": "Your Company", "password": True, "sso": True, "sso_name": "SSO"}
