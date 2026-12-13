"""Prospective freeze pipeline for Praxis (offline, stdlib only, no model calls).

A *freeze* captures, at collection time and before any outcome is known, one record per
eligible binary question with four same-question comparison slots:
    market_raw, frozen_calibrator, llm_baseline, llm_candidate
The market and calibrator slots cover the whole eligible population; the two LLM slots
are filled only for a fixed-seed subsample (llm_selected=True) and only from evidence-complete
arm results. Event groups come from a pre-registered deterministic rule (event-cluster/v2).

Order of commitments:
  1. plan:   plan_commitment() hashes population + seed + k + calibrator + rule versions. Publish it
             (e.g. PR comment) BEFORE any LLM call. build_freeze() refuses LLM results without it.
  2. freeze: canonical JSONL (records_sha256) + manifest; artifact upload.
  3. proof:  collect-proof reads GitHub API objects (run, artifact content, comment) and stores what the
             API returned. audit-proof trusts a time only when its supporting evidence verifies:
               artifact: run id + head sha agree and artifact content digests equal the manifest;
               comment : unedited (created_at == updated_at) and body carries the exact proof line.
             Evidence that is provided but fails verification is an error (fail closed); absent evidence is
             skipped. committed_at = min(verified times); a hand-written proof JSON is not evidence.
  4. outcomes: separate resolutions file (never edits records). Per question two statuses:
             committed_before_resolution        : committed_at < resolved_at   (required)
             committed_before_outcome_known     : committed_at < outcome_known_at (strict main analysis)
             outcome_known_at unknown -> sensitivity analysis only.

GPT-006 additions (limits stated plainly):
  * Strict/prospective output requires evidence re-fetched from the GitHub API in-process (CollectedProof, repo pinned to
    TRUSTED_REPO). Any JSON file (--proof-json) is reported as "unverified" and can never yield strict rows.
  * Artifact time = max(artifact created/updated, run updated_at) of a completed+successful run (conservative).
  * LLM arms: raw prompt/output are stored in the records (hash- and content-checked: model, forecast, usage cost 0);
    server-time ordering needs an unedited plan comment ("plan-comment") created before every arm's Actions run started.
    Otherwise llm_verified=False and LLM comparisons are exploratory. NOT proven offline: that the stored raw text was
    really produced by that run/model (needs the run's own artifact/logs) - open item.
  * outcome_known_at counts only with an https source URL + sha256 of the archived page; the code cannot fetch or
    authenticate that source, so a human must check strict rows (outcome_known_note in the audit).

GPT-008 additions (source reviews; checklist in praxis/SOURCE_REVIEW_CHECKLIST.md):
  * source_review_claimed: a local review record (--source-reviews JSONL) that matches the resolution. It is self-asserted
    (reviewer/evidence_ref/reviewed_at are just strings) and can NEVER make a row strict -> sensitivity only.
  * source_review_authenticated: a review fetched in-process by collect_proof from an UNEDITED issue/PR comment in
    TRUSTED_REPO whose author login is in TRUSTED_REVIEWERS (empty by default = nothing authenticates until the user
    names a reviewer login in a reviewed commit). The comment carries one line "PRAXIS-SOURCE-REVIEW {json}" with
    question_id, source_url, fetched_sha256, public_at, outcome, evidence_ref; reviewer = comment author, reviewed_at =
    comment created_at (server time). evidence_ref must be a commit-SHA-pinned blob URL in TRUSTED_REPO; collect_proof
    downloads that blob and its sha256 must equal fetched_sha256. Strict rows require authenticated reviews.
  * Duplicate or conflicting reviews for one question_id (in either source, or claimed vs authenticated) are errors.
  * reviewed_at must be tz-aware, not before outcome_known_at or resolved_at, and not after the audit time.

GPT-009 additions (dynamic sources; raw-artifact validator in praxis/raw_artifact.py):
  * Two raw snapshots, two digests. outcome_known_source_sha256 (resolution) = the researcher's snapshot; fetched_sha256
    (review) = the reviewer's own snapshot. A dynamic page re-fetched later rarely has identical bytes (timestamps, ads,
    session), so byte identity is no longer required:
      exact    : fetched_sha256 == outcome_known_source_sha256 (one blob serves both).
      semantic : digests differ; the review must also pin the researcher snapshot (researcher_evidence_ref, commit-pinned
                 blob whose fetched bytes hash to researcher_snapshot_sha256 == outcome_known_source_sha256), state
                 source_consistent: true and a non-empty adjudication_note. outcome, public_at (== outcome_known_at) and
                 source_url must still match exactly. Both blobs are hash-checked for authenticated reviews.
    The match type is reported per question (source_review_match, digest_exact_match_ids), so strict results can be
    re-run on exact-only rows. Everything else (allow-list, unedited comment, server time, duplicates) is unchanged.
  * source_review_exclusion reports how many outcome-known rows reached the source check, how many were authenticated,
    and how many were excluded, by status and by primary reason (exclusion is not random; report it).

CLI:
    python -m praxis.prospective_freeze plan CANDIDATES.jsonl CONFIG.json
    python -m praxis.prospective_freeze build CANDIDATES.jsonl CONFIG.json OUTDIR [--llm LLM.jsonl] [--plan-sha256 HEX]
    python -m praxis.prospective_freeze validate OUTDIR
    python -m praxis.prospective_freeze proof-comment OUTDIR
    python -m praxis.prospective_freeze plan-comment OUTDIR
    python -m praxis.prospective_freeze collect-proof OUTDIR --repo O/R --run-id N --artifact-id N [--comment-id N] [--plan-comment-id N]
    python -m praxis.prospective_freeze audit-proof OUTDIR RESOLUTIONS.jsonl (API args as collect-proof | --proof-json F)
    python -m praxis.prospective_freeze benchmark-rows OUTDIR RESOLUTIONS.jsonl (API args | --proof-json F | --allow-unproven)
        [--include-sensitivity] [--candidate llm_candidate --reference market_raw --baseline llm_baseline]
"""
import argparse
import base64
import hashlib
import io
import json
import math
import re
import subprocess
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from praxis.model_guard import PaidModelBlocked, assert_model_allowed

SCHEMA_VERSION = "praxis-freeze/2"
CLUSTER_RULE_VERSION = "event-cluster/v2"
CALIBRATOR_CLIP = 0.01  # identical to PR #1 run_scored_benchmark.CLIP
ARMS = ("market_raw", "frozen_calibrator", "llm_baseline", "llm_candidate")
LLM_ARMS = ("llm_baseline", "llm_candidate")
RECORDS_FILE = "freeze_records.jsonl"
MANIFEST_FILE = "freeze_manifest.json"
STOPWORDS = frozenset("will the and for with from that this than what when which before after into over under "
                      "about there their they been have more less least most does into than year years month "
                      "week day end by of in on to at be a an or is it as".split())
RESOLUTION_KEYS = {"question_id", "outcome", "resolved_at", "outcome_known_at", "resolution_source", "recorded_at",
                   "outcome_known_source_url", "outcome_known_source_sha256"}
TRUSTED_REPO = "boray10855010/metac-bot-template"
PLAN_LINE_PREFIX = "PRAXIS-PLAN"
REVIEW_LINE_PREFIX = "PRAXIS-SOURCE-REVIEW"
# GitHub logins whose unedited comments count as authenticated source reviews. Empty on purpose: the agents post with
# the owner's account, so naming a login (ideally a separate human reviewer account) is the user's decision.
TRUSTED_REVIEWERS = frozenset()
IMMUTABLE_EVIDENCE = re.compile(r"https://github\.com/%s/blob/([0-9a-f]{40})/([^?#]+)" % re.escape(TRUSTED_REPO))


