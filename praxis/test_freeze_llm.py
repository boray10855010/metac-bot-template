"""Offline tests for praxis/run_freeze_llm.py (freeze-batch LLM arm). Mock transport only; no network, no model call."""
import ast
import io
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

from praxis import model_guard as mg
from praxis import prospective_freeze as pf
from praxis import run_freeze_llm as fl

ROOT = Path(__file__).resolve().parent.parent
BATCH = ROOT / "praxis" / "freeze_batch_001"
FREE = json.loads((BATCH / "llm_run_free.json").read_text(encoding="utf-8"))
PAID = json.loads((BATCH / "llm_run_paid.json").read_text(encoding="utf-8"))
FAKE_KEY = "sk-or-v1-" + "a" * 48


class Clock:
    def __init__(self, start="2026-12-15T00:00:00+00:00", step=1.0):
        self.t = datetime.fromisoformat(start)
        self.step = step
        self.lock = threading.Lock()

    def __call__(self):
        with self.lock:
            self.t += timedelta(seconds=self.step)
            return self.t


def reply(forecast=0.3, cost=0, model=None, audit=True, finish="stop", content=None):
    body = {"forecast": forecast, "rationale": "offline fixture"}
    if audit:
        body["method_audit"] = {k: "x" for k in ("evidence_limitations", "counterargument", "unit_direction_check",
                                                 "change_reason")}
    return json.dumps({"id": "gen-offline", "model": model or FREE["model"], "usage": {"cost": cost, "prompt_tokens": 1, "completion_tokens": 1},
                       "choices": [{"finish_reason": finish,
                                    "message": {"content": content if content is not None else json.dumps(body)}}]}).encode()


class Transport:
    def __init__(self, fn=None):
        self.calls = []
        self.fn = fn or (lambda i, body: (200, reply()))
        self.lock = threading.Lock()

    def __call__(self, data):
        with self.lock:
            i = len(self.calls)
            self.calls.append(json.loads(data))
        return self.fn(i, json.loads(data))


