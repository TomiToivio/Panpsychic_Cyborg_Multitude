"""One worker step; deployment supplies scoped tool/model implementations."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Awaitable, Callable

from multitude.integrations.hermes.task_queue import ROUTES


@dataclass(frozen=True)
class Skill:
    version: str
    run: Callable[[dict, str], Awaitable[str | None]]


async def work_once(client, project, dataset, skills: dict[str, Skill]):
    """Execute one available task; handlers return only opaque result references.

    A handler that schedules children can return None to yield the parent.
    No generic shell or database access is exposed; private tool credentials
    and actual payload resolution belong to the deployment.
    """
    await client.call("heartbeat")
    task = await client.call("claim", project=project, dataset=dataset, kinds=list(skills))
    if task is None:
        return None
    lease = {"task_id": task["id"], "lease": task["lease"]}
    try:
        model = ROUTES[task["kind"]][1]
        result = await skills[task["kind"]].run(task, model)
        if result is None:
            await client.call("defer", **lease)
        else:
            await client.call("finish", **lease, result_ref=result)
    except Exception:
        await client.call("finish", **lease, retry=True)
        raise
    return task["id"]
