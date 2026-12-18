"""Another AI assistant asks Company Brain over MCP, as one person, and gets only what that person may see.

    uv run python -m twoco.mcp_demo

Starts one company with CB_MCP=on and connects to it with the official MCP SDK's client,
the way Claude or any other MCP-capable assistant would: a personal token in the
Authorization header, then tools/list and tools/call.
"""
import asyncio
import os
import secrets
import sys

import httpx
import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from . import Company

PORT = 8831


async def ask(url: str, token: str, tool: str | None = None, **args) -> str:
    """One connection as whoever the token stands for. With no tool: the names of the tools on offer."""
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=30) as http:
        async with Client(streamable_http_client(url, http_client=http)) as client:
            if tool is None:
                return ", ".join(sorted(t.name for t in (await client.list_tools()).tools))
            result = await client.call_tool(tool, args)
            return "\n".join(getattr(block, "text", "") for block in result.content)


def main() -> None:
    password = os.environ.get("CB_DEMO_PASSWORD") or secrets.token_urlsafe(12)
    co = Company("acme", PORT, "acme", password, {"CB_MCP": "on", "CB_LLM": "off", "CB_FEDERATION_NAME": "", "CB_TOTEM_API_KEY": ""})
    url, ok = co.url + "/mcp", {}
    try:
        co.wait()
        token = {who: co.post("/api/tokens", f"{who}@acme.test", {"name": "demo"})["token"] for who in ("alice", "erin", "bob")}
        run = lambda *a, **kw: asyncio.run(ask(url, *a, **kw))  # noqa: E731

        tools = run(token["alice"])
        print(f"Tools an assistant sees: {tools}\n" + "-" * 78)
        ok["the official MCP client connects and lists three read-only tools"] = tools == "read_document, recall_memory, search_knowledge"

        alice, erin = run(token["alice"], "search_knowledge", query="on-call runbook"), run(token["erin"], "search_knowledge", query="on-call runbook")
        print("Alice's assistant (engineering) searches 'on-call runbook':\n   " + alice[:330].replace("\n", "\n   ") + " ...")
        print("Erin's assistant (sales) runs the same search: " + ("the runbook is not in the results" if "Runbook" not in erin else "LEAK"))
        ok["Alice's assistant gets the engineering runbook"] = "On-Call Runbook" in alice
        ok["Erin's assistant, with the same question, does not"] = "On-Call Runbook" not in erin

        bob = run(token["bob"], "search_knowledge", query="salary bands by level")
        on_web = co.post("/api/chat", "bob@acme.test", {"message": "salary bands by level"})["answer"]
        print("-" * 78 + "\nBob (HR, cleared for Confidential) asks about salary bands.\n"
              f"   In the web app: {'he gets the Salary Bands document' if 'Salary Bands 2026' in on_web else 'NOT FOUND'}\n"
              f"   Through his assistant over MCP: {'not served (above the ceiling for this door, Internal)' if 'Salary Bands 2026' not in bob else 'LEAK'}")
        ok["a Confidential document Bob can read in the app is not served over MCP"] = "Salary Bands 2026" in on_web and "Salary Bands 2026" not in bob

        doc_id = alice.split('<document id="')[1].split('"')[0]
        ok["read_document gives Alice the full runbook"] = "On-Call Runbook" in run(token["alice"], "read_document", doc_id=int(doc_id))
        ok["the same document id is 'not found' for Erin"] = run(token["erin"], "read_document", doc_id=int(doc_id)) == "Document not found."
        flagged = run(token["erin"], "search_knowledge", query="visitor wifi guest network")
        ok["a document with text aimed at an AI is handed over with a warning"] = "<warning>" in flagged

        status = lambda headers: httpx.post(url, headers={"Accept": "application/json, text/event-stream", **headers},  # noqa: E731
                                            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code
        ok["no token, a made-up token and a web sign-in token are all refused"] = [
            status({}), status({"Authorization": "Bearer cb_mcp_made-up"}), status(co.as_("alice@acme.test"))] == [401, 401, 401]
        ok["an MCP token does not open the rest of the API"] = co.http.get("/api/me", headers={"Authorization": f"Bearer {token['alice']}"}).status_code == 401
        mine = co.get("/api/tokens", "erin@acme.test")["tokens"][0]["id"]
        co.http.delete(f"/api/tokens/{mine}", headers=co.as_("erin@acme.test")).raise_for_status()
        ok["a revoked token stops working at once"] = status({"Authorization": f"Bearer {token['erin']}"}) == 401
        calls = co.get("/api/admin/audit", "admin@acme.test", params={"action": "mcp_tool_called", "limit": 50})
        ok["every tool call is in the audit log, under the person's name"] = len(calls) == 6
        print("-" * 78)
        for claim, held in ok.items():
            print(f"[{'ok' if held else 'FAILED'}] {claim}")
        if not all(ok.values()):
            sys.exit(1)
    finally:
        co.stop()


if __name__ == "__main__":
    main()
