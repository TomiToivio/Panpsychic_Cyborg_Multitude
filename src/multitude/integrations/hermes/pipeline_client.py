"""Small signed client for pipeline producers; no database or model credentials."""
from __future__ import annotations

import asyncio
import hashlib

PRODUCER_KINDS = {
    "visualization": {"chat", "rag", "lookup", "analysis", "fetch_data"},
    "analysis": {"analysis", "daily_summary", "rag", "lookup"},
    "collection": {"ethnography", "fetch_data"},
    "human": {"chat", "research", "maintenance", "rag", "lookup"},
}


class PipelineClient:
    """Convenience API only; the server's DID policy remains authoritative."""

    def __init__(self, client, producer, *, timeout=10):
        if producer not in PRODUCER_KINDS or timeout <= 0:
            raise ValueError("unknown producer or invalid timeout")
        self.client = client
        self.producer = producer
        self.timeout = timeout

    async def call(self, operation, **args):
        return await asyncio.wait_for(self.client.call(operation, **args), self.timeout)

    async def submit(self, *, project, dataset, kind, payload_ref, request_key,
                     query=None, revision=None):
        """Return immediately with a durable ID (including when nobody is online).

        Query is normalized and hashed locally; only its fingerprint travels.
        Revision must cover index/data, model, skill and access configuration.
        """
        if kind not in PRODUCER_KINDS[self.producer]:
            raise ValueError("unsupported producer task")
        args = dict(project=project, dataset=dataset, kind=kind,
                    payload_ref=payload_ref, request_key=request_key)
        if query is not None or revision is not None:
            if not query or not revision or kind not in {"rag", "lookup"}:
                raise ValueError("only read-only queries may be cached")
            args["query_fingerprint"] = hashlib.sha256(
                " ".join(query.split()).encode()).hexdigest()
            args["cache_revision"] = revision
        return await self.call("submit", **args)

    async def status(self, task_id):
        return await self.call("status", task_id=task_id)

    async def events(self, *, project, dataset, after=0):
        return await self.call("events", project=project, dataset=dataset, after=after)
