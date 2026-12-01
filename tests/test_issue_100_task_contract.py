# -*- coding: utf-8 -*-
"""The task contract: what LaclauGPT may ask PCM, and what a worker must answer (#100).

These tests pin the five rules in `multitude.integrations.hermes.tasks`. None of them needs a queue, a
network or a running worker: the contract is the part that must be right *before* there is anywhere to put
a task, because a queue built on a loose contract only makes wrong work durable.
"""
from __future__ import annotations

import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from multitude.integrations.hermes.tasks import (  # noqa: E402
    MAX_ATTEMPTS,
    PRODUCER_SKILLS,
    SKILL_ALIASES,
    SKILL_ROUTES,
    SKILLS,
    new_task_request,
    new_task_result,
    TaskClaim,
    TaskContractError,
    TaskRequest,
    TaskResult,
    TaskState,
    assert_transition,
    claim_for,
    request_envelope,
    result_envelope,
    task_id_for,
)
from multitude.pcm import ENVELOPE_TYPES, Envelope  # noqa: E402
from multitude.pcm.identity import generate_identity, private_key_from_identity  # noqa: E402


def identity(tmp_path: Path) -> tuple[str, object]:
    data = generate_identity(tmp_path)
    return str(data["did"]), private_key_from_identity(data)


def request(**overrides) -> TaskRequest:
    values = {
        "skill": "graph_retrieval",
        "project_id": "ai26",
        "requested_by": "did:pcm:producer",
        "payload": {"query": "tekoäly ja työ"},
        "task_id": "task_placeholder",
    }
    values.update(overrides)
    if "task_id" not in overrides:
        values["task_id"] = task_id_for(
            skill=values["skill"],
            project_id=values["project_id"],
            payload=values["payload"],
            requested_by=values["requested_by"],
        )
    return new_task_request(**values)


# --------------------------------------------------------------------------------- the closed vocabulary

def test_the_protocol_vocabulary_now_carries_task_messages() -> None:
    for name in ("task_request", "task_claim", "task_progress", "task_result", "task_failure", "task_cancel"):
        assert name in ENVELOPE_TYPES


def test_an_unknown_skill_is_refused_and_the_known_ones_are_named() -> None:
    """A free-text skill would let a caller invent authority at runtime."""
    with pytest.raises(TaskContractError, match="unknown skill"):
        request(skill="delete_all_records")

    assert "rag" in SKILLS  # the operational vocabulary the queue and producers use


def test_a_task_must_name_its_project() -> None:
    with pytest.raises(Exception):
        new_task_request(skill="graph_retrieval", project_id="", requested_by="did:pcm:producer",
                         payload={}, task_id="task_x")


# ------------------------------------------------------------------------------------ idempotency

def test_the_same_ask_twice_is_the_same_task() -> None:
    first = task_id_for(skill="discourse_summary", project_id="ai26", payload={"day": "2026-12-01"},
                        requested_by="did:pcm:cron")
    again = task_id_for(skill="discourse_summary", project_id="ai26", payload={"day": "2026-12-01"},
                        requested_by="did:pcm:cron")

    assert first == again
    assert first.startswith("task_")


def test_a_different_payload_is_a_different_task() -> None:
    a = task_id_for(skill="discourse_summary", project_id="ai26", payload={"day": "2026-12-01"},
                    requested_by="did:pcm:cron")
    b = task_id_for(skill="discourse_summary", project_id="ai26", payload={"day": "2026-12-02"},
                    requested_by="did:pcm:cron")

    assert a != b


def test_an_idempotency_key_separates_two_legitimate_identical_asks() -> None:
    """A daily job may legitimately repeat an identical query; its key is what keeps it a new task."""
    a = task_id_for(skill="graph_retrieval", project_id="ai26", payload={"q": "x"},
                    requested_by="did:pcm:cron", idempotency_key="2026-12-01")
    b = task_id_for(skill="graph_retrieval", project_id="ai26", payload={"q": "x"},
                    requested_by="did:pcm:cron", idempotency_key="2026-12-02")

    assert a != b


