"""Retrospective resolved-binary benchmark: fetch real public data, fit on train, score holdout.

Two subcommands:
  fetch  -- network. Pulls real resolved binary markets from the public Manifold
            Markets API (no key) and writes praxis/data/resolved_binary_raw.jsonl.
  score  -- offline, deterministic. Splits chronologically, fits baseline and
            candidate on train only, writes praxis/data/resolved_binary_benchmark.jsonl
            and praxis/reports/first_scored_run.json by calling praxis.benchmark.evaluate.

No model calls, no API keys, no submissions. This is a RETROSPECTIVE historical
dataset, not prospective performance.

Why Manifold rather than Metaculus: on 2026-12-13 the anonymous Metaculus API
(/api/posts/ and /api/posts/<id>/) returned resolution=None and empty
community-prediction history for resolved binary questions, so no pre-resolution
probability could be recovered without credentials.
"""
import argparse
import json
import math
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from praxis import benchmark

ROOT = Path(__file__).resolve().parent
RAW = ROOT / "data" / "resolved_binary_raw.jsonl"
SCORED = ROOT / "data" / "resolved_binary_benchmark.jsonl"
REPORT = ROOT / "reports" / "first_scored_run.json"

API = "https://api.manifold.markets/v0"
HORIZON_DAYS = 7          # forecast_at = min(close, resolution) - 7 days
MIN_AGE_DAYS = 1          # market must have existed >= 1 day before forecast_at
MAX_PER_CREATOR = 10      # diversity cap; creator is the event_group cluster
HOLDOUT_FRACTION = 0.35   # latest 35% by forecast_at
CLIP = 0.01
DAY_MS = 86400000


def iso(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def get(path, **params):
    url = API + path + "?" + urlencode(params)
    for attempt in range(5):
        try:
            with urlopen(Request(url, headers={"User-Agent": "praxis-retrospective-benchmark"}), timeout=60) as r:
                return json.load(r)
        except Exception:
            if attempt == 4:
                raise
            time.sleep(2 * (attempt + 1))


def fetch(args):
    markets = {}
    for offset in (0, 1000):
        for m in get("/search-markets", term="", filter="resolved", contractType="BINARY",
                     sort="most-popular", limit=1000, offset=offset):
            markets[m["id"]] = m
    pool = []
    for m in markets.values():
        if m.get("resolution") not in ("YES", "NO") or m.get("mechanism") != "cpmm-1":
            continue
        if m.get("token", "MANA") != "MANA" or not m.get("resolutionTime") or not m.get("closeTime"):
            continue
        forecast_ms = min(m["closeTime"], m["resolutionTime"]) - HORIZON_DAYS * DAY_MS
        if forecast_ms < m["createdTime"] + MIN_AGE_DAYS * DAY_MS:
            continue
        pool.append((m, forecast_ms))
    pool.sort(key=lambda x: x[0]["id"])
    per, chosen = {}, []
    for m, f in pool:
        c = m["creatorUsername"]
        if per.get(c, 0) < MAX_PER_CREATOR:
            per[c] = per.get(c, 0) + 1
            chosen.append((m, f))

    def last_bet(item):
        m, f = item
        bets = get("/bets", contractId=m["id"], beforeTime=f, limit=1, order="desc")
        time.sleep(0.15)
        return item, (bets[0] if bets else None)

    rows = []
    with ThreadPoolExecutor(4) as ex:
        for (m, f), bet in ex.map(last_bet, chosen):
            if not bet or bet["createdTime"] >= f or not benchmark.probability(bet.get("probAfter")):
                continue
            rows.append({
                "id": "manifold:" + m["id"],
                "question": m["question"],
                "source": m["url"],
                "data_source": "manifold_markets_public_api",
                "event_group": "manifold-creator:" + m["creatorUsername"],
                "created_at": iso(m["createdTime"]),
                "close_at": iso(m["closeTime"]),
                "evidence_max_at": iso(bet["createdTime"]),
                "forecast_at": iso(f),
                "resolved_at": iso(m["resolutionTime"]),
                "outcome": 1 if m["resolution"] == "YES" else 0,
                "reference": round(bet["probAfter"], 6),
                "reference_bet_id": bet["id"],
                "unique_bettors": m.get("uniqueBettorCount"),
                "retrospective": True,
            })
    rows.sort(key=lambda r: (r["forecast_at"], r["id"]))
    RAW.parent.mkdir(parents=True, exist_ok=True)
    RAW.write_text("".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in rows), encoding="utf-8")
    print(json.dumps({"fetched_markets": len(markets), "eligible": len(pool), "after_creator_cap": len(chosen),
                      "rows_written": len(rows), "fetched_at": iso(time.time() * 1000)}, indent=2))


def logit(p):
    p = min(1 - CLIP, max(CLIP, p))
    return math.log(p / (1 - p))


def sigmoid(z):
    return 1 / (1 + math.exp(-z)) if z >= 0 else math.exp(z) / (1 + math.exp(z))


