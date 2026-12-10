"""Offline tests against a fake Responses API server. No key or network needed."""
from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

from grok_relay.agents import LEAD_INSTRUCTIONS, CommandAgent, GrokAgent
from grok_relay.cli import main
from grok_relay.flow import (BLIND_INSTRUCTIONS, COMPARE_INSTRUCTIONS, COMPARE_SCHEMA, review_verdict, run_task,
                             strip_preamble, triage, unlinked_source_claims)
from grok_relay.grok import BudgetExceeded, Grok, GrokError, Ledger, estimate_cost
from grok_relay.memory import Memory
from grok_relay.tasks import Queue, lock_held, parse


def response(text: str, input_tokens: int = 1000, output_tokens: int = 200) -> dict:
    return {
        "id": "resp-test",
        "status": "completed",
        "output": [{"type": "reasoning"}, {"type": "message", "content": [{"type": "output_text", "text": text}]}],
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens,
                  "total_tokens": input_tokens + output_tokens},
    }


class FakeGrok(BaseHTTPRequestHandler):
    script: dict = {}
    requests: list = []
    fail_first: int = 0

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeGrok.requests.append(body)
        if FakeGrok.fail_first:
            FakeGrok.fail_first -= 1
            self.send_response(429)
            self.send_header("Retry-After", "0")
            self.end_headers()
            self.wfile.write(b'{"error": {"message": "slow down"}}')
            return
        name = ((body.get("text") or {}).get("format") or {}).get("name", "plain")
        queue = FakeGrok.script[name]
        payload = queue.pop(0) if len(queue) > 1 else queue[0]
        text = payload if isinstance(payload, str) else json.dumps(payload)
        data = json.dumps(response(text)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


TRIAGE = {"title": "Compare two backup tools", "owner": "grok", "review": "blind",
          "review_reason": "go/no-go choice", "acceptance": ["names a pick", "states the main risk"],
          "memory": [{"key": "backups", "fact": "uses an external SSD for backups"}]}
BLIND = {"recommendation": "Pick tool B", "deciding_points": ["restores are tested"],
         "could_be_wrong_because": "pricing may have changed"}
REVISE = {"verdict": "revise", "agreements": [], "summary": "misses restore testing",
          "material_gaps": [{"point": "restore testing", "evidence": "acceptance check 2", "fix": "add it"}]}
APPROVE = {"verdict": "approve", "agreements": ["pick B"], "summary": "meets checks", "material_gaps": []}
RUBBER_STAMP = {
    "verdict": "approve", "agreements": ["names a pick"], "summary": "looks acceptable",
    "material_gaps": [{"point": "restore testing", "evidence": "no restore drill cited", "fix": "add a restore check"}],
}


class GrokRelayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), FakeGrok)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}/v1"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        FakeGrok.requests = []
        FakeGrok.fail_first = 0
        FakeGrok.script = {"triage": [TRIAGE], "blind_take": [BLIND], "review": [REVISE, APPROVE],
                           "plain": ["draft one", "draft two"]}
        self.ledger = Ledger(self.dir / "spend.json", 1.0)
        self.grok = Grok("grok-4.7", self.ledger, api_key="test-key", base_url=self.url, retries=2)
        self.queue = Queue(self.dir / "tasks")
        self.memory = Memory(self.dir / "memory.md")
        self.agents = {"grok": GrokAgent("grok", self.grok)}

    def test_blind_take_is_logged_before_the_lead_answers(self):
        task = triage("Which backup tool should I use?", self.grok, self.agents, self.queue, self.memory)
        task = run_task(task, self.queue, self.agents, self.grok, self.memory)
        log = self.queue.get(task.id).section("Work log")
        self.assertLess(log.index("blind take"), log.index("lead, round 1"))
        # The blind request must not contain any lead answer.
        blind_request = next(r for r in FakeGrok.requests if r.get("text", {}).get("format", {}).get("name") == "blind_take")
        self.assertNotIn("draft one", json.dumps(blind_request))
        self.assertEqual(task.status, "done")
        self.assertEqual(task.header["Rounds"], "2")
        self.assertEqual(task.section("Result"), "draft two")
        self.assertIn("restore testing", json.dumps(FakeGrok.requests[-2]))

    def test_approve_with_material_gaps_is_downgraded_to_revise(self):
        FakeGrok.script["review"] = [RUBBER_STAMP, APPROVE]
        task = triage("Which backup tool should I use?", self.grok, self.agents, self.queue, self.memory)
        task = run_task(task, self.queue, self.agents, self.grok, self.memory)
        log = task.section("Work log")
        self.assertIn("Downgraded approve to revise", log)
        self.assertEqual(log.count("Downgraded approve to revise"), 1)
        self.assertEqual((task.status, task.header["Rounds"]), ("done", "2"))
        leads = _plain_user_text()
        self.assertEqual(len(leads), 2)
        self.assertIn("add a restore check", leads[1])

    def test_approve_with_material_gaps_on_the_last_round_needs_a_person(self):
        FakeGrok.script["review"] = [RUBBER_STAMP]
        FakeGrok.script["plain"] = ["only draft"]
        task = triage("Which backup tool should I use?", self.grok, self.agents, self.queue, self.memory)
        task = run_task(task, self.queue, self.agents, self.grok, self.memory, max_rounds=1)
        self.assertEqual(task.status, "needs-human")
        self.assertIn("Downgraded approve to revise", task.section("Work log"))
        self.assertEqual(len(_plain_user_text()), 1)

    def test_malformed_review_gaps_fail_closed_without_crashing(self):
        FakeGrok.script["review"] = [
            {"verdict": "approve", "agreements": [], "summary": "ok", "material_gaps": "restore drill missing"},
            {"verdict": "approve", "agreements": [], "summary": "ok",
             "material_gaps": [{"point": " ", "evidence": "", "fix": ""}]},
        ]
        task = triage("Which backup tool should I use?", self.grok, self.agents, self.queue, self.memory)
        task = run_task(task, self.queue, self.agents, self.grok, self.memory)
        self.assertEqual((task.status, task.header["Rounds"]), ("done", "2"))
        self.assertEqual(task.section("Work log").count("Downgraded approve to revise"), 1)
        self.assertIn("- restore drill missing\n", _plain_user_text()[1] + "\n")
        review = next(r for r in FakeGrok.requests if r.get("text", {}).get("format", {}).get("name") == "review")
        self.assertRegex(review["input"][1]["content"], r"<(lead_answer_[0-9a-f]{8})>\ndraft one\n</\1>")

    def test_spend_cap_fails_closed_on_values_that_compare_false(self):
        path = self.dir / "odd-spend.json"
        for limit, text in [(1.0, '{"spent_usd": NaN}'), (1.0, '{"spent_usd": -5}'),
                            (float("nan"), '{"spent_usd": 0}'), (float("inf"), '{"spent_usd": 0}')]:
            with self.subTest(limit=limit, text=text):
                path.write_text(text)
                with self.assertRaises(BudgetExceeded):
                    Grok("grok-4.7", Ledger(path, limit), api_key="k", base_url=self.url).ask("x", "y")
        self.assertEqual(FakeGrok.requests, [])

    def test_unresolved_review_goes_to_a_person(self):
        FakeGrok.script["review"] = [REVISE]
        task = triage("Which backup tool should I use?", self.grok, self.agents, self.queue, self.memory)
        task = run_task(task, self.queue, self.agents, self.grok, self.memory, max_rounds=2)
        self.assertEqual(task.status, "needs-human")

    def test_triage_records_memory_and_requests_are_not_stored(self):
        triage("Which backup tool should I use?", self.grok, self.agents, self.queue, self.memory)
        self.assertIn("backups", Memory(self.dir / "memory.md").facts)
        self.assertTrue(all(r["store"] is False for r in FakeGrok.requests))

    def test_unreviewed_task_ships_after_one_lead_round(self):
        FakeGrok.script["triage"] = [dict(TRIAGE, review="none")]
        task = triage("Summarize this changelog", self.grok, self.agents, self.queue, self.memory)
        task = run_task(task, self.queue, self.agents, self.grok, self.memory)
        self.assertEqual((task.status, task.header["Rounds"]), ("done", "1"))
        self.assertEqual(len(FakeGrok.requests), 2)

    def test_planning_preamble_stays_out_of_the_result(self):
        # Dec 8 test run: the lead opened with "I'll compare ... and check current pricing",
        # and that line landed in the task's Result.
        FakeGrok.script["triage"] = [dict(TRIAGE, review="none")]
        FakeGrok.script["plain"] = ["I'll compare both tools and check current pricing.\n\n**Pick B.** Restores are tested."]
        task = triage("Which backup tool should I use?", self.grok, self.agents, self.queue, self.memory)
        task = run_task(task, self.queue, self.agents, self.grok, self.memory)
        saved = self.queue.get(task.id)
        self.assertEqual(saved.section("Result"), "**Pick B.** Restores are tested.")
        self.assertIn("Left the opening line out of the answer: I'll compare both tools", saved.section("Work log"))
        # Models often type the apostrophe as a curly quote.
        self.assertEqual(strip_preamble("I\u2019ll check current pricing first.\n\n**Pick B.**"), "**Pick B.**")
        for whole in ["I'll need your OS version to answer this.",
                      "I'll keep this short. Pick B: restores are tested.\n\nDetails follow."]:
            self.assertEqual(strip_preamble(whole), whole.strip())
        self.assertIn("no opening line", LEAD_INSTRUCTIONS)

    def test_an_unlinked_source_check_claim_blocks_approval(self):
        # Dec 8 test run: a lead with no web access wrote "Checked against GitHub's docs on
        # 2026-12-08" and the reviewer approved it. The claim is now a material gap.
        FakeGrok.script["plain"] = ["Pick B.\n\nChecked against the vendor\u2019s docs on 2026-12-08."]
        FakeGrok.script["review"] = [APPROVE]
        task = triage("Which backup tool should I use?", self.grok, self.agents, self.queue, self.memory)
        task = run_task(task, self.queue, self.agents, self.grok, self.memory, max_rounds=2)
        self.assertEqual((task.status, task.header["Rounds"]), ("needs-human", "2"))
        self.assertIn("Says it checked a source no one here can confirm", _plain_user_text()[1])
        # A Grok API lead can't open pages, so adding a link doesn't clear the gap.
        FakeGrok.requests = []
        FakeGrok.script["plain"] = ["Pick B.\n\nChecked against https://example.com/docs on 2026-12-08."]
        task = triage("Which backup tool should I use?", self.grok, self.agents, self.queue, self.memory)
        task = run_task(task, self.queue, self.agents, self.grok, self.memory, max_rounds=1)
        self.assertEqual(task.status, "needs-human")
        # Dropping the claim in round 2 lets the same approval through.
        FakeGrok.requests = []
        FakeGrok.script["plain"] = ["Pick B.\n\nChecked against the vendor's docs on 2026-12-08.",
                                    "Pick B. Pricing is from memory, not checked today."]
        task = triage("Which backup tool should I use?", self.grok, self.agents, self.queue, self.memory)
        task = run_task(task, self.queue, self.agents, self.grok, self.memory, max_rounds=2)
        self.assertEqual((task.status, task.header["Rounds"]), ("done", "2"))

    def test_source_claim_detector(self):
        flagged = ["Checked against GitHub\u2019s docs on 2026-12-08.", "I verified the pricing page today.",
                   "These numbers were double-checked against the billing page."]
        fine = ["Per GitHub's docs, public repos are free.", "I couldn't check the pricing page.",
                "I have not verified the docs.", "I checked your config and it looks fine.",
                "I verified the pricing page: https://example.com/pricing"]
        for line in flagged:
            self.assertEqual(unlinked_source_claims(line), [line], line)
        for line in fine:
            self.assertEqual(unlinked_source_claims(line), [], line)
        # A link doesn't excuse an agent with no web tools: it can make up the link too.
        linked = "I verified the pricing page: https://example.com/pricing"
        self.assertEqual(unlinked_source_claims(linked, trust_links=False), [linked])
        self.assertIn("from memory", BLIND_INSTRUCTIONS)
        self.assertIn("without linking it is a material gap", COMPARE_INSTRUCTIONS)

    def test_spend_cap_stops_calls_and_persists(self):
        ledger = Ledger(self.dir / "cap.json", 0.001)
        grok = Grok("grok-4.7", ledger, api_key="k", base_url=self.url)
        grok.ask("x", "y")  # 1000 in + 200 out at grok-4.7 = $0.0032
        with self.assertRaises(BudgetExceeded):
            Grok("grok-4.7", Ledger(self.dir / "cap.json", 0.001), api_key="k", base_url=self.url).ask("x", "y")
        self.assertEqual(len(FakeGrok.requests), 1)

    def test_retries_rate_limits(self):
        FakeGrok.fail_first = 2
        self.assertEqual(self.grok.ask("x", "y").text, "draft one")

    def test_missing_key_fails_before_any_request(self):
        with self.assertRaises(GrokError):
            Grok("grok-4.7", api_key="", base_url=self.url).ask("x", "y")
        self.assertEqual(FakeGrok.requests, [])

    def test_a_finished_task_is_not_run_again_from_a_stale_copy(self):
        FakeGrok.script["triage"] = [dict(TRIAGE, review="none")]
        stale = triage("Summarize this changelog", self.grok, self.agents, self.queue, self.memory)
        run_task(self.queue.get(stale.id), self.queue, self.agents, self.grok, self.memory)
        calls = len(FakeGrok.requests)
        again = run_task(stale, self.queue, self.agents, self.grok, self.memory)  # second worker, old copy
        self.assertEqual((again.status, len(FakeGrok.requests)), ("done", calls))

    def test_malformed_task_file_is_skipped(self):
        (self.dir / "tasks" / "t-broken.md").write_text("# no id here\n")
        self.queue.create("Fine", "ask", "grok")
        self.assertEqual([t.title for t in self.queue.all()], ["Fine"])

    def test_failed_run_returns_task_to_open(self):
        broken = {"grok": CommandAgent("grok", [sys.executable, "-c", "import sys; sys.exit(3)"])}
        FakeGrok.script["triage"] = [dict(TRIAGE, review="none")]
        task = triage("anything", self.grok, self.agents, self.queue, self.memory)
        with self.assertRaises(RuntimeError):
            run_task(task, self.queue, broken, self.grok, self.memory)
        again = self.queue.get(task.id)
        self.assertEqual(again.status, "open")
        self.assertIn("Run failed", again.section("Work log"))
        self.assertFalse((self.dir / "tasks" / f"{task.id}.lock").exists())