# ------------------------------------------------------------------------------------ secret refusals

@pytest.mark.parametrize("payload", [
    {"api_key": "sk-123"},
    {"nested": {"token": "abc"}},
    {"items": [{"password": "hunter2"}]},
])
def test_a_secret_shaped_payload_is_refused(payload: dict) -> None:
    with pytest.raises(TaskContractError, match="secret-shaped"):
        request(payload=payload)


def test_an_ordinary_payload_is_accepted() -> None:
    assert request(payload={"query": "tekoäly", "limit": 20}).payload["limit"] == 20


# ------------------------------------------------------------------------------------ state machine

def test_the_happy_path_is_allowed() -> None:
    for current, new in [
        (TaskState.QUEUED, TaskState.CLAIMED),
        (TaskState.CLAIMED, TaskState.RUNNING),
        (TaskState.RUNNING, TaskState.DONE),
    ]:
        assert_transition(current, new)


@pytest.mark.parametrize(("current", "new"), [
    (TaskState.QUEUED, TaskState.DONE),
    (TaskState.DONE, TaskState.CLAIMED),
    (TaskState.DEAD_LETTER, TaskState.QUEUED),
    (TaskState.CANCELLED, TaskState.RUNNING),
])
def test_illegal_transitions_are_refused(current: TaskState, new: TaskState) -> None:
    with pytest.raises(TaskContractError, match="illegal transition"):
        assert_transition(current, new)


def test_a_failed_task_may_retry_or_die_but_not_jump_to_done() -> None:
    assert_transition(TaskState.FAILED, TaskState.QUEUED)
    assert_transition(TaskState.FAILED, TaskState.DEAD_LETTER)
    with pytest.raises(TaskContractError):
        assert_transition(TaskState.FAILED, TaskState.DONE)


# ------------------------------------------------------------------------------------ claims and leases

def test_a_claim_expires_and_can_then_be_reclaimed() -> None:
    started = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    claim = claim_for("task_1", "did:pcm:worker-a", lease_seconds=60, now=started)

    assert claim.is_live(now=started + timedelta(seconds=30)) is True
    assert claim.is_live(now=started + timedelta(seconds=61)) is False


def test_a_claim_without_an_expiry_is_not_live() -> None:
    """A missing lease would be a permanent claim nobody can recover."""
    assert TaskClaim(task_id="task_1", worker_did="did:pcm:worker-a").is_live() is False


def test_a_zero_lease_is_refused() -> None:
    with pytest.raises(TaskContractError, match="lease_seconds must be positive"):
        claim_for("task_1", "did:pcm:worker-a", lease_seconds=0)


# ------------------------------------------------------------------------------------ results

def test_a_done_result_must_carry_output() -> None:
    empty = new_task_result(task_id="task_1", worker_did="did:pcm:worker-a", state=TaskState.DONE)
    real = new_task_result(task_id="task_1", worker_did="did:pcm:worker-a", state=TaskState.DONE,
                           output={"answer": "sourced text"}, evidence_ids=["ev_1"])

    assert empty.is_well_formed() is False
    assert real.is_well_formed() is True


def test_a_failed_result_must_carry_an_error() -> None:
    assert new_task_result(task_id="t", worker_did="w", state=TaskState.FAILED).is_well_formed() is False
    assert new_task_result(task_id="t", worker_did="w", state=TaskState.FAILED,
                           error="ollama unreachable").is_well_formed() is True


def test_a_non_terminal_result_is_refused() -> None:
    with pytest.raises(TaskContractError, match="must be terminal"):
        new_task_result(task_id="t", worker_did="w", state=TaskState.RUNNING)


# ------------------------------------------------------------------------------------ envelopes