def fit_recalibration(rows, l2=1e-3, iters=50):
    """Platt/logistic recalibration p' = sigmoid(a + b*logit(reference)), Newton steps, train only."""
    a, b = 0.0, 1.0
    for _ in range(iters):
        ga = gb = haa = hab = hbb = 0.0
        for r in rows:
            x = logit(r["reference"])
            p = sigmoid(a + b * x)
            e, w = p - r["outcome"], p * (1 - p)
            ga += e; gb += e * x
            haa += w; hab += w * x; hbb += w * x * x
        gb += l2 * (b - 1); hbb += l2; haa += l2; ga += l2 * a
        det = haa * hbb - hab * hab
        da, db = (hbb * ga - hab * gb) / det, (haa * gb - hab * ga) / det
        a, b = a - da, b - db
        if abs(da) + abs(db) < 1e-12:
            break
    return a, b


def split(rows):
    rows = sorted(rows, key=lambda r: (r["forecast_at"], r["id"]))
    cut_index = int(len(rows) * (1 - HOLDOUT_FRACTION))
    cutoff = benchmark.timestamp(rows[cut_index]["forecast_at"])
    train, holdout = [], []
    for r in rows:
        if benchmark.timestamp(r["forecast_at"]) >= cutoff:
            holdout.append(dict(r, split="holdout"))
        elif benchmark.timestamp(r["resolved_at"]) < cutoff:
            train.append(dict(r, split="train"))
    return train, holdout, cutoff


def build(raw_rows):
    train, holdout, cutoff = split(raw_rows)
    base_rate = sum(r["outcome"] for r in train) / len(train)
    a, b = fit_recalibration(train)
    for r in train + holdout:
        r["baseline"] = round(base_rate, 6)
        r["candidate"] = round(sigmoid(a + b * logit(r["reference"])), 6)
    model = {"baseline": "train base rate (constant)", "reference": "Manifold market probability after the last bet before forecast_at",
             "candidate": "logistic recalibration of reference fitted on train only: sigmoid(a + b*logit(clip(reference,0.01,0.99)))",
             "base_rate": base_rate, "a": a, "b": b, "split_cutoff": cutoff.isoformat().replace("+00:00", "Z")}
    return train, holdout, model


def close(x, y, tol=1e-9):
    """Structural equality with float tolerance (libm may differ across runners)."""
    if isinstance(x, dict) and isinstance(y, dict):
        return x.keys() == y.keys() and all(close(x[k], y[k], tol) for k in x)
    if isinstance(x, list) and isinstance(y, list):
        return len(x) == len(y) and all(close(a, b, tol) for a, b in zip(x, y))
    if isinstance(x, float) or isinstance(y, float):
        return isinstance(x, (int, float)) and isinstance(y, (int, float)) and abs(x - y) <= tol * max(1.0, abs(x), abs(y))
    return x == y


def gain_interval(rows, comparator):
    """Supplementary two-sided 95% event-group bootstrap CI of Brier gain, same seed/draws as benchmark.py."""
    paired = [r for r in rows if r.get("split") == "holdout"]
    groups = {}
    for r in paired:
        groups.setdefault(r["event_group"], []).append(r)
    clusters = list(groups.values())
    rng = benchmark.random.Random(20261211)
    def gain(rs):
        return sum(benchmark.brier(r[comparator], r["outcome"]) - benchmark.brier(r["candidate"], r["outcome"]) for r in rs) / len(rs)
    draws = sorted(gain([r for c in rng.choices(clusters, k=len(clusters)) for r in c]) for _ in range(benchmark.BOOTSTRAPS))
    return {"point": gain(paired), "lower_95": draws[int(0.025 * benchmark.BOOTSTRAPS)], "upper_95": draws[int(0.975 * benchmark.BOOTSTRAPS) - 1]}


def score(args):
    raw = [json.loads(l) for l in RAW.read_text(encoding="utf-8").splitlines() if l.strip()]
    train, holdout, model = build(raw)
    rows = train + holdout
    scored_text = "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in rows)
    result = benchmark.evaluate(rows)
    report = {
        "kind": "retrospective_historical_benchmark",
        "retrospective": True,
        "prospective_claim": False,
        "data_source": "Manifold Markets public API (api.manifold.markets/v0), resolved BINARY cpmm-1 MANA markets",
        "model_requests": 0,
        "cost_usd": 0,
        "raw_rows": len(raw),
        "train_rows": len(train),
        "holdout_rows": len(holdout),
        "dropped_overlap_rows": len(raw) - len(rows),
        "train_event_groups": len({r["event_group"] for r in train}),
        "max_train_resolved_at": max(r["resolved_at"] for r in train),
        "min_holdout_forecast_at": min(r["forecast_at"] for r in holdout),
        "model": model,
        "benchmark": result,
        "supplementary_brier_gain_ci": {k: gain_interval(rows, k) for k in ("baseline", "reference")},
    }
    report_text = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    print(report_text, end="")
    if args.check:
        committed_rows = [json.loads(l) for l in SCORED.read_text(encoding="utf-8").splitlines() if l.strip()]
        if not close(committed_rows, rows) or not close(json.loads(REPORT.read_text(encoding="utf-8")), json.loads(report_text)):
            raise SystemExit("Committed scored dataset/report are not reproducible from the raw dataset")
        print("CHECK OK: committed scored dataset and report reproduced from raw data (float tol 1e-9)")
        return
    SCORED.write_text(scored_text, encoding="utf-8")
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(report_text, encoding="utf-8")


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("fetch")
    s = sub.add_parser("score")
    s.add_argument("--check", action="store_true")
    args = p.parse_args()
    (fetch if args.cmd == "fetch" else score)(args)


if __name__ == "__main__":
    main()
