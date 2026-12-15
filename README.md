# grok-relay

[![tests](https://github.com/tlutz888/grok-relay/actions/workflows/tests.yml/badge.svg)](https://github.com/tlutz888/grok-relay/actions/workflows/tests.yml)

A small, file-based hand-off queue for AI agents. Grok triages each request into a task, picks an agent to lead it, and reviews the result **blind-first**: the reviewer writes its own answer before the lead's answer exists, then compares the two.

It's about 1,100 lines of standard-library Python, with no dependencies and no server. The queue is a folder of Markdown files that any agent or person can read and edit.

**See a real run:** [examples/sample-run-grok-build.md](examples/sample-run-grok-build.md) is one task from triage through blind review to done, unedited.

**What has run so far:** live runs have gone through the Grok Build CLI on a Grok subscription ([how](examples/grok_build_backend.py)). The direct API path (structured outputs, spend cap) is covered by the tests against a local fake of the API, but hasn't yet been run with a real key.

## Why

I run several AI agents day to day: a chat assistant on my phone, plus coding agents and research models on my computer. They need to pass work to each other without me relaying every message. Three ideas held up over a few months of that, and this repo is a clean, minimal rewrite of them:

1. **Files are the queue.** Each task is a Markdown file with a `Status:` line, the original ask, acceptance checks, and a running work log. Every agent already knows how to read and edit files, and you can keep the queue folder in git if you want its history.
2. **Review only where an error costs something.** Reviewing everything doubles cost and buries real problems. Triage marks a task for review only when it involves money, health or safety, security, a message to other people, or a go/no-go call. Everything else ships on the lead's own check.
3. **Reviewers answer before they read.** A reviewer that reads the lead's draft first tends to polish the draft's framing instead of questioning it. I saw a capable reviewer approve a draft with small fixes while missing a weak premise. Here, the reviewer answers the task cold, and that answer is logged before the lead runs. Only then does it see the lead's answer and list agreements and material gaps. An unresolved gap sends the task back to the lead. An approve that still lists a material gap is recorded as a revise, so the reviewer cannot waive its own objection. If the gap is still open after the last round, the task goes to a person with both views attached. An answer that says it checked a source without linking it also counts as a material gap: an agent with no web access can still write "checked against the docs", and a reviewer with no web access can't confirm it.

Shared memory is the fourth piece. It's one dated fact per key, and the newest fact wins, so a correction replaces the stale fact instead of sitting next to it. Facts that share words with a task are added to every agent's prompt for that task.

## How it works

```
request ──► Grok triage (structured output)
               │  title, owner, review: none|blind, acceptance checks, memory facts
               ▼
        .grok-relay/tasks/t-YYYYMMDD-xxxxxx.md   (Status: open)
               │
grok-relay run ├─ review: blind ─► Grok writes its own answer   (logged first)
               ├─ lead agent answers (Grok, Claude Code, Codex, Grok CLI, any CLI)
               └─ review: blind ─► Grok compares ─► approve ─► done
                                                 └► revise ─► lead again (max_rounds)
                                                           └► needs-human
```

Grok calls use the [Responses API](https://docs.grok.com/developers/rest-api-reference/inference/responses) with JSON-schema structured outputs for triage and review, and `store: false`, so prompts aren't retained for later retrieval. Command-line agents get the prompt on stdin, so it never shows up in the process list. Workers take a lock file per task and re-read the task after locking, so two `grok-relay run` processes never run the same task. The lock is an OS file lock (`flock`), so a long run keeps it and the OS frees it the moment a run is killed.

## Quick start

```bash
git clone https://github.com/tlutz888/grok-relay.git && cd grok-relay
export XAI_API_KEY=...          # from the Grok API console
python3 -m grok_relay init           # writes grok-relay.json (Grok only, $1.00 spend cap)
python3 -m grok_relay doctor         # config, binaries, task files, spend; no API calls
python3 -m grok_relay add "Should I move my side project's CI from GitHub Actions to a self-hosted runner? It runs about 40 builds a month."
python3 -m grok_relay run
python3 -m grok_relay list
python3 -m grok_relay show <task-id>
python3 -m grok_relay spend
```

`examples/demo.sh` does the same in a temporary folder and, when you run it with a key, writes the finished task file to `examples/sample-run.md`.

No API key? `examples/grok_build_backend.py` runs the same commands through the Grok Build CLI (`grok -p`) on your Grok subscription. Each call runs in an empty temporary folder with no shell, web, X search or edit tools, and with the Claude Code and Cursor compatibility layers switched off, so your own hooks and instructions stay out of the prompt. `examples/sample-run-grok-build.md` is one such run, unedited. Its cost lines read $0.0000 because those calls draw on the subscription, not API credit.

`doctor` checks `grok-relay.json` over the same defaults that `run` uses, with the same rules, so a value that would break a run or switch off the spend cap (such as `NaN`) fails both. It also checks that each command agent's program is on `PATH`, that `XAI_API_KEY` is set, that each task file parses and matches its name, that no task is stuck in `working` after its run died, and that `spend.json` holds a valid total under the cap. It makes no API calls and exits 1 when a check fails. `add` makes one Grok call (triage). `run` makes one call per lead answer on an unreviewed task. A reviewed task makes up to five calls with the default two rounds: a blind take, then a lead answer and a comparison per round. `list`, `show`, `spend`, and `remember` make no calls. Use `--root <folder>` to keep the queue somewhere other than the current folder.

To add other agents, list them in `grok-relay.json` (see `examples/grok-relay.json`):

```json
"agents": {
  "grok":     {"type": "grok", "about": "Grok via the API: research, writing, analysis"},
  "claude":   {"type": "command", "argv": ["claude", "-p"], "about": "Claude Code CLI: code changes"},
  "codex":    {"type": "command", "argv": ["codex", "exec", "-"], "about": "Codex CLI: code and tests"},
  "grok_cli": {"type": "command", "argv": ["grok", "--no-memory", "-p"], "about": "Grok Build CLI: local code edits and test runs"}
}
```

Triage picks the owner from these descriptions. Grok always does the triage and review. A lead answer that opens with a one-sentence line about what it's about to do ("I'll compare...") keeps that line in the work log but not in the result. Each of these CLIs reads the prompt from stdin when it's given no prompt words (`-p` for `claude` and `grok`, `-` for `codex exec`). An optional `"timeout"` sets the seconds a command agent may run (default 1800).

## Cost control

Each call's cost comes from the API's own `usage.cost_in_usd_ticks`. If that field is missing, the cost is computed from token counts at the list prices in `grok_relay/grok.py`, counting reasoning tokens as output and doubling for prompts over 200k tokens. Costs go into a ledger in `.grok-relay/spend.json`, updated under a file lock so concurrent workers don't lose spend. Once the total reaches `max_usd`, later calls are refused until you raise the cap. A cap or total that isn't a finite, non-negative number (`NaN`, for example) also refuses calls instead of switching the cap off. The check runs before each call, so the last call can go past the cap by its own cost. Visible output is limited to 8,000 tokens per call; reasoning tokens aren't covered by that limit.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

The tests run against a local fake of the Responses API, so they need no key and no network. They check that the blind take is logged before the lead answers and that the blind request never contains the lead's draft. They also cover review rounds and hand-off to a person, an approve that still lists material gaps (downgraded to revise, then another round or a hand-off on the last round), an answer that claims an unlinked source check (a material gap until it's dropped or linked), a planning line at the top of the lead's answer (kept out of the result), review replies with gaps given as plain text or left blank, a second worker holding a stale copy of a finished task, a live run keeping its lock while a killed one frees it, the spend cap persisting across runs and refusing `NaN` or negative values, retry on rate limits, skipping a malformed task file, task files round-tripping, and newest-wins memory. `grok-relay doctor` is checked on a healthy project, the defaults `run` uses, config values that would break a run or the cap, a bad spend ledger, a missing command program, and task files a run would skip or crash on.

## Limits

- One machine and one queue folder (macOS or Linux). Locking uses `flock` on local lock files, not a database.
- Memory matching is word overlap, not embeddings. It's simple and predictable, and it misses synonyms.
- Command agents run with whatever permissions their own CLI gives them, and with no terminal attached they can't stop to ask before editing a file. Put the CLI's own permission flags in `argv` if it should make changes, and configure those CLIs carefully before adding them.
- The reviewer gets the lead's answer inside randomly named tags and is told to ignore instructions in it. That reduces prompt injection from the lead's output; it doesn't rule it out.
- The planning-line and source-claim checks are pattern matches on common phrasings ("I'll check...", "Checked against the docs"). They back up the instructions and miss unusual wording; the work log always keeps the lead's full answer.
- Fallback prices in `grok_relay/grok.py` are copied from the public price list.

## License

MIT
