"""Pre-registered daily LLM sub-batch for freeze batch 001 (offline only; no network, no model calls).

GPT-013 (c): the frozen batch-001 LLM subsample (k=100 -> 200 requests) cannot run under the 4 requests/day
cap. This module derives a SEPARATE, deterministic daily schedule from the frozen records without modifying them:

  * pool        = frozen records with llm_selected == True (the pre-registered LLM subsample, order-free set)
  * order       = sha256(SEED + "|" + question_id) ascending (fixed seed, fixed order, recorded in the schedule)
  * per day D   = at most 2 questions x 2 arms = at most 4 requests, failures included, no retry
  * eligibility = scheduled_close_at (Manifold closeTime) >= D+1 00:00Z, i.e. the market is still scheduled to be
                  open for the whole run day; a question is assigned at most once; days are never shifted.
  * no backfill = a slot whose day has passed, or whose market is resolved/closed at run time, is SKIPPED and
                  recorded as skipped; it is never replaced by another question and never re-run later.

closeTime is NOT resolution time. Manifold markets may resolve before closeTime (early resolution) or long after
it (late resolution, CANCEL, MKT). Therefore:
  * runtime_gate() must be applied at run time to the live market state (isResolved / closeTime) before any
    request; a market that is already resolved is skipped (its result may be known);
  * outcome_status() scores only on the ACTUAL resolution (YES/NO with resolutionTime strictly after the
    sub-batch forecast time). Unresolved questions are reported as "unresolved"; CANCEL/MKT are excluded and
    counted; nothing is imputed from closeTime or market probability.

The frozen batch-001 files are read-only inputs; their records_sha256 is checked and referenced.
This module is NOT wired into any workflow and performs no I/O beyond reading/writing local files.

  python -m praxis.llm_daily_subbatch build    # (re)write praxis/llm_daily_subbatch_001/schedule.json + SHA256SUMS
  python -m praxis.llm_daily_subbatch verify   # recompute and compare; exit 1 on any mismatch
"""
import hashlib
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BATCH_DIR = ROOT / "freeze_batch_001"
RECORDS = BATCH_DIR / "freeze" / "freeze_records.jsonl"
MANIFEST = BATCH_DIR / "freeze" / "freeze_manifest.json"
OUT_DIR = ROOT / "llm_daily_subbatch_001"
SCHEDULE = OUT_DIR / "schedule.json"
SUMS = OUT_DIR / "SHA256SUMS"

SCHEMA_VERSION = "praxis-llm-daily-subbatch/1"
SUBBATCH_ID = "llm-daily-subbatch-001"
SEED = "praxis-freeze-batch-001-llm-daily-v1"
START_DATE = "2026-12-15"          # first UTC run day; days before approval are skipped, never shifted
MAX_QUESTIONS_PER_DAY = 2
ARMS = ("llm_baseline", "llm_candidate")
MAX_REQUESTS_PER_DAY = MAX_QUESTIONS_PER_DAY * len(ARMS)   # 4, failures included, no retry
BASE_BRANCH_COMMIT = "1d159c0"     # praxis/freeze-batch-001 head that holds the frozen records


