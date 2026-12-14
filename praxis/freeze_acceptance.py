"""Offline acceptance tests for prospective freeze, free-model guard and power analysis.

Loaded by praxis/test_acceptance.py (load_tests) so the existing offline CI command
"python -m unittest -v praxis.test_acceptance" runs them without a workflow change.
The file name does not match test_*.py, so discover does not run them twice.
"""
import asyncio
import base64
import hashlib
import importlib.util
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

from praxis import benchmark, model_guard, power_analysis as pa, prospective_freeze as pf, raw_artifact as ra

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


def raw_for(p, model=MODEL, cost=0):
    """A fake raw chat-completions response (offline fixture, never from a model)."""
    return json.dumps({"model": model, "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": cost},
                       "choices": [{"message": {"content": json.dumps({"forecast": p, "rationale": "fixture"})}}]})


def arm(p, **kw):
    out = raw_for(p)
    a = {"forecast": p, "model": MODEL, "cost_usd": 0, "run_id": "1001", "completed_at": "2026-12-14T01:10:00Z",
         "raw_prompt": "fixture prompt", "prompt_sha256": pf.sha256_text("fixture prompt"),
         "raw_output": out, "output_sha256": pf.sha256_text(out)}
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
    p = {"repo": pf.TRUSTED_REPO, "run_id": "1", "head_sha": "abc", "artifact_id": "9", "artifact_run_id": "1",
         "artifact_head_sha": "abc", "artifact_uploaded_at": uploaded, "run_status": "completed",
         "run_conclusion": "success", "run_updated_at": uploaded,
         "artifact_records_sha256": manifest["records_sha256"], "artifact_manifest_sha256": pf.manifest_sha256(manifest)}
    p.update(extra)
    return pf.CollectedProof(p)  # simulates an in-process collect_proof() result (API responses are faked)


def llm_proof(manifest, plan_at="2026-12-14T00:45:00Z", started="2026-12-14T01:05:00Z", updated="2026-12-14T01:12:00Z"):
    return {"plan_comment_id": "55", "plan_comment_created_at": plan_at, "plan_comment_updated_at": plan_at,
            "plan_comment_body": pf.plan_comment(manifest), "llm_runs": {"1001": {
                "status": "completed", "conclusion": "success", "run_started_at": started, "updated_at": updated, "head_sha": "abc"}}}


def cdict(base, **kw):
    return pf.CollectedProof(dict(base, **kw))


def comment_for(manifest, created="2026-12-14T01:30:00Z", **extra):
    c = {"repo": pf.TRUSTED_REPO, "comment_id": "77", "comment_created_at": created, "comment_updated_at": created,
         "comment_body": "freeze\n" + pf.proof_comment(manifest) + "\n"}
    c.update(extra)
    return pf.CollectedProof(c)


def resolutions(records, resolved="2027-01-31T00:00:00Z", known=None, sourced=True):
    src = {"outcome_known_source_url": "https://example.invalid/public", "outcome_known_source_sha256": "cd" * 32} if sourced else {}
    return [dict({"question_id": r["question_id"], "outcome": i % 2, "resolved_at": resolved},
                 **(dict({"outcome_known_at": known}, **src) if known else {})) for i, r in enumerate(records)]


def reviews_for(res, **over):
    """Independent review records an auditor would retain (fetched the source themselves; digest/time/result all match)."""
    return [dict({"question_id": x["question_id"], "source_url": x.get("outcome_known_source_url"),
                  "fetched_sha256": x.get("outcome_known_source_sha256"), "public_at": x["outcome_known_at"],
                  "outcome": x["outcome"], "reviewer": "independent-reviewer", "reviewed_at": "2027-02-01T00:00:00Z",
                  "evidence_ref": "reviews/%s.html" % x["question_id"]}, **over) for x in res if x.get("outcome_known_at")]


REVIEWER = "blind-reviewer"  # allow-listed only inside these tests (pf.TRUSTED_REVIEWERS is empty by default)
AUDIT_NOW = "2027-03-01T00:00:00Z"  # fixed audit clock for tests (fixtures resolve in Dec 2026 / Jan 2027)
EVIDENCE_SHA = "e" * 40


def review_comments(res, login=REVIEWER, created="2027-02-01T00:00:00Z", updated=None, ref=None, digest=None, **over):
    """What collect_proof stores for API-fetched PRAXIS-SOURCE-REVIEW comments (API faked, offline)."""
    comments, evidence = [], {}
    for i, x in enumerate(r for r in res if r.get("outcome_known_at")):
        e = ref or "https://github.com/%s/blob/%s/praxis/evidence/%s.html" % (pf.TRUSTED_REPO, EVIDENCE_SHA, x["question_id"])
        body = dict({"question_id": x["question_id"], "source_url": x.get("outcome_known_source_url"),
                     "fetched_sha256": x.get("outcome_known_source_sha256"), "public_at": x["outcome_known_at"],
                     "outcome": x["outcome"], "evidence_ref": e}, **over)
        comments.append({"id": str(900 + i), "login": login, "created_at": created, "updated_at": updated or created,
                         "html_url": "https://github.com/%s/pull/2#issuecomment-%d" % (pf.TRUSTED_REPO, 900 + i),
                         "body": "blind review\n%s %s\n" % (pf.REVIEW_LINE_PREFIX, json.dumps(body))})
        evidence[e] = digest or x.get("outcome_known_source_sha256")
    return {"review_comments": comments, "review_evidence": evidence}


def with_reviews(proof, res, **kw):
    return cdict(proof, **review_comments(res, **kw))


def pr1_calibrate(p, a, b, clip=0.01):  # verbatim formula of PR #1 run_scored_benchmark (CLIP = 0.01)
    p = min(1 - clip, max(clip, p))
    z = a + b * math.log(p / (1 - p))
    return 1 / (1 + math.exp(-z)) if z >= 0 else math.exp(z) / (1 + math.exp(z))


def raw_fixture(attempt=2):
    """Offline fixture of a run-bound raw artifact (2 questions x 2 arms + 1 failed request); no model was called."""
    files, reqs = {}, []
    plan = [("q00", "llm_baseline", 200), ("q00", "llm_candidate", 200), ("q01", "llm_baseline", 429),
            ("q01", "llm_baseline", 200), ("q01", "llm_candidate", 200)]
    for i, (q, a, status) in enumerate(plan):
        rid = "r%02d" % i
        req = json.dumps({"model": MODEL, "messages": [{"role": "user", "content": "fixture %s %s" % (q, a)}]}).encode()
        usage = {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0}
        resp = (json.dumps({"id": "gen-%s" % rid, "model": MODEL, "usage": usage, "choices": []}) if status == 200
                else json.dumps({"error": {"code": 429, "message": "rate limited"}})).encode()
        rp, sp = "raw/%s.request.json" % rid, "raw/%s.response.json" % rid
        files[rp], files[sp] = req, resp
        r = {"request_id": rid, "question_id": q, "arm": a, "model": MODEL, "http_status": status,
             "started_at": "2026-12-20T01:0%d:00Z" % i, "completed_at": "2026-12-20T01:0%d:30Z" % i,
             "request_path": rp, "response_path": sp}
        r.update({"provider_response_id": "gen-%s" % rid, "usage": usage} if status == 200 else {"error": "HTTP 429 rate limited"})
        reqs.append(r)
    manifest = {"schema": "praxis-raw/1", "repo": pf.TRUSTED_REPO, "run_id": "5001", "run_attempt": attempt, "head_sha": "f" * 40,
                "model": MODEL, "request_count": 5, "success_count": 4, "failure_count": 1, "requests": reqs,
                "files": {p: hashlib.sha256(b).hexdigest() for p, b in files.items()}}
    expected = {"repo": pf.TRUSTED_REPO, "run_id": "5001", "run_attempt": attempt, "head_sha": "f" * 40}
    artifact = {"name": "praxis-raw-5001-%d" % attempt, "created_at": "2026-12-20T01:20:00Z",
                "workflow_run": {"id": 5001, "head_sha": "f" * 40}}
    att = {"run_attempt": attempt, "status": "completed", "conclusion": "success", "head_sha": "f" * 40,
           "run_started_at": "2026-12-20T00:59:00Z", "updated_at": "2026-12-20T01:25:00Z"}
    return manifest, files, expected, artifact, att


class RawArtifactGPT009(unittest.TestCase):
    """praxis/raw_artifact.validate_raw_artifact: offline, exploratory-only checks of a future run-bound artifact."""

    def check(self, manifest, files, expected, artifact, attempt):
        rep = ra.validate_raw_artifact(manifest, files, expected, artifact, attempt)
        self.assertEqual((rep["evidence_level"], rep["strict"], rep["llm_output_provenance_verified"]), ("exploratory", False, False))
        return rep

    def test_gpt009_raw_artifact_valid_fixture_is_still_exploratory(self):
        rep = self.check(*raw_fixture())
        self.assertTrue(rep["format_ok"], rep["errors"]); self.assertFalse(rep["ok"])  # no budget pinned -> ok False (GPT-010)
        self.assertEqual((rep["requests"], rep["successes"], rep["failures"]), (5, 4, 1))

    def test_gpt009_raw_artifact_rerun_attempt_mismatch_rejected(self):
        """Counterexample: same run_id re-run; an attempt-1 artifact must not be accepted for pinned attempt 2."""
        m1, f1, _, a1, _ = raw_fixture(attempt=1)
        _, _, exp2, a2, att2 = raw_fixture(attempt=2)
        cases = {"manifest_from_attempt1": (m1, f1, exp2, a2, att2),
                 "artifact_name_attempt1": (raw_fixture()[0], raw_fixture()[1], exp2, a1, att2),
                 "artifact_created_before_attempt2": (raw_fixture()[0], raw_fixture()[1], exp2, dict(a2, created_at="2026-12-20T00:50:00Z"), att2),
                 "api_attempt_is_other": (raw_fixture()[0], raw_fixture()[1], exp2, a2, dict(att2, run_attempt=1)),
                 "attempt_failed": (raw_fixture()[0], raw_fixture()[1], exp2, a2, dict(att2, conclusion="failure")),
                 "no_attempt_evidence": (raw_fixture()[0], raw_fixture()[1], exp2, a2, None),
                 "attempt_as_string": (dict(raw_fixture()[0], run_attempt="2"), raw_fixture()[1], exp2, a2, att2),
                 "other_head": (raw_fixture()[0], raw_fixture()[1], dict(exp2, head_sha="0" * 40), a2, att2)}
        for name, args in cases.items():
            with self.subTest(name):
                self.assertFalse(self.check(*args)["format_ok"])

    def test_gpt009_raw_artifact_duplicate_ids_and_count_mismatch_rejected(self):
        m, f, e, a, t = raw_fixture()
        dup = dict(m, requests=m["requests"][:-1] + [dict(m["requests"][-1], request_id="r00")])
        rep = self.check(dup, f, e, a, t)
        self.assertFalse(rep["format_ok"]); self.assertTrue(any("duplicate request_id" in x for x in rep["errors"]))
        two_ok = dict(m, requests=m["requests"][:3] + [dict(m["requests"][3], arm="llm_baseline"), dict(m["requests"][4], arm="llm_baseline")])
        rep = self.check(two_ok, f, e, a, t)
        self.assertTrue(any("second successful response" in x for x in rep["errors"]))
        for name, mm in {"count_high": dict(m, request_count=6), "count_low": dict(m, request_count=4),
                         "failures_hidden": dict(m, failure_count=0, success_count=5),
                         "dropped_failed_request": dict(m, requests=[r for r in m["requests"] if r["http_status"] == 200])}.items():
            with self.subTest(name):
                self.assertFalse(self.check(mm, f, e, a, t)["format_ok"])
        # a retried request (429 then 200 for the same question/arm) is allowed and counted as a failure record
        self.assertTrue(self.check(m, f, e, a, t)["format_ok"])

    def test_gpt009_raw_artifact_missing_fields_rejected(self):
        m, f, e, a, t = raw_fixture()
        for k in ra.MANIFEST_KEYS:
            with self.subTest(manifest=k):
                self.assertFalse(self.check({x: v for x, v in m.items() if x != k}, f, e, a, t)["format_ok"])
        for k in ra.REQUEST_KEYS + ("provider_response_id", "usage"):
            with self.subTest(request=k):
                reqs = [dict((x, v) for x, v in m["requests"][0].items() if x != k)] + m["requests"][1:]
                self.assertFalse(self.check(dict(m, requests=reqs), f, e, a, t)["format_ok"])
        no_err = [m["requests"][0], m["requests"][1], {x: v for x, v in m["requests"][2].items() if x != "error"}] + m["requests"][3:]
        self.assertFalse(self.check(dict(m, requests=no_err), f, e, a, t)["format_ok"])
        # body/manifest disagreement and tampered or unlisted files
        bad_id = [dict(m["requests"][0], provider_response_id="gen-other")] + m["requests"][1:]
        self.assertFalse(self.check(dict(m, requests=bad_id), f, e, a, t)["format_ok"])
        self.assertFalse(self.check(m, dict(f, **{"raw/r00.response.json": b"{}"}), e, a, t)["format_ok"])
        self.assertFalse(self.check(m, dict(f, **{"raw/extra.json": b"{}"}), e, a, t)["format_ok"])
        self.assertFalse(self.check(m, {k: v for k, v in f.items() if k != "raw/r01.request.json"}, e, a, t)["format_ok"])

    def test_gpt009_raw_artifact_secrets_and_headers_rejected_without_echo(self):
        m, f, e, a, t = raw_fixture()
        fake_or = "sk-or-v1-" + "0123456789abcdef" * 4  # synthetic, not a real key
        fake_bearer = "Bearer " + "abcDEF0123456789" * 2
        for name, secret in {"openrouter_key": fake_or, "bearer": fake_bearer, "github_pat": "ghp_" + "A1b2C3d4" * 5}.items():
            with self.subTest(name):
                req = json.dumps({"model": MODEL, "messages": [{"role": "user", "content": "x"}], "note": secret}).encode()
                ff = dict(f, **{"raw/r00.request.json": req})
                mm = dict(m, files=dict(m["files"], **{"raw/r00.request.json": hashlib.sha256(req).hexdigest()}))
                rep = self.check(mm, ff, e, a, t)
                self.assertFalse(rep["format_ok"]); self.assertTrue(any("secret-like text" in x for x in rep["errors"]))
                self.assertNotIn(secret, json.dumps(rep))  # the finding never repeats the secret
        hdr = json.dumps({"model": MODEL, "messages": [], "headers": {"X-Title": "praxis"}}).encode()
        ff = dict(f, **{"raw/r00.request.json": hdr})
        mm = dict(m, files=dict(m["files"], **{"raw/r00.request.json": hashlib.sha256(hdr).hexdigest()}))
        rep = self.check(mm, ff, e, a, t)
        self.assertTrue(any("forbidden header/token field" in x for x in rep["errors"]))
        rep = self.check(dict(m, requests=[dict(m["requests"][0], headers={"a": "b"})] + m["requests"][1:]), f, e, a, t)
        self.assertFalse(rep["format_ok"])
        self.assertNotIn("raw_artifact", pf.__dict__)  # validator is not wired into audit_proof / strict output


