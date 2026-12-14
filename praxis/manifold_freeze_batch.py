"""Freeze batch 001: Manifold short-horizon binary markets -> pre-registered selection -> prospective freeze.

Network only in "fetch" (public Manifold API, no key, no model calls, $0). "build" is offline and deterministic.
Rules live in praxis/freeze_batch_001/RULES.json and are committed+pushed BEFORE "fetch" runs.

  python -m praxis.manifold_freeze_batch fetch DIR --rules-pinned-at ISO
  python -m praxis.manifold_freeze_batch build DIR
  python -m praxis.manifold_freeze_batch verify DIR
"""
import argparse
import gzip
import hashlib
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.error import HTTPError
from urllib.request import Request, urlopen

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from praxis import prospective_freeze as pf
from praxis import short_horizon_selection as shs

MAX_PAGES = 20


def iso(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def load_rules(d):
    return json.loads((Path(d) / "RULES.json").read_text(encoding="utf-8"))


def fetch(d, rules_pinned_at):
    d = Path(d)
    rules = load_rules(d)
    q = rules["source_query"]
    started = now_iso()
    window_end = shs._ts(started) + timedelta(days=rules["selection_rules"]["max_days"])
    pages, stop, api_error = [], "page_cap", None
    for i in range(MAX_PAGES):
        params = dict(q["params"], offset=i * q["params"]["limit"])
        url = q["base"] + "?" + urlencode(params)
        req_at = now_iso()
        try:
            with urlopen(Request(url, headers={"User-Agent": "praxis-freeze-batch-001"}), timeout=60) as r:
                body = r.read()
        except HTTPError as e:  # amendment A1: API caps offset at 1000 (HTTP 400); stop and record
            if i == 0 or e.code != 400:
                raise
            api_error = {"url": url, "code": e.code, "body": e.read().decode("utf-8", "replace")[:500], "at": now_iso()}
            stop = "api_offset_cap_http_400"; break
        resp_at = now_iso()
        rows = json.loads(body)
        pages.append({"url": url, "requested_at": req_at, "fetched_at": resp_at, "count": len(rows),
                      "body_sha256": hashlib.sha256(body).hexdigest(), "body": body.decode("utf-8")})
        if len(rows) < q["params"]["limit"]:
            stop = "short_page"; break
        if rows and all(m.get("closeTime") and datetime.fromtimestamp(m["closeTime"] / 1000, tz=timezone.utc) > window_end for m in rows):
            stop = "all_beyond_window"; break
        time.sleep(0.5)
    raw = json.dumps(pages, ensure_ascii=False, sort_keys=True).encode("utf-8")
    (d / "snapshot_raw_pages.json.gz").write_bytes(gzip.compress(raw, mtime=0))
    meta = {"rules_pinned_at": rules_pinned_at, "fetch_started_at": started, "fetched_at": pages[-1]["fetched_at"],
            "pages": [{k: v for k, v in p.items() if k != "body"} for p in pages], "stop_reason": stop,
            "raw_pages_sha256": hashlib.sha256(raw).hexdigest(), "model_requests": 0, "cost_usd": 0,
            "api_error": api_error}
    (d / "fetch_meta.json").write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({k: meta[k] for k in ("fetch_started_at", "fetched_at", "stop_reason")}, indent=1),
          "pages", len(pages), "markets", sum(p["count"] for p in pages))


def adapt(pages, rules, truncated=False):
    kept, pre_excluded, raw_by_id, page_time = [], [], {}, {}
    min_b = 10
    # amendment A1: when paging stopped at the API offset cap, coverage of closeTime >= the last page's max closeTime
    # is incomplete (unknown tie order), so those markets are excluded mechanically.
    boundary = max((m.get("closeTime") or 0) for m in json.loads(pages[-1]["body"])) if truncated else None
    for p in pages:
        for m in json.loads(p["body"]):
            mid = "manifold:" + m["id"]
            if m.get("mechanism") != "cpmm-1":
                why = "mechanism != cpmm-1"
            elif m.get("token", "MANA") != "MANA":
                why = "token != MANA"
            elif boundary is not None and (m.get("closeTime") or 0) >= boundary:
                why = "closeTime >= API truncation boundary %s (A1)" % iso(boundary)
            elif (m.get("uniqueBettorCount") or 0) < min_b:
                why = "uniqueBettorCount < 10"
            else:
                why = None
            if why:
                pre_excluded.append({"id": mid, "reason": why}); continue
            closed = m.get("isResolved") or not m.get("closeTime") or m["closeTime"] <= int(shs._ts(p["fetched_at"]).timestamp() * 1000)
            ct = iso(m["closeTime"]) if m.get("closeTime") else None
            kept.append({"id": mid, "title": m.get("question"), "type": "binary" if m.get("outcomeType") == "BINARY" else m.get("outcomeType"),
                         "status": "closed" if closed else "open", "scheduled_close_time": ct, "scheduled_resolve_time": ct,
                         "cp": m.get("probability"), "creator": m.get("creatorUsername")})
            if mid not in raw_by_id:
                raw_by_id[mid], page_time[mid] = m, p["fetched_at"]
    return kept, pre_excluded, raw_by_id, page_time


