"""The coordination demo must stay runnable, because a demonstration that broke is a claim that lied.

The demo drives the real signed service over the real transport with real identities. This test runs
it in-process and asserts it exits clean: the scenarios are the acceptance evidence for #100, and
they should fail CI the moment the behaviour they describe stops being true.
"""

from __future__ import annotations

import importlib.util
import io
import pathlib
import sys
from contextlib import redirect_stdout

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


def load_demo():
    path = REPO_ROOT / "tools" / "coordination_demo.py"
    spec = importlib.util.spec_from_file_location("coordination_demo", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["coordination_demo"] = module
    spec.loader.exec_module(module)
    return module


def test_the_demo_runs_and_every_scenario_passes():
    demo = load_demo()
    output = io.StringIO()

    with redirect_stdout(output):
        code = demo.main([])

    text = output.getvalue()
    assert code == 0, text
    assert "all scenarios passed" in text
    assert "FAIL" not in text


def test_the_demo_covers_the_scenarios_the_issue_names():
    demo = load_demo()
    output = io.StringIO()

    with redirect_stdout(output):
        demo.main([])

    text = output.getvalue()
    for scenario in (
        "zero workers",
        "unauthorized submit",
        "simultaneous claim",
        "nested delegation",
        "crash and restart",
        "cache",
        "human approval gate",
        "cancel",
        "dead-lettered child",
        "audit trail",
    ):
        assert scenario in text, f"the demo no longer demonstrates {scenario!r}"
