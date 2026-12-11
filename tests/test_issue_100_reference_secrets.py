"""#100: a credential inside a *reference* must not reach the durable queue.

`test_issue_100_task_contract.py::test_a_secret_shaped_payload_is_refused` covers the case the docs describe as
"secret redaction": a payload with a field called `token` or `api_key`. That is the easy half.

The hard half is a value that carries a credential while its field is called `payload_ref` or `result_ref`. The
queue stores both strings in the task row and returns them from `status()`, so a `result_ref` of
`s3://AKIA…:secret@bucket/key` turns the scheduler into a credential store. These tests pin the refusal, the
non-disclosure of the matched text, and the fact that ordinary references still work.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from multitude.integrations.hermes.redaction import (  # noqa: E402
    SecretInReference,
    assert_reference_is_safe,
    describe_secret,
)
from multitude.integrations.hermes.task_queue import TaskQueue  # noqa: E402

# --------------------------------------------------------------------------------------------- the detector

@pytest.mark.parametrize("reference,kind", [
    ("s3://AKIAIOSFODNN7EXAMPLE:wJalrXUtnFEMI@bucket/key", "uri-with-userinfo"),
    ("https://analyst:hunter2@example.org/report", "uri-with-userinfo"),
    ("postgresql://user:pw@db.internal:5432/ai26", "uri-with-userinfo"),
    ("s3://bucket/key?X-Amz-Security-Token=abc", None),  # a signed URL without userinfo is not a stored secret
    ("sk-live-abcdefghijklmnopqrstuvwx", "openai-style-key"),
    ("ghp_" + "a" * 30, "github-token"),
    ("xoxb-123456789012-abcdefghij", "slack-token"),
    ("-----BEGIN RSA PRIVATE KEY-----", "private-key-block"),
    ("https://example.org/r?api_key=abcdef1234567890", "credential-in-query"),
])
def test_credential_shapes_are_recognised(reference: str, kind: str | None) -> None:
    found = describe_secret(reference)
    if kind is None:
        assert found == "", f"{reference!r} should not be treated as a stored credential"
    else:
        assert found == kind


@pytest.mark.parametrize("reference", [
    "report:2026-12-11",
    "s3://laclaugpt-backups/sets/20261210T011428Z",
    "pcm/task/entity/1234",
    "https://laclaugpt.site/healthz",
    "results/ai26/20261210T011428Z/manifest.json",
])
def test_ordinary_references_pass(reference: str) -> None:
    assert assert_reference_is_safe(reference, field="result_ref") == reference


def test_the_error_names_the_pattern_and_never_echoes_the_secret() -> None:
    secret = "hunter2"
    with pytest.raises(SecretInReference) as caught:
        assert_reference_is_safe(f"https://analyst:{secret}@example.org/r", field="result_ref")
    message = str(caught.value)
    assert "result_ref" in message and "uri-with-userinfo" in message
    assert secret not in message, "an exception message ends up in a log; it must not carry the credential"


# ------------------------------------------------------------------------------------ the queue boundary

class _Decision:
    value = "allow"


class _Policy:
    """A policy that allows everything: the secret check must not depend on permissions."""

    def authorize(self, actor, action, scope):  # noqa: D401 - test double
        return None

    def decide(self, actor, action, scope):  # noqa: D401 - test double
        return _Decision()


def _queue(tmp_path):
    return TaskQueue(tmp_path / "tasks.db", _Policy())


def test_submit_refuses_a_payload_reference_with_a_credential(tmp_path) -> None:
    queue = _queue(tmp_path)
    with pytest.raises(SecretInReference):
        queue.submit(
            "did:pcm:analyst", project="ai26", dataset="records", kind="lookup",
            payload_ref="https://user:pw@example.org/data", request_key="k1",
        )


def test_finish_refuses_a_result_reference_with_a_credential(tmp_path) -> None:
    queue = _queue(tmp_path)
    task = queue.submit(
        "did:pcm:worker", project="ai26", dataset="records", kind="lookup",
        payload_ref="report:2026-12-11", request_key="k2",
    )
    queue.heartbeat("did:pcm:worker")
    lease = queue.claim("did:pcm:worker", project="ai26", dataset="records", kinds=["lookup"])
    assert lease and lease["id"] == task
    with pytest.raises(SecretInReference):
        queue.finish(
            "did:pcm:worker", task_id=task, lease=lease["lease"],
            result_ref="s3://AKIAIOSFODNN7EXAMPLE:wJalrXUtnFEMI@bucket/key",
        )
    # The refusal happens before the row is written, so the task is still claimable by its holder.
    status = queue.status("did:pcm:worker", task_id=task)
    assert status["state"] == "claimed"


def test_cache_put_refuses_a_result_reference_with_a_credential(tmp_path) -> None:
    queue = _queue(tmp_path)
    with pytest.raises(SecretInReference):
        queue.cache_put(
            "did:pcm:analyst", project="ai26", dataset="records", query="q",
            revision="rev-1", model="gemma4:e4b", result_ref="https://u:p@host/x",
        )


def test_an_ordinary_reference_is_stored_and_returned_unchanged(tmp_path) -> None:
    queue = _queue(tmp_path)
    task = queue.submit(
        "did:pcm:worker", project="ai26", dataset="records", kind="lookup",
        payload_ref="report:2026-12-11", request_key="k3",
    )
    queue.heartbeat("did:pcm:worker")
    lease = queue.claim("did:pcm:worker", project="ai26", dataset="records", kinds=["lookup"])
    state = queue.finish(
        "did:pcm:worker", task_id=task, lease=lease["lease"],
        result_ref="s3://laclaugpt-backups/sets/20261210T011428Z",
    )
    assert state == "completed"
    assert queue.status("did:pcm:worker", task_id=task)["result"] == "s3://laclaugpt-backups/sets/20261210T011428Z"
