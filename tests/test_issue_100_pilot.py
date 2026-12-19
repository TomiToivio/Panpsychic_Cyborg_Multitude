"""Synthetic signed pilot. All evidence, model handlers and schedules are fixtures."""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from multitude.integrations.hermes.pipeline_client import PipelineClient
from multitude.integrations.hermes.task_protocol import TaskClient, TaskServer
from multitude.integrations.hermes.task_queue import TaskQueue
from multitude.integrations.hermes.task_worker import Skill, work_once
from multitude.pcm.bootstrap import ensure_node_identity
from multitude.pcm.policy import Policy
from multitude.pcm.transport import InMemoryTransport


def test_sourced_answer_and_daily_jobs(tmp_path):
    async def scenario():
        producers = ("visualization", "analysis", "collection", "human")
        roles = {"desk": ("chat",), "field": ("fetch_data", "ethnography"),
                 "reader": ("analysis", "daily_summary")}
        ids = {name: ensure_node_identity(str(tmp_path / name))
               for name in ("server", *producers, *roles)}
        scope = {"project": "demo", "dataset": "public"}
        policy = Policy()
        for action in ("task.submit", "task.read"):
            policy.allow(action, "demo/public", authors=tuple(
                ids[name]["did"] for name in (*producers, "desk")))
        for worker, kinds in roles.items():
            authors = (ids[worker]["did"],)
            policy.allow("task.worker", "coordination", authors=authors)
            policy.allow("task.claim", "demo/public", authors=authors)
            for kind in kinds:
                policy.allow("task.execute." + kind, "demo/public", authors=authors)
        transport = InMemoryTransport()
        await transport.start()
        try:
            queue = TaskQueue(tmp_path / "pilot.db", policy)
            await TaskServer(queue, ids["server"]).serve(transport)
            clients = {name: TaskClient(transport, identity, ids["server"]["did"])
                       for name, identity in ids.items()}
            pipeline = {name: PipelineClient(clients[name], name) for name in producers}
            records = {"ref:question": "Which demand appears in the sample?"}

            async def collect(task, model):
                ref = "ref:sample-" + task["kind"]
                records[ref] = "Residents demand public access."
                return ref

            async def analyze(task, model):
                source = task["payload"]
                assert "public access" in records[source]
                ref = "ref:report-" + task["kind"]
                records[ref] = {"demand": "public access", "source": source,
                                "uncertainty": "one synthetic observation"}
                return ref

            async def chat(task, model):
                payload = task["payload"]
                for kind in ("fetch_data", "analysis"):
                    child = await clients["desk"].call(
                        "submit", **scope, parent=task["id"], kind=kind, payload_ref=payload,
                        request_key=f"{task['id']}-{kind}")
                    status = await clients["desk"].call("status", task_id=child)
                    assert status["state"] not in {"failed", "dead_letter"}
                    if status["state"] != "completed":
                        return None
                    payload = status["result"]
                return payload

            async def step(worker, handler):
                skills = {kind: Skill("1", handler) for kind in roles[worker]}
                assert await work_once(clients[worker], "demo", "public", skills)

            for producer in ("visualization", "human"):
                client = pipeline[producer]
                question = await client.submit(**scope, kind="chat", payload_ref="ref:question",
                                               request_key="question")
                for worker, handler in (("desk", chat), ("field", collect), ("desk", chat),
                                        ("reader", analyze), ("desk", chat)):
                    await step(worker, handler)
                answer = records[(await client.status(question))["result"]]
                assert answer["source"] == "ref:sample-fetch_data"
                assert answer["demand"] in records[answer["source"]]

            payload = "ref:day"
            for producer, kind, worker, handler in (
                ("collection", "ethnography", "field", collect),
                ("analysis", "daily_summary", "reader", analyze),
            ):
                client = pipeline[producer]
                args = {**scope, "kind": kind, "payload_ref": payload,
                        "request_key": kind + "-2030-01-01"}
                job = await client.submit(**args)
                await step(worker, handler)
                assert await client.submit(**args) == job
                payload = (await client.status(job))["result"]
            assert records[payload]["source"] == "ref:sample-ethnography"
        finally:
            await transport.stop()

    asyncio.run(scenario())