BUDGET = {"model": MODEL, "max_requests": 4, "max_questions": 2, "question_ids": ["q00", "q01"],
          "arms": ["llm_baseline", "llm_candidate"], "max_tokens": 12000}


def budget_fixture():
    """raw_fixture without the 429 retry: exactly 2 questions x 2 arms = 4 requests (within README's four-request cap)."""
    m, f, e, a, t = raw_fixture()
    reqs = [r for r in m["requests"] if r["request_id"] != "r02"]
    f = {k: v for k, v in f.items() if not k.startswith("raw/r02.")}
    m = dict(m, requests=reqs, request_count=4, success_count=4, failure_count=0,
             files={k: v for k, v in m["files"].items() if not k.startswith("raw/r02.")})
    return m, f, e, a, t


def add_request(m, f, rid, q, arm, status=200, body=None, start="2026-12-20T01:10:00Z", end="2026-12-20T01:10:30Z", model=MODEL):
    """Append one request record + files (hashes kept consistent so only the budget, not the format, is at issue)."""
    body = body if body is not None else {"model": model, "max_tokens": 12000, "messages": [{"role": "user", "content": "fixture %s %s" % (q, arm)}]}
    usage = {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0}
    rp, sp = "raw/%s.request.json" % rid, "raw/%s.response.json" % rid
    req = json.dumps(body).encode()
    resp = (json.dumps({"id": "gen-" + rid, "model": model, "usage": usage, "choices": []}) if status == 200
            else json.dumps({"error": {"code": status}})).encode()
    r = {"request_id": rid, "question_id": q, "arm": arm, "model": model, "http_status": status, "started_at": start,
         "completed_at": end, "request_path": rp, "response_path": sp}
    r.update({"provider_response_id": "gen-" + rid, "usage": usage} if status == 200 else {"error": "HTTP %d" % status})
    f = dict(f, **{rp: req, sp: resp})
    ok = m["success_count"] + (status == 200)
    m = dict(m, requests=m["requests"] + [r], request_count=m["request_count"] + 1, success_count=ok,
             failure_count=m["failure_count"] + (status != 200), files=dict(m["files"], **{rp: hashlib.sha256(req).hexdigest(), sp: hashlib.sha256(resp).hexdigest()}))
    return m, f


def set_body(m, f, rid, body):
    path = "raw/%s.request.json" % rid
    data = json.dumps(body).encode()
    return dict(m, files=dict(m["files"], **{path: hashlib.sha256(data).hexdigest()})), dict(f, **{path: data})


class RawArtifactBudgetGPT010(unittest.TestCase):
    """GPT-010: budget audit separated from format/binding; offline counterexamples, fake data, zero model calls."""

    def run_(self, m, f, e, a, t, budget=BUDGET):
        rep = ra.validate_raw_artifact(m, f, e, a, t, budget=budget)
        self.assertEqual((rep["evidence_level"], rep["strict"], rep["llm_output_provenance_verified"]), ("exploratory", False, False))
        self.assertEqual((rep["budget"]["evidence_level"], rep["budget"]["strict"]), ("exploratory", False))
        self.assertEqual(rep["ok"], rep["format_ok"] and rep["budget_ok"])
        return rep

    def over(self, rep, text):
        self.assertTrue(rep["format_ok"], rep["errors"])  # the format check alone would have passed
        self.assertFalse(rep["budget_ok"]); self.assertFalse(rep["ok"])
        self.assertTrue(any(text in x for x in rep["budget_errors"]), rep["budget_errors"])

    def test_gpt010_within_budget_fixture_ok_but_exploratory(self):
        m, f, e, a, t = budget_fixture()
        body = lambda r: {"model": MODEL, "max_tokens": 12000, "messages": [{"role": "user", "content": "fixture %s %s" % (r["question_id"], r["arm"])}]}
        for r in m["requests"]:
            m, f = set_body(m, f, r["request_id"], body(r))
        rep = self.run_(m, f, e, a, t)
        self.assertTrue(rep["ok"], (rep["errors"], rep["budget_errors"]))
        self.assertEqual((rep["budget"]["request_total"], rep["budget"]["questions"]), (4, ["q00", "q01"]))

    def test_gpt010_unpinned_budget_fails_closed(self):
        m, f, e, a, t = budget_fixture()
        for b in (None, {}, {"model": MODEL, "max_requests": 4}, dict(BUDGET, max_requests=0), dict(BUDGET, max_questions="2")):
            with self.subTest(b=b):
                rep = self.run_(m, f, e, a, t, budget=b)
                self.assertTrue(rep["format_ok"]); self.assertFalse(rep["budget_ok"]); self.assertFalse(rep["ok"])

    def test_gpt010_fifth_request_over_budget(self):
        b = dict(BUDGET, max_tokens=None)
        # (a) GPT-009 retry fixture: 4 successes + 1 preserved 429 = 5 provider calls; format ok, budget not
        self.over(self.run_(*raw_fixture(), budget=b), "5 requests")
        # (b) a fifth call (failed HTTP 500) on an already-used question/arm still counts against the cap
        m, f, e, a, t = budget_fixture()
        m, f = add_request(m, f, "r09", "q00", "llm_candidate", status=500)
        self.over(self.run_(m, f, e, a, t, budget=b), "> max_requests 4")
        # (c) self-reported count above cap is flagged by budget even though format also rejects the mismatch
        m, f, e, a, t = budget_fixture()
        rep = self.run_(dict(m, request_count=5), f, e, a, t, budget=b)
        self.assertFalse(rep["format_ok"]); self.assertTrue(any("over budget" in x for x in rep["budget_errors"]))

    def test_gpt010_third_question_over_budget(self):
        m, f, e, a, t = budget_fixture()
        m, f = add_request(m, f, "r09", "q02", "llm_baseline")
        b = dict(BUDGET, max_requests=6, question_ids=None, max_tokens=None)  # isolate the question cap from the request cap
        self.over(self.run_(m, f, e, a, t, budget=b), "3 distinct questions > max_questions 2")
        rep = self.run_(m, f, e, a, t, budget=dict(b, max_questions=3, question_ids=["q00", "q01"]))
        self.over(rep, "question q02 not in pinned question_ids")

    def test_gpt010_request_outside_attempt_window(self):
        b = dict(BUDGET, max_tokens=None)
        cases = {"started_before_run_started_at": dict(started_at="2026-12-20T00:58:00Z"),
                 "completed_after_artifact_created_at": dict(completed_at="2026-12-20T01:21:00Z"),  # still < attempt updated_at
                 "both_after_artifact": dict(started_at="2026-12-20T01:22:00Z", completed_at="2026-12-20T01:23:00Z")}
        for name, over in cases.items():
            with self.subTest(name):
                m, f, e, a, t = budget_fixture()
                m = dict(m, requests=[dict(m["requests"][0], **over)] + m["requests"][1:])
                self.over(self.run_(m, f, e, a, t, budget=b), "outside attempt window")
        m, f, e, a, t = budget_fixture()
        rep = self.run_(m, f, e, a, None, budget=b)  # no attempt evidence: window cannot be audited -> budget fails closed
        self.assertFalse(rep["budget_ok"]); self.assertTrue(any("cannot be audited" in x for x in rep["budget_errors"]))

    def test_gpt010_request_body_model_and_plan_mismatch(self):
        b = dict(BUDGET, max_tokens=None)
        m, f, e, a, t = budget_fixture()
        mm, ff = set_body(m, f, "r00", {"model": "openai/gpt-4o", "messages": [{"role": "user", "content": "x"}]})
        rep = self.run_(mm, ff, e, a, t, budget=b)
        self.over(rep, "request body model != pinned model")
        self.assertTrue(any("request body model != record model" in x for x in rep["budget_errors"]))
        # manifest/record/body all agree on another model: format passes, budget rejects against the PINNED model
        self.over(self.run_(m, f, e, a, t, budget=dict(b, model="other/free-model:free")), "manifest model != pinned model")
        # body unparseable -> model unauditable
        mm, ff = set_body(m, f, "r01", "not-an-object")
        self.over(self.run_(mm, ff, e, a, t, budget=b), "request body missing or not a JSON object")
        # plan: candidate request must carry the pinned instruction; plan_id must match the manifest
        instr = {"llm_candidate": "PLAN-2026-12-13-premise-audit instruction"}
        self.over(self.run_(m, f, e, a, t, budget=dict(b, arm_instructions=instr)), "lacks the pinned instruction")
        good = {"model": MODEL, "messages": [{"role": "system", "content": instr["llm_candidate"]}, {"role": "user", "content": "q"}]}
        for rid in ("r01", "r04"):
            m, f = set_body(m, f, rid, good)
        self.assertTrue(self.run_(m, f, e, a, t, budget=dict(b, arm_instructions=instr))["budget_ok"])
        self.over(self.run_(m, f, e, a, t, budget=dict(b, plan_id="2026-12-13-premise-audit")), "plan_id != pinned plan_id")
        self.assertTrue(self.run_(dict(m, plan_id="2026-12-13-premise-audit"), f, e, a, t,
                                  budget=dict(b, plan_id="2026-12-13-premise-audit"))["budget_ok"])
        # max_tokens above the pinned cap
        m, f, e, a, t = budget_fixture()
        mm, ff = set_body(m, f, "r00", {"model": MODEL, "max_tokens": 64000, "messages": []})
        self.over(self.run_(mm, ff, e, a, t, budget=dict(b, max_tokens=12000)), "max_tokens")

    def test_gpt010_budget_audit_has_no_network_and_is_not_wired_into_freeze(self):
        with patch.object(socket, "socket", side_effect=AssertionError("network used")), \
                patch.object(urllib.request, "urlopen", side_effect=AssertionError("network used")):
            self.run_(*budget_fixture())
        self.assertNotIn("raw_artifact", pf.__dict__)


