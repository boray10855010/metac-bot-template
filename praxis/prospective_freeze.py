"""Prospective freeze pipeline for Praxis (offline, stdlib only, no model calls).

A *freeze* captures, at collection time and before any outcome is known, one record per
eligible binary question with four same-question comparison slots:
    market_raw, frozen_calibrator, llm_baseline, llm_candidate
The market and calibrator slots cover the whole eligible population; the two LLM slots
are filled only for a fixed-seed subsample (llm_selected=True). Event groups are assigned
by a pre-registered deterministic rule (CLUSTER_RULE_VERSION) using freeze-time fields only.

Commitment: records are written as canonical JSONL whose SHA256 (records_sha256) goes into
a manifest. After the artifact is uploaded, a proof block records the server-side
artifact_uploaded_at (plus run_id, head_sha, artifact_id) and optionally a PR/issue comment
created_at carrying proof_comment(). Outcomes live in a separate resolutions file and never
modify frozen records. audit-proof requires, per resolved question,
    evidence_max_at <= forecast_at <= committed_at < resolved_at
where committed_at is artifact_uploaded_at (or the comment created_at if earlier and present).

CLI:
    python -m praxis.prospective_freeze build CANDIDATES.jsonl CONFIG.json OUTDIR [--llm LLM.jsonl]
    python -m praxis.prospective_freeze validate OUTDIR
    python -m praxis.prospective_freeze proof-comment OUTDIR
    python -m praxis.prospective_freeze audit-proof OUTDIR PROOF.json RESOLUTIONS.jsonl
    python -m praxis.prospective_freeze benchmark-rows OUTDIR RESOLUTIONS.jsonl [--candidate llm_candidate --reference market_raw --baseline llm_baseline]
"""
import argparse
import hashlib
import json
import math
import re
from datetime import datetime
from pathlib import Path

SCHEMA_VERSION = "praxis-freeze/1"
CLUSTER_RULE_VERSION = "event-cluster/v1"
ARMS = ("market_raw", "frozen_calibrator", "llm_baseline", "llm_candidate")
LLM_ARMS = ("llm_baseline", "llm_candidate")
RECORDS_FILE = "freeze_records.jsonl"
MANIFEST_FILE = "freeze_manifest.json"
STOPWORDS = frozenset("will the and for with from that this than what when which before after into over under "
                      "about there their they been have more less least most does into than year years month "
                      "week day end by of in on to at be a an or is it as".split())
RESOLUTION_KEYS = {"question_id", "outcome", "resolved_at", "resolution_source", "recorded_at"}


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


# ---------- pre-registered event clustering ----------
def _norm(text):
    return re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")


def title_signature(title):
    tokens = [t for t in re.findall(r"[a-z]+", str(title).lower()) if len(t) >= 4 and t not in STOPWORDS]
    return "+".join(sorted(sorted(set(tokens), key=lambda t: (-len(t), t))[:3])) or "untitled"


def assign_event_group(c):
    """event-cluster/v1, freeze-time fields only (never outcome or resolution time).
    1) source-provided group/series id; 2) resolution source + scheduled close date;
    3) title signature (3 longest content words, sorted). Ambiguity merges conservatively."""
    source = _norm(c.get("source") or "unknown")
    if c.get("group_id"):
        return "%s:group:%s" % (source, _norm(c["group_id"]))
    if c.get("resolution_source"):
        return "%s:res:%s:%s" % (source, _norm(c["resolution_source"]), str(c["scheduled_close_at"])[:10])
    return "%s:title:%s" % (source, title_signature(c.get("title", "")))


# ---------- fixed-seed LLM subsample ----------
def subsample_rank(seed, freeze_id, question_id):
    return sha256_text("%s|%s|%s" % (seed, freeze_id, question_id))


def select_llm_subset(question_ids, seed, freeze_id, k):
    ranked = sorted(question_ids, key=lambda q: (subsample_rank(seed, freeze_id, q), q))
    return set(ranked[:max(0, min(k, len(ranked)))])


# ---------- frozen calibrator ----------
def calibrate(p, a, b):
    p = min(1 - 1e-6, max(1e-6, p))
    z = a + b * math.log(p / (1 - p))
    return 1 / (1 + math.exp(-z))


# ---------- build ----------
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
    except (KeyError, ValueError):
        return "missing_or_bad_timestamp"
    return None


