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

def load_tests(loader, tests, pattern):
    """Also run praxis/freeze_acceptance.py (prospective freeze, model guard, power) in offline CI."""
    from praxis import freeze_acceptance
    tests.addTests(loader.loadTestsFromModule(freeze_acceptance))
    from praxis import test_llm_daily_subbatch
    tests.addTests(loader.loadTestsFromModule(test_llm_daily_subbatch))
    return tests

if __name__=="__main__":
    unittest.main()
