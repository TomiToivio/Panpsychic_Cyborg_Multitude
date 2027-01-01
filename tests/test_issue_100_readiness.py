"""Loopback-only Ollama fixture and durable queue regressions."""
import asyncio
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from multitude.integrations.hermes.model_routes import NoModelAvailable
from multitude.integrations.hermes.ollama_readiness import OllamaReadiness
from multitude.integrations.hermes.task_queue import TaskQueue
from multitude.integrations.hermes.task_worker import Skill, work_once
from multitude.integrations.hermes.tasks import MAX_ATTEMPTS
from multitude.pcm.policy import Policy

SCOPE = {"project": "demo", "dataset": "sample"}
LOCAL = "gemma4:e4b"
CLOUD = "gemma4:31b-cloud"


@pytest.fixture
def provider():
    requests = []
    errors = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == "/api/chat"
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body)
            message = {"content": '{"ready":true}'}
            if "tools" in body:
                message = {"tool_calls": [{"function": {"name": "check_ready", "arguments": {}}}]}
            response = {"model": body["model"], "done": True, "message": message}
            response.update(errors.get(body["model"], {}))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(response).encode())

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(.01,))
        thread.start()
        try:
            yield server.server_port, requests, errors
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def queue(tmp_path):
    policy = Policy()
    policy.allow("task.worker", "coordination", authors=("worker",))
    for action in ("submit", "read", "claim", "execute.*"):
        policy.allow("task." + action, "demo/sample", authors=("worker",))
    return TaskQueue(tmp_path / "queue.db", policy)


def test_scoped_preflight_and_fallback(queue, provider):
    port, requests, errors = provider
    grants = frozenset(("demo", "sample", "analysis", model) for model in (LOCAL, CLOUD))
    check = OllamaReadiness(grants, frozenset({"analysis"}), port)
    with pytest.raises(NoModelAvailable):
        check.select("demo", "other", "analysis")
    with pytest.raises(NoModelAvailable):
        check.select("demo", "sample", "rag")
    assert check.select("demo", "sample", "lookup").model == "python"
    assert not requests

    class Client:
        async def call(self, operation, **args):
            return getattr(queue, operation)("worker", **args)

    async def run(task, model):
        assert model == LOCAL
        return "ref:answer"

    task = queue.submit("worker", **SCOPE, kind="analysis", request_key="one",
                        payload_ref="ref:never-send")
    errors[CLOUD] = {"model": "unexpected"}
    errors[LOCAL] = {"message": {"content": '{"ready":true}', "tool_calls": []}}

    def step():
        asyncio.run(work_once(Client(), "demo", "sample", {"analysis": Skill("1", run)},
                              readiness=check))

    with pytest.raises(NoModelAvailable):
        step()
    assert queue.status("worker", task_id=task)["attempts"] == 0
    del errors[LOCAL]
    step()
    status = queue.status("worker", task_id=task)
    assert (status["model"], status["requested_model"]) == (LOCAL, CLOUD)
    assert [r["model"] for r in requests] == [CLOUD, LOCAL, LOCAL] * 2
    assert "never-send" not in json.dumps(requests)


def test_dead_letter_child_unblocks_parent(queue):
    queue.heartbeat("worker")
    args = dict(**SCOPE, kind="lookup", payload_ref="ref:demo")
    parent = queue.submit("worker", **args, request_key="parent")

    def claim():
        return queue.claim("worker", **SCOPE, kinds=["lookup"])

    first = claim()
    child = queue.submit("worker", **args, request_key="child", parent=parent)
    queue.defer("worker", task_id=parent, lease=first["lease"])
    for _ in range(MAX_ATTEMPTS):
        row = claim()
        assert row["id"] == child
        queue.finish("worker", task_id=child, lease=row["lease"], retry=True)
    assert queue.status("worker", task_id=child)["state"] == "dead_letter"
    assert claim()["id"] == parent


