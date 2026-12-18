"""HTTP API and static chat UI."""
from __future__ import annotations

import json
import urllib.parse
import logging
import os
import sqlite3
import threading
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from typing import Iterator, Literal

from urllib.parse import quote

from fastapi import Cookie, Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import actions, agent, audit, bots, community, housekeeping, mcp_server, mailer, receipts, totem, chat as chat_mod, db, federation, guardrails, knowledge, memory, reporting, security, seed, sso, sync
from .access import CLASSIFICATIONS, Principal, label, load_principal
from .config import settings

log = logging.getLogger("company_brain")
STATIC = os.path.join(os.path.dirname(__file__), "static")


@asynccontextmanager
async def lifespan(_: FastAPI):
    conn = db.connect()
    db.init(conn)
    if settings.seed_demo and seed.seed(conn, settings.demo_password, settings.demo_company):
        log.warning("Seeded demo company data. Do not use CB_SEED_DEMO in production.")
    if settings.secret_key_is_ephemeral:
        log.warning("CB_SECRET_KEY is not set: using a temporary key; logins reset on restart.")
    housekeeping.run(conn)
    conn.close()
    housekeeping.start()
    if settings.oidc_issuer and not sso.enabled():
        log.warning("SSO is not active: CB_OIDC_ISSUER, CB_OIDC_CLIENT_ID and CB_PUBLIC_URL must all be set.")
    if settings.embeddings != "off":
        threading.Thread(target=_backfill_vectors, daemon=True, name="embed-backfill").start()
    sync.start_scheduler()
    totem.start_worker()
    mailer.start_worker()
    mcp_app, sessions = mcp_server.build()
    _mcp["app"] = mcp_app
    async with sessions.run():
        yield
    _mcp["app"] = None
    housekeeping.stop()
    mailer.stop_worker()
    totem.stop_worker()
    sync.stop_scheduler()


def _backfill_vectors() -> None:
    """Embed anything not yet embedded (first start with semantic search, or a model change)."""
    conn = db.connect()
    try:
        done = knowledge.backfill(conn)
        if done:
            log.info("Semantic search: embedded %s existing chunks", done)
    except Exception:
        log.exception("Embedding backfill failed; keyword search still works")
    finally:
        conn.close()


_mcp: dict = {"app": None}  # the MCP endpoint, built when the app starts


class _McpDoor:
    """Hands /mcp to the MCP server exactly as it arrives (no redirect: MCP clients post to the address they were given)."""

    def __init__(self, rest):
        self.rest = rest

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path") in ("/mcp", "/mcp/") and _mcp["app"] is not None:
            return await _mcp["app"]({**scope, "path": "/", "raw_path": b"/"}, receive, send)
        await self.rest(scope, receive, send)


app = FastAPI(title="Beyond Company Brain", lifespan=lifespan, docs_url="/api/docs", openapi_url="/api/openapi.json")
app.add_middleware(_McpDoor)


# ---------- dependencies ----------

def get_conn() -> Iterator[sqlite3.Connection]:
    conn = db.connect()
    try:
        yield conn
    finally:
        conn.close()


def current_user(
    authorization: str = Header(default=""), conn: sqlite3.Connection = Depends(get_conn)
) -> Principal:
    token = authorization.removeprefix("Bearer ").strip()
    user_id = security.read_token(token) if token else None
    principal = load_principal(conn, user_id) if user_id else None
    if principal is None:
        raise HTTPException(401, "Not signed in")
    return principal


def admin_user(p: Principal = Depends(current_user)) -> Principal:
    if not p.is_admin:
        raise HTTPException(403, "Administrators only")
    return p


_login_failures: dict[str, deque] = defaultdict(deque)


# ---------- auth ----------

class LoginIn(BaseModel):
    email: str
    password: str


def _me(p: Principal, conn: sqlite3.Connection | None = None) -> dict:
    return {
        "reports": reporting.count(conn, p.id) if conn is not None else 0,
        "id": p.id,
        "email": p.email,
        "name": p.name,
        "role": p.role,
        "teams": list(p.team_names),
        "clearance": p.clearance,
        "clearance_label": label(p.clearance),
        "is_admin": p.is_admin,
        "company": settings.company_name,
    }


@app.get("/api/auth/config")
def auth_config():
    return {
        "company": settings.company_name,
        "password": settings.password_login,
        "sso": sso.enabled(),
        "sso_name": settings.oidc_provider_name,
    }


@app.get("/api/auth/sso/login")
def sso_login():
    if not sso.enabled():
        raise HTTPException(404, "SSO is not configured")
    try:
        url, cookie = sso.begin()
    except Exception:
        log.exception("Could not start SSO sign-in")
        return RedirectResponse("/#sso_error=" + quote("The sign-in provider could not be reached."), 302)
    response = RedirectResponse(url, 302)
    response.set_cookie(
        sso.STATE_COOKIE, cookie, max_age=600, httponly=True, samesite="lax",
        secure=settings.public_url.startswith("https://"), path="/api/auth/sso",
    )
    return response


