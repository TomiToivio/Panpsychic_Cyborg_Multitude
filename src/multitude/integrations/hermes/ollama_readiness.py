"""Opt-in Ollama preflight for an operator-controlled loopback service."""
from __future__ import annotations

import json
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException

from .model_routes import select_model

_TOOL = {
    "type": "function",
    "function": {
        "name": "check_ready",
        "description": "Report readiness",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
}


@dataclass(frozen=True)
class OllamaReadiness:
    """Exact (project, dataset, skill, model) grants for this worker.

    Always require structured output. For tool skills also require a synthetic
    function request. No returned function is ever executed.
    """

    grants: frozenset[tuple[str, str, str, str]]
    tool_skills: frozenset[str] = frozenset()
    port: int = 11434
    socket_timeout: float = 5

    def __post_init__(self):
        if not 0 < self.socket_timeout < 60:
            raise ValueError("socket timeout must be positive and below worker TTL")

    def select(self, project, dataset, kind):
        def available(model):
            if (project, dataset, kind, model) not in self.grants:
                return False
            try:
                reply = self._chat(model, "Return only the JSON object {\"ready\": true}.",
                                   format={"type": "object", "required": ["ready"],
                                           "properties": {"ready": {"type": "boolean"}}})
                obj = json.loads(reply["content"])
                if not isinstance(obj, dict) or obj.get("ready") is not True:
                    return False
                if kind in self.tool_skills:
                    reply = self._chat(model, "Call check_ready once.", tools=[_TOOL])
                    calls = reply["tool_calls"]
                    if not isinstance(calls, list) or len(calls) != 1:
                        return False
                    call = calls[0]["function"]
                    return call["name"] == "check_ready" and call["arguments"] == {}
                return True
            except (OSError, HTTPException, ValueError, KeyError, TypeError, RecursionError):
                return False

        return select_model(kind, available)

    def _chat(self, model, prompt, **options):
        body = json.dumps({"model": model, "stream": False, **options,
                           "messages": [{"role": "user", "content": prompt}]})
        conn = HTTPConnection("127.0.0.1", self.port, timeout=self.socket_timeout)
        try:
            conn.request("POST", "/api/chat", body, {"Content-Type": "application/json"})
            with conn.getresponse() as response:
                if response.status != 200:
                    raise ValueError("provider unavailable")
                data = response.read(65537)
                if len(data) > 65536:
                    raise ValueError("oversized response")
                reply = json.loads(data)
                if reply["done"] is not True or reply["model"] != model or "error" in reply:
                    raise ValueError("unexpected provider response")
                return reply["message"]
        finally:
            conn.close()