def build(d):
    d = Path(d)
    rules = load_rules(d)
    meta = json.loads((d / "fetch_meta.json").read_text(encoding="utf-8"))
    raw = gzip.decompress((d / "snapshot_raw_pages.json.gz").read_bytes())
    assert hashlib.sha256(raw).hexdigest() == meta["raw_pages_sha256"], "raw pages digest mismatch"
    pages = json.loads(raw)
    snapshot, pre_excluded, raw_by_id, page_time = adapt(pages, rules, meta["stop_reason"] == "api_offset_cap_http_400")
    (d / "snapshot_normalized.json").write_text(json.dumps(snapshot, ensure_ascii=False, sort_keys=True, indent=0) + "\n", encoding="utf-8")
    sel = shs.select(snapshot, rules["selection_rules"], meta["fetched_at"], meta["rules_pinned_at"], meta["fetched_at"],
                     source="manifold api/v0/search-markets (saved, normalized by praxis.manifold_freeze_batch.adapt)")
    creator = {r["id"]: r["creator"] for r in snapshot}
    ps = rules["post_selection"]
    per, final, post_excluded = {}, [], []
    for s in sel["selected"]:
        c = creator[s["id"]]
        if len(final) >= ps["max_final"]:
            post_excluded.append({"id": s["id"], "reason": "beyond max_final"}); continue
        if per.get(c, 0) >= ps["max_per_creator"]:
            post_excluded.append({"id": s["id"], "reason": "creator cap"}); continue
        per[c] = per.get(c, 0) + 1
        final.append(s)
    selection = {"selection_freeze": sel, "pre_excluded": pre_excluded, "post_excluded": post_excluded,
                 "final_ids": [s["id"] for s in final],
                 "counts": {"raw_markets": sum(p["count"] for p in pages), "pre_excluded": len(pre_excluded),
                            "select_input": len(snapshot), "select_excluded": len(sel["excluded"]),
                            "eligible": sel["eligible_count"], "post_excluded": len(post_excluded), "final": len(final)}}
    selection["selection_sha256"] = shs.sha(selection)
    (d / "selection.json").write_text(json.dumps(selection, ensure_ascii=False, sort_keys=True, indent=1) + "\n", encoding="utf-8")
    cands = []
    for s in final:
        m = raw_by_id[s["id"]]
        t = page_time[s["id"]]
        cands.append({"question_id": s["id"], "question_type": "binary", "is_resolved": bool(m.get("isResolved")),
                      "market_prob": m["probability"], "evidence_max_at": t, "forecast_at": t,
                      "scheduled_close_at": iso(m["closeTime"]), "source": m["url"], "url": m["url"], "title": m["question"],
                      "created_at": iso(m["createdTime"]), "platform": "manifold", "group_id": None, "snapshot": m})
    (d / "candidates.jsonl").write_text("".join(pf.canonical(c) + "\n" for c in cands), encoding="utf-8")
    records, manifest = pf.build_freeze(cands, rules["freeze_config"])
    plan = pf.plan_commitment(cands, rules["freeze_config"])
    pf.write_freeze(d / "freeze", records, manifest)
    fb = rules["fixed_baselines"]
    extra = {"schema": "praxis-fixed-baselines/1", "freeze_id": manifest["freeze_id"], "records_sha256": manifest["records_sha256"],
             "arms": fb, "note": "constant forecasts, identical for every frozen record; pre-declared in RULES.json"}
    (d / "fixed_baselines.json").write_text(json.dumps(extra, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    llm_ids = plan["llm_selected_ids"]
    pending = {"status": "pending_user_approval", "plan_commitment_sha256": plan["plan_sha256"],
               "plan_comment_line": pf.plan_comment(manifest), "llm_k": len(llm_ids), "llm_selected_ids": llm_ids,
               "model": "nvidia/nemotron-3.5-lightning:free", "arms": ["llm_baseline", "llm_candidate"],
               "requests_needed_min": 2 * len(llm_ids), "current_runner_cap": {"max_requests": 4, "max_questions": 2},
               "must_finish_before": min(r["scheduled_close_at"] for r in records if r["llm_selected"]) if llm_ids else None,
               "requirements": ["user approval", "publish plan_comment_line as an unedited PR comment BEFORE any LLM call",
                                "runner/workflow change to read this freeze, raise caps to >= requests_needed_min, write raw artifact",
                                "each LLM forecast completed_at >= forecast_at and before the market's close time"]}
    (d / "llm_pending.json").write_text(json.dumps(pending, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(selection["counts"]), "records", manifest["record_count"], "rejected", len(manifest["rejected"]),
          "plan", plan["plan_sha256"][:12], "llm_k", len(llm_ids))


def verify(d):
    d = Path(d)
    rules = load_rules(d)
    meta = json.loads((d / "fetch_meta.json").read_text(encoding="utf-8"))
    snap = json.loads((d / "snapshot_normalized.json").read_text(encoding="utf-8"))
    selection = json.loads((d / "selection.json").read_text(encoding="utf-8"))
    v = shs.validate_freeze(selection["selection_freeze"], snap, shs.sha(rules["selection_rules"]))
    records, manifest, raw = pf.load_freeze(d / "freeze")
    fv = pf.validate(records, manifest, raw)
    print(json.dumps({"selection_valid": v["ok"], "selection_errors": v["errors"], "freeze_validate": fv}, default=str)[:3000])
    return 0 if v["ok"] else 1


def main(argv=None):
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest="cmd", required=True)
    f = sp.add_parser("fetch"); f.add_argument("dir"); f.add_argument("--rules-pinned-at", required=True)
    b = sp.add_parser("build"); b.add_argument("dir")
    v = sp.add_parser("verify"); v.add_argument("dir")
    a = ap.parse_args(argv)
    if a.cmd == "fetch":
        shs._ts(a.rules_pinned_at)
        return fetch(a.dir, a.rules_pinned_at)
    if a.cmd == "build":
        return build(a.dir)
    return verify(a.dir)


if __name__ == "__main__":
    sys.exit(main() or 0)
