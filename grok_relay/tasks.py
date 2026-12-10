"""Tasks are plain Markdown files: a header of `Key: value` lines, then sections.

Plain files mean any agent (or person) can read and edit the queue with the
tools it already has, and git gives you history for free.
"""
from __future__ import annotations

import fcntl
import os
import re
import secrets
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional

STATUSES = ("open", "working", "done", "needs-human")
HEADER_ORDER = ("Status", "Id", "Owner", "Review", "Created", "Rounds")


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def new_id() -> str:
    return datetime.now().strftime("t-%Y%m%d-") + secrets.token_hex(3)


@dataclass
class Task:
    title: str
    header: Dict[str, str]
    sections: Dict[str, str] = field(default_factory=dict)
    path: Optional[Path] = None

    @property
    def id(self) -> str:
        return self.header["Id"]

    @property
    def status(self) -> str:
        return self.header.get("Status", "open")

    @status.setter
    def status(self, value: str) -> None:
        if value not in STATUSES:
            raise ValueError(f"unknown status {value!r}")
        self.header["Status"] = value

    def section(self, name: str) -> str:
        return self.sections.get(name, "").strip()

    def log(self, who: str, text: str) -> None:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
        entry = f"### {stamp} {who}\n\n{text.strip()}\n"
        old = self.sections.get("Work log", "").strip()
        self.sections["Work log"] = (old + "\n\n" + entry) if old else entry

    def render(self) -> str:
        lines = [f"# {self.title}", ""]
        keys = [k for k in HEADER_ORDER if k in self.header] + [k for k in self.header if k not in HEADER_ORDER]
        lines += [f"{k}: {self.header[k]}" for k in keys]
        for name, body in self.sections.items():
            lines += ["", f"## {name}", "", _escape(body.strip())]
        return "\n".join(lines).rstrip() + "\n"


def _escape(body: str) -> str:
    """Keep a '## ' line inside a body from being read as a new section."""
    return "\n".join("\\" + line if line.startswith("## ") else line for line in body.splitlines())


def parse(text: str, path: Optional[Path] = None) -> Task:
    lines = text.splitlines()
    if not lines or not lines[0].startswith("# "):
        raise ValueError(f"{path or 'task'}: first line must be '# <title>'")
    title = lines[0][2:].strip()
    header: Dict[str, str] = {}
    sections: Dict[str, str] = {}
    current = None
    buf: List[str] = []
    for line in lines[1:]:
        if line.startswith("## "):
            if current is not None:
                sections[current] = "\n".join(buf).strip()
            current, buf = line[3:].strip(), []
        elif current is None:
            match = re.match(r"^([A-Z][A-Za-z-]*):\s*(.*)$", line)
            if match:
                header[match.group(1)] = match.group(2).strip()
        else:
            buf.append(line[1:] if line.startswith("\\## ") else line)
    if current is not None:
        sections[current] = "\n".join(buf).strip()
    if "Id" not in header:
        raise ValueError(f"{path or 'task'}: missing Id")
    return Task(title, header, sections, path)


class Queue:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._locks: Dict[str, int] = {}

    def create(self, title: str, ask: str, owner: str, review: str = "none",
               acceptance: Optional[List[str]] = None) -> Task:
        header = {"Status": "open", "Id": new_id(), "Owner": owner, "Review": review,
                  "Created": now(), "Rounds": "0"}
        sections = {"Ask": ask.strip()}
        if acceptance:
            sections["Acceptance"] = "\n".join(f"- {item}" for item in acceptance)
        sections["Work log"] = ""
        task = Task(title, header, sections, self.root / f"{header['Id']}.md")
        self.save(task)
        return task

    def save(self, task: Task) -> None:
        assert task.path is not None
        tmp = task.path.with_suffix(".md.tmp")
        tmp.write_text(task.render())
        os.replace(tmp, task.path)

    def get(self, task_id: str) -> Task:
        path = self.root / f"{task_id}.md"
        return parse(path.read_text(), path)

    def all(self) -> List[Task]:
        """Every readable task; a malformed file is reported and skipped, not fatal."""
        tasks = []
        for path in sorted(self.root.glob("t-*.md")):
            try:
                tasks.append(parse(path.read_text(), path))
            except ValueError as exc:
                print(f"grok-relay: skipping {path.name}: {exc}", file=sys.stderr)
        return tasks

    def claim(self, task: Task) -> bool:
        """Take an exclusive lock; callers re-read the task after claiming it.

        The lock is an flock on the task's .lock file, so it holds for as long as
        this process runs and the OS drops it the moment the process dies.
        """
        lock = self.root / f"{task.id}.lock"
        while True:
            fd = os.open(lock, os.O_CREAT | os.O_RDONLY, 0o644)  # flock needs no write access
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                return False
            try:
                same_file = os.stat(lock).st_ino == os.fstat(fd).st_ino
            except FileNotFoundError:
                same_file = False
            if same_file:  # not a file another worker unlinked while we waited
                self._locks[task.id] = fd
                return True
            os.close(fd)

    def release(self, task: Task) -> None:
        fd = self._locks.pop(task.id, None)
        if fd is not None:
            (self.root / f"{task.id}.lock").unlink(missing_ok=True)
            os.close(fd)


def lock_held(lock: Path) -> bool:
    """True while some process holds the task lock. Probing takes and drops it at once."""
    try:
        fd = os.open(lock, os.O_RDONLY)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False