@app.get("/api/auth/sso/callback")
def sso_callback(
    code: str = "",
    state: str = "",
    error: str = "",
    cookie: str = Cookie(default="", alias=sso.STATE_COOKIE),
    conn: sqlite3.Connection = Depends(get_conn),
):
    if not sso.enabled():
        raise HTTPException(404, "SSO is not configured")
    try:
        if error or not code:
            raise sso.SSOError("Sign-in was cancelled or refused by the provider.")
        user_id = sso.finish(conn, code, state, cookie)
        # The token travels in the URL fragment, which browsers never send to a server or log.
        target = "/#sso_token=" + security.issue_token(user_id)
    except sso.SSOError as exc:
        target = "/#sso_error=" + quote(str(exc))
    except Exception:
        log.exception("SSO callback failed")
        target = "/#sso_error=" + quote("Sign-in failed. Please try again.")
    response = RedirectResponse(target, 302)
    response.delete_cookie(sso.STATE_COOKIE, path="/api/auth/sso")
    return response


@app.post("/api/auth/login")
def login(body: LoginIn, conn: sqlite3.Connection = Depends(get_conn)):
    if not settings.password_login:
        raise HTTPException(403, "Password sign-in is turned off. Use single sign-on.")
    email = body.email.strip().lower()
    now = time.monotonic()
    failures = _login_failures[email]
    while failures and now - failures[0] > 300:
        failures.popleft()
    if len(failures) >= 8:
        raise HTTPException(429, "Too many failed sign-ins. Try again in a few minutes.")
    row = conn.execute("SELECT id, password_hash, active FROM users WHERE email = ?", (email,)).fetchone()
    if row is None or not row["active"] or not security.verify_password(body.password, row["password_hash"]):
        failures.append(now)
        audit.log(conn, row["id"] if row else None, "login_failed", email=email)
        raise HTTPException(401, "Wrong email or password")
    audit.log(conn, row["id"], "login")
    return {"token": security.issue_token(row["id"]), "user": _me(load_principal(conn, row["id"]), conn)}


@app.get("/api/me")
def me(p: Principal = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)):
    return _me(p, conn)


# ---------- chat ----------

class ChatIn(BaseModel):
    message: str
    conversation_id: int | None = None


@app.post("/api/chat")
def chat(body: ChatIn, p: Principal = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)):
    try:
        return chat_mod.handle(conn, p, body.message, body.conversation_id)
    except chat_mod.ChatError as exc:
        raise HTTPException(exc.status, exc.message)


@app.get("/api/conversations")
def conversations(p: Principal = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)):
    rows = conn.execute(
        "SELECT id, title, created_at FROM conversations WHERE user_id = ? ORDER BY id DESC LIMIT 50", (p.id,)
    )
    return [dict(r) for r in rows]


@app.get("/api/conversations/{conv_id}")
def conversation(conv_id: int, p: Principal = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)):
    if not conn.execute("SELECT 1 FROM conversations WHERE id = ? AND user_id = ?", (conv_id, p.id)).fetchone():
        raise HTTPException(404, "Conversation not found")
    rows = conn.execute(
        "SELECT id, role, content, sources FROM messages WHERE conversation_id = ? ORDER BY id", (conv_id,)
    )
    return [{**dict(r), "sources": json.loads(r["sources"])} for r in rows]


@app.delete("/api/conversations/{conv_id}")
def delete_conversation(conv_id: int, p: Principal = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)):
    cur = conn.execute("DELETE FROM conversations WHERE id = ? AND user_id = ?", (conv_id, p.id))
    conn.commit()
    if cur.rowcount == 0:
        raise HTTPException(404, "Conversation not found")
    return {"ok": True}


class FeedbackIn(BaseModel):
    message_id: int
    rating: Literal[-1, 1]
    comment: str = Field(default="", max_length=2000)


@app.post("/api/feedback")
def feedback(body: FeedbackIn, p: Principal = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)):
    owned = conn.execute(
        "SELECT 1 FROM messages m JOIN conversations c ON c.id = m.conversation_id "
        "WHERE m.id = ? AND c.user_id = ? AND m.role = 'assistant'",
        (body.message_id, p.id),
    ).fetchone()
    if not owned:
        raise HTTPException(404, "Message not found")
    comment, _ = guardrails.redact(body.comment)
    conn.execute(
        "INSERT INTO feedback (message_id, user_id, rating, comment) VALUES (?, ?, ?, ?) "
        "ON CONFLICT (message_id, user_id) DO UPDATE SET rating = excluded.rating, comment = excluded.comment",
        (body.message_id, p.id, body.rating, comment),
    )
    conn.commit()
    audit.log(conn, p.id, "feedback", message_id=body.message_id, rating=body.rating)
    return {"ok": True}


# ---------- documents ----------

class AclEntry(BaseModel):
    kind: Literal["everyone", "team", "role", "user"]
    ref: str = ""  # team name / role name / user email


class DocumentIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=500_000)
    classification: int = Field(ge=0, le=3)
    acl: list[AclEntry] = []
    source: str = Field(default="", max_length=500)


