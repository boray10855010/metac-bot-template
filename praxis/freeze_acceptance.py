"""Offline acceptance tests for prospective freeze, free-model guard and power analysis.

Loaded by praxis/test_acceptance.py (load_tests) so the existing offline CI command
"python -m unittest -v praxis.test_acceptance" runs them without a workflow change.
The file name does not match test_*.py, so discover does not run them twice.
"""
import io
import json
import socket
import sys
import tempfile
import types
import unittest
import urllib.request
from unittest.mock import Mock, patch
from contextlib import redirect_stdout

from praxis import benchmark, model_guard, power_analysis as pa, prospective_freeze as pf

CONFIG = {"freeze_id": "2026-12-14-pilot", "llm_subsample_seed": 20261214, "llm_k": 3,
          "calibrator": {"version": "pr1-logistic-train-only", "a": 0.1, "b": 1.2}}


def candidate(i, **kw):
    c = {"question_id": "q%02d" % i, "source": "manifold", "url": "https://example.invalid/%d" % i,
         "title": "Will event number %d happen before deadline?" % i, "question_type": "binary",
         "created_at": "2026-12-01T00:00:00Z", "scheduled_close_at": "2027-01-31T00:00:00Z",
         "forecast_at": "2026-12-14T01:00:00Z", "evidence_max_at": "2026-12-14T00:30:00Z",
         "market_prob": round(0.05 + 0.04 * i, 3), "snapshot": {"bets": i}, "group_id": "g%d" % (i % 4)}
    c.update(kw)
    return c


def build(n=12, **kw):
    cands = [candidate(i) for i in range(n)]
    sel = pf.select_llm_subset([c["question_id"] for c in cands], CONFIG["llm_subsample_seed"], CONFIG["freeze_id"], CONFIG["llm_k"])
    llm = {q: {"question_id": q, "baseline": 0.4, "candidate": 0.6, "model": "nvidia/nemotron-3.5-lightning:free", "cost_usd": 0} for q in sel}
    return pf.build_freeze(cands, dict(CONFIG, **kw), llm)


def proof(manifest, uploaded="2026-12-14T02:00:00Z"):
    return {"run_id": "1", "head_sha": "abc", "artifact_id": "9", "artifact_uploaded_at": uploaded,
            "records_sha256": manifest["records_sha256"]}


