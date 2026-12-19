# -*- coding: utf-8 -*-
"""Settling the edges of nested delegation: cancellation, and children that end badly (#100).

The contract has declared `cancelled` since the first task envelope types, and a dealer's child could end as
`failed` and settle its parent. Two edges were missing:

* no code path could actually cancel a task, and
* a child that ended as `dead_letter` (or `cancelled`) did not settle its parent, so the parent waited on a
  child that would never run again — forever, silently, with no other worker on a pool of one to notice.

These tests pin both edges: cancel is granted, scoped, idempotent and refuses a task held by a live lease;
a dead-lettered or cancelled child lets the parent be claimed again.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from multitude.integrations.hermes.pipeline_client import PipelineClient  # noqa: E402
from multitude.integrations.hermes.task_protocol import TaskClient, TaskServer  # noqa: E402
from multitude.integrations.hermes.task_queue import TaskQueue  # noqa: E402
from multitude.pcm.bootstrap import ensure_node_identity  # noqa: E402
from multitude.pcm.policy import Policy  # noqa: E402
from multitude.pcm.transport import InMemoryTransport  # noqa: E402

SCOPE = {"project": "AI26", "dataset": "posts"}


def _queue(tmp_path, clock):
    policy = Policy()
    policy.allow("task.submit", "AI26/posts", authors=("tomi", "w1"))
    policy.allow("task.read", "AI26/posts", authors=("tomi", "w1", "w2"))
    policy.allow("task.cancel", "AI26/posts", authors=("tomi",))
    policy.allow("task.approve", "AI26/posts", authors=("tomi",))
    policy.allow("task.worker", "coordination", authors=("w1", "w2"))
    policy.allow("task.claim", "AI26/posts", authors=("w1", "w2"))
    policy.allow("task.execute.*", "AI26/posts", authors=("w1", "w2"))
    return TaskQueue(tmp_path / "queue.db", policy, clock=lambda: clock[0])


def test_cancel_withdraws_a_queued_task_and_is_idempotent(tmp_path):
    clock = [1000.0]
    queue = _queue(tmp_path, clock)
    task = queue.submit("tomi", **SCOPE, kind="chat", payload_ref="ref:q", request_key="q1")
    assert queue.cancel("tomi", task_id=task) == "cancelled"
    assert queue.status("tomi", task_id=task)["state"] == "cancelled"
    assert queue.cancel("tomi", task_id=task) == "cancelled"
    assert [e["state"] for e in queue.events("tomi", **SCOPE)] == ["queued", "cancelled"]
    queue.heartbeat("w2")
    assert queue.claim("w2", **SCOPE, kinds=["chat"], lease_seconds=10) is None


def test_only_the_cancel_grant_may_cancel_and_finished_tasks_are_refused(tmp_path):
    clock = [1000.0]
    queue = _queue(tmp_path, clock)
    task = queue.submit("tomi", **SCOPE, kind="chat", payload_ref="ref:one", request_key="one")
    with pytest.raises(PermissionError):
        queue.cancel("w1", task_id=task)
    with pytest.raises(PermissionError):
        queue.cancel("stranger", task_id=task)
    maintenance = queue.submit("tomi", **SCOPE, kind="maintenance", payload_ref="ref:m", request_key="m1")
    assert queue.status("tomi", task_id=maintenance)["state"] == "awaiting_approval"
    assert queue.cancel("tomi", task_id=maintenance) == "cancelled"
    with pytest.raises(ValueError, match="not awaiting approval"):
        queue.approve("tomi", task_id=maintenance)
    queue.heartbeat("w1")
    claim = queue.claim("w1", **SCOPE, kinds=["chat"], lease_seconds=10)
    assert claim["id"] == task
    queue.finish("w1", task_id=task, lease=claim["lease"], result_ref="ref:done")
    with pytest.raises(ValueError, match="cannot be cancelled: completed"):
        queue.cancel("tomi", task_id=task)


def test_cancel_refuses_a_running_task_until_its_lease_expires(tmp_path):
    clock = [1000.0]
    queue = _queue(tmp_path, clock)
    task = queue.submit("tomi", **SCOPE, kind="chat", payload_ref="ref:run", request_key="run")
    queue.heartbeat("w1")
    claim = queue.claim("w1", **SCOPE, kinds=["chat"], lease_seconds=10)
    with pytest.raises(ValueError, match="running under a lease"):
        queue.cancel("tomi", task_id=task)
    assert queue.status("tomi", task_id=task)["state"] == "claimed"
    clock[0] += 11
    assert queue.cancel("tomi", task_id=task) == "cancelled"
    assert queue.status("tomi", task_id=task)["state"] == "cancelled"
    with pytest.raises(PermissionError):
        queue.finish("w1", task_id=task, lease=claim["lease"], result_ref="ref:late")


def test_a_dead_lettered_child_no_longer_orphans_its_parent(tmp_path):
    clock = [1000.0]
    queue = _queue(tmp_path, clock)
    kinds = ["chat", "fetch_data"]
    parent = queue.submit("tomi", **SCOPE, kind="chat", payload_ref="ref:parent", request_key="parent")
    queue.heartbeat("w1")
    first = queue.claim("w1", **SCOPE, kinds=kinds, lease_seconds=10)
    assert first["id"] == parent
    child = queue.submit("w1", **SCOPE, kind="fetch_data", payload_ref="ref:child",
                         request_key="child", parent=parent)
    queue.defer("w1", task_id=parent, lease=first["lease"])
    claim = queue.claim("w1", **SCOPE, kinds=kinds, lease_seconds=10)
    assert claim["id"] == child
    for _ in range(3):
        clock[0] += 11
        queue.heartbeat("w1")
        claim = queue.claim("w1", **SCOPE, kinds=kinds, lease_seconds=10)
    # Three expired leases spend the child's whole retry budget: it is a dead letter, not a retry.
    assert queue.status("tomi", task_id=child)["state"] == "dead_letter"
    assert claim is not None and claim["id"] == parent
    assert queue.finish("w1", task_id=parent, lease=claim["lease"], result_ref="ref:partial") == "completed"


def test_signed_cancel_settles_a_parent_and_keeps_idempotency(tmp_path):
    async def scenario():
        server_id = ensure_node_identity(str(tmp_path / "server"))
        tomi = ensure_node_identity(str(tmp_path / "tomi"))
        worker = ensure_node_identity(str(tmp_path / "worker"))
        stranger = ensure_node_identity(str(tmp_path / "stranger"))
        policy = Policy()
        policy.allow("task.submit", "AI26/posts", authors=(tomi["did"], worker["did"]))
        policy.allow("task.read", "AI26/posts", authors=(tomi["did"], worker["did"]))
        policy.allow("task.cancel", "AI26/posts", authors=(tomi["did"],))
        policy.allow("task.worker", "coordination", authors=(worker["did"],))
        policy.allow("task.claim", "AI26/posts", authors=(worker["did"],))
        policy.allow("task.execute.*", "AI26/posts", authors=(worker["did"],))
        queue = TaskQueue(tmp_path / "queue.db", policy)
        transport = InMemoryTransport()
        await transport.start()
        try:
            await TaskServer(queue, server_id).serve(transport)
            human = PipelineClient(TaskClient(transport, tomi, server_id["did"]), "human")
            agent = TaskClient(transport, worker, server_id["did"])
            denied = TaskClient(transport, stranger, server_id["did"])
            parent = await human.submit(**SCOPE, kind="chat", payload_ref="ref:question",
                                        request_key="question")
            await agent.call("heartbeat")
            claim = await agent.call("claim", **SCOPE, kinds=["chat", "fetch_data"])
            child = await agent.call("submit", **SCOPE, kind="fetch_data", payload_ref="ref:missing",
                                     request_key="child", parent=parent)
            await agent.call("defer", task_id=parent, lease=claim["lease"])
            with pytest.raises(RuntimeError):
                await denied.call("cancel", task_id=child)
            assert await human.cancel(child) == "cancelled"
            assert await human.cancel(child) == "cancelled"
            resumed = await agent.call("claim", **SCOPE, kinds=["chat", "fetch_data"])
            assert resumed["id"] == parent
            assert (await human.status(child))["state"] == "cancelled"
            # The same ask twice is still one task: a cancelled request key is not silently re-run.
            again = await agent.call("submit", **SCOPE, kind="fetch_data", payload_ref="ref:missing",
                                     request_key="child", parent=parent)
            assert again == child
            assert (await human.status(child))["state"] == "cancelled"
            await agent.call("finish", task_id=parent, lease=resumed["lease"], result_ref="ref:answer")
        finally:
            await transport.stop()

    asyncio.run(scenario())
