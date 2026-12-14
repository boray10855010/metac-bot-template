"""Offline tests for the pre-registered daily LLM sub-batch (no network, no model calls)."""
import copy
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from praxis import llm_daily_subbatch as sb


def rec(qid, close, selected=True):
    return {"question_id": qid, "scheduled_close_at": close, "llm_selected": selected,
            "url": "https://manifold.markets/u/" + qid, "title": "t " + qid}


class DailySubbatch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.records, cls.manifest, cls.records_sha, _ = sb.load_frozen()
        cls.sched = json.loads(sb.SCHEDULE.read_text(encoding="utf-8"))

    def test_committed_schedule_verifies_and_is_deterministic(self):
        v = sb.verify()
        self.assertTrue(v["ok"], v["errors"])
        self.assertEqual(sb.render(sb.build_schedule()), sb.render(sb.build_schedule()))
        self.assertTrue(sb.schedule_self_hash_ok(self.sched))

    def test_references_frozen_records_without_modifying(self):
        self.assertEqual(self.sched["source"]["records_sha256"], self.manifest["records_sha256"])
        self.assertEqual(self.sched["source"]["records_sha256"], "b735855534faae0befb014041aeb615cdb8dd7d2762aead42ac09b9fcb935289")
        self.assertFalse(self.sched["source"]["frozen_records_modified"])
        sums = dict(reversed(l.split()) for l in (sb.BATCH_DIR / "SHA256SUMS").read_text().splitlines() if l.strip())
        self.assertEqual(sums["./freeze/freeze_records.jsonl"], self.records_sha)
        self.assertEqual(sums["./freeze/freeze_manifest.json"], self.sched["source"]["manifest_file_sha256"])

    def test_seed_order_and_caps(self):
        self.assertEqual(self.sched["seed"], "praxis-freeze-batch-001-llm-daily-v1")
        self.assertEqual(self.sched["max_requests_per_day"], 4)
        seen = []
        prev_end = None
        for d in self.sched["days"]:
            self.assertLessEqual(d["questions"], 2)
            self.assertLessEqual(d["max_requests"], 4)
            self.assertEqual(d["max_requests"], 2 * d["questions"])
            if prev_end:
                self.assertEqual(d["window_start"], prev_end, "consecutive days, never shifted")
            prev_end = d["window_end"]
            for s in d["slots"]:
                self.assertEqual(sorted(s["arm_order"]), ["llm_baseline", "llm_candidate"])
                self.assertGreaterEqual(sb.ts(s["scheduled_close_at"]), sb.ts(d["window_end"]))
                seen.append(s["question_id"])
        self.assertEqual(len(seen), len(set(seen)), "each question at most once")
        pool = {r["question_id"] for r in self.records if r["llm_selected"]}
        self.assertTrue(set(seen) <= pool)
        self.assertEqual(len(seen) + len(self.sched["unscheduled"]), len(pool))
        self.assertEqual(self.sched["days"][0]["run_date"], "2026-12-15")

    def test_excludes_questions_closing_before_run_day_end(self):
        rs = [rec("a", "2026-12-15T12:00:00Z"), rec("b", "2026-12-16T00:00:00Z"), rec("c", "2026-12-20T00:00:00Z"),
              rec("d", "2026-12-15T23:59:59Z"), rec("x", "2026-12-30T00:00:00Z", selected=False)]
        days, unscheduled = sb.derive_schedule(rs, "2026-12-15", "s", 2)
        assigned = {s["question_id"]: d["run_date"] for d in days for s in d["slots"]}
        self.assertNotIn("a", assigned)
        self.assertNotIn("d", assigned)
        self.assertNotIn("x", assigned, "only the pre-registered LLM subsample")
        self.assertEqual(assigned["b"], "2026-12-15")
        self.assertIn("c", assigned)
        self.assertEqual({u["question_id"] for u in unscheduled}, {"a", "d"})

    def test_at_most_two_per_day_and_order_fixed(self):
        rs = [rec("q%d" % i, "2026-12-31T00:00:00Z") for i in range(7)]
        days, _ = sb.derive_schedule(rs, "2026-12-15", "seed-x", 2)
        self.assertEqual([d["questions"] for d in days], [2, 2, 2, 1])
        order = [s["question_id"] for d in days for s in d["slots"]]
        self.assertEqual(order, sorted(order, key=lambda q: sb.order_key("seed-x", q)))
        shuffled = list(reversed(rs))
        self.assertEqual(sb.derive_schedule(shuffled, "2026-12-15", "seed-x", 2), (days, []), "input order irrelevant")
        self.assertNotEqual(order, [s["question_id"] for d in sb.derive_schedule(rs, "2026-12-15", "seed-y", 2)[0] for s in d["slots"]])

    def test_rejects_tampered_frozen_records(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "r.jsonl"
            p.write_bytes(sb.RECORDS.read_bytes() + b"\n{}")
            with self.assertRaises(ValueError):
                sb.load_frozen(p, sb.MANIFEST)

    def test_verify_detects_edits(self):
        with tempfile.TemporaryDirectory() as t:
            sb.write(t)
            self.assertTrue(sb.verify(t)["ok"])
            s = json.loads((Path(t) / "schedule.json").read_text())
            s["days"][0]["slots"] = s["days"][0]["slots"][:1]
            (Path(t) / "schedule.json").write_text(sb.render(s))
            v = sb.verify(t)
            self.assertFalse(v["ok"])
            self.assertTrue(any("schedule_sha256" in e for e in v["errors"]))

    def test_runtime_gate_no_backfill(self):
        day = self.sched["days"][0]
        slot = day["slots"][0]
        inside = sb.ts(day["window_start"]) + timedelta(hours=1)
        open_state = {"isResolved": False, "closeTime": slot["scheduled_close_at"]}
        self.assertEqual(sb.runtime_gate(slot, day, open_state, inside), (True, "ok"))
        self.assertFalse(sb.runtime_gate(slot, day, open_state, sb.ts(day["window_end"]) + timedelta(days=1))[0], "missed day is not run later")
        self.assertFalse(sb.runtime_gate(slot, day, open_state, sb.ts(day["window_start"]) - timedelta(seconds=1))[0])
        self.assertFalse(sb.runtime_gate(slot, day, {"isResolved": True, "closeTime": slot["scheduled_close_at"]}, inside)[0], "early resolution -> skip")
        self.assertFalse(sb.runtime_gate(slot, day, {"isResolved": False, "closeTime": "2026-12-15T00:30:00Z"}, inside)[0])
        self.assertFalse(sb.runtime_gate(slot, day, None, inside)[0], "fail closed")
        self.assertFalse(sb.runtime_gate(slot, day, {"isResolved": False}, inside)[0])

    def test_outcome_uses_actual_resolution_not_close_time(self):
        fa = "2026-12-15T01:00:00Z"
        self.assertEqual(sb.outcome_status({"isResolved": False, "closeTime": "2026-12-14T00:00:00Z"}, fa)["status"], "unresolved",
                         "past closeTime but unresolved -> unresolved, not imputed")
        self.assertEqual(sb.outcome_status(None, fa)["status"], "unresolved")
        self.assertEqual(sb.outcome_status({"isResolved": True, "resolution": "CANCEL", "resolutionTime": "2026-12-20T00:00:00Z"}, fa)["status"], "excluded_resolution")
        self.assertEqual(sb.outcome_status({"isResolved": True, "resolution": "MKT", "resolutionTime": "2026-12-20T00:00:00Z"}, fa)["status"], "excluded_resolution")
        self.assertEqual(sb.outcome_status({"isResolved": True, "resolution": "YES", "resolutionTime": "2026-12-15T00:59:00Z"}, fa)["status"], "excluded_resolved_before_forecast")
        self.assertEqual(sb.outcome_status({"isResolved": True, "resolution": "YES", "resolutionTime": "2027-02-01T00:00:00Z", "closeTime": "2026-12-20T00:00:00Z"}, fa),
                         {"status": "scored", "y": 1}, "late resolution after closeTime is scored on its actual result")
        self.assertEqual(sb.outcome_status({"isResolved": True, "resolution": "NO", "resolutionTime": "2026-12-16T00:00:00Z"}, fa), {"status": "scored", "y": 0})
        self.assertEqual(sb.summarize_outcomes([({"isResolved": False}, fa), ({"isResolved": True, "resolution": "NO", "resolutionTime": "2026-12-16T00:00:00Z"}, fa)]),
                         {"unresolved": 1, "scored": 1})

    def test_module_makes_no_network_calls(self):
        import ast
        tree = ast.parse(Path(sb.__file__).read_text(encoding="utf-8"))
        mods = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                mods.add((node.module or "").split(".")[0])
        self.assertEqual(mods, {"hashlib", "json", "sys", "datetime", "pathlib"}, "stdlib only; no network/model client")
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        self.assertFalse(names & {"urlopen", "Request", "socket", "environ", "getenv"})

if __name__ == "__main__":
    unittest.main()