class ProspectiveFreeze(unittest.TestCase):
    def test_schema_four_arms_and_rejections(self):
        cands = [candidate(i) for i in range(5)] + [candidate(1), candidate(7, is_resolved=True),
                 candidate(8, evidence_max_at="2026-12-14T02:00:00Z"), candidate(9, question_type="numeric"),
                 candidate(10, market_prob=1.5)]
        records, manifest = pf.build_freeze(cands, CONFIG)
        self.assertEqual(manifest["population_size"], 5)
        self.assertEqual(sorted(x["reason"] for x in manifest["rejected"]),
                         ["already_resolved_at_freeze", "chronology", "duplicate_id", "invalid_market_prob", "not_binary"])
        for r in records:
            self.assertEqual(set(r["arms"]), set(pf.ARMS))
            self.assertTrue(benchmark.probability(r["arms"]["frozen_calibrator"]))
        self.assertTrue(pf.validate(records, manifest)["ok"])
        self.assertEqual(manifest["llm_selected"], 3)

    def test_roundtrip_and_sha_tamper_detection(self):
        records, manifest = build()
        with tempfile.TemporaryDirectory() as d:
            pf.write_freeze(d, records, manifest)
            recs, man, raw = pf.load_freeze(d)
            self.assertTrue(pf.validate(recs, man, raw)["ok"])
            tampered = raw.replace('"market_raw":0.05', '"market_raw":0.06', 1)
            self.assertNotEqual(tampered, raw)
            rep = pf.validate([json.loads(x) for x in tampered.splitlines()], man, tampered)
            self.assertFalse(rep["ok"])
            self.assertTrue(any("sha256" in e for e in rep["errors"]))
            reordered = "".join(reversed(raw.splitlines(True)))
            self.assertFalse(pf.validate([json.loads(x) for x in reordered.splitlines()], man, reordered)["ok"])
        self.assertIn(manifest["records_sha256"], pf.proof_comment(manifest))
        self.assertEqual(pf.proof_comment(manifest), pf.proof_comment(json.loads(json.dumps(manifest))))

    def test_duplicate_and_probability_validation(self):
        records, manifest = build()
        dup = records + [records[0]]
        self.assertFalse(pf.validate(dup, dict(manifest, records_sha256=pf.sha256_text(pf.records_text(dup)), record_count=len(dup)))["ok"])
        bad = [dict(records[0], arms=dict(records[0]["arms"], market_raw=1.2))] + records[1:]
        self.assertFalse(pf.validate(bad, dict(manifest, records_sha256=pf.sha256_text(pf.records_text(bad))))["ok"])

    def test_temporal_leakage_and_commitment_chronology(self):
        records, manifest = build()
        res = [{"question_id": r["question_id"], "outcome": 1, "resolved_at": "2027-01-31T00:00:00Z"} for r in records]
        self.assertTrue(pf.audit_proof(records, manifest, proof(manifest), res)["ok"])
        late = [dict(res[0], resolved_at="2026-12-14T02:00:00Z")] + res[1:]  # artifact_uploaded_at >= resolved_at
        self.assertFalse(pf.audit_proof(records, manifest, proof(manifest), late)["ok"])
        early = proof(manifest, uploaded="2026-12-14T00:59:00Z")  # artifact before forecast_at
        self.assertFalse(pf.audit_proof(records, manifest, early, res)["ok"])
        missing = dict(proof(manifest)); del missing["artifact_uploaded_at"]
        self.assertFalse(pf.audit_proof(records, manifest, missing, res)["ok"])
        leak = [dict(records[0], evidence_max_at="2026-12-14T01:30:00Z")] + records[1:]
        self.assertFalse(pf.validate(leak, dict(manifest, records_sha256=pf.sha256_text(pf.records_text(leak))))["ok"])
        withcomment = dict(proof(manifest), comment_created_at="2026-12-14T01:30:00Z", comment_body=pf.proof_comment(manifest))
        rep = pf.audit_proof(records, manifest, withcomment, res)
        self.assertTrue(rep["ok"]); self.assertTrue(rep["committed_at"].startswith("2026-12-14T01:30"))

    def test_resolutions_cannot_backfill_or_modify(self):
        records, manifest = build()
        good = [{"question_id": records[0]["question_id"], "outcome": 0, "resolved_at": "2027-01-31T00:00:00Z"}]
        self.assertTrue(pf.audit_proof(records, manifest, proof(manifest), good)["ok"])
        for bad in ([dict(good[0], question_id="new")], [dict(good[0], market_prob=0.9)], good + good, [dict(good[0], outcome=True)]):
            with self.subTest(bad=bad):
                self.assertFalse(pf.audit_proof(records, manifest, proof(manifest), bad)["ok"])
        r1, m1 = build()
        self.assertEqual(m1["records_sha256"], manifest["records_sha256"])  # outcomes never enter the freeze

    def test_fixed_seed_subsample_reproducible(self):
        ids = ["q%03d" % i for i in range(200)]
        a = pf.select_llm_subset(ids, 7, "f", 20)
        self.assertEqual(a, pf.select_llm_subset(list(reversed(ids)), 7, "f", 20))
        self.assertEqual(len(a), 20)
        self.assertNotEqual(a, pf.select_llm_subset(ids, 8, "f", 20))
        records, manifest = build()
        flipped = [dict(r, llm_selected=not r["llm_selected"]) if i == 0 else r for i, r in enumerate(records)]
        rep = pf.validate(flipped, dict(manifest, records_sha256=pf.sha256_text(pf.records_text(flipped))))
        self.assertTrue(any("seed" in e for e in rep["errors"]))
        for r in records:
            self.assertEqual(r["llm_status"] == "ok", r["llm_selected"])
            self.assertAlmostEqual(r["llm_inclusion_prob"], 3 / 12)

    def test_preregistered_clustering_deterministic(self):
        c = candidate(1)
        self.assertEqual(pf.assign_event_group(c), "manifold:group:g1")
        self.assertEqual(pf.assign_event_group(dict(c, outcome=1, resolved_at="2027-01-01T00:00:00Z")), pf.assign_event_group(c))
        nog = dict(c, group_id=None)
        self.assertEqual(pf.assign_event_group(dict(nog, title="Deadline happen event: number?")), pf.assign_event_group(nog))
        self.assertEqual(pf.assign_event_group(dict(nog, resolution_source="BLS CPI")), "manifold:res:bls-cpi:2027-01-31")
        records, manifest = build()
        edited = [dict(records[0], event_group="post-hoc")] + records[1:]
        rep = pf.validate(edited, dict(manifest, records_sha256=pf.sha256_text(pf.records_text(edited))))
        self.assertTrue(any("event_group" in e for e in rep["errors"]))

    def test_benchmark_rows_compatible(self):
        records, manifest = build()
        res = [{"question_id": r["question_id"], "outcome": i % 2, "resolved_at": "2027-01-31T00:00:00Z"} for i, r in enumerate(records)]
        rows = pf.benchmark_rows(records, res, candidate="frozen_calibrator", reference="market_raw", baseline="market_raw")
        out = benchmark.evaluate(rows)
        self.assertEqual(out["paired"], 12)
        self.assertFalse(out["live_authorized"])
        llm_rows = [r for r in pf.benchmark_rows(records, res) if r["llm_selected"]]
        self.assertEqual(benchmark.evaluate(llm_rows)["paired"], 3)

    def test_cli_build_validate(self):
        with tempfile.TemporaryDirectory() as d:
            from pathlib import Path
            Path(d, "c.jsonl").write_text("".join(json.dumps(candidate(i)) + "\n" for i in range(6)))
            Path(d, "cfg.json").write_text(json.dumps(CONFIG))
            with redirect_stdout(io.StringIO()):
                self.assertEqual(pf.main(["build", d + "/c.jsonl", d + "/cfg.json", d + "/out"]), 0)
                self.assertEqual(pf.main(["validate", d + "/out"]), 0)


