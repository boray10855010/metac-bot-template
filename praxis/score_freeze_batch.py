"""Score freeze batch 001 after resolution (offline scoring; outcome fetch uses the public Manifold API, no key, $0).

  python -m praxis.score_freeze_batch fetch-outcomes DIR OUT.json         # network: GET /v0/market/{id} per record
  python -m praxis.score_freeze_batch score DIR OUT.json --freeze-time ISO [--min-resolved-frac 0.9] [--report R.json]
  python -m praxis.score_freeze_batch selftest                             # synthetic data only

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


def main(argv=None):
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd", required=True)
    f = sp.add_parser("fetch-outcomes"); f.add_argument("dir"); f.add_argument("out")
    s = sp.add_parser("score"); s.add_argument("dir"); s.add_argument("outcomes"); s.add_argument("--freeze-time", required=True)
    s.add_argument("--min-resolved-frac", type=float, default=0.9); s.add_argument("--report")
    sp.add_parser("selftest")
    a = ap.parse_args(argv)
    if a.cmd == "selftest":
        return selftest()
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