def _resolve_acl(conn: sqlite3.Connection, p: Principal, entries: list[AclEntry]) -> list[tuple[str, str]]:
    resolved: list[tuple[str, str]] = []
    for e in entries:
        if e.kind == "everyone":
            resolved.append(("everyone", ""))
        elif e.kind == "team":
            row = conn.execute("SELECT id FROM teams WHERE lower(name) = lower(?)", (e.ref,)).fetchone()
            if row is None:
                raise HTTPException(400, f"Unknown team: {e.ref}")
            if row["id"] not in p.team_ids and not p.is_admin:
                raise HTTPException(403, "You can only share with teams you belong to")
            resolved.append(("team", str(row["id"])))
        elif e.kind == "role":
            if not conn.execute("SELECT 1 FROM roles WHERE name = ?", (e.ref,)).fetchone():
                raise HTTPException(400, f"Unknown role: {e.ref}")
            resolved.append(("role", e.ref))
        else:
            row = conn.execute("SELECT id FROM users WHERE email = lower(?)", (e.ref,)).fetchone()
            if row is None:
                raise HTTPException(400, f"Unknown user: {e.ref}")
            resolved.append(("user", str(row["id"])))
    return resolved


@app.get("/api/documents")
def documents(p: Principal = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)):
    docs = knowledge.list_documents(conn, p)
    for d in docs:
        d["classification_label"] = label(d["classification"])
        d["mine"] = d.pop("owner_id") == p.id
    return docs


@app.post("/api/documents", status_code=201)
def create_document(body: DocumentIn, p: Principal = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)):
    if body.classification > p.clearance:
        raise HTTPException(403, f"Your clearance ({label(p.clearance)}) is below {label(body.classification)}")
    acl = _resolve_acl(conn, p, body.acl)
    doc_id = knowledge.add_document(
        conn, title=body.title.strip(), body=body.body, classification=body.classification,
        owner_id=p.id, acl=acl, source=body.source,
    )
    flagged = bool(conn.execute("SELECT flagged FROM documents WHERE id = ?", (doc_id,)).fetchone()["flagged"])
    audit.log(conn, p.id, "document_created", doc_id=doc_id, title=body.title,
              classification=label(body.classification), acl=[e.model_dump() for e in body.acl], flagged=flagged)
    return {"id": doc_id, "flagged": flagged}


@app.get("/api/documents/{doc_id}")
def read_document(doc_id: int, p: Principal = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)):
    doc = knowledge.get_document(conn, p, doc_id)
    if doc is None:
        # Same response whether it is missing or forbidden; the audit log records which.
        if knowledge.exists(conn, doc_id):
            audit.log(conn, p.id, "document_access_denied", doc_id=doc_id)
        raise HTTPException(404, "Document not found")
    audit.log(conn, p.id, "document_read", doc_id=doc_id)
    doc["classification_label"] = label(doc["classification"])
    doc["mine"] = doc.pop("owner_id") == p.id
    return doc


@app.delete("/api/documents/{doc_id}")
def remove_document(doc_id: int, p: Principal = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)):
    row = conn.execute("SELECT owner_id FROM documents WHERE id = ?", (doc_id,)).fetchone()
    visible = knowledge.get_document(conn, p, doc_id) is not None
    if row is None or not (p.is_admin or visible):
        raise HTTPException(404, "Document not found")
    if not (p.is_admin or row["owner_id"] == p.id):
        raise HTTPException(403, "Only the owner or an administrator can delete this document")
    if conn.execute("SELECT connector FROM documents WHERE id = ?", (doc_id,)).fetchone()["connector"]:
        raise HTTPException(400, "This document is synced from another system. Remove or unshare it there.")
    knowledge.delete_document(conn, doc_id)
    audit.log(conn, p.id, "document_deleted", doc_id=doc_id)
    return {"ok": True}


# ---------- memory ----------

@app.get("/api/memories")
def memories(p: Principal = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)):
    items = memory.recall(conn, p, limit=200)
    for m in items:
        m["classification_label"] = label(m["classification"])
        m["mine"] = m.pop("created_by") == p.id
        m["keep_days"] = settings.memory_keep_days  # deleted this long after last_used_at; 0 = kept until someone deletes it
    return items


class TokenIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)


@app.get("/api/tokens")
def tokens(p: Principal = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)):
    """This person's tokens for connecting another AI assistant over MCP (never the token values)."""
    return {"enabled": settings.mcp, "url": (settings.public_url or "") + "/mcp", "max_classification": label(settings.mcp_max_classification),
            "days": settings.mcp_token_days, "tokens": mcp_server.list_tokens(conn, p)}


@app.post("/api/tokens")
def create_token(body: TokenIn, p: Principal = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)):
    if not settings.mcp:
        raise HTTPException(404, "MCP is switched off here.")
    try:
        return mcp_server.create_token(conn, p, body.name)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@app.delete("/api/tokens/{token_id}")
def revoke_token(token_id: int, p: Principal = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)):
    if not mcp_server.revoke_token(conn, p, token_id):
        raise HTTPException(404, "Token not found")
    return {"ok": True}


@app.delete("/api/memories/{memory_id}")
def delete_memory(memory_id: int, p: Principal = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)):
    if not memory.forget(conn, p, memory_id):
        raise HTTPException(404, "Memory not found")
    audit.log(conn, p.id, "memory_deleted", memory_id=memory_id)
    return {"ok": True}


# ---------- admin ----------

class UserIn(BaseModel):
    email: str
    name: str
    password: str = Field(min_length=10)
    role: str
    teams: list[str] = []
    is_admin: bool = False


class UserPatch(BaseModel):
    manager: str | None = None  # the manager's email; "" for nobody
    role: str | None = None
    teams: list[str] | None = None
    is_admin: bool | None = None
    active: bool | None = None


