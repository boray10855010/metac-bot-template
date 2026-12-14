"""Pre-registered ("事前固定") selection of short-horizon binary questions (GPT-011 offline part).

Stdlib only, NO network: the caller supplies a saved snapshot (list of question/post objects, e.g. a page of the public
Metaculus api/posts/ endpoint saved to disk). This round ships the tool and fixture tests only; no real list is frozen.

Anti-cherry-picking design
  1. RULES are frozen first. rules_sha256 = sha256(canonical JSON). The rules (incl. the seed) must be committed (e.g.
     pushed in a reviewed commit / PR comment) BEFORE the snapshot is fetched: validate_freeze requires
     rules_pinned_at <= snapshot.fetched_at <= selected_at, and the caller-pinned hash to match.
  2. Eligibility is mechanical: binary, open, scheduled close AND scheduled resolve both inside
     (selected_at + min_days, selected_at + max_days], community prediction not extreme when it is present.
  3. Order among eligible questions is sha256(seed + ":" + id), take the first max_questions - no human choice.
  4. The freeze stores the snapshot digest, every exclusion with its reason, and freeze_sha256; validate_freeze
     re-runs the selection on the same snapshot and must reproduce the list exactly.
Limits (not provable offline): someone could fetch many snapshots and keep a favourable one; mitigation is to log
fetched_at and commit the freeze immediately (git/PR timestamps), and to fix the seed before any fetch. Community
prediction may be absent from anonymous API responses (seen 2026-12-13); then the extreme-CP rule cannot apply and the
question is kept (cp_at_selection = null) - recorded, not hidden.
"""
import hashlib
import json
from datetime import datetime, timedelta

SCHEMA = "praxis-select/1"
DEFAULT_RULES = {"schema": SCHEMA, "question_type": "binary", "status": "open", "min_days": 1, "max_days": 30,
                 "cp_min": 0.03, "cp_max": 0.97, "missing_cp": "keep", "max_questions": 2,
                 "seed": "praxis-short-horizon-v1", "order": "sha256(seed:id)"}
RULE_KEYS = tuple(DEFAULT_RULES)


