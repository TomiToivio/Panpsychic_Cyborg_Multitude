# PCM agent rules

AI runtimes are participants in the Multitude, not owners of it.

- Capability does not imply authority. Use the PCM adapter/service boundary and its permission checks for every action.
- Stable identity and actor provenance are required for mutating actions.
- Proposals, observations, decisions, and committed collective state are distinct.
- Do not bypass PCM services with direct memory, governance, transport, or member mutations when an adapter/service operation exists.
- Do not expose secrets, credentials, private operational configuration, or unrestricted internal Python objects.
- Do not introduce unrestricted shell execution as a generic PCM tool.
- Destructive workspace/repository changes, governance changes, external messaging on behalf of humans, device control, and permission changes require explicit authorization.
- Use canonical PCM envelopes/transports for Zenoh and other messaging. Telegram is a transport boundary, not an agent runtime.
- Memory and events must retain actor/runtime provenance. No participant may silently rewrite another participant's authored memory; cross-subject conflicts must remain attributable and recoverable.
- Consciousness claims, self-reports, introspection metrics, IIT Phi, or relational measures never grant runtime authority.
- Preserve local-first and distributed architecture. AI is one optional participant class among humans, devices, services, and other nodes.
- Keep speculative consciousness research clearly separated from implemented operational facts.

Before major architectural changes, read README.md, docs/USER_GUIDE.md, docs/NETWORKING_STACK.md, the relevant `src/multitude/pcm/` modules, `src/multitude/service.py`, and existing integration code/tests.

## LaclauGPT coordination mandate

PCM is the official distributed agent–human coordination and cyborg collective-intelligence framework of LaclauGPT. Follow [#100](https://github.com/TomiToivio/Panpsychic_Cyborg_Multitude/issues/100) for implementation requirements.

Architecture, the task contract and the honest status of every layer — including what is *not* built yet —
are in [`docs/PCM_LACLAUGPT_AGENT_PLATFORM.md`](docs/PCM_LACLAUGPT_AGENT_PLATFORM.md). The contract and signed queue prototype exist, including reusable producer clients and automatic read-only caching. Live pipeline wiring and private deployment remain outstanding. Do not describe the platform as deployed.

- Extend the existing Hermes adapter and canonical PCM messaging/service boundary; do not create an unrelated orchestration stack. Support zero to three online workers, durable task claiming, peer notifications and safe fallback or deferral.
- Accept authorized tasks from Data-Collection, Data-Analysis, Data-Visualization, Tomi and peer agents. Use shared versioned skills and project-scoped tools; preserve provenance and permission boundaries.
- Prefer Python, then simple LlamaIndex/Gemma4:e4b RAG, then Gemma4:31b-cloud, then Hermes with DeepSeek V4.1 Flash Cloud for difficult work and direct Tomi chat. Cache repetitive read-only RAG for at least 24 hours with appropriate invalidation and isolation.
- Public integration code, safe examples and reusable skills belong in PCM. Private deployment configuration belongs in LaclauGPT-Private; inject secrets securely, never commit plaintext credentials or keys. Never publish private research data or operational payloads.
- Keep LaclauGPT empirical methodology separate from speculative PCM theory. Preserve human oversight, least privilege and existing participant rights. Keep implementation simple, readable and explainable; do not present planned functionality as deployed.

- The experimental LaclauGPT deployment admits only Tomi Toivio as human researcher. Future researchers need distinct authenticated identities, private conversation scopes and explicit grants; never hard-code a shared human identity.
