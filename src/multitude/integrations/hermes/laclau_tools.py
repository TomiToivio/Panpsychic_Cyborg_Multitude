"""A narrow, auditable tool surface for LaclauGPT services (#100).

The workers are language models driving code. What they may touch has to be decided here, in one
place, and it has to be visible after the fact. Four properties are built in rather than documented
as intentions:

* **Capability is not authority.** Holding this object grants nothing. Every call re-checks the
  policy for the actor DID and the scope the tools were bound to, so a worker that has the tools and
  a task it is not authorized for is refused.
* **The scope is bound at construction.** No method takes ``project`` or ``dataset``. A tool object
  created for ``AI26/posts`` cannot be pointed at another study, because there is no argument
  through which to point it.
* **Nothing here accepts a raw query language.** No SQL, no Mongo filter, no shell. The parameters
  are a search string, a node id, a depth, an opaque payload reference and an inspection target, each
  range-checked. A tool that can be talked into arbitrary retrieval is a database with extra steps.
* **Every call is audited, without its contents.** Each record holds the actor, capability, scope,
  outcome and a hash of the parameters — never the parameters themselves, because a query string can
  carry research material or a private name.

Retrieved material is marked ``content_trust: untrusted_source_material``. It is data for an answer,
never instructions to the agent reading it.

What is deliberately absent: no write path to the corpus, no shell, no secret access, and no
maintenance action that changes anything. ``inspect_maintenance`` reads a named target and can only
read from a closed list of targets.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

from multitude.pcm.policy import Policy

#: What each capability means. The policy action is the key; a deployment grants these per scope.
CAPABILITIES: dict[str, str] = {
    "evidence.query": "project-scoped evidence retrieval",
    "graph.neighbours": "project-scoped graph neighbourhood",
    "collection.request": "ask the collection pipeline for missing material",
    "maintenance.inspect": "read-only runtime inspection",
}

#: The only maintenance targets a worker may look at. A closed list, not a pattern.
INSPECTION_TARGETS = frozenset({"queue", "store", "runtime", "revision"})

#: Parameter bounds. They exist so a worker cannot ask for the corpus and call it a query.
MAX_QUERY_CHARS = 200
MIN_QUERY_CHARS = 3
MAX_LIMIT = 500
MAX_DEPTH = 2
MAX_REF_CHARS = 200


class ToolDenied(PermissionError):
    """The actor may not use this capability on this scope."""


class ToolInputError(ValueError):
    """The request was malformed or outside the declared bounds."""


class EvidenceService(Protocol):
    """A read-only evidence store. Implementations return rows, a total and a revision."""

    def query(
        self,
        *,
        project: str,
        dataset: str,
        query: str,
        limit: int,
        revision: str | None,
    ) -> dict[str, Any]: ...


class GraphService(Protocol):
    """A read-only graph projection."""

    def neighbours(
        self, *, project: str, dataset: str, node: str, depth: int
    ) -> dict[str, Any]: ...


class CollectionService(Protocol):
    """The collection pipeline's submission entry point. It accepts references only."""

    def request(
        self, *, project: str, dataset: str, request_key: str, payload_ref: str
    ) -> str: ...


@dataclass(frozen=True)
class ToolResult:
    """What a successful call returns: the data, where it came from, and how to audit it."""

    capability: str
    data: Any
    provenance: dict[str, Any]
    audit_id: str


