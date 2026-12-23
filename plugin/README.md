# Beyond Company Brain for Claude

A Claude plugin that connects Claude to your company's
[Beyond Company Brain](https://github.com/Karthick0111/beyond-company-brain). You ask in Claude; the answer
comes from your company's own knowledge, limited to what you are allowed to see.

It needs a running Beyond Company Brain with `CB_MCP=on`, and your own personal token from the app's
**Connect** page. The plugin holds no company data and adds no access of its own.

## Install (Claude Code)

    /plugin marketplace add Karthick0111/beyond-company-brain
    /plugin install beyond-company-brain@beyond-company-brain

You are asked for two things: the address of your Company Brain and your personal token. The token is kept
in Claude Code's credential store, not in a settings file. Change them later with
`/plugin configure beyond-company-brain@beyond-company-brain`.

## What you get

| Type | Name | What it does |
|---|---|---|
| Skill | `/beyond-company-brain:ask` | Answers a question from company knowledge, naming the documents used |
| Skill | `/beyond-company-brain:latest` | The latest on a project or topic from every connected source, newest first |
| Skill | `/beyond-company-brain:my-work` | What you have been working on; can write your status update from it |
| Skill | `/beyond-company-brain:team` | For managers: what your own reports are working on, and nobody else's |
| Skill | `/beyond-company-brain:setup` | Connects Claude, or works out why the connection stopped |
| Connection | `company-brain` | Six read-only tools: `search_knowledge`, `read_document`, `recall_memory`, `latest_updates`, `my_work`, `team_update` |

You do not have to type the skill names: asking "what's the latest on the checkout redesign?" is enough.

## What it cannot do

- **See more than you can.** Every call is checked against your role and teams as they are now, and nothing
  above the company's ceiling for this connection (Internal by default) is served, whatever your clearance.
- **Change anything.** The connection is read-only: nothing is created, sent to other companies, or remembered.
- **Go unrecorded.** Every call is in the company's audit log under your name and counts towards your rate limit.

## Where it works

Claude Code (terminal, desktop app, IDE extensions). Other Claude apps do not ask for the address and token
a plugin like this needs, so they do not load the connection.

## Privacy

The plugin collects nothing and sends nothing to its author. See the [privacy policy](PRIVACY.md).
