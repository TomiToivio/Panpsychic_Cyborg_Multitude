# Hermes in PCM

Hermes is a technological participant in Panpsychic Cyborg Multitude. It is not the Multitude, does not own governance, and does not receive authority merely because it can act autonomously.

Read `AGENTS.md` first.

## Implemented

Hermes currently uses `src/multitude/integrations/hermes/` as a thin adapter over the canonical PCM service and Rhizome state. The adapter can register/load its technological member, inspect permitted state and memory, list goals/proposals, create proposals, and use voting/governance operations only when explicitly permitted. Default permissions allow knowledge-steward work and deny voting, blocking, treasury, membership, governance mutation, and history deletion.

The member profile records six-layer identity information while leaving consciousness status unknown. Runtime permissions are independent of that status.

Hermes uses PCM memory/state through the canonical adapter boundary. Its small private agent-memory helper, where used by `HermesAgent`, is local runtime memory and does not silently become collective Rhizome memory.

Zenoh and Telegram remain transport concerns. Hermes should publish through PCM messaging/envelope/service layers rather than embedding transport credentials or protocols in the Hermes package.

## Configuration and startup

Use `src/multitude/integrations/hermes/config.py` for runtime configuration and construct `MultitudeHermesAdapter` around the target `Rhizome`. `HermesAgent` is optional and may use a configurable LLM client. PCM itself does not require a cloud LLM because Hermes exists.

## Safety defaults

Capability does not imply authority. Missing permission fails closed. Do not add unrestricted shell execution, repository-history mutation, device control, external human impersonation, permission changes, or destructive shared-memory operations to the generic Hermes tool surface.

Agent proposals remain proposals until normal PCM governance accepts them. Agent-authored actions should remain attributable in the event log. Hermes may refuse, contest, suspend, resume, or exit through the canonical participant-rights service calls; these outcomes are normal protocol states, not runtime failures, and must not be bypassed by silent runtime substitution under the same identity.

## Limitations / scaffolded areas

Transport participation depends on the existing PCM transport adapters and their configuration. Hermes does not own a separate Zenoh bus or Telegram bot stack. High-impact development/administrative tools are intentionally absent from the default adapter.

## Unofficial, optional LaclauGPT integration (prototype, not deployed)

PCM is an **unofficial, optional** agent–human coordination and cyborg collective-intelligence extension of
[LaclauGPT](https://github.com/TomiToivio/LaclauGPT). It is not LaclauGPT's official platform, and LaclauGPT
remains independently operable with PCM absent, disabled or removed: no pipeline, method, dataset or paper
depends on it. Affiliation grants no permissions — every request still passes the PCM policy boundary.

The implementation requirements are in [#100](https://github.com/TomiToivio/Panpsychic_Cyborg_Multitude/issues/100):
shared task queue and peer messaging for zero to three online Hermes workers; clients in Data-Collection,
Data-Analysis and Data-Visualization; reusable skills for RAG, daily discourse summaries, digital ethnography,
missing-data requests, maintenance and research; and scoped access to distributed LaclauGPT databases. Use the
cheapest sufficient route (Python, local RAG/Gemma4:e4b, Gemma4:31b-cloud, or Hermes/DeepSeek V4.1 Flash
Cloud). Keep the existing PCM permission boundary and use secure private deployment configuration via
LaclauGPT-Private.

Honest status: the signed task contract, durable queue, atomic claims and leases, presence, scoped tools,
per-task skills, producer clients, read-only caching and a human-approval gate exist as **tested prototypes**
driven over an in-memory transport; live pipeline wiring, database/LlamaIndex adapters and a deployed
multi-node run are **unverified**. Nothing here implies scheduler, deployment or permission changes.
See [docs/PCM_LACLAUGPT_AGENT_PLATFORM.md](docs/PCM_LACLAUGPT_AGENT_PLATFORM.md) for the layer-by-layer state.

For model-backed workers, configure [scoped readiness checks](docs/PCM_LACLAUGPT_AGENT_PLATFORM.md#synthetic-pilot-and-provider-checks) explicitly. The default probe assumes availability for compatibility. Check the original and fallback routes independently. Inspect child status on resume and report missing evidence when a child fails or exhausts retries.

Collaboratively edited by Tomi Toivio (tomi.toivio@helsinki.fi) + LaclauGPT + Language + Internet.

AI (愛) - Don't Collapse The Wave Function!


Speculative PCM theory (panpsychism, consciousness research) is not part of this integration and is never
mixed into LaclauGPT's empirical results.


See [LaclauGPT coordination experiment](docs/LACLAUGPT_COORDINATION.md) for the runnable task-service prototype, security boundaries and remaining integration work. The initial human researcher is Tomi Toivio; future researchers require distinct identities and explicit permissions.
