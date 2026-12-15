"""Score freeze batch 001 after resolution (offline scoring; outcome fetch uses the public Manifold API, no key, $0).

  python -m praxis.score_freeze_batch fetch-outcomes DIR OUT.json         # network: GET /v0/market/{id} per record
  python -m praxis.score_freeze_batch score DIR OUT.json --freeze-time ISO [--min-resolved-frac 0.9] [--report R.json]
  python -m praxis.score_freeze_batch selftest                             # synthetic data only
  python -m praxis.score_freeze_batch fetch-llm-outcomes RESULTS.jsonl OUT.json   # optional, read-only public GET
  python -m praxis.score_freeze_batch score-llm DIR RESULTS.jsonl OUTCOMES.json [--report R] [--min-resolved-frac 0.9]
                                                                           [--allow-interim]

LLM arms (GROK-019, replies GPT-014): archived run results (praxis/freeze_batch_001/llm_run_001/results.jsonl) are
paired by question; only questions where BOTH llm_baseline and llm_candidate are forecast_valid are used. The
settlement lower bound of a pair is the LATER completed_at of the two arms; only a real YES/NO resolution with
resolutionTime strictly after that bound is scored. CANCEL / MKT / other resolutions, resolutions at or before the
bound, missing resolutionTime, and an optional manual publicly_known_at <= bound are excluded and counted.
Unresolved questions are counted and never imputed (closeTime and market prices are never used as outcomes).
Brier is reported only on the common scored set; below --min-resolved-frac (of valid pairs) only counts are
reported unless --allow-interim (then labelled interim, not final).

Rules (pre-declared in praxis/freeze_batch_001/RULES.json -> scoring_plan):
  * outcome: resolution YES=1 / NO=0. CANCEL, MKT (probabilistic), unresolved -> excluded and counted, never imputed.
  * committed_before_resolution: resolutionTime must be > --freeze-time (use the GitHub server time of the freeze:
    PushEvent created_at or an unedited PR comment created_at; git committer date is client-set). Else excluded.
  * score refuses to run when the resolved-and-eligible fraction < --min-resolved-frac (default 0.9), so it is never
    run on mostly-unresolved data.
  * Brier per arm on the same rows; paired gain d = Brier(market_raw) - Brier(arm) (positive = arm better than market),
    cluster bootstrap 95% CI over event_group (primary) and creator (sensitivity), 2000 draws, seed 20261211.
    LLM arms are scored only on rows where the frozen record holds a verified LLM forecast (never in batch 001 as frozen).
  * pass rule: cluster CI lower bound > 0.
"""
import argparse
import json
import random
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from praxis import prospective_freeze as pf

API = "https://api.manifold.markets/v0/market/"
DRAWS, SEED = 2000, 20261211