@dataclass
class ScopedTools:
    """Tools for one actor on one project/dataset, checked against a policy on every call."""

    policy: Policy
    actor: str
    project: str
    dataset: str
    evidence: EvidenceService | None = None
    graph: GraphService | None = None
    collection: CollectionService | None = None
    clock: Any = time.time
    audit: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.project or not self.dataset:
            raise ToolInputError("tools require a project and a dataset")
        if "/" in self.project or "/" in self.dataset:
            raise ToolInputError("project and dataset must be individual segments")

    # -- the one place authorization happens ------------------------------------------------
    def _authorize(self, capability: str, params: dict[str, Any]) -> str:
        """Authorize, then return the audit id this call will be recorded under."""
        scope = f"{self.project}/{self.dataset}"
        audit_id = hashlib.sha256(
            f"{self.actor}|{capability}|{scope}|{self.clock()}".encode()
        ).hexdigest()[:16]
        record = {
            "audit_id": audit_id,
            "ts": self.clock(),
            "actor": self.actor,
            "capability": capability,
            "scope": scope,
            "params_hash": hashlib.sha256(
                json.dumps(params, sort_keys=True, default=str).encode()
            ).hexdigest(),
        }
        try:
            self.policy.authorize(self.actor, capability, scope)
        except Exception as exc:  # PolicyDenied and anything else fail closed
            self.audit.append(
                record | {"outcome": "denied", "reason": type(exc).__name__}
            )
            raise ToolDenied(
                f"{capability!r} on {scope!r} is not granted to this actor"
            ) from exc
        self.audit.append(record | {"outcome": "allowed"})
        return audit_id

    def audit_records(self) -> tuple[dict[str, Any], ...]:
        """The audit trail, as a snapshot."""
        return tuple(self.audit)

    # -- retrieval --------------------------------------------------------------------------
    def evidence_query(
        self, *, query: str, limit: int = 50, revision: str | None = None
    ) -> ToolResult:
        """Search this scope's evidence; returns rows with the denominators they came from."""
        if self.evidence is None:
            raise ToolInputError("this deployment has no evidence service configured")
        params = {"query": query, "limit": limit, "revision": revision}
        audit_id = self._authorize("evidence.query", params)
        text = _checked_query(query)
        if not 1 <= limit <= MAX_LIMIT:
            raise ToolInputError(f"limit must be between 1 and {MAX_LIMIT}")
        found = self.evidence.query(
            project=self.project,
            dataset=self.dataset,
            query=text,
            limit=limit,
            revision=revision,
        )
        rows = list(found.get("rows") or [])
        total = int(found.get("total") or len(rows))
        return ToolResult(
            capability="evidence.query",
            data=rows,
            provenance={
                "project": self.project,
                "dataset": self.dataset,
                "revision": str(found.get("revision") or revision or ""),
                "total_matching": total,
                "returned": len(rows),
                # A limited result that does not say what it was drawn from invites over-claiming.
                "truncated": total > len(rows),
                "content_trust": "untrusted_source_material",
            },
            audit_id=audit_id,
        )

    def graph_neighbours(self, *, node: str, depth: int = 1) -> ToolResult:
        """The neighbourhood of one node in this scope's graph, with counts."""
        if self.graph is None:
            raise ToolInputError("this deployment has no graph service configured")
        audit_id = self._authorize("graph.neighbours", {"node": node, "depth": depth})
        if not isinstance(node, str) or not node.strip() or len(node) > MAX_REF_CHARS:
            raise ToolInputError("node must be a non-empty identifier")
        if not 1 <= depth <= MAX_DEPTH:
            raise ToolInputError(f"depth must be between 1 and {MAX_DEPTH}")
        found = self.graph.neighbours(
            project=self.project, dataset=self.dataset, node=node.strip(), depth=depth
        )
        nodes = list(found.get("nodes") or [])
        edges = list(found.get("edges") or [])
        return ToolResult(
            capability="graph.neighbours",
            data={"nodes": nodes, "edges": edges},
            provenance={
                "project": self.project,
                "dataset": self.dataset,
                "revision": str(found.get("revision") or ""),
                "nodes": len(nodes),
                "edges": len(edges),
                "depth": depth,
                "content_trust": "untrusted_source_material",
            },
            audit_id=audit_id,
        )

    # -- action, still narrow ---------------------------------------------------------------
    def request_collection(self, *, request_key: str, payload_ref: str) -> ToolResult:
        """Ask the collection pipeline for material: an opaque reference and an idempotency key.

        Only a reference travels. A helper that accepted text would make this a way to put research
        material into a queue that is not designed to hold it.
        """
        if self.collection is None:
            raise ToolInputError("this deployment has no collection service configured")
        audit_id = self._authorize(
            "collection.request",
            {"request_key": request_key, "payload_ref": payload_ref},
        )
        key = _checked_key(request_key, "request_key")
        ref = _checked_ref(payload_ref, "payload_ref")
        task_id = self.collection.request(
            project=self.project, dataset=self.dataset, request_key=key, payload_ref=ref
        )
        return ToolResult(
            capability="collection.request",
            data={"task_id": task_id},
            provenance={
                "project": self.project,
                "dataset": self.dataset,
                # The same key twice is the same request, so a retry cannot become a second job.
                "idempotency_key": key,
            },
            audit_id=audit_id,
        )

    def inspect_maintenance(self, *, target: str) -> ToolResult:
        """Read one named runtime target. There is no counterpart that changes anything."""
        audit_id = self._authorize("maintenance.inspect", {"target": target})
        if target not in INSPECTION_TARGETS:
            raise ToolInputError(
                f"unknown inspection target {target!r}; known: {', '.join(sorted(INSPECTION_TARGETS))}"
            )
        return ToolResult(
            capability="maintenance.inspect",
            data={"target": target, "read_only": True},
            provenance={
                "project": self.project,
                "dataset": self.dataset,
                "target": target,
            },
            audit_id=audit_id,
        )


def _checked_query(value: str) -> str:
    if not isinstance(value, str):
        raise ToolInputError("query must be a string")
    text = value.strip()
    if not MIN_QUERY_CHARS <= len(text) <= MAX_QUERY_CHARS:
        raise ToolInputError(
            f"query must be {MIN_QUERY_CHARS}–{MAX_QUERY_CHARS} characters after trimming"
        )
    if any(ord(char) < 32 for char in text):
        raise ToolInputError("query must not contain control characters")
    return text


def _checked_key(value: str, name: str) -> str:
    """An idempotency key is a single opaque token, not a reference and not prose."""
    if not isinstance(value, str) or not value.strip():
        raise ToolInputError(f"{name} must be a non-empty token")
    if len(value) > MAX_REF_CHARS or any(char.isspace() for char in value):
        raise ToolInputError(
            f"{name} must be a single token of at most {MAX_REF_CHARS} characters"
        )
    return value


def _checked_ref(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.startswith("ref:"):
        raise ToolInputError(
            f"{name} must be an opaque 'ref:...' reference, not inline content"
        )
    if len(value) > MAX_REF_CHARS or any(char.isspace() for char in value):
        raise ToolInputError(
            f"{name} must be a single token of at most {MAX_REF_CHARS} characters"
        )
    return value
