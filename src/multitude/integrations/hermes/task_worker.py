"""One worker step; deployment supplies scoped tool/model implementations."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass

from multitude.integrations.hermes.model_routes import (
    NoModelAvailable,
    always_available,
    select_model,
)


class _CapacityLoss(NoModelAvailable):
    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind


@dataclass(frozen=True)
class Skill:
    version: str
    run: Callable[[dict, str], Awaitable[str | None]]


DEFAULT_READINESS_TIMEOUT = 25.0


async def work_once(client, project, dataset, skills: dict[str, Skill], *, heartbeat_interval=20,
                   probe=always_available, readiness=None,
                   readiness_timeout: float = DEFAULT_READINESS_TIMEOUT):
    """Execute one available task; handlers return only opaque result references.

    A handler that schedules children can return None to yield the parent.
    No generic shell or database access is exposed; private tool credentials
    and actual payload resolution belong to the deployment.
    """
    if readiness is not None and probe is not always_available:
        raise ValueError("use either readiness or probe")
    if not 0 < heartbeat_interval < 60:
        raise ValueError("heartbeat interval must be less than worker TTL")
    if not readiness_timeout > 0 or (readiness is not None and readiness_timeout >= 60 - heartbeat_interval):
        raise ValueError("readiness timeout must be positive and leave time for a heartbeat before worker TTL")
    await client.call("heartbeat")
    task = await client.call("claim", project=project, dataset=dataset, kinds=list(skills))
    if task is None:
        return None
    lease = {"task_id": task["id"], "lease": task["lease"]}
    try:
        if readiness is None:
            selection = select_model(task["kind"], probe)
        else:
            try:
                selection = await asyncio.wait_for(
                    asyncio.to_thread(readiness.select, project, dataset, task["kind"]),
                    readiness_timeout,
                )
            except TimeoutError:
                raise NoModelAvailable("readiness check timed out") from None
            # A paused process may resume after the claim was reassigned.
            # Check ownership before the handler can perform any side effects.
            await client.call("heartbeat")
            await client.call("renew", **lease)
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
        raise _CapacityLoss(task["kind"], str(unavailable)) from None
    except Exception:
        # A lost lease must not mask the original failure.
        with suppress(Exception):
            await client.call("finish", **lease, retry=True)
        raise
    return task["id"]


async def run_worker(client, scopes, skills, *, poll_interval=2, probe=always_available,
                     readiness=None, readiness_timeout: float = DEFAULT_READINESS_TIMEOUT):
    """Run until cancelled; one job at a time, round-robin across allowed scopes."""
    scopes = tuple(scopes)
    if not scopes or poll_interval <= 0:
        raise ValueError("worker requires scopes and positive poll interval")
    while True:
        for project, dataset in scopes:
            # A released high-priority task would otherwise win every poll.
            # Skip only its skill for this pass, preserving the queue's ordering.
            eligible = dict(skills)
            while eligible:
                try:
                    await work_once(client, project, dataset, eligible, probe=probe,
                                    readiness=readiness, readiness_timeout=readiness_timeout)
                    break
                except _CapacityLoss as unavailable:
                    del eligible[unavailable.kind]
        await asyncio.sleep(poll_interval)