class UnitTest(unittest.TestCase):
    def test_cost_counts_reasoning_and_long_prompts(self):
        usage = {"input_tokens": 32, "input_tokens_details": {"cached_tokens": 8}, "output_tokens": 9,
                 "output_tokens_details": {"reasoning_tokens": 110}, "total_tokens": 151}
        self.assertAlmostEqual(estimate_cost("grok-4.7", usage), (24 * 2 + 8 * 0.5 + 119 * 6) / 1e6)
        self.assertAlmostEqual(estimate_cost("grok-4.7", {"input_tokens": 200_000}), 0.8)

    def test_cost_prefers_the_api_reported_charge(self):
        self.assertAlmostEqual(estimate_cost("grok-4.7", {"input_tokens": 10, "cost_in_usd_ticks": 123_000_000}), 0.0123)

    def test_memory_newer_wins(self):
        path = Path(tempfile.mkdtemp()) / "memory.md"
        memory = Memory(path)
        memory.remember("Editor", "uses vim", "2026-01-01")
        self.assertFalse(memory.remember("editor", "uses nano", "2025-06-01"))
        memory.remember("editor", "uses helix", "2026-03-01")
        reloaded = Memory(path)
        self.assertEqual(reloaded.facts["editor"], ("uses helix", "2026-03-01"))
        self.assertEqual(reloaded.relevant("which editor do I use"), ["editor: uses helix (2026-03-01)"])

    def test_task_file_round_trips(self):
        queue = Queue(Path(tempfile.mkdtemp()))
        task = queue.create("Title", "Do it.\n\n## not a header in prose", "grok", "none", ["one"])
        task.log("me", "note")
        queue.save(task)
        again = queue.get(task.id)
        self.assertEqual(again.render(), task.render())
        self.assertTrue(queue.claim(again))
        self.assertFalse(queue.claim(again))
        queue.release(again)

    def test_command_agent_reads_prompt_from_stdin(self):
        agent = CommandAgent("echo", [sys.executable, "-c", "import sys; print(sys.stdin.read()[-5:])"])
        self.assertEqual(agent.run("hello", instructions="x"), "hello")

    def test_review_verdict_fails_closed(self):
        gap = {"point": "restore testing", "evidence": "check 2", "fix": "add it"}
        cases = [
            ({"verdict": "approve", "material_gaps": []}, "approve", 0),
            ({"verdict": "approve", "material_gaps": [{"point": " ", "evidence": "", "fix": ""}, {}]}, "approve", 0),
            ({"verdict": "approve", "material_gaps": [gap]}, "revise", 1),
            ({"verdict": "approve", "material_gaps": "restore testing is missing"}, "revise", 1),
            ({"verdict": "approve", "material_gaps": gap}, "revise", 1),
            ({"verdict": "approve", "material_gaps": [{"issue": "no restore test"}]}, "revise", 1),
            ({"verdict": "approve", "material_gaps": [{"point": 0}]}, "revise", 1),
            ({"verdict": "approve", "material_gaps": True}, "revise", 1),
            ({"verdict": "Approve", "material_gaps": []}, "revise", 0),
            ({"material_gaps": []}, "revise", 0),
            (None, "revise", 0),
        ]
        for raw, expected, gaps in cases:
            with self.subTest(raw=raw):
                checked = review_verdict(raw)
                self.assertEqual((checked["verdict"], len(checked["material_gaps"])), (expected, gaps))

    def test_a_live_run_keeps_its_lock_and_a_killed_one_frees_it(self):
        root = Path(tempfile.mkdtemp())
        task = Queue(root).create("Title", "ask", "grok")
        lock = root / f"{task.id}.lock"
        hold = ("import sys; from pathlib import Path; from grok_relay.tasks import Queue; q = Queue(Path(sys.argv[1])); "
                "print(q.claim(q.get(sys.argv[2])), flush=True); sys.stdin.read()")
        holder = subprocess.Popen([sys.executable, "-c", hold, str(root), task.id], cwd=Path(__file__).resolve().parents[1],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (holder.stdin.close(), holder.stdout.close()))
        self.assertEqual(holder.stdout.readline().strip(), "True")
        self.assertTrue(lock_held(lock))
        self.assertFalse(Queue(root).claim(task))
        holder.kill()  # no cleanup code runs, as when a terminal closes mid-run
        holder.wait()
        self.assertFalse(lock_held(lock))
        self.assertTrue(Queue(root).claim(task))

    def test_review_prompts_keep_the_premise_bar_and_schema(self):
        self.assertIn("waiting", BLIND_INSTRUCTIONS)
        self.assertIn("hypotheses", BLIND_INSTRUCTIONS)
        self.assertIn("material gap", COMPARE_INSTRUCTIONS)
        self.assertIn("dominance", COMPARE_INSTRUCTIONS)
        self.assertEqual(COMPARE_SCHEMA["required"], ["verdict", "agreements", "material_gaps", "summary"])
        self.assertNotIn("premise_verdict", COMPARE_SCHEMA["properties"])


