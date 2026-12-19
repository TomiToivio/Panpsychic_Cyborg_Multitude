"""#100: the continuous worker survives model unavailability and records model provenance.

2026-12-12 watch finding: `work_once` accepts a probe and raises `NoModelAvailable`
after releasing the lease, but `run_worker` neither forwarded the probe nor caught
the exception — a capacity outage could terminate the continuous polling loop, and
a worker had no way to exercise the availability mechanism at all.

Pinned here:
* the loop stays alive while every model in one scope is down;
* the unavailable task is released back to `queued` without consuming an attempt;
* the other scope still completes;
* when capacity returns, the same loop claims and completes the waiting task;
* the completed row records the model that actually ran and the one requested.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from multitude.integrations.hermes.task_queue import TaskQueue  # noqa: E402
from multitude.integrations.hermes.task_worker import Skill, run_worker  # noqa: E402


class _Decision:
    value = "allow"


class _Policy:
    def authorize(self, actor, action, scope):  # noqa: D401 - test double
        return None

    def decide(self, actor, action, scope):  # noqa: D401 - test double
        return _Decision()


WORKER = "did:pcm:worker"


class _Client:
    """In-process stand-in for the signed TaskClient: dispatches to the real queue."""

    def __init__(self, queue, actor=WORKER):
        self.queue = queue
        self.actor = actor

    async def call(self, operation, **args):
        return getattr(self.queue, operation)(self.actor, **args)


def _handler(result_ref):
    async def run(task, model):  # noqa: ARG001 - contract signature
        return result_ref
    return run


def _new_queue(tmp_path, name):
    return TaskQueue(tmp_path / name, _Policy())


def test_finish_records_the_model_that_ran_and_the_one_requested(tmp_path) -> None:
    queue = _new_queue(tmp_path, "provenance.db")
    task = queue.submit(WORKER, project="ai26", dataset="records", kind="analysis",
                        payload_ref="report:2026-12-11", request_key="k1")
    queue.heartbeat(WORKER)
    lease = queue.claim(WORKER, project="ai26", dataset="records", kinds=["analysis"])

    queue.finish(WORKER, task_id=task, lease=lease["lease"], result_ref="ref:answer",
                 model="gemma4:e4b", requested="gemma4:31b-cloud")

    status = queue.status(WORKER, task_id=task)
    assert status["state"] == "completed"
    assert status["model"] == "gemma4:e4b", "the actual model is part of result provenance"
    assert status["requested_model"] == "gemma4:31b-cloud", "the declared model is part of provenance"


def test_finish_accepts_model_fields_for_old_databases(tmp_path) -> None:
    """Schema migration: a queue created before the provenance columns still accepts model fields."""
    path = tmp_path / "old.db"
    import sqlite3
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, actor TEXT NOT NULL, project TEXT NOT NULL, "
                   "dataset TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL, "
                   "request_key TEXT NOT NULL, parent TEXT, depth INTEGER NOT NULL, "
                   "priority INTEGER NOT NULL, created REAL NOT NULL, "
                   "state TEXT NOT NULL DEFAULT 'queued', worker TEXT, lease TEXT, expiry REAL, "
                   "attempts INTEGER NOT NULL DEFAULT 0, result TEXT, "
                   "UNIQUE(actor, project, dataset, request_key))")
    queue = TaskQueue(path, _Policy())
    task = queue.submit(WORKER, project="ai26", dataset="records", kind="analysis",
                        payload_ref="report:2026-12-11", request_key="k1")
    queue.heartbeat(WORKER)
    lease = queue.claim(WORKER, project="ai26", dataset="records", kinds=["analysis"])
    queue.finish(WORKER, task_id=task, lease=lease["lease"], result_ref="ref:answer",
                 model="gemma4:e4b", requested="gemma4:31b-cloud")
    status = queue.status(WORKER, task_id=task)
    assert status["model"] == "gemma4:e4b"
    assert status["requested_model"] == "gemma4:31b-cloud"


def test_worker_survives_a_capacity_outage_and_finishes_when_capacity_returns(tmp_path) -> None:
    queue = _new_queue(tmp_path, "resilience.db")
    # A: analysis on a scope whose models are down (tier 3, fallback tier 2, nothing available).
    task_a = queue.submit(WORKER, project="ai26", dataset="unavailable", kind="analysis",
                          payload_ref="report:2026-12-11", request_key="ka")
    # B: a tier-1 lookup on another scope; plain Python needs no model and must not wait on the probe.
    task_b = queue.submit(WORKER, project="ai26", dataset="records", kind="lookup",
                          payload_ref="query:2026-12-11", request_key="kb")

    probe_state = {"down": True}
    def probe(model):
        return not probe_state["down"]

    client = _Client(queue)
    skills = {
        "analysis": Skill(version="1", run=_handler("ref:a-done")),
        "lookup": Skill(version="1", run=_handler("ref:b-done")),
    }

    async def scenario():
        worker = asyncio.create_task(
            run_worker(client, [("ai26", "records"), ("ai26", "unavailable")], skills,
                       poll_interval=0.01, probe=probe))
        try:
            for _ in range(500):
                a = queue.status(WORKER, task_id=task_a)
                b = queue.status(WORKER, task_id=task_b)
                if b["state"] == "completed" and a["state"] == "queued":
                    break
                await asyncio.sleep(0.01)
            assert b["state"] == "completed", f"the healthy scope must finish: {b}"
            assert a["state"] == "queued", f"the unavailable task must wait: {a}"
            assert a["attempts"] == 0, "an outage must not consume the retry budget"
            assert not worker.done(), "a capacity outage must not terminate the worker loop"

            probe_state["down"] = False
            for _ in range(500):
                a = queue.status(WORKER, task_id=task_a)
                if a["state"] == "completed":
                    break
                await asyncio.sleep(0.01)
            assert a["state"] == "completed", f"restored capacity must finish the waiting task: {a}"
            assert a["result"] == "ref:a-done"
            assert a["model"] == "gemma4:31b-cloud", "the declared model runs once it is available"
            assert a["requested_model"] == "gemma4:31b-cloud"
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(scenario())


if __name__ == "__main__":  # pragma: no cover
    pytest.main([__file__, "-q"])