def _team_ids(conn: sqlite3.Connection, names: list[str]) -> list[int]:
    ids = []
    for name in names:
        row = conn.execute("SELECT id FROM teams WHERE lower(name) = lower(?)", (name,)).fetchone()
        if row is None:
            raise HTTPException(400, f"Unknown team: {name}")
        ids.append(row["id"])
    return ids


def _require_role(conn: sqlite3.Connection, role: str) -> None:
    if not conn.execute("SELECT 1 FROM roles WHERE name = ?", (role,)).fetchone():
        raise HTTPException(400, f"Unknown role: {role}")


@app.get("/api/team/update")
def team_update(days: int | None = None, person: int | None = None, p: Principal = Depends(current_user),
                conn: sqlite3.Connection = Depends(get_conn)):
    """What the people below the caller in the reporting line are working on. Nobody else's."""
    try:
        update = reporting.team_update(conn, p, days, person)
    except reporting.ReportingError:
        raise HTTPException(404, "That person does not report to you")
    if update["people"]:
        audit.log(conn, p.id, "team_update_viewed", via="screen", people=len(update["people"]), days=update["days"])
    return update


@app.get("/api/admin/users")
def admin_users(_: Principal = Depends(admin_user), conn: sqlite3.Connection = Depends(get_conn)):
    rows = conn.execute(
        "SELECT u.id, u.email, u.name, u.role, u.is_admin, u.active, r.clearance, "
        "(SELECT m.email FROM users m WHERE m.id = u.manager_id) AS manager, "
        "(SELECT group_concat(t.name, ', ') FROM teams t JOIN user_teams ut ON ut.team_id = t.id "
        " WHERE ut.user_id = u.id) AS teams FROM users u JOIN roles r ON r.name = u.role ORDER BY u.name"
    )
    return [{**dict(r), "clearance_label": label(r["clearance"])} for r in rows]


@app.post("/api/admin/users", status_code=201)
def admin_create_user(body: UserIn, p: Principal = Depends(admin_user), conn: sqlite3.Connection = Depends(get_conn)):
    _require_role(conn, body.role)
    team_ids = _team_ids(conn, body.teams)
    try:
        cur = conn.execute(
            "INSERT INTO users (email, name, password_hash, role, is_admin) VALUES (?, ?, ?, ?, ?)",
            (body.email.strip().lower(), body.name.strip(), security.hash_password(body.password), body.role, int(body.is_admin)),
        )
    except sqlite3.IntegrityError:
        raise HTTPException(409, "A user with that email already exists")
    conn.executemany("INSERT INTO user_teams (user_id, team_id) VALUES (?, ?)", [(cur.lastrowid, t) for t in team_ids])
    conn.commit()
    audit.log(conn, p.id, "user_created", user_id=cur.lastrowid, email=body.email, role=body.role, teams=body.teams)
    return {"id": cur.lastrowid}


@app.patch("/api/admin/users/{user_id}")
def admin_update_user(user_id: int, body: UserPatch, p: Principal = Depends(admin_user), conn: sqlite3.Connection = Depends(get_conn)):
    if not conn.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone():
        raise HTTPException(404, "User not found")
    if user_id == p.id and (body.is_admin is False or body.active is False):
        raise HTTPException(400, "You cannot remove your own admin access or deactivate yourself")
    if body.manager is not None:
        manager = None
        if body.manager.strip():
            manager = conn.execute("SELECT id FROM users WHERE email = ?", (body.manager.strip().lower(),)).fetchone()
            if manager is None:
                raise HTTPException(400, "No user with that manager email")
        try:
            reporting.set_manager(conn, user_id, manager["id"] if manager else None)
        except reporting.ReportingError as exc:
            raise HTTPException(400, str(exc))
    if body.role is not None:
        _require_role(conn, body.role)
        conn.execute("UPDATE users SET role = ? WHERE id = ?", (body.role, user_id))
    if body.is_admin is not None:
        conn.execute("UPDATE users SET is_admin = ? WHERE id = ?", (int(body.is_admin), user_id))
    if body.active is not None:
        conn.execute("UPDATE users SET active = ? WHERE id = ?", (int(body.active), user_id))
    if body.teams is not None:
        team_ids = _team_ids(conn, body.teams)
        conn.execute("DELETE FROM user_teams WHERE user_id = ?", (user_id,))
        conn.executemany("INSERT INTO user_teams (user_id, team_id) VALUES (?, ?)", [(user_id, t) for t in team_ids])
    conn.commit()
    audit.log(conn, p.id, "user_updated", user_id=user_id, changes=body.model_dump(exclude_none=True))
    return {"ok": True}


class RoleIn(BaseModel):
    name: str = Field(min_length=1, max_length=60, pattern=r"^[a-z0-9_]+$")
    clearance: int = Field(ge=0, le=3)
    description: str = ""


class TeamIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)


@app.get("/api/directory")
def directory(_: Principal = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)):
    """Names of teams and roles, for the sharing picker."""
    return {
        "teams": [r["name"] for r in conn.execute("SELECT name FROM teams ORDER BY name")],
        "roles": [
            {**dict(r), "clearance_label": label(r["clearance"])}
            for r in conn.execute("SELECT name, clearance, description FROM roles ORDER BY name")
        ],
        "classifications": CLASSIFICATIONS,
    }


