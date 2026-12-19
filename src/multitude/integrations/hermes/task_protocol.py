"""Signed task RPC over the existing PCM transport and DID identities."""
from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timezone

from multitude.pcm.envelope import Envelope
from multitude.pcm.identity import private_key_from_identity

OPERATIONS = frozenset({
    "submit", "heartbeat", "claim", "finish", "status", "events",
    "cache_get", "cache_put", "renew", "defer", "approve", "release", "cancel",
})


def selector(did):
    return "pcm/task/" + hashlib.sha256(did.encode()).hexdigest() + "/request"


def signed(identity, recipient, kind, content):
    envelope = Envelope.create(kind, identity["did"], recipient, content)
    envelope.sign(private_key_from_identity(identity), identity["did"])
    return envelope.model_dump(by_alias=True)


class TaskServer:
    def __init__(self, queue, identity):
        self.queue = queue
        self.identity = identity

    async def serve(self, transport):
        return await transport.register_queryable(selector(self.identity["did"]), self.handle)

    def handle(self, payload, _topic):
        try:
            request = Envelope.model_validate(payload)
            request.verify()
            if request.type != "task_request" or request.to_did != self.identity["did"]:
                return None
            age = abs((datetime.now(timezone.utc) - datetime.fromisoformat(request.ts)).total_seconds())
            if age > 60:
                return None
            operation = request.content["operation"]
            if operation not in OPERATIONS:
                return None
            args = request.content["args"]
            if not isinstance(args, dict):
                return None
            # The signed DID is the actor; it cannot be overridden by request data.
            with self.queue.transaction() as db:
                db.execute("CREATE TABLE IF NOT EXISTS seen (id TEXT PRIMARY KEY, ts REAL)")
                db.execute("DELETE FROM seen WHERE ts<?", (self.queue.clock() - 180,))
                if not db.execute("INSERT OR IGNORE INTO seen VALUES(?,?)",
                                  (request.id, self.queue.clock())).rowcount:
                    return None
            result = getattr(self.queue, operation)(request.from_did, **args)
            return signed(self.identity, request.from_did, "task_result",
                          {"request": request.id, "result": result})
        except (ValueError, KeyError, TypeError, PermissionError, AttributeError):
            return None


class TaskClient:
    def __init__(self, transport, identity, server_did):
        self.transport = transport
        self.identity = identity
        self.server_did = server_did

    async def call(self, operation, **args):
        if operation not in OPERATIONS:
            raise ValueError("unknown task operation")
        request = signed(self.identity, self.server_did, "task_request", {
            "operation": operation, "args": args, "nonce": uuid.uuid4().hex,
        })
        replies = await self.transport.request(selector(self.server_did), request)
        verified = []
        for raw in replies:
            try:
                reply = Envelope.model_validate(raw)
                reply.verify()
                if (reply.type == "task_result" and reply.from_did == self.server_did
                    and reply.to_did == self.identity["did"]
                    and reply.content["request"] == request["id"]):
                    verified.append(reply.content["result"])
            except (ValueError, KeyError, TypeError):
                continue
        if len(verified) != 1:
            raise RuntimeError("no unique authenticated task response")
        return verified[0]