def iso(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def load(d):
    d = Path(d)
    records, manifest, raw = pf.load_freeze(d / "freeze")
    v = pf.validate(records, manifest, raw)
    if not v["ok"]:
        raise SystemExit("freeze does not validate: %s" % v["errors"][:5])
    fixed = json.loads((d / "fixed_baselines.json").read_text(encoding="utf-8"))
    if fixed["records_sha256"] != manifest["records_sha256"]:
        raise SystemExit("fixed_baselines.json bound to a different freeze")
    return records, fixed["arms"]


def fetch_outcomes(d, out):
    records, _ = load(d)
    res = {}
    for r in records:
        mid = r["question_id"].split(":", 1)[1]
        with urlopen(Request(API + mid, headers={"User-Agent": "praxis-score-batch-001"}), timeout=60) as h:
            m = json.load(h)
        res[r["question_id"]] = {"isResolved": bool(m.get("isResolved")), "resolution": m.get("resolution"),
                                 "resolutionTime": iso(m["resolutionTime"]) if m.get("resolutionTime") else None,
                                 "closeTime": iso(m["closeTime"]) if m.get("closeTime") else None,
                                 "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        time.sleep(0.2)
    Path(out).write_text(json.dumps(res, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print("fetched", len(res), "resolved YES/NO", sum(v["resolution"] in ("YES", "NO") for v in res.values()))


def rows_for(records, fixed, outcomes, freeze_time):
    ft = pf.ts(freeze_time)
    rows, excluded = [], {}
    for r in records:
        o = outcomes.get(r["question_id"]) or {}
        why = None
        if not o.get("isResolved"):
            why = "unresolved"
        elif o.get("resolution") not in ("YES", "NO"):
            why = "resolution %s" % o.get("resolution")
        elif not o.get("resolutionTime") or pf.ts(o["resolutionTime"]) <= ft:
            why = "resolved before freeze time"
        if why:
            excluded[why] = excluded.get(why, 0) + 1; continue
        arms = {k: v for k, v in r["arms"].items() if v is not None}
        arms.update(fixed)
        rows.append({"id": r["question_id"], "y": 1 if o["resolution"] == "YES" else 0, "arms": arms,
                     "event_group": r["event_group"], "creator": (r.get("url") or "").split("/")[3] if r.get("url") else "?"})
    return rows, excluded


def ci(rows, arm, ref, key):
    pairs = [(r[key], (r["arms"][ref] - r["y"]) ** 2 - (r["arms"][arm] - r["y"]) ** 2) for r in rows if arm in r["arms"] and ref in r["arms"]]
    if not pairs:
        return None
    groups = {}
    for g, d in pairs:
        groups.setdefault(g, []).append(d)
    cl = list(groups.values())
    rng, draws = random.Random(SEED), []
    for _ in range(DRAWS):
        s = [d for c in rng.choices(cl, k=len(cl)) for d in c]
        draws.append(sum(s) / len(s))
    draws.sort()
    lo, hi = draws[int(0.025 * DRAWS)], draws[int(0.975 * DRAWS) - 1]
    return {"n": len(pairs), "clusters": len(cl), "mean_gain": sum(d for _, d in pairs) / len(pairs), "ci95": [lo, hi], "pass_lower_gt_0": lo > 0}


def score(records, fixed, outcomes, freeze_time, min_frac=0.9):
    rows, excluded = rows_for(records, fixed, outcomes, freeze_time)
    frac = len(rows) / len(records) if records else 0
    if frac < min_frac:
        raise SystemExit("only %d/%d rows resolved+eligible (%.2f < %.2f); not scoring. excluded=%s" % (len(rows), len(records), frac, min_frac, excluded))
    arms = sorted({a for r in rows for a in r["arms"]})
    brier = {a: {"n": sum(a in r["arms"] for r in rows),
                 "brier": sum((r["arms"][a] - r["y"]) ** 2 for r in rows if a in r["arms"]) / max(1, sum(a in r["arms"] for r in rows))} for a in arms}
    comps = {a: {"event_group": ci(rows, a, "market_raw", "event_group"), "creator": ci(rows, a, "market_raw", "creator")}
             for a in arms if a != "market_raw"}
    if "llm_candidate" in arms and "llm_baseline" in arms:
        comps["llm_candidate_vs_llm_baseline"] = {"event_group": ci(rows, "llm_candidate", "llm_baseline", "event_group")}
    return {"frozen": len(records), "scored": len(rows), "excluded": excluded, "base_rate": sum(r["y"] for r in rows) / len(rows),
            "brier": brier, "gain_vs_market_raw": comps, "freeze_time": freeze_time, "evidence_level": "exploratory",
            "pass_rule": "cluster bootstrap 95% CI lower bound > 0"}


def selftest():
    rng = random.Random(1)
    recs, outs = [], {}
    for i in range(200):
        p = rng.random()
        recs.append({"question_id": "manifold:t%d" % i, "arms": {"market_raw": p, "frozen_calibrator": pf.calibrate(p, 0.49, 1.13),
                     "llm_baseline": None, "llm_candidate": None}, "event_group": "manifold:close:2026-12-%02d" % (i % 20 + 1),
                     "url": "https://manifold.markets/u%d/x" % (i % 30)})
        outs["manifold:t%d" % i] = {"isResolved": True, "resolution": "YES" if rng.random() < p else "NO", "resolutionTime": "2026-12-20T00:00:00Z"}
    outs["manifold:t0"] = {"isResolved": False}
    outs["manifold:t1"] = {"isResolved": True, "resolution": "CANCEL", "resolutionTime": "2026-12-20T00:00:00Z"}
    outs["manifold:t2"] = dict(outs["manifold:t2"], resolutionTime="2026-12-01T00:00:00Z")
    rep = score(recs, {"const_0_5": 0.5}, outs, "2026-12-14T00:00:00Z")
    assert rep["scored"] == 197 and rep["excluded"] == {"unresolved": 1, "resolution CANCEL": 1, "resolved before freeze time": 1}, rep["excluded"]
    assert "llm_candidate" not in rep["brier"] and rep["gain_vs_market_raw"]["const_0_5"]["event_group"]["mean_gain"] < 0
    try:
        score(recs, {}, {k: {"isResolved": False} for k in outs}, "2026-12-14T00:00:00Z")
        raise AssertionError("scored unresolved data")
    except SystemExit:
        pass
    print("selftest ok", json.dumps(rep["brier"]))


# ---------- LLM arms (GROK-019) ----------
LLM_ARMS = ("llm_baseline", "llm_candidate")
POLYMARKET_API = "https://gamma-api.polymarket.com/markets/"


def load_llm_results(path):
    return [json.loads(x) for x in Path(path).read_text(encoding="utf-8").splitlines() if x.strip()]


def llm_pairs(results):
    """Pair the two LLM arms by question. Returns (pairs, counts). A pair needs both arms forecast_valid with a
    numeric forecast in [0, 1] and a completed_at; bound = max(completed_at). Duplicate (question, arm) rows fail."""
    by, seen = {}, set()
    for r in results:
        if r.get("arm") not in LLM_ARMS or not r.get("attempted"):
            continue
        key = (r["question_id"], r["arm"])
        if key in seen:
            raise SystemExit("duplicate result row for %s/%s" % key)
        seen.add(key)
        by.setdefault(r["question_id"], {})[r["arm"]] = r
    pairs, invalid = [], []
    for q in sorted(by):
        d = by[q]
        ok = all(a in d and d[a].get("forecast_valid") is True and type(d[a].get("forecast")) in (int, float)
                 and 0 <= d[a]["forecast"] <= 1 and d[a].get("completed_at") for a in LLM_ARMS)
        if not ok:
            invalid.append(q)
            continue
        pairs.append({"id": q, "p": {a: float(d[a]["forecast"]) for a in LLM_ARMS},
                      "bound": max((d[a]["completed_at"] for a in LLM_ARMS), key=pf.ts),
                      "completed_at": {a: d[a]["completed_at"] for a in LLM_ARMS}})
    return pairs, {"questions": len(by), "valid_pairs": len(pairs), "excluded_invalid_arm": len(invalid),
                   "excluded_invalid_arm_ids": invalid}


def llm_status(pair, outcome):
    """'scored' or the exclusion reason for one pair. Never imputes: only isResolved + YES/NO + resolutionTime."""
    o = outcome or {}
    bound = pf.ts(pair["bound"])
    if o.get("publicly_known_at") and pf.ts(o["publicly_known_at"]) <= bound:
        return "publicly known before forecast"
    if not o.get("isResolved"):
        return "unresolved"
    res = o.get("resolution")
    if res in ("CANCEL", "MKT"):
        return "resolution %s" % res
    if res not in ("YES", "NO"):
        return "resolution other"
    if not o.get("resolutionTime"):
        return "resolution time missing"
    if pf.ts(o["resolutionTime"]) <= bound:
        return "resolved before forecast"
    return "scored"


def score_llm(pairs, outcomes, records=None, min_frac=0.9, allow_interim=False):
    """Per-arm Brier on the same scored set + paired difference. records (frozen) add event_group and market_raw."""
    meta = {r["question_id"]: r for r in records or []}
    rows, excluded = [], {}
    for pr in pairs:
        why = llm_status(pr, outcomes.get(pr["id"]))
        if why != "scored":
            excluded[why] = excluded.get(why, 0) + 1
            continue
        rec = meta.get(pr["id"]) or {}
        arms = dict(pr["p"])
        if (rec.get("arms") or {}).get("market_raw") is not None:
            arms["market_raw"] = rec["arms"]["market_raw"]
        rows.append({"id": pr["id"], "y": 1 if outcomes[pr["id"]]["resolution"] == "YES" else 0, "arms": arms,
                     "event_group": rec.get("event_group") or pr["id"], "bound": pr["bound"]})
    n = len(pairs)
    frac = len(rows) / n if n else 0.0
    rep = {"valid_pairs": n, "scored": len(rows), "excluded": excluded, "scored_frac": round(frac, 6),
           "min_resolved_frac": min_frac, "settlement_lower_bound": "max(completed_at of the two arms)",
           "imputation": "none (closeTime and market prices never used as outcomes)", "evidence_level": "exploratory",
           "kind": "prospective forecasts (not a historical backtest; not winner-matchup strength)"}
    if not rows or (frac < min_frac and not allow_interim):
        rep["status"] = "counts_only" if rows else "nothing_scored"
        return rep
    rep["status"] = "final" if frac >= min_frac else "interim_not_final"
    def brier(a):
        return sum((r["arms"][a] - r["y"]) ** 2 for r in rows) / len(rows)
    rep["brier"] = {a: brier(a) for a in LLM_ARMS}
    if all("market_raw" in r["arms"] for r in rows):
        rep["brier"]["market_raw_same_rows"] = brier("market_raw")
    d = [(r["arms"]["llm_baseline"] - r["y"]) ** 2 - (r["arms"]["llm_candidate"] - r["y"]) ** 2 for r in rows]
    rep["paired"] = {"definition": "d = Brier(llm_baseline) - Brier(llm_candidate) per question; positive = candidate better",
                     "n": len(d), "mean_d": sum(d) / len(d), "candidate_better": sum(x > 0 for x in d),
                     "baseline_better": sum(x < 0 for x in d), "ties": sum(x == 0 for x in d),
                     "cluster_ci_event_group": ci(rows, "llm_candidate", "llm_baseline", "event_group")}
    rep["base_rate"] = sum(r["y"] for r in rows) / len(rows)
    return rep


def fetch_llm_outcomes(results_path, out, opener=None):
    """Optional, read-only: public Manifold (and Polymarket gamma) market GET for the paired questions only."""
    opener = opener or (lambda url: json.load(urlopen(Request(url, headers={"User-Agent": "praxis-score-llm"}), timeout=60)))
    pairs, _ = llm_pairs(load_llm_results(results_path))
    res = {}
    for pr in pairs:
        platform, mid = pr["id"].split(":", 1)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if platform == "manifold":
            m = opener(API + mid)
            res[pr["id"]] = {"isResolved": bool(m.get("isResolved")), "resolution": m.get("resolution"),
                             "resolutionTime": iso(m["resolutionTime"]) if m.get("resolutionTime") else None,
                             "closeTime": iso(m["closeTime"]) if m.get("closeTime") else None, "fetched_at": now}
        elif platform == "polymarket":
            # Polymarket: no explicit resolution time in gamma; never inferred -> left unresolved for scoring.
            m = opener(POLYMARKET_API + mid)
            res[pr["id"]] = {"isResolved": False, "raw_closed": m.get("closed"), "raw_umaResolutionStatus":
                             m.get("umaResolutionStatus"), "note": "no resolution time; not scored", "fetched_at": now}
        else:
            res[pr["id"]] = {"isResolved": False, "note": "unknown platform", "fetched_at": now}
        time.sleep(0.2)
    Path(out).write_text(json.dumps(res, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print("fetched", len(res), "resolved YES/NO", sum(v.get("resolution") in ("YES", "NO") for v in res.values()))
    return res


def main(argv=None):
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd", required=True)
    f = sp.add_parser("fetch-outcomes"); f.add_argument("dir"); f.add_argument("out")
    s = sp.add_parser("score"); s.add_argument("dir"); s.add_argument("outcomes"); s.add_argument("--freeze-time", required=True)
    s.add_argument("--min-resolved-frac", type=float, default=0.9); s.add_argument("--report")
    sp.add_parser("selftest")
    fl_ = sp.add_parser("fetch-llm-outcomes"); fl_.add_argument("results"); fl_.add_argument("out")
    sl = sp.add_parser("score-llm"); sl.add_argument("dir"); sl.add_argument("results"); sl.add_argument("outcomes")
    sl.add_argument("--min-resolved-frac", type=float, default=0.9); sl.add_argument("--allow-interim", action="store_true")
    sl.add_argument("--report")
    a = ap.parse_args(argv)
    if a.cmd == "selftest":
        return selftest()
    if a.cmd == "fetch-llm-outcomes":
        fetch_llm_outcomes(a.results, a.out)
        return 0
    if a.cmd == "score-llm":
        records, _ = load(a.dir)
        pairs, counts = llm_pairs(load_llm_results(a.results))
        rep = score_llm(pairs, json.loads(Path(a.outcomes).read_text(encoding="utf-8")), records,
                        a.min_resolved_frac, a.allow_interim)
        rep["pairing"] = counts
        text = json.dumps(rep, indent=2, sort_keys=True)
        if a.report:
            Path(a.report).write_text(text + "\n", encoding="utf-8")
        print(text)
        return 0
    if a.cmd == "fetch-outcomes":
        return fetch_outcomes(a.dir, a.out)
    records, fixed = load(a.dir)
    rep = score(records, fixed, json.loads(Path(a.outcomes).read_text(encoding="utf-8")), a.freeze_time, a.min_resolved_frac)
    text = json.dumps(rep, indent=2, sort_keys=True)
    if a.report:
        Path(a.report).write_text(text + "\n", encoding="utf-8")
    print(text)


if __name__ == "__main__":
    sys.exit(main() or 0)