class ProspectiveFreeze(unittest.TestCase):
    def setUp(self):
        for target, value in (("TRUSTED_REVIEWERS", frozenset({REVIEWER})), ("_utcnow", lambda: pf.ts(AUDIT_NOW))):
            patcher = patch.object(pf, target, value)
            patcher.start(); self.addCleanup(patcher.stop)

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
        self.assertFalse(pf.audit_proof(records, manifest, cdict(late_artifact, comment_created_at="2026-12-14T01:30:00Z"), res)["ok"])  # no body/id
        unrelated = comment_for(manifest, comment_body="hello world, unrelated early comment")
        self.assertFalse(pf.audit_proof(records, manifest, cdict(late_artifact, **unrelated), res)["ok"])
        wrong_digest = comment_for(manifest, comment_body=pf.proof_comment(manifest).replace(manifest["records_sha256"], "0" * 64))
        self.assertFalse(pf.audit_proof(records, manifest, cdict(late_artifact, **wrong_digest), res)["ok"])
        edited = comment_for(manifest, comment_updated_at="2026-12-14T05:00:00Z")
        self.assertFalse(pf.audit_proof(records, manifest, cdict(late_artifact, **edited), res)["ok"])
        self.assertFalse(pf.audit_proof(records, manifest, cdict(late_artifact, **comment_for(manifest, comment_id="")), res)["ok"])
        good = pf.audit_proof(records, manifest, cdict(late_artifact, **comment_for(manifest)), resolutions(records, "2027-01-31T00:00:00Z"))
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
        self.assertFalse(pf.audit_proof(records, manifest, cdict(proof_for(records, manifest, artifact_records_sha256="0" * 64), **comment_for(manifest)), res)["ok"])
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
        api = {"repos/%s/actions/runs/1" % pf.TRUSTED_REPO: {"id": 1, "head_sha": "abc", "status": "completed", "conclusion": "success", "updated_at": "2026-12-14T02:00:02Z"},
               "repos/%s/actions/artifacts/9" % pf.TRUSTED_REPO: {"id": 9, "created_at": "2026-12-14T02:00:00Z", "updated_at": "2026-12-14T02:00:01Z",
                                                 "expired": False, "workflow_run": {"id": 1, "head_sha": "abc"}},
               "repos/%s/issues/comments/77" % pf.TRUSTED_REPO: {"id": 77, "created_at": "2026-12-14T01:30:00Z", "updated_at": "2026-12-14T01:30:00Z",
                                                "body": pf.proof_comment(manifest)}}
        proof = pf.collect_proof(manifest, pf.TRUSTED_REPO, 1, 9, 77, get_json=api.__getitem__, get_bytes=lambda p: buf.getvalue())
        self.assertEqual(proof["artifact_uploaded_at"], "2026-12-14T02:00:01Z")
        self.assertIsInstance(proof, pf.CollectedProof)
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
        src = {"outcome_known_source_url": "https://example.invalid/public", "outcome_known_source_sha256": "cd" * 32}
        counter = [dict(x, outcome_known_at="2026-12-14T10:00:00Z", **src) for x in base]
        rep = pf.audit_proof(records, manifest, with_reviews(proof, counter), counter)
        self.assertFalse(rep["ok"]); self.assertEqual(rep["strict_ids"], [])
        self.assertTrue(any("outcome already public" in e for e in rep["errors"]))
        unknown = pf.audit_proof(records, manifest, proof, base)  # outcome_known_at unknown
        self.assertTrue(unknown["ok"], unknown["errors"])
        self.assertEqual(unknown["strict_ids"], []); self.assertEqual(len(unknown["sensitivity_ids"]), len(records))
        known = [dict(x, outcome_known_at="2026-12-14T10:45:00Z", **src) for x in base[:4]] + base[4:]
        mixed = pf.audit_proof(records, manifest, with_reviews(proof, known), known)
        self.assertTrue(mixed["ok"], mixed["errors"])
        self.assertEqual(len(mixed["strict_ids"]), 4); self.assertEqual(len(mixed["sensitivity_ids"]), len(records) - 4)
        self.assertEqual(set(mixed["proof_status"].values()), {"committed_before_outcome_known", "committed_before_resolution"})
        rows = pf.benchmark_rows(records, known, mixed, candidate="frozen_calibrator", baseline="market_raw")
        self.assertEqual(len(rows), 4); self.assertTrue(all(r["strict"] and r["prospective"] for r in rows))
        both = pf.benchmark_rows(records, known, mixed, candidate="frozen_calibrator", baseline="market_raw", include_sensitivity=True)
        self.assertEqual(len(both), len(records)); self.assertEqual(sum(r["strict"] for r in both), 4)
        late = [dict(base[0], outcome_known_at="2026-12-14T12:00:00Z", **src)] + base[1:]
        self.assertFalse(pf.audit_proof(records, manifest, with_reviews(proof, late), late)["ok"])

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
            rc, out = run("--proof-json", d + "/proof.json", "--include-sensitivity")  # offline JSON: unverified only
            self.assertEqual(rc, 0); rows = [json.loads(x) for x in out.splitlines()]
            self.assertEqual(len(rows), 3)  # LLM arms: selected subset only
            self.assertFalse(any(r["prospective"] or r["strict"] for r in rows))
            self.assertEqual({r["proof_status"] for r in rows}, {"unverified"})
            rc, out = run("--allow-unproven", "--candidate", "frozen_calibrator", "--baseline", "market_raw")
            self.assertEqual(rc, 0); rows = [json.loads(x) for x in out.splitlines()]
            self.assertEqual(len(rows), 12); self.assertFalse(any(r["prospective"] for r in rows))
            # tamper -> nonzero and no data
            t = Path(d, pf.RECORDS_FILE); t.write_text(t.read_text().replace('"market_raw":0.05', '"market_raw":0.99', 1))
            for a in (["--allow-unproven"], ["--proof-json", d + "/proof.json"]):
                rc, out = run(*a)
                self.assertNotEqual(rc, 0); self.assertNotIn('"id"', out)
            t.write_text(pf.records_text(records))
            Path(d, "res_dup.jsonl").write_text("".join(json.dumps(x) + "\n" for x in res + res[:1]))
            out = io.StringIO()
            with redirect_stdout(out):
                rc = pf.main(["benchmark-rows", d, d + "/res_dup.jsonl", "--proof-json", d + "/proof.json"])
            self.assertNotEqual(rc, 0); self.assertNotIn('"id"', out.getvalue())
            out = io.StringIO()  # trusted (API) path with a late artifact: rejected, no data
            with patch.object(pf, "collect_proof", return_value=proof_for(records, manifest, uploaded="2027-02-01T00:00:00Z")), redirect_stdout(out):
                rc = pf.main(["benchmark-rows", d, d + "/res.jsonl", "--repo", pf.TRUSTED_REPO, "--run-id", "1", "--artifact-id", "9"])
            self.assertNotEqual(rc, 0); self.assertNotIn('"id"', out.getvalue())

    # ----- GPT-006 P0: handwritten consistent proof must never yield strict output -----
    def _cli(self, d, *a):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = pf.main(list(a))
        return rc, out.getvalue()

    def test_gpt006_handwritten_consistent_proof_never_strict(self):
        records, manifest = build()
        res = resolutions(records, known="2027-01-31T00:00:00Z")
        forged = dict(proof_for(records, manifest, uploaded="2026-12-14T02:00:00Z"))  # plain dict == JSON from disk
        rep = pf.audit_proof(records, manifest, forged, res)
        self.assertFalse(rep["trusted"]); self.assertEqual(rep["strict_ids"], []); self.assertEqual(rep["sensitivity_ids"], [])
        with tempfile.TemporaryDirectory() as d:
            pf.write_freeze(d, records, manifest)
            Path(d, "res.jsonl").write_text("".join(json.dumps(x) + "\n" for x in res))
            Path(d, "forged.json").write_text(json.dumps(forged))
            for extra in (["--include-sensitivity"], []):
                rc, out = self._cli(d, "benchmark-rows", d, d + "/res.jsonl", "--proof-json", d + "/forged.json",
                                    "--candidate", "frozen_calibrator", "--baseline", "market_raw", *extra)
                rows = [json.loads(x) for x in out.splitlines()]
                self.assertEqual(rc, 0); self.assertEqual(len(rows), 12)
                self.assertFalse(any(r["strict"] or r["prospective"] for r in rows))  # unverified only
            rc, out = self._cli(d, "audit-proof", d, d + "/res.jsonl", "--proof-json", d + "/forged.json")
            self.assertFalse(json.loads(out)["trusted"])
            # trusted path re-fetches from the API now; a failing API means no output at all
            def boom(*a, **k):
                raise pf.subprocess.CalledProcessError(1, "gh")
            with patch.object(pf, "collect_proof", side_effect=boom):
                rc, out = self._cli(d, "benchmark-rows", d, d + "/res.jsonl", "--repo", pf.TRUSTED_REPO, "--run-id", "1", "--artifact-id", "9")
            self.assertNotEqual(rc, 0); self.assertNotIn('"id"', out)
            # API evidence that verifies -> strict rows (API faked)
            api = ["--candidate", "frozen_calibrator", "--baseline", "market_raw", "--repo", pf.TRUSTED_REPO, "--run-id", "1", "--artifact-id", "9"]
            with patch.object(pf, "collect_proof", return_value=proof_for(records, manifest)):
                rc, out = self._cli(d, "benchmark-rows", d, d + "/res.jsonl", *api)  # no review records: nothing strict
                self.assertEqual((rc, out), (0, ""))
                rc, out = self._cli(d, "benchmark-rows", d, d + "/res.jsonl", *api, "--include-sensitivity")
                rows = [json.loads(x) for x in out.splitlines()]
                self.assertEqual(len(rows), 12); self.assertFalse(any(r["strict"] for r in rows))
                Path(d, "rev.jsonl").write_text("".join(json.dumps(x) + "\n" for x in reviews_for(res)))
                rc, out = self._cli(d, "benchmark-rows", d, d + "/res.jsonl", *api, "--source-reviews", d + "/rev.jsonl")
                self.assertEqual((rc, out), (0, ""))  # GPT-008: local review JSONL is only "claimed" -> never strict
            with patch.object(pf, "collect_proof", return_value=with_reviews(proof_for(records, manifest), res)):
                rc, out = self._cli(d, "benchmark-rows", d, d + "/res.jsonl", *api, "--review-comment-id", "900")
            rows = [json.loads(x) for x in out.splitlines()]
            self.assertEqual(rc, 0); self.assertEqual(len(rows), 12); self.assertTrue(all(r["strict"] and r["prospective"] for r in rows))
            # a different repo is never trusted even through the API path
            with patch.object(pf, "collect_proof", return_value=proof_for(records, manifest, repo="evil/fork")):
                rc, out = self._cli(d, "benchmark-rows", d, d + "/res.jsonl", "--repo", "evil/fork", "--run-id", "1", "--artifact-id", "9")
            self.assertNotEqual(rc, 0); self.assertNotIn('"id"', out)

    def test_gpt006_outcome_known_requires_public_source(self):
        records, manifest = build()
        proof = proof_for(records, manifest, uploaded="2026-12-14T10:30:00Z")
        base = resolutions(records, resolved="2026-12-14T11:00:00Z")
        unsourced = [dict(x, outcome_known_at="2026-12-14T10:45:00Z") for x in base]
        rep = pf.audit_proof(records, manifest, proof, unsourced)
        self.assertTrue(rep["ok"]); self.assertEqual(rep["strict_ids"], []); self.assertEqual(len(rep["outcome_known_unsourced_ids"]), 12)
        for bad in ({"outcome_known_source_url": "http://x.invalid/a", "outcome_known_source_sha256": "cd" * 32},
                    {"outcome_known_source_url": "https://x.invalid/a", "outcome_known_source_sha256": "zz"},
                    {"outcome_known_source_url": "https://x.invalid/a"}):
            rep = pf.audit_proof(records, manifest, proof, [dict(x, outcome_known_at="2026-12-14T10:45:00Z", **bad) for x in base])
            self.assertEqual(rep["strict_ids"], [], bad)
        good = resolutions(records, resolved="2026-12-14T11:00:00Z", known="2026-12-14T10:45:00Z")
        self.assertEqual(len(pf.audit_proof(records, manifest, with_reviews(proof, good), good)["strict_ids"]), 12)

    def test_gpt006_plan_hash_is_not_a_substitute_for_raw_prompt_output(self):
        def arbitrary_hash(llm):
            for r in llm.values():
                for a in r["arms"].values():
                    a["output_sha256"] = "ab" * 32  # any 64-hex string, raw text untouched
        records, _ = build(mutate=arbitrary_hash)
        self.assertEqual({r["llm_status"] for r in records if r["llm_selected"]}, {"missing"})
        def no_raw(llm):
            for r in llm.values():
                for a in r["arms"].values():
                    del a["raw_prompt"], a["raw_output"]
        self.assertEqual({r["llm_status"] for r in build(mutate=no_raw)[0] if r["llm_selected"]}, {"missing"})
        cases = {"model_swapped": lambda a: a.update(raw_output=raw_for(a["forecast"], model="other/model:free"), output_sha256=pf.sha256_text(raw_for(a["forecast"], model="other/model:free"))),
                 "forecast_differs": lambda a: a.update(raw_output=raw_for(0.9), output_sha256=pf.sha256_text(raw_for(0.9))),
                 "usage_cost": lambda a: a.update(raw_output=raw_for(a["forecast"], cost=0.01), output_sha256=pf.sha256_text(raw_for(a["forecast"], cost=0.01))),
                 "prompt_hash": lambda a: a.update(prompt_sha256="ab" * 32),
                 "garbage_output": lambda a: a.update(raw_output="not json", output_sha256=pf.sha256_text("not json"))}
        for name, mut in cases.items():
            def m(llm, mut=mut):
                for r in llm.values():
                    mut(r["arms"]["candidate"])
            with self.subTest(name):
                recs = build(mutate=m)[0]
                self.assertTrue(all(r["llm_status"] == "partial" and r["arms"]["llm_candidate"] is None for r in recs if r["llm_selected"]))
        # tamper after the freeze: validate re-checks raw text
        records, manifest = build()
        sel = next(r for r in records if r["llm_selected"])
        sel["llm_arms"]["llm_baseline"]["raw_output"] = raw_for(0.1)
        self.assertFalse(pf.validate(records, rehash(records, manifest))["ok"])

    def test_gpt006_llm_arms_need_server_time_plan_before_runs(self):
        records, manifest = build()
        res = resolutions(records, known="2027-01-31T00:00:00Z")
        base = proof_for(records, manifest)
        ok = cdict(base, **llm_proof(manifest))
        rv = review_comments(res)
        rep = pf.audit_proof(records, manifest, cdict(ok, **rv), res)
        self.assertTrue(rep["ok"], rep["errors"]); self.assertTrue(rep["llm_run_timing_verified"])
        # GPT-007: timing alone is not a real-LLM main analysis; output provenance is not bound to a run artifact yet
        self.assertFalse(rep["llm_output_provenance_verified"]); self.assertFalse(rep["llm_verified"])
        rows = pf.benchmark_rows(records, res, rep)
        self.assertTrue(rows and all(r["strict"] and r["prospective"] for r in rows))
        self.assertFalse(any(r["llm_main_analysis"] for r in rows))
        # no plan evidence: market/calibrator arms may stay strict, LLM comparisons become unverified
        rep = pf.audit_proof(records, manifest, cdict(base, **rv), res)
        self.assertFalse(rep["llm_verified"]); self.assertFalse(rep["llm_run_timing_verified"])
        llm_rows = pf.benchmark_rows(records, res, rep)
        self.assertTrue(llm_rows and not any(r["strict"] or r["prospective"] for r in llm_rows))
        self.assertTrue(all(r["strict"] for r in pf.benchmark_rows(records, res, rep, candidate="frozen_calibrator", baseline="market_raw")))
        for name, mod in {"plan_after_run_start": dict(plan_at="2026-12-14T01:06:00Z"),
                          "plan_equals_run_start": dict(plan_at="2026-12-14T01:05:00Z"),
                          "run_ends_before_arm": dict(updated="2026-12-14T01:09:00Z")}.items():
            with self.subTest(name):
                rep = pf.audit_proof(records, manifest, cdict(base, **llm_proof(manifest, **mod)), res)
                self.assertFalse(rep["ok"]); self.assertFalse(rep["llm_verified"]); self.assertFalse(rep["llm_run_timing_verified"])
        lp = llm_proof(manifest)
        for name, mod in {"edited": {"plan_comment_updated_at": "2026-12-14T09:00:00Z"},
                          "wrong_hash": {"plan_comment_body": pf.plan_comment(manifest).replace(manifest["plan_commitment_sha256"], "0" * 64)},
                          "run_failed": {"llm_runs": {"1001": dict(lp["llm_runs"]["1001"], conclusion="failure")}},
                          "run_missing": {"llm_runs": {}}}.items():
            with self.subTest(name):
                rep = pf.audit_proof(records, manifest, cdict(base, **dict(lp, **mod)), res)
                self.assertFalse(rep["ok"] and rep["llm_run_timing_verified"])

    def test_gpt007_arbitrary_https_url_and_zero_digest_is_not_strict(self):
        """Counterexample for 18021ff: a made-up HTTPS URL + 64 zeros used to make a self-declared date strict."""
        records, manifest = build()
        proof = proof_for(records, manifest, uploaded="2026-12-14T10:30:00Z")
        fake = [dict(x, outcome_known_at="2026-12-14T10:45:00Z", outcome_known_source_url="https://does-not-exist.invalid/x",
                     outcome_known_source_sha256="0" * 64) for x in resolutions(records, resolved="2026-12-14T11:00:00Z")]
        rep = pf.audit_proof(records, manifest, proof, fake)
        self.assertTrue(rep["ok"]); self.assertEqual(rep["strict_ids"], [])
        self.assertEqual(len(rep["sensitivity_ids"]), 12); self.assertEqual(set(rep["outcome_source_status"].values()), {"unverified"})
        rows = pf.benchmark_rows(records, fake, rep, candidate="frozen_calibrator", baseline="market_raw")
        self.assertEqual(rows, [])  # nothing strict is emitted by default
        sens = pf.benchmark_rows(records, fake, rep, candidate="frozen_calibrator", baseline="market_raw", include_sensitivity=True)
        self.assertTrue(len(sens) == 12 and not any(r["strict"] for r in sens))
        # offline (untrusted) proof: even with a perfect review record nothing is strict
        offline = pf.audit_proof(records, manifest, dict(proof), fake, source_reviews=reviews_for(fake))
        self.assertEqual(offline["strict_ids"], [])

    def test_gpt007_review_must_match_digest_time_and_result(self):
        records, manifest = build()
        proof = proof_for(records, manifest, uploaded="2026-12-14T10:30:00Z")
        res = resolutions(records, resolved="2026-12-14T11:00:00Z", known="2026-12-14T10:45:00Z")
        self.assertEqual(len(pf.audit_proof(records, manifest, with_reviews(proof, res), res)["strict_ids"]), 12)
        bad = {"digest": dict(fetched_sha256="ef" * 32), "time": dict(public_at="2026-12-14T10:46:00Z"),
               "result": dict(outcome=2), "url": dict(source_url="https://other.invalid/x"), "no_reviewer": dict(login=""),
               "no_evidence": dict(evidence_ref=None), "no_reviewed_at": dict(created="not-a-time")}
        for name, over in bad.items():
            with self.subTest(name):
                rep = pf.audit_proof(records, manifest, with_reviews(proof, res, **over), res)
                self.assertEqual(rep["strict_ids"], []); self.assertEqual(len(rep["sensitivity_ids"]), 12)
        flipped = review_comments([dict(x, outcome=1 - x["outcome"]) for x in res])
        self.assertEqual(pf.audit_proof(records, manifest, cdict(proof, **flipped), res)["strict_ids"], [])
        # review matching only some questions upgrades only those
        part = pf.audit_proof(records, manifest, with_reviews(proof, res[:3]), res)
        self.assertEqual(len(part["strict_ids"]), 3)

    def test_gpt007_no_first_public_time_means_sensitivity_only(self):
        records, manifest = build()
        res = resolutions(records, resolved="2026-12-14T11:00:00Z")
        rep = pf.audit_proof(records, manifest, proof_for(records, manifest, uploaded="2026-12-14T10:30:00Z"), res, source_reviews=[])
        self.assertTrue(rep["ok"]); self.assertEqual(rep["strict_ids"], []); self.assertEqual(len(rep["sensitivity_ids"]), 12)

    # ----- GPT-008: claimed (local, self-asserted) vs authenticated (API-fetched comment) source reviews -----
    def _strict_setup(self):
        records, manifest = build()
        proof = proof_for(records, manifest, uploaded="2026-12-14T10:30:00Z")
        res = resolutions(records, resolved="2026-12-14T11:00:00Z", known="2026-12-14T10:45:00Z")
        return records, manifest, proof, res

    def test_gpt008_duplicate_reviews_rejected_not_overwritten(self):
        """Counterexample on f3dfc5d: a conflicting review followed by a matching one for q00 was silently overwritten
        by the dict (last wins) -> q00 strict, ok=True, order-dependent. Now any duplicate is a hard error."""
        records, manifest, proof, res = self._strict_setup()
        good = reviews_for(res)
        conflict = [dict(good[0], outcome=1 - good[0]["outcome"], reviewer="someone-else")]
        for name, rv in {"conflict_first": conflict + good, "conflict_last": good + conflict,
                         "identical_dup": good + good[:1]}.items():
            with self.subTest(name):
                rep = pf.audit_proof(records, manifest, with_reviews(proof, res), res, source_reviews=rv)
                self.assertFalse(rep["ok"]); self.assertTrue(any("q00: 2 claimed source reviews" in e for e in rep["errors"]))
        rep = pf.audit_proof(records, manifest, with_reviews(proof, res), res, source_reviews=conflict + good)
        self.assertTrue(any("q00: conflicting source reviews" in e for e in rep["errors"]))
        # duplicate authenticated comments for one question (even identical) are rejected too
        rc = review_comments(res)
        dup = cdict(proof, review_comments=rc["review_comments"] + [dict(rc["review_comments"][0], id="999")],
                    review_evidence=rc["review_evidence"])
        rep = pf.audit_proof(records, manifest, dup, res)
        self.assertFalse(rep["ok"]); self.assertTrue(any("q00: 2 authenticated source reviews" in e for e in rep["errors"]))
        # claimed and authenticated disagreeing on content -> conflict error
        rep = pf.audit_proof(records, manifest, with_reviews(proof, res), res, source_reviews=conflict)
        self.assertFalse(rep["ok"]); self.assertTrue(any("q00: conflicting source reviews" in e for e in rep["errors"]))
        # a consistent local review alongside the authenticated one is fine
        rep = pf.audit_proof(records, manifest, with_reviews(proof, res), res, source_reviews=good)
        self.assertTrue(rep["ok"], rep["errors"]); self.assertEqual(len(rep["strict_ids"]), 12)

    def test_gpt008_local_jsonl_never_authenticated_even_if_perfect(self):
        records, manifest, proof, res = self._strict_setup()
        rep = pf.audit_proof(records, manifest, proof, res, source_reviews=reviews_for(res))
        self.assertTrue(rep["ok"], rep["errors"])
        self.assertEqual(len(rep["source_review_claimed_ids"]), 12); self.assertEqual(rep["source_review_authenticated_ids"], [])
        self.assertEqual(rep["strict_ids"], []); self.assertEqual(len(rep["sensitivity_ids"]), 12)
        self.assertEqual(set(rep["outcome_source_status"].values()), {"claimed"})
        self.assertEqual(pf.benchmark_rows(records, res, rep, candidate="frozen_calibrator", baseline="market_raw"), [])
        # a local record naming an allow-listed reviewer and a pinned evidence URL is still only claimed
        forged = reviews_for(res, reviewer=REVIEWER, evidence_ref="https://github.com/%s/blob/%s/x" % (pf.TRUSTED_REPO, EVIDENCE_SHA))
        self.assertEqual(pf.audit_proof(records, manifest, proof, res, source_reviews=forged)["strict_ids"], [])
        # hand-written review_comments in an offline proof JSON (plain dict) are never authenticated
        offline = dict(with_reviews(proof, res))
        rep = pf.audit_proof(records, manifest, offline, res)
        self.assertEqual(rep["source_review_authenticated_ids"], []); self.assertEqual(rep["strict_ids"], [])

    def test_gpt008_comment_review_authenticated_via_collect_proof(self):
        records, manifest = build()
        archived = b"<html>archived source page: event resolved</html>"
        digest = hashlib.sha256(archived).hexdigest()
        res = [dict(x, outcome_known_source_sha256=digest) for x in
               resolutions(records, resolved="2026-12-14T11:00:00Z", known="2026-12-14T10:45:00Z")][:2]
        with tempfile.TemporaryDirectory() as d:
            pf.write_freeze(d, records, manifest)
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                z.writestr(pf.RECORDS_FILE, (Path(d) / pf.RECORDS_FILE).read_text())
                z.writestr(pf.MANIFEST_FILE, (Path(d) / pf.MANIFEST_FILE).read_text())
        R = pf.TRUSTED_REPO
        api = {"repos/%s/actions/runs/1" % R: {"id": 1, "head_sha": "abc", "status": "completed", "conclusion": "success", "updated_at": "2026-12-14T10:30:00Z"},
               "repos/%s/actions/artifacts/9" % R: {"id": 9, "created_at": "2026-12-14T10:29:00Z", "updated_at": "2026-12-14T10:29:30Z",
                                                  "expired": False, "workflow_run": {"id": 1, "head_sha": "abc"}},
               "repos/%s/contents/praxis/evidence/src.html?ref=%s" % (R, EVIDENCE_SHA): {
                   "encoding": "base64", "content": base64.b64encode(archived).decode()}}
        ref = "https://github.com/%s/blob/%s/praxis/evidence/src.html" % (R, EVIDENCE_SHA)
        for c in review_comments(res, ref=ref)["review_comments"]:
            api["repos/%s/issues/comments/%s" % (R, c["id"])] = {"id": int(c["id"]), "user": {"login": c["login"]},
                "html_url": c["html_url"], "created_at": c["created_at"], "updated_at": c["updated_at"], "body": c["body"]}
        calls = []
        get = lambda p: calls.append(p) or api[p]
        proof = pf.collect_proof(manifest, R, 1, 9, get_json=get, get_bytes=lambda p: buf.getvalue(), review_comment_ids=["900", "901"])
        self.assertEqual(proof["review_evidence"], {ref: digest})
        self.assertEqual(sum("contents/" in p for p in calls), 1)  # same pinned blob fetched once
        rep = pf.audit_proof(records, manifest, proof, res)
        self.assertTrue(rep["ok"], rep["errors"])
        self.assertEqual(rep["source_review_authenticated_ids"], ["q00", "q01"]); self.assertEqual(rep["strict_ids"], ["q00", "q01"])
        # the blob at the pinned commit differs from the claimed digest -> not authenticated
        api["repos/%s/contents/praxis/evidence/src.html?ref=%s" % (R, EVIDENCE_SHA)]["content"] = base64.b64encode(b"other").decode()
        proof = pf.collect_proof(manifest, R, 1, 9, get_json=api.__getitem__, get_bytes=lambda p: buf.getvalue(), review_comment_ids=["900"])
        rep = pf.audit_proof(records, manifest, proof, res)
        self.assertEqual(rep["strict_ids"], []); self.assertIn("sha256", rep["review_comments_rejected"]["900"])

    def test_gpt008_edited_unlisted_or_mutable_review_not_authenticated(self):
        records, manifest, proof, res = self._strict_setup()
        R = pf.TRUSTED_REPO
        cases = {"edited": dict(updated="2027-02-02T00:00:00Z"),
                 "not_allow_listed": dict(login="boray10855010"),
                 "branch_ref_mutable": dict(ref="https://github.com/%s/blob/main/praxis/evidence/x.html" % R),
                 "short_sha_ref": dict(ref="https://github.com/%s/blob/eeeeeee/praxis/evidence/x.html" % R),
                 "other_repo_ref": dict(ref="https://github.com/evil/fork/blob/%s/x.html" % EVIDENCE_SHA),
                 "archive_url": dict(ref="https://web.archive.org/web/20261214/https://example.invalid/public"),
                 "evidence_digest_mismatch": dict(digest="ab" * 32)}
        for name, kw in cases.items():
            with self.subTest(name):
                rep = pf.audit_proof(records, manifest, with_reviews(proof, res, **kw), res)
                self.assertTrue(rep["ok"], rep["errors"]); self.assertEqual(rep["strict_ids"], [])
                self.assertEqual(rep["source_review_authenticated_ids"], []); self.assertEqual(len(rep["review_comments_rejected"]), 12)
        rc = review_comments(res)
        two_lines = [dict(c, body=c["body"] + c["body"]) for c in rc["review_comments"]]
        other_repo = [dict(c, html_url="https://github.com/evil/fork/pull/1#issuecomment-1") for c in rc["review_comments"]]
        for name, cs in {"two_review_lines": two_lines, "comment_elsewhere": other_repo}.items():
            with self.subTest(name):
                rep = pf.audit_proof(records, manifest, cdict(proof, review_comments=cs, review_evidence=rc["review_evidence"]), res)
                self.assertEqual(rep["strict_ids"], [])
        with patch.object(pf, "TRUSTED_REVIEWERS", frozenset()):  # shipped default: nobody authenticates yet
            self.assertEqual(pf.audit_proof(records, manifest, with_reviews(proof, res), res)["strict_ids"], [])
        self.assertEqual(pf.TRUSTED_REVIEWERS, frozenset({REVIEWER}))

    def test_gpt008_reviewed_at_bounds(self):
        records, manifest, proof, res = self._strict_setup()
        for name, created in {"before_public": "2026-12-14T10:40:00Z", "before_resolution": "2026-12-14T10:50:00Z",
                              "future_vs_audit": "2027-03-02T00:00:00Z", "naive": "2027-02-01T00:00:00"}.items():
            with self.subTest(name):
                rep = pf.audit_proof(records, manifest, with_reviews(proof, res, created=created), res)
                self.assertEqual(rep["strict_ids"], []); self.assertEqual(rep["source_review_authenticated_ids"], [])
                local = pf.audit_proof(records, manifest, proof, res, source_reviews=reviews_for(res, reviewed_at=created))
                self.assertEqual(local["source_review_claimed_ids"], [])
        ok = pf.audit_proof(records, manifest, with_reviews(proof, res, created="2026-12-14T11:00:00Z"), res)
        self.assertEqual(len(ok["strict_ids"]), 12)  # boundary: reviewed exactly at resolution is allowed
        self.assertEqual(pf.audit_proof(records, manifest, with_reviews(proof, res), res, now=pf.ts("2027-01-01T00:00:00Z"))["strict_ids"], [])

    # ----- GPT-009: dynamic sources (two snapshots, semantic adjudication) and exclusion reporting -----
    def _semantic(self, res, reviewer_digest, researcher_digest=None, rref=None, rdigest=None, **over):
        """Authenticated-comment fixture where the reviewer's own snapshot differs from the researcher's (dynamic HTML)."""
        rref = rref or "https://github.com/%s/blob/%s/praxis/evidence/researcher.html" % (pf.TRUSTED_REPO, EVIDENCE_SHA)
        body = dict(dict(fetched_sha256=reviewer_digest, researcher_evidence_ref=rref,
                         researcher_snapshot_sha256=researcher_digest or res[0]["outcome_known_source_sha256"],
                         source_consistent=True, adjudication_note="same article; ads/timestamps differ"), **over)
        rc = review_comments(res, digest=reviewer_digest, **body)
        rc["review_evidence"][rref] = rdigest or res[0]["outcome_known_source_sha256"]
        return rc

    def test_gpt009_dynamic_html_reviewer_snapshot_differs(self):
        """Counterexample reproduced on f91ef0a: researcher and blind reviewer download the same dynamic page, bytes differ
        (ad slot, render time). Old code: 0/12 authenticated, ok=True, no exclusion count anywhere. Now the review can be
        adjudicated semantically over two retained, hash-checked snapshots, and exclusions are counted."""
        records, manifest = build()
        researcher = b"<html>result: YES <span>ad-1234</span> generated 10:45:01</html>"
        reviewer = b"<html>result: YES <span>ad-9876</span> generated 11:20:44</html>"
        h_res, h_rev = hashlib.sha256(researcher).hexdigest(), hashlib.sha256(reviewer).hexdigest()
        proof = proof_for(records, manifest, uploaded="2026-12-14T10:30:00Z")
        res = [dict(x, outcome_known_source_sha256=h_res) for x in
               resolutions(records, resolved="2026-12-14T11:00:00Z", known="2026-12-14T10:45:00Z")]
        # byte-identity only (old requirement): excluded, but now visibly counted
        rep = pf.audit_proof(records, manifest, with_reviews(proof, res, fetched_sha256=h_rev, digest=h_rev), res)
        self.assertTrue(rep["ok"], rep["errors"]); self.assertEqual(rep["strict_ids"], [])
        ex = rep["source_review_exclusion"]
        self.assertEqual((ex["reached_source_check"], ex["authenticated"], ex["excluded"], ex["exclusion_rate"]), (12, 0, 12, 1.0))
        self.assertEqual(sum(ex["excluded_by_reason"].values()), 12)
        self.assertTrue(all("semantic adjudication" in k for k in ex["excluded_by_reason"]))
        # semantic adjudication over both snapshots, end-to-end through collect_proof (two blobs fetched + hashed)
        with tempfile.TemporaryDirectory() as d:
            pf.write_freeze(d, records, manifest)
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                z.writestr(pf.RECORDS_FILE, (Path(d) / pf.RECORDS_FILE).read_text())
                z.writestr(pf.MANIFEST_FILE, (Path(d) / pf.MANIFEST_FILE).read_text())
        R = pf.TRUSTED_REPO
        ref = "https://github.com/%s/blob/%s/praxis/evidence/reviewer.html" % (R, EVIDENCE_SHA)
        api = {"repos/%s/actions/runs/1" % R: {"id": 1, "head_sha": "abc", "status": "completed", "conclusion": "success", "updated_at": "2026-12-14T10:30:00Z"},
               "repos/%s/actions/artifacts/9" % R: {"id": 9, "created_at": "2026-12-14T10:29:00Z", "updated_at": "2026-12-14T10:29:30Z",
                                                  "expired": False, "workflow_run": {"id": 1, "head_sha": "abc"}},
               "repos/%s/contents/praxis/evidence/reviewer.html?ref=%s" % (R, EVIDENCE_SHA): {"encoding": "base64", "content": base64.b64encode(reviewer).decode()},
               "repos/%s/contents/praxis/evidence/researcher.html?ref=%s" % (R, EVIDENCE_SHA): {"encoding": "base64", "content": base64.b64encode(researcher).decode()}}
        two = res[:2]
        for c in self._semantic(two, h_rev, ref=ref)["review_comments"]:
            api["repos/%s/issues/comments/%s" % (R, c["id"])] = {"id": int(c["id"]), "user": {"login": c["login"]},
                "html_url": c["html_url"], "created_at": c["created_at"], "updated_at": c["updated_at"], "body": c["body"]}
        proof2 = pf.collect_proof(manifest, R, 1, 9, get_json=api.__getitem__, get_bytes=lambda p: buf.getvalue(), review_comment_ids=["900", "901"])
        self.assertEqual(sorted(proof2["review_evidence"].values()), sorted([h_res, h_rev]))
        rep = pf.audit_proof(records, manifest, proof2, two)
        self.assertTrue(rep["ok"], rep["errors"]); self.assertEqual(rep["strict_ids"], ["q00", "q01"])
        self.assertEqual(rep["source_review_match"], {"q00": "semantic", "q01": "semantic"})
        self.assertEqual(rep["digest_exact_match_ids"], []); self.assertEqual(rep["semantic_adjudicated_ids"], ["q00", "q01"])
        self.assertEqual(rep["source_review_exclusion"]["exclusion_rate"], 0.0)
        # the researcher blob at the pinned commit is not the researcher's snapshot -> not authenticated
        api["repos/%s/contents/praxis/evidence/researcher.html?ref=%s" % (R, EVIDENCE_SHA)]["content"] = base64.b64encode(b"other").decode()
        proof3 = pf.collect_proof(manifest, R, 1, 9, get_json=api.__getitem__, get_bytes=lambda p: buf.getvalue(), review_comment_ids=["900"])
        rep = pf.audit_proof(records, manifest, proof3, two)
        self.assertEqual(rep["strict_ids"], []); self.assertIn("researcher snapshot", rep["review_comments_rejected"]["900"])

    def test_gpt009_semantic_adjudication_requirements(self):
        records, manifest, proof, res = self._strict_setup()
        h_rev = "ab" * 32
        self.assertEqual(len(pf.audit_proof(records, manifest, cdict(proof, **self._semantic(res, h_rev)), res)["strict_ids"]), 12)
        R = pf.TRUSTED_REPO
        cases = {"source_not_consistent": dict(source_consistent=False), "consistent_as_string": dict(source_consistent="true"),
                 "empty_note": dict(adjudication_note=" "), "no_researcher_ref": dict(researcher_evidence_ref=None),
                 "researcher_digest_not_resolution": dict(researcher_snapshot_sha256="ef" * 32),
                 "outcome_differs": dict(outcome=2), "public_time_differs": dict(public_at="2026-12-14T10:46:00Z"),
                 "url_differs": dict(source_url="https://other.invalid/x"), "reviewer_digest_not_hex": dict(fetched_sha256="xyz")}
        for name, over in cases.items():
            with self.subTest(name):
                rep = pf.audit_proof(records, manifest, cdict(proof, **self._semantic(res, h_rev, **over)), res)
                self.assertEqual(rep["strict_ids"], []); self.assertEqual(rep["source_review_exclusion"]["excluded"], 12)
        for name, kw in {"researcher_ref_branch": dict(rref="https://github.com/%s/blob/main/praxis/evidence/r.html" % R),
                         "researcher_blob_mismatch": dict(rdigest="12" * 32)}.items():
            with self.subTest(name):
                rep = pf.audit_proof(records, manifest, cdict(proof, **self._semantic(res, h_rev, **kw)), res)
                self.assertEqual(rep["strict_ids"], []); self.assertEqual(len(rep["review_comments_rejected"]), 12)
        # local JSONL semantic review: still only claimed (sensitivity), never strict
        local = reviews_for(res, fetched_sha256=h_rev, researcher_snapshot_sha256=res[0]["outcome_known_source_sha256"],
                            researcher_evidence_ref="reviews/researcher.html", source_consistent=True, adjudication_note="ok")
        rep = pf.audit_proof(records, manifest, proof, res, source_reviews=local)
        self.assertEqual(len(rep["source_review_claimed_ids"]), 12); self.assertEqual(rep["strict_ids"], [])
        # shipped default (empty allow-list): semantic comments authenticate nothing
        with patch.object(pf, "TRUSTED_REVIEWERS", frozenset()):
            rep = pf.audit_proof(records, manifest, cdict(proof, **self._semantic(res, h_rev)), res)
            self.assertEqual(rep["strict_ids"], []); self.assertEqual(rep["source_review_exclusion"]["exclusion_rate"], 1.0)

    def test_gpt009_exact_flag_conflicts_and_exclusion_report(self):
        records, manifest, proof, res = self._strict_setup()
        exact = review_comments(res[:3])
        sem = self._semantic(res[3:6], "ab" * 32)
        for i, c in enumerate(sem["review_comments"]):
            c["id"] = str(950 + i)
        mixed = cdict(proof, review_comments=exact["review_comments"] + sem["review_comments"],
                      review_evidence=dict(exact["review_evidence"], **sem["review_evidence"]))
        rep = pf.audit_proof(records, manifest, mixed, res)
        self.assertTrue(rep["ok"], rep["errors"]); self.assertEqual(len(rep["strict_ids"]), 6)
        self.assertEqual(rep["digest_exact_match_ids"], ["q00", "q01", "q02"])
        self.assertEqual(rep["semantic_adjudicated_ids"], ["q03", "q04", "q05"])
        ex = rep["source_review_exclusion"]
        self.assertEqual((ex["outcome_known_rows"], ex["authenticated"], ex["excluded"], ex["exclusion_rate"]), (12, 6, 6, 0.5))
        self.assertEqual(ex["excluded_by_reason"], {"no independent review record": 6})
        self.assertEqual(ex["excluded_by_status"], {"claimed": 0, "unverified": 6})
        # offline proof: everything excluded, reason stated
        off = pf.audit_proof(records, manifest, dict(mixed), res)["source_review_exclusion"]
        self.assertEqual(off["excluded"], 12); self.assertIn("offline/untrusted proof: sources cannot be verified", off["excluded_by_reason"])
        # a local review that differs from the authenticated one only in the reviewer's own snapshot digest is no conflict
        local = reviews_for(res[3:4], fetched_sha256="cd" * 32)
        self.assertTrue(pf.audit_proof(records, manifest, cdict(proof, **self._semantic(res[3:4], "ab" * 32)), res, source_reviews=local)["ok"])
        # ...but a different outcome is
        bad = pf.audit_proof(records, manifest, cdict(proof, **self._semantic(res[3:4], "ab" * 32)), res,
                             source_reviews=[dict(local[0], outcome=1 - local[0]["outcome"])])
        self.assertFalse(bad["ok"]); self.assertTrue(any("q03: conflicting source reviews" in e for e in bad["errors"]))

    def test_gpt006_collect_proof_fetches_llm_runs_and_plan_comment(self):
        records, manifest = build()
        with tempfile.TemporaryDirectory() as d:
            pf.write_freeze(d, records, manifest)
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                z.writestr(pf.RECORDS_FILE, (Path(d) / pf.RECORDS_FILE).read_text()); z.writestr(pf.MANIFEST_FILE, (Path(d) / pf.MANIFEST_FILE).read_text())
        R = pf.TRUSTED_REPO
        api = {"repos/%s/actions/runs/1" % R: {"id": 1, "head_sha": "abc", "status": "completed", "conclusion": "success", "updated_at": "2026-12-14T02:00:02Z"},
               "repos/%s/actions/artifacts/9" % R: {"id": 9, "created_at": "2026-12-14T02:00:00Z", "updated_at": "2026-12-14T02:00:01Z", "expired": False, "workflow_run": {"id": 1, "head_sha": "abc"}},
               "repos/%s/issues/comments/55" % R: {"id": 55, "created_at": "2026-12-14T00:45:00Z", "updated_at": "2026-12-14T00:45:00Z", "body": pf.plan_comment(manifest)},
               "repos/%s/actions/runs/1001" % R: {"id": 1001, "status": "completed", "conclusion": "success", "run_started_at": "2026-12-14T01:05:00Z", "updated_at": "2026-12-14T01:12:00Z", "head_sha": "abc"}}
        proof = pf.collect_proof(manifest, R, 1, 9, plan_comment_id=55, records=records, get_json=api.__getitem__, get_bytes=lambda p: buf.getvalue())
        rep = pf.audit_proof(records, manifest, proof, resolutions(records))
        self.assertTrue(rep["ok"] and rep["llm_run_timing_verified"], rep["errors"])
        self.assertFalse(rep["llm_verified"])

    def test_gpt006_artifact_time_not_earlier_than_run_completion(self):
        records, manifest = build()
        res = resolutions(records)
        late_run = proof_for(records, manifest, uploaded="2026-12-14T02:00:00Z", run_updated_at="2026-12-14T09:00:00Z")
        rep = pf.audit_proof(records, manifest, late_run, resolutions(records, resolved="2026-12-14T05:00:00Z"))
        self.assertFalse(rep["ok"])  # committed_at = run completion 09:00 > resolved_at
        self.assertTrue(pf.audit_proof(records, manifest, late_run, res)["committed_at"].startswith("2026-12-14T09:00"))
        for mod in ({"run_status": "in_progress"}, {"run_conclusion": "failure"}, {"run_updated_at": None}, {"artifact_expired": True}):
            self.assertFalse(pf.audit_proof(records, manifest, proof_for(records, manifest, **mod), res)["ok"], mod)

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
                         json.dumps({"model": "nvidia/nemotron-3.5-lightning:free"}), method="POST"), "openrouter.ai")
        with self.assertRaises(model_guard.PaidModelBlocked):
            model_guard.check_outbound("https://openrouter.ai/api/v1/chat/completions", b"not json")

    def test_gpt006_guard_refuses_fallback_scheme_endpoint_method(self):
        url = "https://openrouter.ai/api/v1/chat/completions"
        ok = json.dumps({"model": "nvidia/nemotron-3.5-lightning:free"})
        self.assertEqual(model_guard.check_outbound(url, ok, method="POST"), "openrouter.ai")
        bad = [("http://openrouter.ai/api/v1/chat/completions", ok, "POST"),
               ("https://openrouter.ai/api/v1/credits", ok, "POST"),
               ("https://openrouter.ai/api/v1/chat/completions/", ok, "POST"),
               ("https://openrouter.ai/api/v1/chat/completions?x=1", ok, "POST"),
               ("https://openrouter.ai:8443/api/v1/chat/completions", ok, "POST"),
               (url, ok, "GET"), (url, ok, None),
               (url, json.dumps({"model": "nvidia/nemotron-3.5-lightning:free", "models": ["openai/gpt-4.1"]}), "POST"),
               (url, json.dumps({"model": "nvidia/nemotron-3.5-lightning:free", "route": "fallback"}), "POST"),
               (url, json.dumps({"models": ["nvidia/nemotron-3.5-lightning:free"]}), "POST"),
               (url, json.dumps(["x"]), "POST"),
               ("http://www.metaculus.com/api/", None, "GET")]
        for u, b, m in bad:
            with self.subTest(u=u, m=m, b=b), self.assertRaises(model_guard.PaidModelBlocked):
                model_guard.check_outbound(u, b, method=m)

    def test_gpt006_guard_blocks_cross_host_redirect_in_urllib(self):
        import urllib.request as ur
        handler = ur.HTTPRedirectHandler()
        req = ur.Request("https://openrouter.ai/api/v1/chat/completions", data=b"{}", method="POST")
        with model_guard.transport_guard():
            for new in ("https://evil.invalid/x", "http://openrouter.ai/api/v1/chat/completions"):
                with self.subTest(new=new), self.assertRaises(model_guard.PaidModelBlocked):
                    handler.redirect_request(req, None, 307, "r", {}, new)
            get = ur.Request("https://www.metaculus.com/api/a")  # same-host https GET redirect is still followed
            self.assertIsNotNone(handler.redirect_request(get, None, 302, "r", {}, "https://www.metaculus.com/api/b"))
        self.assertNotIn("wrap_redirect", repr(ur.HTTPRedirectHandler.redirect_request))

    # ----- GPT-007: requests/httpx sync+async redirect handling at the transport boundary (fake transports, no network) -----
    MODEL_URL = "https://openrouter.ai/api/v1/chat/completions"
    FREE_BODY = json.dumps({"model": "nvidia/nemotron-3.5-lightning:free"})
    REDIRECTS = {"same_host_other_endpoint": "https://openrouter.ai/api/v1/credits",
                 "cross_host": "https://evil.invalid/x",
                 "downgrade_http": "http://openrouter.ai/api/v1/chat/completions"}
    DATA_REDIRECTS = {"cross_host": "https://evil.invalid/x", "downgrade_http": "http://www.metaculus.com/api/b"}

    @unittest.skipUnless(importlib.util.find_spec("httpx"), "httpx not installed")
    def test_gpt007_httpx_sync_and_async_model_redirects_refused(self):
        import httpx
        for name, target in self.REDIRECTS.items():
            for follow in (True, False):
                seen = []
                def handler(request, seen=seen, target=target):
                    seen.append(str(request.url))
                    return httpx.Response(307, headers={"location": target}, request=request)
                with self.subTest(client="sync", redirect=name, follow=follow):
                    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=follow) as c, model_guard.transport_guard():
                        with self.assertRaises(model_guard.PaidModelBlocked):
                            c.post(self.MODEL_URL, content=self.FREE_BODY)
                    self.assertEqual(seen, [self.MODEL_URL])  # the redirect hop was never sent
                seen2 = []
                async def run(follow=follow, target=target, seen2=seen2):
                    def ah(request):
                        seen2.append(str(request.url))
                        return httpx.Response(307, headers={"location": target}, request=request)
                    async with httpx.AsyncClient(transport=httpx.MockTransport(ah), follow_redirects=follow) as c:
                        with model_guard.transport_guard():
                            await c.post(self.MODEL_URL, content=self.FREE_BODY)
                with self.subTest(client="async", redirect=name, follow=follow):
                    with self.assertRaises(model_guard.PaidModelBlocked):
                        asyncio.run(run())
                    self.assertEqual(seen2, [self.MODEL_URL])

    @unittest.skipUnless(importlib.util.find_spec("httpx"), "httpx not installed")
    def test_gpt007_httpx_data_host_hops_checked_each_time(self):
        import httpx
        start = "https://www.metaculus.com/api/a"
        for name, target in self.DATA_REDIRECTS.items():
            seen = []
            def handler(request, seen=seen, target=target):
                seen.append(str(request.url))
                return httpx.Response(302, headers={"location": target}, request=request)
            with self.subTest(redirect=name), httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as c, model_guard.transport_guard():
                with self.assertRaises(model_guard.PaidModelBlocked):
                    c.get(start)
            self.assertEqual(seen, [start])
        def ok(request):
            return httpx.Response(302 if request.url.path == "/api/a" else 200, headers={"location": "https://www.metaculus.com/api/b"}, request=request)
        with httpx.Client(transport=httpx.MockTransport(ok), follow_redirects=True) as c, model_guard.transport_guard():
            self.assertEqual(c.get(start).status_code, 200)  # same-host https data redirect is still allowed

    @unittest.skipUnless(importlib.util.find_spec("requests"), "requests not installed")
    def test_gpt007_requests_model_and_data_redirects(self):
        import requests
        from requests.adapters import HTTPAdapter
        def make(target, status, calls):
            def fake_send(self, request, **kw):
                calls.append(request.url)
                r = requests.Response()
                r.status_code = 200 if len(calls) > 1 and request.url == target else status
                r.headers["location"] = target; r.url = request.url; r.request = request
                r._content = b""; r._content_consumed = True
                return r
            return fake_send
        for name, target in self.REDIRECTS.items():
            for follow in (True, False):
                calls = []
                with self.subTest(target=name, follow=follow), patch.object(HTTPAdapter, "send", make(target, 307, calls)):
                    with model_guard.transport_guard():
                        with self.assertRaises(model_guard.PaidModelBlocked):
                            requests.Session().post(self.MODEL_URL, data=self.FREE_BODY, allow_redirects=follow)
                    self.assertEqual(calls, [self.MODEL_URL])
        for name, target in self.DATA_REDIRECTS.items():
            calls = []
            with self.subTest(data=name), patch.object(HTTPAdapter, "send", make(target, 302, calls)):
                with model_guard.transport_guard():
                    with self.assertRaises(model_guard.PaidModelBlocked):
                        requests.Session().get("https://www.metaculus.com/api/a")
                self.assertEqual(calls, ["https://www.metaculus.com/api/a"])

    def test_gpt007_guard_does_not_claim_dns_is_hard_isolation(self):
        self.assertIn("not a hard", model_guard.__doc__.lower())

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


