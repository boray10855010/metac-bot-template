"""Offline acceptance tests; all external clients replaced before import."""
import io
import json
import sys
import types
import unittest
from unittest.mock import patch, Mock
from contextlib import redirect_stdout

def stub(name, **attrs):
    m = types.ModuleType(name)
    m.__dict__.update(attrs)
    return m

with patch.dict(sys.modules, {
    "forecasting_tools": stub("forecasting_tools", MetaculusClient=Mock()),
    "integrations.keenable_searcher": stub("integrations.keenable_searcher", KeenableSearcher=Mock()),
    "experiments.gerede_paired_test": stub("experiments.gerede_paired_test", compact_snapshot=lambda x:x, BASE="baseline", PRACTICE_IDS=["1","2"]),
}):
    from praxis import run_experiment as runner
from praxis import benchmark

class Acceptance(unittest.TestCase):
    def response(self, content=None, cost=0, model=None, finish="stop"):
        return {"model":model or runner.MODEL,"usage":{"cost":cost},"choices":[{"finish_reason":finish,"message":{"content":content if content is not None else '{"forecast":0.7,"rationale":"test","method_audit":{}}'}}]}
    def arm(self, response):
        with patch.dict(runner.os.environ, {"OPENROUTER_API_KEY":"offline-placeholder"}, clear=True), patch.object(runner,"urlopen",return_value=io.StringIO(json.dumps(response))), redirect_stdout(io.StringIO()):
            runner.run_arm({"type":"binary","url":"offline"}, "fixture", "test", "candidate")
    def test_valid(self):
        self.arm(self.response())
    def test_safety(self):
        for r in [self.response(cost=None),self.response(cost=1),self.response(model="wrong")]:
            with self.subTest(r=r), self.assertRaises(runner.ExperimentSafetyError):
                self.arm(r)
    def test_invalid(self):
        for r in [self.response(finish="length"),self.response(content=""),self.response(content='{"forecast":0.1,"forecast":0.9,"rationale":"x","method_audit":{}}'),self.response(content='{} {}')]:
            with self.subTest(r=r), self.assertRaises(ValueError):
                self.arm(r)
    def test_missing_audit_retains_forecast(self):
        output=io.StringIO()
        response=self.response(content='{"forecast":0.7,"rationale":"test"}')
        with patch.dict(runner.os.environ, {"OPENROUTER_API_KEY":"offline-placeholder"}, clear=True), patch.object(runner,"urlopen",return_value=io.StringIO(json.dumps(response))), redirect_stdout(output):
            with self.assertRaisesRegex(ValueError,"missing method audit"):
                runner.run_arm({"type":"binary","url":"offline"}, "fixture", "test", "candidate")
        records=[json.loads(x) for x in output.getvalue().splitlines()]
        self.assertEqual(records[-1]["kind"],"result")
        self.assertEqual(records[-1]["result"]["forecast"],0.7)
        self.assertFalse(records[-1]["method_audit_valid"])
    def test_forecast_shapes(self):
        self.assertFalse(runner.valid_forecast({"type":"binary"},True))
        self.assertFalse(runner.valid_forecast({"type":"multiple","options":["a","b"]},{"a":.8,"b":.8}))
        self.assertFalse(runner.valid_forecast({"type":"numeric"},{"P10":6,"P20":5,"P40":4,"P60":3,"P80":2,"P90":1}))
    def test_main_mocked(self):
        class BinaryQuestion:
            question_text="fixture"
            resolution_criteria="fixture"
            fine_print=""
            background_info=""
            def __init__(self,i): self.page_url="https://example.invalid/questions/"+i
        client=Mock()
        client.get_all_open_questions_from_tournament.return_value=[BinaryQuestion(i) for i in runner.QIDS]
        search=Mock()
        search.get_formatted_results.return_value="fixture"
        output=io.StringIO()
        with patch.object(runner,"MetaculusClient",return_value=client), patch.object(runner,"KeenableSearcher",return_value=search), patch.dict(runner.os.environ,{"OPENROUTER_API_KEY":"offline-placeholder"},clear=True), patch.object(runner,"urlopen",side_effect=lambda *a,**k:io.StringIO(json.dumps(self.response()))) as calls, redirect_stdout(output):
            runner.main()
        self.assertEqual(calls.call_count,4)
        records=[json.loads(x) for x in output.getvalue().splitlines()]
        self.assertEqual(sum(x["kind"]=="result" for x in records),4)
        self.assertEqual(records[-1]["submissions"],0)
    def test_benchmark(self):
        row={"split":"holdout","id":"fixture","outcome":1,"evidence_max_at":"2020-01-01T00:00:00Z","forecast_at":"2020-01-02T00:00:00Z","resolved_at":"2020-01-03T00:00:00Z","source":"synthetic","event_group":"fixture","baseline":.5,"candidate":.8,"reference":.7}
        result=benchmark.evaluate([row])
        self.assertAlmostEqual(result["metrics"]["candidate"]["brier"],.04)
        self.assertFalse(result["historical_gate"])
        self.assertFalse(result["live_authorized"])
        with self.assertRaises(ValueError):
            benchmark.evaluate([dict(row,evidence_max_at=row["resolved_at"])])