def _plain_user_text() -> list:
    prompts = []
    for body in FakeGrok.requests:
        name = ((body.get("text") or {}).get("format") or {}).get("name", "plain")
        if name != "plain":
            continue
        prompts.append("\n".join(item.get("content", "") for item in body["input"] if item.get("role") == "user"))
    return prompts


class DoctorTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        env = mock.patch.dict(os.environ, {"XAI_API_KEY": "test-key"})
        env.start()
        self.addCleanup(env.stop)

    def write_config(self, **overrides):
        body = {"max_usd": 1.0, "max_rounds": 2, "agents": {"grok": {"type": "grok", "about": "research and writing"}}}
        body.update(overrides)
        (self.root / "grok-relay.json").write_text(json.dumps(body) + "\n")

    def run_doctor(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["--root", str(self.root), "doctor"])
        return code, out.getvalue(), err.getvalue()

    def test_doctor_healthy_project(self):
        self.write_config(agents={
            "grok": {"type": "grok", "about": "research and writing"},
            "local": {"type": "command", "argv": [sys.executable, "-c"], "about": "local python"},
        })
        state = self.root / ".grok-relay"
        state.mkdir()
        (state / "spend.json").write_text(json.dumps({"spent_usd": 0.25, "calls": 4}) + "\n")
        Queue(state / "tasks").create("Compare backup windows", "Pick a window for a nightly job.", "grok")
        code, out, err = self.run_doctor()
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("grok-relay doctor: ok", out)
        self.assertIn("$0.2500 of $1.00 ($0.7500 remaining)", out)
        self.assertNotIn("Traceback", out)

    def test_doctor_missing_command_binary(self):
        self.write_config(agents={
            "grok": {"type": "grok", "about": "research and writing"},
            "ghost": {"type": "command", "argv": ["grok-relay-doctor-missing-bin"], "about": "missing CLI"},
        })
        code, out, err = self.run_doctor()
        self.assertEqual(code, 1)
        self.assertIn("grok-relay-doctor-missing-bin", err)
        self.assertIn("not found on PATH", err)
        self.assertNotIn("Traceback", err)
        self.assertNotIn("Traceback", out)

    def test_doctor_uses_the_same_defaults_as_run(self):
        code, out, err = self.run_doctor()
        self.assertEqual((code, err), (0, ""))
        self.assertIn("using the defaults", out)
        (self.root / "grok-relay.json").write_text('{"agents": {"grok": {}}}\n')
        code, out, err = self.run_doctor()
        self.assertEqual((code, err), (0, ""))
        self.assertIn("$0.0000 of $1.00", out)
        with mock.patch.dict(os.environ, {"XAI_API_KEY": ""}):
            code, out, err = self.run_doctor()
        self.assertEqual(code, 1)
        self.assertIn("XAI_API_KEY", err)

    def test_doctor_and_run_refuse_config_that_breaks_runs_or_the_cap(self):
        python = sys.executable
        bad = {
            "max_usd": [float("nan"), float("inf"), True, 0, "1.00", 10 ** 400],
            "max_rounds": [0, 1.5, None],
            "agent": [{}, {"x": {"type": "robot"}}, {"x": {"type": "command", "argv": [python, 5]}},
                      {"x": {"type": "command", "argv": [python], "timeout": 0}},
                      {"x": {"type": "command", "argv": [python], "timeout": float("nan")}}],
        }
        for label, values in bad.items():
            for value in values:
                with self.subTest(label=label, value=value):
                    self.write_config(**{"agents" if label == "agent" else label: value})
                    code, _, err = self.run_doctor()
                    self.assertEqual(code, 1)
                    self.assertIn(label, err)
                    stderr = io.StringIO()
                    with redirect_stderr(stderr):
                        self.assertEqual(main(["--root", str(self.root), "list"]), 2)
                    self.assertIn(label, stderr.getvalue())

    def test_doctor_checks_the_spend_ledger(self):
        self.write_config()
        state = self.root / ".grok-relay"
        state.mkdir()
        for text, expected in [('{"spent_usd": NaN}', "spent_usd"), ('{"spent_usd": -1}', "spent_usd"),
                               ('{"spent_usd": true}', "spent_usd"), ("[]", "spent_usd"),
                               ("{", "unreadable"), ('{"spent_usd": 0.1, "calls": null}', "calls"),
                               ('{"spent_usd": 1.5}', "cap reached")]:
            with self.subTest(text=text):
                (state / "spend.json").write_text(text)
                code, out, err = self.run_doctor()
                self.assertEqual(code, 1)
                self.assertIn(expected, err)
                self.assertNotIn("$-", out)
                if expected != "cap reached":
                    stderr = io.StringIO()
                    with redirect_stderr(stderr):
                        self.assertEqual(main(["--root", str(self.root), "list"]), 2)
                    self.assertIn(expected, stderr.getvalue())

    def test_doctor_flags_task_files_a_run_would_skip_or_crash_on(self):
        self.write_config()
        tasks = self.root / ".grok-relay" / "tasks"
        queue = Queue(tasks)
        fine = queue.create("Fine", "ask", "grok")
        (tasks / "t-copy.md").write_text(fine.render())
        stuck, live = queue.create("Stuck", "ask", "grok"), queue.create("Live", "ask", "grok")
        for task in (stuck, live):
            task.status = "working"
            queue.save(task)
        self.assertTrue(queue.claim(live))
        (tasks / "t-broken.md").write_text("this is not a task file\n")
        (tasks / "notes.md").write_text("scratch\n")
        code, out, err = self.run_doctor()
        self.assertEqual(code, 1)
        self.assertIn("t-broken.md: first line must be '# <title>'", err)
        self.assertIn("t-copy.md: Id is", err)
        self.assertIn(f"{stuck.id}.md: Status is working but no run holds it", err)
        self.assertNotIn(f"{live.id}.md", err)
        self.assertNotIn(f"{fine.id}.md", err)
        self.assertIn("ignoring notes.md", out)
        self.assertNotIn("Traceback", err + out)


if __name__ == "__main__":
    unittest.main()
