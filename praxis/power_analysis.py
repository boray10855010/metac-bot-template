"""Offline power analysis for paired Brier differences (no model calls).

Input: any benchmark JSONL with fields outcome, event_group and probability columns, e.g.
PR #1 praxis/data/resolved_binary_benchmark.jsonl (holdout rows) or the output of
"python -m praxis.prospective_freeze benchmark-rows".
d_i = Brier(comparator_i) - Brier(candidate_i)  (positive = candidate better).

Reports: mean, SD, iid SE, cluster-robust SE, design effect (DEFF), required N for a
target effect, and a power curve under two pass rules:
  rule "lower_gt_0":            one-sided cluster lower bound > 0
  rule "lower_gt_0_and_point":  additionally point estimate >= MDE
The second rule caps power near 0.5 when the true effect equals the MDE (GROK-004).

CLI:
  python -m praxis.power_analysis DATA.jsonl [--comparator reference --candidate candidate]
      [--deltas 0.005,0.01,0.02] [--ns 100,155,300,619,1000] [--sims 500] [--seed 20261213]
"""
import argparse
import json
import math
import random
from pathlib import Path
from statistics import NormalDist

Z = NormalDist().inv_cdf


def brier(p, y):
    return (p - y) ** 2


def _prob(x):
    return type(x) in (int, float) and math.isfinite(x) and 0 <= x <= 1


def paired_differences(rows, comparator="reference", candidate="candidate", split="holdout"):
    out = []
    for r in rows:
        if split and "split" in r and r["split"] != split:
            continue
        if r.get("outcome") not in (0, 1) or not _prob(r.get(comparator)) or not _prob(r.get(candidate)):
            continue
        out.append((r.get("event_group") or r.get("id"), brier(r[comparator], r["outcome"]) - brier(r[candidate], r["outcome"])))
    return out


def cluster_stats(diffs):
    n = len(diffs)
    if n < 2:
        raise ValueError("need at least two paired rows")
    mean = sum(d for _, d in diffs) / n
    sd = math.sqrt(sum((d - mean) ** 2 for _, d in diffs) / (n - 1))
    groups = {}
    for g, d in diffs:
        groups.setdefault(g, []).append(d)
    G = len(groups)
    iid_se = sd / math.sqrt(n)
    if G > 1:
        cl_var = sum(sum(d - mean for d in ds) ** 2 for ds in groups.values()) / n ** 2 * G / (G - 1)
        cluster_se = math.sqrt(cl_var)
    else:
        cluster_se = float("inf")
    deff = (cluster_se / iid_se) ** 2 if iid_se > 0 else float("nan")
    return {"n": n, "mean": mean, "sd": sd, "iid_se": iid_se, "cluster_se": cluster_se, "deff": deff,
            "event_groups": G, "max_group_size": max(len(v) for v in groups.values())}


def required_n(sd, delta, alpha=0.05, power=0.8, deff=1.0):
    """Independent-pair normal approximation, one-sided: ((z_a + z_b) * sd / delta)^2 * DEFF."""
    return math.ceil(((Z(1 - alpha) + Z(power)) * sd / delta) ** 2 * max(deff, 1.0))


def analytic_power(sd, delta, n, alpha=0.05, deff=1.0, mde=None):
    se = sd * math.sqrt(max(deff, 1.0) / n)
    threshold = Z(1 - alpha) * se
    if mde is not None:
        threshold = max(threshold, mde)
    return 1 - NormalDist(delta, se).cdf(threshold)


def simulate_power(diffs, deltas, ns, sims=500, seed=20261213, alpha=0.05, mde=0.01):
    """Cluster bootstrap: resample whole event groups to N rows, shift mean to delta, test."""
    rng = random.Random(seed)
    base = cluster_stats(diffs)["mean"]
    groups = {}
    for g, d in diffs:
        groups.setdefault(g, []).append(d - base)
    clusters = list(groups.values())
    z = Z(1 - alpha)
    curve = []
    for delta in deltas:
        for n in ns:
            hits_lower = hits_both = 0
            for _ in range(sims):
                rows, picked = [], []
                while len(rows) < n:
                    c = rng.choice(clusters)
                    take = c[: n - len(rows)]
                    rows.extend(take)
                    picked.append(take)
                m = sum(rows) / n + delta
                G = len(picked)
                var = sum(sum(x + delta - m for x in c) ** 2 for c in picked) / n ** 2 * (G / (G - 1) if G > 1 else float("inf"))
                lower_ok = m - z * math.sqrt(var) > 0
                hits_lower += lower_ok
                hits_both += lower_ok and m >= mde
            curve.append({"delta": delta, "n": n, "power_lower_gt_0": hits_lower / sims,
                          "power_lower_gt_0_and_point": hits_both / sims})
    return curve


def analyse(rows, comparator="reference", candidate="candidate", deltas=(0.005, 0.01, 0.02),
            ns=(100, 155, 300, 619, 1000), sims=500, seed=20261213, mde=0.01):
    diffs = paired_differences(rows, comparator, candidate)
    st = cluster_stats(diffs)
    return {"comparator": comparator, "candidate": candidate, "stats": st, "mde": mde,
            "required_n_at_mde": {"iid": required_n(st["sd"], mde), "with_deff": required_n(st["sd"], mde, deff=st["deff"])},
            "analytic": [{"delta": d, "n": n,
                          "power_lower_gt_0": analytic_power(st["sd"], d, n, deff=st["deff"]),
                          "power_lower_gt_0_and_point": analytic_power(st["sd"], d, n, deff=st["deff"], mde=mde)}
                         for d in deltas for n in ns],
            "simulated": simulate_power(diffs, deltas, ns, sims, seed, mde=mde) if sims else [],
            "caveat": "SD/DEFF come from the given comparator pair; do not transfer calibrator-vs-market variance to LLM-vs-market."}


def main(argv=None):
    p = argparse.ArgumentParser(description="Praxis paired-Brier power analysis (offline)")
    p.add_argument("data", type=Path)
    p.add_argument("--comparator", default="reference")
    p.add_argument("--candidate", default="candidate")
    p.add_argument("--deltas", default="0.005,0.01,0.02")
    p.add_argument("--ns", default="100,155,300,619,1000")
    p.add_argument("--sims", type=int, default=500)
    p.add_argument("--seed", type=int, default=20261213)
    p.add_argument("--mde", type=float, default=0.01)
    a = p.parse_args(argv)
    rows = [json.loads(x) for x in a.data.read_text(encoding="utf-8").splitlines() if x.strip()]
    out = analyse(rows, a.comparator, a.candidate, [float(x) for x in a.deltas.split(",")],
                  [int(x) for x in a.ns.split(",")], a.sims, a.seed, a.mde)
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
