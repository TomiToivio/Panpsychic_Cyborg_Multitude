"""Private, durable task service for one PCM coordination authority.

Remote participants use signed PCM requests, never a shared SQLite file.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from multitude.pcm.policy import Policy

#: The queue does not own the vocabulary (#100): skills, routes and the retry budget come from the
#: contract module, so a task type cannot exist on one side and be unknown on the other.
from .redaction import assert_reference_is_safe
from .tasks import APPROVAL_REQUIRED_SKILLS, MAX_ATTEMPTS
from .tasks import SKILL_ROUTES as ROUTES

#: Terminal child states that settle a parent (#100). A child that ended in one of these will never be
#: claimable again, so a parent waiting on it would wait forever — and on a pool of one there is no other
#: worker around to notice. `dead_letter` and `cancelled` settle the parent just as `failed` does: the parent
#: resumes, sees what happened to the child, and decides.
SETTLED_CHILD_STATES = ("completed", "failed", "dead_letter", "cancelled")


class TaskQueue:
    def __init__(self, path: Path, policy: Policy, *, clock=time.time):
        self.path = path
        self.policy = policy
        self.clock = clock
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
        with self.transaction() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY, actor TEXT NOT NULL, project TEXT NOT NULL,
                dataset TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL,
                request_key TEXT NOT NULL, parent TEXT, depth INTEGER NOT NULL,
                priority INTEGER NOT NULL, created REAL NOT NULL,
                state TEXT NOT NULL DEFAULT 'queued', worker TEXT, lease TEXT,
                expiry REAL, attempts INTEGER NOT NULL DEFAULT 0,
                result TEXT, model TEXT, requested_model TEXT,
                UNIQUE(actor, project, dataset, request_key)
            );
            CREATE TABLE IF NOT EXISTS workers (
                actor TEXT PRIMARY KEY, expiry REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY, task TEXT NOT NULL, actor TEXT NOT NULL,
                state TEXT NOT NULL, ts REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS task_cache (
                task TEXT PRIMARY KEY, key TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS cache (
                key TEXT PRIMARY KEY, result TEXT NOT NULL, expiry REAL NOT NULL
            );
            """)
            # Schematic migration for databases created before the provenance columns (#100):
            # the recorded model says what ran, the requested model says what was asked for.
            columns = {row[1] for row in db.execute("PRAGMA table_info(tasks)")}
            if "model" not in columns:
                db.execute("ALTER TABLE tasks ADD COLUMN model TEXT")
            if "requested_model" not in columns:
                db.execute("ALTER TABLE tasks ADD COLUMN requested_model TEXT")

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def authorize(self, actor, action, project, dataset):
        if not project or not dataset or "/" in project or "/" in dataset:
            raise ValueError("project and dataset must be nonempty individual segments")
        self.policy.authorize(actor, "task." + action, f"{project}/{dataset}")

    def event(self, db, task, actor, state):
        db.execute("INSERT INTO events(task,actor,state,ts) VALUES(?,?,?,?)",
                   (task, actor, state, self.clock()))

    def _recover_expired(self, db, project, dataset):
        """Return this scope's expired leases to the queue, or dead-letter them when the budget is spent."""
        now = self.clock()
        expired = db.execute("""SELECT id,worker,attempts FROM tasks
            WHERE project=? AND dataset=? AND state='claimed' AND expiry<=?""",
            (project, dataset, now)).fetchall()
        for row in expired:
            state = "dead_letter" if row["attempts"] >= MAX_ATTEMPTS else "queued"
            db.execute("UPDATE tasks SET state=?,worker=NULL,lease=NULL,expiry=NULL WHERE id=?",
                       (state, row["id"]))
            self.event(db, row["id"], row["worker"], state)

    def submit(self, actor, *, project, dataset, kind, payload_ref, request_key,
               parent=None, priority=0, cache_revision=None, query_fingerprint=None,
               requires_approval=False):
        self.authorize(actor, "submit", project, dataset)
        if kind not in ROUTES or not payload_ref or not request_key:
            raise ValueError("known kind, payload reference and request key required")
        # The payload *fields* are checked by the task contract; the *reference* is checked here, because a URI
        # with userinfo would otherwise be stored verbatim and handed back by status() (#100).
        assert_reference_is_safe(payload_ref, field="payload_ref")
        # Fail closed on high-impact skills: a maintenance task waits for a human even if the caller
        # forgot the flag, and an approval state is never claimable (unlike 'queued').
        state = "awaiting_approval" if requires_approval or kind in APPROVAL_REQUIRED_SKILLS else "queued"
        cache_key = None
        if cache_revision is not None or query_fingerprint is not None:
            if kind not in {"lookup", "rag"} or not cache_revision or not query_fingerprint:
                raise ValueError("cache requires a read-only task, fingerprint and revision")
            if len(query_fingerprint) != 64 or any(c not in "0123456789abcdef" for c in query_fingerprint):
                raise ValueError("expected SHA-256 query fingerprint")
            cache_key = self.cache_key(actor, project, dataset, query_fingerprint,
                                       cache_revision, ROUTES[kind][1])
        with self.transaction() as db:
            prior = db.execute(
                "SELECT * FROM tasks WHERE actor=? AND project=? AND dataset=? AND request_key=?",
                (actor, project, dataset, request_key)).fetchone()
            if prior:
                if (prior["kind"], prior["payload"], prior["parent"]) != (kind, payload_ref, parent):
                    raise ValueError("idempotency key reused for different task")
                previous = db.execute("SELECT key FROM task_cache WHERE task=?", (prior["id"],)).fetchone()
                if (previous[0] if previous else None) != cache_key:
                    raise ValueError("idempotency key reused with different cache context")
                return prior["id"]
            depth = 0
            if parent:
                p = db.execute("SELECT * FROM tasks WHERE id=?", (parent,)).fetchone()
                if not p or (p["project"], p["dataset"]) != (project, dataset):
                    raise PermissionError("invalid parent scope")
                if p["worker"] != actor or p["state"] != "claimed" or p["expiry"] <= self.clock():
                    raise PermissionError("parent must be currently claimed by submitter")
                depth = p["depth"] + 1
                if depth > 3:
                    raise ValueError("delegation depth exceeded")
            task = uuid.uuid4().hex
            db.execute("""INSERT INTO tasks
                (id,actor,project,dataset,kind,payload,request_key,parent,depth,priority,created,state)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (task, actor, project, dataset, kind, payload_ref, request_key,
                 parent, depth, priority, self.clock(), state))
            self.event(db, task, actor, state)
            if cache_key:
                db.execute("INSERT INTO task_cache VALUES(?,?)", (task, cache_key))
                cached = db.execute("SELECT result FROM cache WHERE key=? AND expiry>?",
                                    (cache_key, self.clock())).fetchone()
                if cached and state == "queued":
                    # Even a valid cache hit cannot replace an explicit human decision.
                    # An awaiting_approval task must remain unclaimable until approved.
                    db.execute("UPDATE tasks SET state='completed',result=? WHERE id=?",
                               (cached[0], task))
                    self.event(db, task, actor, "cache_hit")
            return task

    def heartbeat(self, actor, *, ttl=60):
        self.policy.authorize(actor, "task.worker", "coordination")
        if not 0 < ttl <= 300:
            raise ValueError("invalid heartbeat TTL")
        with self.transaction() as db:
            now = self.clock()
            db.execute("DELETE FROM workers WHERE expiry<=?", (now,))
            known = db.execute("SELECT 1 FROM workers WHERE actor=?", (actor,)).fetchone()
            if not known and db.execute("SELECT count(*) FROM workers").fetchone()[0] >= 3:
                raise PermissionError("three Hermes workers already online")
            db.execute("INSERT OR REPLACE INTO workers VALUES(?,?)", (actor, now + ttl))

    def claim(self, actor, *, project, dataset, kinds, lease_seconds=120):
        self.authorize(actor, "claim", project, dataset)
        if not 0 < lease_seconds <= 3600 or not kinds or not set(kinds) <= ROUTES.keys():
            raise ValueError("invalid lease or skills")
        with self.transaction() as db:
            now = self.clock()
            if not db.execute("SELECT 1 FROM workers WHERE actor=? AND expiry>?",
                              (actor, now)).fetchone():
                raise PermissionError("worker heartbeat required")
            self._recover_expired(db, project, dataset)
            # One task per worker; workers yield by completing a step before claiming a subtask.
            if db.execute("SELECT 1 FROM tasks WHERE worker=? AND state='claimed' AND expiry>?",
                          (actor, now)).fetchone():
                return None
            kinds = [kind for kind in kinds if
                     self.policy.decide(actor, "task.execute." + kind, f"{project}/{dataset}").value == "allow"]
            if not kinds:
                return None
            placeholders = ",".join("?" for _ in kinds)
            settled = ",".join("?" for _ in SETTLED_CHILD_STATES)
            row = db.execute(f"""SELECT * FROM tasks WHERE state='queued' AND project=?
                AND dataset=? AND kind IN ({placeholders})
                AND NOT EXISTS (SELECT 1 FROM tasks AS child WHERE child.parent=tasks.id
                    AND child.state NOT IN ({settled}))
                ORDER BY priority DESC,created,id LIMIT 1""",
                (project, dataset, *kinds, *SETTLED_CHILD_STATES)).fetchone()
            if not row:
                return None
            token = uuid.uuid4().hex
            db.execute("""UPDATE tasks SET state='claimed',worker=?,lease=?,expiry=?,
                attempts=attempts+1 WHERE id=?""", (actor, token, now + lease_seconds, row["id"]))
            self.event(db, row["id"], actor, "claimed")
            return dict(db.execute("SELECT * FROM tasks WHERE id=?", (row["id"],)).fetchone())

    def approve(self, actor, *, task_id):
        """Release one task that is waiting for a human decision.

        The grant is the whole gate: `task.approve` in the local policy, held by human identities only.
        An agent DID is refused by the policy layer before this body runs, and a task that is not waiting
        for approval cannot be "approved" into existence.
        """
        with self.transaction() as db:
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                raise PermissionError("unknown task")
            self.authorize(actor, "approve", row["project"], row["dataset"])
            if row["state"] != "awaiting_approval":
                raise ValueError(f"task is not awaiting approval: {row['state']}")
            db.execute("UPDATE tasks SET state='queued' WHERE id=?", (task_id,))
            self.event(db, task_id, actor, "approved")

    def cancel(self, actor, *, task_id):
        """Withdraw a task that has not started running (#100).

        `queued` and `awaiting_approval` may be cancelled. A claimed task is held by a live lease and the queue
        cannot interrupt the worker, so it is refused rather than silently orphaned; an expired lease is swept
        first (the same recovery `claim` runs), because a task whose worker died is not running. Cancelling an
        already cancelled task is a no-op, so the call is safe to repeat.
        """
        with self.transaction() as db:
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                raise PermissionError("unknown task")
            self.authorize(actor, "cancel", row["project"], row["dataset"])
            self._recover_expired(db, row["project"], row["dataset"])
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if row["state"] == "cancelled":
                return "cancelled"
            if row["state"] == "claimed":
                raise ValueError("task is running under a lease and cannot be cancelled")
            if row["state"] not in ("queued", "awaiting_approval"):
                raise ValueError(f"task cannot be cancelled: {row['state']}")
            db.execute("UPDATE tasks SET state='cancelled' WHERE id=?", (task_id,))
            self.event(db, task_id, actor, "cancelled")
            return "cancelled"

    def release(self, actor, *, task_id, lease, reason=""):
        """Give a claimed task back without spending an attempt (#100).

        A worker that cannot run a task because the model is unavailable has not failed the task, and charging
        it an attempt would let a provider outage walk a task into the dead-letter list. This is the difference
        between "no capacity" and "this job is bad"; the queue must be able to tell them apart.
        """
        with self.transaction() as db:
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                raise PermissionError("unknown task")
            self.authorize(actor, "claim", row["project"], row["dataset"])
            if (row["state"], row["worker"], row["lease"]) != ("claimed", actor, lease) or row["expiry"] <= self.clock():
                raise PermissionError("stale or foreign lease")
            db.execute(
                "UPDATE tasks SET state='queued',worker=NULL,lease=NULL,expiry=NULL,"
                "attempts=max(attempts-1,0) WHERE id=?", (task_id,))
            self.event(db, task_id, actor, "released" + (":" + reason if reason else ""))

    def defer(self, actor, *, task_id, lease):
        """Yield a parent so even a single worker can run its children."""
        with self.transaction() as db:
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                raise PermissionError("unknown task")
            self.authorize(actor, "claim", row["project"], row["dataset"])
            self.authorize(actor, "execute." + row["kind"], row["project"], row["dataset"])
            if (row["state"], row["worker"], row["lease"]) != ("claimed", actor, lease) or row["expiry"] <= self.clock():
                raise PermissionError("stale or foreign lease")
            settled = ",".join("?" for _ in SETTLED_CHILD_STATES)
            if not db.execute(f"SELECT 1 FROM tasks WHERE parent=? AND state NOT IN ({settled})",
                              (task_id, *SETTLED_CHILD_STATES)).fetchone():
                raise ValueError("no pending child")
            db.execute("UPDATE tasks SET state='queued',worker=NULL,lease=NULL,expiry=NULL,attempts=attempts-1 WHERE id=?", (task_id,))
            self.event(db, task_id, actor, "deferred")

    def renew(self, actor, *, task_id, lease, lease_seconds=120):
        if not 0 < lease_seconds <= 3600:
            raise ValueError("invalid lease")
        with self.transaction() as db:
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                raise PermissionError("unknown task")
            self.authorize(actor, "claim", row["project"], row["dataset"])
            self.authorize(actor, "execute." + row["kind"], row["project"], row["dataset"])
            if (row["state"], row["worker"], row["lease"]) != ("claimed", actor, lease) or row["expiry"] <= self.clock():
                raise PermissionError("stale or foreign lease")
            db.execute("UPDATE tasks SET expiry=? WHERE id=?", (self.clock() + lease_seconds, task_id))

    def finish(self, actor, *, task_id, lease, result_ref=None, retry=False,
               model=None, requested=None):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                raise PermissionError("unknown task")
            self.authorize(actor, "claim", row["project"], row["dataset"])
            self.authorize(actor, "execute." + row["kind"], row["project"], row["dataset"])
            if (row["state"], row["worker"], row["lease"]) != ("claimed", actor, lease) or row["expiry"] <= self.clock():
                raise PermissionError("stale or foreign lease")
            if result_ref:
                # A result reference is the most likely place for a credential to travel: it usually *is* a URI.
                assert_reference_is_safe(result_ref, field="result_ref")
                state = "completed"
            elif retry and row["attempts"] < MAX_ATTEMPTS:
                state = "queued"
            elif retry:
                # The worker asked to retry, but the budget is spent: this is a dead letter, not a
                # transient failure, and an operator must be able to tell the two apart.
                state = "dead_letter"
            else:
                state = "failed"
            db.execute("UPDATE tasks SET state=?,result=?,model=?,requested_model=?,lease=NULL,expiry=NULL WHERE id=?",
                       (state, result_ref, model, requested, task_id))
            self.event(db, task_id, actor, state)
            if state == "completed":
                cached = db.execute("SELECT key FROM task_cache WHERE task=?", (task_id,)).fetchone()
                if cached:
                    db.execute("INSERT OR REPLACE INTO cache VALUES(?,?,?)",
                               (cached[0], result_ref, self.clock() + 86400))
            return state

    def status(self, actor, *, task_id):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                raise PermissionError("unknown task")
            self.authorize(actor, "read", row["project"], row["dataset"])
            return {k: row[k] for k in ("id", "state", "kind", "worker", "result",
                                        "attempts", "parent", "model", "requested_model")}

    def events(self, actor, *, project, dataset, after=0):
        self.authorize(actor, "read", project, dataset)
        with self.transaction() as db:
            return [dict(row) for row in db.execute("""SELECT e.* FROM events e JOIN tasks t
                ON e.task=t.id WHERE t.project=? AND t.dataset=? AND e.seq>? ORDER BY e.seq""",
                (project, dataset, after))]

    def cache_key(self, actor, project, dataset, query, revision, model):
        self.authorize(actor, "read", project, dataset)
        if not revision:
            raise ValueError("data and authorization revision required")
        return hashlib.sha256(json.dumps([actor, project, dataset, " ".join(query.split()),
                                          revision, model]).encode()).hexdigest()

    def cache_get(self, actor, *, project, dataset, query, revision, model):
        key = self.cache_key(actor, project, dataset, query, revision, model)
        with self.transaction() as db:
            row = db.execute("SELECT result FROM cache WHERE key=? AND expiry>?",
                             (key, self.clock())).fetchone()
            return row[0] if row else None

    def cache_put(self, actor, *, project, dataset, query, revision, model, result_ref):
        self.authorize(actor, "cache", project, dataset)
        assert_reference_is_safe(result_ref, field="result_ref")
        key = self.cache_key(actor, project, dataset, query, revision, model)
        with self.transaction() as db:
            db.execute("INSERT OR REPLACE INTO cache VALUES(?,?,?)",
                       (key, result_ref, self.clock() + 86400))
