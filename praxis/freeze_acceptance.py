"""Offline acceptance tests for prospective freeze, free-model guard and power analysis.

Loaded by praxis/test_acceptance.py (load_tests) so the existing offline CI command
"python -m unittest -v praxis.test_acceptance" runs them without a workflow change.
The file name does not match test_*.py, so discover does not run them twice.
"""
import io
import json
import math
import socket
import sys
import tempfile
import types
import unittest
import urllib.request
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch
from contextlib import redirect_stdout

from praxis import benchmark, model_guard, power_analysis as pa, prospective_freeze as pf

CONFIG = {"freeze_id": "2026-12-14-pilot", "llm_subsample_seed": 20261214, "llm_k": 3,
          "calibrator": {"version": "pr1-logistic-train-only", "a": 0.1, "b": 1.2}}
MODEL = "nvidia/nemotron-3.5-lightning:free"
FORECAST_AT = "2026-12-14T01:00:00Z"


def candidate(i, **kw):
    c = {"question_id": "q%02d" % i, "platform": "manifold", "source": "https://example.invalid/%d" % i,
         "url": "https://example.invalid/%d" % i,
         "title": "Will event number %d happen before deadline?" % i, "question_type": "binary",
         "created_at": "2026-12-01T00:00:00Z", "scheduled_close_at": "2027-01-31T00:00:00Z",
         "forecast_at": FORECAST_AT, "evidence_max_at": "2026-12-14T00:30:00Z",
         "market_prob": round(0.05 + 0.04 * i, 3), "snapshot": {"bets": i + 1}, "group_id": "g%d" % (i % 4)}
    c.update(kw)
    return c


def arm(p, **kw):
    a = {"forecast": p, "model": MODEL, "cost_usd": 0, "run_id": "run-1", "output_sha256": "ab" * 32,
         "completed_at": "2026-12-14T01:10:00Z"}
    a.update(kw)
    return a


def llm_for(c, **kw):
    return {"question_id": c["question_id"], "snapshot_sha256": pf.snapshot_digest(c),
            "arms": {"baseline": arm(0.4), "candidate": arm(0.6)}, **kw}


def build(n=12, mutate=None, **cfg):
    cands = [candidate(i) for i in range(n)]
    config = dict(CONFIG, **cfg)
    plan = pf.plan_commitment(cands, config)
    llm = {c["question_id"]: llm_for(c) for c in cands if c["question_id"] in plan["llm_selected_ids"]}
    if mutate:
        mutate(llm)
    return pf.build_freeze(cands, config, llm, plan["plan_sha256"])


def rehash(records, manifest):
    return dict(manifest, records_sha256=pf.sha256_text(pf.records_text(records)))


def proof_for(records, manifest, uploaded="2026-12-14T02:00:00Z", **extra):
    """What collect_proof would return from the API for a faithful artifact."""
    p = {"repo": "o/r", "run_id": "1", "head_sha": "abc", "artifact_id": "9", "artifact_run_id": "1",
         "artifact_head_sha": "abc", "artifact_uploaded_at": uploaded,
         "artifact_records_sha256": manifest["records_sha256"], "artifact_manifest_sha256": pf.manifest_sha256(manifest)}
    p.update(extra)
    return p


def comment_for(manifest, created="2026-12-14T01:30:00Z", **extra):
    c = {"comment_id": "77", "comment_created_at": created, "comment_updated_at": created,
         "comment_body": "freeze\n" + pf.proof_comment(manifest) + "\n"}
    c.update(extra)
    return c


def resolutions(records, resolved="2027-01-31T00:00:00Z", known=None):
    return [dict({"question_id": r["question_id"], "outcome": i % 2, "resolved_at": resolved},
                 **({"outcome_known_at": known} if known else {})) for i, r in enumerate(records)]


def pr1_calibrate(p, a, b, clip=0.01):  # verbatim formula of PR #1 run_scored_benchmark (CLIP = 0.01)
    p = min(1 - clip, max(clip, p))
    z = a + b * math.log(p / (1 - p))
    return 1 / (1 + math.exp(-z)) if z >= 0 else math.exp(z) / (1 + math.exp(z))


