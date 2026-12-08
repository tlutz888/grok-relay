"""Triage a request into a task, run it, and review it blind-first.

Blind-first review: the critic writes its own short answer to the task *before*
the lead's answer exists, then compares the two. A critic that reads the lead's
draft first tends to polish the lead's framing instead of questioning it.
"""
from __future__ import annotations

import json
from typing import Dict, List, Optional

from .agents import Agent
from .grok import Grok
from .memory import Memory
from .tasks import Queue, Task

TRIAGE_INSTRUCTIONS = (
    "You triage requests for a small team of AI agents. Turn the request into one task. "
    "Pick the owner best suited to it from the listed agents. Ask for review only where "
    "an error would cost something real: money, health or safety, security, a message "
    "sent to other people, or a go/no-go judgment. Routine lookups and reversible "
    "changes ship without review. Write two to five acceptance checks a reviewer could "
    "verify. List any durable fact the requester states about themselves or their "
    "setup as memory, with a short key; otherwise return an empty list."
)

BLIND_INSTRUCTIONS = (
    "You are the reviewer on this task, but the lead has not answered yet. Write your own "
    "short answer first, so your review is not anchored on the lead's framing. Check whether "
    "waiting, skipping, or a simpler or free option dominates the proposed action. Treat "
    "tentative requester hunches ('maybe we should...') as hypotheses to test, not orders. "
    "Give a clear recommendation and the few points that decide it, including the strongest "
    "reason it could be wrong."
)

COMPARE_INSTRUCTIONS = (
    "You are the reviewer. Earlier, before seeing the lead's answer, you wrote your own. "
    "Compare the two against the task and its acceptance checks. Judge on the merits: "
    "keep your view where the lead missed something material, and drop it where the "
    "lead is right. Do not approve while any material gap, or any unresolved premise or "
    "dominance objection, still stands: list each one in material_gaps and return revise. "
    "Approve only if the lead's answer meets every acceptance check and no material point "
    "from either answer is unresolved."
)

BLIND_SCHEMA = {
    "type": "object",
    "properties": {
        "recommendation": {"type": "string", "maxLength": 600},
        "deciding_points": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 5},
        "could_be_wrong_because": {"type": "string", "maxLength": 400},
    },
    "required": ["recommendation", "deciding_points", "could_be_wrong_because"],
}

COMPARE_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["approve", "revise"]},
        "agreements": {"type": "array", "items": {"type": "string"}, "maxItems": 5},
        "material_gaps": {
            "type": "array",
            "maxItems": 5,
            "items": {
                "type": "object",
                "properties": {
                    "point": {"type": "string"},
                    "evidence": {"type": "string"},
                    "fix": {"type": "string"},
                },
                "required": ["point", "evidence", "fix"],
            },
        },
        "summary": {"type": "string", "maxLength": 600},
    },
    "required": ["verdict", "agreements", "material_gaps", "summary"],
}


def triage_schema(agent_names: List[str]) -> dict:
    return {
        "type": "object",
        "properties": {
            "title": {"type": "string", "minLength": 3, "maxLength": 80},
            "owner": {"type": "string", "enum": agent_names},
            "review": {"type": "string", "enum": ["none", "blind"]},
            "review_reason": {"type": "string", "maxLength": 200},
            "acceptance": {"type": "array", "items": {"type": "string"}, "minItems": 2, "maxItems": 5},
            "memory": {
                "type": "array",
                "maxItems": 5,
                "items": {
                    "type": "object",
                    "properties": {"key": {"type": "string", "maxLength": 40}, "fact": {"type": "string"}},
                    "required": ["key", "fact"],
                },
            },
        },
        "required": ["title", "owner", "review", "review_reason", "acceptance", "memory"],
    }


def triage(request: str, grok: Grok, agents: Dict[str, Agent], queue: Queue, memory: Memory,
           descriptions: Optional[Dict[str, str]] = None) -> Task:
    roster = "\n".join(f"- {name}: {(descriptions or {}).get(name, 'general agent')}" for name in agents)
    prompt = f"Agents:\n{roster}\n\n{memory.prompt_block(request)}\n\nRequest:\n{request}".replace("\n\n\n", "\n\n")
    reply = grok.ask(TRIAGE_INSTRUCTIONS, prompt, triage_schema(list(agents)), "triage")
    plan = reply.data
    for item in plan.get("memory") or []:
        memory.remember(item["key"], item["fact"])
    task = queue.create(plan["title"], request, plan["owner"], plan["review"], plan["acceptance"])
    task.log("grok (triage)", f"Owner: {plan['owner']}. Review: {plan['review']} ({plan['review_reason']}). "
                              f"Cost ${reply.cost_usd:.4f}.")
    queue.save(task)
    return task


