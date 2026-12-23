# Privacy policy: Beyond Company Brain plugin for Claude

Last updated: 23 December 2026

This covers the Claude plugin in this folder. It is open source, and its author runs no service
that the plugin talks to.

## What the plugin collects

Nothing. The plugin is a set of text instructions for Claude and one connection setting. It has
no analytics, no telemetry, and sends nothing to its author or to any third party.

## What it stores on your machine

- **The address of your Company Brain**, in Claude Code's settings file.
- **Your personal token**, in Claude Code's credential store.

Uninstalling the plugin, or revoking the token under Connect in your Company Brain, ends its access.

## Where your data goes when you use it

1. Claude sends your request to the Beyond Company Brain at the address you entered, with your
   token. That server is run by your company (or by you), not by the plugin's author. It records
   each call in its audit log under your name.
2. The server returns only what you are allowed to see, and nothing above the limit your company
   set for this connection.
3. What it returns becomes part of your conversation with Claude, so it is processed by Anthropic
   under the terms and privacy policy of your Claude plan: https://www.anthropic.com/legal/privacy

Whether company content may be sent to Claude this way is your company's decision; the connection
is off on the server until an administrator switches it on.

## What the plugin cannot do

It cannot read more than your own account can, and it cannot change, send or store anything on
the server: the connection is read-only.

## Questions

Open an issue at https://github.com/Karthick0111/beyond-company-brain/issues
