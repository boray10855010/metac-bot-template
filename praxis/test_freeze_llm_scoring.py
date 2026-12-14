"""Offline tests (GROK-019, replies GPT-014): LLM-arm scoring with fixtures and the freeze-batch rerun guard.

No network, no model call: urlopen is patched to fail, transports are mocks, outcomes are fixtures."""
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from praxis import run_freeze_llm as fl
from praxis import score_freeze_batch as sfb

ROOT = Path(__file__).resolve().parent.parent
BATCH = ROOT / "praxis" / "freeze_batch_001"
RESULTS = BATCH / "llm_run_001" / "results.jsonl"
FREE = json.loads((BATCH / "llm_run_free.json").read_text(encoding="utf-8"))
PLAN_SHA = FREE["plan_commitment_sha256"]
FAKE_KEY = "sk-or-v1-" + "b" * 48


def no_network(*a, **k):
    raise AssertionError("network access attempted in an offline test")


def res(q, arm, p, at, valid=True):
    return {"question_id": q, "arm": arm, "attempted": True, "forecast": p, "forecast_valid": valid, "completed_at": at,
            "plan_commitment_sha256": PLAN_SHA, "model": FREE["model"]}


def fixture_results():
    rows = []
    spec = {  # q: (baseline p, baseline completed, candidate p, candidate completed)
        "manifold:a": (0.2, "2026-12-14T13:00:00Z", 0.4, "2026-12-14T13:10:00Z"),
        "manifold:b": (0.9, "2026-12-14T13:20:00Z", 0.7, "2026-12-14T13:05:00Z"),
        "manifold:c": (0.5, "2026-12-14T13:00:00Z", 0.5, "2026-12-14T13:30:00Z"),  # resolves between the two arms
        "manifold:d": (0.3, "2026-12-14T13:00:00Z", 0.3, "2026-12-14T13:00:00Z"),  # CANCEL
        "manifold:e": (0.3, "2026-12-14T13:00:00Z", 0.6, "2026-12-14T13:00:00Z"),  # MKT
        "manifold:f": (0.3, "2026-12-14T13:00:00Z", 0.6, "2026-12-14T13:00:00Z"),  # unresolved (closeTime past)
        "manifold:g": (0.3, "2026-12-14T13:00:00Z", 0.6, "2026-12-14T13:00:00Z"),  # publicly known before
        "manifold:h": (0.3, "2026-12-14T13:00:00Z", 0.6, "2026-12-14T13:00:00Z"),  # YES but no resolutionTime
    }
    for q, (pb, tb, pc, tc) in spec.items():
        rows += [res(q, "llm_baseline", pb, tb), res(q, "llm_candidate", pc, tc)]
    rows += [res("manifold:x", "llm_baseline", None, "2026-12-14T13:00:00Z", valid=False),
             res("manifold:x", "llm_candidate", 0.8, "2026-12-14T13:00:00Z")]
    return rows


OUTCOMES = {
    "manifold:a": {"isResolved": True, "resolution": "YES", "resolutionTime": "2026-12-20T00:00:00Z"},
    "manifold:b": {"isResolved": True, "resolution": "NO", "resolutionTime": "2026-12-14T13:20:00.001Z"},
    "manifold:c": {"isResolved": True, "resolution": "YES", "resolutionTime": "2026-12-14T13:15:00Z"},
    "manifold:d": {"isResolved": True, "resolution": "CANCEL", "resolutionTime": "2026-12-20T00:00:00Z"},
    "manifold:e": {"isResolved": True, "resolution": "MKT", "resolutionTime": "2026-12-20T00:00:00Z"},
    "manifold:f": {"isResolved": False, "resolution": None, "closeTime": "2026-12-15T00:00:00Z", "probability": 0.99},
    "manifold:g": {"isResolved": True, "resolution": "NO", "resolutionTime": "2026-12-20T00:00:00Z",
                   "publicly_known_at": "2026-12-14T12:00:00Z"},
    "manifold:h": {"isResolved": True, "resolution": "YES", "resolutionTime": None},
    "manifold:x": {"isResolved": True, "resolution": "YES", "resolutionTime": "2026-12-20T00:00:00Z"},
}


