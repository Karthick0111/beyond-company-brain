"""Runtime settings, read from environment variables (see .env.example)."""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass


def _list(name: str) -> tuple[str, ...]:
    return tuple(x.strip().lower().lstrip("#") for x in os.environ.get(name, "").split(",") if x.strip())


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    company_name: str
    db_path: str
    secret_key: str
    secret_key_is_ephemeral: bool
    token_ttl_minutes: int
    # LLM
    llm_mode: str  # "auto" (use Claude, fall back to offline if no credentials) | "off"
    model: str
    effort: str
    refusal_fallback: bool
    max_agent_steps: int
    # Guardrails
    rate_limit_per_minute: int
    max_message_chars: int
    retention_days: int  # 0 = keep conversations forever
    memory_keep_days: int  # memories nobody has used for this long are deleted; 0 = keep forever
    exchange_keep_days: int  # relay: how long it keeps who asked, who answered and who reported what
    # Demo data
    seed_demo: bool
    demo_company: str  # which demo dataset CB_SEED_DEMO loads: "acme" | "borealis" | "cirrus"
    actions_jira_projects: tuple[str, ...]
    actions_jira_issue_type: str
    actions_github_repos: tuple[str, ...]
    actions_linear_teams: tuple[str, ...]
    actions_servicenow_groups: tuple[str, ...]  # assignment group names an incident may be created for
    actions_max_classification: int
    totem_base_url: str
    totem_api_key: str
    totem_api_key_file: str
    totem_poll_seconds: float
    totem_request_action: str  # "kind:target" an approved partner request is filed as, e.g. "jira:ops"
    federation_name: str  # this company's name to partner companies; empty = federation off
    federation_timeout_s: float
    federation_breaker_cooldown_s: float
    smtp_host: str
    smtp_port: int
    smtp_security: str  # starttls | ssl | none
    smtp_username: str
    smtp_password: str
    smtp_from: str
    alert_emails: tuple[str, ...]  # who gets operational alerts; empty = every active administrator
    helpdesk_routes: dict  # what a question about a kind of system becomes: {"vpn": "jira:infra", "default": "jira:it"}
    community_auto: bool  # ask similar companies (through the relay) when our own documents have no answer
    community_threshold: float  # share of the asker's setup facts we must share to count as similar
    exchange_min_members: int  # relay: other members needed before a question is passed on
    exchange_wait_s: float  # relay: how long to wait for members
    exchange_alert_members: int  # relay: different members with the same problem before the others are warned
    exchange_alert_hours: float  # relay: how far back "the same problem" is looked for
    exchange_same_problem: float  # relay: how alike two questions must be (0-1) to count as the same problem
    community_advisories: str  # warnings from the relay: review (an administrator publishes) | auto | off
    anonymize_terms: tuple[str, ...]  # extra names (products, offices, projects) to strip from anything sent to other companies
    network_check_hosts: tuple[str, ...]  # host[:port] entries used only to tell "our network is down" from "a partner is down"
    federation_inbound_per_minute: int
    demo_password: str
    # Sign-in
    public_url: str  # e.g. https://brain.example.com (required for SSO)
    mcp: bool  # serve /mcp so other AI assistants can search on a person's behalf
    mcp_max_classification: int  # nothing above this leaves through /mcp, whatever the person's clearance
    mcp_token_days: int
    password_login: bool
    oidc_issuer: str
    oidc_client_id: str
    oidc_client_secret: str
    oidc_provider_name: str
    oidc_scopes: str
    oidc_allowed_domains: tuple[str, ...]
    oidc_auto_provision: bool
    oidc_default_role: str
    oidc_groups_claim: str
    oidc_manager_claim: str  # claim holding the email of the person's manager
    oidc_role_claim: str
    oidc_require_verified_email: bool
    # Search
    embeddings: str  # "local" (semantic + keyword) | "off" (keyword only)
    embedding_model: str
    semantic_min_score: float
    rerank: str  # "local" (re-order the best candidates with a small cross-encoder) | "off"
    rerank_model: str
    # Connectors
    company_domains: tuple[str, ...]
    sync_interval_minutes: int  # 0 = only sync when an admin asks
    connector_max_staleness_hours: int  # hide connector content not re-checked within this window; 0 = never hide
    gdrive_service_account_file: str
    gdrive_impersonate: str
    gdrive_drive_id: str
    gdrive_classification: int
    gdrive_max_file_mb: int
    gdrive_link_shared_as_everyone: bool
    confluence_url: str
    confluence_email: str
    confluence_api_token: str
    confluence_spaces: tuple[str, ...]
    confluence_classification: int
    github_token: str
    github_org: str
    github_repos: tuple[str, ...]
    github_user_map: str
    github_lookback_days: int
    github_classification: int
    github_api_url: str
    email_provider: str  # microsoft | google
    email_mailboxes: str  # "it-help@co.com=team:it; announce@co.com=everyone; someone@co.com"
    email_tenant_id: str
    email_client_id: str
    email_client_secret: str
    email_service_account_file: str
    email_lookback_days: int
    email_max_messages: int  # per mailbox, newest first
    email_classification: int
    servicenow_url: str
    servicenow_username: str
    servicenow_password: str
    servicenow_api_key: str
    servicenow_sources: tuple[str, ...]  # incidents, knowledge
    servicenow_incident_access: str  # everyone (default: fixes are for all, in a reduced form) | mirror
    team_update_days: int  # how far back a manager's team update looks
    topic_update_days: int  # how far back "what is the latest on X" looks
    servicenow_incident_roles: tuple[str, ...]  # roles that may read every incident
    servicenow_incident_query: str  # extra encoded query for incidents
    servicenow_lookback_days: int
    servicenow_knowledge_bases: tuple[str, ...]  # titles to index; empty = all
    servicenow_open_knowledge_bases: tuple[str, ...]  # titles with no read criteria that every ServiceNow user may read
    servicenow_classification: int
    linear_api_key: str
    linear_teams: tuple[str, ...]
    linear_lookback_days: int
    linear_classification: int
    msteams_tenant_id: str
    msteams_client_id: str
    msteams_client_secret: str
    msteams_teams: tuple[str, ...]
    msteams_lookback_days: int
    msteams_classification: int
    sharepoint_tenant_id: str
    sharepoint_client_id: str
    sharepoint_cert_file: str
    sharepoint_sites: tuple[str, ...]
    sharepoint_onedrive: str
    sharepoint_onedrive_users: tuple[str, ...]
    sharepoint_link_shared_as_everyone: bool
    sharepoint_max_file_mb: int
    sharepoint_classification: int
    jira_url: str
    jira_email: str
    jira_api_token: str
    jira_projects: tuple[str, ...]
    jira_jql: str
    jira_lookback_days: int
    jira_classification: int
    notion_token: str
    notion_access: str
    notion_classification: int
    notion_version: str
    slack_bot_token: str
    slack_signing_secret: str  # bot: verifies that events really come from Slack
    slack_team_id: str         # bot: the one workspace it serves
    teams_bot_app_id: str
    teams_bot_app_secret: str
    teams_bot_tenant_id: str
    slack_channels: tuple[str, ...]
    slack_lookback_days: int
    slack_classification: int

    @classmethod
    def from_env(cls) -> "Settings":
        secret = os.environ.get("CB_SECRET_KEY", "")
        ephemeral = not secret
        if ephemeral:
            # Dev convenience only: sessions are invalidated on every restart.
            secret = secrets.token_urlsafe(48)
        return cls(
            company_name=os.environ.get("CB_COMPANY_NAME", "Your Company"),
            db_path=os.environ.get("CB_DB_PATH", "data/company_brain.db"),
            secret_key=secret,
            secret_key_is_ephemeral=ephemeral,
            token_ttl_minutes=int(os.environ.get("CB_TOKEN_TTL_MINUTES", "480")),
            llm_mode=os.environ.get("CB_LLM", "auto").lower(),
            model=os.environ.get("CB_MODEL", "claude-opus-5-5"),
            effort=os.environ.get("CB_EFFORT", "medium"),
            refusal_fallback=_bool("CB_REFUSAL_FALLBACK", True),
            max_agent_steps=int(os.environ.get("CB_MAX_AGENT_STEPS", "8")),
            rate_limit_per_minute=int(os.environ.get("CB_RATE_LIMIT_PER_MIN", "20")),
            max_message_chars=int(os.environ.get("CB_MAX_MESSAGE_CHARS", "8000")),
            retention_days=int(os.environ.get("CB_RETENTION_DAYS", "0")),
            memory_keep_days=max(0, int(os.environ.get("CB_MEMORY_KEEP_DAYS", "365"))),
            exchange_keep_days=max(1, int(os.environ.get("CB_EXCHANGE_KEEP_DAYS", "30"))),
            seed_demo=_bool("CB_SEED_DEMO", False),
            demo_company=os.environ.get("CB_DEMO_COMPANY", "acme").strip().lower(),
            actions_jira_projects=_list("CB_ACTIONS_JIRA_PROJECTS"),
            actions_jira_issue_type=os.environ.get("CB_ACTIONS_JIRA_ISSUE_TYPE", "Task"),
            actions_github_repos=_list("CB_ACTIONS_GITHUB_REPOS"),
            actions_linear_teams=_list("CB_ACTIONS_LINEAR_TEAMS"),
            actions_servicenow_groups=_list("CB_ACTIONS_SERVICENOW_GROUPS"),
            actions_max_classification=int(os.environ.get("CB_ACTIONS_MAX_CLASSIFICATION", "1")),
            totem_base_url=os.environ.get("CB_TOTEM_BASE_URL", "https://totemlayer.com"),
            totem_api_key=os.environ.get("CB_TOTEM_API_KEY", ""),
            totem_api_key_file=os.environ.get("CB_TOTEM_API_KEY_FILE", ""),
            totem_poll_seconds=float(os.environ.get("CB_TOTEM_POLL_SECONDS", "5")),
            totem_request_action=os.environ.get("CB_TOTEM_REQUEST_ACTION", "").strip().lower(),
            federation_name=os.environ.get("CB_FEDERATION_NAME", "").strip().lower(),
            federation_timeout_s=float(os.environ.get("CB_FEDERATION_TIMEOUT_S", "10")),
            federation_breaker_cooldown_s=float(os.environ.get("CB_FEDERATION_BREAKER_COOLDOWN_S", "30")),
            smtp_host=os.environ.get("CB_SMTP_HOST", "").strip(),
            smtp_port=int(os.environ.get("CB_SMTP_PORT", "587")),
            smtp_security=os.environ.get("CB_SMTP_SECURITY", "starttls").strip().lower(),
            smtp_username=os.environ.get("CB_SMTP_USERNAME", ""),
            smtp_password=os.environ.get("CB_SMTP_PASSWORD", ""),
            smtp_from=os.environ.get("CB_SMTP_FROM", "").strip(),
            alert_emails=tuple(e.strip().lower() for e in os.environ.get("CB_ALERT_EMAILS", "").split(",") if e.strip()),
            helpdesk_routes={k.strip().lower(): v.strip().lower() for k, _, v in
                             (pair.partition("=") for pair in os.environ.get("CB_HELPDESK_ROUTES", "").split(",")) if k.strip() and v.strip()},
            community_auto=os.environ.get("CB_COMMUNITY_AUTO", "1") != "0",
            community_threshold=float(os.environ.get("CB_COMMUNITY_THRESHOLD", "0.5")),
            exchange_min_members=int(os.environ.get("CB_EXCHANGE_MIN_MEMBERS", "2")),
            exchange_wait_s=float(os.environ.get("CB_EXCHANGE_WAIT_S", "8")),
            exchange_alert_members=max(2, int(os.environ.get("CB_EXCHANGE_ALERT_MEMBERS", "3"))),
            exchange_alert_hours=float(os.environ.get("CB_EXCHANGE_ALERT_HOURS", "24")),
            exchange_same_problem=float(os.environ.get("CB_EXCHANGE_SAME_PROBLEM", "0.87")),
            community_advisories=(os.environ.get("CB_COMMUNITY_ADVISORIES", "review").strip().lower() if os.environ.get("CB_COMMUNITY_ADVISORIES", "review").strip().lower()
                                  in ("review", "auto", "off") else "review"),
            anonymize_terms=tuple(t.strip() for t in os.environ.get("CB_ANONYMIZE_TERMS", "").split(",") if t.strip()),
            network_check_hosts=tuple(h.strip() for h in os.environ.get("CB_NETWORK_CHECK_HOSTS", "").split(",") if h.strip()),
            federation_inbound_per_minute=int(os.environ.get("CB_FEDERATION_INBOUND_PER_MIN", "30")),
            demo_password=os.environ.get("CB_DEMO_PASSWORD", ""),
            public_url=os.environ.get("CB_PUBLIC_URL", "").rstrip("/"),
            mcp=os.environ.get("CB_MCP", "off").strip().lower() in ("on", "1", "true", "yes"),
            mcp_max_classification=min(3, max(0, int(os.environ.get("CB_MCP_MAX_CLASSIFICATION", "1")))),
            mcp_token_days=min(366, max(1, int(os.environ.get("CB_MCP_TOKEN_DAYS", "90")))),
            password_login=_bool("CB_PASSWORD_LOGIN", True),
            oidc_issuer=os.environ.get("CB_OIDC_ISSUER", "").rstrip("/"),
            oidc_client_id=os.environ.get("CB_OIDC_CLIENT_ID", ""),
            oidc_client_secret=os.environ.get("CB_OIDC_CLIENT_SECRET", ""),
            oidc_provider_name=os.environ.get("CB_OIDC_PROVIDER_NAME", "SSO"),
            oidc_scopes=os.environ.get("CB_OIDC_SCOPES", "openid email profile"),
            oidc_allowed_domains=_list("CB_OIDC_ALLOWED_DOMAINS"),
            oidc_auto_provision=_bool("CB_OIDC_AUTO_PROVISION", True),
            oidc_default_role=os.environ.get("CB_OIDC_DEFAULT_ROLE", "employee"),
            oidc_groups_claim=os.environ.get("CB_OIDC_GROUPS_CLAIM", ""),
            oidc_role_claim=os.environ.get("CB_OIDC_ROLE_CLAIM", ""),
            oidc_manager_claim=os.environ.get("CB_OIDC_MANAGER_CLAIM", ""),
            team_update_days=max(1, int(os.environ.get("CB_TEAM_UPDATE_DAYS", "14"))),
            topic_update_days=max(1, int(os.environ.get("CB_TOPIC_UPDATE_DAYS", "30"))),
            oidc_require_verified_email=_bool("CB_OIDC_REQUIRE_VERIFIED_EMAIL", True),
            embeddings=os.environ.get("CB_EMBEDDINGS", "local").lower(),
            embedding_model=os.environ.get("CB_EMBEDDING_MODEL", "BAAI/bge-small-en-v1.5"),
            semantic_min_score=float(os.environ.get("CB_SEMANTIC_MIN_SCORE", "0.5")),
            rerank=os.environ.get("CB_RERANK", "local").lower(),
            rerank_model=os.environ.get("CB_RERANK_MODEL", "Xenova/ms-marco-MiniLM-L-6-v2"),
            company_domains=_list("CB_COMPANY_DOMAINS") or _list("CB_OIDC_ALLOWED_DOMAINS"),
            sync_interval_minutes=int(os.environ.get("CB_SYNC_INTERVAL_MINUTES", "60")),
            connector_max_staleness_hours=int(os.environ.get("CB_CONNECTOR_MAX_STALENESS_HOURS", "48")),
            gdrive_service_account_file=os.environ.get("CB_GDRIVE_SERVICE_ACCOUNT_FILE", ""),
            gdrive_impersonate=os.environ.get("CB_GDRIVE_IMPERSONATE", ""),
            gdrive_drive_id=os.environ.get("CB_GDRIVE_DRIVE_ID", ""),
            gdrive_classification=int(os.environ.get("CB_GDRIVE_CLASSIFICATION", "1")),
            gdrive_max_file_mb=int(os.environ.get("CB_GDRIVE_MAX_FILE_MB", "25")),
            gdrive_link_shared_as_everyone=_bool("CB_GDRIVE_LINK_SHARED_AS_EVERYONE", False),
            confluence_url=os.environ.get("CB_CONFLUENCE_URL", "").rstrip("/"),
            confluence_email=os.environ.get("CB_CONFLUENCE_EMAIL", ""),
            confluence_api_token=os.environ.get("CB_CONFLUENCE_API_TOKEN", ""),
            confluence_spaces=_list("CB_CONFLUENCE_SPACES"),
            confluence_classification=int(os.environ.get("CB_CONFLUENCE_CLASSIFICATION", "1")),
            github_token=os.environ.get("CB_GITHUB_TOKEN", ""),
            github_org=os.environ.get("CB_GITHUB_ORG", "").strip(),
            github_repos=_list("CB_GITHUB_REPOS"),
            github_user_map=os.environ.get("CB_GITHUB_USER_MAP", ""),
            github_lookback_days=int(os.environ.get("CB_GITHUB_LOOKBACK_DAYS", "365")),
            github_classification=int(os.environ.get("CB_GITHUB_CLASSIFICATION", "1")),
            github_api_url=os.environ.get("CB_GITHUB_API_URL", "https://api.github.com"),
            email_provider=os.environ.get("CB_EMAIL_PROVIDER", "").strip().lower(),
            email_mailboxes=os.environ.get("CB_EMAIL_MAILBOXES", ""),
            email_tenant_id=os.environ.get("CB_EMAIL_TENANT_ID", "").strip(),
            email_client_id=os.environ.get("CB_EMAIL_CLIENT_ID", "").strip(),
            email_client_secret=os.environ.get("CB_EMAIL_CLIENT_SECRET", ""),
            email_service_account_file=os.environ.get("CB_EMAIL_SERVICE_ACCOUNT_FILE", "").strip(),
            email_lookback_days=int(os.environ.get("CB_EMAIL_LOOKBACK_DAYS", "90")),
            email_max_messages=int(os.environ.get("CB_EMAIL_MAX_MESSAGES", "5000")),
            email_classification=int(os.environ.get("CB_EMAIL_CLASSIFICATION", "1")),
            servicenow_url=os.environ.get("CB_SERVICENOW_URL", "").rstrip("/"),
            servicenow_username=os.environ.get("CB_SERVICENOW_USERNAME", ""),
            servicenow_password=os.environ.get("CB_SERVICENOW_PASSWORD", ""),
            servicenow_api_key=os.environ.get("CB_SERVICENOW_API_KEY", ""),
            servicenow_sources=_list("CB_SERVICENOW_SOURCES") or ("incidents", "knowledge"),
            servicenow_incident_access="mirror" if os.environ.get("CB_SERVICENOW_INCIDENT_ACCESS", "everyone").strip().lower() == "mirror" else "everyone",
            servicenow_incident_roles=tuple(x.strip().lower() for x in os.environ.get("CB_SERVICENOW_INCIDENT_ROLES", "itil").split(",") if x.strip()),
            servicenow_incident_query=os.environ.get("CB_SERVICENOW_INCIDENT_QUERY", "").strip().strip("^"),
            servicenow_lookback_days=int(os.environ.get("CB_SERVICENOW_LOOKBACK_DAYS", "365")),
            servicenow_knowledge_bases=_list("CB_SERVICENOW_KNOWLEDGE_BASES"),
            servicenow_open_knowledge_bases=_list("CB_SERVICENOW_OPEN_KNOWLEDGE_BASES"),
            servicenow_classification=int(os.environ.get("CB_SERVICENOW_CLASSIFICATION", "1")),
            linear_api_key=os.environ.get("CB_LINEAR_API_KEY", ""),
            linear_teams=_list("CB_LINEAR_TEAMS"),
            linear_lookback_days=int(os.environ.get("CB_LINEAR_LOOKBACK_DAYS", "365")),
            linear_classification=int(os.environ.get("CB_LINEAR_CLASSIFICATION", "1")),
            msteams_tenant_id=os.environ.get("CB_MSTEAMS_TENANT_ID", "").strip(),
            msteams_client_id=os.environ.get("CB_MSTEAMS_CLIENT_ID", "").strip(),
            msteams_client_secret=os.environ.get("CB_MSTEAMS_CLIENT_SECRET", ""),
            msteams_teams=_list("CB_MSTEAMS_TEAMS"),
            msteams_lookback_days=int(os.environ.get("CB_MSTEAMS_LOOKBACK_DAYS", "30")),
            msteams_classification=int(os.environ.get("CB_MSTEAMS_CLASSIFICATION", "1")),
            sharepoint_tenant_id=os.environ.get("CB_SHAREPOINT_TENANT_ID", "").strip(),
            sharepoint_client_id=os.environ.get("CB_SHAREPOINT_CLIENT_ID", "").strip(),
            sharepoint_cert_file=os.environ.get("CB_SHAREPOINT_CERT_FILE", "").strip(),
            sharepoint_sites=tuple(s.rstrip("/") for s in _list("CB_SHAREPOINT_SITES")),
            sharepoint_onedrive=(os.environ.get("CB_SHAREPOINT_ONEDRIVE", "").strip().lower() or "shared"),
            sharepoint_onedrive_users=_list("CB_SHAREPOINT_ONEDRIVE_USERS"),
            sharepoint_link_shared_as_everyone=_bool("CB_SHAREPOINT_LINK_SHARED_AS_EVERYONE", False),
            sharepoint_max_file_mb=int(os.environ.get("CB_SHAREPOINT_MAX_FILE_MB", "25")),
            sharepoint_classification=int(os.environ.get("CB_SHAREPOINT_CLASSIFICATION", "1")),
            jira_url=os.environ.get("CB_JIRA_URL", "").rstrip("/"),
            jira_email=os.environ.get("CB_JIRA_EMAIL", ""),
            jira_api_token=os.environ.get("CB_JIRA_API_TOKEN", ""),
            jira_projects=_list("CB_JIRA_PROJECTS"),
            jira_jql=os.environ.get("CB_JIRA_JQL", "").strip(),
            jira_lookback_days=int(os.environ.get("CB_JIRA_LOOKBACK_DAYS", "365")),
            jira_classification=int(os.environ.get("CB_JIRA_CLASSIFICATION", "1")),
            notion_token=os.environ.get("CB_NOTION_TOKEN", ""),
            notion_access=os.environ.get("CB_NOTION_ACCESS", ""),
            notion_classification=int(os.environ.get("CB_NOTION_CLASSIFICATION", "1")),
            notion_version=os.environ.get("CB_NOTION_VERSION", "2022-06-28"),
            slack_bot_token=os.environ.get("CB_SLACK_BOT_TOKEN", ""),
            slack_signing_secret=os.environ.get("CB_SLACK_SIGNING_SECRET", ""),
            slack_team_id=os.environ.get("CB_SLACK_TEAM_ID", "").strip(),
            teams_bot_app_id=os.environ.get("CB_TEAMS_BOT_APP_ID", "").strip(),
            teams_bot_app_secret=os.environ.get("CB_TEAMS_BOT_APP_SECRET", ""),
            teams_bot_tenant_id=os.environ.get("CB_TEAMS_BOT_TENANT_ID", "").strip(),
            slack_channels=_list("CB_SLACK_CHANNELS"),
            slack_lookback_days=int(os.environ.get("CB_SLACK_LOOKBACK_DAYS", "30")),
            slack_classification=int(os.environ.get("CB_SLACK_CLASSIFICATION", "1")),
        )


settings = Settings.from_env()