def build_freeze(candidates, config, llm_results=None):
    llm_results = llm_results or {}
    seed, freeze_id, k = config["llm_subsample_seed"], config["freeze_id"], int(config["llm_k"])
    cal = config["calibrator"]
    seen, eligible, rejected = set(), [], []
    for c in candidates:
        qid = c.get("question_id")
        reason = "duplicate_id" if qid in seen else eligibility(c)
        seen.add(qid)
        (rejected.append({"question_id": qid, "reason": reason}) if reason else eligible.append(c))
    selected = select_llm_subset([c["question_id"] for c in eligible], seed, freeze_id, k)
    n = len(eligible)
    records = []
    for c in eligible:
        qid = c["question_id"]
        res = llm_results.get(qid) if qid in selected else None
        status = "not_selected" if qid not in selected else ("ok" if res and all(probability(res.get(a)) for a in ("baseline", "candidate")) else "missing")
        records.append({
            "schema_version": SCHEMA_VERSION, "freeze_id": freeze_id, "question_id": qid,
            "source": c["source"], "url": c.get("url"), "title": c.get("title"),
            "created_at": c.get("created_at"), "scheduled_close_at": c["scheduled_close_at"],
            "forecast_at": c["forecast_at"], "evidence_max_at": c["evidence_max_at"],
            "snapshot_sha256": c.get("snapshot_sha256") or sha256_text(canonical(c.get("snapshot", {}))),
            "group_id": c.get("group_id"), "resolution_source": c.get("resolution_source"),
            "event_group": assign_event_group(c), "cluster_rule_version": CLUSTER_RULE_VERSION,
            "llm_subsample_seed": seed, "llm_inclusion_prob": (min(k, n) / n) if n else 0.0,
            "llm_selected": qid in selected, "llm_status": status,
            "llm_model": (res or {}).get("model") if status == "ok" else None,
            "llm_cost_usd": (res or {}).get("cost_usd") if status == "ok" else None,
            "calibrator_version": cal["version"],
            "arms": {"market_raw": c["market_prob"],
                     "frozen_calibrator": round(calibrate(c["market_prob"], cal["a"], cal["b"]), 12),
                     "llm_baseline": res["baseline"] if status == "ok" else None,
                     "llm_candidate": res["candidate"] if status == "ok" else None},
        })
    text = records_text(records)
    manifest = {
        "schema_version": SCHEMA_VERSION, "freeze_id": freeze_id, "cluster_rule_version": CLUSTER_RULE_VERSION,
        "llm_subsample_seed": seed, "llm_k": k, "calibrator": cal,
        "candidates_seen": len(candidates), "population_size": n, "llm_selected": len(selected),
        "llm_ok": sum(r["llm_status"] == "ok" for r in records), "rejected": rejected,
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
    seed, fid, k = manifest.get("llm_subsample_seed"), manifest.get("freeze_id"), manifest.get("llm_k", 0)
    expected = select_llm_subset(ids, seed, fid, k)
    cal = manifest.get("calibrator", {})
    for r in records:
        q = r.get("question_id")
        try:
            if not ts(r["evidence_max_at"]) <= ts(r["forecast_at"]) < ts(r["scheduled_close_at"]):
                errors.append("%s: chronology/temporal leakage" % q)
        except (KeyError, ValueError):
            errors.append("%s: missing or naive timestamp" % q)
        if r.get("schema_version") != SCHEMA_VERSION or r.get("freeze_id") != fid:
            errors.append("%s: schema/freeze mismatch" % q)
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
        if probability(arms["market_raw"]) and cal and abs(calibrate(arms["market_raw"], cal["a"], cal["b"]) - arms["frozen_calibrator"]) > 1e-9:
            errors.append("%s: frozen_calibrator differs from registered parameters" % q)
        llm = [arms[a] for a in LLM_ARMS]
        if r.get("llm_status") == "ok":
            if not (r.get("llm_selected") and all(probability(p) for p in llm)):
                errors.append("%s: llm slots invalid" % q)
        elif any(p is not None for p in llm):
            errors.append("%s: llm values present outside selected/ok subset" % q)
    return {"ok": not errors, "errors": errors, "records": len(records),
            "llm_selected": sum(bool(r.get("llm_selected")) for r in records)}


def committed_at(proof):
    times = [ts(proof[k]) for k in ("artifact_uploaded_at", "comment_created_at") if proof.get(k)]
    if not times:
        raise ValueError("proof needs artifact_uploaded_at or comment_created_at")
    return min(times)


def audit_proof(records, manifest, proof, resolutions, raw_text=None):
    report = validate(records, manifest, raw_text)
    errors = list(report["errors"])
    for k in ("run_id", "head_sha", "artifact_id", "artifact_uploaded_at"):
        if not proof.get(k):
            errors.append("proof missing %s" % k)
    if proof.get("records_sha256") != manifest.get("records_sha256"):
        errors.append("proof records_sha256 does not match manifest")
    if proof.get("comment_body") and proof_comment(manifest) not in proof["comment_body"]:
        errors.append("proof comment does not carry this manifest digest")
    try:
        commit = committed_at(proof)
    except ValueError as exc:
        errors.append(str(exc))
        commit = None
    by_id = {r["question_id"]: r for r in records}
    seen = set()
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
            ok = ts(r["evidence_max_at"]) <= ts(r["forecast_at"]) and commit is not None and ts(r["forecast_at"]) <= commit < ts(res["resolved_at"])
        except (KeyError, ValueError):
            ok = False
        if not ok:
            errors.append("%s: requires evidence_max_at <= forecast_at <= committed_at < resolved_at" % q)
    return {"ok": not errors, "errors": errors, "committed_at": commit.isoformat() if commit else None,
            "resolved": len(seen), "records": len(records)}


def benchmark_rows(records, resolutions, candidate="llm_candidate", reference="market_raw", baseline="llm_baseline"):
    """Rows compatible with praxis/benchmark.py and praxis/power_analysis.py (resolved only)."""
    res = {x["question_id"]: x for x in resolutions}
    rows = []
    for r in records:
        if r["question_id"] not in res:
            continue
        x = res[r["question_id"]]
        rows.append({"split": "holdout", "id": r["question_id"], "outcome": x["outcome"],
                     "evidence_max_at": r["evidence_max_at"], "forecast_at": r["forecast_at"],
                     "resolved_at": x["resolved_at"], "source": r["source"], "event_group": r["event_group"],
                     "baseline": r["arms"][baseline], "candidate": r["arms"][candidate], "reference": r["arms"][reference],
                     "llm_selected": r["llm_selected"], "prospective": True})
    return rows


def _jsonl(path):
    return [json.loads(x) for x in Path(path).read_text(encoding="utf-8").splitlines() if x.strip()]


def main(argv=None):
    p = argparse.ArgumentParser(description="Praxis prospective freeze (offline)")
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build"); b.add_argument("candidates"); b.add_argument("config"); b.add_argument("outdir"); b.add_argument("--llm")
    v = sub.add_parser("validate"); v.add_argument("outdir")
    c = sub.add_parser("proof-comment"); c.add_argument("outdir")
    a = sub.add_parser("audit-proof"); a.add_argument("outdir"); a.add_argument("proof"); a.add_argument("resolutions")
    m = sub.add_parser("benchmark-rows"); m.add_argument("outdir"); m.add_argument("resolutions")
    for name in ("candidate", "reference", "baseline"):
        m.add_argument("--" + name, default={"candidate": "llm_candidate", "reference": "market_raw", "baseline": "llm_baseline"}[name])
    args = p.parse_args(argv)
    if args.cmd == "build":
        llm = {x["question_id"]: x for x in _jsonl(args.llm)} if args.llm else {}
        records, manifest = build_freeze(_jsonl(args.candidates), json.loads(Path(args.config).read_text(encoding="utf-8")), llm)
        write_freeze(args.outdir, records, manifest)
        out = {"records_sha256": manifest["records_sha256"], "manifest_sha256": manifest_sha256(manifest),
               "population_size": manifest["population_size"], "llm_selected": manifest["llm_selected"], "rejected": len(manifest["rejected"])}
    elif args.cmd == "benchmark-rows":
        records, _, _ = load_freeze(args.outdir)
        for row in benchmark_rows(records, _jsonl(args.resolutions), args.candidate, args.reference, args.baseline):
            print(canonical(row))
        return 0
    else:
        records, manifest, raw = load_freeze(args.outdir)
        if args.cmd == "proof-comment":
            print(proof_comment(manifest))
            return 0
        if args.cmd == "validate":
            out = validate(records, manifest, raw)
        else:
            out = audit_proof(records, manifest, json.loads(Path(args.proof).read_text(encoding="utf-8")), _jsonl(args.resolutions), raw)
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0 if out.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
