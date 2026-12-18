import os
import tempfile

# Must be set before the app is imported: settings are read at import time.
_tmp = tempfile.mkdtemp()
os.environ.update(
    CB_DB_PATH=os.path.join(_tmp, "test.db"),
    CB_SECRET_KEY="test-only-secret-key-not-for-production-use-0000",
    CB_LLM="off",
    CB_EMBEDDINGS="off",
    CB_SEED_DEMO="1",
    CB_DEMO_PASSWORD="test-only-password",
    CB_RATE_LIMIT_PER_MIN="1000",
    CB_PUBLIC_URL="http://testserver",
    CB_OIDC_ISSUER="https://idp.test",
    CB_OIDC_CLIENT_ID="company-brain",
    CB_OIDC_CLIENT_SECRET="test-client-secret",
    CB_OIDC_ALLOWED_DOMAINS="acme.test",
    CB_OIDC_GROUPS_CLAIM="groups",
    CB_OIDC_ROLE_CLAIM="job_role",
    CB_SYNC_INTERVAL_MINUTES="0",
    CB_FEDERATION_NAME="acme",
    CB_SLACK_SIGNING_SECRET="test-signing-secret",
    CB_SLACK_TEAM_ID="T-ACME",
    CB_TEAMS_BOT_APP_ID="bot-app-id",
    CB_TEAMS_BOT_APP_SECRET="test-bot-secret",
    CB_TEAMS_BOT_TENANT_ID="tenant-acme",
    CB_FEDERATION_TIMEOUT_S="3",
)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import db  # noqa: E402
from app.access import load_principal  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture(scope="session")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def conn(client):
    c = db.connect()
    yield c
    c.close()


@pytest.fixture()
def who(conn):
    def _who(name: str):
        row = conn.execute("SELECT id FROM users WHERE email = ?", (f"{name}@acme.test",)).fetchone()
        return load_principal(conn, row["id"])

    return _who


@pytest.fixture()
def login(client):
    def _login(name: str) -> dict:
        r = client.post("/api/auth/login", json={"email": f"{name}@acme.test", "password": "test-only-password"})
        assert r.status_code == 200, r.text
        return {"Authorization": "Bearer " + r.json()["token"]}

    return _login
