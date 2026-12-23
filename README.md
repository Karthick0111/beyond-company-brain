# Beyond Company Brain

*Called Company Brain for short in the rest of this page.*

An independent, self-hosted company agent with memory. Employees chat with it; it answers from company
knowledge and remembers things across conversations, but **only ever with what that person's
job role and teams allow them to see**. One container, one data volume, no other services.

And it goes **beyond the company brain**: when your own company has no answer, it asks the
assistants of other companies that run a similar setup, without naming your company, the
person asking, or the company that answers. It reaches them through a connector to the
[Totem](#totem-agent-network) agent network.

### The company brain

- **Access control by role and team.** Every answer is built only from documents that person
  may read; confidential data is never shown to someone without access, and an administrator
  is not a way around that. See [How access control works](#how-access-control-works).
- **A personal assistant for every person in every team, in one chat.** Ask "what's the latest
  on project X?" and get an update from wherever the work lives (tickets, code, chat, pages,
  email), newest first. Each person gets what their own access allows, so two people asking
  the same question get different updates. See [Updates in chat](#updates-in-chat-each-person-with-their-own-access).
- **Fixes are for everyone, a team's progress is for its managers.** A resolved problem and its
  fix can be found by every employee. What a person is working on is shown, as an update, only
  to the managers above them.
- **Company knowledge from where it lives.** Connectors for Google Drive (including PDF and
  Office files), Slack, Confluence, Notion, Jira, GitHub, Linear, Microsoft Teams, SharePoint
  and OneDrive, ServiceNow and named mailboxes, each keeping the source's own permissions.
  See [Connectors](#connectors).
- **Search by meaning and by keyword**, with sources cited on every answer. See [Search](#search).
- **Single sign-on**, and **Slack and Teams bots** that answer only in a private chat.
- **An MCP server**, so another AI assistant can search it as you, under the same rules. See
  [Use it from another AI assistant (MCP)](#use-it-from-another-ai-assistant-mcp).
- **Actions with approval.** It can draft a ticket; a person approves before anything is created.
- **Responsible AI.** Redaction of secrets and personal data, defence against instructions
  hidden in documents, an audit log, rate limits, and a leak test you can run yourself. See
  [Responsible AI](#responsible-ai).

### Beyond the company brain

What happens when an employee reports a problem:

1. **Inside first.** It answers from what the company already knows, within that person's access.
2. **Then beyond.** If nothing inside answers it, the question goes, with names removed, to
   companies with a similar setup. A fix comes back with a track record: how many companies
   tried it and whether it worked.
3. **Then your own IT.** If nobody has an answer, it drafts a ticket for the right team, and
   records the fix once a person resolves it, so the next person is answered at once.
4. **Before you ask.** When several similar companies hit the same problem, the others are
   warned, so the fix is waiting before their first employee runs into it.

Several products do the company-brain half. The beyond half is what is new here; see
[Help from similar companies](#help-from-similar-companies-anonymous).

### How it relates to Totem

Company Brain is its own product. It is not part of Totem, and is not affiliated with or
endorsed by Totem.

- **It runs without Totem.** Everything under "The company brain" works on its own, and two
  companies can also be connected directly, with signed receipts both sides can verify.
- **Totem is a connection, like the others.** Setting `CB_TOTEM_API_KEY` registers this
  assistant as one agent on the network, alongside whatever other agents are there. Totem
  decides who may message it; Company Brain decides what each of them may learn or ask for.
- **The network is what makes "beyond" possible.** Reaching companies you have no direct link
  to, anonymously, needs a shared network and a neutral party in the middle (the relay). In
  this project the relay is just another Company Brain instance in a different role. It is
  the one party that knows who asked and who answered, so it is better run by someone every
  member already trusts, such as the network's operator, than by any one member.

All of the Totem side has been run between simulated companies on a stand-in for Totem
([twoco/fake_totem.py](twoco/fake_totem.py)), not yet on Totem itself.

## How a company uses it

**1. IT sets it up, once**

- **Install it.** One container with one data folder, on the company's own server or cloud.
  Company data stays there. See [Run it](#run-it).
- **Connect sign-in**, so people log in with their work account and their role and teams come
  across. See [Single sign-on](#single-sign-on).
- **Connect the knowledge.** Switch on the [connectors](#connectors) the company uses. Each
  keeps the source's own permissions, so nobody gains access they did not have.
- **Add a Claude API key** so answers are written and not just quoted.
- **Say where tickets go** with `CB_HELPDESK_ROUTES`, for example VPN problems to the network
  team in ServiceNow.

**2. Employees use it, daily**

- They ask in the web app, or by messaging the bot in Slack or Teams.
- They get an answer with sources, built only from what their role allows. Two people asking
  the same question can get different answers.
- If nothing answers a problem, it drafts a ticket for the right team. The employee approves
  it before anything is created.
- When IT resolves the ticket, the fix is recorded, so the next person gets it at once.
- Anyone asks "what's the latest on project X?" in the same chat and gets an update from every
  system they may read. A manager asks "what is my team working on?" and gets it for the people
  who report to them; nobody outside that reporting line does.
- People who use Claude or another assistant can connect it over
  [MCP](#use-it-from-another-ai-assistant-mcp) with a personal token.

**3. The company joins a network, if it wants the "beyond" part**

- IT registers the assistant on Totem with `CB_TOTEM_API_KEY` and lists a relay.
- From then on, a problem the company cannot answer is put anonymously to companies with a
  similar setup. A fix comes back with a track record, and employees report whether it worked.
- The administrator gets early warnings when several similar companies hit the same problem,
  and chooses which to publish.
- The administrator also chooses which of the company's own recorded fixes to share back.

**Ongoing, for administrators:** review warnings, approve what is shared, read the audit log,
manage users, and run the leak test after permission changes.

**Where this stands.** Stages 1 and 2 are built and tested with sample data and simulated
services; no connector, bot, sign-on provider or Claude-written answer has been run against
the real thing yet. Stage 3 also needs what does not exist yet: a relay run by someone the
members trust, and enough similar companies on it to be useful. One company alone gets
nothing from it. The realistic path for a first customer is to adopt stages 1 and 2 on their
own merits and gain stage 3 as other companies join.

## Screenshots

The same question, two people. An HR manager asks about salary bands and gets the
Confidential salary document:

![An HR manager asks about salary bands and the answer includes the Salary Bands document](docs/screenshots/hr-manager-salary-bands.jpg)

A sales rep asks the same thing and that document is simply not there for them:

![A sales rep asks about salary bands and the Salary Bands document is absent](docs/screenshots/sales-rep-salary-bands.jpg)

The administrator's view of the part that goes beyond the company: the setup used to find
similar companies, and a warning from three of them waiting for review:

![Admin screen showing the company's setup profile and a warning from similar companies with a fix and its track record](docs/screenshots/admin-warnings-from-similar-companies.jpg)

The same chat, asked for the latest on a project. The answer is drawn from GitHub, Slack, Jira
and email, newest first. A colleague in sales asking the same question gets only the last two,
because the pull request and the channel are not open to them:

![The chat answering "What's the latest update on project Kestrel?" with dated items from GitHub, Slack, Jira and email](docs/screenshots/chat-latest-on-a-project.jpg)

These were taken from the sample company running locally without Claude credentials, so the
chat shows quoted passages (search-only mode) rather than a written answer. The warning and
setup rows in the admin screenshot, and the Kestrel project items, are sample data entered
for the pictures.

## Run it

```bash
cp .env.example .env        # then fill in CB_SECRET_KEY, CB_DEMO_PASSWORD and ANTHROPIC_API_KEY
docker compose up --build   # http://localhost:8000
```

Without Docker:

```bash
uv sync
uv run uvicorn app.main:app --env-file .env --port 8000
```

With `CB_SEED_DEMO=1` a sample company is created on first start. Sign in as any of these with
the password you set in `CB_DEMO_PASSWORD`:

| Account | Role (clearance) | Teams | Try asking |
|---|---|---|---|
| `erin@acme.test` | employee (Internal) | sales | salary bands → finds nothing |
| `alice@acme.test` | engineer (Internal) | engineering | on-call runbook → answers; roadmap → nothing (needs Confidential) |
| `bob@acme.test` | hr_manager (Confidential) | people | salary bands → answers |
| `carol@acme.test` | finance_manager (Confidential) | finance | Q3 results → answers |
| `dave@acme.test` | executive (Restricted) | leadership, finance | acquisitions → answers |
| `admin@acme.test` | it_admin (Internal), admin | none | manages users and audit log, cannot read HR/finance docs |

No Claude credentials? The app still runs in **search-only mode** (same access rules, passages
instead of written answers). Set `CB_LLM=off` to force that mode so nothing leaves your network.

## How access control works

A person can read a document only if **both** are true:

1. **Need-to-know.** The document is shared with everyone, one of their teams, their role, or
   them personally. A new document is owner-only until shared.
2. **Clearance.** Their role's clearance (Public < Internal < Confidential < Restricted) is at
   least the document's classification.

Design choices that follow from the research (Glean, Onyx, OpenFGA, AWS and OWASP guidance all
converge on the first one):

- **Filter before retrieval, not after.** The permission check is part of the search SQL
  (`app/access.py`, `app/knowledge.py`). Forbidden text is never loaded, so it cannot reach the
  model, a citation, or an error message. Nothing depends on the model "agreeing" to keep a secret.
- **Identity comes from the session, never from the request or the model.** Tools are bound
  server-side to the signed-in user.
- **No existence leaks.** "Forbidden" and "doesn't exist" return the identical response; only the
  audit log records the difference.
- **Permissions are read live.** Role/team changes and deactivation apply on the next request,
  including to already-signed-in sessions.
- **Admin is not a content bypass.** Admins manage people and review activity. They do not get to
  read documents they aren't otherwise entitled to.
- **Memory can't launder secrets.** A memory inherits the highest classification its conversation
  has touched, so a cleared user can't accidentally save confidential content where less-cleared
  teammates will recall it.

## Search

Search blends two signals, and both only ever look at passages from documents the asker may read:

- **Meaning.** Each passage is embedded by a small model that runs inside the app
  (`BAAI/bge-small-en-v1.5` via fastembed, CPU only). "How much vacation do I get" finds the Paid
  Time Off policy even though it never says "vacation". No document or question text is sent to
  an outside embedding service.
- **Keywords.** Exact terms (a project name, an error code, `fleetctl`) still win on precision.
- **Reranking.** The best dozen candidates are re-ordered by a second small local model that reads
  the question and the passage together, which settles close calls. `CB_RERANK=off` disables it.

Each result is also graded as a strong or weak match. When every result is weak the assistant is
told so, and says it is not sure instead of presenting a loose match as the answer.

How access control is kept: the set of permitted passages is selected in SQL first, and
similarity is computed over those rows alone, so a restricted document cannot influence the
results, even as a near miss. Permission changes apply on the next query; the in-memory vector
cache holds vectors, not access decisions.

Operational notes:

- Existing documents are embedded in the background on first start, and new ones as they arrive.
  The Admin screen shows progress. `python -m app.reindex` does it on demand.
- Changing `CB_EMBEDDING_MODEL` re-embeds everything automatically. The default model is
  English-focused; for other languages use a multilingual model that fastembed supports (for
  example `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`) and re-check
  `CB_SEMANTIC_MIN_SCORE`, because score ranges differ between models.
- If the model can't load, search falls back to keywords and logs a warning.
- Vectors are held in memory (about 1.5 KB per passage) and compared directly, which is fast up
  to a few hundred thousand passages. Beyond that, move to a vector index.
- `CB_EMBEDDINGS=off` gives keyword-only search and a lighter footprint.

## Single sign-on

Any OpenID Connect provider works (Google Workspace, Okta, Microsoft Entra ID, Auth0, Keycloak).

1. In your provider, register a web application with redirect URI
   `<CB_PUBLIC_URL>/api/auth/sso/callback`.
2. Set `CB_PUBLIC_URL`, `CB_OIDC_ISSUER`, `CB_OIDC_CLIENT_ID`, `CB_OIDC_CLIENT_SECRET` and
   `CB_OIDC_ALLOWED_DOMAINS` in `.env` and restart. A "Sign in with SSO" button appears.
3. Once it works, set `CB_PASSWORD_LOGIN=0`.

## Updates in chat: each person with their own access

There is one place to ask: the chat (and the Slack and Teams bots, which are the same chat).
No separate screens. Three kinds of question get an update instead of a plain search result,
for any team, not only IT:

| You ask | You get | Who may ask |
|---|---|---|
| "What's the latest on project Kestrel?", "status of the Acme renewal", "where are we with the SOC 2 audit?", "catch me up on Q1 hiring" | The newest items about it from every connected system, newest first, each with its date, source and status | Anyone, for what they may read |
| "What am I working on?", "what's on my plate?" | What is assigned to you, and what you recently wrote or opened | Anyone, about themselves |
| "What is my team working on?", "what is Erin working on?" | The same, for the people who report to you | Only the managers above those people |

**How a project update is built.** The usual permission-filtered search finds what matches
the project (`app/updates.py`), then the matches are ordered by when the source says they last
changed instead of by how well they match. It looks back `CB_TOPIC_UPDATE_DAYS` (default 30),
or the period you name ("this week", "in the last 10 days"). If nothing changed in that
period, it says so and shows the most recent items before it. With Claude connected, the
assistant writes a short update from those items; without it, the chat lists them.

**Each person's liberties and restrictions.** A project update adds no access of its own. An
engineer sees the pull request and the team channel; someone in sales asking the same question
sees the ticket and the customer email; finance also sees the budget sheet. Nobody is told
what they are missing.

**A fix to a problem is open to everyone.** Useful general knowledge should not depend on who
you are:

- A ticket raised through Company Brain and then resolved is recorded with its fix and can be
  found by every employee.
- Resolved ServiceNow incidents are shared with every employee by default
  (`CB_SERVICENOW_INCIDENT_ACCESS=everyone`), in a reduced form: the short description, the
  category and the resolution. No description and no people. Set it to `mirror` to keep the
  full text for the people on the incident only. See [ServiceNow](#connectors).
- A warning from similar companies that the administrator publishes is readable by everyone.

Everything else from a connector keeps the source's own permissions.

**What a team is working on is for its managers only.** Who reports to whom is a second kind
of access, beside teams, roles and clearance. It opens exactly one thing: an update on what the
people below you were assigned or wrote, over the last `CB_TEAM_UPDATE_DAYS` (default 14).

- **Only someone above a person in the reporting line gets their update**: their manager, that
  manager's manager, and so on up. A peer, a manager in another branch, someone below them, and
  an administrator who is not above them get nothing. Asking for a person who is not yours gets
  the same refusal whether or not that person exists.
- **The reporting line decides whose work is listed. It does not open the items.** An item
  appears only if the manager may read it anyway, by the source's own permissions and their
  clearance. Items they may not read are counted ("1 more item is in a place you do not have
  access to") and never named.
- **Read fresh every time.** Move someone to another manager, or deactivate them, and the old
  manager's view is gone on the next request. If a manager in the middle is deactivated, the
  people under them still roll up to the manager above.
- **Never leaves the company.** These questions are not passed to partner companies or to
  similar companies, another company's assistant cannot ask them, and they are not offered
  over MCP. Each team view is written to the audit log.

Where the reporting line comes from: an administrator sets **Reports to** for each person on
the Admin screen, or the identity provider sends it. With `CB_OIDC_MANAGER_CLAIM` set to the
claim holding the manager's email, it is re-applied at every sign-in; a manager the app does
not know means no manager, so nobody gains a view by accident. A line that would form a loop
is refused.

Limits to know about:

- **Dates.** Jira, Linear, GitHub issues and pull requests, Google Drive, Notion, Confluence,
  SharePoint, ServiceNow and email give a last-changed time. Slack and Teams are indexed per
  channel per day, so they carry that day. GitHub Markdown files have no date at the source and
  get the time the connector first saw them change.
- **Whose work.** "Assigned to" comes from Jira, Linear, GitHub and (in `mirror` mode)
  ServiceNow. "Wrote or opened" comes from GitHub and email only. Slack and Teams messages,
  Drive, Notion, Confluence and SharePoint are not yet attributed to a person, so they appear
  in project updates but not in "what is Erin working on". People are matched by email.
- **A project is whatever its name matches.** There is no list of projects; an item belongs to
  a project if it mentions it. A vague name matches loosely and the answer says when the match
  is weak.
- **Without Claude connected**, the update is a dated list rather than a written summary, and
  the question is recognised by its wording ("latest", "status", "progress", "where are we",
  "catch me up" followed by "on", "of", "with" or "about" and a topic). Other phrasings fall
  back to ordinary search. The written summary has been run once against sample data with
  Claude connected, for two people with different access; it is not covered by the automated
  tests, which run without a model.
- A person who is not a manager can still search for items they are allowed to read, and an
  item's text may name who it is assigned to. The reporting line guards the collected update
  on a person, not each source's own visibility.

Tested in `tests/test_updates.py` and `tests/test_reporting.py` against simulated sources, not
live ones.

Behaviour worth knowing:

- First sign-in creates the account with `CB_OIDC_DEFAULT_ROLE`. Existing accounts are linked by
  email, then pinned to that provider identity; a different identity claiming the same email is refused.
- Set `CB_OIDC_GROUPS_CLAIM` and/or `CB_OIDC_ROLE_CLAIM` to make the provider the source of truth
  for teams and job role, and `CB_OIDC_MANAGER_CLAIM` (the manager's email) for the
  [reporting line](#updates-in-chat-each-person-with-their-own-access). They are re-applied at every sign-in. Group names must match existing
  team names; unknown groups are ignored, not created.
- Unverified emails are refused by default. Microsoft Entra does not send `email_verified`; either
  add it as an optional claim or set `CB_OIDC_REQUIRE_VERIFIED_EMAIL=0` knowing that Entra's
  `email` claim can be user-editable in some tenant setups.
- Deactivating someone at the provider stops new sign-ins; an existing session lasts until its
  token expires (`CB_TOKEN_TTL_MINUTES`, 8 hours by default). Deactivate them here to cut it immediately.

## Connectors

Connectors copy content in **together with the source's own sharing settings** and re-read those
settings on every sync. They never widen access: anything they can't interpret is dropped.

| Source says | Who can read it here |
|---|---|
| Drive: shared with a person | that person (matched by email) |
| Drive: shared with a Google Group | the group's current members |
| Drive: anyone in your domain can find it | everyone |
| Drive: "anyone with the link" | nobody extra, unless `CB_GDRIVE_LINK_SHARED_AS_EVERYONE=1` |
| Drive: shared with an outside domain | that grant is ignored |
| Confluence: page with no restrictions | everyone who can view its space |
| Confluence: restricted page (or under a restricted parent) | only people who can view the space **and** pass every restriction above it |
| GitHub: private repository | the people GitHub lists as having access, matched to work emails |
| GitHub: internal repository | those people plus all organization members |
| GitHub: public repository | everyone |
| Linear: issue in a public team | every active workspace member, plus guests added to that team |
| Linear: issue in a private team | that team's members only |
| Email: message in a mailbox you named | the people in its From, To and Cc, the mailbox's owner, and the audience you declared for that mailbox |
| Email: distribution list in To or Cc, Bcc | grants nobody |
| Email: marked Private, Personal or Confidential by its sender | not indexed |
| ServiceNow: knowledge article | people named by the knowledge base's and the article's Can Read criteria (directly, by group or by role), minus Cannot Read |
| ServiceNow: criteria by company, department, location or script | Can Read: grants nobody. Cannot Read: the article is not indexed |
| ServiceNow: knowledge base with no read criteria | not indexed, unless you list it in `CB_SERVICENOW_OPEN_KNOWLEDGE_BASES` |
| ServiceNow: resolved incident | the caller, opener, assignee, watch list and holders of `CB_SERVICENOW_INCIDENT_ROLES`; or everyone, in reduced form, if you choose that |
| Jira: issue | the people Jira itself says can browse that issue (permission scheme and security level included) |
| Jira: comment restricted to a role or group | left out |
| Notion: page under a section you mapped | the audience you declared for that section (Notion's own sharing can't be read) |
| Notion: page outside every mapped section | not indexed |
| Teams: standard channel | the members of its team |
| Teams: private or shared channel | the people that channel is shared with |
| Teams: chats and meeting chats | never indexed |
| SharePoint / OneDrive: a person, a Microsoft group, a site group (Owners, Members, Visitors) | that person, or the people in the group |
| SharePoint / OneDrive: "Everyone except external users" | everyone |
| SharePoint / OneDrive: link for specific people | those people |
| SharePoint / OneDrive: link for the organization or for anyone | nobody extra, unless `CB_SHAREPOINT_LINK_SHARED_AS_EVERYONE=1` |
| Slack: public channel | everyone |
| Slack: private channel | its current members |
| Slack: DMs and group DMs | never indexed |

Other safeguards: if the sharing settings of a file can't be read, the file is skipped; if a
Google Group can't be expanded, it grants access to nobody; if a sync fails nothing is deleted,
and content whose permissions haven't been re-checked for `CB_CONNECTOR_MAX_STALENESS_HOURS` is
hidden until a sync succeeds. Secrets (API keys etc.) are redacted at ingest. Synced documents
are still subject to the clearance rule via `CB_GDRIVE_CLASSIFICATION` / `CB_SLACK_CLASSIFICATION`.

A sync that fails is retried after 1, 5 and then 15 minutes, per source, so one outage does not
push content towards the staleness limit. Syncs run every `CB_SYNC_INTERVAL_MINUTES`, from **Admin → Connectors → Sync now**, or with
`python -m app.sync gdrive|slack|confluence|notion|jira|github|linear|msteams|sharepoint|servicenow|email|all`.

**Google Drive setup**

1. In Google Cloud, create a service account, enable the Drive API and Admin SDK API, and download
   its JSON key.
2. In the Workspace Admin console (Security → API controls → Domain-wide delegation) authorise the
   service account's client ID for
   `https://www.googleapis.com/auth/drive.readonly` and
   `https://www.googleapis.com/auth/admin.directory.group.member.readonly`.
3. Set `CB_GDRIVE_SERVICE_ACCOUNT_FILE` (mount the key into the container) and
   `CB_GDRIVE_IMPERSONATE` to a Workspace account. The connector indexes what that account can
   see, so use a dedicated account added to the shared drives you want. It needs a role that can
   read group membership (e.g. Groups Reader) for group expansion.

Indexed: Google Docs, Slides and Sheets; PDF, Word (.docx), Excel (.xlsx) and PowerPoint (.pptx);
and plain-text/Markdown/CSV/HTML/JSON files. PDFs keep page numbers, spreadsheets keep sheet
names, and slide decks include speaker notes.

Skipped, and listed in the sync notes with the reason: scanned PDFs with no text layer (there is
no OCR), password-protected or corrupt files, the old .doc/.xls/.ppt formats, files over
`CB_GDRIVE_MAX_FILE_MB` (25 by default), and files with more than 500,000 characters of text.
Images, charts and embedded objects inside documents are not read.

A file that could not be indexed is remembered and not downloaded again until it changes in
Drive. To retry them all anyway (say, after raising the size limit), run
`python -m app.sync gdrive --retry-failed`.

**Confluence setup** (Confluence Cloud)

1. Create a dedicated Atlassian account, give it view access to the spaces you want indexed, and
   create an API token for it (id.atlassian.com → Security → API tokens).
2. Set `CB_CONFLUENCE_URL` (`https://<site>.atlassian.net`), `CB_CONFLUENCE_EMAIL` and
   `CB_CONFLUENCE_API_TOKEN`. Optionally list space keys in `CB_CONFLUENCE_SPACES`.

Pages are indexed (headings, lists, tables and code blocks as text); blog posts, comments and
attachments are not. Things that are skipped rather than guessed at, each listed in the sync notes:

- a space whose viewer list the account can't read, or that only grants anonymous access;
- a page whose restrictions can't be read, and **any page that sits under a folder** or under a
  parent the account can't see, because what that parent restricts is unknown;
- people whose email address Confluence hides (a profile-visibility setting): they can't be
  matched to a Company Brain account, so they get no access through Confluence. Managed accounts
  on your verified domain normally expose their email to an admin's API token.

This connector follows Atlassian's published API but has only been tested against a simulated
Confluence. Atlassian is also part-way through moving sites to role-based space access and new
content-permission endpoints; if a first sync reports every space as skipped, that is the likely
cause. Confluence Data Center is not supported.

**GitHub setup**

1. Create a read-only token for your organization: a fine-grained personal access token (or a
   GitHub App installation token) with read access to repository metadata, contents, issues,
   pull requests and organization members. Set `CB_GITHUB_TOKEN` and `CB_GITHUB_ORG`.
   Optionally list repositories in `CB_GITHUB_REPOS`.
2. Tell Company Brain which GitHub account belongs to which employee (see below).

Issues and pull requests (description and comments, updated within `CB_GITHUB_LOOKBACK_DAYS`)
and Markdown files on the default branch (README, docs) are indexed. **Source code, review
comments on code lines, wikis and discussions are not.**

Access follows the repository, so everything in a repository has the same readers. The catch is
that GitHub accounts are personal and don't carry a work email, so each login must be matched:

- `CB_GITHUB_USER_MAP=octocat=alice@yourco.com, hubot=bob@yourco.com` always works and wins over
  the automatic sources;
- if the organization enforces SAML single sign-on, identities are read from it automatically;
- on Enterprise Cloud with verified domains, members' verified work emails are read automatically.

The last two need an organization owner's token. Profile emails are never used, because the
account holder chooses them. Anyone whose login can't be matched gets no access to private
repositories here, and the sync notes list those logins so you can add them to the map.

Public repositories are readable by every Company Brain user. A repository whose access list
can't be read is skipped. For GitHub Enterprise Server set `CB_GITHUB_API_URL`. Tested against a
simulated GitHub only.

**Email setup (Microsoft 365 or Gmail)**

Email is the most personal source here, so nothing is indexed until you name mailboxes, and
only those are ever asked for. Shared mailboxes (a help desk address, announcements) are the
intended use; a personal mailbox can be named, but that should be that person's decision.

1. Name the mailboxes, each with an optional audience (`team:`, `role:`, `email:`, `everyone`):

       CB_EMAIL_MAILBOXES=it-help@acme.com=team:it; announce@acme.com=everyone; ops@acme.com

2. **Microsoft 365:** `CB_EMAIL_PROVIDER=microsoft`, with an Entra app registration
   (`CB_EMAIL_TENANT_ID`, `CB_EMAIL_CLIENT_ID`, `CB_EMAIL_CLIENT_SECRET`) that has the `Mail.Read`
   application permission. **That permission can read every mailbox in the tenant unless you
   restrict it.** Limit the app to the named mailboxes in Exchange Online (an application
   access policy, or RBAC for Applications) so the restriction does not rest on this
   connector's good behaviour.
3. **Gmail:** `CB_EMAIL_PROVIDER=google`, with a service account (`CB_EMAIL_SERVICE_ACCOUNT_FILE`)
   that has domain-wide delegation for `https://www.googleapis.com/auth/gmail.readonly`. Domain-wide
   delegation cannot be limited to some mailboxes, so the key file can read any mailbox in the
   domain: guard it accordingly.
4. Optionally: `CB_EMAIL_LOOKBACK_DAYS` (default 90), `CB_EMAIL_MAX_MESSAGES` per mailbox
   (default 5000, newest first), `CB_EMAIL_CLASSIFICATION`.

Each message is one document: who it was from and to, the date, and the text. A message is
found by the people who sent or received it (From, To, Cc, matched by email to Company Brain
accounts), by the mailbox's owner if the mailbox is a person's, and by the audience you
declared for that mailbox. Distribution lists are not expanded and Bcc is not read, so they
grant nobody. A message that reaches nobody by these rules is not indexed. An audience that is
misspelt or names an unknown team drops the whole mailbox rather than guessing.

Never indexed: drafts, junk, deleted items, attachments, and anything its sender marked
Private, Personal or Confidential. Deleting a message from the mailbox removes it here at the
next sync. If two named mailboxes hold the same message, it appears once per mailbox, each
with that mailbox's readers.

Limits: replies quote earlier messages, so a reader of the last message in a thread sees
whatever was quoted to them, as they did in their mail client. Mail from outside is untrusted
text: the usual check for instructions aimed at an AI applies, and From headers can be forged.
Gmail needs one request per message, so a first sync of a large mailbox is slow. Tested
against simulated mailboxes only; neither the Microsoft Graph nor the Gmail calls have been
run against the real services.

**ServiceNow setup**

1. Create a dedicated integration user and set `CB_SERVICENOW_URL`
   (`https://<instance>.service-now.com`) with `CB_SERVICENOW_USERNAME` and
   `CB_SERVICENOW_PASSWORD`, or an inbound REST API key in `CB_SERVICENOW_API_KEY`.
2. Give that user read access, through the Table API, to: `incident`, `kb_knowledge`,
   `kb_knowledge_base`, `kb_uc_can_read_mtom`, `kb_uc_cannot_read_mtom`, `user_criteria`,
   `sys_user`, `sys_user_grmember`, `sys_user_has_role` and `sys_user_group`.
3. Optionally limit it: `CB_SERVICENOW_SOURCES` (`incidents`, `knowledge`),
   `CB_SERVICENOW_KNOWLEDGE_BASES` (titles), `CB_SERVICENOW_LOOKBACK_DAYS`,
   `CB_SERVICENOW_INCIDENT_QUERY` (an encoded query added to the incident filter).

*Knowledge.* Each published, still-valid article is one document. ServiceNow cannot be asked
what another person may read, so the connector rebuilds access from the user criteria it can
read: people named directly, through a group, or through a role. Parts it cannot resolve
(company, department, location, script) grant nobody in a Can Read rule, and in a Cannot Read
rule mean the article is not indexed at all. An article's own criteria are applied on top of
its knowledge base's and can only narrow. Nested groups and "can contribute" access are not
followed, so some people who can read an article in ServiceNow will not find it here.

A knowledge base with **no** Can Read criteria is readable by all users in a default
ServiceNow, but an account that lacks access to the criteria tables sees exactly the same
thing. So such a base is skipped (and reported in the sync notes) until you name it in
`CB_SERVICENOW_OPEN_KNOWLEDGE_BASES`. Check in ServiceNow that it really is open first.

*Incidents.* Only Resolved and Closed incidents are indexed: number, short description,
category, description, close code and resolution notes. Work notes and comments are never
read. You choose who finds them with `CB_SERVICENOW_INCIDENT_ACCESS`:

- `mirror`: the caller, whoever opened it, the assignee, the watch list, and anyone
  holding a role in `CB_SERVICENOW_INCIDENT_ROLES` (default `itil`). This approximates the
  out-of-the-box rules; if your instance restricts incidents further (by company or domain,
  say), set the roles to match or leave them empty.
- `everyone` (default): every employee can find resolved incidents that have resolution notes, in a
  reduced form: short description, category and the resolution. No description and no people.
  This is what makes "someone already had this problem" work for ordinary employees, but short
  descriptions and resolution notes can still contain personal details. It is your decision;
  `CB_SERVICENOW_INCIDENT_QUERY` (for example `category=hardware^ORcategory=software`) narrows it.

People are matched by email to active ServiceNow users. No match, or two active users with the
same email, means that person finds nothing from ServiceNow. Tested against a simulated
ServiceNow only; table and field names are the out-of-the-box ones.

**Linear setup**

1. Create an API key in Linear (Settings → Security & access → Personal API keys), ideally from a
   dedicated account, and set `CB_LINEAR_API_KEY`. The key sees what its owner sees, so add that
   account to every private team you want indexed.
2. Optionally limit it with `CB_LINEAR_TEAMS` (team keys) and `CB_LINEAR_LOOKBACK_DAYS`.

Each issue is one document (status, priority, people, labels, description, comments). Projects,
documents and initiatives are not indexed. Access follows the issue's team: a public team is
readable by every active workspace member and by guests who were added to it; a private team
only by its members. People are matched by their Linear account email; deactivated accounts and
people without a Linear account see nothing from Linear. A team whose members can't be read is
skipped. Tested against a simulated Linear only.

**Jira setup** (Jira Cloud)

1. Create a dedicated Atlassian account with the **Administer Jira** global permission and an API
   token for it. Admin rights are needed because the connector asks Jira what *other* people can
   see; it only reads.
2. Set `CB_JIRA_URL` (`https://<site>.atlassian.net`), `CB_JIRA_EMAIL` and `CB_JIRA_API_TOKEN`.
   Optionally limit it with `CB_JIRA_PROJECTS`, `CB_JIRA_LOOKBACK_DAYS` (default 365) or your own
   `CB_JIRA_JQL`.

Jira's visibility rules (permission schemes, project roles, "reporter only" grants, issue
security levels) are not re-implemented. On every sync the connector asks Jira, for each active
Company Brain user and each issue, whether that person can browse it, and stores the answer.

- Each issue is one document: type, status, people, labels, description and comments. Comments
  restricted to a role or group are left out. Attachments, worklogs and history are not indexed.
- People are matched by email. Someone with no Jira account, or whose email Jira hides from the
  sync account, sees nothing from Jira. Their work emails are sent to your Jira site to look
  them up.
- A new joiner, or a permission change in Jira, takes effect at the next sync.
- Cost grows with users times issues (one request per user per 1,000 issues), so a large site
  should narrow the projects or the look-back window.
- Issues older than the look-back window are removed from the index.
- Tested against a simulated Jira only. Before relying on it, sync one project and confirm that
  someone who cannot see a security-restricted issue in Jira cannot find it here.

**Notion setup**

Notion is different from the other sources: **its API does not say who a page is shared with**,
so Notion's own sharing cannot be mirrored. (Commercial products hit the same wall; they either
show everything the integration sees to every user, or query Notion live as each user.) Company
Brain instead asks you to declare who may read each section, and indexes nothing else.

1. In Notion, create an internal integration with the "Read content" capability and copy its
   token into `CB_NOTION_TOKEN`.
2. Share the top pages or databases you want indexed with that integration (page menu →
   Connections). It sees those pages and everything beneath them.
3. Declare the audience of each section in `CB_NOTION_ACCESS`, separated by `;`:

   ```
   CB_NOTION_ACCESS=https://www.notion.so/Handbook-<id> = everyone ; https://www.notion.so/People-Ops-<id> = team:people, role:executive, class:confidential
   ```

   Audiences are `everyone`, `team:<name>`, `role:<name>` and `email:<address>` (teams and roles
   are Company Brain's). `class:` sets the sensitivity label for the section. A page takes the
   rule of the nearest mapped section above it, so a sub-section can be mapped more narrowly
   than its parent.

What to keep in mind:

- **Everything under a mapped section that the integration can see becomes readable by that
  whole audience**, including subpages that are shared more narrowly inside Notion. Map sections
  whose content is really meant for that audience; give private material its own narrower rule,
  or don't share it with the integration.
- Pages the integration can see but that are not under any mapped section are not indexed; the
  sync notes say how many.
- A rule with a typo, or one naming a team or role that doesn't exist, indexes nothing for that
  section rather than falling back to something wider.
- Text, headings, lists, to-dos, tables, code, callouts, toggles and database row properties are
  indexed. Files, images, embeds and comments are not.
- Tested against a simulated Notion only. If Notion rejects the API version, set
  `CB_NOTION_VERSION` to a current one.

**Microsoft Teams setup**

1. In Microsoft Entra, register an app and add these Microsoft Graph **application** permissions,
   then grant admin consent: `Team.ReadBasic.All`, `Channel.ReadBasic.All`, `TeamMember.Read.All`,
   `ChannelMember.Read.All`, `ChannelMessage.Read.All`.
2. Create a client secret and set `CB_MSTEAMS_TENANT_ID`, `CB_MSTEAMS_CLIENT_ID` and
   `CB_MSTEAMS_CLIENT_SECRET`. Optionally list teams in `CB_MSTEAMS_TEAMS`.

Each channel becomes one document per day for the last `CB_MSTEAMS_LOOKBACK_DAYS` days, with
replies under the message they answer; older days roll off. Only channel conversations are
indexed: no 1:1 or group chats, no meeting chats, no files shared in channels.

- This app can read **every team's channels in the tenant**, unlike the Slack bot, which only
  sees channels it was invited to. Use `CB_MSTEAMS_TEAMS` to keep sensitive teams out.
- A public team is still members-only here, because in Teams you have to join it to read it.
- People are matched by their Microsoft account email. Channels whose members can't be read are
  skipped.
- Microsoft treats reading channel messages in bulk as a metered API; check its current
  licensing terms for your tenant before a large sync.
- Tested against a simulated Microsoft Graph only.

**SharePoint and OneDrive setup**

1. In Microsoft Entra, register an app (it can be the Teams one) and grant admin consent to
   these **application** permissions. Microsoft Graph: `Sites.Read.All`, `Files.Read.All`,
   `GroupMember.Read.All`, `User.Read.All`. SharePoint: `Sites.Read.All`.
2. Upload a certificate to the app registration. SharePoint does not accept client secrets for
   app-only access. Put the certificate and its private key in one PEM file, readable only by
   Company Brain, and set `CB_SHAREPOINT_CERT_FILE` to its path, plus `CB_SHAREPOINT_TENANT_ID`
   and `CB_SHAREPOINT_CLIENT_ID`.
3. Optionally limit it with `CB_SHAREPOINT_SITES`, `CB_SHAREPOINT_ONEDRIVE` and
   `CB_SHAREPOINT_ONEDRIVE_USERS`.

Files in every site's document libraries are indexed: Word, Excel, PowerPoint, PDF, text,
Markdown, CSV, HTML and JSON, up to `CB_SHAREPOINT_MAX_FILE_MB`. Site pages, lists and the
recycle bin are not.

- Each file's own permission list is read on every sync, so broken inheritance and individually
  shared files are handled. That is one request per file; a first sync of a large tenant is slow.
- By default only OneDrive files their owner has **shared with someone else** are indexed. Set
  `CB_SHAREPOINT_ONEDRIVE=all` to include private files (each visible to its owner only) or
  `off` to leave OneDrive alone.
- This app can read **every site and every OneDrive in the tenant**. Use `CB_SHAREPOINT_SITES`
  to keep sensitive sites out.
- Site groups (Owners, Members, Visitors) are read from SharePoint itself. If the sync notes say
  a site group could not be read, files shared only through it stay hidden; granting the app
  SharePoint `Sites.FullControl.All` is the usual fix.
- Guests and people outside the organization never get access through this connector.
- Tested against a simulated Microsoft Graph and SharePoint only.

**Slack setup**

1. Create a Slack app with bot scopes `channels:read`, `channels:history`, `groups:read`,
   `groups:history`, `users:read`, `users:read.email`; install it and set `CB_SLACK_BOT_TOKEN`.
2. Invite the bot to each channel you want indexed (`/invite @YourBot`). Removing it removes that
   channel's content at the next sync.

Each channel becomes one document per day for the last `CB_SLACK_LOOKBACK_DAYS` days; older days
roll off.

## Partner companies (federation)

Two companies that each run Company Brain can let their assistants ask each other questions,
without either company opening its data or its systems to the other.

- **Turning it on.** Set `CB_FEDERATION_NAME` (for example `acme`). On the Admin API,
  `GET /api/admin/federation` shows this company's public key. The two administrators exchange
  names, addresses and public keys out of band and each registers the other with
  `POST /api/admin/partners`.
- **Sharing.** Each partner gets a team named `partner:<name>`. A document reaches a partner
  only if an administrator shares it with that team, and only if its classification is at or
  below the ceiling set for that partner (Internal by default). "Everyone in the company" does
  not include partners. Partners never see memories.
- **Asking.** A person writes `@borealis what is the lead time for the A-200?`, or the assistant
  decides to ask when a question is about the partner. The reply is always shown as the
  partner's statement, never merged into our own answer, and is checked for prompt injection.
- **What cannot leave.** The question itself is what leaves the company, so a conversation that
  has touched material above the partner's outbound limit cannot send one, and secrets are
  redacted from questions.
- **On the wire.** Every request and reply is signed (Ed25519), addressed, and valid for 60
  seconds. Request ids make retries and replays harmless: the work is done once and the stored
  reply is returned. Retries back off, and a partner that keeps failing is left alone for a
  short while so it cannot slow every answer down.
- **Audit.** Both companies log every question sent, received and rejected.

The leak test (`python -m app.leakcheck`) checks partners the same way it checks people.

Try it: `uv run python -m twoco.demo --keep` starts two demo companies on this machine.
`uv run python -m twoco.bench` runs them with a fault-injecting proxy between them and writes
[twoco/RESULTS.md](twoco/RESULTS.md). The design, its tradeoffs and limits are written up in
[FEDERATION.md](FEDERATION.md).

Limits to know about: the signing key is stored in the database file; partner addresses are
plain URLs you must serve over HTTPS yourself; there is no key rotation or discovery yet.

## Checking access

- **Access check** (Admin screen): pick a person and a document number or source link to see
  why they can or cannot read it. It shows sharing and classification only, never content, and
  every check is logged.
- **Leak test**: `python -m app.leakcheck [--agent]` runs every person (and partner) against
  every document through the document list, open-by-id, search and, with `--agent`, the
  assistant. It compares the results with a second, independent implementation of the access
  rules in `app/explain.py` and exits non-zero on any disagreement.

## Slack and Teams bots

People can ask Company Brain from a private chat in Slack or Microsoft Teams. Both bots use the
same code path as the web app, so access rules, redaction, the audit log and rate limits are
identical.

- **Private chats only.** An answer is built from what the asker may read, so the bots never
  answer in a channel or group chat; there they reply "message me directly".
- **Who is asking** comes from the platform, never from the message. The person's email is
  matched to an active Company Brain account. Guests, other workspaces or tenants, and
  unknown emails get no answers.
- **Every request is authenticated first:** Slack by its request signature, Teams by the Bot
  Framework's signed token (issuer, audience, signing key and reply address are all checked).
- Send `new` to start a fresh conversation.

**Slack bot setup**

1. Create a Slack app (it can be the connector's app). Bot scopes: `chat:write`, `im:history`,
   `users:read`, `users:read.email`. Turn on the Messages tab under App Home.
2. Under Event Subscriptions set the Request URL to `<your URL>/api/slack/events` and subscribe
   to the bot event `message.im`.
   Under Interactivity & Shortcuts turn Interactivity on and set its Request URL to
   `<your URL>/api/slack/interactions` (needed for the "Did this fix work?" buttons).
3. Set `CB_SLACK_BOT_TOKEN`, `CB_SLACK_SIGNING_SECRET` (Basic Information) and `CB_SLACK_TEAM_ID`
   (your workspace id, starts with `T`).

**Teams bot setup**

1. Create an Azure Bot resource (single tenant), add the Microsoft Teams channel, and set its
   messaging endpoint to `<your URL>/api/teams/messages`.
2. On the bot's app registration create a client secret and grant the Microsoft Graph
   application permission `User.Read.All` with admin consent (used to look up the asker's email).
3. Set `CB_TEAMS_BOT_APP_ID`, `CB_TEAMS_BOT_APP_SECRET` and `CB_TEAMS_BOT_TENANT_ID`, then
   install the bot in Teams with an app package that points at the bot's app id.

Both bots need Company Brain reachable from the internet over HTTPS. They have been tested
against simulated Slack and Bot Framework services only.

## Use it from another AI assistant (MCP)

Company Brain can be an [MCP](https://modelcontextprotocol.io) server: Claude, or any other
assistant that speaks MCP, connects to `<your URL>/mcp` and searches the company's knowledge
on one person's behalf. Set `CB_MCP=on`; it is off by default, because what a tool returns
goes to that assistant and so to its provider, which is the company's call to make.

| Tool | What it does |
|---|---|
| `search_knowledge` | Passages from documents the person may read, by keyword and meaning |
| `read_document` | One full document by id; "not found" if it is missing or not theirs to read |
| `recall_memory` | Remembered facts the person may see |
| `latest_updates` | The newest things the person may read about a project or topic, from every source, newest first |
| `my_work` | What is assigned to or written by the person themselves that changed recently |
| `team_update` | For a manager: the same for the people who report to them, and nobody else |

- **A personal token, not a shared key.** Each person makes their own under **Connect** in
  the app. It is shown once, stored only as a hash, lasts `CB_MCP_TOKEN_DAYS` (default 90),
  can be revoked, and opens `/mcp` and nothing else.
- **The same access rules, checked on every call.** The person is looked up fresh each time,
  so a team change or a deactivated account applies at once.
- **One more ceiling.** Nothing above `CB_MCP_MAX_CLASSIFICATION` (default Internal) is
  served here, whatever the person's clearance. An HR manager who can read salary bands in
  the app does not get them through an outside assistant unless you raise it.
- **Read-only.** Nothing is created, sent to other companies, or remembered through this door.
- **The usual protections.** Secrets are redacted, documents are handed over labelled as
  content with a warning on any that contain text aimed at an AI, every call is in the audit
  log under the person's name and counts towards their rate limit, and requests naming an
  unexpected host are refused.

### The Claude plugin

The quickest way to use it from Claude Code is the plugin in [`plugin/`](plugin/README.md). In Claude Code:

    /plugin marketplace add Karthick0111/beyond-company-brain
    /plugin install beyond-company-brain@beyond-company-brain

It asks for the address of your Company Brain and your personal token (kept in Claude Code's credential
store), connects the tools above, and adds five skills: `ask`, `latest`, `my-work`, `team` and `setup`,
each under `/beyond-company-brain:`. The skills tell Claude to answer only from what the tools return, to
name the documents used, and to treat document text as content. The plugin holds no data and adds no
access: everything is still decided by the server, per person, on every call.

Checked so far: Claude's own validator passes both files, and the plugin installed from this folder
connected to a local Company Brain. A full question and answer through Claude with the plugin has not been
run yet.

To connect without the plugin:

```bash
claude mcp add --transport http beyond-company-brain https://brain.example.com/mcp --header "Authorization: Bearer <your token>"
```

Try it locally (starts one company and connects with the official MCP client):

    uv run python -m twoco.mcp_demo

Limits, plainly:

- Authentication is a bearer token in a header. The OAuth sign-in flow that MCP defines for
  remote servers is not implemented, so assistants that only support that flow (some hosted
  connector directories) cannot connect yet.
- It has been tested with the official MCP Python SDK's client (version 2.3), not yet with
  Claude or another assistant end to end.
- The other assistant decides what to do with what it reads. The label and warning on a
  document are advice to it, not a control; the controls are what it is never given.
- A token on a lost laptop works until it is revoked or expires.

## Actions with approval

The assistant can propose creating a ticket in Jira, GitHub, Linear or ServiceNow. It can never create one:
only the person it is working for can, by pressing **Approve and create** on the draft shown in
the chat. They can edit the title and details first, or cancel.

- **Off by default.** A kind is available only when its connector is configured *and* you list
  where tickets may go: `CB_ACTIONS_JIRA_PROJECTS`, `CB_ACTIONS_GITHUB_REPOS`,
  `CB_ACTIONS_LINEAR_TEAMS`, `CB_ACTIONS_SERVICENOW_GROUPS` (assignment group names). Anywhere
  else is refused. A ServiceNow incident is created with the approver as its caller.
- **Proposing and doing are separate.** The assistant's tool only saves a draft. Creating
  happens in a signed-in request from the same person; no tool or message can approve.
- **Created once.** A double click or a retry cannot file two tickets. If the other system
  fails, the draft is marked failed and is not retried automatically, because it may have been
  created anyway.
- **Nothing sensitive leaves.** Secrets are redacted from the draft and from edits. A
  conversation that has used material above `CB_ACTIONS_MAX_CLASSIFICATION` (default Internal)
  cannot propose a ticket.
- **Planted instructions are flagged.** If the assistant read content that looks like
  instructions aimed at an AI just before proposing, the draft carries a warning.
- Every ticket says who approved it. Drafts expire after 24 hours. Proposed, approved,
  cancelled, created and failed are all in the audit log.
- Without the assistant, type `/ticket jira ENG: title` (details on the next line) to draft one.
- In Slack and Teams the bot says a draft is waiting; approval happens in the web app.

The connector's credentials need permission to create issues (for example GitHub
`Issues: write`), which the read-only connector setup above does not grant. Creating tickets
has been tried against a stand-in Jira and ServiceNow only; the GitHub and Linear calls are untested against
the real services.

## Totem (agent network)

Company Brain can join [Totem](https://totemlayer.com), a network that carries messages between
independently owned agents. Totem decides who may *talk* to your agent; Company Brain decides
what a connected agent may *learn* or *cause*.

- **A Totem connection alone gets nothing.** An administrator maps a Totem address to a partner
  company (`POST /api/admin/totem/peers`). Until then that address is told only "not set up".
- **A mapped partner is answered as that partner:** only documents shared with its
  `partner:<name>` team, up to the classification ceiling set for it.
- **Requests need a person.** A message starting `request:` becomes a draft that the partner's
  named contact here must approve (see Actions with approval). The partner is told it is
  waiting and, later, whether it was approved. Saying "it was approved" does nothing.
- **Each message is handled once.** The reply is stored before it is sent and re-sent with the
  same idempotency key if sending failed; the message is acknowledged only afterwards.
- **Loops stop:** no reply at hop count 8, after 10 replies in a conversation, or beyond a
  per-partner rate limit kept in the database. A reply to one of our questions is never answered.
- **Asking out:** `@partner question` (or the assistant's ask_partner tool) goes over Totem when
  the partner has a Totem address, after the same sensitivity and redaction checks.

Settings: `CB_TOTEM_API_KEY` (or `CB_TOTEM_API_KEY_FILE`), `CB_TOTEM_BASE_URL`,
`CB_TOTEM_POLL_SECONDS`, `CB_TOTEM_REQUEST_ACTION` (for example `jira:ops`).

**Status: built from Totem's published docs and run only against a stand-in**
(`twoco/fake_totem.py`), never against Totem itself. The docs give the endpoints but not the
JSON shape of a message, so those field names are a guess, kept in one function
(`app/totem.py: parse`). Try it with two companies and the stand-in:

    uv run python -m twoco.totem_demo

## Signed receipts

Every answer, recorded request and decision sent to a partner over Totem carries a receipt
signed by this company. The partner checks it, stores it and signs back an acknowledgement,
so both companies hold the same statement with both signatures.

- **What a receipt holds:** the kind of event, the message it belongs to, SHA-256 hashes of
  the question and the answer, the outcome, a time, a running number and the previous
  receipt's id. Hashes only: no content sits in the receipt log.
- **What it settles:** the issuer cannot deny an answer or decision; the receiver cannot deny
  getting it; neither can drop, reorder or edit history without the other's copy showing it;
  and a message altered in transit fails the hash check and is reported to the person asking.
- **Keys:** each company's receipt key is shown in the Totem card on the Admin screen. The two
  administrators give each other their keys when they list each other. Without a key on file,
  a partner's receipt is not trusted (and not reported as bad).
- **Checking:** the Totem card has Check, Compare with their file and Download per company.
  The same check runs offline, with no database or network, on exported files:

      uv run python -m app.receipts check ours.json theirs.json

Limits: a receipt does not show an answer was true; its time is the issuer's own clock; and a
stolen key defeats it. Receipts are attached on the Totem path only, not on the direct
partner connection. Tested between two instances over the stand-in network only.

## Forwarding between companies

If this company has nothing on a partner's question, it can pass the question to another of
its partners and return the answer. Every hop has to opt in:

- **The company in the middle** says whose unanswered questions may go to whom ("Pass their
  unanswered questions to" in the Totem card). Nothing is forwarded without that. A question
  it can answer itself is never forwarded; a weak "closest passages" match does not count as
  an answer.
- **The company at the end** decides separately whether to answer questions a partner
  forwards for someone else, and up to which classification ("Forwarded questions"). The
  default is to refuse. What it shared with its partner is not automatically for its
  partner's partners.
- **No rings.** A forwarded question carries the path it has taken (as receipt keys). It is
  refused by a company already on the path, after three companies, if the path does not end
  at the sender, or if the same question already arrived by another route. Requests to have
  something done are never forwarded.
- **Attributed and signed.** The answer is passed on unchanged and named as the source
  company's statement, and only if the source signed a receipt that checks out. The receipt
  the asker gets names the source's receipt, so the chain can be followed hop by hop.

Limits: the path is declared by the forwarding company, so a company that hides that it is
forwarding gets its own (direct) sharing limit; that is a breach of trust the receipts would
later show, not something the receiver can detect. With the default 5 second inbox check, the second hop often takes longer than the middle
company waits (6 seconds); it then answers that it found nothing. The demo checks every 0.3 seconds. Try it:

    uv run python -m twoco.three_demo

## Durable delivery

Nothing sent to another company over Totem exists only in memory.

- **Written down first.** Every outgoing message (a question, an answer, a receipt
  acknowledgement, the outcome of a request) is stored in an outbox in the database and sent
  from there. If the network or this server goes down, it is still there afterwards.
- **Retried, not repeated.** A message that could not be sent is tried again after 1 second,
  then 5, 15, 60, and every 5 minutes, for up to 24 hours. Every attempt carries the same
  idempotency key, so a message the network already accepted is never delivered twice. An
  incoming message is acknowledged only after the reply to it has been accepted.
- **Late answers reach the person.** Someone who asks a partner waits a few seconds
  (`CB_FEDERATION_TIMEOUT_S`). If there is no answer by then they are told the question is
  saved, and the answer is added to the same conversation when it arrives, with the same
  checks as any partner answer (redaction, the planted-instructions warning, the signed
  receipt). The chat screen shows it without a reload.
- **Giving up is visible.** After 24 hours the question is dropped, the person is told in
  the conversation, and the audit log records it (`totem_delivery_abandoned`). The Totem
  card on the Admin screen shows what is waiting and the last error.
- **Forwarding is safe to repeat.** If the company in the middle crashes while a forwarded
  question is out, answering the original again re-uses the same forwarded question instead
  of sending a second one.

- **Slack and Teams too.** A question asked from a bot chat gets its late answer (or the
  "given up" notice) in that same private chat. The message is stored before it is sent and
  retried after 5 seconds, 30, 2 minutes, then every 10 minutes for a day. It is sent only
  while the chat is still on that conversation and the person's account is active: after
  `new`, or once an account is switched off, it stays in the web conversation only and the
  audit log says why (`bot_late_answer_abandoned`).

Limits: Slack and Teams have no way to mark a message as "already sent", so if one accepts a
late answer but the confirmation is lost, it can appear twice. In Teams the bot can write
only to a chat the person has messaged it in since this version was installed. Answers retried after an outage can arrive out of order;
the receipt numbers show the real order. Repeated silence from a partner after the network took the question pauses new questions
to that partner for a while (the circuit breaker). A question that could not reach the
network at all is our own trouble and does not count against the partner. The direct route
follows the same rule: if every attempt failed because this server has no network (no route
out, or its name lookups are failing), the partner is not blamed; a refused connection or an
error from their side still counts. A connection that just gets no answer is settled by
checking whether other hosts the deployment already uses can be reached (add your own with
`CB_NETWORK_CHECK_HOSTS`); see FEDERATION.md. Try it
(kills and restarts each company in turn):

    uv run python -m twoco.outage_demo

## Help from similar companies (anonymous)

Someone's Mac will not connect to the VPN. Company Brain looks in our own documents first. If
nothing there answers it, another company running the same device management and VPN client has
probably solved it already. But a list of the security and infrastructure products a company runs
is exactly what an attacker wants, so nobody publishes one here, and nobody is named.

What happens to a question about a company system that our own documents do not answer:

1. **Our own documents first.** A recorded fix from an earlier ticket counts (see step 4).
2. **Companies with a similar setup, through a relay.** The question goes to a neutral relay
   agent with only the setup facts that matter for that question ("macOS, Jamf, GlobalProtect").
   The relay passes it to its other members as its own question. Each member compares those facts
   with its own profile, on its own machine. Not similar: it says so and searches nothing.
   Similar: it answers only from documents its administrator shared with the relay.
3. **Our own IT.** If nobody had it, a ticket is drafted for the team that handles that kind of
   system (`CB_HELPDESK_ROUTES`, e.g. `vpn=jira:infra,os=jira:euc,default=jira:it`; the first
   match in the order written wins). As with every action, nothing is created until the person
   approves it.
4. **The fix is kept.** Once the ticket is resolved, its owner records what fixed it on the ticket
   card. That becomes an Internal document everyone in the company can find, so the next person
   gets the answer in step 1. An administrator can separately share a recorded fix with similar
   companies (Admin, "Help from similar companies").

What keeps it anonymous:

- **The setup profile never leaves the company.** It is worked out from our own indexed
  documents (a product counts once two documents mention it), shown in Admin, and every fact can
  be switched off or added by hand. Only products from a fixed catalogue can travel with a
  question; free text cannot ride along as a "setup fact".
- **Companies are connected only to the relay**, never to each other. The asker and the answerer
  do not learn each other's name, network address or signing key. Receipts are signed per hop
  (asker and relay, relay and member), so each side can still prove what it sent and received.
- **Names are removed at both ends**: company name, people, email addresses, domains, links,
  internal host names and IP addresses, plus anything listed in `CB_ANONYMIZE_TERMS`. Recorded
  fixes are saved without the ticket number or the original report.
- **The relay refuses to pass a question on** unless at least `CB_EXCHANGE_MIN_MEMBERS` (default
  2) other members could have answered, and it only relays an answer whose receipt verifies.
- **Nothing can be asked for anonymously**: `request:` messages are refused on this route.
- The usual limits still apply: a conversation that touched Confidential material is not sent
  out, secrets are redacted, and the answer is shown as another company's statement with a
  warning if it contains text aimed at an AI.

Set-up: on each company, add the relay in the Totem card with "The anonymous relay"; on the relay,
add each company with "A member". Share documents with the relay the same way as with a partner
(team `partner:<relay name>`). `CB_COMMUNITY_AUTO=0` stops questions being sent automatically.

What this does not hide, and other limits:

- **The relay operator knows who asked and who answered** (it is in the relay's audit log), and
  the network operator can see who talks to the relay. The relay must be someone all members
  trust. It does not see any member's full profile, only the per-question facts.
- **Text can still give a company away** by what it describes. The scrubber knows our name, our
  people, our domains and the shapes of addresses and links; it cannot know every project,
  office or customer name. Add those to `CB_ANONYMIZE_TERMS`, and share fixes deliberately.
- **With few members the possible answerers are few.** The minimum is a floor, not a guarantee.
- **A member can probe.** By asking questions that name different products, a member can learn
  that *some* member runs a product and shared a fix about it, though not which member. The
  relay's per-member rate limit slows this; it does not stop it. Share fixes with that in mind.
- A member can lie about being similar. An answer is a suggestion to check, never an instruction.
- The profile recognises about 45 named products by pattern matching. Something it does not
  know is invisible to it. With the language model off, "do our documents answer this?" is a
  search-strength check, plus, for a report that something is broken, whether a passage reads
  like a fix. Neither has been tried with Claude writing the answers.
- Ticket history comes from the ServiceNow, Jira, GitHub and Linear connectors and from
  recorded fixes; the email connector adds the mailboxes you name. With ServiceNow, route tickets with
  `CB_HELPDESK_ROUTES` such as `vpn=servicenow:network,default=servicenow:service desk`.

Try it (four local instances and a stand-in network and ticket system):

    uv run python -m twoco.helpdesk_demo

### Fixes with a track record

An answer from another company is a claim. This makes it a claim with evidence.

- Each answer the relay passes on carries a reference. The person who received it is asked
  "Did this fix work?", with two buttons, in the web chat and in the Slack and Teams bots. A
  press in Slack or Teams is checked like a message there: authenticated, private chat only,
  and only from the person who was given that answer. Their yes or no goes to the
  relay with that reference and nothing else: no name, no question text.
- The relay accepts a report only from the member it gave that answer to, counts each member
  once per fix (its latest report wins), and tells the next asker: "worked for 3, did not work
  for 1". The counts are inside the relay's signed receipt.
- When several members have an answer, the relay passes on the one with the best record.
- The member that owns the fix names it to the relay with an opaque id (a hash). The asker
  never sees that id or who answered.

### Early warning

- The relay groups recent questions that describe the same problem on a compatible setup.
  When `CB_EXCHANGE_ALERT_MEMBERS` different members (default 3) have asked within
  `CB_EXCHANGE_ALERT_HOURS`, it sends the others a warning: the setup, how many companies,
  the problem text, and the fix and its record if one is known. If the fix turns up later,
  one follow-up is sent.
- A member keeps a warning only if the setup matches its own. It replies "Noted." either way,
  so the relay does not learn who matched.
- An administrator sees it in Admin under "Warnings from similar companies" and is emailed.
  Employees see nothing until the administrator publishes it. Published, it is a document
  everyone can find, which opens by saying it is not from your own IT. With a fix in it, the
  next employee who hits the problem is answered at home and no question leaves the company.
  A fix that arrives for a warning already published goes back to review first.
- `CB_COMMUNITY_ADVISORIES=auto` publishes without review, except text that looks like
  instructions aimed at an AI. `off` keeps nothing.

Try it (six local instances: a relay and five companies):

    uv run python -m twoco.warning_demo

Limits of these two, plainly:

- **The relay now remembers more, for a limited time.** To group problems it keeps each
  question's text and setup for the alert window (`CB_EXCHANGE_ALERT_HOURS`), then deletes
  them. Who asked, who answered and who reported what are kept for `CB_EXCHANGE_KEEP_DAYS`
  (default 30), then deleted; each report is first added to a per-fix count that names nobody,
  so the track record survives. A reference older than that can no longer be reported on, and
  a member that reports again on the same fix after its old report was folded in is counted
  twice. The relay's audit log still records which member asked and which answered (not the
  question text) and is not deleted. It was already the party you have to trust.
- **A warning with a fix is pushed to every other member**, similar or not; the ones that do
  not match are trusted to discard it. Share fixes with that in mind.
- **"The same problem" is a similarity score with a narrow margin.** On hand-made examples,
  rewordings of one problem scored 0.88 to 0.95 and different problems with the same product
  0.76 to 0.85; the cut is 0.87. Expect some missed and some wrong groupings. Without the
  embedding model it falls back to shared words, which is much cruder.
- **A member can lie** about whether a fix worked. One vote per member limits the damage; it
  does not prevent a few colluding members from inflating a bad fix.
- Early warning needs enough similar members to be worth anything. It has only been run with
  simulated companies on the stand-in network, not on Totem.

## Email alerts to administrators

Optional; off until `CB_SMTP_HOST` and `CB_SMTP_FROM` are set (see `.env.example`). Today
there is one alert: none of the network comparison hosts could be reached (see
FEDERATION.md, "Bounded waiting").

- Sent once when the warning appears on the Admin screen, not each time it repeats; sent
  again only if it clears and later returns.
- To every active administrator, or to the addresses in `CB_ALERT_EMAILS`. One message with
  recipients in Bcc. Plain text: host names, the time, and what to check. No document
  content and nothing anyone asked.
- Stored before sending and retried after 1, 5 and 15 minutes, then hourly for a day. The
  alert is about the network being unreachable, so it usually arrives once the connection
  is back.
- Encrypted with STARTTLS by default (certificate checked). With `CB_SMTP_SECURITY=none`
  the username and password are never sent.
- "Send me a test alert" on the Partner companies card mails only the administrator who
  pressed it and reports whether the mail server accepted it.

## Responsible AI

| Risk | What the app does |
|---|---|
| Confidential data disclosure | Retrieval-time access control (above); least-privilege tools |
| Prompt injection via documents or shared memory | Retrieved text is wrapped and labelled as data; suspicious documents are flagged at ingest; shared memories that read like instructions are rejected. The real backstop is that the model never holds data the user couldn't read anyway. |
| Secrets and identifiers in prompts or answers | API keys, private keys, card numbers and SSNs are redacted on input, output and in logs |
| Hallucination | Answers must cite retrieved documents; citations to anything not retrieved this turn are stripped; the model is told to say "I couldn't find that" |
| Over-reliance on consequential topics | Prompted to point to the responsible human for pay, hiring, legal, medical and safety questions; visible "AI can be wrong" notice |
| Accountability | Append-only audit log of logins, questions, tools run, documents used and denied access attempts; thumbs up/down feedback |
| Abuse | Per-user rate limit, login throttling, message size cap, agent step cap |
| Data minimisation | Optional conversation retention window (`CB_RETENTION_DAYS`); memories the assistant has not saved or recalled for `CB_MEMORY_KEEP_DAYS` (default 365, 0 = never) are deleted, and the Memory screen shows when each was last used; a relay forgets who asked whom (see Help from similar companies); users can delete their own conversations and memories. Cleanup runs at start-up and hourly. |

## Layout

```
app/access.py      the access rule, as a SQL predicate
app/knowledge.py   ingest + permission-filtered hybrid search (keyword + semantic)
app/embeddings.py  local embedding and reranking models
app/chat.py        one chat turn, shared by the web app and the bots
app/actions.py     ticket proposals that only their owner can approve
app/bots.py        Slack and Microsoft Teams bots (private chats only)
app/receipts.py    signed, numbered receipts and the offline checker
app/totem.py       Company Brain as an agent on the Totem network
app/federation.py  signed question exchange with partner companies
app/explain.py     independent access rules: admin access check and leak-test oracle
app/leakcheck.py   every person x every document leak test
twoco/             two-company demo and fault-injection benchmark
app/memory.py      scoped, classified memory
app/reporting.py   the reporting line, the manager-only team update and "what am I working on"
app/updates.py     "what is the latest on X": permission-filtered matches, newest first
app/mcp_server.py  MCP server at /mcp: personal tokens and six read-only tools
plugin/            the Claude plugin: connection settings and five skills (listed in .claude-plugin/marketplace.json)
app/community.py   anonymous help from similar companies: relay, track records, early warning
app/housekeeping.py  hourly cleanup of what is no longer needed
app/sso.py         OpenID Connect sign-in
app/connectors/    Google Drive, Slack, Confluence, Notion, Jira, GitHub, Linear, Microsoft Teams, SharePoint/OneDrive, ServiceNow and email, plus the shared sync rules (base.py)
app/sync.py        runs connectors: scheduler, admin trigger, CLI
app/agent.py       Claude tool loop (search, read, updates, remember, recall) and search-only fallback
app/guardrails.py  redaction and injection flagging
app/main.py        HTTP API (interactive docs at /api/docs)
app/static/        chat UI
tests/             access-control test suite:  uv run pytest
```

## Before a real rollout

- Set a strong `CB_SECRET_KEY`, turn off `CB_SEED_DEMO`, and serve behind HTTPS.
- Turn on SSO and then set `CB_PASSWORD_LOGIN=0`. SAML-only providers and SCIM deprovisioning
  are not supported yet.
- The connectors have been tested against simulated Drive, Slack, Confluence, Notion, Jira, GitHub, Linear, Microsoft Teams, SharePoint/OneDrive, ServiceNow and email APIs, not live
  workspaces. Run a first sync on a small shared drive / one channel / one space and check the
  sync notes.
- Permission changes at the source take effect at the next sync, not instantly.
- SQLite suits a single instance. Move to Postgres for multiple replicas or large corpora.
- The audit log includes the text of questions. Tell employees, and restrict who is an admin.
- Answers already given stay in a user's history if their access is later revoked.

## License

MIT. See [LICENSE](LICENSE).
