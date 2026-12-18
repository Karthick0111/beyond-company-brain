"""SQLite storage. One file, no external services, so a deployment is one container + one volume."""
from __future__ import annotations

import os
import sqlite3

from .config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS roles (
    name        TEXT PRIMARY KEY,
    clearance   INTEGER NOT NULL DEFAULT 1 CHECK (clearance BETWEEN 0 AND 3),
    description TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS teams (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    email         TEXT NOT NULL UNIQUE,
    name          TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL REFERENCES roles(name),
    is_admin      INTEGER NOT NULL DEFAULT 0,
    active        INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS user_teams (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, team_id)
);
CREATE TABLE IF NOT EXISTS documents (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    title          TEXT NOT NULL,
    body           TEXT NOT NULL,
    source         TEXT NOT NULL DEFAULT '',
    classification INTEGER NOT NULL DEFAULT 1 CHECK (classification BETWEEN 0 AND 3),
    owner_id       INTEGER REFERENCES users(id),
    flagged        INTEGER NOT NULL DEFAULT 0,  -- looks like it contains instructions aimed at the AI
    created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);
-- Who may read a document. No rows = owner only (deny by default).
CREATE TABLE IF NOT EXISTS document_acl (
    doc_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    kind   TEXT NOT NULL CHECK (kind IN ('everyone','team','role','user','email','group')),
    ref    TEXT NOT NULL DEFAULT '',  -- team id / role name / user id / email / external group; '' for everyone
    PRIMARY KEY (doc_id, kind, ref)
);
-- Who a ticket or issue is assigned to, as the tracker says. Used only for a manager's team update.
CREATE TABLE IF NOT EXISTS work_items (
    doc_id  INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    email   TEXT NOT NULL,
    status  TEXT NOT NULL DEFAULT '',
    updated TEXT NOT NULL DEFAULT '',   -- when the tracker says it last changed (ISO date or date-time)
    PRIMARY KEY (doc_id, email)
);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    text, title, doc_id UNINDEXED, ord UNINDEXED, tokenize='porter unicode61'
);
CREATE TABLE IF NOT EXISTS memories (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    scope          TEXT NOT NULL CHECK (scope IN ('user','team','company')),
    scope_ref      TEXT NOT NULL DEFAULT '',  -- user id / team id / ''
    content        TEXT NOT NULL,
    classification INTEGER NOT NULL DEFAULT 1,
    created_by     INTEGER NOT NULL REFERENCES users(id),
    created_at     TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS conversations (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title      TEXT NOT NULL DEFAULT '',
    taint      INTEGER NOT NULL DEFAULT 0,  -- highest classification this conversation has touched
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role            TEXT NOT NULL CHECK (role IN ('user','assistant')),
    content         TEXT NOT NULL,
    sources         TEXT NOT NULL DEFAULT '[]',
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS audit_log (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      TEXT NOT NULL DEFAULT (datetime('now')),
    user_id INTEGER,
    action  TEXT NOT NULL,
    detail  TEXT NOT NULL DEFAULT '{}'
);
-- Membership of groups that live in an external system (e.g. Google Groups), kept by connectors.
CREATE TABLE IF NOT EXISTS external_group_members (
    group_email  TEXT NOT NULL,
    member_email TEXT NOT NULL,
    PRIMARY KEY (group_email, member_email)
);
CREATE TABLE IF NOT EXISTS connector_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    connector   TEXT NOT NULL,
    started_at  TEXT NOT NULL DEFAULT (datetime('now')),
    finished_at TEXT,
    ok          INTEGER,
    stats       TEXT NOT NULL DEFAULT '{}',
    error       TEXT NOT NULL DEFAULT ''
);
-- One embedding per search chunk (chunk_id = chunks_fts.rowid), for semantic search.
CREATE TABLE IF NOT EXISTS chunk_vectors (
    chunk_id INTEGER PRIMARY KEY,
    doc_id   INTEGER NOT NULL,
    model    TEXT NOT NULL,
    vec      BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chunk_vectors_doc ON chunk_vectors(doc_id);
CREATE TABLE IF NOT EXISTS index_state (
    key   TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
-- Files a connector could not index, so they are not downloaded again until they change.
CREATE TABLE IF NOT EXISTS connector_skips (
    external_id TEXT PRIMARY KEY,
    connector   TEXT NOT NULL,
    version     TEXT NOT NULL,
    reason      TEXT NOT NULL
);
-- Other companies whose Company Brain may exchange questions with this one.
CREATE TABLE IF NOT EXISTS partners (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    name               TEXT NOT NULL UNIQUE,           -- their federation name
    base_url           TEXT NOT NULL,
    public_key         TEXT NOT NULL,                  -- their Ed25519 public key (base64)
    team_id            INTEGER NOT NULL REFERENCES teams(id),  -- share a document with this team to share it with them
    max_classification INTEGER NOT NULL DEFAULT 1,     -- highest classification they may ever receive
    outbound_max_taint INTEGER NOT NULL DEFAULT 1,     -- conversations above this may not send them questions
    enabled            INTEGER NOT NULL DEFAULT 1,
    created_at         TEXT NOT NULL DEFAULT (datetime('now')),
    totem_address      TEXT NOT NULL DEFAULT '',
    contact_user_id    INTEGER,
    onward_max_classification INTEGER NOT NULL DEFAULT -1,  -- questions they FORWARD for someone else: -1 refuse, else highest classification
    role               TEXT NOT NULL DEFAULT 'partner'
);
-- Whose unanswered questions may be passed on to whom. Nothing is forwarded unless a row says so.
CREATE TABLE IF NOT EXISTS partner_forwards (
    from_partner_id INTEGER NOT NULL,
    to_partner_id   INTEGER NOT NULL,
    PRIMARY KEY (from_partner_id, to_partner_id)
);
CREATE TABLE IF NOT EXISTS federation_identity (
    id          INTEGER PRIMARY KEY CHECK (id = 1),
    private_key TEXT NOT NULL
);
-- Every question a partner has sent: makes retries idempotent and replays harmless.
CREATE TABLE IF NOT EXISTS federation_requests (
    id          TEXT PRIMARY KEY,
    partner_id  INTEGER NOT NULL,
    received_at TEXT NOT NULL DEFAULT (datetime('now')),
    response    TEXT
);
-- Which Company Brain conversation a Slack or Teams private chat continues.
CREATE TABLE IF NOT EXISTS bot_chats (
    platform        TEXT NOT NULL,
    chat_id         TEXT NOT NULL,
    conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    reference       TEXT NOT NULL DEFAULT '',     -- Teams: what is needed to write to this chat later (verified service URL, bot account)
    PRIMARY KEY (platform, chat_id)
);
-- What this company runs (device management, VPN, ...), worked out from its own documents. Never sent anywhere.
CREATE TABLE IF NOT EXISTS setup_profile (
    category  TEXT NOT NULL,
    product   TEXT NOT NULL,
    documents INTEGER NOT NULL DEFAULT 0,   -- how many documents mention it
    enabled   INTEGER NOT NULL DEFAULT 1,   -- an administrator can switch a fact off
    manual    INTEGER NOT NULL DEFAULT 0,   -- added by an administrator
    PRIMARY KEY (category, product)
);
-- Member: answers our people got from similar companies, so they can say whether the fix worked.
CREATE TABLE IF NOT EXISTS community_answers (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL,
    conversation_id INTEGER,
    ref             TEXT NOT NULL DEFAULT '',     -- the relay's reference for this answer
    question        TEXT NOT NULL DEFAULT '',
    outcome         TEXT NOT NULL DEFAULT '',     -- '' | worked | failed
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
-- Member: warnings from the relay about a problem several similar companies are having.
CREATE TABLE IF NOT EXISTS community_advisories (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ref         TEXT NOT NULL UNIQUE,
    context     TEXT NOT NULL,
    companies   INTEGER NOT NULL DEFAULT 0,
    problem     TEXT NOT NULL,
    fix         TEXT NOT NULL DEFAULT '',
    worked      INTEGER NOT NULL DEFAULT 0,
    failed      INTEGER NOT NULL DEFAULT 0,
    flagged     INTEGER NOT NULL DEFAULT 0,
    state       TEXT NOT NULL DEFAULT 'new',      -- new | published | dismissed
    doc_id      INTEGER,
    received_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
-- Relay: every question passed on, who answered, and whether the asker later said it worked.
CREATE TABLE IF NOT EXISTS community_relayed (
    ref         TEXT PRIMARY KEY,
    asker_id    INTEGER NOT NULL,
    answerer_id INTEGER,
    fix_id      TEXT NOT NULL DEFAULT '',         -- the answerer's own opaque name for the fix it gave
    cluster_id  INTEGER,
    outcome     TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL
);
-- Relay: the same problem asked about by different members.
-- Relay: what is left of old reports once the rows naming who asked are deleted. Counts only.
CREATE TABLE IF NOT EXISTS community_fix_record (
    answerer_id INTEGER NOT NULL,
    fix_id      TEXT NOT NULL,
    worked      INTEGER NOT NULL DEFAULT 0,
    failed      INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (answerer_id, fix_id)
);
CREATE TABLE IF NOT EXISTS community_clusters (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    context        TEXT NOT NULL,
    question       TEXT NOT NULL,
    fix            TEXT NOT NULL DEFAULT '',
    fix_answerer   INTEGER,
    fix_id         TEXT NOT NULL DEFAULT '',
    first_at       REAL NOT NULL,
    last_at        REAL NOT NULL,
    alerted_at     REAL,
    fix_alerted_at REAL
);
-- Alert emails to administrators, stored first and retried until the mail server accepts them.
CREATE TABLE IF NOT EXISTS mail_outbox (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    kind            TEXT NOT NULL,
    recipients      TEXT NOT NULL,                -- JSON list
    subject         TEXT NOT NULL,
    body            TEXT NOT NULL,
    state           TEXT NOT NULL DEFAULT 'queued' CHECK (state IN ('queued','sent','failed')),
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    created_at      REAL NOT NULL,
    last_error      TEXT NOT NULL DEFAULT ''
);
-- Messages the bot sends on its own later (a partner's late answer), stored first and retried until accepted.
CREATE TABLE IF NOT EXISTS bot_outbox (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    platform        TEXT NOT NULL,
    chat_id         TEXT NOT NULL,
    user_id         INTEGER NOT NULL,
    conversation_id INTEGER NOT NULL,
    text            TEXT NOT NULL,
    state           TEXT NOT NULL DEFAULT 'queued' CHECK (state IN ('queued','sent','failed')),
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    created_at      REAL NOT NULL,
    last_error      TEXT NOT NULL DEFAULT ''
);
-- Event ids already handled, so a redelivered message is answered once.
-- Personal tokens for /mcp. Only a hash is stored; the token itself is shown once, when it is made.
CREATE TABLE IF NOT EXISTS access_tokens (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name         TEXT NOT NULL,
    token_sha256 TEXT NOT NULL UNIQUE,
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at   REAL NOT NULL,
    last_used_at TEXT
);
CREATE TABLE IF NOT EXISTS bot_events (
    id          TEXT PRIMARY KEY,
    received_at TEXT NOT NULL DEFAULT (datetime('now'))
);
-- Things the assistant proposed doing outside Company Brain. Nothing runs until its owner approves.
CREATE TABLE IF NOT EXISTS actions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    conversation_id INTEGER REFERENCES conversations(id) ON DELETE SET NULL,
    message_id      INTEGER,
    kind            TEXT NOT NULL,
    target          TEXT NOT NULL,
    title           TEXT NOT NULL,
    body            TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','executing','done','failed','cancelled','expired')),
    warning         TEXT NOT NULL DEFAULT '',
    result_url      TEXT NOT NULL DEFAULT '',
    result_ref      TEXT NOT NULL DEFAULT '',
    error           TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    decided_at      TEXT
);
-- Messages received over Totem. The reply is stored before it is sent, so a redelivery re-sends it instead of redoing the work.
CREATE TABLE IF NOT EXISTS totem_inbound (
    id              TEXT PRIMARY KEY,
    partner_id      INTEGER,
    conversation_id TEXT NOT NULL DEFAULT '',
    reply           TEXT,
    state           TEXT NOT NULL DEFAULT 'working' CHECK (state IN ('working','answered','done','skipped')),
    attempts        INTEGER NOT NULL DEFAULT 0,
    action_id       INTEGER,
    origin          TEXT NOT NULL DEFAULT '',     -- id of the original question when this one was forwarded to us
    received_at     TEXT NOT NULL DEFAULT (datetime('now'))
);
-- Questions we sent over Totem, so the reply is recognised as a reply and never answered.
CREATE TABLE IF NOT EXISTS totem_outbound (
    id              TEXT PRIMARY KEY,
    partner_id      INTEGER NOT NULL,
    message_id      TEXT NOT NULL DEFAULT '',
    conversation_id TEXT NOT NULL,
    reply           TEXT,
    question_sha256 TEXT NOT NULL DEFAULT '',
    receipt         TEXT NOT NULL DEFAULT '',     -- verified | unverified | none | invalid: why
    receipt_id      TEXT NOT NULL DEFAULT '',
    found           INTEGER,                      -- did they say they found anything (from their receipt)
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    state           TEXT NOT NULL DEFAULT 'queued',  -- queued | sent | failed
    question        TEXT NOT NULL DEFAULT '',
    user_id         INTEGER,
    cb_conversation_id INTEGER,                   -- where a late answer is to be shown
    late            INTEGER NOT NULL DEFAULT 0,   -- the person stopped waiting; deliver the answer when it comes
    late_at         REAL,
    delivered       INTEGER NOT NULL DEFAULT 0,
    expires_at      REAL,
    last_error      TEXT NOT NULL DEFAULT ''
);
-- Everything this company sends over Totem is written here first, then sent, and retried until accepted.
CREATE TABLE IF NOT EXISTS totem_outbox (
    id              TEXT PRIMARY KEY,             -- also the idempotency key, so a repeat can never duplicate
    kind            TEXT NOT NULL,                -- question | reply | ack | outcome
    path            TEXT NOT NULL,
    body            TEXT NOT NULL,
    ref             TEXT NOT NULL DEFAULT '',
    state           TEXT NOT NULL DEFAULT 'queued' CHECK (state IN ('queued','sent','failed','cancelled')),
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL DEFAULT 0,
    created_at      REAL NOT NULL,
    last_error      TEXT NOT NULL DEFAULT ''
);
-- Signed receipts for exchanges with partner companies: ones we issued and ones we were given. Hashes only, no content.
CREATE TABLE IF NOT EXISTS receipts (
    id                TEXT NOT NULL,                  -- SHA-256 of the signed body
    role              TEXT NOT NULL CHECK (role IN ('issued','received')),
    partner_id        INTEGER NOT NULL,
    kind              TEXT NOT NULL,
    seq               INTEGER NOT NULL,
    prev              TEXT NOT NULL DEFAULT '',
    exchange          TEXT NOT NULL,
    body              TEXT NOT NULL,
    signature         TEXT NOT NULL,
    counter_body      TEXT NOT NULL DEFAULT '',
    counter_signature TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (role, id)
);
CREATE UNIQUE INDEX IF NOT EXISTS receipts_issued_seq ON receipts (partner_id, seq) WHERE role = 'issued';
CREATE UNIQUE INDEX IF NOT EXISTS receipts_issued_event ON receipts (partner_id, exchange, kind) WHERE role = 'issued';
CREATE TABLE IF NOT EXISTS feedback (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    user_id    INTEGER NOT NULL REFERENCES users(id),
    rating     INTEGER NOT NULL CHECK (rating IN (-1, 1)),
    comment    TEXT NOT NULL DEFAULT '',
    ts         TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (message_id, user_id)
);
"""


def connect(path: str | None = None) -> sqlite3.Connection:
    path = path or settings.db_path
    if path != ":memory:":
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


# Columns added after the first release. Applied to old and new databases alike.
_ADDED_COLUMNS = [
    ("users", "manager_id", "INTEGER"),
    ("documents", "changed_at", "TEXT"),                     # when the source says it last changed (or when we saw it change)
    ("work_items", "role", "TEXT NOT NULL DEFAULT 'assignee'"),  # assignee | author                      # who this person reports to (reporting.py)
    ("users", "sso_subject", "TEXT"),                       # "<issuer>|<sub>" once linked to SSO
    ("documents", "connector", "TEXT NOT NULL DEFAULT ''"),  # '' = added by hand
    ("documents", "external_id", "TEXT"),
    ("documents", "url", "TEXT NOT NULL DEFAULT ''"),
    ("documents", "external_version", "TEXT NOT NULL DEFAULT ''"),
    ("documents", "synced_at", "TEXT"),
    ("partners", "totem_address", "TEXT NOT NULL DEFAULT ''"),  # their agent's address on Totem, if reached that way
    ("partners", "contact_user_id", "INTEGER"),
    ("totem_outbound", "question_sha256", "TEXT NOT NULL DEFAULT ''"),
    ("totem_outbound", "receipt", "TEXT NOT NULL DEFAULT ''"),
    ("totem_outbound", "receipt_id", "TEXT NOT NULL DEFAULT ''"),
    ("totem_outbound", "found", "INTEGER"),
    ("bot_chats", "reference", "TEXT NOT NULL DEFAULT ''"),
    ("partners", "role", "TEXT NOT NULL DEFAULT 'partner'"),   # partner | exchange (the relay, as a member sees it) | member (as the relay sees it)
    ("actions", "resolution_doc_id", "INTEGER"),
    ("totem_outbound", "state", "TEXT NOT NULL DEFAULT 'sent'"),
    ("totem_outbound", "question", "TEXT NOT NULL DEFAULT ''"),
    ("totem_outbound", "user_id", "INTEGER"),
    ("totem_outbound", "cb_conversation_id", "INTEGER"),
    ("totem_outbound", "late", "INTEGER NOT NULL DEFAULT 0"),
    ("totem_outbound", "late_at", "REAL"),
    ("totem_outbound", "delivered", "INTEGER NOT NULL DEFAULT 1"),
    ("totem_outbound", "expires_at", "REAL"),
    ("totem_outbound", "last_error", "TEXT NOT NULL DEFAULT ''"),
    ("totem_inbound", "origin", "TEXT NOT NULL DEFAULT ''"),
    ("memories", "last_used_at", "TEXT"),                                                    # saved or recalled by the assistant; NULL = never since saving
    ("partners", "onward_max_classification", "INTEGER NOT NULL DEFAULT -1"),               # who here approves what they ask to have done                     # last time permissions were re-checked at the source
]


def _migrate(conn: sqlite3.Connection) -> None:
    for table, column, decl in _ADDED_COLUMNS:
        existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    acl_sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'document_acl'").fetchone()["sql"]
    if "'email'" not in acl_sql:  # widen the CHECK constraint (SQLite needs a table rebuild)
        conn.executescript("""
            ALTER TABLE document_acl RENAME TO document_acl_old;
            CREATE TABLE document_acl (
                doc_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
                kind   TEXT NOT NULL CHECK (kind IN ('everyone','team','role','user','email','group')),
                ref    TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (doc_id, kind, ref)
            );
            INSERT INTO document_acl SELECT doc_id, kind, ref FROM document_acl_old;
            DROP TABLE document_acl_old;
        """)
    conn.executescript("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_documents_external ON documents(external_id) WHERE external_id IS NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_users_sso ON users(sso_subject) WHERE sso_subject IS NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_group_member ON external_group_members(member_email);
    """)


def init(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    _migrate(conn)
    conn.commit()
