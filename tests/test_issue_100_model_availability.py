"""#100: model unavailability must degrade or wait — never burn the retry budget.

The acceptance list names two behaviours the worker did not have: verifying that the routed model is available,
and defined fallback behaviour when it is not. Before this, `work_once` read `ROUTES[kind][1]` and ran it; if
that model was down, the handler raised, `finish(retry=True)` charged an attempt, and a provider outage could
walk a perfectly good task into the dead-letter list. That is precisely what happened to sixteen analysis
cycles parked by a capacity outage on 2026-12-08, and the queue could not tell "no capacity" from "bad job".

Three properties are pinned here:
* the declared model is used when it is up;
* a fallback is used when declared, and the substitution is visible;
* with nothing available the task is **released**, its attempt count unchanged, and it stays claimable.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from multitude.integrations.hermes.model_routes import (  # noqa: E402
    FALLBACKS,
    NoModelAvailable,
    select_model,
)
from multitude.integrations.hermes.task_queue import TaskQueue  # noqa: E402

# ---------------------------------------------------------------------------------------------- selection

def test_the_declared_model_is_used_when_it_is_up() -> None:
    selection = select_model("analysis", lambda model: True)
    assert (selection.model, selection.requested, selection.substituted) == (
        "gemma4:31b-cloud", "gemma4:31b-cloud", False)
    assert selection.describe() == "gemma4:31b-cloud"


def test_a_declared_fallback_is_used_and_named() -> None:
    down = {"gemma4:31b-cloud"}
    selection = select_model("analysis", lambda model: model not in down)
    assert selection.model == "gemma4:e4b"
    assert selection.substituted is True
    assert selection.describe() == "gemma4:e4b (fallback for gemma4:31b-cloud)"


def test_a_tier_4_task_degrades_by_one_step_not_to_the_cheapest_model() -> None:
    down = {"deepseek-v4.1-flash:cloud"}
    selection = select_model("chat", lambda model: model not in down)
    assert selection.model == "gemma4:31b-cloud", "escalation and degradation are decisions, not reflexes"


def test_with_nothing_available_the_selection_refuses() -> None:
    with pytest.raises(NoModelAvailable) as caught:
        select_model("rag", lambda model: False)
    message = str(caught.value)
    assert "gemma4:e4b" in message and "released" in message


def test_tier_1_needs_no_model_and_never_falls_sideways() -> None:
    assert FALLBACKS["python"] == ()
    assert select_model("lookup", lambda model: False).model == "python"


def test_an_unknown_skill_is_a_contract_error_not_a_model_error() -> None:
    with pytest.raises(ValueError):
        select_model("teleport", lambda model: True)


# -------------------------------------------------------------------------------------- queue release

class _Decision:
    value = "allow"


class _Policy:
    def authorize(self, actor, action, scope):  # noqa: D401 - test double
        return None

    def decide(self, actor, action, scope):  # noqa: D401 - test double
        return _Decision()


def _claim(tmp_path):
    queue = TaskQueue(tmp_path / "tasks.db", _Policy())
    task = queue.submit(
        "did:pcm:worker", project="ai26", dataset="records", kind="analysis",
        payload_ref="report:2026-12-11", request_key="k1",
    )
    queue.heartbeat("did:pcm:worker")
    lease = queue.claim("did:pcm:worker", project="ai26", dataset="records", kinds=["analysis"])
    assert lease and lease["id"] == task
    return queue, task, lease["lease"]


def test_release_returns_the_task_without_charging_an_attempt(tmp_path) -> None:
    queue, task, lease = _claim(tmp_path)
    before = queue.status("did:pcm:worker", task_id=task)["attempts"]

    queue.release("did:pcm:worker", task_id=task, lease=lease, reason="no_model")

    status = queue.status("did:pcm:worker", task_id=task)
    assert status["state"] == "queued"
    assert status["attempts"] == before - 1, "an outage must not consume the retry budget"
    again = queue.claim("did:pcm:worker", project="ai26", dataset="records", kinds=["analysis"])
    assert again and again["id"] == task, "a released task stays claimable"


def test_release_refuses_a_foreign_or_stale_lease(tmp_path) -> None:
    queue, task, lease = _claim(tmp_path)
    with pytest.raises(PermissionError):
        queue.release("did:pcm:worker", task_id=task, lease="not-the-lease")


def test_release_records_the_reason_in_the_event_log(tmp_path) -> None:
    queue, task, lease = _claim(tmp_path)
    queue.release("did:pcm:worker", task_id=task, lease=lease, reason="no_model")
    states = [event["state"] for event in queue.events("did:pcm:worker", project="ai26", dataset="records")]
    assert "released:no_model" in states
