# PCM as an unofficial collective intelligence extension of LaclauGPT (#100)

Status: **signed coordination prototype; live deployment pending.** This page documents what exists, what the task contract
adds, and what is honestly still missing. It is the inspection half of #100's first acceptance item.

## What exists today

| Layer | Code | State |
|---|---|---|
| Node identity | `src/multitude/pcm/identity.py` — Ed25519 keypair, DID derived from the public key | working |
| Signed envelopes | `src/multitude/pcm/envelope.py` — canonical bytes, content-addressed id, closed type vocabulary, `sign`/`verify` | working |
| Transport seam | `src/multitude/pcm/transport.py` — publish/subscribe/request/queryable interface, in-memory and Zenoh implementations | working |
| Relay and namespace policy | `src/multitude/pcm/policy.py`, `namespace.py` | working |
| Hermes adapter | `src/multitude/integrations/hermes/adapter.py` — thin boundary onto `MultitudeService` | working |
| Hermes tools | `src/multitude/integrations/hermes/tools.py` — narrow read/draft functions | working |
| Permissions | `src/multitude/integrations/hermes/permissions.py` — capability separated from authority | working |
| **Task contract** | `src/multitude/integrations/hermes/tasks.py` | working (tested) |
| Durable queue, claims, leases, presence | `task_queue.py` | prototype (tested); live deployment pending |
| Human approval gate | `task_queue.approve()` + `APPROVAL_REQUIRED_SKILLS` | prototype (tested); deployed approver identity pending |
| Cost-aware routing, 24-hour cache | `task_queue.py` | declared fallbacks, optional scoped Ollama preflight and opt-in read-only cache |
| Scoped database tools and per-task skills | `task_skills.py` / `laclau_tools.py` | **partial**: versioned registry and task-bound tools; live database/LlamaIndex adapters still deployment work |
| Pipeline clients (DV / DA / DC) | `pipeline_client.py` | reusable signed client; live wiring pending |

## The task contract

A task is a signed statement that some producer asks for work, and a result is a signed statement about
what happened. Both travel as canonical PCM envelopes, so the platform inherits identity, signatures and
transports rather than inventing a second messaging system.

### Vocabulary

Six envelope types were added to the closed protocol vocabulary: `task_request`, `task_claim`,
`task_progress`, `task_result`, `task_failure`, `task_cancel`. The queue itself is not part of the protocol.

Six skills define what may be asked for: `graph_retrieval`, `discourse_summary`, `ethnography_collect`,
`fetch_missing_data`, `deep_research`, `maintenance`. The list is closed on purpose — a free-text skill name
would let a caller invent authority at runtime.

### Fields

| Field | On | Rule |
|---|---|---|
| `task_id` | request | content-addressed from skill, project, payload, requester and an optional idempotency key — the same ask twice is one task |
| `skill` | request | must be one of the six |
| `project_id` | request | required; a task without scope would query whatever the worker holds |
| `dataset_id` | request | optional, for studies with several datasets |
| `requested_by` | request | the DID of the human, agent or pipeline that asked |
| `correlation_id`, `parent_task_id` | request | thread a subtask to its parent and its answer to a question |
| `priority` | request | 0–3 |
| `payload` | request | refused if it carries a secret-shaped field (`token`, `password`, `secret`, `api_key`, …) |
| `worker_did`, `attempt`, `claimed_at`, `expires_at` | claim | the lease is the anti-duplication mechanism |
| `state`, `output`, `evidence_ids`, `error` | result | `done` must carry output; `failed` must carry an error |

### States

```
queued ──▶ claimed ──▶ running ──▶ done
   │           │  ▲        │
   │           │  └─ (lease expired)
   │           └──▶ failed ──▶ queued (retry budget left)
   │                   └────▶ dead_letter
   └──▶ cancelled
```

`done`, `cancelled` and `dead_letter` are terminal. Nothing moves backwards, and `assert_transition`
refuses the move rather than leaving an inconsistent row: a result for a task that was never claimed is
evidence of a bug, not a fast path.

## Why the contract is worth building before the queue

Every later piece — claims, retries, dead letters, the cost router, the cache — is a policy *over* these
fields. A queue built on a loose contract only makes wrong work durable: a task without scope would be
retried faithfully against the wrong project, and a payload carrying a credential would be stored durably
and replicated.

The contract also fixes what a "done" means: output plus evidence references. An empty success is exactly
the answer a research pipeline must not accept, because it looks like a finding.

## What LaclauGPT supplies

| Producer | Task types it will submit |
|---|---|
| Data Visualization | dashboard questions, retrieval, requests for further analysis or collection |
| Data Analysis | summaries, discourse reports, scheduled analysis |
| Data Collection | daily digital ethnography, scheduled collection, missing-evidence fetches |
| Tomi | direct chat, deep research, maintenance |

Roles are skills, not dedicated workers: any authorised worker may claim any eligible task.

## Packaging fix made alongside

`pcm/identity.py` imports `cryptography`, but it was never declared in `pyproject.toml`, so a clean install
could not run the protocol tests at all. It is now a dependency (`cryptography>=42`). This surfaced while
running the new contract tests in an isolated `uv` environment — the kind of gap a "tests pass on my
machine" claim hides.

## Approvals: pending is a state, not an answer

`maintenance` is in `APPROVAL_REQUIRED_SKILLS`. A request for it must declare `requires_approval=True`, the
queue stores it as `awaiting_approval`, and `claim` selects only `queued` — so an unapproved task is
invisible to every worker rather than merely discouraged. `approve()` needs the `task.approve` grant in the
local policy, which the deployment gives to human identities; an agent DID attempting it is refused before
the queue body runs, and a task that is not waiting cannot be approved into existence.