# ---------------------------------------------------------------------------------------------------------------------
# GPT-011: runner-side raw artifact recorder (offline part) and pre-registered short-horizon selection. Fake data only.
from praxis import raw_artifact_writer as rw, short_horizon_selection as shs


def _clock(start="2026-12-20T01:00:00"):
    t = [datetime_fromiso(start)]

    def tick():
        t[0] = t[0] + _td(seconds=10)
        return t[0].isoformat() + "Z"
    return tick


def datetime_fromiso(s):
    from datetime import datetime
    return datetime.fromisoformat(s)


def _td(**kw):
    from datetime import timedelta
    return timedelta(**kw)


def _ok_transport(calls):
    def t(data):
        calls.append(data)
        return 200, json.dumps({"id": "gen-%d" % len(calls), "model": MODEL,
                                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0},
                                "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]}).encode()
    return t


def _recorder(**kw):
    args = dict(run_id="7001", run_attempt=1, head_sha="e" * 40, model=MODEL, max_requests=4, max_questions=2,
                question_ids=["q00", "q01"], arms=["baseline", "candidate"], max_tokens=12000, clock=_clock())
    args.update(kw)
    return rw.RawArtifactRecorder(**args)


def _body(q, arm, **extra):
    return dict({"model": MODEL, "max_tokens": 12000, "messages": [{"role": "user", "content": "fixture %s %s" % (q, arm)}]}, **extra)


class _HTTPErr(Exception):
    def __init__(self, code, body):
        super().__init__("HTTP Error %d" % code)
        self.code, self._b = code, body

    def read(self):
        return self._b


class RawArtifactWriterGPT011(unittest.TestCase):
    SLOTS = [("q00", "baseline"), ("q00", "candidate"), ("q01", "candidate"), ("q01", "baseline")]

    def test_gpt011_four_requests_written_artifact_passes_validator(self):
        rec, calls = _recorder(), []
        for q, a in self.SLOTS:
            rec.call(q, a, _body(q, a), _ok_transport(calls))
        with tempfile.TemporaryDirectory() as d:
            digest, rep = rec.write(d)
            self.assertTrue(rep["ok"], (rep["errors"], rep["budget_errors"]))
            self.assertEqual((rep["evidence_level"], rep["strict"], rep["llm_output_provenance_verified"]), ("exploratory", False, False))
            m = json.loads((Path(d) / "raw_manifest.json").read_bytes())
            files = {str(p.relative_to(d)): p.read_bytes() for p in Path(d, "raw").iterdir()}
            self.assertEqual(hashlib.sha256((Path(d) / "raw_manifest.json").read_bytes()).hexdigest(), digest)
        self.assertEqual((m["request_count"], m["success_count"], m["failure_count"]), (4, 4, 0))
        # the separately-run validator accepts the written files with real-looking API evidence
        exp = {"repo": ra.TRUSTED_REPO, "run_id": "7001", "run_attempt": 1, "head_sha": "e" * 40}
        art = {"name": "praxis-raw-7001-1", "created_at": "2026-12-20T01:05:00Z", "workflow_run": {"id": 7001, "head_sha": "e" * 40}}
        att = {"run_attempt": 1, "status": "completed", "conclusion": "success", "head_sha": "e" * 40,
               "run_started_at": "2026-12-20T00:59:00Z", "updated_at": "2026-12-20T01:10:00Z"}
        rep2 = ra.validate_raw_artifact(m, files, exp, art, att, budget=rec.budget)
        self.assertTrue(rep2["ok"], (rep2["errors"], rep2["budget_errors"]))

    def test_gpt011_fifth_request_refused_before_transport(self):
        rec, calls = _recorder(), []
        for q, a in self.SLOTS:
            rec.call(q, a, _body(q, a), _ok_transport(calls))
        with self.assertRaises(rw.RequestBudgetExceeded):
            rec.call("q00", "baseline", _body("q00", "baseline"), _ok_transport(calls))
        self.assertEqual(len(calls), 4)  # the fifth request never reached the transport
        self.assertEqual(rec.manifest()["request_count"], 4)

    def test_gpt011_failures_count_toward_cap_and_are_not_retried(self):
        rec, calls = _recorder(), []

        def flaky(data):
            calls.append(data)
            raise _HTTPErr(429, b'{"error":{"code":429,"message":"rate limited"}}')
        with self.assertRaises(_HTTPErr):
            rec.call("q00", "baseline", _body("q00", "baseline"), flaky)
        self.assertEqual(len(calls), 1)  # exactly one attempt, no retry
        def timeout(data):
            calls.append(data)
            raise TimeoutError("read timed out")
        with self.assertRaises(TimeoutError):
            rec.call("q00", "candidate", _body("q00", "candidate"), timeout)
        rec.call("q01", "candidate", _body("q01", "candidate"), _ok_transport(calls))
        rec.call("q01", "baseline", _body("q01", "baseline"), _ok_transport(calls))
        with self.assertRaises(rw.RequestBudgetExceeded):  # 2 failures + 2 successes = 4: a "retry" of q00 is refused
            rec.call("q00", "baseline", _body("q00", "baseline"), _ok_transport(calls))
        m = rec.manifest()
        self.assertEqual((m["request_count"], m["success_count"], m["failure_count"], len(calls)), (4, 2, 2, 4))
        self.assertEqual([r["http_status"] for r in m["requests"]], [429, 0, 200, 200])
        self.assertTrue(rec.preflight()["ok"])  # failures are kept, inside the cap

    def test_gpt011_question_and_arm_caps_and_pinned_lists(self):
        calls = []
        rec = _recorder(question_ids=None)
        rec.call("q00", "baseline", _body("q00", "baseline"), _ok_transport(calls))
        rec.call("q01", "baseline", _body("q01", "baseline"), _ok_transport(calls))
        with self.assertRaises(rw.RequestBudgetExceeded):
            rec.call("q02", "baseline", _body("q02", "baseline"), _ok_transport(calls))  # third question
        rec = _recorder()
        for q, a in (("q09", "baseline"), ("q00", "other_arm")):
            with self.subTest(q=q, a=a), self.assertRaises(rw.RequestBudgetExceeded):
                rec.call(q, a, _body(q, a), _ok_transport(calls))
        with self.assertRaises(rw.RequestBudgetExceeded):  # body model != pinned model: not sent, not counted
            rec.call("q00", "baseline", _body("q00", "baseline", model="openai/gpt-4o"), _ok_transport(calls))
        self.assertEqual((len(calls), rec.reserved), (2, 0))
        with self.assertRaises(ValueError):
            _recorder(max_requests=0)

    def test_gpt011_no_headers_or_secrets_stored_and_unsafe_artifact_not_written(self):
        rec, calls = _recorder(), []
        for bad in (_body("q00", "baseline", headers={"Authorization": "x"}),
                    _body("q00", "baseline", api_key="placeholder"),
                    dict(_body("q00", "baseline"), messages=[{"role": "user", "content": "Bearer abcdefghijklmnop"}])):
            with self.subTest(bad=list(bad)), self.assertRaises(rw.UnsafeArtifact):
                rec.call("q00", "baseline", bad, _ok_transport(calls))
        self.assertEqual((len(calls), rec.reserved), (0, 0))
        # a provider response that echoes a key-like string makes the whole artifact unpublishable
        rec.call("q00", "baseline", _body("q00", "baseline"),
                 lambda data: (200, json.dumps({"id": "gen-x", "model": MODEL, "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                                                "note": "sk-or-v1-" + "a" * 32}).encode()))
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(rw.UnsafeArtifact) as cm:
                rec.write(d)
            self.assertEqual(list(Path(d).iterdir()), [])  # nothing written
        self.assertNotIn("aaaaaaaa", str(cm.exception))  # pattern name only, never the matched text

    def test_gpt011_runner_run_arm_through_recorder_without_runner_change(self):
        """run_experiment.run_arm unchanged; urlopen swapped for the recorder adapter (offline fake transport)."""
        stubs = {"forecasting_tools": types.SimpleNamespace(MetaculusClient=Mock()),
                 "integrations.keenable_searcher": types.SimpleNamespace(KeenableSearcher=Mock()),
                 "experiments.gerede_paired_test": types.SimpleNamespace(compact_snapshot=lambda x: x, BASE="b", PRACTICE_IDS=["1", "2"])}
        with patch.dict(sys.modules, stubs):
            from praxis import run_experiment as runner
        rec, sent = _recorder(question_ids=None, max_tokens=None), []

        class FakeResp(io.BytesIO):
            status = 200

        def fake_urlopen(request, timeout=None):
            sent.append(request)
            return FakeResp(json.dumps({"id": "gen-%d" % len(sent), "model": runner.MODEL,
                                        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "cost": 0},
                                        "choices": [{"finish_reason": "stop", "message": {"content": '{"forecast":0.6,"rationale":"t","method_audit":{}}'}}]}).encode())
        out = io.StringIO()
        with patch.dict(runner.os.environ, {"OPENROUTER_API_KEY": "offline-placeholder-key"}, clear=True), redirect_stdout(out):
            for q, a in self.SLOTS:
                with patch.object(runner, "urlopen", rec.urlopen(q, a, fake_urlopen)):
                    runner.run_arm({"type": "binary", "url": "offline/" + q}, "e", "p", a)
            with patch.object(runner, "urlopen", rec.urlopen("q00", "baseline", fake_urlopen)):
                with self.assertRaises(rw.RequestBudgetExceeded):
                    runner.run_arm({"type": "binary", "url": "offline/q00"}, "e", "p", "baseline")
        self.assertEqual(len(sent), 4)
        blob = b"".join(rec.files.values()) + json.dumps(rec.manifest()).encode()
        self.assertNotIn(b"offline-placeholder-key", blob)
        self.assertNotIn(b"Authorization", blob)
        self.assertTrue(rec.preflight()["ok"], rec.preflight()["budget_errors"])

    def test_gpt011_runner_itself_has_no_retry(self):
        """Doc/test alignment: the four-request cap includes failures; run_arm makes exactly one urlopen call."""
        stubs = {"forecasting_tools": types.SimpleNamespace(MetaculusClient=Mock()),
                 "integrations.keenable_searcher": types.SimpleNamespace(KeenableSearcher=Mock()),
                 "experiments.gerede_paired_test": types.SimpleNamespace(compact_snapshot=lambda x: x, BASE="b", PRACTICE_IDS=["1", "2"])}
        with patch.dict(sys.modules, stubs):
            from praxis import run_experiment as runner
        net = Mock(side_effect=_HTTPErr(429, b"{}"))
        with patch.object(runner, "urlopen", net), patch.dict(runner.os.environ, {"OPENROUTER_API_KEY": "offline-placeholder"}, clear=True):
            with self.assertRaises(_HTTPErr):
                runner.run_arm({"type": "binary", "url": "offline"}, "e", "p", "baseline")
        self.assertEqual(net.call_count, 1)
        src = Path(runner.__file__).read_text()
        self.assertEqual(src.count("urlopen("), 1)
        self.assertNotRegex(src.lower(), r"\bretr(y|ies)\b|backoff")
        self.assertNotRegex(Path(rw.__file__).read_text().split('"""', 2)[2].lower(), r"\bfor _ in range|backoff|sleep\(")


def _post(i, days_close, days_resolve, typ="binary", status="open", cp=0.4, at="2026-12-20T00:00:00Z"):
    from datetime import datetime, timedelta
    base = datetime.fromisoformat(at.replace("Z", "+00:00"))
    iso = lambda d: (base + timedelta(days=d)).isoformat().replace("+00:00", "Z")
    q = {"type": typ, "scheduled_close_time": iso(days_close), "scheduled_resolve_time": iso(days_resolve)}
    if cp is not None:
        q["aggregations"] = {"recency_weighted": {"latest": {"centers": [cp]}}}
    return {"id": 90000 + i, "title": "fixture %d" % i, "status": status, "question": q}


SEL_AT, PIN_AT, FETCH_AT = "2026-12-20T00:00:00Z", "2026-12-19T12:00:00Z", "2026-12-19T23:50:00Z"


def _snapshot():
    return [_post(1, 5, 6), _post(2, 10, 12), _post(3, 20, 25), _post(4, 3, 40),  # 4: resolves too late
            _post(5, 5, 6, typ="numeric"), _post(6, 5, 6, status="closed"), _post(7, 5, 6, cp=0.99),
            _post(8, 5, 6, cp=None), _post(9, 0.5, 6), _post(10, 400, 800), _post(2, 10, 12)]


class ShortHorizonSelectionGPT011(unittest.TestCase):
    def freeze(self, rules=None, snap=None):
        return shs.select(snap or _snapshot(), rules or dict(shs.DEFAULT_RULES), SEL_AT, PIN_AT, FETCH_AT)

    def test_gpt011_rules_filter_and_deterministic_order(self):
        f = self.freeze()
        reasons = {e["id"]: e["reason"] for e in f["excluded"]}
        self.assertEqual(reasons["90004"], "resolve time outside window")
        self.assertEqual(reasons["90005"], "not binary")
        self.assertEqual(reasons["90006"], "not open")
        self.assertEqual(reasons["90007"], "community prediction extreme")
        self.assertEqual(reasons["90009"], "close time outside window")
        self.assertEqual(reasons["90010"], "close time outside window")  # 2028-style long horizon excluded
        self.assertIn("duplicate id in snapshot", reasons.values())
        self.assertEqual(f["eligible_count"], 4)  # 1, 2, 3, 8 (missing CP kept and recorded as null)
        self.assertEqual(len(f["selected"]), 2)
        self.assertEqual(f, self.freeze())  # same rules + snapshot -> identical freeze
        order = sorted(["90001", "90002", "90003", "90008"], key=lambda i: hashlib.sha256(("praxis-short-horizon-v1:" + i).encode()).hexdigest())
        self.assertEqual([s["id"] for s in f["selected"]], order[:2])
        strict = dict(shs.DEFAULT_RULES, missing_cp="exclude")
        self.assertEqual({e["id"]: e["reason"] for e in self.freeze(strict)["excluded"]}["90008"], "community prediction missing")

    def test_gpt011_valid_freeze_reproducible(self):
        f = self.freeze()
        rep = shs.validate_freeze(f, _snapshot(), shs.sha(shs.DEFAULT_RULES),
                                  forecast_times={s["id"]: "2026-12-20T01:00:00Z" for s in f["selected"]})
        self.assertTrue(rep["ok"], rep["errors"]); self.assertEqual(rep["evidence_level"], "exploratory")

    def test_gpt011_post_hoc_picking_counterexamples(self):
        f, snap, pin = self.freeze(), _snapshot(), shs.sha(shs.DEFAULT_RULES)
        ids = {s["id"] for s in f["selected"]}
        other = next(i for i in ("90001", "90002", "90003", "90008") if i not in ids)
        swapped = dict(f, selected=f["selected"][:1] + [dict(f["selected"][1], id=other)])
        swapped["freeze_sha256"] = shs.sha({k: v for k, v in swapped.items() if k != "freeze_sha256"})  # re-hashed honestly
        seed_shop = self.freeze(dict(shs.DEFAULT_RULES, seed="another-seed"))
        late_rules = dict(f, rules_pinned_at="2026-12-19T23:55:00Z")
        late_rules["freeze_sha256"] = shs.sha({k: v for k, v in late_rules.items() if k != "freeze_sha256"})
        cases = {"hand_swapped_question": (swapped, snap, pin, None),
                 "edited_without_rehash": (dict(f, eligible_count=9), snap, pin, None),
                 "seed_changed_after_pinning": (seed_shop, snap, pin, None),
                 "rules_pinned_after_fetch": (late_rules, snap, pin, None),
                 "different_snapshot": (f, snap[:-2], pin, None),
                 "forecast_before_selection": (f, snap, pin, {f["selected"][0]["id"]: "2026-12-19T23:59:00Z"}),
                 "forecast_on_unselected": (f, snap, pin, {other: "2026-12-21T00:00:00Z"})}
        for name, (fr, sn, p, ft) in cases.items():
            with self.subTest(name):
                self.assertFalse(shs.validate_freeze(fr, sn, p, forecast_times=ft)["ok"])

    def test_gpt011_rules_must_be_short_horizon_binary(self):
        for bad in (dict(shs.DEFAULT_RULES, max_days=800), dict(shs.DEFAULT_RULES, question_type="numeric"),
                    dict(shs.DEFAULT_RULES, seed=""), dict(shs.DEFAULT_RULES, extra=1), dict(shs.DEFAULT_RULES, cp_min=0.9, cp_max=0.1)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.freeze(bad)

    def test_gpt011_selection_has_no_network(self):
        with patch.object(socket, "create_connection", side_effect=AssertionError("network")), \
                patch.object(urllib.request, "urlopen", side_effect=AssertionError("network")):
            self.freeze()
            shs.validate_freeze(self.freeze(), _snapshot(), shs.sha(shs.DEFAULT_RULES))
