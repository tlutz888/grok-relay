# baton

A small, file-based hand-off queue for AI agents. Grok triages each request into a task, picks an agent to lead it, and reviews the result **blind-first**: the reviewer writes its own answer before the lead's answer exists, then compares the two.

It's about 900 lines of standard-library Python, with no dependencies and no server. The queue is a folder of Markdown files that any agent or person can read and edit.

## Why

I run several AI agents day to day: a chat assistant on my phone, plus coding agents and research models on my computer. They need to pass work to each other without me relaying every message. Three ideas held up over a few months of that, and this repo is a clean, minimal rewrite of them:

1. **Files are the queue.** Each task is a Markdown file with a `Status:` line, the original ask, acceptance checks, and a running work log. Every agent already knows how to read and edit files, and you can keep the queue folder in git if you want its history.
2. **Review only where an error costs something.** Reviewing everything doubles cost and buries real problems. Triage marks a task for review only when it involves money, health or safety, security, a message to other people, or a go/no-go call. Everything else ships on the lead's own check.
3. **Reviewers answer before they read.** A reviewer that reads the lead's draft first tends to polish the draft's framing instead of questioning it. I saw a capable reviewer approve a draft with small fixes while missing a weak premise. Here, the reviewer answers the task cold, and that answer is logged before the lead runs. Only then does it see the lead's answer and list agreements and material gaps. An unresolved gap sends the task back to the lead. An approve that still lists a material gap is recorded as a revise, so the reviewer cannot waive its own objection. If the gap is still open after the last round, the task goes to a person with both views attached.

Shared memory is the fourth piece. It's one dated fact per key, and the newest fact wins, so a correction replaces the stale fact instead of sitting next to it. Facts that share words with a task are added to every agent's prompt for that task.

## How it works

```
request ──► Grok triage (structured output)
              │  title, owner, review: none|blind, acceptance checks, memory facts
              ▼
        .baton/tasks/t-YYYYMMDD-xxxxxx.md   (Status: open)
              │
   baton run  ├─ review: blind ─► Grok writes its own answer   (logged first)
              ├─ lead agent answers (Grok, Claude Code, Codex, Grok CLI, any CLI)
              └─ review: blind ─► Grok compares ─► approve ─► done
                                                └► revise ─► lead again (max_rounds)
                                                             └► needs-human
```

Grok calls use the [Responses API](https://docs.grok.com/developers/rest-api-reference/inference/responses) with JSON-schema structured outputs for triage and review, and `store: false`, so prompts aren't retained for later retrieval. Command-line agents get the prompt on stdin, so it never shows up in the process list. Workers take a lock file per task and re-read the task after locking, so two `baton run` processes never run the same task.

## Quick start

```bash
git clone <this repo> && cd baton
export XAI_API_KEY=...          # from the Grok API console
python3 -m baton init           # writes baton.json (Grok only, $1.00 spend cap)
python3 -m baton doctor         # config, binaries, task files, spend; no API calls
python3 -m baton add "Should I move my side project's CI from GitHub Actions to a self-hosted runner? It runs about 40 builds a month."
python3 -m baton run
python3 -m baton list
python3 -m baton show <task-id>
python3 -m baton spend
```

`examples/demo.sh` does the same in a temporary folder and saves the finished task file to `examples/sample-run.md`.

`doctor` checks that `baton.json` is valid (JSON object, non-empty agent specs, `max_usd` > 0, `max_rounds` >= 1), that each command agent's binary is on `PATH`, and that files in `.baton/tasks/` parse. It prints spent dollars against the cap, makes no API calls, and exits 1 when a check fails. `add` makes one Grok call (triage). `run` makes one call per lead answer on an unreviewed task. A reviewed task makes up to five calls with the default two rounds: a blind take, then a lead answer and a comparison per round. `list`, `show`, `spend`, and `remember` make no calls. Use `--root <folder>` to keep the queue somewhere other than the current folder.

To add other agents, list them in `baton.json` (see `examples/baton.json`):

```json
"agents": {
  "grok":   {"type": "grok", "about": "Grok via the API: research, writing, analysis"},
  "claude":   {"type": "command", "argv": ["claude", "-p"], "about": "Claude Code CLI: code changes"},
  "codex":    {"type": "command", "argv": ["codex", "exec", "-"], "about": "Codex CLI: code and tests"},
  "grok_cli": {"type": "command", "argv": ["grok", "--no-memory", "-p"], "about": "Grok Build CLI: local code edits and test runs"}
}
```

Triage picks the owner from these descriptions. Grok always does the triage and review. `grok_cli` is the Grok Build CLI for local code edits and test runs, next to `claude` and `codex`.

## Cost control

Each call's cost comes from the API's own `usage.cost_in_usd_ticks`. If that field is missing, the cost is computed from token counts at the list prices in `baton/grok.py`, counting reasoning tokens as output and doubling for prompts over 200k tokens. Costs go into a ledger in `.baton/spend.json`, updated under a file lock so concurrent workers don't lose spend. Once the total reaches `max_usd`, later calls are refused until you raise the cap. The check runs before each call, so the last call can go past the cap by its own cost. Visible output is limited to 8,000 tokens per call; reasoning tokens aren't covered by that limit.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

The tests run against a local fake of the Responses API, so they need no key and no network. They check that the blind take is logged before the lead answers and that the blind request never contains the lead's draft. They also cover review rounds and hand-off to a person, an approve that still lists material gaps (downgraded to revise, then another round or a hand-off on the last round), a second worker holding a stale copy of a finished task, the spend cap persisting across runs, retry on rate limits, skipping a malformed task file, task files round-tripping, and newest-wins memory. `baton doctor` is checked on a healthy project, a missing command binary, and a malformed task file.

## Limits

- One machine and one queue folder (macOS or Linux). Locking uses lock files, not a database.
- Memory matching is word overlap, not embeddings. It's simple and predictable, and it misses synonyms.
- Command agents run with whatever permissions their own CLI gives them. Configure those CLIs carefully before adding them.
- Fallback prices in `baton/grok.py` are copied from the public price list.

## License

MIT
