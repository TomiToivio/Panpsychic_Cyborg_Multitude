"""#100: versioned skills receive only their task scope and declared tools."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from multitude.integrations.hermes.task_skills import (
    ScopedTool,
    SkillContext,
    SkillError,
    SkillRegistry,
    TaskSkill,
    ToolRegistry,
)


def task(**overrides):
    values = {
        "id": "task-1",
        "kind": "rag",
        "project": "AI26",
        "dataset": "posts",
        "actor": "did:key:requester",
        "payload": "ref:question",
    }
    return values | overrides


def test_a_skill_resolves_only_its_exact_version():
    async def handler(context, tools, model):
        return "ref:answer"

    skills = SkillRegistry([TaskSkill("rag", "1.0", handler)])
    assert skills.resolve("rag", "1.0").version == "1.0"
    with pytest.raises(SkillError, match="known versions"):
        skills.resolve("rag", "2.0")


def test_duplicate_versions_and_unknown_kinds_are_refused():
    async def handler(context, tools, model):
        return None

    registry = SkillRegistry([TaskSkill("rag", "1.0", handler)])
    with pytest.raises(SkillError, match="duplicate skill"):
        registry.register(TaskSkill("rag", "1.0", handler))
    with pytest.raises(SkillError, match="unknown task kind"):
        TaskSkill("shell", "1.0", handler)


def test_a_bound_tool_receives_only_the_task_scope():
    seen = []

    async def lookup(project, dataset, **kwargs):
        seen.append((project, dataset, kwargs))
        return "ref:evidence"

    tools = ToolRegistry([ScopedTool("db.lookup", lookup)])
    context = SkillContext(
        task_id="task-1",
        kind="rag",
        project="AI26",
        dataset="posts",
        requested_by="did:key:requester",
        payload_ref="ref:question",
        version="1.0",
    )
    bound = tools.bind(context, required=("db.lookup",))

    assert asyncio.run(bound.call("db.lookup", query="AI politics")) == "ref:evidence"
    assert seen == [("AI26", "posts", {"query": "AI politics"})]

    with pytest.raises(SkillError, match="not bound"):
        asyncio.run(bound.call("db.public"))


def test_required_tools_must_exist_before_a_task_runs():
    tools = ToolRegistry([])
    context = SkillContext(
        task_id="task-1",
        kind="rag",
        project="AI26",
        dataset="posts",
        requested_by="did:key:requester",
        payload_ref="ref:question",
        version="1.0",
    )
    with pytest.raises(SkillError, match="missing required tools"):
        tools.bind(context, required=("db.lookup",))


def test_execute_validates_version_scope_and_tool_binding():
    calls = []

    async def lookup(project, dataset, **kwargs):
        calls.append((project, dataset, kwargs))
        return "ref:evidence"

    async def handler(context, tools, model):
        calls.append((context.task_id, context.requested_by, model))
        return await tools.call("db.lookup", query="AI politics")

    tools = ToolRegistry([ScopedTool("db.lookup", lookup)])
    skills = SkillRegistry([TaskSkill("rag", "1.0", handler, required_tools=("db.lookup",))])

    result = asyncio.run(skills.execute(task(), version="1.0", tools=tools, model="gemma4:e4b"))

    assert result == "ref:evidence"
    assert calls == [
        ("task-1", "did:key:requester", "gemma4:e4b"),
        ("AI26", "posts", {"query": "AI politics"}),
    ]


def test_a_different_scope_requires_a_different_binding():
    async def lookup(project, dataset, **kwargs):
        return f"{project}/{dataset}"

    tools = ToolRegistry([ScopedTool("db.lookup", lookup)])
    first = SkillContext("task-1", "rag", "AI26", "posts", "did:key:a", "ref:a", "1.0")
    second = SkillContext("task-2", "rag", "FI27", "statements", "did:key:b", "ref:b", "1.0")

    assert asyncio.run(tools.bind(first, required=("db.lookup",)).call("db.lookup")) == "AI26/posts"
    assert asyncio.run(tools.bind(second, required=("db.lookup",)).call("db.lookup")) == "FI27/statements"