class RetrospectiveBenchmark(unittest.TestCase):
    """Real resolved public-market dataset (offline; reads committed files only)."""
    @classmethod
    def setUpClass(cls):
        from pathlib import Path
        from praxis import run_scored_benchmark as rsb
        cls.rsb = rsb
        load = lambda path: [json.loads(x) for x in Path(path).read_text(encoding="utf-8").splitlines() if x.strip()]
        cls.raw = load(rsb.RAW)
        cls.rows = load(rsb.SCORED)
        cls.report = json.loads(Path(rsb.REPORT).read_text(encoding="utf-8"))
        cls.train = [r for r in cls.rows if r["split"] == "train"]
        cls.holdout = [r for r in cls.rows if r["split"] == "holdout"]
    def test_dataset_format(self):
        self.assertGreaterEqual(len(self.holdout), benchmark.MIN_TEST)
        self.assertGreaterEqual(len({r["event_group"] for r in self.holdout}), 30)
        self.assertEqual(len({r["id"] for r in self.rows}), len(self.rows))
        for r in self.rows:
            self.assertTrue(r["retrospective"])
            self.assertTrue(r["source"].startswith("https://manifold.markets/"))
            self.assertTrue(r["question"])
            self.assertIn(r["outcome"], (0, 1))
            self.assertIs(type(r["outcome"]), int)
            for k in ("baseline", "candidate", "reference"):
                self.assertTrue(benchmark.probability(r[k]), (r["id"], k))
    def test_no_temporal_leakage(self):
        ts = benchmark.timestamp
        for r in self.raw:
            self.assertTrue(ts(r["evidence_max_at"]) < ts(r["forecast_at"]) < ts(r["resolved_at"]), r["id"])
            self.assertTrue(ts(r["created_at"]) < ts(r["forecast_at"]), r["id"])
        self.assertLess(max(ts(r["resolved_at"]) for r in self.train), min(ts(r["forecast_at"]) for r in self.holdout))
    def test_candidate_fitted_on_train_only(self):
        train, holdout, model = self.rsb.build(self.raw)
        self.assertEqual([r["id"] for r in train + holdout], [r["id"] for r in self.rows])
        a, b = self.rsb.fit_recalibration([r for r in self.rows if r["split"] == "train"])
        self.assertAlmostEqual(a, model["a"], places=9)
        self.assertAlmostEqual(b, model["b"], places=9)
        poisoned = [dict(r, outcome=1 - r["outcome"]) if r["id"] in {h["id"] for h in holdout} else r for r in self.raw]
        _, _, model2 = self.rsb.build(poisoned)
        self.assertAlmostEqual(model["a"], model2["a"], places=12)
        self.assertAlmostEqual(model["b"], model2["b"], places=12)
    def test_benchmark_scores_reproduce_report(self):
        result = benchmark.evaluate(self.rows)
        self.assertTrue(self.rsb.close(result, self.report["benchmark"]))
        self.assertEqual(result["paired"], len(self.holdout))
        self.assertEqual(result["coverage"], 1.0)
        self.assertFalse(result["live_authorized"])
        self.assertEqual(self.report["model_requests"], 0)
        self.assertEqual(self.report["cost_usd"], 0)
        self.assertTrue(self.report["retrospective"])
        self.assertFalse(self.report["prospective_claim"])

if __name__=="__main__":
    unittest.main()
