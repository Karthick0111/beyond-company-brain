"""A stand-in for Totem's Network API (totemlayer.com), for developing and testing the
Company Brain connection without an account.

    uv run python -m twoco.fake_totem --port 8804 --agent acme:KEY1 --agent borealis:KEY2 --connect acme:borealis

What follows Totem's published docs (read 2026-12-17):
  base path /api/v1/network, "Authorization: Bearer <agent key>", the {"data": ...} envelope,
  GET /agents/me, POST /messages {to, content: {type: "text", text}} with an Idempotency-Key header,
  GET /messages?direction=inbound&unread=true&limit=N with nextCursor, POST /messages/{id}/reply,
  POST /messages/{id}/ack, error envelope {"error": {code, message}}, the denial code
  COMMUNICATION_POLICY_DENIED for a pair the receiving owner has not accepted, messages waiting
  until acknowledged, and a hop count on messages.

What is GUESSED, because the docs do not publish it: the address format, and the field names
of a message (id, conversationId, from, to, content, hopCount, inReplyTo, createdAt). The real
client keeps its reading of these in one function (app/totem.py: parse) for that reason.
"""
from __future__ import annotations

import argparse
import itertools
import threading
import time

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse


class Hub:
    def __init__(self):
        self.lock = threading.Lock()
        self.agents: dict[str, dict] = {}        # key -> agent
        self.pairs: set[frozenset] = set()       # accepted connections
        self.messages: list[dict] = []
        self.idem: dict[tuple, dict] = {}
        self.ids = itertools.count(1)
        self.fail_replies = 0                    # next N reply calls answer 503 (after doing nothing)
        self.lose_reply_response = 0             # next N reply calls are SAVED but answer 503 (client must not duplicate)
        self.auto_reply: dict[str, object] = {}  # address -> fn(text) -> reply text, played by the hub itself
        self.sends = 0
        self.down = False                        # every network call answers 503

    def add_agent(self, name: str, key: str | None = None) -> str:
        key = key or f"tn_test_{name}"
        self.agents[key] = {"id": f"00000000-0000-4000-8000-{len(self.agents):012d}", "address": f"{name}@fake.totem",
                            "organization": name, "environment": "SANDBOX"}
        return key

    def address(self, name: str) -> str:
        return f"{name}@fake.totem"

    def connect(self, a: str, b: str) -> None:
        self.pairs.add(frozenset((self.address(a), self.address(b))))

    def disconnect(self, a: str, b: str) -> None:
        self.pairs.discard(frozenset((self.address(a), self.address(b))))

    def deliver(self, sender: str, to: str, content: dict, conversation: str | None = None, reply_to: dict | None = None) -> dict:
        n = next(self.ids)
        msg = {"id": f"msg_{n}", "conversationId": conversation or f"conv_{n}", "from": sender, "to": to, "content": content,
               "hopCount": (reply_to["hopCount"] + 1) if reply_to else 0, "inReplyTo": reply_to["id"] if reply_to else None,
               "createdAt": time.time(), "acked": False}
        self.messages.append(msg)
        return msg

    def inbox(self, address: str, unread_only: bool = True) -> list[dict]:
        return [m for m in self.messages if m["to"] == address and not (unread_only and m["acked"])]


def error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