class FreeModelGuard(unittest.TestCase):
    PAID = ("openrouter/openai/gpt-4.1-mini", "openai/gpt-4.1-mini", "gpt-4o", None, "nvidia/nemotron-3.5-lightning")

    def test_allowlist(self):
        self.assertEqual(model_guard.assert_model_allowed("nvidia/nemotron-3.5-lightning:free"), "nvidia/nemotron-3.5-lightning:free")
        for m in self.PAID:
            with self.subTest(m=m), self.assertRaises(model_guard.PaidModelBlocked):
                model_guard.assert_model_allowed(m)
        with self.assertRaises(model_guard.PaidModelBlocked):
            model_guard.assert_model_allowed("openai/gpt-4.1-mini", allowlist={"openai/gpt-4.1-mini"})  # not :free

    def test_static_audit_runner(self):
        rep = model_guard.audit_source()
        self.assertEqual(rep["praxis/run_experiment.py"]["unauthorized"], [])
        self.assertIn("nvidia/nemotron-3.5-lightning:free", rep["praxis/run_experiment.py"]["model_literals"])
        self.assertEqual(model_guard.static_model_literals('M = "openrouter/openai/gpt-4.1-mini"\nU = "https://openrouter.ai/x"'),
                         ["openrouter/openai/gpt-4.1-mini"])

    def test_transport_blocks_paid_model_before_network(self):
        dns = Mock(return_value=[])
        sent = Mock(side_effect=AssertionError("network reached"))
        with patch.object(socket, "getaddrinfo", dns), patch.object(urllib.request.OpenerDirector, "open", sent):
            with model_guard.transport_guard():
                req = urllib.request.Request("https://openrouter.ai/api/v1/chat/completions",
                                             data=json.dumps({"model": "openai/gpt-4.1-mini"}).encode())
                with self.assertRaises(model_guard.PaidModelBlocked):
                    urllib.request.urlopen(req, timeout=1)
                with self.assertRaises(model_guard.PaidModelBlocked):
                    urllib.request.urlopen("https://api.openai.com/v1/chat/completions", timeout=1)
                for host in ("openrouter.ai", "api.openai.com", "raw.githubusercontent.com"):
                    with self.subTest(host=host), self.assertRaises(model_guard.PaidModelBlocked):
                        socket.getaddrinfo(host, 443)  # unapproved DNS (e.g. litellm/aiohttp bypass)
                socket.getaddrinfo("api.keenable.ai", 443)
                self.assertEqual(dns.call_count, 1)  # only the allowlisted data host resolved
            self.assertIs(socket.getaddrinfo, dns)  # patches restored after the guard exits
            self.assertIs(urllib.request.OpenerDirector.open, sent)
        self.assertEqual(sent.call_count, 0)

    def test_transport_allows_free_model_payload(self):
        self.assertEqual(model_guard.check_outbound("https://openrouter.ai/api/v1/chat/completions",
                         json.dumps({"model": "nvidia/nemotron-3.5-lightning:free"})), "openrouter.ai")
        with self.assertRaises(model_guard.PaidModelBlocked):
            model_guard.check_outbound("https://openrouter.ai/api/v1/chat/completions", b"not json")

    def test_runner_arm_fails_closed_before_request(self):
        stubs = {"forecasting_tools": types.SimpleNamespace(MetaculusClient=Mock()),
                 "integrations.keenable_searcher": types.SimpleNamespace(KeenableSearcher=Mock()),
                 "experiments.gerede_paired_test": types.SimpleNamespace(compact_snapshot=lambda x: x, BASE="b", PRACTICE_IDS=["1", "2"])}
        with patch.dict(sys.modules, stubs):
            from praxis import run_experiment as runner
        net = Mock()
        with patch.object(runner, "MODEL", "openrouter/openai/gpt-4.1-mini"), patch.object(runner, "urlopen", net), \
                patch.dict(runner.os.environ, {"OPENROUTER_API_KEY": "offline-placeholder"}, clear=True):
            with self.assertRaises(model_guard.PaidModelBlocked):
                runner.run_arm({"type": "binary", "url": "offline"}, "e", "p", "baseline")
        net.assert_not_called()


