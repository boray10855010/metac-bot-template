"""Independent offline binary benchmark. No model calls, no submissions."""
import json
import math
import random
from datetime import datetime
from pathlib import Path
import argparse

MIN_TEST = 100
MIN_COVERAGE = 0.95
MIN_GAIN = 0.01
BOOTSTRAPS = 2000

def timestamp(value):
    t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise ValueError("Timestamp must contain timezone")
    return t

def probability(x):
    return type(x) in (int, float) and math.isfinite(x) and 0 <= x <= 1

def brier(p, y):
    return (p-y)**2

def log_loss(p, y):
    p = min(1-1e-6, max(1e-6, p))
    return -y*math.log(p)-(1-y)*math.log(1-p)

def evaluate(rows):
    ids, groups, paired = set(), {}, []
    eligible = 0
    for r in rows:
        if r.get("split") != "holdout":
            continue
        key = r["id"]
        if key in ids:
            raise ValueError("Duplicate holdout question")
        ids.add(key)
        if type(r["outcome"]) is not int or r["outcome"] not in (0, 1):
            raise ValueError("Nonbinary or unresolved outcome")
        if not timestamp(r["evidence_max_at"]) <= timestamp(r["forecast_at"]) < timestamp(r["resolved_at"]):
            raise ValueError("Temporal leakage or invalid chronology")
        if not r.get("source") or not r.get("event_group"):
            raise ValueError("Missing provenance or event group")
        eligible += 1
        if not all(probability(r.get(k)) for k in ("baseline","candidate","reference")):
            continue
        paired.append(r)
        groups.setdefault(r["event_group"], []).append(r)
    n = len(paired)
    coverage = n / eligible if eligible else 0
    if not n:
        return {"eligible":eligible,"paired":0,"coverage":coverage,"historical_gate":False,"live_authorized":False}
    metrics = {k: {"brier":sum(brier(r[k],r["outcome"]) for r in paired)/n,
                   "log_loss":sum(log_loss(r[k],r["outcome"]) for r in paired)/n}
               for k in ("baseline","candidate","reference")}
    def gains(rs, comparator):
        return sum(brier(r[comparator],r["outcome"])-brier(r["candidate"],r["outcome"]) for r in rs)/len(rs)
    rng = random.Random(20261211)
    clusters = list(groups.values())
    lower = {}
    for comparator in ("baseline","reference"):
        draws = []
        for _ in range(BOOTSTRAPS):
            sample = [r for cluster in rng.choices(clusters,k=len(clusters)) for r in cluster]
            draws.append(gains(sample,comparator))
        lower[comparator] = sorted(draws)[int(0.025*BOOTSTRAPS)]
    gate = n >= MIN_TEST and coverage >= MIN_COVERAGE and len(groups)>=30 and all(gains(paired,k)>=MIN_GAIN and lower[k]>0 for k in lower)
    return {"eligible":eligible,"paired":n,"coverage":coverage,"event_groups":len(groups),
            "metrics":metrics,"gain_lower_95_cluster_bootstrap":lower,
            "historical_gate":gate,"live_authorized":False,
            "warning":"Historical data can be memorized by models; require prospective evaluation and verified competition rules. This gate is not a live authorization."}

def main():
    p=argparse.ArgumentParser()
    p.add_argument("dataset",type=Path)
    args=p.parse_args()
    rows=[json.loads(line) for line in args.dataset.read_text().splitlines() if line.strip()]
    print(json.dumps(evaluate(rows),indent=2))

if __name__=="__main__":
    main()
