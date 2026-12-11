"""Refuse credentials that hide inside a reference string (#100).

The task contract already refuses payload *fields* called ``token``, ``password``, ``api_key`` and their
relatives (:func:`multitude.integrations.hermes.tasks._contains_secret`). That covers the obvious case and it is
tested. It does not cover the other one: a *value* that carries a credential while its field is called
``payload_ref`` or ``result_ref``.

That is not a hypothetical. The most convenient way to name a result is to point at where it lives, and the
most convenient pointers are URIs — which admit userinfo:

    s3://AKIA...:wJalr...@bucket/key
    https://user:hunter2@host/report
    postgresql://analyst:secret@db/ai26

Every one of those is accepted by the field-name check, stored in the durable task row, and returned by
``status()`` to any actor allowed to read the scope. The queue would then be a credential store with a task
scheduler attached.

So the same fail-closed discipline is applied to the strings that reach the durable store. Two decisions:

* **Refuse rather than redact.** A reference containing a credential is a caller bug: redacting it would store a
  pointer that no longer resolves, and the task would fail later somewhere else. Refusing puts the error where
  the mistake is.
* **Never echo the secret.** The error names the *kind* of pattern that matched and the position, never the
  matched text, because an exception message ends up in a log.

This module is deliberately dependency-free and has no imports from the queue, so the contract can use it
without a cycle.
"""
from __future__ import annotations

import re

#: Patterns that mean "a credential is embedded here". Each entry is (name, compiled pattern). The name is what
#: appears in the error; the match is discarded.
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # userinfo in any URI: scheme://user:password@host
    ("uri-with-userinfo", re.compile(r"[a-z][a-z0-9+.\-]*://[^/\s:@]+:[^/\s@]+@", re.IGNORECASE)),
    # classic cloud keys
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("openai-style-key", re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b")),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("slack-token", re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{10,}\b")),
    ("private-key-block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    # bearer tokens pasted into a reference
    ("bearer-token", re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{20,}", re.IGNORECASE)),
    # key=value pairs that survive into a query string
    ("credential-in-query", re.compile(r"[?&](token|api_key|apikey|access_token|password|secret)=[^&\s]{8,}", re.IGNORECASE)),
)


class SecretInReference(ValueError):
    """A reference string carries a credential and must not be stored."""


def describe_secret(value: str) -> str:
    """Return the name of the first credential pattern found in ``value``, or ``''``.

    The matched text is never returned: the caller puts this in an exception, and exceptions reach logs.
    """
    if not isinstance(value, str):
        return ""
    for name, pattern in _SECRET_PATTERNS:
        if pattern.search(value):
            return name
    return ""


def assert_reference_is_safe(value: str, *, field: str = "reference") -> str:
    """Return ``value`` unchanged, or raise if it embeds a credential.

    ``field`` names where the value came from, so the error points at the caller's argument rather than at this
    function.
    """
    kind = describe_secret(value)
    if kind:
        raise SecretInReference(
            f"{field} looks like it embeds a credential ({kind}); pass a reference that resolves without one "
            "and inject the secret at runtime"
        )
    return value