@app.post("/api/admin/roles", status_code=201)
def admin_upsert_role(body: RoleIn, p: Principal = Depends(admin_user), conn: sqlite3.Connection = Depends(get_conn)):
    conn.execute(
        "INSERT INTO roles (name, clearance, description) VALUES (?, ?, ?) "
        "ON CONFLICT (name) DO UPDATE SET clearance = excluded.clearance, description = excluded.description",
        (body.name, body.clearance, body.description),
    )
    conn.commit()
    audit.log(conn, p.id, "role_saved", role=body.name, clearance=label(body.clearance))
    return {"ok": True}


@app.post("/api/admin/teams", status_code=201)
def admin_create_team(body: TeamIn, p: Principal = Depends(admin_user), conn: sqlite3.Connection = Depends(get_conn)):
    try:
        cur = conn.execute("INSERT INTO teams (name) VALUES (?)", (body.name.strip().lower(),))
    except sqlite3.IntegrityError:
        raise HTTPException(409, "That team already exists")
    conn.commit()
    audit.log(conn, p.id, "team_created", team=body.name)
    return {"id": cur.lastrowid}


@app.get("/api/admin/connectors")
def admin_connectors(_: Principal = Depends(admin_user), conn: sqlite3.Connection = Depends(get_conn)):
    return {
        "connectors": sync.status(conn),
        "search": knowledge.index_status(conn),
        "interval_minutes": settings.sync_interval_minutes,
        "max_staleness_hours": settings.connector_max_staleness_hours,
    }


@app.post("/api/admin/connectors/{name}/sync", status_code=202)
def admin_sync(name: str, p: Principal = Depends(admin_user), conn: sqlite3.Connection = Depends(get_conn)):
    if name not in sync.CONNECTORS:
        raise HTTPException(404, "Unknown connector")
    if not sync.CONNECTORS[name]["module"].configured():
        raise HTTPException(400, "This connector is not configured")
    audit.log(conn, p.id, "connector_sync_requested", connector=name)
    sync.start_in_background(name)
    return {"started": True}


class ApproveIn(BaseModel):
    title: str | None = Field(default=None, max_length=400)
    body: str | None = Field(default=None, max_length=20_000)


@app.get("/api/actions")
def list_actions(conversation_id: int | None = None, p: Principal = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)):
    return {"available": {k: list(v) for k, v in actions.enabled().items()}, "actions": actions.list_for(conn, p, conversation_id)}


@app.post("/api/actions/{action_id}/approve")
def approve_action(action_id: int, body: ApproveIn | None = None, p: Principal = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)):
    """The only way an action runs: its owner, signed in, says yes."""
    try:
        return actions.approve(conn, p, action_id, body.title if body else None, body.body if body else None)
    except actions.ActionError as exc:
        raise HTTPException(exc.status, exc.message)


@app.post("/api/actions/{action_id}/cancel")
def cancel_action(action_id: int, p: Principal = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)):
    try:
        return actions.cancel(conn, p, action_id)
    except actions.ActionError as exc:
        raise HTTPException(exc.status, exc.message)


class FixIn(BaseModel):
    fix: str = Field(min_length=1, max_length=8000)


@app.post("/api/actions/{action_id}/fix")
def record_fix(action_id: int, body: FixIn, p: Principal = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)):
    """What fixed it, written down by the person who raised the ticket, so the next person finds it."""
    try:
        return actions.record_fix(conn, p, action_id, body.fix)
    except actions.ActionError as exc:
        raise HTTPException(exc.status, exc.message)


class OutcomeIn(BaseModel):
    worked: bool


@app.post("/api/community/answers/{answer_id}/outcome")
def community_outcome(answer_id: int, body: OutcomeIn, p: Principal = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)):
    """The person who got a fix from a similar company says whether it worked. Passed to the relay without their name."""
    try:
        return community.report_outcome(conn, p, answer_id, body.worked)
    except LookupError:
        raise HTTPException(404, "Not found")


class AdvisoryIn(BaseModel):
    action: str = Field(pattern=r"^(publish|dismiss)$")


@app.post("/api/admin/community/advisories/{advisory_id}")
def admin_advisory(advisory_id: int, body: AdvisoryIn, p: Principal = Depends(admin_user), conn: sqlite3.Connection = Depends(get_conn)):
    """Publish a warning from similar companies to everyone here, or dismiss it."""
    try:
        (community.publish_advisory if body.action == "publish" else community.dismiss_advisory)(conn, advisory_id, p.id)
    except LookupError:
        raise HTTPException(404, "Not found")
    return community.status(conn)


@app.get("/api/admin/community")
def admin_community(_: Principal = Depends(admin_user), conn: sqlite3.Connection = Depends(get_conn)):
    return community.status(conn)


class ProfileFactIn(BaseModel):
    category: str = Field(max_length=40)
    product: str = Field(max_length=60)
    enabled: bool = True


@app.post("/api/admin/community/profile")
def admin_profile_fact(body: ProfileFactIn, p: Principal = Depends(admin_user), conn: sqlite3.Connection = Depends(get_conn)):
    """Switch one fact of the setup profile on or off, or add one the documents do not mention."""
    try:
        community.set_fact(conn, body.category, body.product, body.enabled, manual=body.enabled)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    audit.log(conn, p.id, "setup_profile_changed", category=body.category, product=body.product, enabled=body.enabled)
    return community.status(conn)


