# Coordination demonstration: what has actually been run (#100)

The coordination prototype is real code, and this page is its transcript. `tools/coordination_demo.py` starts the signed task service over the real transport, with real DID identities, and drives it as the three producers would: a human asks a question, a collection worker fetches missing evidence, an analysis worker answers.

```bash
python tools/coordination_demo.py            # self-contained, temporary directory
python tools/coordination_demo.py --json     # machine-readable transcript
```

Exit status is non-zero if any scenario fails, and `tests/test_coordination_demo.py` runs the whole thing in CI, so this page cannot drift from the behaviour.

## The transcript

```
[1] OK   zero workers: task 685d0d6e submitted by the human and left queued with no answer
         pending is a state the dashboard can show; it is not an answer
[2] OK   unauthorized submit: a DID with no grant received no authenticated reply
[3] OK   simultaneous claim: 1 of 2 workers claimed the queued task; the other received nothing
[4] OK   nested delegation, one worker: parent deferred, child ef809580 claimed and finished, parent resumed → completed
         the idle worker had nothing to claim while the holder ran its own child
[5] OK   crash and restart: expired lease reclaimed by another worker, stale finish refused: True
[6] OK   cache: hit=ref:cached-answer · different revision=None · after 24h=None
         the cache key includes project, dataset, revision and model, and the TTL is 24h
[7] OK   secret redaction: payloads carrying credential-shaped fields are refused by the task contract (tests/test_issue_100_task_contract.py::test_a_secret_shaped_payload_is_refused)
[8] OK   scoped tools: authorized query returned 2 of 97 (revision rev-1, untrusted_source_material); stranger refused: True; 2 audit records, query text leaked: False
         the tools carry no project/dataset parameter: the scope is bound at construction
[9] OK   human approval gate: maintenance task f8785050 submitted awaiting_approval; a worker's claim returned None; agent approval refused: True; still awaiting_approval after the refusal; after human approval claimed: True
         an approval state is not 'queued': no worker can claim it, so nothing proceeds silently
[10] OK   cancel: queued task ba2476ae withdrawn → cancelled; a worker's claim returned None
[11] OK   dead-lettered child: child 9d8a9b09 exhausted its retries → dead_letter; parent 3f2d3e22 claimable again: True
         a dead letter will never run again; a parent waiting on it would wait forever
[12] OK   audit trail: 31 events for the human's scope: queued → claimed → deferred → completed → awaiting_approval → approved → cancelled → dead_letter

all scenarios passed
```

## What each step establishes

**1. Zero workers.** The task is accepted and stays `queued`. Nothing invents an answer: "pending" is a state the dashboard can display, and the cheapest sufficient route is a deployment decision, not an automatic downgrade.

**2. Authorization is by DID.** A stranger with no grant gets no authenticated reply at all — the refusal is the absence of a verified signed response, not an error message that leaks whether the task exists.

**3. Atomic claim.** Two workers call `claim` concurrently through `asyncio.gather`; exactly one receives the task. The claim is a transaction (`BEGIN IMMEDIATE` in `task_queue.py`), not a broadcast-and-race.

**4. Nested delegation on a single worker.** The holder submits a `fetch_data` child with `parent=<task>`, `defer`s the parent, claims and finishes the child, and the parent becomes claimable again and completes. This is the scenario that would deadlock a naive pool of one.

**5. Crash and restart.** A worker claims with a 30-second lease and never finishes. After the lease expires another worker reclaims the same task, and the dead worker's late `finish` is refused — the lease fences stale completions.

**6. Cache.** A `rag` answer is cached under project, dataset, normalized query, revision and model. It hits, misses on a different revision, and misses after 24 hours. Private results cannot cross an authorization boundary because the actor is part of the key.

**7. Secret redaction.** Credential-shaped payload fields are refused by the task contract itself (`test_a_secret_shaped_payload_is_refused`), before any transport or queue sees them.

**8. Scoped tools.** The analysis worker's DID holds `evidence.query` on `AI26/posts` and gets two of ninety-seven matching records, marked `truncated` and `untrusted_source_material`. A stranger with the same tool object is refused, and both calls are audited by parameter *hash* — the query text never enters the audit trail. The scope is bound when the tools are constructed, so there is no argument through which to widen it.

**9. Human approval gate.** A `maintenance` task is submitted without the approval flag and still lands in `awaiting_approval`: the contract requires the declaration, and the queue holds high-impact skills anyway. A worker's `claim` returns nothing, an agent DID's `approve` is refused by the policy layer (it holds no `task.approve` grant), the task is still `awaiting_approval` afterwards, and only the human's approval makes it claimable. This is the Cooperation Bench negative case (arXiv:2612.15271, preprint): missing human approval leaves the work pending instead of silently proceeding — and "pending" is a state a dashboard can show.

**10. Cancel.** The human withdraws a queued task before any worker sees it: `cancel` moves it to `cancelled` and a worker's `claim` returns nothing. A task held by a live lease is refused — the queue cannot interrupt a worker — and an expired lease is swept first, because a task whose worker died is not running. `cancel` needs the `task.cancel` grant and is idempotent.

**11. Dead-lettered child.** One worker claims a parent, submits a `fetch_data` child, defers the parent, then lets the child's lease expire three times. The child spends its retry budget and becomes a `dead_letter`; the parent becomes claimable again and finishes. Before this, a `dead_letter` (or `cancelled`) child counted as pending forever and silently orphaned its parent — a pool of one has no other worker to notice.

**12. Audit trail.** The event stream for the human's scope shows `queued → claimed → deferred → completed → awaiting_approval → approved → cancelled → dead_letter`. The audit trail is data, so a dashboard can render it without trusting a worker's self-report.

## What is deliberately not claimed

- **Zenoh is not exercised here.** The demo uses `InMemoryTransport`; the Zenoh transport has its own tests (`test_pcm_coordination_zenoh.py`) and is not deployed.
- **No real evidence store is queried.** Step 8 uses a stand-in service returning fixed counts; the tool surface itself is real, the data is synthetic.
- **No model is called.** `ROUTES` maps kinds to tier and model, and the routing contract is tested, but the demo resolves payload references to opaque `ref:` strings. Live model calls belong to the producer integrations.
- **No pipeline client runs live.** The Data-Collection, Data-Analysis and Data-Visualization clients exist (`#104`), but nothing here pretends their endpoints are reachable from this repository.
- **The clock is simulated.** Lease expiry and cache TTL are driven by an injected clock so the run is reproducible; envelope freshness still uses real time.

A demonstration that claims more than it ran is worse than none. These four limits are the reason the issue stays open rather than closing on the strength of this page.

## Reproducing

The demo needs the project's runtime dependencies (`pip install -e .`), because it signs real envelopes with `cryptography` and identifies nodes with `base58`. It writes a throwaway SQLite database in a temporary directory and deletes it on exit; `--workdir` keeps it if you want to inspect the rows.