class PowerAnalysis(unittest.TestCase):
    def rows(self):
        out = []
        for i in range(120):
            g = "g%d" % (i // 3)
            out.append({"split": "holdout", "id": str(i), "event_group": g, "outcome": i % 2,
                        "reference": 0.5, "candidate": 0.55 if i % 2 else 0.47 + (i % 5) * 0.01})
        return out

    def test_required_n_matches_gpt003(self):
        self.assertEqual(pa.required_n(0.05, 0.01), 155)
        self.assertEqual(pa.required_n(0.10, 0.01), 619)
        self.assertEqual(pa.required_n(0.05, 0.01, deff=2.0), 310)

    def test_point_threshold_trap(self):
        for n in (100, 155, 300, 1000):
            self.assertAlmostEqual(pa.analytic_power(0.05, 0.01, n, mde=0.01), 0.5, places=6)
        self.assertGreater(pa.analytic_power(0.05, 0.01, 300), 0.95)

    def test_cluster_stats_and_simulation(self):
        rows = self.rows()
        st = pa.cluster_stats(pa.paired_differences(rows))
        self.assertEqual((st["n"], st["event_groups"], st["max_group_size"]), (120, 40, 3))
        dup = [dict(r, event_group="c%d" % (int(r["id"]) // 12)) for r in rows]
        self.assertNotEqual(pa.cluster_stats(pa.paired_differences(dup))["deff"], st["deff"])
        a = pa.analyse(rows, deltas=(0.01,), ns=(100,), sims=200, seed=1)
        b = pa.analyse(rows, deltas=(0.01,), ns=(100,), sims=200, seed=1)
        self.assertEqual(a["simulated"], b["simulated"])
        s = a["simulated"][0]
        self.assertGreaterEqual(s["power_lower_gt_0"], s["power_lower_gt_0_and_point"])
        self.assertLess(s["power_lower_gt_0_and_point"], 0.65)