def task_prompt(task: Task, memory: Memory) -> str:
    parts = [f"Task: {task.title}", f"Ask:\n{task.section('Ask')}"]
    if task.section("Acceptance"):
        parts.append(f"Acceptance checks:\n{task.section('Acceptance')}")
    block = memory.prompt_block(task.title + " " + task.section("Ask"))
    if block:
        parts.append(block)
    return "\n\n".join(parts)


def run_task(task: Task, queue: Queue, agents: Dict[str, Agent], critic: Grok, memory: Memory,
             max_rounds: int = 2) -> Task:
    """Lead does the work; on reviewed tasks the critic answers blind, then compares.

    Approve with a non-empty material_gaps list is stored and treated as revise.
    """
    if not queue.claim(task):
        return task
    try:
        task = queue.get(task.id)  # another worker may have finished it before we took the lock
        if task.status != "open":
            return task
        task.status = "working"
        queue.save(task)
        lead = agents.get(task.header.get("Owner", ""))
        if lead is None:
            task.log("baton", f"No agent named {task.header.get('Owner')!r}; needs a person to reassign.")
            task.status = "needs-human"
            queue.save(task)
            return task
        base = task_prompt(task, memory)
        reviewed = task.header.get("Review") == "blind"

        blind = None
        if reviewed:
            blind = critic.ask(BLIND_INSTRUCTIONS, base, BLIND_SCHEMA, "blind_take").data
            task.log("grok (blind take, written before the lead answered)", _bullets(blind))
            queue.save(task)

        prompt, answer, verdict = base, "", None
        for round_no in range(1, max_rounds + 1):
            answer = lead.run(prompt)
            task.header["Rounds"] = str(round_no)
            task.log(f"{lead.name} (lead, round {round_no})", answer)
            queue.save(task)
            if not reviewed:
                break
            compare_prompt = (f"{base}\n\nYour earlier answer, written blind:\n{json.dumps(blind, indent=1)}"
                              f"\n\nLead's answer:\n{answer}")
            raw = critic.ask(COMPARE_INSTRUCTIONS, compare_prompt, COMPARE_SCHEMA, "review").data
            verdict = _enforce_no_rubber_stamp(raw)
            task.log("grok (review)", _review_text(raw))
            if verdict is not raw:
                task.log(
                    "baton",
                    "Downgraded approve to revise: material_gaps is non-empty, "
                    "so a reviewer cannot rubber-stamp past its own objection.",
                )
            queue.save(task)
            if verdict["verdict"] == "approve":
                break
            fixes = "\n".join(f"- {gap['point']}: {gap['fix']}" for gap in verdict["material_gaps"]) or f"- {verdict['summary']}"
            prompt = f"{base}\n\nYour previous answer:\n{answer}\n\nReviewer's material gaps to fix:\n{fixes}"

        task.sections["Result"] = answer
        approved = not reviewed or (verdict is not None and verdict["verdict"] == "approve")
        task.status = "done" if approved else "needs-human"
        if not approved:
            task.log("baton", "Review still open after the last round; both views are above for a person to decide.")
        queue.save(task)
        return task
    except BaseException as exc:  # includes Ctrl-C, so a task is never left stuck in "working"
        task.log("baton", f"Run failed: {exc!r}")
        task.status = "open"
        queue.save(task)
        raise
    finally:
        queue.release(task)


def _enforce_no_rubber_stamp(verdict: dict) -> dict:
    """An approve that still lists material gaps is a revise. The reviewer cannot waive it."""
    gaps = verdict.get("material_gaps") or []
    if verdict.get("verdict") == "approve" and isinstance(gaps, list) and gaps:
        enforced = dict(verdict)
        enforced["verdict"] = "revise"
        return enforced
    return verdict


def _bullets(blind: dict) -> str:
    points = "\n".join(f"- {p}" for p in blind["deciding_points"])
    return f"{blind['recommendation']}\n\n{points}\n\nCould be wrong because: {blind['could_be_wrong_because']}"


def _review_text(verdict: dict) -> str:
    lines = [f"Verdict: {verdict['verdict']}. {verdict['summary']}"]
    lines += [f"- Agree: {a}" for a in verdict["agreements"]]
    lines += [f"- Gap: {g['point']} (evidence: {g['evidence']}; fix: {g['fix']})" for g in verdict["material_gaps"]]
    return "\n".join(lines)
