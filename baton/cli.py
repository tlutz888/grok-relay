"""baton: a small file-based hand-off queue with Grok as dispatcher and reviewer."""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from .agents import build_agents
from .flow import run_task, triage
from .grok import DEFAULT_MODEL, Grok, GrokError, Ledger
from .memory import Memory
from .tasks import Queue, parse

DEFAULT_CONFIG = {
    "model": DEFAULT_MODEL,
    "critic_model": DEFAULT_MODEL,
    "max_usd": 1.00,
    "max_rounds": 2,
    "agents": {"grok": {"type": "grok", "about": "Grok via the API: research, writing, analysis"}},
}


def load(root: Path):
    config_path = root / "baton.json"
    config = dict(DEFAULT_CONFIG)
    if config_path.exists():
        config.update(json.loads(config_path.read_text()))
    state = root / ".baton"
    ledger = Ledger(state / "spend.json", float(config["max_usd"]))
    grok = Grok(config["model"], ledger)
    critic = grok if config["critic_model"] == config["model"] else Grok(config["critic_model"], ledger)
    agents = build_agents(config, grok)
    about = {name: spec.get("about", "general agent") for name, spec in config["agents"].items()}
    return config, Queue(state / "tasks"), Memory(state / "memory.md"), grok, critic, agents, about, ledger


def _usd(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return float(value)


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
    issues = []
    config_path = root / "baton.json"
    limit = None
    if not config_path.is_file():
        issues.append("baton.json is missing; run: python3 -m baton init")
    else:
        config = None
        try:
            config = json.loads(config_path.read_text())
        except json.JSONDecodeError as exc:
            issues.append(f"baton.json is not valid JSON: {exc.msg}")
        except (OSError, UnicodeError) as exc:
            issues.append(f"baton.json is unreadable: {exc}")
        else:
            if not isinstance(config, dict):
                issues.append("baton.json must be a JSON object")
                config = None
        if isinstance(config, dict):
            limit = _usd(config.get("max_usd"))
            if limit is None:
                issues.append(f"baton.json: max_usd must be > 0 (got {config.get('max_usd')!r})")
            if _rounds(config.get("max_rounds")) is None:
                issues.append(
                    f"baton.json: max_rounds must be an integer >= 1 (got {config.get('max_rounds')!r})"
                )
            _check_agents(config.get("agents"), issues)
    _check_tasks(root / ".baton" / "tasks", issues)
    _report_spend(root / ".baton" / "spend.json", limit, issues)
    if issues:
        for item in issues:
            print(f"baton doctor: {item}", file=sys.stderr)
        return 1
    print("baton doctor: ok")
    return 0


def _check_agents(agents, issues) -> None:
    if not isinstance(agents, dict) or not agents:
        issues.append("baton.json: agents must be a non-empty object of agent specs")
        return
    for name, spec in agents.items():
        if not isinstance(spec, dict) or not spec:
            issues.append(f"agent {name!r}: spec must be a non-empty object")
            continue
        kind = spec.get("type", "grok")
        if kind == "grok":
            continue
        if kind != "command":
            issues.append(f"agent {name!r}: unknown type {kind!r}")
            continue
        argv = spec.get("argv")
        if not isinstance(argv, list) or not argv or not isinstance(argv[0], str) or not argv[0].strip():
            issues.append(f"agent {name!r}: command argv must start with a binary name")
            continue
        binary = argv[0]
        if shutil.which(binary) is None:
            issues.append(f"agent {name!r}: binary {binary!r} not found on PATH")


def _check_tasks(folder: Path, issues) -> None:
    if not folder.is_dir():
        return
    for path in sorted(folder.glob("t-*.md")):
        try:
            parse(path.read_text(), path)
        except Exception as exc:
            detail = str(exc)
            prefix = f"{path}: "
            if detail.startswith(prefix):
                detail = detail[len(prefix):]
            issues.append(f"{path.name}: {detail}")


def _report_spend(path: Path, limit, issues) -> None:
    spent = 0.0
    if path.exists():
        try:
            data = json.loads(path.read_text())
            if not isinstance(data, dict):
                raise ValueError("expected an object")
            spent = float(data.get("spent_usd", 0.0))
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
            issues.append(f"spend.json is unreadable: {exc}")
            return
    if limit is None:
        return
    print(f"spend: ${spent:.4f} of ${limit:.2f} (${limit - spent:.4f} remaining)")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="baton", description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="project folder (default: current)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="write a starter baton.json")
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
        path = root / "baton.json"
        if path.exists():
            print(f"{path} already exists", file=sys.stderr)
            return 1
        root.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(DEFAULT_CONFIG, indent=2) + "\n")
        print(f"wrote {path}")
        return 0

    config, queue, memory, grok, critic, agents, about, ledger = load(root)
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
        print(f"baton: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
