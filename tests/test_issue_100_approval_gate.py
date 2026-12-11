# -*- coding: utf-8 -*-
"""The approval gate: a task awaiting a human decision must stay pending (#100).

This is the negative case named on 11 December 2026 from the Cooperation Bench preprint
(arXiv:2612.15271): a system that quietly proceeds when approval is missing cannot be told apart from one
that had approval. The tests below pin the three ways that could happen — the contract accepting an
unflagged high-impact skill, the queue letting a worker claim an unapproved task, and an agent DID
approving its own work — and the one path that must work: a human releases the task, and only then can a
worker run it.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from multitude.integrations.hermes.task_queue import TaskQueue  # noqa: E402
from multitude.integrations.hermes.tasks import (  # noqa: E402
    APPROVAL_REQUIRED_SKILLS,
    TaskContractError,
    TaskState,
    assert_transition,
    new_task_request,
    task_id_for,
)
from multitude.pcm.policy import Policy  # noqa: E402

SCOPE = {"project": "AI26", "dataset": "posts"}


def request(skill: str, **overrides):
    payload = {"target": "db.health"}
    values = {
        "skill": skill,
        "project_id": "AI26",
        "requested_by": "did:pcm:producer",
        "payload": payload,
        "task_id": task_id_for(skill=skill, project_id="AI26", payload=payload,
                               requested_by="did:pcm:producer"),
    }
    values.update(overrides)
    return new_task_request(**values)


def test_a_high_impact_skill_must_declare_that_it_needs_approval() -> None:
    for skill in sorted(APPROVAL_REQUIRED_SKILLS):
        with pytest.raises(TaskContractError, match="requires_approval=True"):
            request(skill)


def test_declaring_approval_is_accepted_and_recorded() -> None:
    for skill in sorted(APPROVAL_REQUIRED_SKILLS):
        task = request(skill, requires_approval=True)
        assert task.requires_approval is True
        assert task.skill == skill


def test_an_ordinary_skill_is_not_forced_through_approval() -> None:
    assert request("rag").requires_approval is False


def test_an_approval_state_cannot_be_skipped_by_a_transition() -> None:
    assert_transition(TaskState.QUEUED, TaskState.AWAITING_APPROVAL)
    assert_transition(TaskState.AWAITING_APPROVAL, TaskState.QUEUED)
    with pytest.raises(TaskContractError):
        assert_transition(TaskState.AWAITING_APPROVAL, TaskState.CLAIMED)
    with pytest.raises(TaskContractError):
        assert_transition(TaskState.AWAITING_APPROVAL, TaskState.DONE)


def policy_for(*, approvers: tuple[str, ...], workers: tuple[str, ...]) -> Policy:
    policy = Policy()
    policy.allow("task.submit", "AI26/posts", authors=("human", *workers))
    policy.allow("task.read", "AI26/posts", authors=("human", *workers))
    policy.allow("task.worker", "coordination", authors=workers)
    policy.allow("task.claim", "AI26/posts", authors=workers)
    policy.allow("task.execute.*", "AI26/posts", authors=workers)
    if approvers:
        policy.allow("task.approve", "AI26/posts", authors=approvers)
    return policy


def queue_with(policy: Policy, tmp_path: Path) -> TaskQueue:
    queue = TaskQueue(tmp_path / "queue.db", policy, clock=lambda: 1000.0)
    for worker in ("w1",):
        queue.heartbeat(worker)
    return queue


def test_a_high_impact_task_waits_and_a_worker_cannot_claim_it(tmp_path: Path) -> None:
    queue = queue_with(policy_for(approvers=("human",), workers=("w1",)), tmp_path)
    task = queue.submit("human", **SCOPE, kind="maintenance", payload_ref="ref:inspect",
                        request_key="maint-1")
    assert queue.status("human", task_id=task)["state"] == "awaiting_approval"
    assert queue.claim("w1", **SCOPE, kinds=["maintenance"], lease_seconds=30) is None
    # Still pending after a worker tried: nothing silently proceeded.
    assert queue.status("human", task_id=task)["state"] == "awaiting_approval"


def test_approval_requires_the_grant_and_an_agent_did_has_none(tmp_path: Path) -> None:
    policy = policy_for(approvers=("human",), workers=("w1",))
    queue = queue_with(policy, tmp_path)
    task = queue.submit("human", **SCOPE, kind="maintenance", payload_ref="ref:inspect",
                        request_key="maint-2")
    with pytest.raises(PermissionError):
        queue.approve("w1", task_id=task)
    assert queue.status("human", task_id=task)["state"] == "awaiting_approval"


def test_a_human_approval_releases_the_task_and_is_in_the_event_log(tmp_path: Path) -> None:
    queue = queue_with(policy_for(approvers=("human",), workers=("w1",)), tmp_path)
    task = queue.submit("human", **SCOPE, kind="maintenance", payload_ref="ref:inspect",
                        request_key="maint-3")
    queue.approve("human", task_id=task)
    claimed = queue.claim("w1", **SCOPE, kinds=["maintenance"], lease_seconds=30)
    assert claimed is not None and claimed["id"] == task
    states = [event["state"] for event in queue.events("human", **SCOPE)]
    assert states == ["awaiting_approval", "approved", "claimed"]


def test_only_a_waiting_task_can_be_approved(tmp_path: Path) -> None:
    queue = queue_with(policy_for(approvers=("human",), workers=("w1",)), tmp_path)
    queued = queue.submit("human", **SCOPE, kind="lookup", payload_ref="ref:count",
                          request_key="plain-1")
    with pytest.raises(ValueError, match="not awaiting approval"):
        queue.approve("human", task_id=queued)


def test_a_flag_on_an_ordinary_skill_also_holds_the_task(tmp_path: Path) -> None:
    """A producer may demand approval for anything; the queue honours it rather than guessing."""
    queue = queue_with(policy_for(approvers=("human",), workers=("w1",)), tmp_path)
    task = queue.submit("human", **SCOPE, kind="lookup", payload_ref="ref:count",
                        request_key="held-1", requires_approval=True)
    assert queue.status("human", task_id=task)["state"] == "awaiting_approval"
    assert queue.claim("w1", **SCOPE, kinds=["lookup"], lease_seconds=30) is None


def test_signed_human_approval_via_pipeline_client_is_fail_closed(tmp_path: Path) -> None:
    """A signed human client can release an approved scope; peers cannot imitate it."""
    import asyncio

    from multitude.integrations.hermes.pipeline_client import PipelineClient
    from multitude.integrations.hermes.task_protocol import TaskClient, TaskServer
    from multitude.pcm.bootstrap import ensure_node_identity
    from multitude.pcm.transport import InMemoryTransport

    async def scenario() -> None:
        identities = {name: ensure_node_identity(str(tmp_path / name))
                      for name in ("server", "human", "worker", "other")}
        human_did = identities["human"]["did"]
        worker_did = identities["worker"]["did"]
        other_did = identities["other"]["did"]
        policy = Policy().allow("task.submit", "AI26/posts", authors=(human_did,))
        policy.allow("task.read", "AI26/posts", authors=(human_did,))
        policy.allow("task.approve", "AI26/posts", authors=(human_did,))
        policy.allow("task.worker", "coordination", authors=(worker_did,))
        policy.allow("task.claim", "AI26/posts", authors=(worker_did,))
        policy.allow("task.execute.maintenance", "AI26/posts", authors=(worker_did,))

        queue = TaskQueue(tmp_path / "signed.db", policy)
        transport = InMemoryTransport()
        await transport.start()
        try:
            await TaskServer(queue, identities["server"]).serve(transport)
            def signed_client(name: str) -> TaskClient:
                return TaskClient(transport, identities[name], identities["server"]["did"])

            human = PipelineClient(signed_client("human"), "human")
            worker = signed_client("worker")
            outsider = signed_client("other")
            task_id = await human.submit(project="AI26", dataset="posts", kind="maintenance",
                                         payload_ref="ref:synthetic-review", request_key="pilot-approval")
            assert (await human.status(task_id))["state"] == "awaiting_approval"
            await worker.call("heartbeat")
            assert await worker.call("claim", project="AI26", dataset="posts",
                                     kinds=["maintenance"]) is None
            with pytest.raises(RuntimeError):
                await outsider.call("approve", task_id=task_id)
            with pytest.raises(PermissionError):
                await PipelineClient(worker, "analysis").approve(task_id)
            assert (await human.status(task_id))["state"] == "awaiting_approval"
            await human.approve(task_id)
            claim = await worker.call("claim", project="AI26", dataset="posts",
                                      kinds=["maintenance"])
            assert claim is not None and claim["id"] == task_id
            await worker.call("finish", task_id=task_id, lease=claim["lease"],
                              result_ref="ref:synthetic-reviewed")
            assert (await human.status(task_id))["result"] == "ref:synthetic-reviewed"
            events = await human.events(project="AI26", dataset="posts")
            assert [event["state"] for event in events] == [
                "awaiting_approval", "approved", "claimed", "completed"
            ]
        finally:
            await transport.stop()

    asyncio.run(scenario())


def test_cache_hit_cannot_skip_explicit_human_approval(tmp_path: Path) -> None:
    """An approved read-only cache entry is not authority to bypass approval."""
    import hashlib

    policy = policy_for(approvers=("human",), workers=("w1",))
    policy.allow("task.cache", "AI26/posts", authors=("human",))
    queue = queue_with(policy, tmp_path)
    query = "AI collective intelligence"
    fingerprint = hashlib.sha256(query.encode()).hexdigest()
    from multitude.integrations.hermes.task_queue import ROUTES

    queue.cache_put("human", **SCOPE, query=fingerprint, revision="v1",
                    model=ROUTES["rag"][1], result_ref="ref:existing-evidence")
    held = queue.submit(
        "human", **SCOPE, kind="rag", payload_ref="ref:synthetic-question",
        request_key="human-review-1", requires_approval=True,
        query_fingerprint=fingerprint, cache_revision="v1",
    )
    assert queue.status("human", task_id=held)["state"] == "awaiting_approval"
    assert queue.status("human", task_id=held)["result"] is None
    assert queue.claim("w1", **SCOPE, kinds=["rag"]) is None
    with pytest.raises(PermissionError):
        queue.approve("w1", task_id=held)
    assert queue.status("human", task_id=held)["state"] == "awaiting_approval"

    queue.approve("human", task_id=held)
    claimed = queue.claim("w1", **SCOPE, kinds=["rag"])
    assert claimed is not None and claimed["id"] == held
    queue.finish("w1", task_id=held, lease=claimed["lease"],
                 result_ref="ref:human-approved-evidence")
    assert queue.status("human", task_id=held)["result"] == "ref:human-approved-evidence"
    assert [event["state"] for event in queue.events("human", **SCOPE)] == [
        "awaiting_approval", "approved", "claimed", "completed",
    ]
