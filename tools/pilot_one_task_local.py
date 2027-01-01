#!/usr/bin/env python3
"""Issue #100 offline pilot reference. The original approval has been consumed.

Runs one synthetic task through the signed queue and one worker step against a local
Ollama model, and verifies that the handler executed by comparing the stored result
reference with the SHA-256 of the model answer. Readiness and routing are checked
separately; a passing probe alone is not evidence.

A new run requires separate operator approval and a shared single-executor claim.
The confirmation flag is an accident guard only. It cannot provide that claim.

The model argument must match the declared route for the `rag` skill (tier 2:
gemma4:e4b); any other value cannot be selected by `work_once` and is rejected here.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
import tempfile
import time
from http.client import HTTPConnection
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from multitude.integrations.hermes.pipeline_client import PipelineClient
from multitude.integrations.hermes.task_protocol import TaskClient, TaskServer
from multitude.integrations.hermes.task_queue import TaskQueue
from multitude.integrations.hermes.task_worker import Skill, work_once
from multitude.integrations.hermes.ollama_readiness import OllamaReadiness
from multitude.integrations.hermes.model_routes import route_for
from multitude.pcm.bootstrap import ensure_node_identity
from multitude.pcm.policy import Policy
from multitude.pcm.transport import InMemoryTransport

MODEL = "gemma4:e4b"  # set by --model
SCOPE = {"project": "demo", "dataset": "public"}
PROMPT = (
    "In one short sentence, state one public-interest question that a citizen "
    "might ask about a municipality deploying an AI system to allocate service "
    "time. Answer only with the question."
)


def ollama_chat(prompt: str, model: str = MODEL) -> str:
    body = json.dumps({
        "model": model,
        "stream": False,
        "options": {"temperature": 0},
        "messages": [{"role": "user", "content": prompt}],
    })
    conn = HTTPConnection("127.0.0.1", 11434, timeout=120)
    try:
        conn.request("POST", "/api/chat", body, {"Content-Type": "application/json"})
        with conn.getresponse() as response:
            if response.status != 200:
                raise RuntimeError(f"ollama HTTP {response.status}")
            data = json.loads(response.read())
    finally:
        conn.close()
    if data.get("error") or data.get("done") is not True or data.get("model") != model:
        raise RuntimeError("incomplete or unexpected local provider reply")
    return data["message"]["content"].strip()


async def main() -> int:
    with tempfile.TemporaryDirectory(prefix="pcm-pilot-") as work:
        transport = InMemoryTransport()
        await transport.start()
        try:
            return await run_task(Path(work), transport)
        finally:
            await transport.stop()


async def run_task(work, transport) -> int:
    ids = {name: ensure_node_identity(str(work / name))
           for name in ("server", "producer", "worker")}

    policy = Policy()
    for action in ("task.submit", "task.read"):
        policy.allow(action, "demo/public", authors=(ids["producer"]["did"],))
    policy.allow("task.worker", "coordination", authors=(ids["worker"]["did"],))
    policy.allow("task.claim", "demo/public", authors=(ids["worker"]["did"],))
    policy.allow("task.execute.rag", "demo/public", authors=(ids["worker"]["did"],))

    queue = TaskQueue(work / "pilot.db", policy)
    await TaskServer(queue, ids["server"]).serve(transport)

    producer_rpc = TaskClient(transport, ids["producer"], ids["server"]["did"])
    worker_rpc = TaskClient(transport, ids["worker"], ids["server"]["did"])
    producer = PipelineClient(producer_rpc, "human")

    started = time.time()
    task_id = await producer.submit(
        **SCOPE, kind="rag", payload_ref="synthetic:citizen-question",
        request_key="pilot-one-task",
    )

    calls = []

    async def handler(task, model):
        answer = await asyncio.to_thread(ollama_chat, PROMPT, model)
        digest = hashlib.sha256(answer.encode()).hexdigest()[:16]
        calls.append({"model": model, "answer": answer, "sha256_16": digest})
        return f"ref:model-answer-{digest}"

    readiness = OllamaReadiness(grants=frozenset({("demo", "public", "rag", MODEL)}))
    claimed = await work_once(worker_rpc, "demo", "public",
                              {"rag": Skill("1", handler)}, readiness=readiness)

    status = await producer_rpc.call("status", task_id=task_id)
    elapsed = round(time.time() - started, 2)
    evidence = {
        "task_id": task_id,
        "claimed": bool(claimed),
        "state": status["state"],
        "recorded_model": status["model"],
        "requested_model": status["requested_model"],
        "result_ref": status["result"],
        "handler_calls": calls,
        "elapsed_s": elapsed,
        "checks": {
            "handler_executed": len(calls) == 1,
            "model_answered": bool(calls and calls[0]["answer"]),
            "completed": status["state"] == "completed",
            "model_recorded": status["model"] == MODEL,
            "result_ref_matches_answer":
                status["result"] == f"ref:model-answer-{calls[0]['sha256_16']}" if calls else False,
        },
    }
    print(json.dumps(evidence, indent=2, ensure_ascii=False))
    return 0 if all(evidence["checks"].values()) else 1


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=MODEL,
                        help="local Ollama model to call; must equal the declared rag route model")
    parser.add_argument("--confirm-new-approval", action="store_true",
                        help="confirm fresh operator approval and exclusive claim")
    args = parser.parse_args(argv)
    route_model = route_for("rag")[1]
    if args.model != route_model:
        parser.error(f"--model {args.model!r} does not match the declared rag route model {route_model!r}; "
                     "work_once selects the route model, so a different grant can never be selected")
    if not args.confirm_new_approval:
        parser.error("requires new operator approval and a shared exclusive claim")
    return args


if __name__ == "__main__":
    MODEL = parse_args().model
    raise SystemExit(asyncio.run(main()))
