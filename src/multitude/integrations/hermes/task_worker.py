"""One worker step; deployment supplies scoped tool/model implementations."""
from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass
from typing import Awaitable, Callable

from multitude.integrations.hermes.model_routes import NoModelAvailable, always_available, select_model


@dataclass(frozen=True)
class Skill:
    version: str
    run: Callable[[dict, str], Awaitable[str | None]]


async def work_once(client, project, dataset, skills: dict[str, Skill], *, heartbeat_interval=20,
                   probe=always_available):
    """Execute one available task; handlers return only opaque result references.

    A handler that schedules children can return None to yield the parent.
    No generic shell or database access is exposed; private tool credentials
    and actual payload resolution belong to the deployment.
    """
    if not 0 < heartbeat_interval < 60:
        raise ValueError("heartbeat interval must be less than worker TTL")
    await client.call("heartbeat")
    task = await client.call("claim", project=project, dataset=dataset, kinds=list(skills))
    if task is None:
        return None
    lease = {"task_id": task["id"], "lease": task["lease"]}
    try:
        selection = select_model(task["kind"], probe)
        model = selection.model
        async def keep_lease():
            while True:
                await asyncio.sleep(heartbeat_interval)
                await client.call("heartbeat")
                await client.call("renew", **lease)

        execution = asyncio.create_task(skills[task["kind"]].run(task, model))
        renewal = asyncio.create_task(keep_lease())
        try:
            done, _ = await asyncio.wait({execution, renewal}, return_when=asyncio.FIRST_COMPLETED)
            if renewal in done:
                renewal.result()
            result = execution.result()
        finally:
            for job in (execution, renewal):
                if not job.done():
                    job.cancel()
            await asyncio.gather(execution, renewal, return_exceptions=True)
        if result is None:
            await client.call("defer", **lease)
        else:
            await client.call("finish", **lease, result_ref=result,
                              model=selection.model, requested=selection.requested)
    except NoModelAvailable as unavailable:
        # No capacity is not a failure: release the task instead of charging it an attempt, so a provider
        # outage cannot walk a good task into the dead-letter list (#100).
        with suppress(Exception):
            await client.call("release", **lease, reason="no_model")
        raise NoModelAvailable(str(unavailable)) from None
    except Exception:
        # A lost lease must not mask the original failure.
        with suppress(Exception):
            await client.call("finish", **lease, retry=True)
        raise
    return task["id"]


async def run_worker(client, scopes, skills, *, poll_interval=2, probe=always_available):
    """Run until cancelled; one job at a time, round-robin across allowed scopes.

    A scope whose models are all unavailable must never stop the worker: the task was already released
    back to the queue without spending an attempt, so the loop simply moves on. When capacity returns,
    the next claim picks the task up again (#100).
    """
    scopes = tuple(scopes)
    if not scopes or poll_interval <= 0:
        raise ValueError("worker requires scopes and positive poll interval")
    while True:
        for project, dataset in scopes:
            try:
                await work_once(client, project, dataset, skills, probe=probe)
            except NoModelAvailable:
                # No capacity is a property of the moment, not of the task; release already happened
                # inside work_once. Leave the loop alive and try the other scopes.
                continue
        await asyncio.sleep(poll_interval)
