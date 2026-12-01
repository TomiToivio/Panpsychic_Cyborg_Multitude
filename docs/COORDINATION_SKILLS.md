# Task-bound skills and scoped tools (#100)

`task_skills.py` is the seam between a claimed task and deployment-provided
services. It exists because a worker must not receive a generic database
handle, a shell, or a toolbox it can point at another project.

## Shape

```python
from multitude.integrations.hermes.task_skills import (
    ScopedTool, SkillRegistry, TaskSkill, ToolRegistry,
)

async def lookup(project, dataset, *, query):
    # Deployment code: an authorized, read-only query over exactly this scope.
    return "ref:evidence"

async def rag(context, tools, model):
    evidence = await tools.call("db.lookup", query=context.payload_ref)
    return f"ref:answer:{evidence}"

tools = ToolRegistry([ScopedTool("db.lookup", lookup)])
skills = SkillRegistry([
    TaskSkill("rag", "1.0", rag, required_tools=("db.lookup",)),
])
result = await skills.execute(task_row, version="1.0", tools=tools, model="gemma4:e4b")
```

The claimed task row supplies `id`, `kind`, `project`, `dataset`, `actor` and
`payload`; the worker supplies the exact deployed skill version. The registry
refuses an unknown version rather than falling back to another one.

## Boundaries enforced here

- A skill can call only the named tools it declared in `required_tools`.
- A bound tool receives only the task's `project` and `dataset`; it cannot
  receive a different scope, the task dictionary, a queue handle or credentials.
- A skill version is part of the deployment contract; the same version must be
  installed on every worker.
- Side-effecting services remain deployment-owned. Mark a `ScopedTool` as
  non-read-only only when the deployment has attached a narrowly-scoped writer;
  the platform supplies no generic writer.
- No database, model or network client is created by this module. Tests use
  synthetic tools and no production data.

The task queue's durable claim remains the authority. This layer only narrows
what a handler may do after it has won the claim.