@app.post("/api/admin/community/profile/rebuild")
def admin_profile_rebuild(p: Principal = Depends(admin_user), conn: sqlite3.Connection = Depends(get_conn)):
    community.derive(conn)
    return community.status(conn)


class ShareFixIn(BaseModel):
    doc_id: int
    shared: bool


@app.post("/api/admin/community/share")
def admin_share_fix(body: ShareFixIn, p: Principal = Depends(admin_user), conn: sqlite3.Connection = Depends(get_conn)):
    try:
        community.share_fix(conn, body.doc_id, body.shared)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    audit.log(conn, p.id, "fix_shared" if body.shared else "fix_unshared", document=body.doc_id)
    return community.status(conn)


@app.post("/api/slack/events")
async def slack_events(request: Request):
    raw = await request.body()
    if not bots.slack_enabled() or len(raw) > 200_000 or not bots.slack_verify(
            raw, request.headers.get("X-Slack-Request-Timestamp", ""), request.headers.get("X-Slack-Signature", "")):
        raise HTTPException(401, "Not authenticated")
    try:
        payload = json.loads(raw)
    except ValueError:
        raise HTTPException(400, "Malformed request")
    if payload.get("type") == "url_verification":
        return {"challenge": str(payload.get("challenge", ""))}
    # Acknowledge now; the answer is posted afterwards. Redeliveries are dropped by event id.
    await run_in_threadpool(bots.slack_event, payload)
    return {"ok": True}


@app.post("/api/slack/interactions")
async def slack_interactions(request: Request):
    """Button presses. Slack sends them as a form with one field, signed like its events."""
    raw = await request.body()
    if not bots.slack_enabled() or len(raw) > 200_000 or not bots.slack_verify(
            raw, request.headers.get("X-Slack-Request-Timestamp", ""), request.headers.get("X-Slack-Signature", "")):
        raise HTTPException(401, "Not authenticated")
    try:
        payload = json.loads(urllib.parse.parse_qs(raw.decode())["payload"][0])
    except (ValueError, KeyError, IndexError):
        raise HTTPException(400, "Malformed request")
    if isinstance(payload, dict):
        await run_in_threadpool(bots.slack_interaction, payload)
    return Response(status_code=200)


@app.post("/api/teams/messages")
async def teams_messages(request: Request):
    raw = await request.body()
    try:
        activity = json.loads(raw) if len(raw) <= 200_000 else None
    except ValueError:
        activity = None
    if not bots.teams_enabled() or not isinstance(activity, dict) or not await run_in_threadpool(
            bots.teams_verify, request.headers.get("Authorization", ""), activity):
        raise HTTPException(401, "Not authenticated")
    await run_in_threadpool(bots.teams_activity, activity)
    return Response(status_code=202)


class PartnerIn(BaseModel):
    name: str = Field(min_length=1, max_length=60, pattern=r"^[A-Za-z0-9_\-]+$")
    base_url: str = Field(min_length=8, max_length=300, pattern=r"^https?://")
    public_key: str = Field(min_length=40, max_length=60)
    max_classification: int = Field(default=1, ge=0, le=3)
    outbound_max_taint: int = Field(default=1, ge=0, le=3)