def test_unapproved_fallback_never_contacted(provider):
    port, requests, errors = provider
    errors[CLOUD] = {"message": {"content": "not JSON"}}
    check = OllamaReadiness(frozenset({("demo", "sample", "analysis", CLOUD)}), port=port)
    with pytest.raises(NoModelAvailable):
        check.select("demo", "sample", "analysis")
    assert [r["model"] for r in requests] == [CLOUD]


def test_expired_release_cannot_restore_retry_budget(queue):
    queue.clock = lambda: 100
    queue.heartbeat("worker")
    task = queue.submit("worker", **SCOPE, kind="lookup", request_key="one", payload_ref="ref:x")
    row = queue.claim("worker", **SCOPE, kinds=["lookup"], lease_seconds=1)
    queue.clock = lambda: 101
    with pytest.raises(PermissionError):
        queue.release("worker", task_id=task, lease=row["lease"])
    assert queue.status("worker", task_id=task)["attempts"] == 1


def test_readiness_timeout_is_a_deployment_setting(queue):
    """A cold model load can exceed the default 25 s; the probe timeout must be configurable (#100)."""
    import time
    from types import SimpleNamespace

    queue.heartbeat("worker")
    task = queue.submit("worker", **SCOPE, kind="analysis", request_key="one", payload_ref="ref:x")

    class Client:
        async def call(self, operation, **args):
            return getattr(queue, operation)("worker", **args)

    async def run(_task, _model):
        return "ref:answer"

    class SlowThenReady:
        def __init__(self, delay):
            self.delay = delay

        def select(self, _project, _dataset, _kind):
            time.sleep(self.delay)
            return SimpleNamespace(model=LOCAL, requested=LOCAL)

    # Below the probe latency: the task is released, not charged an attempt.
    with pytest.raises(NoModelAvailable):
        asyncio.run(work_once(Client(), "demo", "sample", {"analysis": Skill("1", run)},
                              readiness=SlowThenReady(0.4), readiness_timeout=0.05))
    assert queue.status("worker", task_id=task)["attempts"] == 0

    # Raised for the deployment: the same probe completes.
    asyncio.run(work_once(Client(), "demo", "sample", {"analysis": Skill("1", run)},
                          readiness=SlowThenReady(0.2), readiness_timeout=2.0))
    assert queue.status("worker", task_id=task)["state"] == "completed"


def test_a_non_positive_readiness_timeout_is_refused(queue):
    class Client:
        async def call(self, operation, **args):
            return None

    async def run(_task, _model):
        return None

    with pytest.raises(ValueError, match="readiness timeout"):
        asyncio.run(work_once(Client(), "demo", "sample", {"analysis": Skill("1", run)},
                              readiness=object(), readiness_timeout=0))


def test_reassigned_during_readiness_never_starts_stale_handler(queue):
    from types import SimpleNamespace

    queue.clock = lambda: 100
    queue.policy.allow("task.worker", "coordination", authors=("second",))
    for action in ("claim", "execute.*"):
        queue.policy.allow("task." + action, "demo/sample", authors=("second",))
    task = queue.submit("worker", **SCOPE, kind="analysis", request_key="one", payload_ref="ref:x")
    executed = []

    class Client:
        def __init__(self, actor):
            self.actor = actor

        async def call(self, operation, **args):
            return getattr(queue, operation)(self.actor, **args)

    async def run(row, model):
        executed.append(model)
        return "ref:answer"

    skills = {"analysis": Skill("1", run)}

    class PausedProbe:
        def select(self, *args):
            # Simulate the original process being suspended past the 120 s lease.
            queue.clock = lambda: 221
            assert asyncio.run(work_once(Client("second"), "demo", "sample", skills)) == task
            return SimpleNamespace(model=LOCAL, requested=LOCAL)

    with pytest.raises(PermissionError):
        asyncio.run(work_once(Client("worker"), "demo", "sample", skills,
                              readiness=PausedProbe(), readiness_timeout=38))
    assert executed == [CLOUD]
    assert queue.status("worker", task_id=task)["state"] == "completed"
