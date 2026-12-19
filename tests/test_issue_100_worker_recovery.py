"""#100 regression: a missing model must not terminate the continuous worker loop.

Only synthetic references and signed in-memory RPCs. No live models or data.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from multitude.integrations.hermes.task_protocol import TaskClient, TaskServer
from multitude.integrations.hermes.task_queue import TaskQueue
from multitude.integrations.hermes.task_worker import Skill, run_worker
from multitude.pcm.bootstrap import ensure_node_identity
from multitude.pcm.policy import Policy
from multitude.pcm.transport import InMemoryTransport


@pytest.mark.parametrize("lookup_scope", ["PCM/fixture", "AI26/posts"])
def test_continuous_worker_survives_capacity_loss_and_recovers(tmp_path: Path, lookup_scope) -> None:
    async def scenario() -> None:
        identities = {name: ensure_node_identity(str(tmp_path / name))
                      for name in ("server", "producer", "worker")}
        producer_did = identities["producer"]["did"]
        worker_did = identities["worker"]["did"]
        policy = Policy()
        for scope in ("AI26/posts", "PCM/fixture"):
            policy.allow("task.submit", scope, authors=(producer_did,))
            policy.allow("task.read", scope, authors=(producer_did,))
            policy.allow("task.claim", scope, authors=(worker_did,))
        policy.allow("task.worker", "coordination", authors=(worker_did,))
        policy.allow("task.execute.rag", "AI26/posts", authors=(worker_did,))
        policy.allow("task.execute.lookup", lookup_scope, authors=(worker_did,))

        queue = TaskQueue(tmp_path / "queue.db", policy)
        transport = InMemoryTransport()
        await transport.start()
        polling = None
        try:
            await TaskServer(queue, identities["server"]).serve(transport)
            def client(name):
                return TaskClient(transport, identities[name], identities["server"]["did"])

            producer = client("producer")
            worker = client("worker")
            unavailable = await producer.call(
                "submit", project="AI26", dataset="posts", kind="rag",
                payload_ref="ref:synthetic-rag", request_key="rag-first", priority=3,
            )
            deterministic = await producer.call(
                "submit", project=lookup_scope.split("/")[0], dataset=lookup_scope.split("/")[1], kind="lookup",
                payload_ref="ref:synthetic-count", request_key="lookup-second",
            )
            capacity = {"available": False}
            seen = []
            async def handle(task, model):
                seen.append((task["id"], model))
                return "ref:synthetic-" + task["kind"]

            polling = asyncio.create_task(run_worker(
                worker,
                [("AI26", "posts"), ("PCM", "fixture")],
                {"rag": Skill("1", handle), "lookup": Skill("1", handle)},
                poll_interval=0.01,
                probe=lambda model: capacity["available"],
            ))
            async def until(predicate):
                for _ in range(150):
                    if predicate():
                        return
                    await asyncio.sleep(.01)
                raise AssertionError("worker did not make expected progress")

            async def status(task_id):
                return await producer.call("status", task_id=task_id)

            # A missing model must not terminate the loop or block deterministic tasks.
            for _ in range(150):
                if (await status(deterministic))["state"] == "completed":
                    break
                await asyncio.sleep(.01)
            assert not polling.done(), "capacity exception must not escape run_worker"
            assert (await status(deterministic))["state"] == "completed"
            blocked = await status(unavailable)
            assert blocked["state"] == "queued"
            assert blocked["attempts"] == 0
            assert not any(task == unavailable for task, _ in seen)

            capacity["available"] = True
            for _ in range(150):
                if (await status(unavailable))["state"] == "completed":
                    break
                await asyncio.sleep(.01)
            assert (await status(unavailable))["state"] == "completed"
            assert (unavailable, "gemma4:e4b") in seen
            states = [e["state"] for e in await producer.call(
                "events", project="AI26", dataset="posts")]
            assert "released:no_model" in states and "completed" in states
        finally:
            if polling:
                polling.cancel()
                await asyncio.gather(polling, return_exceptions=True)
            await transport.stop()

    asyncio.run(scenario())