def test_a_signed_request_envelope_round_trips(tmp_path: Path) -> None:
    did, key = identity(tmp_path)
    task = request(requested_by=did)

    envelope = request_envelope(task, from_did=did, to_did="did:pcm:worker")
    envelope.sign(key, did)
    envelope.verify()

    restored = Envelope.model_validate_json(envelope.model_dump_json(by_alias=True))
    restored.verify()
    assert restored.type == "task_request"
    assert restored.content["task_id"] == task.task_id
    assert restored.content["project_id"] == "ai26"


def test_a_result_envelope_uses_the_failure_type_for_a_failure(tmp_path: Path) -> None:
    did, key = identity(tmp_path)
    result = new_task_result(task_id="task_1", worker_did=did, state=TaskState.FAILED, error="timeout")

    envelope = result_envelope(result, from_did=did, to_did="did:pcm:producer")
    envelope.sign(key, did)
    envelope.verify()

    assert envelope.type == "task_failure"
    assert envelope.content["state"] == "failed"


def test_an_envelope_cannot_claim_a_sender_it_was_not_signed_by(tmp_path: Path) -> None:
    did, key = identity(tmp_path)
    task = request(requested_by="did:pcm:somebody-else")

    with pytest.raises(TaskContractError, match="does not match envelope sender"):
        request_envelope(task, from_did=did, to_did="did:pcm:worker")

# --------------------------------------------------------------------------- one vocabulary, not three

def test_the_route_table_is_the_vocabulary() -> None:
    """The queue and the producers read their skills from here; a skill cannot exist in one place only."""
    from multitude.integrations.hermes.task_queue import ROUTES

    assert SKILLS == tuple(SKILL_ROUTES)
    assert ROUTES is SKILL_ROUTES


def test_every_producer_is_restricted_to_declared_skills() -> None:
    for producer, skills in PRODUCER_SKILLS.items():
        unknown = skills - set(SKILL_ROUTES)
        assert not unknown, f"{producer} declares skills with no route: {sorted(unknown)}"


@pytest.mark.parametrize(("alias", "canonical"), sorted(SKILL_ALIASES.items()))
def test_a_descriptive_alias_resolves_to_its_operational_skill(alias: str, canonical: str) -> None:
    """The first version of this contract used these names; a caller written against it still works."""
    request = new_task_request(skill=alias, project_id="ai26", requested_by="did:pcm:producer",
                               payload={}, task_id="task_1")

    assert request.skill == canonical


def test_a_retry_budget_exhausted_task_is_a_dead_letter_not_a_failure(tmp_path) -> None:
    """A transient failure and an exhausted one must be distinguishable to an operator."""
    from multitude.integrations.hermes.task_queue import TaskQueue
    from multitude.pcm.policy import Policy

    clock = [1000]
    policy = Policy().allow("task.submit", "AI26/posts", authors=("tomi",))
    policy.allow("task.worker", "coordination", authors=("w1",))
    policy.allow("task.claim", "AI26/posts", authors=("w1",))
    policy.allow("task.execute.*", "AI26/posts", authors=("w1",))
    policy.allow("task.read", "AI26/posts", authors=("tomi",))
    queue = TaskQueue(tmp_path / "queue.db", policy, clock=lambda: clock[0])
    queue.heartbeat("w1")
    task = queue.submit("tomi", project="AI26", dataset="posts", kind="chat",
                        payload_ref="ref:one", request_key="one")

    states = []
    for _ in range(MAX_ATTEMPTS):
        claim = queue.claim("w1", project="AI26", dataset="posts", kinds=["chat"], lease_seconds=10)
        assert claim is not None
        states.append(queue.finish("w1", task_id=task, lease=claim["lease"], retry=True))
        clock[0] += 11

    assert states[-1] == "dead_letter"
    assert queue.status("tomi", task_id=task)["state"] == "dead_letter"
    assert queue.claim("w1", project="AI26", dataset="posts", kinds=["chat"]) is None