def sha256_bytes(b):
    return hashlib.sha256(b).hexdigest()


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def iso_z(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def order_key(seed, question_id):
    return sha256_bytes((seed + "|" + question_id).encode("utf-8"))


def load_frozen(records_path=RECORDS, manifest_path=MANIFEST):
    raw = Path(records_path).read_bytes()
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    digest = sha256_bytes(raw)
    if manifest.get("records_sha256") != digest:
        raise ValueError("frozen records sha256 %s != manifest records_sha256 %s" % (digest, manifest.get("records_sha256")))
    records = [json.loads(x) for x in raw.decode("utf-8").splitlines() if x.strip()]
    if len(records) != manifest.get("record_count"):
        raise ValueError("record_count mismatch")
    return records, manifest, digest, sha256_bytes(Path(manifest_path).read_bytes())


def derive_schedule(records, start_date=START_DATE, seed=SEED, per_day=MAX_QUESTIONS_PER_DAY):
    """Pure function: deterministic day -> questions assignment. Returns (days, unscheduled)."""
    pool = [r for r in records if r.get("llm_selected") is True]
    ids = [r["question_id"] for r in pool]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate question_id in LLM pool")
    pool.sort(key=lambda r: (order_key(seed, r["question_id"]), r["question_id"]))
    remaining = list(pool)
    day = datetime.strptime(start_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    days = []
    while remaining:
        day_end = day + timedelta(days=1)
        if all(ts(r["scheduled_close_at"]) < day_end for r in remaining):
            break  # nothing left can be run without closing during/before the run day
        picked = []
        for r in remaining:
            if len(picked) == per_day:
                break
            if ts(r["scheduled_close_at"]) >= day_end:
                picked.append(r)
        for r in picked:
            remaining.remove(r)
        slots = []
        for j, r in enumerate(picked):
            arm_order = list(ARMS) if int(order_key(seed + "|arms", r["question_id"]), 16) % 2 == 0 else list(reversed(ARMS))
            slots.append({"slot": j, "question_id": r["question_id"], "url": r["url"], "title": r["title"],
                          "scheduled_close_at": r["scheduled_close_at"], "order_key": order_key(seed, r["question_id"]),
                          "arm_order": arm_order, "requests": len(ARMS)})
        days.append({"run_date": day.strftime("%Y-%m-%d"), "window_start": iso_z(day), "window_end": iso_z(day_end),
                     "questions": len(slots), "max_requests": sum(s["requests"] for s in slots), "slots": slots})
        day = day_end
    unscheduled = [{"question_id": r["question_id"], "scheduled_close_at": r["scheduled_close_at"],
                    "reason": "not reached under the 2 questions/day cap before its closeTime (no later run day ends before close)"} for r in remaining]
    return days, unscheduled


def build_schedule(records_path=RECORDS, manifest_path=MANIFEST, start_date=START_DATE, seed=SEED):
    records, manifest, records_sha, manifest_file_sha = load_frozen(records_path, manifest_path)
    days, unscheduled = derive_schedule(records, start_date, seed)
    sched = {
        "schema_version": SCHEMA_VERSION, "subbatch_id": SUBBATCH_ID, "status": "pre-registered; NOT executed; requires owner approval and runner/workflow wiring",
        "source": {"freeze_id": manifest["freeze_id"], "records_file": "praxis/freeze_batch_001/freeze/freeze_records.jsonl",
                   "records_sha256": records_sha, "manifest_file": "praxis/freeze_batch_001/freeze/freeze_manifest.json",
                   "manifest_file_sha256": manifest_file_sha, "base_commit": BASE_BRANCH_COMMIT,
                   "frozen_records_modified": False, "llm_pool": "records with llm_selected == true",
                   "llm_pool_size": sum(1 for r in records if r.get("llm_selected") is True),
                   "freeze_llm_subsample_seed": manifest.get("llm_subsample_seed")},
        "seed": seed, "order_rule": "ascending sha256(seed + '|' + question_id); arm order: sha256(seed + '|arms|' + question_id) even -> baseline first",
        "start_date": start_date, "arms": list(ARMS), "max_questions_per_day": MAX_QUESTIONS_PER_DAY,
        "max_requests_per_day": MAX_REQUESTS_PER_DAY,
        "rules": {
            "request_cap": "at most 4 requests per run day, failed requests included; no retry; no fifth request",
            "eligibility": "scheduled_close_at (Manifold closeTime) >= window_end of the run day",
            "runtime_gate": "immediately before the first request of a slot, fetch market state; skip the slot (no requests) if isResolved or closeTime <= now or now outside the run window",
            "no_backfill": "skipped slots and missed days are recorded as skipped and never replaced, re-run or shifted; known results are never forecast",
            "frozen_batch": "batch-001 records/manifest are not modified; sub-batch forecasts are stored separately",
            "close_time_is_not_resolution": "closeTime is only a scheduling bound; scoring uses actual resolution (YES/NO with resolutionTime > sub-batch forecast time); unresolved -> reported as unresolved; CANCEL/MKT -> excluded and counted; never imputed",
        },
        "totals": {"days": len(days), "scheduled_questions": sum(d["questions"] for d in days),
                   "max_requests": sum(d["max_requests"] for d in days), "unscheduled": len(unscheduled)},
        "days": days, "unscheduled": unscheduled,
    }
    sched["schedule_sha256"] = sha256_bytes(canonical(sched))
    return sched


def schedule_self_hash_ok(sched):
    body = {k: v for k, v in sched.items() if k != "schedule_sha256"}
    return sched.get("schedule_sha256") == sha256_bytes(canonical(body))


def render(sched):
    return json.dumps(sched, indent=1, sort_keys=True, ensure_ascii=False) + "\n"


def write(out_dir=OUT_DIR, **kw):
    sched = build_schedule(**kw)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    text = render(sched).encode("utf-8")
    (out_dir / "schedule.json").write_bytes(text)
    (out_dir / "SHA256SUMS").write_text("%s  schedule.json\n" % sha256_bytes(text), encoding="utf-8")
    return sched


def verify(out_dir=OUT_DIR, **kw):
    out_dir = Path(out_dir)
    errors = []
    text = (out_dir / "schedule.json").read_bytes()
    sched = json.loads(text)
    if not schedule_self_hash_ok(sched):
        errors.append("schedule_sha256 does not match content")
    if render(build_schedule(**kw)).encode("utf-8") != text:
        errors.append("schedule.json differs from deterministic rebuild")
    sums = (out_dir / "SHA256SUMS").read_text(encoding="utf-8").split()
    if sums[:1] != [sha256_bytes(text)]:
        errors.append("SHA256SUMS does not match schedule.json")
    for d in sched["days"]:
        if d["questions"] > MAX_QUESTIONS_PER_DAY or d["max_requests"] > MAX_REQUESTS_PER_DAY:
            errors.append("cap exceeded on " + d["run_date"])
        for s in d["slots"]:
            if ts(s["scheduled_close_at"]) < ts(d["window_end"]):
                errors.append("question closes before end of run day: %s %s" % (d["run_date"], s["question_id"]))
    return {"ok": not errors, "errors": errors, "schedule_sha256": sched.get("schedule_sha256")}


def runtime_gate(slot, run_date_window, market_state, now):
    """Decide at run time whether a scheduled slot may be run. Pure; the caller supplies the live market state.

    Returns (allowed: bool, reason: str). A disallowed slot is recorded as skipped and NOT replaced.
    """
    start, end = ts(run_date_window["window_start"]), ts(run_date_window["window_end"])
    now = ts(now) if isinstance(now, str) else now
    if not (start <= now < end):
        return False, "outside run window (missed day; no backfill)"
    if market_state is None:
        return False, "market state unavailable (fail closed)"
    if market_state.get("isResolved"):
        return False, "market already resolved (result may be known; no backfill)"
    close = market_state.get("closeTime")
    if close is None or ts(close) <= now:
        return False, "market closed or closeTime unknown"
    return True, "ok"


def outcome_status(outcome, forecast_at):
    """Classify one sub-batch row for scoring using the ACTUAL resolution, never closeTime.

    Returns {"status": ..., "y": 0/1/None}. status in: scored | unresolved | excluded_resolution | excluded_resolved_before_forecast.
    """
    if not outcome or not outcome.get("isResolved"):
        return {"status": "unresolved", "y": None}
    if outcome.get("resolution") not in ("YES", "NO"):
        return {"status": "excluded_resolution", "y": None, "resolution": outcome.get("resolution")}
    rt = outcome.get("resolutionTime")
    if not rt or ts(rt) <= ts(forecast_at):
        return {"status": "excluded_resolved_before_forecast", "y": None}
    return {"status": "scored", "y": 1 if outcome["resolution"] == "YES" else 0}


def summarize_outcomes(rows):
    """rows: iterable of (outcome, forecast_at). Counts every status; unresolved rows are reported, not imputed."""
    counts = {}
    for outcome, fa in rows:
        s = outcome_status(outcome, fa)["status"]
        counts[s] = counts.get(s, 0) + 1
    return counts


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv else "verify"
    if cmd == "build":
        s = write()
        print(json.dumps({"schedule_sha256": s["schedule_sha256"], "totals": s["totals"]}))
        return 0
    if cmd == "verify":
        v = verify()
        print(json.dumps(v))
        return 0 if v["ok"] else 1
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main())