def canon(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha(obj):
    return hashlib.sha256((obj if isinstance(obj, bytes) else canon(obj).encode())).hexdigest()


def _ts(v):
    d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    if d.tzinfo is None:
        raise ValueError("naive timestamp")
    return d


def check_rules(rules):
    errs = []
    if not isinstance(rules, dict) or set(rules) != set(RULE_KEYS):
        return ["rules must have exactly keys %s" % ", ".join(RULE_KEYS)]
    if rules["schema"] != SCHEMA or rules["question_type"] != "binary" or rules["status"] != "open":
        errs.append("rules must select open binary questions under %s" % SCHEMA)
    if not (type(rules["min_days"]) is int and type(rules["max_days"]) is int and 0 <= rules["min_days"] < rules["max_days"] <= 90):
        errs.append("need int 0 <= min_days < max_days <= 90 (short horizon)")
    if not (isinstance(rules["cp_min"], (int, float)) and isinstance(rules["cp_max"], (int, float)) and 0 <= rules["cp_min"] < rules["cp_max"] <= 1):
        errs.append("need 0 <= cp_min < cp_max <= 1")
    if rules["missing_cp"] not in ("keep", "exclude"):
        errs.append("missing_cp must be keep|exclude")
    if not (type(rules["max_questions"]) is int and rules["max_questions"] >= 1):
        errs.append("max_questions must be a positive int")
    if not (isinstance(rules["seed"], str) and rules["seed"].strip()) or rules["order"] != "sha256(seed:id)":
        errs.append("seed must be a non-empty string; order must be sha256(seed:id)")
    return errs


def normalize(post):
    """Map a saved Metaculus api/posts/ object (or an already-flat record) to the fields the rules use."""
    q = post.get("question") if isinstance(post.get("question"), dict) else {}
    cp = None
    try:
        latest = q["aggregations"]["recency_weighted"]["latest"]
        cp = latest["centers"][0] if latest else None
    except (KeyError, TypeError, IndexError):
        cp = post.get("cp")
    return {"id": str(post.get("id")), "title": post.get("title") or q.get("title"),
            "type": q.get("type", post.get("type")), "status": post.get("status", q.get("status")),
            "scheduled_close_time": q.get("scheduled_close_time", post.get("scheduled_close_time")),
            "scheduled_resolve_time": q.get("scheduled_resolve_time", post.get("scheduled_resolve_time")),
            "cp": cp if isinstance(cp, (int, float)) and not isinstance(cp, bool) else None}


def _reason(r, rules, at):
    if r["type"] != rules["question_type"]:
        return "not binary"
    if r["status"] != rules["status"]:
        return "not open"
    lo, hi = at + timedelta(days=rules["min_days"]), at + timedelta(days=rules["max_days"])
    try:
        close, resolve = _ts(r["scheduled_close_time"]), _ts(r["scheduled_resolve_time"])
    except (TypeError, ValueError):
        return "close/resolve time missing or unreadable"
    if not lo < close <= hi:
        return "close time outside window"
    if not lo < resolve <= hi:
        return "resolve time outside window"
    if close > resolve:
        return "close after resolve"
    if r["cp"] is None:
        return "community prediction missing" if rules["missing_cp"] == "exclude" else None
    if not rules["cp_min"] <= r["cp"] <= rules["cp_max"]:
        return "community prediction extreme"
    return None


def select(snapshot, rules, selected_at, rules_pinned_at, fetched_at, source="metaculus api/posts (saved)"):
    errs = check_rules(rules)
    if errs:
        raise ValueError("; ".join(errs))
    at = _ts(selected_at)
    rows, excluded, eligible, seen = [normalize(p) for p in snapshot], [], [], set()
    for r in rows:
        if r["id"] in seen:
            excluded.append({"id": r["id"], "reason": "duplicate id in snapshot"}); continue
        seen.add(r["id"])
        why = _reason(r, rules, at)
        (excluded.append({"id": r["id"], "reason": why}) if why else eligible.append(r))
    key = lambda r: hashlib.sha256(("%s:%s" % (rules["seed"], r["id"])).encode()).hexdigest()
    chosen = sorted(eligible, key=key)[:rules["max_questions"]]
    freeze = {"schema": SCHEMA, "rules": rules, "rules_sha256": sha(rules), "rules_pinned_at": rules_pinned_at,
              "selected_at": selected_at,
              "source": {"name": source, "fetched_at": fetched_at, "snapshot_sha256": sha(snapshot), "records": len(rows)},
              "eligible_count": len(eligible), "excluded": excluded,
              "selected": [{"id": r["id"], "title": r["title"], "scheduled_close_time": r["scheduled_close_time"],
                            "scheduled_resolve_time": r["scheduled_resolve_time"], "cp_at_selection": r["cp"],
                            "rank_key": key(r)} for r in chosen],
              "evidence_level": "exploratory"}
    freeze["freeze_sha256"] = sha(freeze)
    return freeze


def validate_freeze(freeze, snapshot, pinned_rules_sha256, forecast_times=None):
    """Re-derive the freeze from the same snapshot. forecast_times: {id: first forecast time} (must be after selection)."""
    errs = []
    if not isinstance(freeze, dict):
        return {"ok": False, "errors": ["freeze is not an object"]}
    body = {k: v for k, v in freeze.items() if k != "freeze_sha256"}
    if freeze.get("freeze_sha256") != sha(body):
        errs.append("freeze_sha256 mismatch (edited after freezing)")
    rules = freeze.get("rules")
    errs += check_rules(rules)
    if sha(rules) != freeze.get("rules_sha256") or freeze.get("rules_sha256") != pinned_rules_sha256:
        errs.append("rules hash != the hash pinned before selection")
    src = freeze.get("source") or {}
    if src.get("snapshot_sha256") != sha(snapshot):
        errs.append("snapshot digest mismatch")
    try:
        if not _ts(freeze["rules_pinned_at"]) <= _ts(src["fetched_at"]) <= _ts(freeze["selected_at"]):
            errs.append("order must be rules_pinned_at <= fetched_at <= selected_at (rules fixed before seeing data)")
    except (KeyError, TypeError, ValueError):
        errs.append("rules_pinned_at/fetched_at/selected_at missing or unreadable")
    if not errs:
        again = select(snapshot, rules, freeze["selected_at"], freeze["rules_pinned_at"], src["fetched_at"], src.get("name"))
        if again["selected"] != freeze.get("selected") or again["excluded"] != freeze.get("excluded") \
                or again["eligible_count"] != freeze.get("eligible_count"):
            errs.append("selection not reproducible from snapshot + rules (hand-picked or altered list)")
    ids = [s.get("id") for s in freeze.get("selected") or []]
    if len(ids) != len(set(ids)):
        errs.append("duplicate selected id")
    for qid, t in (forecast_times or {}).items():
        if str(qid) not in ids:
            errs.append("forecast for %s, which is not in the frozen selection" % qid); continue
        try:
            if _ts(t) <= _ts(freeze["selected_at"]):
                errs.append("forecast for %s not after selection" % qid)
        except (KeyError, TypeError, ValueError):
            errs.append("forecast time for %s unreadable" % qid)
    return {"ok": not errs, "errors": errs, "evidence_level": "exploratory", "selected": ids}
