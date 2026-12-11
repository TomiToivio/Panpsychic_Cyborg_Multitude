"""Model routing with declared fallbacks, and a refusal to guess (#100).

The task contract maps every skill to one model (`SKILL_ROUTES`), and the worker simply runs it. That is fine
while the model is up. The acceptance list asks for two things it does not yet do:

* **verify model availability** — a route that names a model nobody can reach is a route that fails at the
  worst moment;
* **fallback behaviour** — and when there is no fallback, a task must wait for capacity rather than spend its
  retry budget discovering that the machine is busy.

A model identifier in this table is a *requested default*, not proof of availability — the issue says so, and
the week's experience with the analysis queue (16 cycles parked by a provider outage) is the reason to take it
seriously rather than trust the name.

The fallback order never jumps *up* in cost: a tier-3 task may fall back to the smaller local model, never to
the most expensive one. Escalation is a decision, not a reflex.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from .tasks import SKILL_ROUTES

#: What to try when the declared model is not available, cheapest acceptable first. Deliberately short: every
#: extra entry is a route an operator has to keep honest.
FALLBACKS: dict[str, tuple[str, ...]] = {
    # Tier 2 retrieval: the small local model is already the cheapest adequate route, so there is nothing below
    # it. An empty tuple means "this model or wait".
    "gemma4:e4b": (),
    # Tier 3 analysis: degrade to the small local model rather than fail. Quality drops, and the record will
    # say it did.
    "gemma4:31b-cloud": ("gemma4:e4b",),
    # Tier 4: a long task may complete on the tier-3 model; it must never silently become a tier-2 answer.
    "deepseek-v4.1-flash:cloud": ("gemma4:31b-cloud",),
    # Tier 1 is plain Python and needs no model; it never reaches the probe (see select_model).
    "python": (),
}


class NoModelAvailable(RuntimeError):
    """Every declared route for this skill is unavailable. The task waits; it does not fail."""


@dataclass(frozen=True)
class Selection:
    """Which model will run the task, and what was asked for."""

    model: str
    requested: str
    substituted: bool

    def describe(self) -> str:
        if not self.substituted:
            return self.model
        return f"{self.model} (fallback for {self.requested})"


#: A probe answers "can this model run right now?". Deployment supplies it: for a local Ollama it is a
#: `/api/tags` lookup, for a cloud endpoint a small completion or a provider status call. The default assumes
#: availability so that a worker without a probe behaves exactly as before.
def always_available(_model: str) -> bool:
    return True


def route_for(skill: str) -> tuple[int, str]:
    """The (tier, model) the contract declares for a skill."""
    try:
        return SKILL_ROUTES[skill]
    except KeyError as exc:
        raise ValueError(f"unknown skill {skill!r}") from exc


def select_model(skill: str, probe: Callable[[str], bool] = always_available) -> Selection:
    """Pick the first available model on the skill's declared chain.

    Order is: the declared model, then its fallbacks cheapest first. Nothing is escalated: if a cheaper route
    is unavailable the task waits rather than consuming the expensive one behind the operator's back.
    """
    tier, requested = route_for(skill)
    if tier == 1 or requested == "python":
        # Plain Python is not a model and has no availability: asking a probe about it would be a category
        # error, and refusing a deterministic lookup because a GPU is busy would be worse than useless.
        return Selection(model=requested, requested=requested, substituted=False)
    chain = (requested, *FALLBACKS.get(requested, ()))
    for index, model in enumerate(chain):
        if probe(model):
            return Selection(model=model, requested=requested, substituted=index > 0)
    raise NoModelAvailable(
        f"no available model for {skill!r}; tried {', '.join(chain)} — the task is released back to the queue "
        "rather than retried into the dead-letter list"
    )