class CollectedProof(dict):
    """Marker type: a proof dict produced in-process by collect_proof() from GitHub API responses.
    JSON read from disk is a plain dict and can never be a CollectedProof, so it is never trusted."""
HEX64 = re.compile(r"[0-9a-f]{64}")


def ts(value):
    if not isinstance(value, str):
        raise ValueError("Timestamp must be an ISO string: %r" % (value,))
    t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise ValueError("Timestamp must contain timezone: %r" % (value,))
    return t


def probability(x):
    return type(x) in (int, float) and math.isfinite(x) and 0 <= x <= 1


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def records_text(records):
    return "".join(canonical(r) + "\n" for r in sorted(records, key=lambda r: r["question_id"]))


# ---------- pre-registered event clustering (event-cluster/v2) ----------
def _norm(text):
    return re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")


def platform_of(c):
    """Stable platform namespace. Never the per-question URL (that would split one event)."""
    if c.get("platform"):
        return _norm(c["platform"])
    host = (urlsplit(str(c.get("source") or c.get("url") or "")).hostname or "").lower()
    return _norm(host.removeprefix("www.")) or "unknown"


def title_signature(title):
    tokens = [t for t in re.findall(r"[a-z]+", str(title).lower()) if len(t) >= 4 and t not in STOPWORDS]
    return "+".join(sorted(sorted(set(tokens), key=lambda t: (-len(t), t))[:3])) or "untitled"


def assign_event_group(c):
    """event-cluster/v2, freeze-time fields only (never title wording, outcome or resolution time).
    1) platform + stable source group/event id; 2) platform + resolution source + scheduled close date;
    3) platform + scheduled close date (deliberately coarse: ambiguity merges conservatively)."""
    platform = platform_of(c)
    if c.get("group_id"):
        return "%s:group:%s" % (platform, _norm(c["group_id"]))
    day = str(c["scheduled_close_at"])[:10]
    if c.get("resolution_source"):
        return "%s:res:%s:%s" % (platform, _norm(c["resolution_source"]), day)
    return "%s:close:%s" % (platform, day)


def fine_group(c):
    """Finer sensitivity key (title wording); reported, never used as the primary cluster."""
    return "%s:title:%s" % (platform_of(c), title_signature(c.get("title", "")))


# ---------- fixed-seed LLM subsample ----------
def subsample_rank(seed, freeze_id, question_id):
    return sha256_text("%s|%s|%s" % (seed, freeze_id, question_id))


def select_llm_subset(question_ids, seed, freeze_id, k):
    ranked = sorted(question_ids, key=lambda q: (subsample_rank(seed, freeze_id, q), q))
    return set(ranked[:max(0, min(k, len(ranked)))])


# ---------- frozen calibrator (clip identical to PR #1) ----------
def calibrate(p, a, b, clip=CALIBRATOR_CLIP):
    p = min(1 - clip, max(clip, p))
    z = a + b * math.log(p / (1 - p))
    return 1 / (1 + math.exp(-z)) if z >= 0 else math.exp(z) / (1 + math.exp(z))


# ---------- evidence chain ----------
def snapshot_digest(c):
    snap = c.get("snapshot")
    if snap in (None, "", {}, []):
        return None
    return sha256_text(canonical(snap))


def eligibility(c):
    try:
        if c.get("question_type") != "binary":
            return "not_binary"
        if c.get("is_resolved"):
            return "already_resolved_at_freeze"
        if not probability(c.get("market_prob")):
            return "invalid_market_prob"
        if not ts(c["evidence_max_at"]) <= ts(c["forecast_at"]) < ts(c["scheduled_close_at"]):
            return "chronology"
        if not c.get("question_id") or not c.get("source"):
            return "missing_provenance"
        digest = snapshot_digest(c)
        if digest is None:
            return "empty_snapshot"
        if c.get("snapshot_sha256") not in (None, digest):
            return "snapshot_hash_mismatch"
    except (KeyError, ValueError):
        return "missing_or_bad_timestamp"
    return None


def parse_raw_response(raw_output):
    """Parse a raw chat-completions response text -> (model, usage, forecast). Raises ValueError if malformed."""
    data = json.loads(raw_output)
    if not isinstance(data, dict):
        raise ValueError("raw_output is not a JSON object")
    content = data["choices"][0]["message"]["content"]
    out = json.loads(content)
    return data.get("model"), data.get("usage"), out.get("forecast")


def raw_problem(a):
    """Why the stored raw prompt/output do not back the arm's claims (None if consistent).
    Consistency only: it shows the claims were derived from the stored text, not that a model wrote that text
    (that needs the trusted run; see audit_proof llm_verified)."""
    prompt, out = a.get("raw_prompt"), a.get("raw_output")
    if not isinstance(prompt, str) or not prompt or not isinstance(out, str) or not out:
        return "missing_raw_prompt_or_output"
    if sha256_text(prompt) != a.get("prompt_sha256"):
        return "prompt_hash_mismatch"
    if sha256_text(out) != a.get("output_sha256"):
        return "output_hash_mismatch"
    try:
        model, usage, forecast = parse_raw_response(out)
    except (ValueError, KeyError, IndexError, TypeError):
        return "raw_output_unparseable"
    if model != a.get("model") or forecast != a.get("forecast"):
        return "raw_output_model_or_forecast_mismatch"
    if not isinstance(usage, dict) or type(usage.get("cost")) not in (int, float) or usage["cost"] != 0:
        return "raw_usage_missing_or_nonzero_cost"
    if usage.get("prompt_tokens") is not None and type(usage["prompt_tokens"]) is not int:
        return "raw_usage_malformed"
    return None


def arm_evidence(arm, result, forecast_at, snapshot_sha):
    """Return (forecast, evidence dict, status). Anything unprovable is not 'ok'."""
    a = (result or {}).get("arms", {}).get(arm) or {}
    ev = {"status": "missing", "model": a.get("model"), "cost_usd": a.get("cost_usd"), "run_id": a.get("run_id"),
          "output_sha256": a.get("output_sha256"), "completed_at": a.get("completed_at"),
          "prompt_sha256": a.get("prompt_sha256"), "raw_prompt": a.get("raw_prompt"), "raw_output": a.get("raw_output")}
    if not a:
        return None, ev, "missing"
    reason = None
    try:
        if (result or {}).get("snapshot_sha256") != snapshot_sha:
            reason = "evidence_snapshot_mismatch"
        elif not probability(a.get("forecast")):
            reason = "invalid_forecast"
        elif not a.get("run_id") or not isinstance(a.get("run_id"), (str, int)):
            reason = "missing_run_id"
        elif type(a.get("cost_usd")) not in (int, float) or a["cost_usd"] != 0:
            reason = "missing_or_nonzero_cost"
        elif not isinstance(a.get("output_sha256"), str) or not HEX64.fullmatch(a["output_sha256"]):
            reason = "missing_output_hash"
        elif ts(a["completed_at"]) < ts(forecast_at):
            reason = "completed_before_forecast_at"
        elif raw_problem(a):
            reason = raw_problem(a)
        else:
            assert_model_allowed(a.get("model"))
    except PaidModelBlocked:
        reason = "model_not_allowlisted"
    except (KeyError, ValueError):
        reason = "missing_or_bad_completed_at"
    ev["status"] = reason or "ok"
    return (a["forecast"] if not reason else None), ev, ev["status"]


