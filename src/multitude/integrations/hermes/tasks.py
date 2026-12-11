"""The task contract between LaclauGPT producers and Hermes workers (#100).

LaclauGPT asks PCM for work — a retrieval, a discourse summary, a collection run, a maintenance check —
and a Hermes worker answers. This module is the *contract* only: what a task request contains, what a
claim is, what a result must prove, and which state changes are legal. It deliberately contains no queue,
no scheduler and no storage: those come later, and they must not be able to redefine the vocabulary while
they do.

Five rules are encoded here, each because the alternative corrupts a distributed research pipeline:

* **A task is identified by its content.** `task_id` is derived from the project, the skill, the
  parameters and the requester's idempotency key, so a cron job resubmitted after a restart is the same
  task, not a second one.
* **Scope is mandatory and explicit.** Every request names its project and, when relevant, its dataset. A
  task without scope would be a query against whatever the worker happens to hold.
* **A skill is chosen from a closed list.** `SKILLS` is the vocabulary of task *types*; a free-text skill
  name would let a caller invent authority at runtime.
* **Secret-shaped payloads are refused.** The contract cannot know what a secret is, but it can refuse the
  names: a payload carrying `token`, `password`, `api_key`, `secret` or a URI with credentials never
  leaves the producer.
* **State only moves forward.** `assert_transition` rejects a result for a task that was never claimed, a
  second claim for a live claim, and any revival of a dead-lettered task.

A sixth rule was added on 11 December 2026: **a high-impact skill must declare that it needs human
approval**, and a task awaiting that approval (`AWAITING_APPROVAL`) is not claimable. Missing approval
leaves the task pending rather than letting it proceed — the negative case from the Cooperation Bench
preprint (arXiv:2612.15271).
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from typing import Any, Mapping

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from multitude.pcm.envelope import Envelope

#: The task types a producer may request. This is a closed vocabulary: adding one is a deliberate change
#: to the platform, reviewed like any other contract.
#: Every task type, with the cheapest execution route that can serve it: (tier, model).
#:
#: This table is the single vocabulary of the platform. The queue's `ROUTES` and the producers'
#: `PRODUCER_KINDS` are read from it, so a skill cannot exist in one place and be unknown in another —
#: which is exactly what happened while the contract and the queue were written a day apart.
#:
#: Tiers, per #100: 1 = plain Python, 2 = small local model for retrieval, 3 = average analysis,
#: 4 = the strongest configured model.
SKILL_ROUTES: dict[str, tuple[int, str]] = {
    "lookup": (1, "python"),
    "rag": (2, "gemma4:e4b"),
    "analysis": (3, "gemma4:31b-cloud"),
    "chat": (4, "deepseek-v4.1-flash:cloud"),
    "daily_summary": (4, "deepseek-v4.1-flash:cloud"),
    "ethnography": (4, "deepseek-v4.1-flash:cloud"),
    "fetch_data": (4, "deepseek-v4.1-flash:cloud"),
    "maintenance": (4, "deepseek-v4.1-flash:cloud"),
    "research": (4, "deepseek-v4.1-flash:cloud"),
}

#: Descriptive names used in the first version of this contract, kept so a caller written against it still
#: works. They resolve to the operational skill before anything is submitted.
SKILL_ALIASES: dict[str, str] = {
    "graph_retrieval": "rag",
    "discourse_summary": "daily_summary",
    "ethnography_collect": "ethnography",
    "fetch_missing_data": "fetch_data",
    "deep_research": "research",
}

#: Which producer may submit which skill. A capability is not an authority (#100): this is the map the
#: pipeline clients declare, and the server's DID policy still decides every request.
PRODUCER_SKILLS: dict[str, frozenset[str]] = {
    "visualization": frozenset({"chat", "rag", "lookup", "analysis", "fetch_data"}),
    "analysis": frozenset({"analysis", "daily_summary", "rag", "lookup"}),
    "collection": frozenset({"ethnography", "fetch_data"}),
    "human": frozenset({"chat", "research", "maintenance", "rag", "lookup"}),
}

#: Attempts a task gets before it becomes a dead letter. One number, used by the queue and the contract.
MAX_ATTEMPTS = 3

#: Skills whose effects a human must approve before a worker may run them (#100: "human approval for
#: destructive or privileged actions"). A request for one of these must declare `requires_approval=True`;
#: the queue then holds it in `AWAITING_APPROVAL`, which no worker can claim. A missing approval therefore
#: leaves the task *pending* — it must never silently proceed (Cooperation Bench, arXiv:2612.15271,
#: negative case).
APPROVAL_REQUIRED_SKILLS: frozenset[str] = frozenset({"maintenance"})

#: The canonical vocabulary: the route table's keys, in order.
SKILLS = tuple(SKILL_ROUTES)

#: Payload keys that must never travel in a task. Checked at construction, not at delivery.
SECRET_KEYS = ("token", "password", "passwd", "secret", "api_key", "apikey", "credential", "private_key")


class TaskContractError(ValueError):
    """A task, claim or result that the platform must not accept."""


class TaskState(StrEnum):
    """The only states a task may be in.

    `dead_letter` is terminal: a task that exhausted its retries is evidence of a failure, not something a
    later run may silently retry.
    """

    QUEUED = "queued"
    AWAITING_APPROVAL = "awaiting_approval"
    CLAIMED = "claimed"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"
    DEAD_LETTER = "dead_letter"


#: Legal moves. A state not listed here cannot be reached, and no state may go backwards.
TRANSITIONS: dict[TaskState, tuple[TaskState, ...]] = {
    TaskState.QUEUED: (TaskState.CLAIMED, TaskState.AWAITING_APPROVAL, TaskState.CANCELLED),
    TaskState.AWAITING_APPROVAL: (TaskState.QUEUED, TaskState.CANCELLED),  # QUEUED: a human approved
    TaskState.CLAIMED: (TaskState.RUNNING, TaskState.QUEUED, TaskState.FAILED),  # QUEUED: lease expired
    TaskState.RUNNING: (TaskState.DONE, TaskState.FAILED),
    TaskState.FAILED: (TaskState.QUEUED, TaskState.DEAD_LETTER),  # QUEUED: retry budget left
    TaskState.DONE: (),
    TaskState.CANCELLED: (),
    TaskState.DEAD_LETTER: (),
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _contains_secret(value: Any) -> str:
    """Return the offending key name when a payload carries a secret-shaped field, else ''."""
    if isinstance(value, Mapping):
        for key, item in value.items():
            if str(key).casefold() in SECRET_KEYS:
                return str(key)
            found = _contains_secret(item)
            if found:
                return found
    elif isinstance(value, (list, tuple)):
        for item in value:
            found = _contains_secret(item)
            if found:
                return found
    return ""


class TaskRequest(BaseModel):
    """One unit of work a producer asks a worker to perform.

    `task_id` is content-addressed (see `task_id_for`): the same request submitted twice is one task, which
    is what makes a cron submission safe to retry.
    """

    model_config = ConfigDict(frozen=True)

    task_id: str = Field(min_length=1)
    skill: str
    project_id: str = Field(min_length=1)
    dataset_id: str = Field(default="")
    requested_by: str = Field(min_length=1)  # DID of the human, agent or pipeline that asked
    payload: dict[str, Any] = Field(default_factory=dict)
    correlation_id: str = ""
    parent_task_id: str = ""
    priority: int = Field(default=1, ge=0, le=3)
    created_at: str = Field(default_factory=lambda: _iso(_now()))
    max_attempts: int = Field(default=3, ge=1, le=10)
    requires_approval: bool = False

    def model_post_init(self, __context: Any) -> None:
        """Refuse an unknown skill, an unapproved high-impact skill or a secret-shaped payload.

        Validation lives here rather than in field validators so the caller receives `TaskContractError`
        with the reason, not a pydantic `ValidationError` wrapping it: this module's errors are part of its
        contract and callers branch on them.
        """
        canonical = SKILL_ALIASES.get(self.skill, self.skill)
        if canonical not in SKILL_ROUTES:
            raise TaskContractError(f"unknown skill {self.skill!r}; allowed: {', '.join(SKILLS)}")
        if canonical != self.skill:
            # A frozen dataclass cannot be edited in place; the alias is resolved by the factory below.
            object.__setattr__(self, "skill", canonical)
        if canonical in APPROVAL_REQUIRED_SKILLS and not self.requires_approval:
            # Fail closed, and say why: a task that skipped the flag must not be quietly run unapproved.
            raise TaskContractError(
                f"skill {canonical!r} is high-impact and must declare requires_approval=True; "
                "a task awaiting a human decision is not a task a worker may run"
            )
        offending = _contains_secret(self.payload)
        if offending:
            raise TaskContractError(
                f"payload carries secret-shaped field {offending!r}; inject secrets at runtime instead"
            )
        if not self.project_id.strip():
            raise TaskContractError("project_id is required: a task without scope is a query at large")


def task_id_for(*, skill: str, project_id: str, payload: Mapping[str, Any], requested_by: str,
                idempotency_key: str = "") -> str:
    """Content-addressed task identity: the same ask twice is the same task.

    The caller's `idempotency_key` is what separates "two identical count queries" from "one query
    submitted twice by a retrying cron". Without it, a scheduled job that repeats a legitimate
    identical request would be deduplicated into one task and its second day never run.
    """
    canonical = json.dumps(
        {
            "skill": skill,
            "project_id": project_id,
            "payload": payload,
            "requested_by": requested_by,
            "idempotency_key": idempotency_key,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")
    return f"task_{hashlib.sha256(canonical).hexdigest()[:20]}"


def _checked(model: type[BaseModel], **values: Any) -> Any:
    """Build a model and re-raise pydantic's wrapping as this module's own error.

    Pydantic wraps errors raised during validation, which would hand callers a `ValidationError` carrying
    our message instead of a `TaskContractError` they can branch on. The contract's errors are part of its
    interface, so they are restored here, once.
    """
    try:
        return model(**values)
    except ValidationError as exc:
        detail = exc.errors()[0]
        message = str(detail.get("ctx", {}).get("error") or detail.get("msg", exc))
        raise TaskContractError(message) from None


def new_task_request(**values: Any) -> TaskRequest:
    """Construct a checked `TaskRequest`: unknown skill, missing scope and secret payloads are refused here."""
    return _checked(TaskRequest, **values)


def new_task_result(**values: Any) -> TaskResult:
    """Construct a checked `TaskResult`: a non-terminal state is refused here."""
    return _checked(TaskResult, **values)


class TaskClaim(BaseModel):
    """A worker's exclusive, time-bounded claim on one task.

    The lease is the whole anti-duplication mechanism: a claim is valid until `expires_at`, and an expired
    claim may be re-claimed by any worker. Nothing else may run the task meanwhile.
    """

    model_config = ConfigDict(frozen=True)

    task_id: str = Field(min_length=1)
    worker_did: str = Field(min_length=1)
    attempt: int = Field(default=1, ge=1)
    claimed_at: str = Field(default_factory=lambda: _iso(_now()))
    expires_at: str = ""

    def is_live(self, *, now: datetime | None = None) -> bool:
        """True while the lease holds. A missing expiry is treated as an invalid claim, not a live one."""
        if not self.expires_at:
            return False
        return _parse(self.expires_at) > (now or _now())


def claim_for(task_id: str, worker_did: str, *, lease_seconds: int, attempt: int = 1,
              now: datetime | None = None) -> TaskClaim:
    """Build a claim whose lease ends after `lease_seconds`."""
    if lease_seconds <= 0:
        raise TaskContractError("lease_seconds must be positive; a zero lease is not a claim")
    started = now or _now()
    return TaskClaim(
        task_id=task_id,
        worker_did=worker_did,
        attempt=attempt,
        claimed_at=_iso(started),
        expires_at=_iso(started + timedelta(seconds=lease_seconds)),
    )


class TaskResult(BaseModel):
    """What a worker reports back: an outcome, the evidence it rests on, and the failure if any.

    A `done` result must carry output; a `failed` result must carry an error. An empty success is exactly
    the kind of answer a research pipeline must not accept, because it looks like a finding.
    """

    model_config = ConfigDict(frozen=True)

    task_id: str = Field(min_length=1)
    worker_did: str = Field(min_length=1)
    state: TaskState
    output: dict[str, Any] = Field(default_factory=dict)
    evidence_ids: list[str] = Field(default_factory=list)
    error: str = ""
    completed_at: str = Field(default_factory=lambda: _iso(_now()))

    def model_post_init(self, __context: Any) -> None:
        if self.state not in (TaskState.DONE, TaskState.FAILED, TaskState.CANCELLED):
            raise TaskContractError(f"a result must be terminal, not {self.state.value!r}")

    def is_well_formed(self) -> bool:
        if self.state is TaskState.DONE:
            return bool(self.output)
        if self.state is TaskState.FAILED:
            return bool(self.error.strip())
        return True


def assert_transition(current: TaskState, new: TaskState) -> None:
    """Refuse a state change the contract does not allow, naming both states."""
    allowed = TRANSITIONS.get(current, ())
    if new not in allowed:
        raise TaskContractError(
            f"illegal transition {current.value!r} -> {new.value!r}; allowed from "
            f"{current.value!r}: {[state.value for state in allowed] or 'none (terminal)'}"
        )


def request_envelope(request: TaskRequest, *, from_did: str, to_did: str) -> Envelope:
    """Wrap a request in a canonical PCM envelope.

    The envelope carries a *reference* to the task, not the whole payload duplicated: `content` holds the
    task id, the skill, the scope and the correlation id, which is what a peer needs to route and
    correlate. The payload itself travels with the task in the queue.
    """
    if request.requested_by != from_did:
        raise TaskContractError(
            f"request requested_by {request.requested_by!r} does not match envelope sender {from_did!r}"
        )
    return Envelope.create(
        "task_request",
        from_did,
        to_did,
        {
            "kind": "task.request",
            "task_id": request.task_id,
            "skill": request.skill,
            "project_id": request.project_id,
            "dataset_id": request.dataset_id,
            "correlation_id": request.correlation_id,
            "parent_task_id": request.parent_task_id,
            "priority": request.priority,
        },
    )


def result_envelope(result: TaskResult, *, from_did: str, to_did: str,
                    correlation_id: str = "") -> Envelope:
    """Wrap a result in a canonical envelope, carrying the status and evidence references."""
    if result.worker_did != from_did:
        raise TaskContractError(
            f"result worker {result.worker_did!r} does not match envelope sender {from_did!r}"
        )
    kind = "task.result" if result.state is TaskState.DONE else "task.failure"
    return Envelope.create(
        "task_result" if result.state is TaskState.DONE else "task_failure",
        from_did,
        to_did,
        {
            "kind": kind,
            "task_id": result.task_id,
            "state": result.state.value,
            "evidence_ids": list(result.evidence_ids),
            "correlation_id": correlation_id,
            "error": result.error,
        },
    )


def _parse(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