def go(config=FREE, transport=None, clock=None, out=None, **kw):
    transport = transport or Transport()
    buf = io.StringIO()
    with redirect_stdout(buf):
        code, summary = fl.run(dict(config), BATCH, transport=transport, clock=clock or Clock(), sleep=lambda s: None,
                               check_comment=kw.pop("check_comment", False), out_dir=out,
                               env={"GITHUB_RUN_ID": "1", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_SHA": "0" * 40}, **kw)
    return code, summary, transport, buf.getvalue()


class HTTP429(Exception):
    code = 429

    def read(self):
        return b'{"error":{"code":429,"message":"rate limited"}}'


class FreezeLLM(unittest.TestCase):
    def test_plan_and_prompts_pinned(self):
        selected, pending = fl.verify_plan(BATCH, FREE)
        self.assertEqual(len(selected), 100)
        self.assertEqual(FREE["max_requests"], pending["requests_needed_min"])
        for cfg in (dict(FREE, plan_commitment_sha256="0" * 64),
                    dict(FREE, prompts=dict(FREE["prompts"], llm_candidate=FREE["prompts"]["llm_candidate"] + " "))):
            code, s, t, _ = go(cfg)
            self.assertEqual((code, s["stop_reason"], len(t.calls)), (4, "precondition_failed", 0))

    def test_prompts_match_sources(self):
        src = (ROOT / "experiments" / "gerede_paired_test.py").read_text(encoding="utf-8")
        base = [n.value.value for n in ast.walk(ast.parse(src))
                if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", None) == "BASE"][0]
        self.assertEqual(FREE["prompts"]["llm_baseline"], base)
        self.assertTrue(FREE["prompts"]["llm_candidate"].startswith(base))
        self.assertIn("method_audit is required and must itself be a JSON object", FREE["prompts"]["llm_candidate"])
        self.assertEqual(FREE["prompts"], PAID["prompts"])

    def test_dry_run_makes_no_call(self):
        code, s, t, _ = go(dry_run=True)
        self.assertEqual((code, len(t.calls), len(s["schedule"])), (0, 0, 200))
        closes = [pf.ts(x[2]) for x in s["schedule"]]
        self.assertEqual(closes, sorted(closes))

    def test_full_run_exactly_200_and_freeze_compatible(self):
        with tempfile.TemporaryDirectory() as d:
            code, s, t, log = go(out=d, transport=Transport(), clock=Clock())
            self.assertEqual(code, 0, s.get("stop_reason"))
            self.assertEqual((len(t.calls), s["requests"]), (200, 200))
            self.assertEqual(s["valid_forecasts"], {"llm_baseline": 100, "llm_candidate": 100})
            self.assertEqual((s["audit_failures"], s["cost_usd_reported"], s["submissions"]), (0, 0, 0))
            self.assertTrue(s.get("raw_manifest_sha256"))
            files = "".join(p.read_text(encoding="utf-8", errors="replace") for p in Path(d).rglob("*") if p.is_file())
            self.assertNotIn(FAKE_KEY, files + log)
            self.assertEqual({(c["model"]) for c in t.calls}, {FREE["model"]})
            pairs = {(r["question_id"], r["arm"]) for r in s["_results"]}
            self.assertEqual(len(pairs), 200)

    def test_no_retry_and_failures_count(self):
        def fn(i, body):
            if i % 10 == 0:
                raise TimeoutError("offline timeout")
            return 200, reply()
        code, s, t, _ = go(transport=Transport(fn))
        self.assertEqual((len(t.calls), s["requests"]), (200, 200))
        self.assertEqual(s["status_counts"].get("transport_error"), 20)
        self.assertEqual(code, 1)

    def test_prior_results_never_retried(self):
        selected, _ = fl.verify_plan(BATCH, FREE)
        prior = [{"question_id": c["question_id"], "arm": a, "attempted": True, "model": FREE["model"],
                  "plan_commitment_sha256": FREE["plan_commitment_sha256"]} for c in selected[:5] for a in fl.ARMS]
        code, s, t, _ = go(prior_results=prior)
        self.assertEqual((len(t.calls), s["request_cap_this_run"]), (190, 190))
        asked = {(c["messages"][1]["content"]) for c in t.calls}
        self.assertFalse(any(c["question_id"] in x for c in selected[:5] for x in asked))

    def test_closed_question_skipped(self):
        code, s, t, _ = go(clock=Clock("2026-12-18T04:55:00+00:00", step=0.0))
        self.assertIn("manifold:", s["missed_closed"][0])
        self.assertEqual(len(s["missed_closed"]), 1)
        self.assertEqual(len(t.calls), 198)

    def test_completed_after_close_invalid(self):
        clock = Clock("2026-12-18T04:53:00+00:00", step=0.0)

        def slow(i, body):  # the first request (question closing 04:59Z) completes 10 minutes later
            if i == 0:
                clock.t += timedelta(minutes=10)
            return 200, reply()
        code, s, t, _ = go(dict(FREE, max_parallel=1), clock=clock, transport=Transport(slow))
        late = [r for r in s["_results"] if r.get("status") == "completed_after_close"]
        self.assertEqual(len(late), 1)
        self.assertFalse(late[0]["forecast_valid"])
        self.assertEqual(late[0]["forecast"], 0.3)

    def test_safety_aborts(self):
        for name, data in (("cost", reply(cost=0.01)), ("nocost", json.dumps({"model": FREE["model"], "choices": []}).encode()),
                           ("model", reply(model="openai/gpt-4o"))):
            with self.subTest(name):
                code, s, t, _ = go(transport=Transport(lambda i, b, data=data: (200, data)))
                self.assertEqual(code, 2)
                self.assertEqual(len(t.calls), 1)
                self.assertEqual(s["stop_reason"], "safety_abort")

    def test_429_stops_launching(self):
        def fn(i, body):
            if i == 3:
                raise HTTP429()
            return 200, reply()
        code, s, t, _ = go(dict(FREE, max_parallel=1), transport=Transport(fn))
        self.assertEqual((code, len(t.calls), s["requests"]), (3, 4, 4))
        self.assertEqual(s["status_counts"]["not_attempted:http_429_rate_limited"], 196)

    def test_consecutive_failures_stop(self):
        code, s, t, _ = go(dict(FREE, max_parallel=1),
                           transport=Transport(lambda i, b: (_ for _ in ()).throw(ConnectionError("down"))))
        self.assertEqual((code, len(t.calls)), (3, FREE["max_consecutive_failures"]))

    def test_strict_audit_recorded_separately(self):
        code, s, t, _ = go(transport=Transport(lambda i, b: (200, reply(audit=False)) if "Methods under test" in
                                               b["messages"][0]["content"] else (200, reply())))
        self.assertEqual(s["valid_forecasts"], {"llm_baseline": 100, "llm_candidate": 100})
        self.assertEqual((s["audit_failures"], code), (100, 1))

    def test_paid_cost_cap_and_projection(self):
        self.assertLess(fl.projected_max_cost(PAID, fl.verify_plan(BATCH, PAID)[0]), 3.0)
        code, s, t, _ = go(dict(PAID, max_parallel=1),
                           transport=Transport(lambda i, b: (200, reply(cost=1.0, model=PAID["model"]))))
        self.assertEqual((code, len(t.calls)), (2, 3))
        self.assertEqual(s["abort"], "cumulative cost reached cap")
        code, s, t, _ = go(dict(PAID, max_tokens=10 ** 9))
        self.assertEqual((code, len(t.calls)), (4, 0))
        bad = dict(PAID, cost_cap_usd=5)
        self.assertEqual(go(bad)[0], 4)

    def test_paid_needs_explicit_allowlist(self):
        with self.assertRaises(mg.PaidModelBlocked):
            mg.assert_model_allowed("nvidia/nemotron-3.5-lightning")
        self.assertEqual(mg.assert_model_allowed("nvidia/nemotron-3.5-lightning", paid_allowlist=mg.PAID_MODEL_ALLOWLIST),
                         "nvidia/nemotron-3.5-lightning")
        with self.assertRaises(mg.PaidModelBlocked):
            mg.assert_model_allowed("openai/gpt-4o", paid_allowlist=frozenset({"openai/gpt-4o"}))
        body = json.dumps({"model": "nvidia/nemotron-3.5-lightning"})
        with self.assertRaises(mg.PaidModelBlocked):
            mg.check_outbound(fl.ENDPOINT, body, method="POST")

    def test_guard_has_no_search_or_data_hosts(self):
        for host in ("https://api.keenable.ai/x", "https://www.metaculus.com/api/", "https://api.github.com/"):
            with self.assertRaises(mg.PaidModelBlocked):
                mg.check_outbound(host, None, data_hosts=frozenset(), method="GET")
        out = subprocess.run([sys.executable, "-c", "import sys, praxis.run_freeze_llm; print(sorted(m for m in sys.modules "
                              "if 'keenable' in m or m.startswith('forecasting_tools')))"], cwd=ROOT,
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.stdout.strip(), "[]", out.stderr[-500:])
        import re
        code_text = (ROOT / "praxis" / "run_freeze_llm.py").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"(?m)^\s*(from|import)\s+\S*(keenable|forecasting_tools)", code_text))

    def test_plan_comment_check(self):
        line = FREE["plan_comment_line"]
        now = datetime(2026, 12, 15, tzinfo=timezone.utc)
        ok = [{"id": 1, "body": line, "created_at": "2026-12-14T13:00:00Z", "updated_at": "2026-12-14T13:00:00Z",
               "user": {"login": "boray10855010"}, "html_url": "u"}]
        self.assertEqual(fl.check_plan_comment(FREE, lambda u: ok, now)["comment_id"], 1)
        for rows in ([], [dict(ok[0], updated_at="2026-12-14T13:05:00Z")], [dict(ok[0], body=line + " x")],
                     [dict(ok[0], created_at="2026-12-16T00:00:00Z", updated_at="2026-12-16T00:00:00Z")]):
            with self.subTest(rows=rows), self.assertRaises(fl.PreconditionFailed):
                fl.check_plan_comment(FREE, lambda u, rows=rows: rows, now)
        code, s, t, _ = go(check_comment=True, fetch_json=lambda u: [])
        self.assertEqual((code, len(t.calls)), (4, 0))

    def test_parallel_cap_holds(self):
        code, s, t, _ = go(dict(FREE, max_parallel=6))
        self.assertEqual((code, len(t.calls), s["requests"]), (0, 200, 200))

    def test_plan_json_entry_validation(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(fl.main_from_plan({"id": "x", "mode": "freeze-batch-llm", "batch": "../etc",
                                                "run_config": "praxis/x.json"}), 4)
            self.assertEqual(fl.main_from_plan({"id": "x", "mode": "other", "batch": "praxis/a", "run_config": "praxis/b"}), 4)


if __name__ == "__main__":
    unittest.main()