def plan_commitment(candidates, config):
    """Hash of everything that decides who gets an LLM run. Publish it before running any LLM."""
    prior = set(config.get("prior_question_ids") or [])
    eligible = [c for c in candidates if not eligibility(c) and c["question_id"] not in prior]
    seen, uniq = set(), []
    for c in eligible:
        if c["question_id"] not in seen:
            seen.add(c["question_id"]); uniq.append(c)
    ids = [c["question_id"] for c in uniq]
    body = {"schema_version": SCHEMA_VERSION, "cluster_rule_version": CLUSTER_RULE_VERSION,
            "freeze_id": config["freeze_id"], "llm_subsample_seed": config["llm_subsample_seed"],
            "llm_k": int(config["llm_k"]), "calibrator": dict(config["calibrator"], clip=CALIBRATOR_CLIP),
            "prior_question_ids_sha256": sha256_text(canonical(sorted(prior))),
            "population": sorted([[c["question_id"], snapshot_digest(c), c["forecast_at"]] for c in uniq])}
    selected = sorted(select_llm_subset(ids, config["llm_subsample_seed"], config["freeze_id"], int(config["llm_k"])))
    return {"plan_sha256": sha256_text(canonical(body)), "population_size": len(ids), "llm_selected_ids": selected}


# ---------- build ----------
def build_freeze(candidates, config, llm_results=None, expected_plan_sha256=None):
    llm_results = llm_results or {}
    plan = plan_commitment(candidates, config)
    if llm_results and not expected_plan_sha256:
        raise ValueError("LLM results require a plan commitment published before the LLM run")
    if expected_plan_sha256 and expected_plan_sha256 != plan["plan_sha256"]:
        raise ValueError("Plan commitment mismatch: population, seed, k, calibrator or snapshots changed after commitment")
    seed, freeze_id, k = config["llm_subsample_seed"], config["freeze_id"], int(config["llm_k"])
    cal = dict(config["calibrator"], clip=CALIBRATOR_CLIP)
    prior = set(config.get("prior_question_ids") or [])
    seen, eligible, rejected = set(), [], []
    for c in candidates:
        qid = c.get("question_id")
        reason = "duplicate_id" if qid in seen else ("duplicate_prior_freeze" if qid in prior else eligibility(c))
        seen.add(qid)
        (rejected.append({"question_id": qid, "reason": reason}) if reason else eligible.append(c))
    selected = select_llm_subset([c["question_id"] for c in eligible], seed, freeze_id, k)
    n = len(eligible)
    records = []
    for c in eligible:
        qid, snap = c["question_id"], snapshot_digest(c)
        res = llm_results.get(qid) if qid in selected else None
        arms_ev, vals = {}, {}
        for arm in LLM_ARMS:
            if qid not in selected:
                continue
            v, ev, _ = arm_evidence(arm.split("_", 1)[1], res, c["forecast_at"], snap)
            vals[arm], arms_ev[arm] = v, ev
        oks = [a for a in LLM_ARMS if arms_ev.get(a, {}).get("status") == "ok"]
        status = "not_selected" if qid not in selected else ("ok" if len(oks) == 2 else ("partial" if oks else "missing"))
        records.append({
            "schema_version": SCHEMA_VERSION, "freeze_id": freeze_id, "question_id": qid,
            "platform": platform_of(c), "source": c["source"], "url": c.get("url"), "title": c.get("title"),
            "created_at": c.get("created_at"), "scheduled_close_at": c["scheduled_close_at"],
            "forecast_at": c["forecast_at"], "evidence_max_at": c["evidence_max_at"],
            "snapshot_sha256": snap,
            "group_id": c.get("group_id"), "resolution_source": c.get("resolution_source"),
            "event_group": assign_event_group(c), "event_group_fine": fine_group(c),
            "cluster_rule_version": CLUSTER_RULE_VERSION,
            "llm_subsample_seed": seed, "llm_inclusion_prob": (min(k, n) / n) if n else 0.0,
            "llm_selected": qid in selected, "llm_status": status, "llm_arms": arms_ev,
            "calibrator_version": cal["version"],
            "arms": {"market_raw": c["market_prob"],
                     "frozen_calibrator": round(calibrate(c["market_prob"], cal["a"], cal["b"]), 12),
                     "llm_baseline": vals.get("llm_baseline"), "llm_candidate": vals.get("llm_candidate")},
        })
    text = records_text(records)
    manifest = {
        "schema_version": SCHEMA_VERSION, "freeze_id": freeze_id, "cluster_rule_version": CLUSTER_RULE_VERSION,
        "plan_commitment_sha256": plan["plan_sha256"],
        "llm_subsample_seed": seed, "llm_k": k, "calibrator": cal,
        "candidates_seen": len(candidates), "population_size": n, "llm_selected": len(selected),
        "llm_ok": sum(r["llm_status"] == "ok" for r in records), "llm_partial": sum(r["llm_status"] == "partial" for r in records),
        "rejected": rejected,
        "max_forecast_at": max((r["forecast_at"] for r in records), key=ts) if records else None,
        "records_file": RECORDS_FILE, "records_sha256": sha256_text(text), "record_count": len(records),
    }
    return records, manifest


def manifest_sha256(manifest):
    return sha256_text(canonical({k: v for k, v in manifest.items() if k != "proof"}))


def proof_comment(manifest):
    """One line to paste in a PR/issue comment; GitHub records its created_at server-side."""
    return ("PRAXIS-FREEZE %s freeze_id=%s records_sha256=%s manifest_sha256=%s n=%d llm_n=%d max_forecast_at=%s"
            % (SCHEMA_VERSION, manifest["freeze_id"], manifest["records_sha256"], manifest_sha256(manifest),
               manifest["record_count"], manifest["llm_selected"], manifest["max_forecast_at"]))


def plan_comment(manifest):
    """Line to publish (PR/issue comment) BEFORE any LLM run; GitHub stamps created_at server-side."""
    return "%s %s freeze_id=%s plan_commitment_sha256=%s" % (PLAN_LINE_PREFIX, SCHEMA_VERSION, manifest["freeze_id"],
                                                          manifest["plan_commitment_sha256"])


