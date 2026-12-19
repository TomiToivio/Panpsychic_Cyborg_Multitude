"""Submit signed tasks and read their status over the private HTTP mesh."""
import argparse
import asyncio
import json
import os
from datetime import date

from multitude.integrations.coordination.http_transport import HttpJsonTransport
from multitude.integrations.hermes.pipeline_client import PRODUCER_KINDS, PipelineClient
from multitude.integrations.hermes.task_protocol import TaskClient, selector
from multitude.pcm.identity import load_identity

DAILY_JOBS = {"daily_summary": "analysis", "ethnography": "collection"}


async def request(args):
    identity = load_identity(os.environ["PCM_NODE_DIR"], strict_permissions=True)
    authority = os.environ["PCM_TASK_SERVER_DID"]
    transport = HttpJsonTransport(peer_urls={selector(authority): os.environ["PCM_TASK_SERVER_URL"]})
    rpc = TaskClient(transport, identity, authority)
    await transport.start()
    try:
        if args.command == "status":
            return await rpc.call("status", task_id=args.task_id)
        if args.command == "cancel":
            state = await rpc.call("cancel", task_id=args.task_id)
            return {"task_id": args.task_id, "state": state}
        if args.command == "daily":
            producer = DAILY_JOBS[args.kind]
            key = f"{args.kind}/{args.day.isoformat()}"
        else:
            producer = args.producer
            key = args.request_key
        client = PipelineClient(rpc, producer)
        task_id = await client.submit(project=args.project, dataset=args.dataset,
                                      kind=args.kind, payload_ref=args.payload_ref,
                                      request_key=key)
        return {"task_id": task_id}
    finally:
        await transport.stop()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    submit = commands.add_parser("submit", help="Submit an ad hoc pipeline or human task")
    submit.add_argument("--producer", required=True, choices=sorted(PRODUCER_KINDS))
    submit.add_argument("--kind", required=True)
    submit.add_argument("--request-key", required=True)
    daily = commands.add_parser("daily", help="Submit once per reporting date and scope")
    daily.add_argument("--kind", required=True, choices=sorted(DAILY_JOBS))
    daily.add_argument("--day", type=date.fromisoformat, required=True)
    for command in (submit, daily):
        command.add_argument("--project", required=True)
        command.add_argument("--dataset", required=True)
        command.add_argument("--payload-ref", required=True)
    commands.add_parser("status").add_argument("task_id")
    commands.add_parser(
        "cancel", help="Withdraw a queued or awaiting-approval task"
    ).add_argument("task_id")
    args = parser.parse_args(argv)
    print(json.dumps(asyncio.run(request(args))))
