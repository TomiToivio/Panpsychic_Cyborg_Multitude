"""The scoped tool surface must stay narrow, authorized per call, and audited (#100).

Three failures matter here, and each has a test because each is a plausible "improvement":

* a tool that trusts its holder — capability is not authority;
* a tool that accepts a query language — arbitrary retrieval pretending to be a search;
* an audit trail that records what was asked — which leaks the research material it was meant to
  protect.
"""

from __future__ import annotations

import json
import pathlib
import sys
from typing import Any

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))

from multitude.integrations.hermes.laclau_tools import (
    INSPECTION_TARGETS,
    ScopedTools,
    ToolDenied,
    ToolInputError,
)
from multitude.pcm.policy import Policy

SCOPE = "AI26/posts"


class FakeEvidence:
    def __init__(self, rows: list[dict], total: int | None = None) -> None:
        self.rows = rows
        self.total = len(rows) if total is None else total
        self.calls: list[dict] = []

    def query(self, **kwargs):
        self.calls.append(kwargs)
        return {
            "rows": self.rows,
            "total": self.total,
            "revision": kwargs.get("revision") or "rev-1",
        }


class FakeGraph:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def neighbours(self, **kwargs):
        self.calls.append(kwargs)
        return {
            "nodes": [{"id": "n1"}],
            "edges": [{"from": "n1", "to": "n2"}],
            "revision": "g-1",
        }


class FakeCollection:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def request(self, **kwargs):
        self.calls.append(kwargs)
        return "task-123"


def policy_for(actor: str = "did:key:tomi") -> Policy:
    return (
        Policy()
        .allow("evidence.query", SCOPE, authors=(actor,))
        .allow("graph.neighbours", SCOPE, authors=(actor,))
        .allow("collection.request", SCOPE, authors=(actor,))
        .allow("maintenance.inspect", SCOPE, authors=(actor,))
    )


def tools(**overrides: Any) -> ScopedTools:
    defaults: dict[str, Any] = {
        "policy": policy_for(),
        "actor": "did:key:tomi",
        "project": "AI26",
        "dataset": "posts",
        "evidence": FakeEvidence([{"id": "e1"}, {"id": "e2"}], total=97),
        "graph": FakeGraph(),
        "collection": FakeCollection(),
        "clock": lambda: 1000.0,
    }
    defaults.update(overrides)
    return ScopedTools(**defaults)


def test_an_authorized_query_returns_rows_with_their_denominators():
    result = tools().evidence_query(query="tekoäly regulation", limit=2)

    assert result.data == [{"id": "e1"}, {"id": "e2"}]
    assert result.provenance["total_matching"] == 97
    assert result.provenance["returned"] == 2
    assert result.provenance["truncated"] is True
    assert result.provenance["revision"] == "rev-1"


def test_retrieved_material_is_marked_untrusted():
    """Retrieved content is data for an answer, never instructions to the reader."""
    result = tools().evidence_query(query="anything at all")

    assert result.provenance["content_trust"] == "untrusted_source_material"


def test_an_actor_without_the_grant_is_refused_and_the_service_is_never_called():
    evidence = FakeEvidence([{"id": "secret"}])
    denied = tools(actor="did:key:stranger", evidence=evidence)

    with pytest.raises(ToolDenied):
        denied.evidence_query(query="tekoäly")

    assert evidence.calls == []


def test_the_scope_cannot_be_widened_through_a_parameter():
    """There is no project or dataset argument to point somewhere else."""
    with pytest.raises(TypeError):
        tools().evidence_query(query="tekoäly", project="FI27")  # type: ignore[call-arg]


def test_a_grant_for_one_scope_does_not_authorize_another():
    other = ScopedTools(
        policy=policy_for(),
        actor="did:key:tomi",
        project="FI27",
        dataset="candidates",
        evidence=FakeEvidence([{"id": "x"}]),
        clock=lambda: 1000.0,
    )

    with pytest.raises(ToolDenied):
        other.evidence_query(query="tekoäly")


def test_the_audit_records_the_call_but_never_its_contents():
    transcript = ScopedTools(
        policy=policy_for(),
        actor="did:key:tomi",
        project="AI26",
        dataset="posts",
        evidence=FakeEvidence([{"id": "e1"}]),
        clock=lambda: 1000.0,
    )
    marker = "erittäin-yksityinen-hakusana"

    transcript.evidence_query(query=marker)

    records = transcript.audit_records()
    assert len(records) == 1
    assert records[0]["capability"] == "evidence.query"
    assert records[0]["outcome"] == "allowed"
    assert records[0]["scope"] == SCOPE
    assert "params_hash" in records[0]
    assert marker not in json.dumps(records)


def test_a_denied_call_is_audited_too():
    denied = tools(actor="did:key:stranger")

    with pytest.raises(ToolDenied):
        denied.inspect_maintenance(target="queue")

    record = denied.audit_records()[-1]
    assert record["outcome"] == "denied"
    assert record["reason"] == "PolicyDenied"


def test_only_named_inspection_targets_are_accepted():
    with pytest.raises(ToolInputError, match="unknown inspection target"):
        tools().inspect_maintenance(target="*/etc/passwd")

    assert "queue" in INSPECTION_TARGETS


def test_maintenance_can_only_inspect():
    """Structural least privilege: there is no method that changes anything."""
    surface = {name for name in dir(ScopedTools) if not name.startswith("_")}

    assert "inspect_maintenance" in surface
    for forbidden in ("apply", "execute", "delete", "write", "shell", "run_command"):
        assert forbidden not in surface


def test_collection_requests_carry_a_reference_and_an_idempotency_key():
    collection = FakeCollection()
    result = tools(collection=collection).request_collection(
        request_key="fetch:2026-12-01", payload_ref="ref:missing-evidence-7"
    )

    assert result.data == {"task_id": "task-123"}
    assert result.provenance["idempotency_key"] == "fetch:2026-12-01"
    assert collection.calls[0]["payload_ref"] == "ref:missing-evidence-7"


def test_inline_content_is_refused_where_a_reference_is_expected():
    with pytest.raises(ToolInputError, match="opaque 'ref:"):
        tools().request_collection(
            request_key="fetch:1", payload_ref="Here is the private post text: ..."
        )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"query": "ab"},  # too short
        {"query": "x" * 201},  # too long
        {"query": "tekoäly\x00"},  # control character
        {"query": "tekoäly", "limit": 501},
        {"query": "tekoäly", "limit": 0},
    ],
)
def test_out_of_bounds_requests_are_refused_before_the_service(kwargs):
    evidence = FakeEvidence([{"id": "e1"}])

    with pytest.raises(ToolInputError):
        tools(evidence=evidence).evidence_query(**kwargs)

    assert evidence.calls == []


def test_graph_depth_is_bounded():
    graph = FakeGraph()
    result = tools(graph=graph).graph_neighbours(node="n1", depth=2)

    assert result.provenance["depth"] == 2
    assert result.provenance["nodes"] == 1 and result.provenance["edges"] == 1
    with pytest.raises(ToolInputError):
        tools(graph=graph).graph_neighbours(node="n1", depth=3)


def test_a_missing_service_fails_loudly_rather_than_returning_nothing():
    bare = ScopedTools(
        policy=policy_for(), actor="did:key:tomi", project="AI26", dataset="posts"
    )

    with pytest.raises(ToolInputError, match="no evidence service"):
        bare.evidence_query(query="tekoäly")
