import asyncio
import json

import pytest

from multitude.integrations.coordination.http_transport import HttpJsonTransport
from multitude.integrations.hermes.task_cli import main
from multitude.integrations.hermes.task_protocol import TaskServer
from multitude.integrations.hermes.task_queue import TaskQueue
from multitude.pcm.bootstrap import ensure_node_identity
from multitude.pcm.policy import Policy


def test_scheduled_submissions_over_http(tmp_path, monkeypatch, capsys):
    authority = ensure_node_identity(str(tmp_path / "authority"))
    node_dir = tmp_path / "producer"
    producer = ensure_node_identity(str(node_dir))
    policy = Policy()
    for action in ("task.submit", "task.read", "task.cancel"):
        policy.allow(action, "AI26/posts", authors=(producer["did"],))
    queue = TaskQueue(tmp_path / "tasks.db", policy)
    transport = HttpJsonTransport(listen_host="127.0.0.1", listen_port=0)
    asyncio.run(transport.start())
    try:
        asyncio.run(TaskServer(queue, authority).serve(transport))
        host, port = transport.bound_address
        monkeypatch.setenv("PCM_TASK_SERVER_URL", f"http://{host}:{port}")
        monkeypatch.setenv("PCM_TASK_SERVER_DID", authority["did"])
        monkeypatch.setenv("PCM_NODE_DIR", str(node_dir))

        def invoke(*args):
            main(args)
            return json.loads(capsys.readouterr().out)

        scope = ["--project", "AI26", "--dataset", "posts", "--payload-ref", "ref:input"]
        ids = set()
        for kind in ("daily_summary", "ethnography"):
            args = ["daily", "--day", "2026-12-01", "--kind", kind, *scope]
            task_id = invoke(*args)["task_id"]
            assert invoke(*args)["task_id"] == task_id
            assert invoke("status", task_id)["state"] == "queued"
            ids.add(task_id)
        assert len(ids) == 2
        cancelled = invoke("cancel", sorted(ids)[0])
        assert cancelled["state"] == "cancelled"
        assert invoke("status", cancelled["task_id"])["state"] == "cancelled"
        assert invoke("cancel", cancelled["task_id"])["state"] == "cancelled"
        for role, kind in (("human", "chat"), ("visualization", "rag")):
            result = invoke("submit", "--producer", role, "--kind", kind,
                            "--request-key", role, *scope)
            assert invoke("status", result["task_id"])["kind"] == kind
        with pytest.raises(RuntimeError, match="HTTP 403"):
            invoke("submit", "--producer", "human", "--kind", "chat",
                   "--request-key", "unknown", *scope, "--project", "EP24")
    finally:
        asyncio.run(transport.stop())