@patch("praxis.score_freeze_batch.urlopen", no_network)
class LLMScoring(unittest.TestCase):
    def test_archived_results_pairing(self):
        pairs, counts = sfb.llm_pairs(sfb.load_llm_results(RESULTS))
        self.assertEqual((counts["questions"], counts["valid_pairs"], counts["excluded_invalid_arm"]), (100, 99, 1))
        self.assertEqual(counts["excluded_invalid_arm_ids"], ["manifold:lcdgudvsfw"])
        rows = {(r["question_id"], r["arm"]): r for r in sfb.load_llm_results(RESULTS)}
        for p in pairs:
            ats = [rows[(p["id"], a)]["completed_at"] for a in sfb.LLM_ARMS]
            self.assertEqual(p["bound"], max(ats))
            self.assertEqual(p["p"]["llm_candidate"], rows[(p["id"], "llm_candidate")]["forecast"])
        self.assertEqual(sum(p["p"]["llm_baseline"] == p["p"]["llm_candidate"] for p in pairs), 22)
        mad = sum(abs(p["p"]["llm_candidate"] - p["p"]["llm_baseline"]) for p in pairs) / len(pairs)
        md = sum(p["p"]["llm_candidate"] - p["p"]["llm_baseline"] for p in pairs) / len(pairs)
        self.assertAlmostEqual(mad, 0.09246465, places=8)
        self.assertAlmostEqual(md, -0.02147475, places=8)

    def test_bound_is_later_completed_at(self):
        pairs, _ = sfb.llm_pairs(fixture_results())
        by = {p["id"]: p for p in pairs}
        self.assertEqual(by["manifold:a"]["bound"], "2026-12-14T13:10:00Z")
        self.assertEqual(by["manifold:b"]["bound"], "2026-12-14T13:20:00Z")
        self.assertNotIn("manifold:x", by)

    def test_fixture_scoring_counts_and_brier(self):
        pairs, counts = sfb.llm_pairs(fixture_results())
        self.assertEqual(counts["valid_pairs"], 8)
        rep = sfb.score_llm(pairs, OUTCOMES, allow_interim=True)
        self.assertEqual(rep["excluded"], {"resolved before forecast": 1, "resolution CANCEL": 1, "resolution MKT": 1,
                                           "unresolved": 1, "publicly known before forecast": 1,
                                           "resolution time missing": 1})
        self.assertEqual(rep["scored"], 2)
        self.assertEqual(rep["status"], "interim_not_final")
        # a: y=1 b .2 c .4 ; b: y=0 b .9 c .7
        self.assertAlmostEqual(rep["brier"]["llm_baseline"], (0.64 + 0.81) / 2)
        self.assertAlmostEqual(rep["brier"]["llm_candidate"], (0.36 + 0.49) / 2)
        self.assertAlmostEqual(rep["paired"]["mean_d"], ((0.64 - 0.36) + (0.81 - 0.49)) / 2)
        self.assertEqual((rep["paired"]["candidate_better"], rep["paired"]["baseline_better"]), (2, 0))

    def test_resolution_between_arms_excluded(self):
        pairs, _ = sfb.llm_pairs(fixture_results())
        c = next(p for p in pairs if p["id"] == "manifold:c")
        self.assertEqual(sfb.llm_status(c, OUTCOMES["manifold:c"]), "resolved before forecast")
        self.assertEqual(sfb.llm_status(c, dict(OUTCOMES["manifold:c"], resolutionTime=c["bound"])),
                         "resolved before forecast")

    def test_never_imputes(self):
        pairs, _ = sfb.llm_pairs(fixture_results())
        f = next(p for p in pairs if p["id"] == "manifold:f")
        self.assertEqual(sfb.llm_status(f, OUTCOMES["manifold:f"]), "unresolved")
        self.assertEqual(sfb.llm_status(f, None), "unresolved")
        self.assertEqual(sfb.llm_status(f, {"isResolved": True, "resolution": "YES"}), "resolution time missing")

    def test_counts_only_below_threshold(self):
        pairs, _ = sfb.llm_pairs(fixture_results())
        rep = sfb.score_llm(pairs, OUTCOMES)
        self.assertEqual(rep["status"], "counts_only")
        self.assertNotIn("brier", rep)
        self.assertEqual(sfb.score_llm(pairs, {})["status"], "nothing_scored")
        allres = {p["id"]: {"isResolved": True, "resolution": "NO", "resolutionTime": "2026-12-30T00:00:00Z"} for p in pairs}
        self.assertEqual(sfb.score_llm(pairs, allres)["status"], "final")

    def test_same_scored_set_and_market_reference(self):
        pairs, _ = sfb.llm_pairs(fixture_results())
        recs = [{"question_id": "manifold:a", "arms": {"market_raw": 0.5}, "event_group": "g1"},
                {"question_id": "manifold:b", "arms": {"market_raw": 0.5}, "event_group": "g1"}]
        rep = sfb.score_llm(pairs, OUTCOMES, recs, allow_interim=True)
        self.assertAlmostEqual(rep["brier"]["market_raw_same_rows"], 0.25)
        self.assertEqual(rep["paired"]["n"], rep["scored"])
        self.assertEqual(rep["paired"]["cluster_ci_event_group"]["clusters"], 1)

    def test_duplicate_rows_fail(self):
        rows = fixture_results()
        with self.assertRaises(SystemExit):
            sfb.llm_pairs(rows + [rows[0]])

    def test_fetch_uses_injected_opener_for_paired_only(self):
        seen = []

        def opener(url):
            seen.append(url)
            return {"isResolved": False, "resolution": None, "closeTime": 1797000000000}
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "r.jsonl"
            p.write_text("".join(json.dumps(r) + "\n" for r in fixture_results()), encoding="utf-8")
            with patch("praxis.score_freeze_batch.time.sleep", lambda s: None), redirect_stdout(io.StringIO()):
                out = sfb.fetch_llm_outcomes(p, Path(t) / "o.json", opener=opener)
        self.assertEqual(len(seen), 8)
        self.assertFalse(any("/x" in u for u in seen))
        self.assertTrue(all(not v["isResolved"] for v in out.values()))

    def test_cli_score_llm_on_archive_offline(self):
        with tempfile.TemporaryDirectory() as t:
            o = Path(t) / "o.json"
            o.write_text("{}", encoding="utf-8")
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(sfb.main(["score-llm", str(BATCH), str(RESULTS), str(o), "--report", str(Path(t) / "r.json")]), 0)
            rep = json.loads((Path(t) / "r.json").read_text(encoding="utf-8"))
        self.assertEqual((rep["valid_pairs"], rep["scored"], rep["excluded"]), (99, 0, {"unresolved": 99}))
        self.assertEqual(rep["status"], "nothing_scored")


