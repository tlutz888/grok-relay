"""Shared memory: one dated fact per key, newest wins.

Every agent reads the same file, so a correction given to one agent reaches
all of them, and a stale fact is replaced instead of contradicted.
"""
from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Tuple

LINE = re.compile(r"^- \*\*(?P<key>[^*]+)\*\*: (?P<fact>.*) \((?P<day>\d{4}-\d{2}-\d{2})\)$")
WORD = re.compile(r"[a-z0-9]+")
STOP = {"the", "a", "an", "and", "or", "to", "of", "in", "on", "for", "is", "it", "be", "with", "my", "our"}


class Memory:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.facts: Dict[str, Tuple[str, str]] = {}
        self._names: Dict[str, str] = {}
        if self.path.exists():
            for line in self.path.read_text().splitlines():
                match = LINE.match(line.strip())
                if match:
                    self._put(match["key"].strip(), match["fact"].strip(), match["day"])

    def _put(self, key: str, fact: str, day: str) -> bool:
        old = self.facts.get(key.lower())
        if old and old[1] > day:
            return False
        self.facts[key.lower()] = (fact, day)
        self._names[key.lower()] = key
        return True

    def remember(self, key: str, fact: str, day: Optional[str] = None) -> bool:
        """Store a fact. Returns False when a newer fact for the key already exists."""
        changed = self._put(key.replace("*", "").strip(), " ".join(fact.split()), day or date.today().isoformat())
        if changed:
            self.save()
        return changed

    def save(self) -> None:
        lines = ["# Shared memory", "", "One fact per key; the newest date wins.", ""]
        for low in sorted(self.facts):
            fact, day = self.facts[low]
            lines.append(f"- **{self._names[low]}**: {fact} ({day})")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("\n".join(lines) + "\n")

    def relevant(self, text: str, limit: int = 8) -> List[str]:
        """Facts sharing the most words with `text`, newest first on ties."""
        words = set(WORD.findall(text.lower())) - STOP
        scored = []
        for low, (fact, day) in self.facts.items():
            overlap = len(words & (set(WORD.findall((low + " " + fact).lower())) - STOP))
            if overlap:
                scored.append((overlap, day, f"{self._names[low]}: {fact} ({day})"))
        scored.sort(reverse=True)
        return [line for _, _, line in scored[:limit]]

    def prompt_block(self, text: str) -> str:
        facts = self.relevant(text)
        if not facts:
            return ""
        return "Known facts (dated; newer facts replace older ones):\n" + "\n".join(f"- {f}" for f in facts)
