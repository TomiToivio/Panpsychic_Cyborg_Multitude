import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from concurrent.futures import ThreadPoolExecutor

import pytest

from multitude.integrations.hermes.task_queue import TaskQueue, ROUTES
from multitude.integrations.hermes.task_protocol import TaskClient, TaskServer
from multitude.pcm.bootstrap import ensure_node_identity
from multitude.pcm.policy import Policy
from multitude.pcm.transport import InMemoryTransport


def test_queue_claim_recovery_and_cache(tmp_path):
    clock = [1000]
    policy = Policy().allow("task.submit", "AI26/posts", authors=("tomi", "w1"))
    policy.allow("task.read", "AI26/posts", authors=("tomi", "w1", "w2"))
    policy.allow("task.cache", "AI26/posts", authors=("tomi",))
    policy.allow("task.worker", "coordination", authors=("w1", "w2", "w3", "w4"))
    policy.allow("task.claim", "AI26/posts", authors=("w1", "w2"))
    policy.allow("task.execute.*", "AI26/posts", authors=("w1", "w2"))
    queue = TaskQueue(tmp_path / "queue.db", policy, clock=lambda: clock[0])
    args = dict(project="AI26", dataset="posts", kind="chat", payload_ref="ref:one", request_key="one")
    task = queue.submit("tomi", **args)
    assert queue.submit("tomi", **args) == task
    assert queue.status("tomi", task_id=task)["state"] == "queued"
    with pytest.raises(PermissionError):
        queue.submit("another", **args)
    for worker in ("w1", "w2", "w3"):
        queue.heartbeat(worker)
    with pytest.raises(PermissionError):
        queue.heartbeat("w4")
    claim_args = dict(project="AI26", dataset="posts", kinds=["chat"], lease_seconds=10)
    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(lambda w: queue.claim(w, **claim_args), ("w1", "w2")))
    assert sum(c is not None for c in claims) == 1
    old = next(c for c in claims if c)
    clock[0] += 11
    new = queue.claim("w2", **claim_args)
    assert new["id"] == old["id"]
    with pytest.raises(PermissionError):
        queue.finish(old["worker"], task_id=task, lease=old["lease"], result_ref="ref:stale")
    queue.finish("w2", task_id=task, lease=new["lease"], result_ref="ref:result")
    assert queue.status("tomi", task_id=task)["state"] == "completed"
    assert [e["state"] for e in queue.events("tomi", project="AI26", dataset="posts")] == [
        "queued", "claimed", "queued", "claimed", "completed"]
    args = dict(project="AI26", dataset="posts", query="some  query", revision="v1", model=ROUTES["rag"][1])
    queue.cache_put("tomi", **args, result_ref="ref:cached")
    assert queue.cache_get("tomi", **args) == "ref:cached"
    assert queue.cache_get("w1", **args) is None
    assert queue.cache_get("tomi", **(args | {"revision": "v2"})) is None
    clock[0] += 86400
    assert queue.cache_get("tomi", **args) is None


def test_signed_transport_and_single_worker_children(tmp_path):
    async def scenario():
        server_id = ensure_node_identity(str(tmp_path / "server"))
        tomi = ensure_node_identity(str(tmp_path / "tomi"))
        worker = ensure_node_identity(str(tmp_path / "worker"))
        stranger = ensure_node_identity(str(tmp_path / "stranger"))
        p = Policy().allow("task.submit", "AI26/posts", authors=(tomi["did"], worker["did"]))
        p.allow("task.read", "AI26/posts", authors=(tomi["did"], worker["did"]))
        p.allow("task.worker", "coordination", authors=(worker["did"],))
        p.allow("task.claim", "AI26/posts", authors=(worker["did"],))
        p.allow("task.execute.*", "AI26/posts", authors=(worker["did"],))
        queue = TaskQueue(tmp_path / "queue.db", p)
        transport = InMemoryTransport()
        await transport.start()
        await TaskServer(queue, server_id).serve(transport)
        human = TaskClient(transport, tomi, server_id["did"])
        agent = TaskClient(transport, worker, server_id["did"])
        denied = TaskClient(transport, stranger, server_id["did"])
        scope = dict(project="AI26", dataset="posts")
        args = dict(**scope, kind="chat", payload_ref="ref:question", request_key="question")
        parent = await human.call("submit", **args)
        with pytest.raises(RuntimeError):
            await denied.call("submit", **args)
        await agent.call("heartbeat")
        claim = await agent.call("claim", **scope, kinds=["chat","fetch_data"])
        child = await agent.call("submit", **scope, kind="fetch_data", payload_ref="ref:missing",
                                 request_key="child", parent=parent)
        await agent.call("defer", task_id=parent, lease=claim["lease"])
        claim = await agent.call("claim", **scope, kinds=["chat","fetch_data"])
        assert claim["id"] == child
        await agent.call("finish", task_id=child, lease=claim["lease"], result_ref="ref:evidence")
        claim = await agent.call("claim", **scope, kinds=["chat","fetch_data"])
        assert claim["id"] == parent
        await agent.call("finish", task_id=parent, lease=claim["lease"], result_ref="ref:answer")
        assert (await human.call("status", task_id=parent))["result"] == "ref:answer"
        await transport.stop()
    asyncio.run(scenario())