def write_freeze(outdir, records, manifest):
    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    (out / RECORDS_FILE).write_text(records_text(records), encoding="utf-8")
    (out / MANIFEST_FILE).write_text(json.dumps(manifest, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")


def load_freeze(outdir):
    out = Path(outdir)
    raw = (out / RECORDS_FILE).read_bytes().decode("utf-8")
    manifest = json.loads((out / MANIFEST_FILE).read_text(encoding="utf-8"))
    return [json.loads(x) for x in raw.splitlines() if x.strip()], manifest, raw


# ---------- validation ----------
def validate(records, manifest, raw_text=None):
    errors = []
    ids = [r.get("question_id") for r in records]
    if len(ids) != len(set(ids)):
        errors.append("duplicate question_id")
    text = records_text(records)
    if raw_text is not None and raw_text != text:
        errors.append("records file is not canonical (edited or reordered)")
    if sha256_text(raw_text if raw_text is not None else text) != manifest.get("records_sha256"):
        errors.append("records_sha256 mismatch (tampered)")
    if manifest.get("record_count") != len(records):
        errors.append("record_count mismatch")
    if manifest.get("schema_version") != SCHEMA_VERSION:
        errors.append("manifest schema_version mismatch")
    if any(r.get("llm_status") in ("ok", "partial") for r in records) and not manifest.get("plan_commitment_sha256"):
        errors.append("LLM results without plan commitment")
    seed, fid, k = manifest.get("llm_subsample_seed"), manifest.get("freeze_id"), manifest.get("llm_k", 0)
    expected = select_llm_subset(ids, seed, fid, k)
    cal = manifest.get("calibrator", {})
    if cal.get("clip") != CALIBRATOR_CLIP:
        errors.append("calibrator clip %r != %r (PR #1 CLIP)" % (cal.get("clip"), CALIBRATOR_CLIP))
    for r in records:
        q = r.get("question_id")
        try:
            if not ts(r["evidence_max_at"]) <= ts(r["forecast_at"]) < ts(r["scheduled_close_at"]):
                errors.append("%s: chronology/temporal leakage" % q)
        except (KeyError, ValueError):
            errors.append("%s: missing or naive timestamp" % q)
            continue
        if r.get("schema_version") != SCHEMA_VERSION or r.get("freeze_id") != fid:
            errors.append("%s: schema/freeze mismatch" % q)
        if not r.get("snapshot_sha256") or not HEX64.fullmatch(str(r["snapshot_sha256"])):
            errors.append("%s: missing snapshot hash (empty evidence)" % q)
        if r.get("cluster_rule_version") != CLUSTER_RULE_VERSION or r.get("event_group") != assign_event_group(r):
            errors.append("%s: event_group not reproducible from pre-registered rule" % q)
        if r.get("llm_selected") != (q in expected) or r.get("llm_subsample_seed") != seed:
            errors.append("%s: llm_selected not reproducible from seed" % q)
        arms = r.get("arms") or {}
        if set(arms) != set(ARMS):
            errors.append("%s: arms misaligned" % q)
            continue
        for a in ("market_raw", "frozen_calibrator"):
            if not probability(arms[a]):
                errors.append("%s: %s not a probability" % (q, a))
        if probability(arms["market_raw"]) and cal and abs(calibrate(arms["market_raw"], cal["a"], cal["b"], cal.get("clip", CALIBRATOR_CLIP)) - arms["frozen_calibrator"]) > 1e-9:
            errors.append("%s: frozen_calibrator differs from registered parameters" % q)
        ev = r.get("llm_arms") or {}
        for a in LLM_ARMS:
            v, e = arms[a], ev.get(a)
            if not r.get("llm_selected"):
                if v is not None or e:
                    errors.append("%s: llm data outside selected subset" % q)
                continue
            if v is None:
                if e and e.get("status") == "ok":
                    errors.append("%s: %s marked ok without a forecast" % (q, a))
                continue
            problem = None
            if not (e and e.get("status") == "ok" and probability(v)):
                problem = "no ok evidence"
            elif not e.get("run_id") or type(e.get("cost_usd")) not in (int, float) or e["cost_usd"] != 0 \
                    or not HEX64.fullmatch(str(e.get("output_sha256"))):
                problem = "incomplete run/cost/output hash"
            else:
                try:
                    assert_model_allowed(e.get("model"))
                    if ts(e["completed_at"]) < ts(r["forecast_at"]):
                        problem = "completed before forecast_at"
                    elif raw_problem(dict(e, forecast=v)):
                        problem = raw_problem(dict(e, forecast=v))
                except (PaidModelBlocked, KeyError, ValueError):
                    problem = "model or completion time invalid"
            if problem:
                errors.append("%s: %s forecast without verifiable evidence (%s)" % (q, a, problem))
        oks = sum((ev.get(a) or {}).get("status") == "ok" for a in LLM_ARMS)
        want = "not_selected" if not r.get("llm_selected") else ("ok" if oks == 2 else ("partial" if oks else "missing"))
        if r.get("llm_status") != want:
            errors.append("%s: llm_status %r inconsistent with evidence (%s)" % (q, r.get("llm_status"), want))
    return {"ok": not errors, "errors": errors, "records": len(records),
            "llm_selected": sum(bool(r.get("llm_selected")) for r in records)}


# ---------- proof collection and verification ----------
def _gh_json(path):
    out = subprocess.run(["gh", "api", path], check=True, capture_output=True, text=True).stdout
    return json.loads(out)


def _gh_bytes(path):
    return subprocess.run(["gh", "api", path], check=True, capture_output=True).stdout


def collect_proof(manifest_obj, repo, run_id, artifact_id, comment_id=None, get_json=_gh_json, get_bytes=_gh_bytes,
                  plan_comment_id=None, records=None, review_comment_ids=()):
    """Read the evidence from the GitHub API (injectable for tests). Stores what the API returned."""
    run = get_json("repos/%s/actions/runs/%s" % (repo, run_id))
    art = get_json("repos/%s/actions/artifacts/%s" % (repo, artifact_id))
    proof = CollectedProof(repo=repo, run_id=str(run["id"]), head_sha=run["head_sha"], artifact_id=str(art["id"]),
                           run_status=run.get("status"), run_conclusion=run.get("conclusion"),
                           run_updated_at=run.get("updated_at"))
    proof.update({
             "artifact_run_id": str((art.get("workflow_run") or {}).get("id")),
             "artifact_head_sha": (art.get("workflow_run") or {}).get("head_sha"),
             "artifact_expired": bool(art.get("expired")),
             "artifact_uploaded_at": max(art["created_at"], art.get("updated_at") or art["created_at"], key=ts)})
    with zipfile.ZipFile(io.BytesIO(get_bytes("repos/%s/actions/artifacts/%s/zip" % (repo, artifact_id)))) as z:
        names = {n.rsplit("/", 1)[-1]: n for n in z.namelist()}
        records_raw = z.read(names[RECORDS_FILE]).decode("utf-8")
        man = json.loads(z.read(names[MANIFEST_FILE]).decode("utf-8"))
    proof["artifact_records_sha256"] = sha256_text(records_raw)
    proof["artifact_manifest_sha256"] = manifest_sha256(man)
    if comment_id:
        c = get_json("repos/%s/issues/comments/%s" % (repo, comment_id))
        proof.update({"comment_id": str(c["id"]), "comment_created_at": c["created_at"],
                      "comment_updated_at": c.get("updated_at"), "comment_body": c.get("body", "")})
    if plan_comment_id:
        c = get_json("repos/%s/issues/comments/%s" % (repo, plan_comment_id))
        proof.update({"plan_comment_id": str(c["id"]), "plan_comment_created_at": c["created_at"],
                      "plan_comment_updated_at": c.get("updated_at"), "plan_comment_body": c.get("body", "")})
    runs = {}
    for r in records or []:
        for ev in (r.get("llm_arms") or {}).values():
            rid = (ev or {}).get("run_id")
            if rid is not None and str(rid).isdigit() and str(rid) not in runs:
                lr = get_json("repos/%s/actions/runs/%s" % (repo, rid))
                runs[str(rid)] = {"status": lr.get("status"), "conclusion": lr.get("conclusion"),
                                  "run_started_at": lr.get("run_started_at"), "updated_at": lr.get("updated_at"),
                                  "head_sha": lr.get("head_sha")}
    if runs:
        proof["llm_runs"] = runs
    if review_comment_ids:
        proof["review_comments"], proof["review_evidence"] = collect_review_comments(repo, review_comment_ids, get_json)
    return proof


def parse_review_comment(body):
    """The single 'PRAXIS-SOURCE-REVIEW {json}' line of a comment body as a dict, else None (zero or several lines)."""
    found = [x.strip()[len(REVIEW_LINE_PREFIX):] for x in str(body or "").splitlines()
             if x.strip().startswith(REVIEW_LINE_PREFIX + " ")]
    if len(found) != 1:
        return None
    try:
        obj = json.loads(found[0])
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


EVIDENCE_REF_KEYS = ("evidence_ref", "researcher_evidence_ref")  # reviewer snapshot, researcher snapshot (GPT-009)


def collect_review_comments(repo, comment_ids, get_json=_gh_json):
    """Fetch review comments and, for commit-pinned evidence blobs in TRUSTED_REPO (the reviewer's snapshot and, when
    given, the researcher's snapshot), the blob bytes' sha256."""
    comments, evidence = [], {}
    for cid in comment_ids:
        c = get_json("repos/%s/issues/comments/%s" % (repo, cid))
        comments.append({"id": str(c["id"]), "login": (c.get("user") or {}).get("login"), "html_url": c.get("html_url"),
                         "created_at": c.get("created_at"), "updated_at": c.get("updated_at"), "body": c.get("body", "")})
        body = parse_review_comment(c.get("body")) or {}
        for key in EVIDENCE_REF_KEYS:
            ref = body.get(key)
            m = IMMUTABLE_EVIDENCE.fullmatch(str(ref)) if (ref and repo == TRUSTED_REPO) else None
            if m and ref not in evidence:
                blob = get_json("repos/%s/contents/%s?ref=%s" % (repo, quote(unquote(m.group(2))), m.group(1)))
                data = base64.b64decode(blob.get("content") or "") if blob.get("encoding") == "base64" else None
                evidence[ref] = hashlib.sha256(data).hexdigest() if data else None
    return comments, evidence


def verified_times(proof, manifest):
    """Return ({source: datetime}, [rejection reasons]). Missing evidence is skipped; bad evidence is rejected."""
    times, bad = {}, []
    if proof.get("artifact_id") or proof.get("artifact_uploaded_at"):
        why = None
        if not (proof.get("run_id") and proof.get("head_sha") and proof.get("artifact_id") and proof.get("artifact_uploaded_at")):
            why = "artifact evidence incomplete"
        elif proof.get("artifact_run_id") != str(proof["run_id"]) or proof.get("artifact_head_sha") != proof["head_sha"]:
            why = "artifact run/head does not match proof run/head"
        elif proof.get("repo") != TRUSTED_REPO:
            why = "repo %r is not the trusted repo" % (proof.get("repo"),)
        elif proof.get("run_status") != "completed" or proof.get("run_conclusion") != "success" or not proof.get("run_updated_at"):
            why = "run not completed/successful (upload completion not established)"
        elif proof.get("artifact_expired"):
            why = "artifact expired (content cannot be re-verified)"
        elif proof.get("artifact_records_sha256") != manifest.get("records_sha256"):
            why = "artifact content digest != manifest records_sha256"
        elif proof.get("artifact_manifest_sha256") != manifest_sha256(manifest):
            why = "artifact manifest digest != manifest"
        else:
            try:
                # conservative: never earlier than the run's completion (artifact created/updated alone does not
                # prove the upload finished)
                times["artifact"] = max(ts(proof["artifact_uploaded_at"]), ts(proof["run_updated_at"]))
            except (ValueError, TypeError):
                why = "artifact_uploaded_at unparseable"
        if why:
            bad.append("artifact rejected: " + why)
    if proof.get("comment_created_at") or proof.get("comment_id") or proof.get("comment_body"):
        why = None
        lines = [x.strip() for x in str(proof.get("comment_body") or "").splitlines()]
        if not proof.get("comment_id"):
            why = "comment_id missing"
        elif proof.get("repo") != TRUSTED_REPO:
            why = "repo is not the trusted repo"
        elif proof_comment(manifest) not in lines:
            why = "comment body lacks the exact proof line for this manifest"
        elif not proof.get("comment_updated_at") or proof["comment_updated_at"] != proof.get("comment_created_at"):
            why = "comment edited or edit state unknown (created_at != updated_at)"
        else:
            try:
                times["comment"] = ts(proof["comment_created_at"])
            except (ValueError, TypeError):
                why = "comment_created_at unparseable"
        if why:
            bad.append("comment rejected: " + why)
    return times, bad


def committed_at(proof, manifest):
    times, bad = verified_times(proof, manifest)
    if bad:
        raise ValueError("; ".join(bad))
    if not times:
        raise ValueError("no verified commitment evidence (artifact or comment)")
    return min(times.values())


def llm_run_verification(records, manifest, proof, trusted):
    """(ok, reasons). LLM arms are server-time verified only when (a) proof came from collect_proof, (b) an unedited
    plan comment carrying this plan hash was created BEFORE (c) every arm's GitHub Actions run started, and each such
    run is completed+successful and finished no earlier than the arm's completed_at. No LLM arms -> (True, [])."""
    arms = [(r["question_id"], a, e) for r in records for a, e in (r.get("llm_arms") or {}).items() if (e or {}).get("status") == "ok"]
    if not arms:
        return True, []
    why = []
    if not trusted:
        return False, ["proof not collected from the API in-process"]
    lines = [x.strip() for x in str(proof.get("plan_comment_body") or "").splitlines()]
    plan_at = None
    if not proof.get("plan_comment_id"):
        why.append("no plan comment evidence")
    elif proof.get("repo") != TRUSTED_REPO:
        why.append("repo is not the trusted repo")
    elif plan_comment(manifest) not in lines:
        why.append("plan comment lacks exact plan line for this manifest")
    elif not proof.get("plan_comment_updated_at") or proof["plan_comment_updated_at"] != proof.get("plan_comment_created_at"):
        why.append("plan comment edited or edit state unknown")
    else:
        try:
            plan_at = ts(proof["plan_comment_created_at"])
        except (ValueError, TypeError):
            why.append("plan_comment_created_at unparseable")
    runs = proof.get("llm_runs") or {}
    for q, a, e in arms:
        run = runs.get(str(e.get("run_id")))
        if not run:
            why.append("%s/%s: run %r not fetched from API" % (q, a, e.get("run_id")))
            continue
        try:
            if run.get("status") != "completed" or run.get("conclusion") != "success":
                why.append("%s/%s: run not completed successfully" % (q, a))
            elif plan_at is not None and not plan_at < ts(run["run_started_at"]):
                why.append("%s/%s: run started before plan commitment was published" % (q, a))
            elif ts(e["completed_at"]) > ts(run["updated_at"]):
                why.append("%s/%s: arm completed_at later than run completion" % (q, a))
        except (KeyError, ValueError, TypeError):
            why.append("%s/%s: run timestamps unreadable" % (q, a))
    return not why, sorted(set(why))


def llm_output_provenance(records):
    """(ok, reasons). Raw prompt/response hashes inside the freeze are self-consistent but are not yet bound to the
    GitHub Actions run's own artifact (run_experiment.py does not emit one; that change awaits user approval), so an
    LLM output cannot be shown to come from that run. Always (False, reason) while any LLM arm exists."""
    if not any((e or {}).get("status") == "ok" for r in records for e in (r.get("llm_arms") or {}).values()):
        return True, []
    return False, ["LLM outputs not bound to a run-produced raw prompt/response artifact"]


REVIEW_KEYS = ("question_id", "source_url", "fetched_sha256", "public_at", "outcome", "reviewer", "reviewed_at", "evidence_ref")


def _utcnow():
    return datetime.now(timezone.utc)


def source_review_ok(res, review, now=None):
    """Reasons (empty = accepted) why an independent review record does not upgrade a resolution's outcome source.
    A review must say: someone obtained the original text of the source themselves (fetched_sha256 equals the sha256
    stated on the resolution), the source's first public time equals outcome_known_at, the event result it shows equals
    the resolution outcome, who reviewed it/when, and where the retained evidence lives. All must match; no network."""
    if not isinstance(review, dict):
        return ["no independent review record"]
    why = ["review missing %s" % k for k in REVIEW_KEYS if review.get(k) in (None, "")]
    if why:
        return why
    h = res.get("outcome_known_source_sha256")
    if review["source_url"] != res.get("outcome_known_source_url") or urlsplit(str(review["source_url"])).scheme != "https":
        why.append("review source_url differs from resolution or is not https")
    if not (isinstance(h, str) and HEX64.fullmatch(h)):
        why.append("resolution has no valid researcher snapshot digest (outcome_known_source_sha256)")
    elif not (isinstance(review["fetched_sha256"], str) and HEX64.fullmatch(review["fetched_sha256"])):
        why.append("reviewer snapshot digest (fetched_sha256) is not 64 hex")
    elif review_match(res, review) != "exact":
        # GPT-009: digests differ (normal for dynamic pages) -> semantic adjudication of BOTH retained snapshots required
        if review.get("researcher_snapshot_sha256") != h:
            why.append("reviewer snapshot digest differs from researcher digest and researcher_snapshot_sha256 does not "
                       "name the resolution's snapshot (semantic adjudication incomplete)")
        if review.get("researcher_evidence_ref") in (None, ""):
            why.append("semantic adjudication needs researcher_evidence_ref (retained researcher snapshot)")
        if review.get("source_consistent") is not True:
            why.append("semantic adjudication needs source_consistent: true")
        if not (isinstance(review.get("adjudication_note"), str) and review["adjudication_note"].strip()):
            why.append("semantic adjudication needs a non-empty adjudication_note")
    if type(review["outcome"]) is not int or review["outcome"] != res.get("outcome"):
        why.append("event result shown by source differs from resolution outcome")
    try:
        if ts(review["public_at"]) != ts(res.get("outcome_known_at")):
            why.append("source first-public time differs from outcome_known_at")
        at = ts(review["reviewed_at"])
        if at < ts(res.get("outcome_known_at")) or at < ts(res.get("resolved_at")):
            why.append("reviewed_at before outcome_known_at/resolved_at (review could not have seen the outcome)")
        if at > (now or _utcnow()):
            why.append("reviewed_at is in the future relative to the audit")
    except (ValueError, TypeError):
        why.append("review times unreadable")
    return why


def review_match(res, review):
    """'exact' (reviewer bytes == researcher bytes), 'semantic' (different bytes, researcher snapshot named) or None."""
    h = res.get("outcome_known_source_sha256")
    if not isinstance(review, dict) or not isinstance(h, str):
        return None
    if review.get("fetched_sha256") == h:
        return "exact"
    return "semantic" if review.get("researcher_snapshot_sha256") == h else None


# Semantic content only: two honest reviewers of a dynamic page will have different snapshot digests (GPT-009).
REVIEW_CONTENT_KEYS = ("source_url", "public_at", "outcome")


def authenticated_reviews(proof, trusted):
    """({question_id: [review]}, {comment_id: reason}) from API-fetched comments. Only an unedited comment in TRUSTED_REPO
    by a TRUSTED_REVIEWERS login with a commit-pinned evidence blob whose fetched bytes hash to fetched_sha256 counts;
    reviewer and reviewed_at come from the server (author login, created_at), never from the body."""
    found, rejected = {}, {}
    if not trusted:
        return found, rejected
    evidence = proof.get("review_evidence") or {}
    for c in proof.get("review_comments") or []:
        body = parse_review_comment(c.get("body"))
        ref = (body or {}).get("evidence_ref")
        why = None
        if proof.get("repo") != TRUSTED_REPO or not str(c.get("html_url") or "").startswith("https://github.com/%s/" % TRUSTED_REPO):
            why = "comment not in the trusted repo"
        elif c.get("login") not in TRUSTED_REVIEWERS:
            why = "author %r not an allow-listed reviewer" % (c.get("login"),)
        elif not c.get("updated_at") or c.get("updated_at") != c.get("created_at"):
            why = "comment edited or edit state unknown"
        elif body is None:
            why = "no single %s line" % REVIEW_LINE_PREFIX
        elif not IMMUTABLE_EVIDENCE.fullmatch(str(ref)):
            why = "evidence_ref is not a commit-SHA-pinned blob URL in the trusted repo"
        elif not evidence.get(ref) or evidence[ref] != body.get("fetched_sha256"):
            why = "fetched evidence blob sha256 != fetched_sha256"
        elif body.get("researcher_evidence_ref") not in (None, ""):
            rref = body["researcher_evidence_ref"]
            if not IMMUTABLE_EVIDENCE.fullmatch(str(rref)):
                why = "researcher_evidence_ref is not a commit-SHA-pinned blob URL in the trusted repo"
            elif not evidence.get(rref) or evidence[rref] != body.get("researcher_snapshot_sha256"):
                why = "fetched researcher snapshot blob sha256 != researcher_snapshot_sha256"
        if why:
            rejected[c.get("id")] = why
            continue
        found.setdefault(body.get("question_id"), []).append(
            dict(body, reviewer=c["login"], reviewed_at=c["created_at"], comment_id=c.get("id")))
    return found, rejected


def review_conflicts(claimed, authenticated):
    """Errors for duplicate/conflicting reviews of one question (fail closed: never pick one silently)."""
    errors, by_q = [], {}
    for x in claimed:
        by_q.setdefault(x.get("question_id"), {"claimed": [], "authenticated": []})["claimed"].append(x)
    for q, xs in authenticated.items():
        by_q.setdefault(q, {"claimed": [], "authenticated": []})["authenticated"].extend(xs)
    for q, d in sorted(by_q.items(), key=lambda kv: str(kv[0])):
        for kind in ("claimed", "authenticated"):
            if len(d[kind]) > 1:
                errors.append("%s: %d %s source reviews (duplicates are not resolved silently)" % (q, len(d[kind]), kind))
        contents = {canonical([x.get(k) for k in REVIEW_CONTENT_KEYS]) for x in d["claimed"] + d["authenticated"]}
        if len(contents) > 1:
            errors.append("%s: conflicting source reviews (url/digest/public time/outcome differ)" % q)
    return errors


def source_review_exclusion(resolutions, status, source_status, review_why):
    """Counts for the non-random exclusion GPT-009 asked to report. Denominator = resolved rows with an outcome_known_at
    that passed the commit/resolution checks (i.e. reached the outcome-source check)."""
    checked = [q for q in source_status]
    auth = [q for q in checked if source_status[q] == "authenticated"]
    excluded = [q for q in checked if source_status[q] != "authenticated"]
    by_reason = {}
    for q in excluded:
        reasons = review_why.get(q) or ["unknown"]
        key = reasons[0][len("authenticated: "):] if reasons[0].startswith("authenticated: ") else reasons[0]
        by_reason[key] = by_reason.get(key, 0) + 1  # primary (first) reason per excluded row
    with_known = {x.get("question_id") for x in resolutions if x.get("outcome_known_at")}
    return {"outcome_known_rows": len(with_known), "reached_source_check": len(checked),
            "not_checked_rejected_earlier": len([q for q in with_known if q not in source_status]),
            "authenticated": len(auth), "excluded": len(excluded),
            "exclusion_rate": round(len(excluded) / len(checked), 6) if checked else None,
            "excluded_by_status": {s: sum(1 for q in excluded if source_status[q] == s) for s in ("claimed", "unverified")},
            "excluded_by_reason": dict(sorted(by_reason.items())),
            "no_outcome_known_at": sum(1 for x in resolutions if not x.get("outcome_known_at"))}


def audit_proof(records, manifest, proof, resolutions, raw_text=None, source_reviews=None, now=None):
    report = validate(records, manifest, raw_text)
    errors = list(report["errors"])
    commit = None
    try:
        commit = committed_at(proof, manifest)
    except ValueError as exc:
        errors.append(str(exc))
    by_id = {r["question_id"]: r for r in records}
    trusted = isinstance(proof, CollectedProof)
    llm_ok, llm_why = llm_run_verification(records, manifest, proof, trusted)
    prov_ok, prov_why = llm_output_provenance(records)
    if llm_why and any(proof.get(k) for k in ("plan_comment_id", "plan_comment_body", "llm_runs")):
        errors.extend("LLM evidence rejected: " + w for w in llm_why)  # provided but failing -> fail closed
    for r in records:
        for a, e in (r.get("llm_arms") or {}).items():
            try:
                if e.get("status") == "ok" and (commit is None or ts(e["completed_at"]) > commit):
                    errors.append("%s: %s completed after committed_at" % (r["question_id"], a))
            except (KeyError, ValueError):
                errors.append("%s: %s completion time unreadable" % (r["question_id"], a))
    claimed_list = list(source_reviews or [])
    if any(not isinstance(x, dict) for x in claimed_list):
        errors.append("source review records must be JSON objects")
        claimed_list = [x for x in claimed_list if isinstance(x, dict)]
    auth, auth_rejected = authenticated_reviews(proof, trusted)
    errors.extend(review_conflicts(claimed_list, auth))
    claimed = {x.get("question_id"): x for x in claimed_list}  # duplicates already reported as errors above
    seen, status, unsourced, source_status, review_why, match = set(), {}, [], {}, {}, {}
    for res in resolutions:
        q = res.get("question_id")
        if set(res) - RESOLUTION_KEYS:
            errors.append("%s: resolution row carries non-resolution fields %s" % (q, sorted(set(res) - RESOLUTION_KEYS)))
        if q in seen:
            errors.append("%s: duplicate resolution" % q)
        seen.add(q)
        if q not in by_id:
            errors.append("%s: resolution for question not in freeze (post-hoc backfill)" % q)
            continue
        if type(res.get("outcome")) is not int or res["outcome"] not in (0, 1):
            errors.append("%s: outcome must be int 0/1" % q)
        r = by_id[q]
        try:
            resolved = ts(res["resolved_at"])
            ok = commit is not None and ts(r["evidence_max_at"]) <= ts(r["forecast_at"]) <= commit < resolved
        except (KeyError, ValueError):
            ok, resolved = False, None
        if not ok:
            errors.append("%s: requires evidence_max_at <= forecast_at <= committed_at < resolved_at" % q)
            status[q] = "rejected"
            continue
        status[q] = "committed_before_resolution"
        if res.get("outcome_known_at"):
            # Outcome-source status is "unverified" by default: URL shape + a 64-hex string prove nothing. A matching local
            # review is only "claimed" (self-asserted, sensitivity-only). Strict needs an "authenticated" review: an
            # API-fetched, unedited, allow-listed comment with a hash-checked immutable evidence blob (trusted proof only).
            if not trusted:
                unsourced.append(q); source_status[q] = "unverified"
                review_why[q] = ["offline/untrusted proof: sources cannot be verified"]
                continue
            a_why = source_review_ok(res, (auth.get(q) or [None])[0], now)
            if a_why:
                c_why = source_review_ok(res, claimed.get(q), now)
                unsourced.append(q)
                source_status[q] = "claimed" if not c_why else "unverified"
                review_why[q] = ["authenticated: " + w for w in a_why] + ["claimed: " + w for w in c_why]
                continue
            source_status[q] = "authenticated"
            match[q] = review_match(res, auth[q][0])
            try:
                known = ts(res["outcome_known_at"])
                if known > resolved:
                    errors.append("%s: outcome_known_at after resolved_at" % q)
                elif commit < known:
                    status[q] = "committed_before_outcome_known"
                else:
                    errors.append("%s: committed_at not before outcome_known_at (outcome already public)" % q)
                    status[q] = "rejected"
            except ValueError:
                errors.append("%s: outcome_known_at unparseable" % q)
                status[q] = "rejected"
    strict = sorted(q for q, s in status.items() if s == "committed_before_outcome_known")
    sens = sorted(q for q, s in status.items() if s == "committed_before_resolution")
    exclusion = source_review_exclusion(resolutions, status, source_status, review_why)
    if not trusted:  # offline JSON is never evidence: nothing is strict, everything is unverified
        status = {q: "unverified" for q in status}
        strict, sens = [], []
    return {"ok": not errors, "errors": errors, "trusted": trusted, "committed_at": commit.isoformat() if commit else None,
            "llm_run_timing_verified": bool(trusted and llm_ok), "llm_output_provenance_verified": prov_ok,
            "llm_verified": bool(trusted and llm_ok and prov_ok),  # = both; only this may be called a real LLM main analysis
            "llm_unverified_reasons": llm_why + prov_why,
            "outcome_known_unsourced_ids": sorted(unsourced),
            "outcome_source_status": {q: source_status.get(q, "unverified") for q in status},
            "source_review_claimed_ids": sorted(q for q, s in source_status.items() if s == "claimed"),
            "source_review_authenticated_ids": sorted(q for q, s in source_status.items() if s == "authenticated"),
            "source_review_reasons": review_why, "review_comments_rejected": auth_rejected,
            "source_review_match": {q: match[q] for q in sorted(match)},
            "digest_exact_match_ids": sorted(q for q, m in match.items() if m == "exact"),
            "semantic_adjudicated_ids": sorted(q for q, m in match.items() if m == "semantic"),
            "source_review_exclusion": exclusion,
            "outcome_known_note": "outcome sources are unverified by default; a local review (--source-reviews) is only "
                                  "'claimed' (sensitivity-only); strict needs an 'authenticated' review comment (unedited, "
                                  "allow-listed author, commit-pinned evidence blob whose sha256 matches) fetched from the API",
            "resolved": len(seen), "records": len(records), "proof_status": status,
            "strict_ids": strict, "sensitivity_ids": sens}


def benchmark_rows(records, resolutions, audit=None, candidate="llm_candidate", reference="market_raw",
                   baseline="llm_baseline", include_sensitivity=False):
    """Rows compatible with praxis/benchmark.py and praxis/power_analysis.py (resolved only).
    prospective=True only when a successful audit_proof report is supplied. LLM comparisons use the
    pre-selected subset only; selected-but-failed questions stay as rows with a None arm (kept in the denominator)."""
    proven = bool(audit and audit.get("ok") and audit.get("trusted"))
    status = (audit or {}).get("proof_status", {}) if proven else {}
    uses_llm = any(a in LLM_ARMS for a in (candidate, baseline, reference))
    if proven and uses_llm and not audit.get("llm_run_timing_verified"):
        proven, status = False, {}  # LLM arms are not server-time verified: exploratory only
    res = {x["question_id"]: x for x in resolutions}
    rows = []
    for r in records:
        q = r["question_id"]
        if q not in res or (uses_llm and not r["llm_selected"]):
            continue
        strict = proven and status.get(q) == "committed_before_outcome_known"
        if proven and not strict and not include_sensitivity:
            continue
        x = res[q]
        rows.append({"split": "holdout", "id": q, "outcome": x["outcome"],
                     "evidence_max_at": r["evidence_max_at"], "forecast_at": r["forecast_at"],
                     "resolved_at": x["resolved_at"], "source": r["source"], "event_group": r["event_group"],
                     "baseline": r["arms"][baseline], "candidate": r["arms"][candidate], "reference": r["arms"][reference],
                     "llm_selected": r["llm_selected"], "llm_status": r["llm_status"],
                     "llm_main_analysis": bool(proven and uses_llm and (audit or {}).get("llm_verified")),
                     "prospective": proven, "strict": strict,
                     "proof_status": status.get(q, "unproven") if proven else "unverified"})
    return rows


def _jsonl(path):
    return [json.loads(x) for x in Path(path).read_text(encoding="utf-8").splitlines() if x.strip()]


def _proof_args(sp):
    """Trusted: --repo/--run-id/--artifact-id re-fetch evidence from the GitHub API now. --proof-json is an offline
    file and is only ever reported as unverified."""
    sp.add_argument("--repo"); sp.add_argument("--run-id"); sp.add_argument("--artifact-id")
    sp.add_argument("--comment-id"); sp.add_argument("--plan-comment-id")
    sp.add_argument("--source-reviews", help="JSONL of local outcome-source review records (see source_review_ok); "
                    "self-asserted, so at most 'claimed' -> sensitivity-only, never strict")
    sp.add_argument("--review-comment-id", action="append", default=[],
                    help="issue/PR comment id carrying a PRAXIS-SOURCE-REVIEW line (repeatable); fetched from the API")
    sp.add_argument("--proof-json", help="offline proof file: treated as UNVERIFIED (never strict/prospective)")


def _reviews(args):
    return _jsonl(args.source_reviews) if getattr(args, "source_reviews", None) else None


def _get_proof(args, manifest, records):
    """Return a proof object or None. API arguments win; they are fetched fresh, never read from disk."""
    if args.run_id or args.artifact_id or args.repo:
        if not (args.repo and args.run_id and args.artifact_id):
            raise ValueError("--repo, --run-id and --artifact-id are all required to re-fetch API evidence")
        return collect_proof(manifest, args.repo, args.run_id, args.artifact_id, args.comment_id,
                             plan_comment_id=args.plan_comment_id, records=records,
                             review_comment_ids=getattr(args, "review_comment_id", None) or ())
    if args.proof_json:
        return json.loads(Path(args.proof_json).read_text(encoding="utf-8"))
    return None


def main(argv=None):
    p = argparse.ArgumentParser(description="Praxis prospective freeze (offline)")
    sub = p.add_subparsers(dest="cmd", required=True)
    pl = sub.add_parser("plan"); pl.add_argument("candidates"); pl.add_argument("config")
    b = sub.add_parser("build"); b.add_argument("candidates"); b.add_argument("config"); b.add_argument("outdir")
    b.add_argument("--llm"); b.add_argument("--plan-sha256")
    v = sub.add_parser("validate"); v.add_argument("outdir")
    c = sub.add_parser("proof-comment"); c.add_argument("outdir")
    cp = sub.add_parser("collect-proof"); cp.add_argument("outdir"); cp.add_argument("--repo", required=True)
    cp.add_argument("--run-id", required=True); cp.add_argument("--artifact-id", required=True); cp.add_argument("--comment-id")
    cp.add_argument("--plan-comment-id")
    sub.add_parser("plan-comment").add_argument("outdir")
    a = sub.add_parser("audit-proof"); a.add_argument("outdir"); a.add_argument("resolutions"); _proof_args(a)
    m = sub.add_parser("benchmark-rows"); m.add_argument("outdir"); m.add_argument("resolutions")
    _proof_args(m); m.add_argument("--allow-unproven", action="store_true"); m.add_argument("--include-sensitivity", action="store_true")
    for name, default in (("candidate", "llm_candidate"), ("reference", "market_raw"), ("baseline", "llm_baseline")):
        m.add_argument("--" + name, default=default)
    args = p.parse_args(argv)
    if args.cmd in ("plan", "build"):
        cands, cfg = _jsonl(args.candidates), json.loads(Path(args.config).read_text(encoding="utf-8"))
        if args.cmd == "plan":
            print(json.dumps(plan_commitment(cands, cfg), indent=2))
            return 0
        llm = {x["question_id"]: x for x in _jsonl(args.llm)} if args.llm else {}
        try:
            records, manifest = build_freeze(cands, cfg, llm, args.plan_sha256)
        except ValueError as exc:
            print(json.dumps({"ok": False, "errors": [str(exc)]}, indent=2))
            return 1
        write_freeze(args.outdir, records, manifest)
        out = {"records_sha256": manifest["records_sha256"], "manifest_sha256": manifest_sha256(manifest),
               "plan_commitment_sha256": manifest["plan_commitment_sha256"], "population_size": manifest["population_size"],
               "llm_selected": manifest["llm_selected"], "rejected": len(manifest["rejected"])}
    else:
        records, manifest, raw = load_freeze(args.outdir)
        if args.cmd == "proof-comment":
            print(proof_comment(manifest))
            return 0
        if args.cmd == "plan-comment":
            print(plan_comment(manifest))
            return 0
        if args.cmd == "collect-proof":
            out = collect_proof(manifest, args.repo, args.run_id, args.artifact_id, args.comment_id,
                                plan_comment_id=args.plan_comment_id, records=records)
        elif args.cmd == "validate":
            out = validate(records, manifest, raw)
        elif args.cmd == "audit-proof":
            try:
                proof = _get_proof(args, manifest, records)
            except (ValueError, subprocess.CalledProcessError, OSError) as exc:
                print(json.dumps({"ok": False, "errors": ["evidence collection failed: %s" % exc]}, indent=2)); return 1
            if proof is None:
                print(json.dumps({"ok": False, "errors": ["need API args or --proof-json"]}, indent=2)); return 1
            out = audit_proof(records, manifest, proof, _jsonl(args.resolutions), raw, _reviews(args))
        else:  # benchmark-rows: verify first; print nothing unless verification passes
            res = _jsonl(args.resolutions)
            try:
                proof = _get_proof(args, manifest, records)
            except (ValueError, subprocess.CalledProcessError, OSError) as exc:
                print(json.dumps({"ok": False, "errors": ["evidence collection failed: %s" % exc]}, indent=2)); return 1
            if proof is not None:
                audit = audit_proof(records, manifest, proof, res, raw, _reviews(args))
            elif args.allow_unproven:
                audit = validate(records, manifest, raw)
            else:
                print(json.dumps({"ok": False, "errors": ["API evidence args (--repo --run-id --artifact-id) required; --proof-json/--allow-unproven give unverified exploratory rows only"]}, indent=2))
                return 1
            if not audit["ok"]:
                print(json.dumps(audit, indent=2, ensure_ascii=False))
                return 1
            for row in benchmark_rows(records, res, audit if proof is not None else None, args.candidate, args.reference,
                                      args.baseline, args.include_sensitivity):
                print(canonical(row))
            return 0
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0 if out.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
