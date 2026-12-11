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
| **Task contract** | `src/multitude/integrations/hermes/tasks.py` | **this increment** |
| Durable queue, claims, leases, presence | `task_queue.py` | prototype |
| Cost-aware routing, 24-hour cache | `task_queue.py` | fixed routes and automatic opt-in read-only cache; model fallback pending |
| Scoped database tools and per-task skills | `task_skills.py` | **partial**: versioned registry and task-bound tools; live database/LlamaIndex adapters still deployment work |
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

## Next increments, in dependency order

1. Durable queue with atomic claim, lease expiry and recovery (0–3 workers), backed by the states above.
2. Presence and capability advertisement over the existing transport.
3. Cost-aware routing (deterministic → RAG/cache → analysis → deep research) with the 24-hour cache.
4. Scoped database tools and the per-task skill versions.
5. Pipeline clients and the end-to-end demonstration.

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
