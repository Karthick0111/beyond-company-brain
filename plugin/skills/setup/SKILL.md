---
description: Connect Claude to a Beyond Company Brain, or check why the connection is not working. Use when the Company Brain tools are missing or return a sign-in error, or when someone asks how to set up or try Beyond Company Brain.
---

# Set up the connection

Find out which of these applies, then walk the person through it one step at a time.

**Never ask for the token in this chat, and never print one.** The person enters it in the plugin's own settings, where it is kept in the credential store.

## Their company already runs Beyond Company Brain

1. They open the Company Brain app in a browser, sign in, and go to **Connect**. If Connect says it is switched off, an administrator has to set `CB_MCP=on`; that is the company's decision, because what Claude reads here goes to Claude's provider.
2. They make a personal token there. It is shown once and starts with `cb_mcp_`.
3. They run `/plugin configure beyond-company-brain@beyond-company-brain` and enter the app's address (no trailing slash, without `/mcp`) and the token.
4. They run `/reload-plugins`, then try `/beyond-company-brain:ask` with a question.

## They want to try it on their own machine

It is a self-hosted app: https://github.com/Karthick0111/beyond-company-brain. With `git` and `uv` installed:

1. Clone the repository and copy `.env.example` to `.env`.
2. In `.env`, set `CB_SECRET_KEY` and `CB_DEMO_PASSWORD` to values of their own and `CB_MCP=on`. They type these themselves.
3. Start it: `uv run uvicorn app.main:app --env-file .env --port 8000`. The README's quick start says how to load the sample company.
4. Continue from step 1 of the section above, with `http://localhost:8000` as the address.

## It was working and stopped

- **Sign-in error (401):** the token expired (90 days by default) or was revoked. Make a new one under Connect and enter it with `/plugin configure`.
- **Not found (404):** the company switched the connection off, or the address is wrong. The address must not end in `/` or `/mcp`.
- **Fewer results than in the app:** expected. This connection has its own ceiling (Internal by default), so documents classified above it are not served here whatever the person's clearance.
- **"Too many requests":** calls here count towards the person's rate limit in the app. Wait a minute.
