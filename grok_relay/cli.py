"""grok-relay: a small file-based hand-off queue with Grok as dispatcher and reviewer."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path
from typing import List

from .agents import build_agents
from .flow import run_task, triage
from .grok import DEFAULT_MODEL, Grok, GrokError, Ledger, amount, read_ledger
from .memory import Memory
from .tasks import STATUSES, Queue, lock_held, parse

DEFAULT_CONFIG = {
    "model": DEFAULT_MODEL,
    "critic_model": DEFAULT_MODEL,
    "max_usd": 1.00,
    "max_rounds": 2,
    "agents": {"grok": {"type": "grok", "about": "Grok via the API: research, writing, analysis"}},
}


class ConfigError(ValueError):
    pass


def read_config(root: Path) -> dict:
    """grok-relay.json laid over the defaults. load() and doctor() check the same merged config."""
    config = dict(DEFAULT_CONFIG)
    path = root / "grok-relay.json"
    if path.exists():
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            raise ConfigError(f"grok-relay.json is unreadable: {exc}") from None
        if not isinstance(data, dict):
            raise ConfigError("grok-relay.json must be a JSON object")
        config.update(data)
    return config


def config_issues(config: dict, check_programs: bool = False) -> List[str]:
    issues = []
    if _positive(config.get("max_usd")) is None:
        issues.append(f"grok-relay.json: max_usd must be a finite number above 0 (got {config.get('max_usd')!r})")
    if _rounds(config.get("max_rounds")) is None:
        issues.append(f"grok-relay.json: max_rounds must be a whole number >= 1 (got {config.get('max_rounds')!r})")
    for key in ("model", "critic_model"):
        if not isinstance(config.get(key), str) or not config[key].strip():
            issues.append(f"grok-relay.json: {key} must be a model name (got {config.get(key)!r})")
    agents = config.get("agents")
    if not isinstance(agents, dict) or not agents:
        return issues + ["grok-relay.json: agents must be a non-empty object of agent specs"]
    for name, spec in agents.items():
        where = f"agent {name!r}"
        if not isinstance(spec, dict):
            issues.append(f"{where}: spec must be an object")
            continue
        kind = spec.get("type", "grok")
        if kind == "grok":
            continue
        if kind != "command":
            issues.append(f"{where}: unknown type {kind!r}")
            continue
        argv = spec.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv) \
                or not argv[0].strip():
            issues.append(f"{where}: argv must be a list of strings that starts with the program")
            continue
        if "timeout" in spec and _positive(spec["timeout"]) is None:
            issues.append(f"{where}: timeout must be seconds above 0 (got {spec['timeout']!r})")
        if check_programs and shutil.which(argv[0]) is None:
            issues.append(f"{where}: program {argv[0]!r} not found on PATH")
    return issues


def load(root: Path):
    config = read_config(root)
    issues = config_issues(config)
    if issues:
        raise ConfigError("; ".join(issues))
    state = root / ".grok-relay"
    ledger = Ledger(state / "spend.json", float(config["max_usd"]))
    grok = Grok(config["model"], ledger)
    critic = grok if config["critic_model"] == config["model"] else Grok(config["critic_model"], ledger)
    agents = build_agents(config, grok)
    about = {name: spec.get("about", "general agent") for name, spec in config["agents"].items()}
    return config, Queue(state / "tasks"), Memory(state / "memory.md"), grok, critic, agents, about, ledger


def _positive(value):
    """A finite number above 0, or None."""
    number = amount(value)
    return number if number is not None and number > 0 else None


def _rounds(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 1:
        return value
    if isinstance(value, float) and value.is_integer() and value >= 1:
        return int(value)
    return None


def doctor(root: Path) -> int:
    """Preflight with no API calls. Prints spend, and returns 1 when a check fails."""
    issues: List[str] = []
    limit = None
    if not (root / "grok-relay.json").exists():
        print(f"grok-relay doctor: no grok-relay.json in {root}; using the defaults")
    try:
        config = read_config(root)
    except ConfigError as exc:
        issues.append(str(exc))
    else:
        issues += config_issues(config, check_programs=True)
        limit = _positive(config.get("max_usd"))
    if not os.environ.get("XAI_API_KEY", "").strip():
        issues.append("XAI_API_KEY is not set; add and run need it")
    issues += _task_issues(root / ".grok-relay" / "tasks")
    issues += _spend_issues(root / ".grok-relay" / "spend.json", limit)
    if issues:
        for item in issues:
            print(f"grok-relay doctor: {item}", file=sys.stderr)
        return 1
    print("grok-relay doctor: ok")
    return 0


def _task_issues(folder: Path) -> List[str]:
    if not folder.is_dir():
        return []
    issues = []
    for path in sorted(folder.glob("*.md")):
        if not path.name.startswith("t-"):
            print(f"grok-relay doctor: ignoring {path.name}; task files are named t-*.md")
            continue
        try:
            task = parse(path.read_text(), path)
        except (OSError, ValueError) as exc:  # UnicodeDecodeError is a ValueError
            issues.append(f"{path.name}: {str(exc).replace(f'{path}: ', '', 1)}")
            continue
        if task.id != path.stem:
            issues.append(f"{path.name}: Id is {task.id!r}; it must match the file name")
        elif task.status not in STATUSES:
            issues.append(f"{path.name}: unknown Status {task.status!r}")
        elif task.status == "working" and not lock_held(folder / f"{task.id}.lock"):
            issues.append(f"{path.name}: Status is working but no run holds it; set Status: open to retry")
    return issues


def _spend_issues(path: Path, limit) -> List[str]:
    spent = 0.0
    if path.exists():
        try:
            spent, _ = read_ledger(path)
        except GrokError as exc:
            return [str(exc)]
    if limit is None:
        return []
    if spent >= limit:
        print(f"spend: ${spent:.4f} of ${limit:.2f} (cap reached)")
        return ["spend cap reached; raise max_usd in grok-relay.json to make more calls"]
    print(f"spend: ${spent:.4f} of ${limit:.2f} (${limit - spent:.4f} remaining)")
    return []


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="grok-relay", description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="project folder (default: current)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="write a starter grok-relay.json")
    add = sub.add_parser("add", help="triage a request into a task (one Grok call)")
    add.add_argument("request")
    run = sub.add_parser("run", help="run open tasks")
    run.add_argument("--id", help="run only this task")
    sub.add_parser("list", help="list tasks")
    show = sub.add_parser("show", help="print a task file")
    show.add_argument("id")
    remember = sub.add_parser("remember", help="store a shared fact (newest wins)")
    remember.add_argument("key")
    remember.add_argument("fact")
    sub.add_parser("spend", help="show spend against the cap")
    sub.add_parser("doctor", help="check config, binaries, task files, and spend (no API calls)")
    args = parser.parse_args(argv)
    root = args.root.resolve()

    if args.command == "doctor":
        return doctor(root)

    if args.command == "init":
        path = root / "grok-relay.json"
        if path.exists():
            print(f"{path} already exists", file=sys.stderr)
            return 1
        root.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(DEFAULT_CONFIG, indent=2) + "\n")
        print(f"wrote {path}")
        return 0

    try:
        config, queue, memory, grok, critic, agents, about, ledger = load(root)
    except (ConfigError, GrokError) as exc:
        print(f"grok-relay: {exc}", file=sys.stderr)
        return 2
    try:
        if args.command == "add":
            task = triage(args.request, grok, agents, queue, memory, about)
            print(f"{task.id}  {task.header['Owner']:<8} review={task.header['Review']:<5} {task.title}")
        elif args.command == "run":
            tasks = [queue.get(args.id)] if args.id else [t for t in queue.all() if t.status == "open"]
            if not tasks:
                print("no open tasks")
            for task in tasks:
                done = run_task(task, queue, agents, critic, memory, int(config["max_rounds"]))
                print(f"{done.id}  {done.status:<11} rounds={done.header.get('Rounds')}  {done.title}")
        elif args.command == "list":
            for task in queue.all():
                print(f"{task.id}  {task.status:<11} {task.header.get('Owner', '?'):<8} {task.title}")
        elif args.command == "show":
            print(queue.get(args.id).render(), end="")
        elif args.command == "remember":
            changed = memory.remember(args.key, args.fact)
            print("saved" if changed else "kept: a newer fact for that key already exists")
        elif args.command == "spend":
            print(f"${ledger.spent_usd:.4f} of ${ledger.limit_usd:.2f} cap over {ledger.calls} calls")
    except GrokError as exc:
        print(f"grok-relay: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
