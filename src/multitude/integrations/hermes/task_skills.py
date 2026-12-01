"""Versioned, task-bound skills and scoped services (#100).

A worker must not receive a generic database handle or a toolbox it can point
anywhere. A claimed task defines the one project/dataset scope it may touch;
a registered skill version defines which named tools it may use. This module
is the seam between the durable task service and deployment-provided services.

The module deliberately has no database, model or network client. Deployments
register read-only services; tests use synthetic ones.
"""
from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from .task_queue import ROUTES

__all__ = [
    "ScopedTool",
    "ScopedTools",
    "SkillContext",
    "SkillError",
    "SkillRegistry",
    "TaskSkill",
    "ToolRegistry",
]


class SkillError(ValueError):
    """A task, skill version or tool that must not be executed."""


@dataclass(frozen=True)
class SkillContext:
    """The immutable scope of one claimed task."""

    task_id: str
    kind: str
    project: str
    dataset: str
    requested_by: str
    payload_ref: str
    version: str

    def __post_init__(self) -> None:
        for name in ("task_id", "kind", "project", "dataset", "requested_by", "payload_ref", "version"):
            if not str(getattr(self, name)).strip():
                raise SkillError(f"task scope requires {name}")
        if "/" in self.project or "/" in self.dataset:
            raise SkillError("project and dataset must be single path segments")


@dataclass(frozen=True)
class ScopedTool:
    """One named, deployment-provided service operation.

    ``run`` receives only the task's project, dataset and keyword arguments.
    It never receives the task dictionary, a queue handle or credentials.
    """

    name: str
    run: Callable[..., Awaitable[Any]]
    read_only: bool = True

    def __post_init__(self) -> None:
        if not self.name.strip():
            raise SkillError("a scoped tool needs a name")


class ToolRegistry:
    """The closed set of tools a deployment makes available to skills."""

    def __init__(self, tools: Iterable[ScopedTool] = ()) -> None:
        self._tools: dict[str, ScopedTool] = {}
        for tool in tools:
            self.register(tool)

    def register(self, tool: ScopedTool) -> None:
        if tool.name in self._tools:
            raise SkillError(f"duplicate tool {tool.name!r}")
        self._tools[tool.name] = tool

    def __contains__(self, name: str) -> bool:
        return name in self._tools

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._tools))

    def bind(self, context: SkillContext, *, required: Iterable[str] = ()) -> ScopedTools:
        missing = sorted(set(required) - set(self._tools))
        if missing:
            raise SkillError(f"missing required tools for {context.kind}: {missing}")
        return ScopedTools(context, {name: self._tools[name] for name in required})


class ScopedTools:
    """A task-bound view of the tools a skill declared it needs.

    The caller cannot ask for a different project/dataset and cannot reach a
    tool that the skill did not declare. Side-effecting tools remain callable
    only when the registered tool itself is marked non-read-only; deployment
    authorization decides whether that tool exists at all.
    """

    def __init__(self, context: SkillContext, tools: Mapping[str, ScopedTool]) -> None:
        self.context = context
        self._tools = dict(tools)

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._tools))

    async def call(self, name: str, **kwargs: Any) -> Any:
        tool = self._tools.get(name)
        if tool is None:
            raise SkillError(f"tool {name!r} is not bound to this task")
        result = tool.run(self.context.project, self.context.dataset, **kwargs)
        if inspect.isawaitable(result):
            result = await result
        return result


@dataclass(frozen=True)
class TaskSkill:
    """One versioned implementation of a task kind."""

    kind: str
    version: str
    run: Callable[[SkillContext, ScopedTools, str], Awaitable[str | None]]
    required_tools: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.kind not in ROUTES:
            raise SkillError(f"unknown task kind {self.kind!r}")
        if not self.version.strip():
            raise SkillError("a task skill needs a version")
        if not callable(self.run):
            raise SkillError("a task skill needs an async handler")
        if len(set(self.required_tools)) != len(self.required_tools):
            raise SkillError("required_tools contains duplicates")


class SkillRegistry:
    """Version-pinned skills, with no implicit fallback between versions."""

    def __init__(self, skills: Iterable[TaskSkill] = ()) -> None:
        self._skills: dict[tuple[str, str], TaskSkill] = {}
        for skill in skills:
            self.register(skill)

    def register(self, skill: TaskSkill) -> None:
        key = (skill.kind, skill.version)
        if key in self._skills:
            raise SkillError(f"duplicate skill {skill.kind!r} version {skill.version!r}")
        self._skills[key] = skill

    def resolve(self, kind: str, version: str) -> TaskSkill:
        try:
            return self._skills[(kind, version)]
        except KeyError as exc:
            known = [f"{k}:{v}" for k, v in sorted(self._skills) if k == kind]
            raise SkillError(
                f"unknown skill {kind!r} version {version!r}; known versions for this kind: {known or 'none'}"
            ) from exc

    def versions(self, kind: str) -> tuple[str, ...]:
        return tuple(sorted(v for k, v in self._skills if k == kind))

    async def execute(
        self,
        task: Mapping[str, Any],
        *,
        version: str,
        tools: ToolRegistry,
        model: str,
    ) -> str | None:
        """Validate and run one claimed task against a task-bound tool view."""
        context = SkillContext(
            task_id=str(task.get("id") or ""),
            kind=str(task.get("kind") or ""),
            project=str(task.get("project") or ""),
            dataset=str(task.get("dataset") or ""),
            requested_by=str(task.get("actor") or ""),
            payload_ref=str(task.get("payload") or ""),
            version=version,
        )
        skill = self.resolve(context.kind, context.version)
        bound = tools.bind(context, required=skill.required_tools)
        return await skill.run(context, bound, model)