@app.post("/api/federation/ask")
async def federation_ask(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    """Another company's Company Brain asking a question. Authenticated by signature, not by a user session."""
    raw = await request.body()
    if len(raw) > 16_000:
        raise HTTPException(413, "Request too large")
    try:
        body, signature = await run_in_threadpool(
            federation.handle_inbound, conn, raw, request.headers.get("X-CB-Partner", ""), request.headers.get("X-CB-Signature", ""))
    except federation.Rejected as exc:
        raise HTTPException(exc.status, exc.reason)
    return Response(content=body, media_type="application/json", headers={"X-CB-Signature": signature})


@app.get("/api/partners")
def partner_names(_: Principal = Depends(current_user), conn: sqlite3.Connection = Depends(get_conn)):
    return [r["name"] for r in federation.partners(conn)] if federation.enabled() else []


@app.get("/api/admin/federation")
def admin_federation(_: Principal = Depends(admin_user), conn: sqlite3.Connection = Depends(get_conn)):
    return {
        "enabled": federation.enabled(),
        "name": settings.federation_name,
        "public_key": federation.public_key(conn) if federation.enabled() else "",
        "network_check": federation.network_check_status(conn),
        "alerts": mailer.status(conn),
        "partners": [
            {"name": r["name"], "base_url": r["base_url"], "enabled": bool(r["enabled"]), "share_with_team": f"partner:{r['name']}",
             "max_classification_label": label(r["max_classification"]), "outbound_max_label": label(r["outbound_max_taint"]),
             "shared_documents": conn.execute("SELECT COUNT(*) AS n FROM document_acl WHERE kind = 'team' AND ref = ?", (str(r["team_id"]),)).fetchone()["n"]}
            for r in federation.partners(conn, only_enabled=False)
        ],
    }


@app.post("/api/admin/alerts/test")
def admin_alert_test(p: Principal = Depends(admin_user), conn: sqlite3.Connection = Depends(get_conn)):
    """Send a test alert to the administrator who asked, and say whether the mail server took it."""
    if not mailer.enabled():
        raise HTTPException(400, "Email alerts are off: set CB_SMTP_HOST and CB_SMTP_FROM")
    try:
        mailer.deliver([p.email], "[Company Brain] Test alert", f"This is a test alert from Company Brain at {settings.company_name}. Email alerts are working.")
    except Exception as exc:
        audit.log(conn, p.id, "admin_alert_test", ok=False)
        raise HTTPException(502, f"The mail server did not accept it ({type(exc).__name__}: {str(exc)[:160]})")
    audit.log(conn, p.id, "admin_alert_test", ok=True)
    return {"sent_to": p.email}


@app.post("/api/admin/network-check")
def admin_network_check(p: Principal = Depends(admin_user), conn: sqlite3.Connection = Depends(get_conn)):
    """Try each comparison host now. Opens and closes a connection to each; sends nothing."""
    out = federation.network_check_now(conn)
    audit.log(conn, p.id, "network_check_run", reachable=sum(r["reachable"] for r in out["results"]), hosts=len(out["results"]))
    return out


@app.post("/api/admin/partners", status_code=201)
def admin_add_partner(body: PartnerIn, p: Principal = Depends(admin_user), conn: sqlite3.Connection = Depends(get_conn)):
    if not federation.enabled():
        raise HTTPException(400, "Set CB_FEDERATION_NAME to turn on partner companies")
    try:
        federation.add_partner(conn, body.name, body.base_url, body.public_key, body.max_classification, body.outbound_max_taint)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    audit.log(conn, p.id, "partner_added", partner=body.name.lower(), base_url=body.base_url, max_classification=body.max_classification)
    return {"ok": True}


@app.delete("/api/admin/partners/{name}")
def admin_disable_partner(name: str, p: Principal = Depends(admin_user), conn: sqlite3.Connection = Depends(get_conn)):
    if not conn.execute("UPDATE partners SET enabled = 0 WHERE name = ?", (name.lower(),)).rowcount:
        raise HTTPException(404, "No such partner")
    conn.commit()
    audit.log(conn, p.id, "partner_disabled", partner=name.lower())
    return {"ok": True}


class TotemPeerIn(BaseModel):
    name: str = Field(min_length=1, max_length=60, pattern=r"^[A-Za-z0-9_\-]+$")
    address: str = Field(min_length=3, max_length=200)
    max_classification: int = Field(default=1, ge=0, le=3)
    outbound_max_taint: int = Field(default=1, ge=0, le=3)
    contact_email: str = Field(default="", max_length=200)
    public_key: str = Field(default="", max_length=60)
    onward_max_classification: int = Field(default=-1, ge=-1, le=3)   # questions they forward for others: -1 = refuse
    forward_to: list[str] | None = None                               # partners their unanswered questions may be passed to
    role: str = Field(default="partner", pattern=r"^(partner|exchange|member)$")   # exchange: the anonymous relay; member: a member of ours, if we are the relay


@app.get("/api/admin/totem")
def admin_totem(_: Principal = Depends(admin_user), conn: sqlite3.Connection = Depends(get_conn)):
    return totem.status(conn)


@app.post("/api/admin/totem/peers", status_code=201)
def admin_totem_peer(body: TotemPeerIn, p: Principal = Depends(admin_user), conn: sqlite3.Connection = Depends(get_conn)):
    """Say which partner company a Totem address is. Until then that address is told only "not set up"."""
    try:
        totem.add_peer(conn, body.name, body.address, body.max_classification, body.outbound_max_taint, body.contact_email, body.public_key,
                       body.onward_max_classification, body.forward_to, body.role)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    audit.log(conn, p.id, "partner_added", partner=body.name.lower(), totem_address=body.address, max_classification=body.max_classification,
              contact=body.contact_email, onward_max_classification=body.onward_max_classification, forward_to=body.forward_to, role=body.role)
    return {"ok": True}


def _partner_row(conn: sqlite3.Connection, name: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM partners WHERE name = ?", (name.strip().lower(),)).fetchone()
    if row is None:
        raise HTTPException(404, "No such partner")
    return row


@app.get("/api/admin/receipts")
def admin_receipts(partner: str, p: Principal = Depends(admin_user), conn: sqlite3.Connection = Depends(get_conn)):
    """This company's signed receipts with one partner, as a file anyone can check. Hashes and signatures only, no content."""
    audit.log(conn, p.id, "receipts_exported", partner=partner.lower())
    return receipts.bundle(conn, _partner_row(conn, partner))


class ReceiptCheckIn(BaseModel):
    partner: str = Field(min_length=1, max_length=60)
    theirs: dict | None = None  # the partner's own export, to compare the two records


@app.post("/api/admin/receipts/check")
def admin_receipts_check(body: ReceiptCheckIn, _: Principal = Depends(admin_user), conn: sqlite3.Connection = Depends(get_conn)):
    try:
        return receipts.check(receipts.bundle(conn, _partner_row(conn, body.partner)), body.theirs)
    except (KeyError, TypeError, ValueError, AttributeError):
        raise HTTPException(400, "That file is not a receipts export")


@app.get("/api/admin/explain")
def admin_explain(email: str, doc: str, p: Principal = Depends(admin_user), conn: sqlite3.Connection = Depends(get_conn)):
    """Why a person can or cannot read a document. Shows sharing and classification, never the content;
    the title is shown only if the admin could read the document themself."""
    from . import explain

    user = conn.execute("SELECT id, active FROM users WHERE email = ?", (email.strip().lower(),)).fetchone()
    if user is None:
        raise HTTPException(404, "No account with that email")
    doc = doc.strip()
    row = conn.execute("SELECT * FROM documents WHERE id = ?", (int(doc),)).fetchone() if doc.isdigit() else \
        conn.execute("SELECT * FROM documents WHERE url = ? AND url != ''", (doc,)).fetchone()
    if row is None:
        raise HTTPException(404, "No document with that number or link")
    audit.log(conn, p.id, "access_explained", about=email.strip().lower(), doc_id=row["id"])
    base = {"doc_id": row["id"], "classification_label": label(row["classification"]), "source": row["connector"] or "uploaded",
            "title": row["title"] if explain.decide(conn, p, row)["allowed"] else None}
    if not user["active"]:
        return {**base, "allowed": False, "reasons": ["This account is deactivated, so it cannot read anything."], "shared_with": []}
    return {**base, **explain.decide(conn, load_principal(conn, user["id"]), row)}


@app.post("/api/admin/leakcheck")
def admin_leakcheck(p: Principal = Depends(admin_user), conn: sqlite3.Connection = Depends(get_conn)):
    """Run the leak test (document list, open-by-id and search; not the assistant) and return the counts."""
    from . import leakcheck

    report = leakcheck.run(conn)
    audit.log(conn, p.id, "leak_test_run", checks=report["checks"], leaks=len(report["leaks"]), misses=len(report["misses"]))
    return {**report, "summary": leakcheck.summary(report)}


@app.get("/api/admin/stats")
def admin_stats(days: int = 7, _: Principal = Depends(admin_user), conn: sqlite3.Connection = Depends(get_conn)):
    """Activity summary for the admin dashboard, built from the audit log."""
    days = max(1, min(days, 90))
    since = f"-{days} days"
    chats = [json.loads(r["detail"]) for r in conn.execute(
        "SELECT detail FROM audit_log WHERE action = 'chat' AND ts >= datetime('now', ?) ORDER BY id DESC LIMIT 5000", (since,))]
    nothing = [c for c in chats if not c.get("documents_used") and c.get("mode") != "partner"]
    times = sorted(c["seconds"] for c in chats if isinstance(c.get("seconds"), (int, float)))
    count = lambda action: conn.execute(  # noqa: E731
        "SELECT COUNT(*) AS n FROM audit_log WHERE action = ? AND ts >= datetime('now', ?)", (action, since)).fetchone()["n"]
    hours = int(settings.connector_max_staleness_hours)
    fb = conn.execute("SELECT COALESCE(SUM(rating = 1), 0) AS up, COALESCE(SUM(rating = -1), 0) AS down FROM feedback WHERE ts >= datetime('now', ?)", (since,)).fetchone()
    return {
        "days": days,
        "questions": len(chats),
        "people_asking": conn.execute("SELECT COUNT(DISTINCT user_id) AS n FROM audit_log WHERE action = 'chat' AND ts >= datetime('now', ?)", (since,)).fetchone()["n"],
        "found_nothing": len(nothing),
        "recent_unanswered": list(dict.fromkeys(c.get("question", "")[:160] for c in nothing))[:10],
        "answer_seconds_p50": times[len(times) // 2] if times else None,
        "answer_seconds_p95": times[min(len(times) - 1, int(len(times) * 0.95))] if times else None,
        "helpful": fb["up"], "not_helpful": fb["down"],
        "access_denied": count("document_access_denied"),
        "failed_sign_ins": count("login_failed"),
        "flagged_documents": conn.execute("SELECT COUNT(*) AS n FROM documents WHERE flagged = 1").fetchone()["n"],
        "documents": conn.execute("SELECT COUNT(*) AS n FROM documents").fetchone()["n"],
        "hidden_as_stale": conn.execute(
            f"SELECT COUNT(*) AS n FROM documents WHERE connector != '' AND (synced_at IS NULL OR synced_at < datetime('now', '-{hours} hours'))").fetchone()["n"] if hours > 0 else 0,
        "partner_questions_sent": count("partner_question_sent"),
        "partner_questions_received": count("partner_question_received"),
        "partner_requests_rejected": count("partner_request_rejected"),
    }


@app.get("/api/admin/audit")
def admin_audit(limit: int = 200, action: str = "", _: Principal = Depends(admin_user), conn: sqlite3.Connection = Depends(get_conn)):
    limit = max(1, min(limit, 1000))
    where, params = ("WHERE a.action = ?", [action]) if action else ("", [])
    rows = conn.execute(
        f"SELECT a.id, a.ts, a.action, a.detail, u.email FROM audit_log a LEFT JOIN users u ON u.id = a.user_id "
        f"{where} ORDER BY a.id DESC LIMIT ?",
        [*params, limit],
    )
    return [{**dict(r), "detail": json.loads(r["detail"])} for r in rows]


@app.get("/api/admin/feedback")
def admin_feedback(_: Principal = Depends(admin_user), conn: sqlite3.Connection = Depends(get_conn)):
    """Ratings only. Admins do not get to read other people's conversations through feedback."""
    row = conn.execute(
        "SELECT COALESCE(SUM(rating = 1), 0) AS up, COALESCE(SUM(rating = -1), 0) AS down FROM feedback"
    ).fetchone()
    return dict(row)


# ---------- misc ----------

@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/")
def index():
    return FileResponse(os.path.join(STATIC, "index.html"))


app.mount("/static", StaticFiles(directory=STATIC), name="static")