class RerunGuard(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def ledger(self, runs, schema=fl.EXECUTED_SCHEMA):
        p = self.tmp / "ledger.json"
        p.write_text(json.dumps({"schema": schema, "runs": runs}), encoding="utf-8")
        return p

    def archive(self, plan_sha=PLAN_SHA):
        d = self.tmp / "batch" / "llm_run_001"
        d.mkdir(parents=True)
        (d / "results.jsonl").write_text(json.dumps({"plan_commitment_sha256": plan_sha, "attempted": True,
                                                     "run_id": "9"}) + "\n", encoding="utf-8")

    def test_never_executed_passes(self):
        (self.tmp / "batch").mkdir()
        self.assertEqual(fl.rerun_guard(FREE, self.tmp / "batch", self.tmp / "missing.json"), [])

    def test_ledger_refuses(self):
        (self.tmp / "batch").mkdir()
        led = self.ledger([{"plan_commitment_sha256": PLAN_SHA, "run_id": "1"}])
        with self.assertRaises(fl.PreconditionFailed):
            fl.rerun_guard(FREE, self.tmp / "batch", led)
        with self.assertRaises(fl.PreconditionFailed):
            fl.rerun_guard(FREE, self.tmp / "batch", led, allow_rerun_sha="0" * 64)
        self.assertEqual(len(fl.rerun_guard(FREE, self.tmp / "batch", led, allow_rerun_sha=PLAN_SHA)), 1)

    def test_archive_refuses_without_ledger(self):
        self.archive()
        with self.assertRaises(fl.PreconditionFailed):
            fl.rerun_guard(FREE, self.tmp / "batch", self.tmp / "missing.json")

    def test_other_plan_hash_not_counted(self):
        self.archive(plan_sha="f" * 64)
        led = self.ledger([{"plan_commitment_sha256": "e" * 64}])
        self.assertEqual(fl.rerun_guard(FREE, self.tmp / "batch", led), [])

    def test_corrupt_ledger_fails_closed(self):
        (self.tmp / "batch").mkdir()
        bad = self.tmp / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        with self.assertRaises(fl.PreconditionFailed):
            fl.rerun_guard(FREE, self.tmp / "batch", bad)
        with self.assertRaises(fl.PreconditionFailed):
            fl.rerun_guard(FREE, self.tmp / "batch", self.ledger([], schema="other"))

    def test_repo_ledger_lists_run_49295896815(self):
        led = json.loads((ROOT / fl.EXECUTED_LEDGER).read_text(encoding="utf-8"))
        self.assertEqual(led["schema"], fl.EXECUTED_SCHEMA)
        self.assertIn(PLAN_SHA, {r["plan_commitment_sha256"] for r in led["runs"]})
        self.assertIn("49295896815", {r["run_id"] for r in led["runs"]})

    def plan(self, **kw):
        p = {"id": "2026-12-14-freeze-batch-001-llm-free", "mode": "freeze-batch-llm", "batch": "praxis/freeze_batch_001",
             "run_config": "praxis/freeze_batch_001/llm_run_free.json", "prior_results": []}
        p.update(kw)
        return p

    def run_plan(self, plan, root=None, env=None):
        buf = io.StringIO()
        calls = []

        def transport_factory(*a, **k):
            def t(data):
                calls.append(data)
                raise AssertionError("model transport called")
            return t
        with patch.dict(os.environ, env if env is not None else {"OPENROUTER_API_KEY": FAKE_KEY}, clear=False), \
                patch.object(fl, "github_fetch_json", no_network), patch.object(fl, "make_transport", transport_factory), \
                patch.object(fl, "check_plan_comment", lambda *a, **k: {"comment_id": 1}), redirect_stdout(buf):
            code = fl.main_from_plan(plan, root=root)
        return code, buf.getvalue(), calls

    def test_main_from_plan_refuses_current_batch_plan(self):
        """The live main plan.json shape (mode freeze-batch-llm, prior_results []) must not dispatch any request."""
        code, out, calls = self.run_plan(self.plan())
        self.assertEqual(code, 4)
        self.assertIn("rerun refused", out)
        self.assertEqual(calls, [])
        self.assertNotIn(FAKE_KEY, out)

    def test_paid_config_same_plan_also_refused(self):
        code, out, calls = self.run_plan(self.plan(run_config="praxis/freeze_batch_001/llm_run_paid.json"))
        self.assertEqual((code, calls), (4, []))
        self.assertIn("rerun refused", out)

    def test_override_still_never_retries_archived_pairs(self):
        """Even with the explicit override, archived attempted pairs are loaded as prior results: 0 requests."""
        root = self.tmp / "root"
        (root / "praxis").mkdir(parents=True)
        (root / "praxis" / "freeze_batch_001").symlink_to(BATCH, target_is_directory=True)
        code, out, calls = self.run_plan(self.plan(allow_rerun_plan_sha256=PLAN_SHA), root=root)
        self.assertEqual(code, 3)
        self.assertIn("cap_exhausted_by_prior_runs", out)
        self.assertIn("rerun_override", out)
        self.assertEqual(calls, [])

    def test_guard_runs_before_api_key_check(self):
        code, out, calls = self.run_plan(self.plan(), env={"OPENROUTER_API_KEY": ""})
        self.assertEqual(code, 4)
        self.assertIn("rerun refused", out)
        self.assertNotIn("OPENROUTER_API_KEY not set", out)


if __name__ == "__main__":
    unittest.main()
