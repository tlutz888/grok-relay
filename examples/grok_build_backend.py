"""Run grok-relay through the Grok Build CLI instead of the xAI API.

Each Grok call (triage, blind take, lead answer, review) becomes one headless
`grok -p` turn on your Grok subscription, so no API key is needed. The work log
shows those calls as $0.0000 because they use your plan's usage, not API credit.

    python3 examples/grok_build_backend.py --root /tmp/demo init
    python3 examples/grok_build_backend.py --root /tmp/demo add "Should I ...?"
    python3 examples/grok_build_backend.py --root /tmp/demo run

Every turn runs in an empty temporary folder with no shell, web, X search, edits,
subagents, plan mode or memory, and with the Claude Code and Cursor compatibility
layers (their hooks, rules, skills and MCP servers) switched off, so nothing from
your own setup is added to the prompt and the agents can't look anything up.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from grok_relay import cli, grok  # noqa: E402

COMPAT_OFF = {f"GROK_{vendor}_{cell}_ENABLED": "0"
              for vendor in ("CLAUDE", "CURSOR") for cell in ("AGENTS", "HOOKS", "MCPS", "RULES", "SKILLS")}


def ask(self, instructions, prompt, schema=None, name="result"):
    # Signed in to Grok Build, `grok -p` keeps its own system prompt and has no JSON-schema mode,
    # so the instructions and the schema travel in the prompt and the JSON is parsed from the reply.
    text = f"{instructions}\n\n{prompt}"
    if schema is not None:
        text += ("\n\nReply with only one JSON object that matches this JSON Schema "
                 f"(no Markdown fences, no other text):\n{json.dumps(schema)}")
    # No shell, web, X search or edits: only a directory listing of the empty working folder.
    argv = ["grok", "-p", "--output-format", "json", "--no-memory", "--no-subagents", "--no-plan",
            "--disable-web-search", "--tools", "list_dir", "--max-turns", "4"]
    with tempfile.TemporaryDirectory() as cwd:
        out = subprocess.run(argv, input=text, capture_output=True, text=True, timeout=900,
                             cwd=cwd, env={**os.environ, **COMPAT_OFF})
    if out.returncode != 0:
        raise grok.GrokError(f"grok CLI exited {out.returncode}: {(out.stderr or out.stdout).strip()[-400:]}")
    payload = json.loads(out.stdout)
    if payload.get("is_error") or payload.get("stopReason", "end_turn") != "end_turn":
        raise grok.GrokError(f"grok CLI turn ended early: {payload.get('errors') or payload.get('stopReason')}")
    reply = (payload.get("text") or "").strip()
    data = None
    if schema is not None:
        start, end = reply.find("{"), reply.rfind("}")
        try:
            data = json.loads(reply[start:end + 1])
        except ValueError as exc:
            raise grok.GrokError(f"structured reply was not JSON: {exc}") from None
    return grok.Reply(reply, data, payload.get("usage") or {}, 0.0, payload.get("requestId", ""))


grok.Grok.ask = ask

if __name__ == "__main__":
    sys.exit(cli.main())
