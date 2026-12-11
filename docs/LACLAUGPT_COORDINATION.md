# LaclauGPT coordination experiment (#100)

**Status:** runnable coordination prototype with a scripted end-to-end
demonstration ([COORDINATION_DEMO.md](COORDINATION_DEMO.md)); live database, model
and pipeline integrations are not deployed. Tomi Toivio is the only human researcher in this
experiment. Additional researchers will have their own signed identities and
explicit project/dataset grants. No shared human login.

## Architecture

Reuse the Hermes node identity (did:key), PCM signed envelopes and the existing
Transport interface (Zenoh in deployment, InMemoryTransport for tests).
The TaskServer is the designated claim authority for one private queue database.
Run it on one trusted host with persistent local storage, not a network-shared
SQLite file or multiple competing authorities. Workers and pipeline clients
send signed requests to the authority, and poll its scoped event stream for
task claims and completion. Reachability is not authorization.

No payload text, research data or secrets should travel in the task protocol;
only opaque, non-secret references to separately protected objects. Signed
messages are not encrypted; use an authenticated confidential network and
restrict fabric access before sending real operational metadata. The private
database directory must be owner-only. Back it up consistently.

## Clients and permissions

Use the existing PCM identity bootstrap, start a configured PCM Transport,
construct TaskQueue with a private file and a fail-closed Policy, and register
TaskServer(queue, identity).serve(transport). Clients use
TaskClient(transport, identity, server_did).call(operation, **args).

Explicit DID-based policy grants (never wildcard human identities):
- task.submit: producer or authorized delegating agent on project/dataset
- task.read: authorized status/events/cache reader on project/dataset
- task.worker: configured worker on coordination
- task.claim and task.execute.<kind>: worker on project/dataset
- task.cache: approved cache writer on project/dataset

The initial deployment grants human access only to Tomi's DID. Use separate
private dataset scopes for private conversations; project-wide read grants
are shared access. Store actual DIDs, endpoints and encrypted configuration in
LaclauGPT-Private; inject credentials at runtime. Never commit signing keys.

Submit with project, dataset, kind, payload_ref, request_key and optional
parent/priority. Dashboard uses chat or rag; analysis cron uses daily_summary
or analysis; collection cron uses ethnography or fetch_data. Use stable
request keys for cron retries. Zero workers means pending; authorized local
Python/RAG fallback is a deployment integration, not automatic downgrade.

Workers heartbeat, claim eligible kinds, renew their lease during long jobs,
finish with result_ref or retry=True, and poll events. A running parent may
submit a child with parent=<task id>, then defer itself; it becomes claimable
when children terminate, including failure. Handlers must check child results,
avoid duplicate side effects using task IDs, and finish only with verified
results. Claims fence stale completions, not external side effects.

## Skill and route contract

Task kinds and model defaults live in task_queue.ROUTES. The task_worker
Skill class accepts a versioned handler that resolves an opaque payload via
scoped services and returns an opaque result reference. The same skill
implementation/version must be deployed to every worker. Task-bound skills use
[COORDINATION_SKILLS.md](COORDINATION_SKILLS.md): only declared tools are
callable, and each tool receives exactly the task's project/dataset.

| Kind | Skill contract |
| --- | --- |
| lookup | deterministic Python, return evidence identifiers |
| rag | LlamaIndex graph/vector lookup, cite sources, Gemma4:e4b |
| analysis | evidence-linked analysis, Gemma4:31b-cloud |
| daily_summary | dated discourse report with sources, uncertainty and coverage |
| ethnography / fetch_data | collect authorized public evidence, return ingestion receipt |
| chat / research | synthesize evidence, delegate if missing, distinguish speculation |
| maintenance | inspect and propose; the task is held in `awaiting_approval` until a human approves it |

Complex skills use Hermes and deepseek-v4.1-flash:cloud. Registered handlers
are required; no unrestricted tool access or automatic cloud disclosure.
Cache methods are explicitly scoped by requesting DID, project, dataset,
normalized query, model and data/authorization revision, for 24 hours.
A deployment must update the revision when the index or access changes.

## Local verification

    PYTHONPATH=src pytest -q tests/test_laclaugpt_tasks.py
    python tools/coordination_demo.py

Tests exercise the signed transport, authorization, contention, lease recovery,
single-worker delegation, cache isolation and the human approval gate. The demo
runs those scenarios as
one readable transcript and exits non-zero if any of them stops being true; its
output is recorded in [COORDINATION_DEMO.md](COORDINATION_DEMO.md), which also
states what it does not exercise (Zenoh, live models, pipeline endpoints,
real-time clocks).

Remaining work: private deployment configuration, live database and LlamaIndex
services behind the task-bound tool surface, actual model-backed Hermes skills,
long-running worker lifecycle, encrypted live transport and three-node tests.

## Producer API and worker lifecycle

Import `PipelineClient` from `multitude.integrations.hermes.pipeline_client`
and wrap the signed TaskClient with producer name `visualization`, `analysis`,
`collection` or `human`. These names are convenience validation, not authority.
For example (inside an async function, with a configured signed client):

```python
producer = PipelineClient(client, "analysis")
task_id = await producer.submit(
    project="AI26", dataset="posts", kind="daily_summary",
    payload_ref="ref:daily-input", request_key="summary:2026-12-01",
)
status = await producer.status(task_id)
```

Submission and polling time out independently; retry the same request key after
an uncertain response. For read-only lookup/RAG, provide a normalized query and
an opaque revision covering data/index, permissions, model and skill version.
Only the query hash travels. The authority records a cache hit as a completed
task; otherwise the authorized worker populates the cache on completion.
Results are isolated by requesting DID and project/dataset. Never opt a
side-effecting task into this cache. Rotate the revision on changes; an old
idempotency key is not a new job.

`task_worker.run_worker` loops over explicitly configured scopes, renewing the
worker heartbeat and task lease during async skill execution. A lost lease
cancels the local handler; remote side effects still require idempotency.
Handlers must cooperate with cancellation and must not block the event loop.

The local integration test uses synthetic handlers and separate identities for
each producer, including Tomi, with no production data or cloud model calls.

## Submitting from a pipeline or cron

Install PCM on the producer host. Configure `PCM_NODE_DIR` with that producer's
existing private identity directory, `PCM_TASK_SERVER_DID` with the pinned
coordinator DID, and `PCM_TASK_SERVER_URL` with its base URL on the confidential
mesh. The coordinator must serve TaskServer on the HTTP transport. The contact
listener alone does not register the task service.

For each scheduled reporting period pass the date chosen by the pipeline and
a stable opaque reference to its inputs. A retry for that date returns the
original task ID. The command exits after acknowledgment, even with no workers.

```sh
pcm-task daily --kind daily_summary --day "$report_day" --project AI26 --dataset posts --payload-ref "$summary_ref"
pcm-task daily --kind ethnography --day "$report_day" --project AI26 --dataset posts --payload-ref "$collection_ref"
pcm-task submit --producer visualization --kind rag --project AI26 --dataset posts --payload-ref "$question_ref" --request-key "$request_id"
pcm-task status "$task_id"
```

A direct chat uses the same submit command with `--producer human --kind chat`
and Tomi's own identity. Submit prints a JSON task ID. Status returns the
authorized task state and result reference when available. Run each scheduled
job under its own configured producer identity.