class ProspectiveFreeze(unittest.TestCase):
    def test_schema_four_arms_and_rejections(self):
        cands = [candidate(i) for i in range(5)] + [candidate(1), candidate(7, is_resolved=True),
                 candidate(8, evidence_max_at="2026-12-14T02:00:00Z"), candidate(9, question_type="numeric"),
                 candidate(10, market_prob=1.5), candidate(11, snapshot={}), candidate(12, snapshot_sha256="0" * 64)]
        records, manifest = pf.build_freeze(cands, CONFIG)
        self.assertEqual(manifest["population_size"], 5)
        self.assertEqual(sorted(x["reason"] for x in manifest["rejected"]),
                         ["already_resolved_at_freeze", "chronology", "duplicate_id", "empty_snapshot",
                          "invalid_market_prob", "not_binary", "snapshot_hash_mismatch"])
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
        self.assertFalse(pf.validate(dup, rehash(dup, dict(manifest, record_count=len(dup))))["ok"])
        bad = [dict(records[0], arms=dict(records[0]["arms"], market_raw=1.2))] + records[1:]
        self.assertFalse(pf.validate(bad, rehash(bad, manifest))["ok"])

    # ----- P0-1: only verified commitment evidence sets committed_at -----
    def test_p0_1_unverified_comment_time_cannot_mask_late_artifact(self):
        records, manifest = build()
        res = resolutions(records, resolved="2026-12-14T03:00:00Z")
        late_artifact = proof_for(records, manifest, uploaded="2026-12-14T04:00:00Z")
        self.assertFalse(pf.audit_proof(records, manifest, dict(late_artifact, comment_created_at="2026-12-14T01:30:00Z"), res)["ok"])  # no body/id
        unrelated = comment_for(manifest, comment_body="hello world, unrelated early comment")
        self.assertFalse(pf.audit_proof(records, manifest, dict(late_artifact, **unrelated), res)["ok"])
        wrong_digest = comment_for(manifest, comment_body=pf.proof_comment(manifest).replace(manifest["records_sha256"], "0" * 64))
        self.assertFalse(pf.audit_proof(records, manifest, dict(late_artifact, **wrong_digest), res)["ok"])
        edited = comment_for(manifest, comment_updated_at="2026-12-14T05:00:00Z")
        self.assertFalse(pf.audit_proof(records, manifest, dict(late_artifact, **edited), res)["ok"])
        self.assertFalse(pf.audit_proof(records, manifest, dict(late_artifact, **comment_for(manifest, comment_id="")), res)["ok"])
        good = pf.audit_proof(records, manifest, dict(late_artifact, **comment_for(manifest)), resolutions(records, "2027-01-31T00:00:00Z"))
        self.assertTrue(good["ok"], good["errors"]); self.assertTrue(good["committed_at"].startswith("2026-12-14T01:30"))

    def test_p0_1_artifact_digest_mismatch_rejected_even_with_right_run_and_head(self):
        records, manifest = build()
        res = resolutions(records)
        self.assertTrue(pf.audit_proof(records, manifest, proof_for(records, manifest), res)["ok"])
        for key, value in (("artifact_records_sha256", "0" * 64), ("artifact_manifest_sha256", "f" * 64)):
            with self.subTest(key=key):
                rep = pf.audit_proof(records, manifest, proof_for(records, manifest, **{key: value}), res)
                self.assertFalse(rep["ok"]); self.assertTrue(any("artifact rejected" in e for e in rep["errors"]))
        self.assertFalse(pf.audit_proof(records, manifest, proof_for(records, manifest, artifact_run_id="2"), res)["ok"])
        self.assertFalse(pf.audit_proof(records, manifest, proof_for(records, manifest, artifact_head_sha="zzz"), res)["ok"])
        self_filled = {"run_id": "1", "head_sha": "abc", "artifact_id": "9", "artifact_uploaded_at": "2026-12-14T02:00:00Z",
                       "records_sha256": manifest["records_sha256"]}  # old self-reported format
        self.assertFalse(pf.audit_proof(records, manifest, self_filled, res)["ok"])
        self.assertFalse(pf.audit_proof(records, manifest, {}, res)["ok"])
        # a bad artifact digest plus a valid comment: bad evidence is an error, not silently skipped
        self.assertFalse(pf.audit_proof(records, manifest, dict(proof_for(records, manifest, artifact_records_sha256="0" * 64), **comment_for(manifest)), res)["ok"])
        # artifact absent (expired/not fetched) + valid comment: comment time alone is used
        rep = pf.audit_proof(records, manifest, comment_for(manifest), res)
        self.assertTrue(rep["ok"], rep["errors"])

    def test_p0_1_collect_proof_reads_api_evidence(self):
        records, manifest = build()
        with tempfile.TemporaryDirectory() as d:
            pf.write_freeze(d, records, manifest)
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                z.writestr(pf.RECORDS_FILE, (Path(d) / pf.RECORDS_FILE).read_text())
                z.writestr(pf.MANIFEST_FILE, (Path(d) / pf.MANIFEST_FILE).read_text())
        api = {"repos/o/r/actions/runs/1": {"id": 1, "head_sha": "abc"},
               "repos/o/r/actions/artifacts/9": {"id": 9, "created_at": "2026-12-14T02:00:00Z", "updated_at": "2026-12-14T02:00:01Z",
                                                 "expired": False, "workflow_run": {"id": 1, "head_sha": "abc"}},
               "repos/o/r/issues/comments/77": {"id": 77, "created_at": "2026-12-14T01:30:00Z", "updated_at": "2026-12-14T01:30:00Z",
                                                "body": pf.proof_comment(manifest)}}
        proof = pf.collect_proof(manifest, "o/r", 1, 9, 77, get_json=api.__getitem__, get_bytes=lambda p: buf.getvalue())
        self.assertEqual(proof["artifact_uploaded_at"], "2026-12-14T02:00:01Z")
        rep = pf.audit_proof(records, manifest, proof, resolutions(records))
        self.assertTrue(rep["ok"], rep["errors"]); self.assertTrue(rep["committed_at"].startswith("2026-12-14T01:30"))

    def test_temporal_leakage_and_commitment_chronology(self):
        records, manifest = build()
        res = resolutions(records)
        self.assertTrue(pf.audit_proof(records, manifest, proof_for(records, manifest), res)["ok"])
        late = [dict(res[0], resolved_at="2026-12-14T02:00:00Z")] + res[1:]  # artifact_uploaded_at >= resolved_at
        self.assertFalse(pf.audit_proof(records, manifest, proof_for(records, manifest), late)["ok"])
        self.assertFalse(pf.audit_proof(records, manifest, proof_for(records, manifest, uploaded="2026-12-14T00:59:00Z"), res)["ok"])
        leak = [dict(records[0], evidence_max_at="2026-12-14T01:30:00Z")] + records[1:]
        self.assertFalse(pf.validate(leak, rehash(leak, manifest))["ok"])
        sel = next(r for r in records if r["llm_selected"])  # LLM arm finishing after commitment
        self.assertFalse(pf.audit_proof(records, manifest, proof_for(records, manifest, uploaded="2026-12-14T01:05:00Z"), res)["ok"])
        self.assertTrue(sel["llm_arms"]["llm_baseline"]["completed_at"] > "2026-12-14T01:05:00Z")

    # ----- two proof statuses (GPT-005) -----
    def test_proof_status_split_pre_resolution_vs_pre_outcome_known(self):
        records, manifest = build()
        proof = proof_for(records, manifest, uploaded="2026-12-14T10:30:00Z")
        base = resolutions(records, resolved="2026-12-14T11:00:00Z")
        # outcome public 10:00, committed 10:30, resolved 11:00 -> passes resolved_at check, must NOT be strict
        counter = [dict(x, outcome_known_at="2026-12-14T10:00:00Z") for x in base]
        rep = pf.audit_proof(records, manifest, proof, counter)
        self.assertFalse(rep["ok"]); self.assertEqual(rep["strict_ids"], [])
        self.assertTrue(any("outcome already public" in e for e in rep["errors"]))
        unknown = pf.audit_proof(records, manifest, proof, base)  # outcome_known_at unknown
        self.assertTrue(unknown["ok"], unknown["errors"])
        self.assertEqual(unknown["strict_ids"], []); self.assertEqual(len(unknown["sensitivity_ids"]), len(records))
        known = [dict(x, outcome_known_at="2026-12-14T10:45:00Z") for x in base[:4]] + base[4:]
        mixed = pf.audit_proof(records, manifest, proof, known)
        self.assertTrue(mixed["ok"], mixed["errors"])
        self.assertEqual(len(mixed["strict_ids"]), 4); self.assertEqual(len(mixed["sensitivity_ids"]), len(records) - 4)
        self.assertEqual(set(mixed["proof_status"].values()), {"committed_before_outcome_known", "committed_before_resolution"})
        rows = pf.benchmark_rows(records, known, mixed, candidate="frozen_calibrator", baseline="market_raw")
        self.assertEqual(len(rows), 4); self.assertTrue(all(r["strict"] and r["prospective"] for r in rows))
        both = pf.benchmark_rows(records, known, mixed, candidate="frozen_calibrator", baseline="market_raw", include_sensitivity=True)
        self.assertEqual(len(both), len(records)); self.assertEqual(sum(r["strict"] for r in both), 4)
        self.assertFalse(pf.audit_proof(records, manifest, proof, [dict(base[0], outcome_known_at="2026-12-14T12:00:00Z")] + base[1:])["ok"])

    def test_resolutions_cannot_backfill_or_modify(self):
        records, manifest = build()
        good = resolutions(records)[:1]
        proof = proof_for(records, manifest)
        self.assertTrue(pf.audit_proof(records, manifest, proof, good)["ok"])
        for bad in ([dict(good[0], question_id="new")], [dict(good[0], market_prob=0.9)], good + good, [dict(good[0], outcome=True)]):
            with self.subTest(bad=bad):
                self.assertFalse(pf.audit_proof(records, manifest, proof, bad)["ok"])
        _, m1 = build()
        self.assertEqual(m1["records_sha256"], manifest["records_sha256"])  # outcomes never enter the freeze

    def test_fixed_seed_subsample_reproducible(self):
        ids = ["q%03d" % i for i in range(200)]
        a = pf.select_llm_subset(ids, 7, "f", 20)
        self.assertEqual(a, pf.select_llm_subset(list(reversed(ids)), 7, "f", 20))
        self.assertEqual(len(a), 20)
        self.assertNotEqual(a, pf.select_llm_subset(ids, 8, "f", 20))
        records, manifest = build()
        flipped = [dict(r, llm_selected=not r["llm_selected"]) if i == 0 else r for i, r in enumerate(records)]
        self.assertTrue(any("seed" in e for e in pf.validate(flipped, rehash(flipped, manifest))["errors"]))
        for r in records:
            self.assertEqual(r["llm_status"] == "ok", r["llm_selected"])
            self.assertAlmostEqual(r["llm_inclusion_prob"], 3 / 12)

    # ----- P1: event clustering v2 -----
    def test_p1_cluster_same_event_not_split_by_url_or_wording(self):
        a = candidate(1, source="https://manifold.markets/u/will-x-win", url=None, group_id=None, platform=None,
                      title="Will Alice win the 2028 election?")
        b = candidate(2, source="https://manifold.markets/u/alice-victory-2028", url=None, group_id=None, platform=None,
                      title="Alice elected president in 2028")
        self.assertEqual(pf.assign_event_group(a), pf.assign_event_group(b))  # v1 split these (URL prefix + title words)
        self.assertEqual(pf.platform_of(a), "manifold-markets")
        self.assertNotEqual(pf.fine_group(a), pf.fine_group(b))  # wording difference only shows in the sensitivity key
        c = dict(a, group_id="alice-2028")
        self.assertEqual(pf.assign_event_group(c), pf.assign_event_group(dict(b, group_id="Alice 2028")))
        self.assertEqual(pf.assign_event_group(c), "manifold-markets:group:alice-2028")
        other_day = dict(a, scheduled_close_at="2027-02-01T00:00:00Z")
        self.assertNotEqual(pf.assign_event_group(a), pf.assign_event_group(other_day))
        self.assertNotEqual(pf.assign_event_group(dict(c, platform="metaculus")), pf.assign_event_group(c))  # platform namespace
        self.assertEqual(pf.CLUSTER_RULE_VERSION, "event-cluster/v2")

    def test_preregistered_clustering_deterministic(self):
        c = candidate(1)
        self.assertEqual(pf.assign_event_group(c), "manifold:group:g1")
        self.assertEqual(pf.assign_event_group(dict(c, outcome=1, resolved_at="2027-01-01T00:00:00Z", title="renamed")), pf.assign_event_group(c))
        self.assertEqual(pf.assign_event_group(dict(c, group_id=None, resolution_source="BLS CPI")), "manifold:res:bls-cpi:2027-01-31")
        self.assertEqual(pf.assign_event_group(dict(c, group_id=None)), "manifold:close:2027-01-31")
        records, manifest = build()
        edited = [dict(records[0], event_group="post-hoc")] + records[1:]
        self.assertTrue(any("event_group" in e for e in pf.validate(edited, rehash(edited, manifest))["errors"]))

    # ----- P0-2: benchmark-rows verifies before it prints -----
    def test_p0_2_cli_benchmark_rows_refuses_unverified(self):
        records, manifest = build()
        res = resolutions(records)
        with tempfile.TemporaryDirectory() as d:
            pf.write_freeze(d, records, manifest)
            Path(d, "res.jsonl").write_text("".join(json.dumps(x) + "\n" for x in res))
            Path(d, "proof.json").write_text(json.dumps(proof_for(records, manifest)))
            def run(*a):
                out = io.StringIO()
                with redirect_stdout(out):
                    rc = pf.main(["benchmark-rows", d, d + "/res.jsonl", *a])
                return rc, out.getvalue()
            rc, out = run()
            self.assertNotEqual(rc, 0); self.assertNotIn('"prospective"', out)  # no proof, no opt-out
            rc, out = run("--proof", d + "/proof.json", "--include-sensitivity")
            self.assertEqual(rc, 0); rows = [json.loads(x) for x in out.splitlines()]
            self.assertEqual(len(rows), 3)  # LLM arms: selected subset only
            self.assertTrue(all(r["prospective"] and not r["strict"] for r in rows))  # outcome_known_at unknown -> sensitivity only
            rc, out = run("--proof", d + "/proof.json")
            self.assertEqual((rc, out.strip()), (0, ""))  # strict-only: nothing strict
            rc, out = run("--allow-unproven", "--candidate", "frozen_calibrator", "--baseline", "market_raw")
            self.assertEqual(rc, 0); rows = [json.loads(x) for x in out.splitlines()]
            self.assertEqual(len(rows), 12); self.assertFalse(any(r["prospective"] for r in rows))
            # tamper -> nonzero and no data
            t = Path(d, pf.RECORDS_FILE); t.write_text(t.read_text().replace('"market_raw":0.05', '"market_raw":0.99', 1))
            for a in (["--allow-unproven"], ["--proof", d + "/proof.json"]):
                rc, out = run(*a)
                self.assertNotEqual(rc, 0); self.assertNotIn('"id"', out)
            t.write_text(pf.records_text(records))
            Path(d, "res_dup.jsonl").write_text("".join(json.dumps(x) + "\n" for x in res + res[:1]))
            out = io.StringIO()
            with redirect_stdout(out):
                rc = pf.main(["benchmark-rows", d, d + "/res_dup.jsonl", "--proof", d + "/proof.json"])
            self.assertNotEqual(rc, 0); self.assertNotIn('"id"', out.getvalue())
            Path(d, "late.json").write_text(json.dumps(proof_for(records, manifest, uploaded="2027-02-01T00:00:00Z")))
            out = io.StringIO()
            with redirect_stdout(out):
                rc = pf.main(["benchmark-rows", d, d + "/res.jsonl", "--proof", d + "/late.json"])
            self.assertNotEqual(rc, 0); self.assertNotIn('"id"', out.getvalue())

    def test_benchmark_rows_llm_denominator_keeps_selected_failures(self):
        def break_one(llm):
            qid = sorted(llm)[0]
            llm[qid]["arms"]["candidate"]["cost_usd"] = 0.5  # nonzero cost -> arm not ok
        records, manifest = build(mutate=break_one)
        self.assertEqual(manifest["llm_partial"], 1); self.assertEqual(manifest["llm_ok"], 2)
        part = next(r for r in records if r["llm_status"] == "partial")
        self.assertIsNotNone(part["arms"]["llm_baseline"]); self.assertIsNone(part["arms"]["llm_candidate"])  # single valid arm kept
        self.assertTrue(pf.validate(records, manifest)["ok"])
        rows = pf.benchmark_rows(records, resolutions(records))
        self.assertEqual(len(rows), 3)  # selected only; failed one stays in the denominator
        ev = benchmark.evaluate(rows)
        self.assertEqual((ev["eligible"], ev["paired"]), (3, 2)); self.assertAlmostEqual(ev["coverage"], 2 / 3)
        self.assertFalse(any(r["prospective"] for r in rows))  # no audit supplied

    # ----- P0-3: calibrator clip equals PR #1 -----
    def test_p0_3_calibrator_clip_matches_pr1(self):
        self.assertEqual(pf.CALIBRATOR_CLIP, 0.01)
        for p in (0.0, 1e-6, 0.001, 0.01, 0.5, 0.99, 0.999, 1.0):
            self.assertAlmostEqual(pf.calibrate(p, 0.1, 1.2), pr1_calibrate(p, 0.1, 1.2), places=12)
        self.assertAlmostEqual(pf.calibrate(0.0, 0.1, 1.2), pf.calibrate(0.01, 0.1, 1.2), places=15)
        self.assertNotAlmostEqual(pf.calibrate(0.001, 0.1, 1.2), pr1_calibrate(0.001, 0.1, 1.2, clip=1e-6), places=3)
        records, manifest = build()
        self.assertEqual(manifest["calibrator"]["clip"], 0.01)
        wrong = dict(manifest, calibrator=dict(manifest["calibrator"], clip=1e-6))
        self.assertTrue(any("clip" in e for e in pf.validate(records, wrong)["errors"]))

    # ----- P0-4: evidence chain fails closed -----
    def test_p0_4_evidence_chain_fail_closed(self):
        cands = [candidate(i) for i in range(4)]
        plan = pf.plan_commitment(cands, dict(CONFIG, llm_k=4))
        cfg = dict(CONFIG, llm_k=4)
        qid = "q01"
        base = llm_for(cands[1])
        def status_with(mut):
            res = json.loads(json.dumps(base)); mut(res)
            recs, man = pf.build_freeze(cands, cfg, {qid: res}, plan["plan_sha256"])
            return next(r for r in recs if r["question_id"] == qid)
        self.assertEqual(status_with(lambda r: None)["llm_status"], "ok")
        cases = {
            "no model": lambda r: r["arms"]["baseline"].pop("model"),
            "paid model": lambda r: r["arms"]["baseline"].update(model="openai/gpt-4.1-mini"),
            "no cost": lambda r: r["arms"]["baseline"].pop("cost_usd"),
            "nonzero cost": lambda r: r["arms"]["baseline"].update(cost_usd=0.01),
            "bool cost": lambda r: r["arms"]["baseline"].update(cost_usd=False),
            "no run id": lambda r: r["arms"]["baseline"].pop("run_id"),
            "no output hash": lambda r: r["arms"]["baseline"].pop("output_sha256"),
            "bad output hash": lambda r: r["arms"]["baseline"].update(output_sha256="xyz"),
            "no completed_at": lambda r: r["arms"]["baseline"].pop("completed_at"),
            "completed before forecast": lambda r: r["arms"]["baseline"].update(completed_at="2026-12-14T00:59:00Z"),
            "different snapshot": lambda r: r.update(snapshot_sha256="1" * 64),
            "no snapshot hash": lambda r: r.pop("snapshot_sha256"),
        }
        for name, mut in cases.items():
            with self.subTest(name):
                rec = status_with(mut)
                shared = name in ("different snapshot", "no snapshot hash")  # shared-evidence defect voids both arms
                self.assertEqual(rec["llm_status"], "missing" if shared else "partial")
                self.assertIsNone(rec["arms"]["llm_baseline"])
                self.assertEqual(rec["arms"]["llm_candidate"] is None, shared)
                self.assertNotEqual(rec["llm_arms"]["llm_baseline"]["status"], "ok")
        both = status_with(lambda r: r.update(snapshot_sha256="1" * 64))
        self.assertEqual(both["llm_status"], "missing"); self.assertEqual((both["arms"]["llm_baseline"], both["arms"]["llm_candidate"]), (None, None))
        recs, man = pf.build_freeze(cands, cfg, {qid: llm_for(cands[1])}, plan["plan_sha256"])
        r = next(x for x in recs if x["question_id"] == qid)
        forged = dict(r, llm_arms=dict(r["llm_arms"], llm_baseline=dict(r["llm_arms"]["llm_baseline"], model="openai/gpt-4.1-mini")))
        rest = [x for x in recs if x is not r]
        self.assertFalse(pf.validate(rest + [forged], rehash(rest + [forged], man))["ok"])
        stripped = dict(r, llm_arms={})
        self.assertFalse(pf.validate(rest + [stripped], rehash(rest + [stripped], man))["ok"])
        empty = dict(r, snapshot_sha256=None)
        self.assertFalse(pf.validate(rest + [empty], rehash(rest + [empty], man))["ok"])

    def test_p0_4_plan_commitment_precedes_llm(self):
        cands = [candidate(i) for i in range(12)]
        plan = pf.plan_commitment(cands, CONFIG)
        llm = {q: llm_for(next(c for c in cands if c["question_id"] == q)) for q in plan["llm_selected_ids"]}
        with self.assertRaisesRegex(ValueError, "plan commitment"):
            pf.build_freeze(cands, CONFIG, llm)  # no commitment
        for changed in (dict(CONFIG, llm_k=4), dict(CONFIG, llm_subsample_seed=1), dict(CONFIG, calibrator=dict(CONFIG["calibrator"], b=1.3))):
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, "mismatch"):
                pf.build_freeze(cands, changed, llm, plan["plan_sha256"])
        with self.assertRaisesRegex(ValueError, "mismatch"):
            pf.build_freeze(cands[:-1], CONFIG, llm, plan["plan_sha256"])  # population changed after commitment
        with self.assertRaisesRegex(ValueError, "mismatch"):
            pf.build_freeze([dict(c, snapshot={"x": 1}) if c["question_id"] == "q00" else c for c in cands], CONFIG, llm, plan["plan_sha256"])
        recs, man = pf.build_freeze(cands, CONFIG, llm, plan["plan_sha256"])
        self.assertEqual(man["plan_commitment_sha256"], plan["plan_sha256"])
        nocommit = dict(man, plan_commitment_sha256=None)
        self.assertTrue(any("plan commitment" in e for e in pf.validate(recs, nocommit)["errors"]))

    def test_cross_batch_duplicate_rejected(self):
        recs, man = pf.build_freeze([candidate(i) for i in range(4)], dict(CONFIG, prior_question_ids=["q01", "q02"]))
        self.assertEqual(man["population_size"], 2)
        self.assertEqual({x["reason"] for x in man["rejected"]}, {"duplicate_prior_freeze"})

    def test_benchmark_rows_compatible(self):
        records, manifest = build()
        rows = pf.benchmark_rows(records, resolutions(records), candidate="frozen_calibrator", reference="market_raw", baseline="market_raw")
        out = benchmark.evaluate(rows)
        self.assertEqual(out["paired"], 12)
        self.assertFalse(out["live_authorized"])
        self.assertEqual(benchmark.evaluate(pf.benchmark_rows(records, resolutions(records)))["paired"], 3)

    def test_cli_plan_build_validate(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "c.jsonl").write_text("".join(json.dumps(candidate(i)) + "\n" for i in range(6)))
            Path(d, "cfg.json").write_text(json.dumps(CONFIG))
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(pf.main(["plan", d + "/c.jsonl", d + "/cfg.json"]), 0)
                plan = json.loads(out.getvalue())
                self.assertEqual(pf.main(["build", d + "/c.jsonl", d + "/cfg.json", d + "/out"]), 0)
                self.assertEqual(pf.main(["validate", d + "/out"]), 0)
            self.assertEqual(plan["population_size"], 6)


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
            with self.assertRaises(runner.PaidModelBlocked):  # same class object the runner imported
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
