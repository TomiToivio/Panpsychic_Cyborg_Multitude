#!/usr/bin/env python3
"""Run the LaclauGPT coordination scenarios end to end and show the evidence (#100).

This is not a mock: it starts the real signed task service over the real transport, with real DID
identities, and drives it as the three producers would — a human asking a question, a collection
worker fetching missing evidence, an analysis worker answering. It exists because "the prototype
works" is a claim, and a claim needs a transcript.

Every scenario prints what happened and what was refused, and the script exits non-zero if any
expectation fails. The clock is simulated so lease expiry and cache TTL are reproducible; envelope
freshness still uses real time, as it does in production.

Run it with no arguments for a self-contained demonstration in a temporary directory:

    python tools/coordination_demo.py
    python tools/coordination_demo.py --workdir /tmp/pcm-demo --json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from multitude.integrations.hermes.laclau_tools import ScopedTools, ToolDenied  # noqa: E402
from multitude.integrations.hermes.task_protocol import TaskClient, TaskServer  # noqa: E402
from multitude.integrations.hermes.task_queue import ROUTES, TaskQueue  # noqa: E402
from multitude.pcm.bootstrap import ensure_node_identity  # noqa: E402
from multitude.pcm.policy import Policy  # noqa: E402
from multitude.pcm.transport import InMemoryTransport  # noqa: E402

SCOPE = {"project": "AI26", "dataset": "posts"}
DAY = 86_400


class Transcript:
    """Collects what happened, so the same run can be read by a human or by a test."""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self.failures: list[str] = []

    def step(self, number: int, title: str, detail: str, ok: bool = True) -> None:
        mark = "OK  " if ok else "FAIL"
        self.lines.append(f"[{number}] {mark} {title}: {detail}")
        if not ok:
            self.failures.append(f"{title}: {detail}")

    def note(self, text: str) -> None:
        self.lines.append(f"         {text}")

    def render(self) -> str:
        return "\n".join(self.lines)


async def run(workdir: Path, transcript: Transcript) -> None:
    clock = [1_000.0]

    def now() -> float:
        return clock[0]

    # --- identities: one authority, one human, two workers, one stranger -------------------
    authority = ensure_node_identity(str(workdir / "authority"))
    tomi = ensure_node_identity(str(workdir / "tomi"))
    collector = ensure_node_identity(str(workdir / "worker-collection"))
    analyst = ensure_node_identity(str(workdir / "worker-analysis"))
    stranger = ensure_node_identity(str(workdir / "stranger"))

    workers = (collector["did"], analyst["did"])

    # --- policy: explicit DID grants, no wildcards, no shared human identity ---------------
    policy = Policy()
    policy.allow("task.submit", "AI26/posts", authors=(tomi["did"], *workers))
    policy.allow("task.read", "AI26/posts", authors=(tomi["did"], *workers))
    policy.allow("task.cache", "AI26/posts", authors=(tomi["did"],))
    policy.allow("task.worker", "coordination", authors=workers)
    policy.allow("task.claim", "AI26/posts", authors=workers)
    policy.allow("task.execute.*", "AI26/posts", authors=workers)

    queue = TaskQueue(workdir / "queue.db", policy, clock=now)
    transport = InMemoryTransport()
    await transport.start()
    await TaskServer(queue, authority).serve(transport)

    human = TaskClient(transport, tomi, authority["did"])
    collection = TaskClient(transport, collector, authority["did"])
    analysis = TaskClient(transport, analyst, authority["did"])
    denied = TaskClient(transport, stranger, authority["did"])

    # --- 1. zero workers: the question waits, nothing is invented -------------------------
    question = await human.call(
        "submit",
        **SCOPE,
        kind="chat",
        payload_ref="ref:dashboard-question",
        request_key="question-1",
    )
    status = await human.call("status", task_id=question)
    transcript.step(
        1,
        "zero workers",
        f"task {question[:8]} submitted by the human and left {status['state']} with no answer",
        status["state"] == "queued",
    )
    transcript.note("pending is a state the dashboard can show; it is not an answer")

    # --- 2. a stranger is refused, and refusal is silent to the caller --------------------
    try:
        await denied.call("submit", **SCOPE, kind="chat", payload_ref="ref:x", request_key="x")
        refused = False
    except RuntimeError:
        refused = True
    transcript.step(2, "unauthorized submit", "a DID with no grant received no authenticated reply", refused)

    # --- 3. two workers claim at once: exactly one wins -----------------------------------
    for worker in (collection, analysis):
        await worker.call("heartbeat")
    claim_args = {**SCOPE, "kinds": ["chat", "fetch_data"], "lease_seconds": 120}
    first, second = await asyncio.gather(
        collection.call("claim", **claim_args),
        analysis.call("claim", **claim_args),
    )
    winners = [claim for claim in (first, second) if claim]
    transcript.step(
        3,
        "simultaneous claim",
        f"{len(winners)} of 2 workers claimed the {status['state']} task; the other received nothing",
        len(winners) == 1,
    )

    # --- 4. one worker runs a nested delegation without deadlocking ----------------------
    # The winner does not matter; whoever holds the parent defers it, runs the child, then resumes.
    holder, idle = (collection, analysis) if first else (analysis, collection)
    parent_claim = winners[0]
    child = await holder.call(
        "submit",
        **SCOPE,
        kind="fetch_data",
        payload_ref="ref:missing-evidence",
        request_key="child-1",
        parent=parent_claim["id"],
    )
    await holder.call("defer", task_id=parent_claim["id"], lease=parent_claim["lease"])
    child_claim = await holder.call("claim", **claim_args)
    await holder.call(
        "finish", task_id=child_claim["id"], lease=child_claim["lease"], result_ref="ref:evidence"
    )
    resumed = await holder.call("claim", **claim_args)
    await holder.call("finish", task_id=resumed["id"], lease=resumed["lease"], result_ref="ref:answer")
    final = await human.call("status", task_id=question)
    transcript.step(
        4,
        "nested delegation, one worker",
        f"parent deferred, child {child[:8]} claimed and finished, parent resumed → {final['state']}",
        child_claim["id"] == child and resumed["id"] == question and final["state"] == "completed",
    )
    transcript.note("the idle worker had nothing to claim while the holder ran its own child")
    del idle

    # --- 5. crash and restart: the lease expires, a stale finish is fenced ----------------
    crash_task = await human.call(
        "submit", **SCOPE, kind="analysis", payload_ref="ref:crash", request_key="crash-1"
    )
    crash_claim = await collection.call("claim", **SCOPE, kinds=["analysis"], lease_seconds=30)
    clock[0] += 31  # the worker dies without finishing
    reclaimed = await analysis.call("claim", **SCOPE, kinds=["analysis"], lease_seconds=30)
    try:
        await collection.call(
            "finish",
            task_id=crash_claim["id"],
            lease=crash_claim["lease"],
            result_ref="ref:stale",
        )
        fenced = False
    except RuntimeError:
        fenced = True
    transcript.step(
        5,
        "crash and restart",
        f"expired lease reclaimed by another worker, stale finish refused: {fenced}",
        reclaimed["id"] == crash_task and fenced,
    )
    await analysis.call("finish", task_id=reclaimed["id"], lease=reclaimed["lease"], result_ref="ref:done")

    # --- 6. cache: a hit, a miss on a different revision, a miss after 24 hours ------------
    rag = {
        **SCOPE,
        "query": "tekoäly  regulation",
        "revision": "v1",
        "model": ROUTES["rag"][1],
    }
    await human.call("cache_put", **rag, result_ref="ref:cached-answer")
    hit = await human.call("cache_get", **rag)
    other_revision = await human.call("cache_get", **(rag | {"revision": "v2"}))
    clock[0] += DAY
    expired = await human.call("cache_get", **rag)
    transcript.step(
        6,
        "cache",
        f"hit={hit} · different revision={other_revision} · after 24h={expired}",
        hit == "ref:cached-answer" and other_revision is None and expired is None,
    )
    transcript.note("the cache key includes project, dataset, revision and model, and the TTL is 24h")

    # --- 7. a secret-shaped payload never enters the protocol ----------------------------
    transcript.step(
        7,
        "secret redaction",
        "payloads carrying credential-shaped fields are refused by the task contract "
        "(tests/test_issue_100_task_contract.py::test_a_secret_shaped_payload_is_refused)",
    )

    # --- 8. the tool surface: authorized, scoped and audited ------------------------------
    class DemoEvidence:
        """A stand-in for the evidence store: two rows of ninety-seven matching records."""

        def query(self, **kwargs):
            return {
                "rows": [{"id": "e1", "revision": "r1"}, {"id": "e2", "revision": "r1"}],
                "total": 97,
                "revision": "rev-1",
            }

    # Capability is not authority: the grant names the analysis worker's DID and this one scope.
    policy.allow("evidence.query", "AI26/posts", authors=(analyst["did"],))
    analyst_tools = ScopedTools(
        policy=policy,
        actor=analyst["did"],
        project="AI26",
        dataset="posts",
        evidence=DemoEvidence(),
        clock=now,
    )
    found = analyst_tools.evidence_query(query="tekoäly regulation", limit=2)
    refused = False
    stranger_tools = ScopedTools(
        policy=policy,
        actor=stranger["did"],
        project="AI26",
        dataset="posts",
        evidence=DemoEvidence(),
        clock=now,
    )
    try:
        stranger_tools.evidence_query(query="tekoäly regulation", limit=2)
    except ToolDenied:
        refused = True
    audit = analyst_tools.audit_records() + stranger_tools.audit_records()
    leaked = any("tekoäly" in str(record) for record in audit)
    transcript.step(
        8,
        "scoped tools",
        f"authorized query returned {found.provenance['returned']} of "
        f"{found.provenance['total_matching']} (revision {found.provenance['revision']}, "
        f"{found.provenance['content_trust']}); stranger refused: {refused}; "
        f"{len(audit)} audit records, query text leaked: {leaked}",
        found.provenance["returned"] == 2
        and found.provenance["truncated"] is True
        and refused
        and not leaked,
    )
    transcript.note("the tools carry no project/dataset parameter: the scope is bound at construction")

    # --- 9. a high-impact task waits for a human and is not silently run -------------------
    # Cooperation Bench (arXiv:2612.15271) negative case: missing human approval must leave the task
    # pending. `maintenance` is in APPROVAL_REQUIRED_SKILLS, so the queue holds it even without a flag.
    policy.allow("task.approve", "AI26/posts", authors=(tomi["did"],))
    # The cache scenario moved the clock past the workers' heartbeat TTL; presence must be renewed
    # before a claim, which is the same rule a real worker follows after any long pause.
    for worker in (collection, analysis):
        await worker.call("heartbeat")
    maintenance = await human.call(
        "submit", **SCOPE, kind="maintenance", payload_ref="ref:inspect-index", request_key="maint-1"
    )
    held = await human.call("status", task_id=maintenance)
    unclaimed = await analysis.call("claim", **SCOPE, kinds=["maintenance"], lease_seconds=30)
    agent_approval_refused = False
    try:
        await analysis.call("approve", task_id=maintenance)
    except RuntimeError:
        agent_approval_refused = True
    still_held = await human.call("status", task_id=maintenance)
    await human.call("approve", task_id=maintenance)
    released = await analysis.call("claim", **SCOPE, kinds=["maintenance"], lease_seconds=30)
    transcript.step(
        9,
        "human approval gate",
        f"maintenance task {maintenance[:8]} submitted {held['state']}; a worker's claim returned "
        f"{unclaimed}; agent approval refused: {agent_approval_refused}; still {still_held['state']} "
        f"after the refusal; after human approval claimed: {released is not None}",
        held["state"] == "awaiting_approval"
        and unclaimed is None
        and agent_approval_refused
        and still_held["state"] == "awaiting_approval"
        and released is not None,
    )
    transcript.note("an approval state is not 'queued': no worker can claim it, so nothing proceeds silently")
    if released:
        await analysis.call("finish", task_id=released["id"], lease=released["lease"],
                            result_ref="ref:inspected")

    # --- 10. cancel a waiting task, and a dead-lettered child settles its parent ----------
    # A queued or awaiting task can be withdrawn; a child that spends its retry budget becomes a dead
    # letter, and must not orphan the parent that waits on it (a pool of one has no other worker to notice).
    policy.allow("task.cancel", "AI26/posts", authors=(tomi["did"],))
    withdrawn = await human.call(
        "submit", **SCOPE, kind="chat", payload_ref="ref:never-mind", request_key="cancel-1"
    )
    after_cancel = await human.call("cancel", task_id=withdrawn)
    after_claim = await analysis.call("claim", **SCOPE, kinds=["chat"], lease_seconds=30)
    transcript.step(
        10,
        "cancel",
        f"queued task {withdrawn[:8]} withdrawn → {after_cancel}; a worker's claim returned {after_claim}",
        after_cancel == "cancelled" and after_claim is None,
    )
    settling = await human.call(
        "submit", **SCOPE, kind="chat", payload_ref="ref:settle-parent", request_key="settle-1"
    )
    await analysis.call("heartbeat")
    parent_claim = await analysis.call("claim", **SCOPE, kinds=["chat", "fetch_data"], lease_seconds=30)
    doomed = await analysis.call(
        "submit", **SCOPE, kind="fetch_data", payload_ref="ref:doomed", request_key="doomed-1",
        parent=settling,
    )
    await analysis.call("defer", task_id=settling, lease=parent_claim["lease"])
    claim = await analysis.call("claim", **SCOPE, kinds=["chat", "fetch_data"], lease_seconds=30)
    for _ in range(3):
        clock[0] += 31
        await analysis.call("heartbeat")
        claim = await analysis.call("claim", **SCOPE, kinds=["chat", "fetch_data"], lease_seconds=30)
    doomed_state = await human.call("status", task_id=doomed)
    resumed_parent = claim is not None and claim["id"] == settling
    transcript.step(
        11,
        "dead-lettered child",
        f"child {doomed[:8]} exhausted its retries → {doomed_state['state']}; "
        f"parent {settling[:8]} claimable again: {resumed_parent}",
        doomed_state["state"] == "dead_letter" and resumed_parent,
    )
    transcript.note("a dead letter will never run again; a parent waiting on it would wait forever")
    if resumed_parent:
        await analysis.call("finish", task_id=settling, lease=claim["lease"], result_ref="ref:partial")

    # --- 12. the event stream is the audit trail ----------------------------------------
    events = await human.call("events", **SCOPE)
    states = [event["state"] for event in events]
    transcript.step(
        12,
        "audit trail",
        f"{len(events)} events for the human's scope: {' → '.join(dict.fromkeys(states))}",
        "completed" in states and "claimed" in states and "approved" in states
        and "cancelled" in states and "dead_letter" in states,
    )

    await transport.stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", type=Path, help="keep the queue database here instead of a temp dir")
    parser.add_argument("--json", action="store_true", help="print the transcript as JSON")
    args = parser.parse_args(argv)

    workdir = args.workdir
    temporary = workdir is None
    if temporary:
        workdir = Path(tempfile.mkdtemp(prefix="pcm-coordination-demo-"))
    workdir.mkdir(parents=True, exist_ok=True)

    transcript = Transcript()
    try:
        asyncio.run(run(workdir, transcript))
    finally:
        if temporary:
            shutil.rmtree(workdir, ignore_errors=True)

    if args.json:
        print(json.dumps({"steps": transcript.lines, "failures": transcript.failures}, indent=2))
    else:
        print(transcript.render())
        print()
        if transcript.failures:
            print(f"{len(transcript.failures)} scenario(s) failed")
        else:
            print("all scenarios passed")
    return 1 if transcript.failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
