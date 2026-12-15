"""Offline acceptance tests; all external clients replaced before import."""
import io
import json
import sys
import types
import unittest
from unittest.mock import patch, Mock
from contextlib import redirect_stdout, redirect_stderr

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
    def setUp(self):
        # Use a fixed practice-plan fixture so tests do not depend on the live praxis/plan.json,
        # which is overwritten by other plan modes (e.g. freeze-batch-llm).
        import shutil, tempfile
        from pathlib import Path
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        here = Path(__file__).resolve().parent
        shutil.copy(here / "methods.json", Path(tmp.name) / "methods.json")
        shutil.copy(here / "test_fixtures" / "practice_plan.json", Path(tmp.name) / "plan.json")
        p = patch.object(runner, "ROOT", Path(tmp.name))
        p.start()
        self.addCleanup(p.stop)
    def response(self, content=None, cost=0, model=None, finish="stop"):
        return {"model":model or runner.MODEL,"usage":{"cost":cost},"choices":[{"finish_reason":finish,"message":{"content":content if content is not None else '{"forecast":0.7,"rationale":"test","method_audit":{"evidence_limitations":"sparse","counterargument":"base rate","unit_direction_check":"probability of YES","change_reason":"none"}}'}}]}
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
    FULL_AUDIT={"evidence_limitations":"sparse","counterargument":"base rate","unit_direction_check":"probability of YES","change_reason":"none"}
    def test_dict_audit_valid(self):
        result=self.check_audit(json.dumps({"forecast":0.7,"rationale":"test","method_audit":self.FULL_AUDIT}),"object",True,True)
        self.assertEqual(result["method_audit_normalized"],self.FULL_AUDIT)
        self.assertEqual(result["method_audit_missing_fields"],[])
        self.assertEqual(result["method_audit_empty_fields"],[])
        self.assertEqual(result["method_audit_wrong_type_fields"],[])
        self.assertEqual(result["method_audit_completeness"],"complete")
        self.assertTrue(result["method_audit_format_valid"])
        self.assertTrue(result["method_audit_schema_valid"])
        self.assertIsNone(result["method_audit_semantic_verified"],"semantic truth is never claimed")
        self.assertNotIn("method_audit_issue",result)
    def check_incomplete(self, audit, missing, empty, wrong):
        result=self.check_audit(json.dumps({"forecast":0.7,"rationale":"test","method_audit":audit}),"object",False,True)
        self.assertTrue(result["method_audit_format_valid"],"format (object) recorded separately from completeness")
        self.assertFalse(result["method_audit_schema_valid"])
        self.assertEqual(result["method_audit_completeness"],"incomplete")
        self.assertEqual(result["method_audit_missing_fields"],missing)
        self.assertEqual(result["method_audit_empty_fields"],empty)
        self.assertEqual(result["method_audit_wrong_type_fields"],wrong)
        self.assertIsNone(result["method_audit_semantic_verified"])
        self.assertIn("incomplete object",result["method_audit_issue"])
        self.assertEqual(result["result"]["method_audit"],audit,"raw audit logged unchanged")
        return result
    ALL=["evidence_limitations","counterargument","unit_direction_check","change_reason"]
    def test_empty_object_fails_schema(self):
        self.check_incomplete({},self.ALL,[],[])
    def test_all_null_fields_fail_schema(self):
        self.check_incomplete({f:None for f in self.ALL},[],self.ALL,[])
    def test_all_blank_fields_fail_schema(self):
        for blank in ["","   ","\n\t "]:
            with self.subTest(blank=blank):
                self.check_incomplete({f:blank for f in self.ALL},[],self.ALL,[])
    def test_partial_fields_fail_schema(self):
        self.check_incomplete({"evidence_limitations":"none"},["counterargument","unit_direction_check","change_reason"],[],[])
        self.check_incomplete(dict(self.FULL_AUDIT,change_reason=" "),[],["change_reason"],[])
    def test_non_string_field_values_fail_schema(self):
        for bad in [1,0.5,True,False,["x"],{"a":"b"},[]]:
            with self.subTest(bad=bad):
                self.check_incomplete(dict(self.FULL_AUDIT,counterargument=bad),[],[],["counterargument"])
    def test_complete_object_with_extra_fields_passes(self):
        result=self.check_audit(json.dumps({"forecast":0.7,"rationale":"test","method_audit":dict(self.FULL_AUDIT,extra=1)}),"object",True,True)
        self.assertEqual(result["method_audit_completeness"],"complete")
    def test_json_string_object_completeness_informational(self):
        result=self.check_audit(json.dumps({"forecast":0.7,"rationale":"test","method_audit":json.dumps(self.FULL_AUDIT)}),"json_string_object",False,True)
        self.assertFalse(result["method_audit_format_valid"])
        self.assertEqual(result["method_audit_completeness"],"complete")
        self.assertFalse(result["method_audit_schema_valid"],"complete decoded string is still format-invalid")
    def test_non_object_completeness_na(self):
        for value in [None,"text",[],3]:
            with self.subTest(value=value):
                rec=runner.evaluate_method_audit({"method_audit":value})
                self.assertEqual(rec["method_audit_completeness"],"n/a")
                self.assertIsNone(rec["method_audit_missing_fields"])
                self.assertFalse(rec["method_audit_schema_valid"])
                self.assertIsNone(rec["method_audit_semantic_verified"])
    def test_json_string_object_invalid_but_normalized(self):
        inner=json.dumps(self.FULL_AUDIT)
        for audit in [inner,"```json\n"+inner+"\n```"]:
            with self.subTest(audit=audit):
                result=self.check_audit(json.dumps({"forecast":0.7,"rationale":"test","method_audit":audit}),"json_string_object",False,True)
                self.assertEqual(result["method_audit_normalized"],self.FULL_AUDIT)
                self.assertIn("wrong type: str (JSON-encoded object), expected object",result["method_audit_issue"])
                self.assertNotIn("missing",result["method_audit_issue"])
                self.assertEqual(result["result"]["method_audit"],audit,"raw result must be logged unchanged")
    def test_plain_text_audit_invalid_wrong_type(self):
        text="Evidence limitations: sparse. Counterargument: none. No change from baseline."
        result=self.check_audit(json.dumps({"forecast":0.7,"rationale":"test","method_audit":text}),"wrong_type",False,False)
        self.assertEqual(result["method_audit_normalized"],{"raw_text":text,"format":"string"})
        self.assertIn("wrong type: str, expected object",result["method_audit_issue"])
        self.assertNotIn("missing",result["method_audit_issue"])
    def test_missing_audit_invalid_retains_forecast(self):
        for content in ['{"forecast":0.7,"rationale":"test"}','{"forecast":0.7,"rationale":"test","method_audit":null}','{"forecast":0.7,"rationale":"test","method_audit":"   "}']:
            with self.subTest(content=content):
                result=self.check_audit(content,"missing",False,False)
                self.assertIn("missing",result["method_audit_issue"])
                self.assertNotIn("wrong type",result["method_audit_issue"])
    def test_wrong_type_audit_distinguished_from_missing(self):
        for audit, label in [(["a"],"list"),([],"list"),(3,"int"),(2.5,"float"),(True,"bool"),(False,"bool"),("[1, 2]","str (JSON-encoded list)")]:
            with self.subTest(audit=audit):
                result=self.check_audit(json.dumps({"forecast":0.7,"rationale":"test","method_audit":audit}),"wrong_type",False,False)
                self.assertIn("wrong type: "+label,result["method_audit_issue"])
                self.assertNotIn("missing",result["method_audit_issue"])
    def test_only_dict_is_valid(self):
        for value in [None,"",'{"a":1}',"text",[],[{}],0,1.0,True]:
            with self.subTest(value=value):
                self.assertFalse(runner.evaluate_method_audit({"method_audit":value})["method_audit_valid"])
        self.assertFalse(runner.evaluate_method_audit({})["method_audit_valid"])
        # GPT-013 counterexamples: object format alone is not schema validity.
        for obj in [{},{f:None for f in runner.AUDIT_FIELDS},{f:"" for f in runner.AUDIT_FIELDS},{f:"  " for f in runner.AUDIT_FIELDS}]:
            with self.subTest(obj=obj):
                rec=runner.evaluate_method_audit({"method_audit":obj})
                self.assertTrue(rec["method_audit_format_valid"])
                self.assertEqual(rec["method_audit_status"],"object")
                self.assertFalse(rec["method_audit_schema_valid"])
                self.assertFalse(rec["method_audit_valid"])
        self.assertTrue(runner.evaluate_method_audit({"method_audit":dict(self.FULL_AUDIT)})["method_audit_valid"])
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
    def main_with_audits(self, audits):
        audits=iter(audits)
        self.candidate_prompts=[]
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
        stderr=io.StringIO()
        with redirect_stderr(stderr):
            records, calls, exit_code = self.run_main_mocked(responder)
        return records, calls, exit_code, stderr.getvalue()
    def test_main_any_audit_failure_exits_nonzero_forecasts_retained(self):
        cases=[(["Evidence limitations: sparse.", None],{"wrong_type":1,"missing":1},2),
               ([json.dumps(self.FULL_AUDIT), self.FULL_AUDIT],{"json_string_object":1,"object":1},1),
               ([self.FULL_AUDIT, ["a"]],{"object":1,"wrong_type":1},1)]
        for audits, counts, n_fail in cases:
            with self.subTest(audits=audits):
                records, calls, exit_code, err = self.main_with_audits(audits)
                self.assertEqual(exit_code,1)
                self.assertEqual(calls.call_count,4,"request cap 4, no retries")
                self.assertEqual(sum(x["kind"]=="result" for x in records),4,"all valid forecasts retained")
                self.assertTrue(all(x["forecast_valid"] for x in records if x["kind"]=="result"))
                self.assertEqual(sum(x["kind"]=="failure" for x in records),0)
                self.assertEqual(sum(x["kind"]=="audit_failure" for x in records),n_fail)
                summary=records[-1]
                self.assertEqual(summary["kind"],"summary")
                self.assertEqual(summary["failures"],0,"audit failures are not forecast failures")
                self.assertEqual(summary["audit_failures"],n_fail)
                self.assertEqual(summary["candidate_audit_status_counts"],counts)
                self.assertEqual(summary["submissions"],0)
                self.assertIn("method_audit value(s) failed the schema gate",err)
    def test_main_incomplete_objects_exit_nonzero_forecasts_retained(self):
        cases=[([{}, {}],{"incomplete":2}),
               ([{f:None for f in self.ALL}, self.FULL_AUDIT],{"incomplete":1,"complete":1}),
               ([self.FULL_AUDIT, {f:" " for f in self.ALL}],{"complete":1,"incomplete":1}),
               ([dict(self.FULL_AUDIT,change_reason=7), self.FULL_AUDIT],{"incomplete":1,"complete":1})]
        for audits, comp in cases:
            with self.subTest(audits=audits):
                records, calls, exit_code, err = self.main_with_audits(audits)
                n_fail=comp.get("incomplete",0)
                self.assertEqual(exit_code,1)
                self.assertEqual(calls.call_count,4)
                self.assertEqual(sum(x["kind"]=="result" for x in records),4,"forecasts retained")
                self.assertEqual(sum(x["kind"]=="failure" for x in records),0)
                fails=[x for x in records if x["kind"]=="audit_failure"]
                self.assertEqual(len(fails),n_fail)
                self.assertTrue(all(f["method_audit_status"]=="object" and f["method_audit_completeness"]=="incomplete" for f in fails))
                summary=records[-1]
                self.assertEqual(summary["failures"],0)
                self.assertEqual(summary["audit_failures"],n_fail)
                self.assertEqual(summary["candidate_audit_status_counts"],{"object":2})
                self.assertEqual(summary["candidate_audit_completeness_counts"],comp)
                self.assertIsNone(summary["method_audit_semantic_verified"])
                self.assertIn("failed the schema gate",err)
    def test_main_all_dict_audits_exit_zero(self):
        records, calls, exit_code, err = self.main_with_audits([self.FULL_AUDIT, self.FULL_AUDIT])
        self.assertIsNone(exit_code)
        self.assertEqual(calls.call_count,4)
        self.assertEqual(sum(x["kind"]=="result" for x in records),4)
        summary=records[-1]
        self.assertEqual((summary["failures"],summary["audit_failures"]),(0,0))
        self.assertEqual(summary["candidate_audit_status_counts"],{"object":2})
        self.assertEqual(summary["candidate_audit_completeness_counts"],{"complete":2})
        self.assertEqual(err,"")
        self.assertEqual(len(self.candidate_prompts),2)
        for prompt in self.candidate_prompts:
            self.assertIn("method_audit is required and must itself be a JSON object",prompt)
            for field in runner.AUDIT_FIELDS:
                self.assertIn(field,prompt)
            self.assertIn("time-to-resolution",prompt)
            self.assertIn("resolution criteria",prompt)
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
    from praxis import test_freeze_llm
    tests.addTests(loader.loadTestsFromModule(test_freeze_llm))
    from praxis import test_live_gate
    tests.addTests(loader.loadTestsFromModule(test_live_gate))
    from praxis import test_freeze_llm_scoring
    tests.addTests(loader.loadTestsFromModule(test_freeze_llm_scoring))
    return tests

if __name__=="__main__":
    unittest.main()