The negative case is the point: a system that quietly proceeds when approval is missing cannot be
distinguished from one that had approval. Named from the Cooperation Bench preprint (arXiv:2612.15271,
11 December 2026), exercised in `tests/test_issue_100_approval_gate.py` and demo scenario 9.

## Cancel, and children that end badly

`cancel()` withdraws a task that has not started: `queued` and `awaiting_approval` move to `cancelled`
under the `task.cancel` grant (the deployment gives it to human identities), and the call is idempotent. A
task held by a live lease is refused — the queue cannot interrupt a worker — but an expired lease is swept
first, so a task whose worker died can still be withdrawn. A cancelled task keeps its request key: the
same ask twice is still one task, not a silent re-run. Available as `pcm-task cancel <task_id>`.

A child that ends as `dead_letter` or `cancelled` now settles its parent, as `failed` does. Before, both
counted as "pending" forever: the parent waited on a child that would never run again, and on a pool of one
there was no other worker to notice the deadlock. The parent is claimed again and decides what the child's
ending means for its own answer. Exercised in `tests/test_issue_100_settlement.py` and demo scenarios 10–11.

## What landed, and what is still missing

Landed and tested over the in-memory transport (see `docs/COORDINATION_DEMO.md` for the transcript): the task
contract; the durable queue with atomic claims, leases, recovery and dead letters; presence for 0–3 workers;
the human approval gate; scoped tools; versioned per-task skills; reusable producer clients; and the opt-in
24-hour read-only cache.

Still missing, in dependency order:

1. Live database and LlamaIndex adapters behind `ScopedTools` — deployment-owned, not part of the public repo.
2. Model-backed skill handlers and live verification of each permitted route.
3. Live pipeline submission from Data-Collection, Data-Analysis and Data-Visualization, verified against
   their real endpoints under a separate authorization.
4. A deployed three-node run over the Zenoh transport, with real approver identities.

Nothing in this document implies the system already exists.

## One vocabulary, three readers

The contract is the only place a skill is declared. `SKILL_ROUTES` holds the tier and model per skill;
the queue imports it as `ROUTES`, the pipeline clients import `PRODUCER_SKILLS`, and
`tests/test_issue_100_task_contract.py` fails if either side grows a skill the other does not have.

This mattered in practice: the contract and the queue were written a day apart and used different names
for the same work (`graph_retrieval` versus `rag`, `discourse_summary` versus `daily_summary`). A producer
following the contract would have been rejected by the queue with "known kind … required". The old names
are now aliases that resolve to the operational skill, so nothing written against the first contract
breaks, and nothing new can be added to only one side.

## Failure states that must stay distinct

`failed` means the worker reported a failure and will not retry. `dead_letter` means the retry budget is
spent — either the lease expired three times or the worker asked to retry after the last attempt. They are
different operational facts: the first needs a human to look at the cause, the second needs a human to
decide whether the task should exist at all. `MAX_ATTEMPTS` is one number, used by the queue and exposed
to callers.


LaclauGPT

## Synthetic pilot and provider checks

Run `python -m pytest -q tests/test_issue_100_pilot.py tests/test_issue_100_readiness.py tests/test_issue_100_worker_recovery.py`.
The pilot uses signed in-memory RPCs, temporary identities, a SQLite queue, synthetic evidence and three worker roles.
A dashboard or human question yields twice while the field worker collects evidence and the reader analyzes it.
The test follows the answer back to its source. It also submits the same daily collection and summary keys twice.
It installs no schedule. Roles here make the handoffs observable. Any worker with the required grants and skills can serve them.

For a separately authorized deployment, inject an operator-owned configuration into the worker process.
This example permits one synthetic local route on a trusted Ollama instance.

```python
from multitude.integrations.hermes.ollama_readiness import OllamaReadiness
from multitude.integrations.hermes.task_worker import run_worker

check = OllamaReadiness(
    grants=frozenset({("demo", "public", "rag", "gemma4:e4b")}),
    tool_skills=frozenset({"rag"}),
)
await run_worker(client, [("demo", "public")], skills, readiness=check)
```

For a slow local cold start, configure both timeouts in the worker process. For example, set
`socket_timeout=34` on `OllamaReadiness` and `readiness_timeout=38` on `work_once` or `run_worker`.
Defaults remain 5 seconds per socket operation and 25 seconds for selection across all probes.
Allow time for a second tool check, if required. The selection timeout plus the heartbeat interval
must stay below the 60-second worker TTL. A timed-out selection releases the task without running
the handler. The underlying blocking call may still finish in its thread. Increasing these limits
does not authorise another route or a model warm-up request.

The check sends fixed synthetic prompts to the loopback [Ollama chat API](https://docs.ollama.com/api/chat)
before each model-backed execution. It verifies the returned model name and a JSON readiness flag.
Tool skills also need a valid dummy function request. No returned function runs. These calls cost capacity.
A local daemon can forward requests to a cloud provider. Verify the daemon configuration and data permissions
before granting each exact route, including fallbacks. Keep grants and endpoint settings private.
Only an authenticated operator may configure them. The handler must enforce the same data restrictions
and use the selected route. Queue provenance records the worker's selection, without attesting to provider execution.

Missing grants, incompatible replies and outages leave the task queued if no allowed fallback works.
Check the scoped event log for `released:no_model` and confirm model names and tool support.
Other eligible skills in that scope can still run. A failed or dead-letter child releases the waiting parent
to inspect the failure. Never treat a terminal child state alone as successful collection.


Collaboratively edited by Tomi Toivio (tomi.toivio@helsinki.fi) + LaclauGPT + Language + Internet.

AI (愛) - Don't Collapse The Wave Function!
