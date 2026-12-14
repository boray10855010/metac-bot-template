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
    def audit_run(self, content, arm="candidate"):
        """Run one mocked arm offline; return (records, exception or None)."""
        output=io.StringIO()
        response=self.response(content=content)
        error=None
        with patch.dict(runner.os.environ, {"OPENROUTER_API_KEY":"offline-placeholder"}, clear=True), patch.object(runner,"urlopen",return_value=io.StringIO(json.dumps(response))), redirect_stdout(output):
            try:
                runner.run_arm({"type":"binary","url":"offline"}, "fixture", "test", arm)
            except Exception as exc:
                error=exc
        return [json.loads(x) for x in output.getvalue().splitlines()], error
    def check_audit(self, content, status, valid, structured):
        records, error = self.audit_run(content)
        self.assertIsNone(error, "audit problems must not fail a valid forecast")
        result=records[-1]
        self.assertEqual(result["kind"],"result")
        self.assertEqual(result["result"]["forecast"],0.7)
        self.assertTrue(result["forecast_valid"])
        self.assertEqual(result["method_audit_status"],status)
        self.assertEqual(result["method_audit_valid"],valid)
        self.assertEqual(result["method_audit_structured"],structured)
        return result
    def test_dict_audit(self):
        result=self.check_audit('{"forecast":0.7,"rationale":"test","method_audit":{"limitations":"none"}}',"object",True,True)
        self.assertEqual(result["method_audit_normalized"],{"limitations":"none"})
        self.assertNotIn("method_audit_issue",result)
    def test_json_string_audit(self):
        inner=json.dumps({"limitations":"sparse","change":"none"})
        result=self.check_audit(json.dumps({"forecast":0.7,"rationale":"test","method_audit":inner}),"json_string_object",True,True)
        self.assertEqual(result["method_audit_normalized"],{"limitations":"sparse","change":"none"})
    def test_plain_text_audit(self):
        text="Evidence limitations: sparse. Counterargument: none. No change from baseline."
        result=self.check_audit(json.dumps({"forecast":0.7,"rationale":"test","method_audit":text}),"string",True,False)
        self.assertEqual(result["method_audit_normalized"],{"raw_text":text,"format":"string"})
        self.assertIn("unstructured text",result["method_audit_issue"])
        self.assertNotIn("missing",result["method_audit_issue"])
    def test_missing_audit_retains_forecast(self):
        for content in ['{"forecast":0.7,"rationale":"test"}','{"forecast":0.7,"rationale":"test","method_audit":null}','{"forecast":0.7,"rationale":"test","method_audit":"   "}']:
            with self.subTest(content=content):
                result=self.check_audit(content,"missing",False,False)
                self.assertIn("missing",result["method_audit_issue"])
    def test_wrong_type_audit_distinguished_from_missing(self):
        for audit, label in [(["a"],"list"),(3,"int"),(True,"bool"),("[1, 2]","JSON string decoding to list")]:
            with self.subTest(audit=audit):
                result=self.check_audit(json.dumps({"forecast":0.7,"rationale":"test","method_audit":audit}),"wrong_type",False,False)
                self.assertIn("wrong type: "+label,result["method_audit_issue"])
                self.assertNotIn("missing",result["method_audit_issue"])
    def test_invalid_forecast_still_fails_with_text_audit(self):
        records, error = self.audit_run('{"forecast":1.7,"rationale":"test","method_audit":"text"}')
        self.assertIsInstance(error,ValueError)
        self.assertFalse(any(r["kind"]=="result" for r in records))
    def test_baseline_audit_not_required(self):
        records, error = self.audit_run('{"forecast":0.7,"rationale":"test"}', arm="baseline")
        self.assertIsNone(error)
        self.assertEqual(records[-1]["method_audit_status"],"not_required")
    def run_main_mocked(self, responder):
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
        exit_code=None
        with patch.object(runner,"MetaculusClient",return_value=client), patch.object(runner,"KeenableSearcher",return_value=search), patch.dict(runner.os.environ,{"OPENROUTER_API_KEY":"offline-placeholder"},clear=True), patch.object(runner,"urlopen",side_effect=responder) as calls, redirect_stdout(output):
            try:
                runner.main()
            except SystemExit as exc:
                exit_code=exc.code
        return [json.loads(x) for x in output.getvalue().splitlines()], calls, exit_code
    def test_main_text_and_missing_audit_exit_zero_no_retry(self):
        audits=iter(["Evidence limitations: sparse.", None])
        def responder(request,*a,**k):
            payload=json.loads(request.data.decode())
            system=payload["messages"][0]["content"]
            body={"forecast":0.7,"rationale":"test"}
            if "method_audit" in system:
                audit=next(audits)
                if audit is not None:
                    body["method_audit"]=audit
                self.candidate_prompts.append(system)
            return io.StringIO(json.dumps(self.response(content=json.dumps(body))))
        self.candidate_prompts=[]
        records, calls, exit_code = self.run_main_mocked(responder)
        self.assertIsNone(exit_code)
        self.assertEqual(calls.call_count,4)
        self.assertEqual(sum(x["kind"]=="result" for x in records),4)
        self.assertEqual(sum(x["kind"]=="failure" for x in records),0)
        self.assertEqual(records[-1]["failures"],0)
        self.assertEqual(records[-1]["candidate_audit_status_counts"],{"string":1,"missing":1})
        self.assertEqual(records[-1]["submissions"],0)
        self.assertEqual(len(self.candidate_prompts),2)
        for prompt in self.candidate_prompts:
            self.assertIn("method_audit must itself be a JSON object",prompt)
    def test_main_invalid_forecast_still_exits_nonzero(self):
        def responder(request,*a,**k):
            return io.StringIO(json.dumps(self.response(content='{"forecast":5,"rationale":"test","method_audit":"text"}')))
        records, calls, exit_code = self.run_main_mocked(responder)
        self.assertEqual(exit_code,1)
        self.assertEqual(calls.call_count,4)
        self.assertEqual(records[-1]["failures"],4)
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
    return tests

if __name__=="__main__":
    unittest.main()
