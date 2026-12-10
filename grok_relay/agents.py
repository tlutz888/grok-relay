"""Agents: Grok through its API, or any command-line agent that reads a prompt on stdin."""
from __future__ import annotations

import subprocess
from typing import Dict, List

from .grok import Grok

LEAD_INSTRUCTIONS = (
    "You are the lead agent on one task from a shared queue. Do the task and return the "
    "finished answer, not a plan to do it: start with the answer itself, with no opening "
    "line about what you will do. Meet every acceptance check, say plainly what you could "
    "not verify, and keep the answer as short as the task allows. Say you checked, read or "
    "confirmed a source only if you opened it during this task, and link it when you do; "
    "otherwise say that a fact which may have changed is from memory."
)


class Agent:
    name = "agent"

    def run(self, prompt: str, instructions: str = LEAD_INSTRUCTIONS) -> str:
        raise NotImplementedError


class GrokAgent(Agent):
    def __init__(self, name: str, grok: Grok):
        self.name = name
        self.grok = grok

    def run(self, prompt: str, instructions: str = LEAD_INSTRUCTIONS) -> str:
        return self.grok.ask(instructions, prompt).text


class CommandAgent(Agent):
    """Wraps a CLI agent such as `claude -p` or `codex exec -`.

    The prompt goes to stdin so it never shows up in the process list.
    """

    def __init__(self, name: str, argv: List[str], timeout: float = 1800):
        if not argv:
            raise ValueError(f"agent {name!r}: argv is empty")
        self.name = name
        self.argv = argv
        self.timeout = timeout

    def run(self, prompt: str, instructions: str = LEAD_INSTRUCTIONS) -> str:
        result = subprocess.run(
            self.argv, input=f"{instructions}\n\n{prompt}", capture_output=True,
            text=True, timeout=self.timeout,
        )
        if result.returncode != 0:
            tail = (result.stderr or result.stdout).strip()[-500:]
            raise RuntimeError(f"agent {self.name!r} exited {result.returncode}: {tail}")
        return result.stdout.strip()


def build_agents(config: dict, grok: Grok) -> Dict[str, Agent]:
    agents: Dict[str, Agent] = {}
    for name, spec in (config.get("agents") or {"grok": {"type": "grok"}}).items():
        kind = spec.get("type", "grok")
        if kind == "grok":
            agents[name] = GrokAgent(name, grok)
        elif kind == "command":
            agents[name] = CommandAgent(name, list(spec.get("argv") or []), float(spec.get("timeout", 1800)))
        else:
            raise ValueError(f"agent {name!r}: unknown type {kind!r}")
    return agents