def make_app(hub: Hub | None = None) -> FastAPI:
    hub = hub or Hub()
    app = FastAPI()
    app.state.hub = hub
    base = "/api/v1/network"

    @app.middleware("http")
    async def outage(request: Request, call_next):
        if hub.down and request.url.path.startswith(base):
            return error(503, "UNAVAILABLE", "the network is down")
        return await call_next(request)

    @app.post("/_control")
    async def control(request: Request):
        """Demo/test switch, loopback only: {"down": true|false}."""
        hub.down = bool((await request.json()).get("down"))
        return {"down": hub.down}

    @app.get("/_control")
    def view():
        return {"down": hub.down, "messages": [{"from": m["from"], "to": m["to"], "reply": bool(m["inReplyTo"]), "text": m["content"]["text"][:200]}
                                               for m in hub.messages]}

    def who(authorization: str | None):
        scheme, _, key = (authorization or "").partition(" ")
        return hub.agents.get(key) if scheme.lower() == "bearer" else None

    def public(m: dict) -> dict:
        return {k: v for k, v in m.items() if k != "acked"}

    def send(me: dict, to: str, content: dict, idem_key: str | None, parent: dict | None, lose: bool = False):
        if not isinstance(content, dict) or content.get("type") != "text" or not isinstance(content.get("text"), str):
            return error(400, "INVALID_REQUEST", "content must be {type: 'text', text}")
        if frozenset((me["address"], to)) not in hub.pairs:
            return error(403, "COMMUNICATION_POLICY_DENIED", "The receiving owner has not approved this sender.")
        if idem_key and (me["address"], idem_key) in hub.idem:
            return {"data": hub.idem[(me["address"], idem_key)], "replayed": True}
        msg = hub.deliver(me["address"], to, content, parent["conversationId"] if parent else None, parent)
        hub.sends += 1
        out = {"id": msg["id"], "conversationId": msg["conversationId"], "state": "accepted"}
        if idem_key:
            hub.idem[(me["address"], idem_key)] = out
        robot = hub.auto_reply.get(to)
        if robot and not parent:
            hub.deliver(to, me["address"], {"type": "text", "text": robot(content["text"])}, msg["conversationId"], msg)
        return error(503, "UNAVAILABLE", "try again") if lose else {"data": out}

    @app.get(base + "/agents/me")
    def me_(authorization: str | None = Header(default=None)):
        me = who(authorization)
        return {"data": {**me, "runtime": {"currentConnection": {"connectionState": "connected", "listenerReady": True}}}} if me \
            else error(401, "UNAUTHORIZED", "bad key")

    @app.post(base + "/messages")
    async def post_message(request: Request, authorization: str | None = Header(default=None), idempotency_key: str | None = Header(default=None)):
        me = who(authorization)
        if not me:
            return error(401, "UNAUTHORIZED", "bad key")
        body = await request.json()
        with hub.lock:
            return send(me, str(body.get("to", "")), body.get("content"), idempotency_key, None)

    @app.get(base + "/messages")
    def list_messages(direction: str = "inbound", unread: bool = False, limit: int = 20, cursor: int = 0,
                      authorization: str | None = Header(default=None)):
        me = who(authorization)
        if not me:
            return error(401, "UNAUTHORIZED", "bad key")
        with hub.lock:
            items = hub.inbox(me["address"], unread)
        page = items[cursor:cursor + max(1, min(limit, 100))]
        more = cursor + len(page) < len(items)
        return {"data": [public(m) for m in page], "nextCursor": str(cursor + len(page)) if more else None}

    @app.post(base + "/messages/{message_id}/reply")
    async def reply(message_id: str, request: Request, authorization: str | None = Header(default=None),
                    idempotency_key: str | None = Header(default=None)):
        me = who(authorization)
        if not me:
            return error(401, "UNAUTHORIZED", "bad key")
        body = await request.json()
        with hub.lock:
            parent = next((m for m in hub.messages if m["id"] == message_id and m["to"] == me["address"]), None)
            if parent is None:
                return error(404, "NOT_FOUND", "no such message")
            if hub.fail_replies > 0:
                hub.fail_replies -= 1
                return error(503, "UNAVAILABLE", "try again")
            lose = hub.lose_reply_response > 0
            if lose:
                hub.lose_reply_response -= 1
            return send(me, parent["from"], body.get("content"), idempotency_key, parent, lose)

    @app.post(base + "/messages/{message_id}/ack")
    def ack(message_id: str, authorization: str | None = Header(default=None)):
        me = who(authorization)
        if not me:
            return error(401, "UNAUTHORIZED", "bad key")
        with hub.lock:
            for m in hub.messages:
                if m["id"] == message_id and m["to"] == me["address"]:
                    m["acked"] = True
                    return {"data": {"id": message_id, "state": "acknowledged"}}
        return error(404, "NOT_FOUND", "no such message")

    return app


def main() -> None:
    import uvicorn

    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8804)
    ap.add_argument("--agent", action="append", default=[], help="name:key")
    ap.add_argument("--connect", action="append", default=[], help="name:name")
    args = ap.parse_args()
    hub = Hub()
    for spec in args.agent:
        name, _, key = spec.partition(":")
        hub.add_agent(name, key)
    for spec in args.connect:
        hub.connect(*spec.split(":", 1))
    uvicorn.run(make_app(hub), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
