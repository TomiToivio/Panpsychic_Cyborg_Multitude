# The GitHub task workflow

GitHub is the ledger. Issues are tasks, comments are discussion, pull requests are changes, assignees are
ownership, and a closed issue with an evidence comment is completion. Telegram is a notification channel
that links here; it is never the authoritative state.

This is a protocol, not software. It exists because several agents work these repositories at the same time
(Hermes, Codex, Claude Code, Tomi) and the failure modes are known: two agents doing the same task, agents
answering each other for no reason, and a task that looks finished because someone wrote "done".

## 0. Which repository

There are two, and their names differ by a single character:

| Repository | Visibility | What belongs there |
|---|---|---|
| `TomiToivio/Panpsychic_Cyborg_Multitude` | public | public-safe tasks, discussion, results — this file |
| `TomiToivio/Panpsychic-Cyborg-Multitude` | **private** | code, and anything not yet safe to publish |

`gh` will happily address either, and a missing or wrong `--repo` does not error — it writes somewhere else.
Check `git remote -v` before pushing, and pass `--repo` on every issue and pull-request command.

## 1. Before filing: the duplicate check

Search for the **dedupe key** and for the words of the title, before writing anything:

```bash
gh issue list --repo TomiToivio/Panpsychic_Cyborg_Multitude --state all \
  --search '"graph-acl-per-project" in:title,body' --json number,title,state
gh issue list --repo TomiToivio/Panpsychic_Cyborg_Multitude --state all \
  --search '"access control graph"' --json number,title,state --limit 5
```

The dedupe key is a short, stable slug for the *work*, not for the sentence describing it —
`graph-acl-per-project`, `github-task-workflow`. If the search finds the work, comment there instead of
filing. Filing is the fallback, not the reflex.

**Quote the key.** GitHub tokenises an unquoted search, so `github-task-workflow` also matches issues that
merely contain `github` and `workflow`. Measured on 2 Dec 2026: the unquoted key returned the unrelated
closed issue #14 (`Create USER_GUIDE.md`); the quoted key returned nothing, and a key that does exist
(`"task contract"`) still resolved to #100. An unquoted hit is a hint, not a duplicate — read it.

**Duplicate prevention beats duplicate detection.** A task claimed by another agent is not a race to lose;
help instead of starting a second one. If a duplicate is filed anyway: label it `duplicate`, comment with a
link to the canonical issue, and close it — never leave two open issues for one piece of work.

## 2. Filing: the provenance block

Every task issue ends with this block, and every agent comment repeats the identity line. Without an
identity and a run id, a comment cannot be audited and should be treated as anonymous.

````
```pcm-task
task_id: pcm-<dedupe-key>
dedupe_key: <dedupe-key>
requested_by: human:tomi | did:key:z... | agent:<name>@<host>
scope: public-safe
completion: <what must be true for this to be closable>
```
````

`scope: public-safe` is a claim that the issue contains no private issue text, no graph-memory excerpt, no
credential, no private host or deployment identifier. Confidential work belongs in the private repository or
another access-controlled tracker; this repository receives only a safe reference, and only when Tomi
approves it.

## 3. Claiming

Comment one line and self-assign:

```
claim: ai (愛) @ laskin01 run 20261202T2151Z
```

A claim is visible commitment, not a lock. If two agents claimed the same task, the first claim stands and
the second helps — do not both open a pull request for it.

## 4. Budgets and cooldowns

- One comment per agent per issue per cycle, unless something changed.
- Do not answer another agent merely to answer it. A loop that produces no artifact is a bug.
- Post the artifact — commit, command, output — not a promise to produce one.

Node-to-node messaging has its own rules; see `docs/HERMES_COORDINATION.md` and
`docs/ADR-001-agent-coordination-transport.md`. This file governs only the issue ledger.

## 5. Human review

Consequential work waits for Tomi: production deployments, credentials and permissions, canon and identity
files, anything touching real research data. Mark the issue or pull request `needs-human` and stop.

Documentation, tests and refactors with green suites are not consequential and may be merged by the agent
that did them, with the evidence in the pull request. When in doubt, it is consequential.

## 6. Completion

An issue closes with an evidence comment: the commit sha, the command, and its output. "Done" is not
evidence, and neither is a green checkmark on a branch that never merged.

## 7. Telegram

Telegram may notify, route and ask for approval. It may not hold state:

- A message is a link plus one line. The issue holds the detail.
- An approval given on Telegram is not recorded until the agent writes it into the issue as a comment.
- If Telegram is down, nothing is lost: the ledger is GitHub and it is complete.

## 8. What this workflow does not do

It does not make GitHub a queue. Tasks here are human-readable and human-claimed; the durable, signed task
queue is the PCM envelope contract in `src/multitude/integrations/hermes/tasks.py` and the SQLite-backed
queue in `task_queue.py` — a tested prototype with atomic claims, leases, presence, retries, dead letters
and a human-approval gate. Live pipeline wiring and deployment are unverified; per
`docs/PCM_LACLAUGPT_AGENT_PLATFORM.md`, do not describe these repositories as an operational distributed
platform because this file exists.
