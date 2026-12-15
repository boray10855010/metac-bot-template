"""Freeze-batch LLM arm runner (praxis/freeze_batch_001, GROK-018).

Runs llm_baseline and llm_candidate ONCE per (question, arm) on the seeded LLM sample that was committed in
llm_pending.json, through the model guard, and prints every raw request/response body to the job log (the existing
praxis_core.yaml has no artifact upload step). Reached from praxis/run_experiment.py when plan.json carries
"mode": "freeze-batch-llm"; can also be run directly:  python -m praxis.run_freeze_llm --plan <plan.json>.

Rules (fail closed):
  * plan commitment: recomputed from candidates.jsonl + RULES.json freeze_config and must equal llm_pending.json,
    freeze_manifest.json and the run config; the selected ids must equal llm_pending.json;
  * plan comment: unless --no-plan-comment-check (offline/dry only), the exact plan_comment_line must already exist as
    an UNEDITED comment (created_at == updated_at, created before this run) on the pinned PR - checked before any model
    call, through the public GitHub API, before the transport guard is entered;
  * prompts are pinned verbatim in the run config and checked against their sha256;
  * no search: KeenableSearcher (unknown per-call cost) and forecasting_tools are never imported in this mode; the
    transport guard runs with an EMPTY data-host list, so only the model endpoint is reachable;
  * one model per run config, used for both arms; free by default; a paid model only from model_guard
    PAID_MODEL_ALLOWLIST with a cost cap and a pre-run projected-cost check;
  * hard request cap = max_requests in the run config (counts failures); no retry, ever: a (question, arm) pair that
    was attempted (including by a prior run of the same config, --prior-results) is never requested again;
  * a question is skipped (missed, no backfill) when now + close_margin_s >= its scheduled close; a forecast completed
    after close is kept in the log but marked forecast_valid=false (completed_after_close);
  * abort (no new requests) on: reported cost > 0 on a free model, missing cost, cumulative cost >= cost cap,
    a response model that is not accepted, or a guard refusal; stop launching on the first HTTP 429;
  * forecast validity and the strict method_audit gate (praxis/method_audit.py) are recorded separately;
  * nothing is submitted anywhere.
Exit codes: 0 complete and clean, 1 forecast/audit failures, 2 safety abort, 3 stopped early (rate limit, window,
consecutive failures, cap), 4 precondition failed (no model call made).
"""
import argparse
import hashlib
import json
import math
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from praxis import prospective_freeze as pf
from praxis.method_audit import evaluate_method_audit, unique_object
from praxis.model_guard import (FREE_MODEL_ALLOWLIST, PAID_MODEL_ALLOWLIST, PaidModelBlocked, assert_model_allowed,
                                transport_guard)
from praxis.raw_artifact_writer import RawArtifactRecorder, RequestBudgetExceeded, UnsafeArtifact

ENDPOINT = "https://openrouter.ai/api/v1/chat/completions"
ARMS = ("llm_baseline", "llm_candidate")
RUN_SCHEMA = "praxis-freeze-llm-run/1"
REPO = "boray10855010/metac-bot-template"
SEARCH_STATUS = ("disabled: KeenableSearcher and forecasting_tools are not imported in freeze-batch mode "
                 "(per-call search cost unknown); the model sees only frozen question fields")


class PreconditionFailed(RuntimeError):
    pass


class SafetyAbort(RuntimeError):
    pass


def sha(text):
    return hashlib.sha256(text.encode("utf-8") if isinstance(text, str) else text).hexdigest()


def iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def utcnow():
    return datetime.now(timezone.utc)


def emit(kind, **fields):
    print(json.dumps({"kind": kind, **fields}, ensure_ascii=False, sort_keys=True, default=str), flush=True)


# ---------- loading and verification (no network) ----------
def load_batch(batch_dir):
    d = Path(batch_dir)
    pending = json.loads((d / "llm_pending.json").read_text(encoding="utf-8"))
    rules = json.loads((d / "RULES.json").read_text(encoding="utf-8"))
    manifest = json.loads((d / "freeze" / "freeze_manifest.json").read_text(encoding="utf-8"))
    cands = [json.loads(x) for x in (d / "candidates.jsonl").read_text(encoding="utf-8").splitlines() if x.strip()]
    return pending, rules, manifest, cands


def verify_sha256sums(batch_dir):
    d = Path(batch_dir)
    p = d / "SHA256SUMS"
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        digest, name = line.split(None, 1)
        if sha((d / name.strip()).read_bytes()) != digest:
            raise PreconditionFailed("SHA256SUMS mismatch for %s" % name.strip())


def verify_plan(batch_dir, config):
    pending, rules, manifest, cands = load_batch(batch_dir)
    verify_sha256sums(batch_dir)
    plan = pf.plan_commitment(cands, rules["freeze_config"])
    want = config["plan_commitment_sha256"]
    for label, value in (("recomputed", plan["plan_sha256"]), ("llm_pending", pending["plan_commitment_sha256"]),
                         ("freeze_manifest", manifest["plan_commitment_sha256"])):
        if value != want:
            raise PreconditionFailed("plan hash mismatch (%s)" % label)
    if sorted(plan["llm_selected_ids"]) != sorted(pending["llm_selected_ids"]):
        raise PreconditionFailed("selected ids differ from llm_pending.json")
    if config["plan_comment_line"] != pending["plan_comment_line"]:
        raise PreconditionFailed("plan_comment_line differs from llm_pending.json")
    if config["freeze_id"] != manifest["freeze_id"]:
        raise PreconditionFailed("freeze_id mismatch")
    by_id = {c["question_id"]: c for c in cands}
    selected = [by_id[q] for q in pending["llm_selected_ids"]]
    return selected, pending


def verify_config(config):
    if config.get("schema") != RUN_SCHEMA:
        raise PreconditionFailed("run config schema")
    for arm in ARMS:
        if sha(config["prompts"][arm]) != config["prompt_sha256"][arm]:
            raise PreconditionFailed("prompt hash mismatch for %s" % arm)
    model, paid = config["model"], bool(config["paid"])
    try:
        assert_model_allowed(model, paid_allowlist=PAID_MODEL_ALLOWLIST if paid else frozenset())
    except PaidModelBlocked as e:
        raise PreconditionFailed(str(e))
    if paid != (model not in FREE_MODEL_ALLOWLIST):
        raise PreconditionFailed("paid flag does not match the model")
    cap = config["cost_cap_usd"]
    if type(cap) not in (int, float) or cap < 0 or (paid and not 0 < cap <= 3.0) or (not paid and cap != 0):
        raise PreconditionFailed("cost cap must be 0 for free and in (0, 3] USD for paid")
    if type(config["max_requests"]) is not int or not 1 <= config["max_requests"] <= 200:
        raise PreconditionFailed("max_requests must be an int in [1, 200]")
    if config.get("search") != "disabled":
        raise PreconditionFailed("search must be disabled in freeze-batch mode")


def question_payload(c):
    s = c.get("snapshot") or {}
    return {"platform": "manifold", "question_id": c["question_id"], "type": "binary", "title": c["title"],
            "url": c["url"], "creator_username": s.get("creatorUsername"), "created_at": c.get("created_at"),
            "scheduled_close_at": c["scheduled_close_at"], "question_frozen_at": c["forecast_at"],
            "resolution": "Resolves YES or NO as judged by the Manifold market creator under the market's own "
                          "description at the URL (description text not included). Give P(YES)."}


def request_body(config, arm, c):
    user = {"question": question_payload(c),
            "search_snapshot": "none (search disabled for this batch; use background knowledge only and say so)",
            "output": "Return one JSON object; forecast is P(YES), a number in [0, 1]."}
    return {"model": config["model"], "temperature": config["temperature"], "max_tokens": config["max_tokens"],
            "messages": [{"role": "system", "content": config["prompts"][arm]},
                         {"role": "user", "content": json.dumps(user, ensure_ascii=False, sort_keys=True)}]}


def projected_max_cost(config, selected):
    """Upper bound in USD: every request uses max_tokens of completion and ceil(chars/2) prompt tokens."""
    price = config["price_usd_per_token"]
    total = 0.0
    for c in selected:
        for arm in ARMS:
            body = request_body(config, arm, c)
            chars = sum(len(m["content"]) for m in body["messages"])
            total += math.ceil(chars / 2) * float(price["prompt"]) + config["max_tokens"] * float(price["completion"])
    return round(total * config["max_requests"] / (2 * len(selected)), 6)


def check_plan_comment(config, fetch_json, now):
    """Exact, unedited plan comment created before now on the pinned PR. Returns its public facts."""
    pr = int(config["plan_comment_pr"])
    for page in range(1, 11):
        rows = fetch_json("https://api.github.com/repos/%s/issues/%d/comments?per_page=100&page=%d" % (REPO, pr, page))
        if not isinstance(rows, list):
            raise PreconditionFailed("plan comment lookup failed")
        for r in rows:
            if (r.get("body") or "").strip() == config["plan_comment_line"]:
                if r.get("created_at") != r.get("updated_at"):
                    raise PreconditionFailed("plan comment was edited")
                if pf.ts(r["created_at"]) >= now:
                    raise PreconditionFailed("plan comment not created before the run")
                return {"comment_id": r.get("id"), "html_url": r.get("html_url"), "created_at": r.get("created_at"),
                        "author": (r.get("user") or {}).get("login")}
        if len(rows) < 100:
            break
    raise PreconditionFailed("exact plan comment not found on PR #%d" % pr)


def github_fetch_json(url):
    from urllib.request import Request, urlopen
    req = Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "praxis-freeze-llm"})
    with urlopen(req, timeout=30) as resp:
        return json.load(resp)


# ---------- one request ----------
def parse_response(config, arm, c, raw_bytes, completed_at):
    """Returns (record_fields, reported_cost). Raises SafetyAbort on cost/model violations."""
    try:
        data = json.loads(raw_bytes)
    except ValueError:
        return {"status": "unparseable_response", "forecast_valid": False}, None
    if not isinstance(data, dict):
        return {"status": "unparseable_response", "forecast_valid": False}, None
    if "choices" not in data and "error" in data:
        return {"status": "provider_error", "forecast_valid": False,
                "error": str((data.get("error") or {}).get("message", ""))[:200]}, None
    usage = data.get("usage")
    cost = usage.get("cost") if isinstance(usage, dict) else None
    if type(cost) not in (int, float) or not math.isfinite(cost) or cost < 0:
        raise SafetyAbort("missing or malformed reported cost")
    if not config["paid"] and cost != 0:
        raise SafetyAbort("free model reported nonzero cost")
    if data.get("model") not in config["accepted_response_models"]:
        raise SafetyAbort("unexpected response model")
    rec = {"usage": usage, "response_model": data.get("model"), "provider_response_id": data.get("id")}
    try:
        choice = data["choices"][0]
        raw = choice["message"].get("content") or ""
        finish = choice.get("finish_reason")
    except (KeyError, IndexError, TypeError, AttributeError):
        return dict(rec, status="malformed_choices", forecast_valid=False), cost
    rec["finish_reason"] = finish
    if finish != "stop" or not raw.strip():
        return dict(rec, status="truncated_or_empty", forecast_valid=False), cost
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
    try:
        result = json.loads(cleaned, object_pairs_hook=unique_object)
    except ValueError:
        return dict(rec, status="invalid_json", forecast_valid=False), cost
    f = result.get("forecast") if isinstance(result, dict) else None
    ok = (isinstance(result, dict) and isinstance(result.get("rationale"), str) and result["rationale"].strip()
          and isinstance(f, (int, float)) and not isinstance(f, bool) and math.isfinite(f) and 0 <= f <= 1)
    if not ok:
        return dict(rec, status="invalid_forecast", forecast_valid=False), cost
    rec.update(forecast=f, rationale=result["rationale"][:2000])
    if pf.ts(completed_at) >= pf.ts(c["scheduled_close_at"]):
        rec.update(status="completed_after_close", forecast_valid=False)
    else:
        rec.update(status="ok", forecast_valid=True)
    if arm == "llm_candidate":
        rec.update(evaluate_method_audit(result))
    else:
        rec.update(method_audit_status="not_required", method_audit_valid=True)
    return rec, cost


class LockedRecorder(RawArtifactRecorder):
    _lock = threading.Lock()

    def reserve(self, question_id, arm):
        with self._lock:
            return super().reserve(question_id, arm)



def make_transport(api_key, timeout):
    from urllib.request import Request, urlopen

    def transport(data):
        req = Request(ENDPOINT, data=data, method="POST",
                      headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json"})
        with urlopen(req, timeout=timeout) as resp:
            return getattr(resp, "status", 200) or 200, resp.read()
    return transport


# ---------- the run ----------
def run(config, batch_dir, *, transport, out_dir=None, prior_results=(), clock=utcnow, monotonic=time.monotonic,
        sleep=time.sleep, fetch_json=None, check_comment=True, dry_run=False, env=None, log=emit):
    env = os.environ if env is None else env
    summary = {"schema": "praxis-freeze-llm-summary/1", "run_label": config.get("run_label"), "model": config.get("model"),
               "paid": config.get("paid"), "search": SEARCH_STATUS, "submissions": 0, "requests": 0, "stop_reason": None}
    try:
        verify_config(config)
        selected, pending = verify_plan(batch_dir, config)
        start = clock()
        if check_comment:
            summary["plan_comment"] = check_plan_comment(config, fetch_json or github_fetch_json, start)
        projected = projected_max_cost(config, selected)
        summary["projected_max_cost_usd"] = projected
        if projected > config["cost_cap_usd"]:
            raise PreconditionFailed("projected max cost %.6f exceeds cap %.2f" % (projected, config["cost_cap_usd"]))
    except (PreconditionFailed, KeyError, ValueError, OSError) as e:
        summary.update(stop_reason="precondition_failed", error="%s: %s" % (type(e).__name__, str(e)[:300]))
        log("summary", **summary)
        return 4, summary

    order = sorted(selected, key=lambda c: (pf.ts(c["scheduled_close_at"]), c["question_id"]))
    pairs = []
    for i, c in enumerate(order):
        for arm in (ARMS if i % 2 == 0 else ARMS[::-1]):
            pairs.append((c, arm))
    done = set()
    for r in prior_results:
        if r.get("plan_commitment_sha256") == config["plan_commitment_sha256"] and r.get("model") == config["model"] \
                and r.get("attempted"):
            done.add((r["question_id"], r["arm"]))
    cap = config["max_requests"] - len(done)
    summary.update(plan_commitment_sha256=config["plan_commitment_sha256"], pairs_planned=len(pairs),
                   prior_attempted=len(done), request_cap_this_run=max(cap, 0), max_requests_total=config["max_requests"],
                   prompt_sha256=config["prompt_sha256"], cost_cap_usd=config["cost_cap_usd"])
    log("start", **{k: v for k, v in summary.items() if k != "stop_reason"})
    if dry_run:
        summary.update(stop_reason="dry_run", schedule=[[c["question_id"], a, c["scheduled_close_at"]] for c, a in pairs])
        log("summary", **{k: v for k, v in summary.items() if k != "schedule"})
        return 0, summary
    if cap <= 0:
        summary.update(stop_reason="cap_exhausted_by_prior_runs")
        log("summary", **summary)
        return 3, summary

    rec = LockedRecorder(run_id=env.get("GITHUB_RUN_ID", "local"), run_attempt=int(env.get("GITHUB_RUN_ATTEMPT", "1")),
                         head_sha=env.get("GITHUB_SHA", "local"), model=config["model"], max_requests=cap,
                         max_questions=len(selected), question_ids=[c["question_id"] for c in selected], arms=ARMS,
                         max_tokens=config["max_tokens"], plan_id=config["plan_commitment_sha256"],
                         clock=lambda: iso(clock()).replace(".000Z", "Z"))
    lock = threading.Lock()
    state = {"cost": 0.0, "abort": None, "stop": None, "consecutive": 0}
    results = []

    def one(c, arm):
        body = request_body(config, arm, c)
        prompt_text = json.dumps(body, ensure_ascii=False, sort_keys=True)
        base = {"question_id": c["question_id"], "arm": arm, "model": config["model"], "attempted": True,
                "plan_commitment_sha256": config["plan_commitment_sha256"], "scheduled_close_at": c["scheduled_close_at"],
                "prompt_sha256": sha(prompt_text), "snapshot_sha256": pf.snapshot_digest(c),
                "run_id": env.get("GITHUB_RUN_ID", "local")}
        n_before = len(rec.requests)
        started = iso(clock())
        try:
            raw = rec.call(c["question_id"], arm, body, transport)
            completed = iso(clock())
            fields, cost = parse_response(config, arm, c, raw, completed)
            http = 200
        except SafetyAbort as e:  # raised by parse_response only, so raw/completed are bound
            with lock:
                state["abort"] = state["abort"] or str(e)
            fields, cost, http = {"status": "safety_abort", "forecast_valid": False, "error": str(e)}, None, 200
        except PaidModelBlocked as e:
            with lock:
                state["abort"] = state["abort"] or "guard: %s" % e
            return dict(base, attempted=len(rec.requests) > n_before, status="guard_refused", forecast_valid=False)
        except RequestBudgetExceeded:
            return dict(base, attempted=False, status="not_attempted_cap", forecast_valid=False)
        except Exception as e:  # recorded by the recorder; no retry
            completed = iso(clock())
            http = int(e.code) if type(getattr(e, "code", None)) is int else 0
            raw = b""
            fields, cost = {"status": "http_%d" % http if http else "transport_error", "forecast_valid": False,
                            "error": "%s: %s" % (type(e).__name__, str(e)[:200])}, None
        r = dict(base, started_at=started, completed_at=completed, http_status=http, **fields)
        r["request_id"] = next((x["request_id"] for x in rec.requests if x["question_id"] == c["question_id"]
                                and x["arm"] == arm), None)
        if cost is not None:
            r["cost_usd"] = cost
        if raw:
            r["output_sha256"] = sha(raw)
        with lock:
            if cost:
                state["cost"] += cost
                if state["cost"] >= config["cost_cap_usd"]:
                    state["abort"] = state["abort"] or "cumulative cost reached cap"
            if http == 429:
                state["stop"] = state["stop"] or "http_429_rate_limited"
            state["consecutive"] = 0 if r.get("forecast_valid") or r["status"] in ("invalid_forecast", "invalid_json",
                                                                                   "truncated_or_empty") \
                else state["consecutive"] + 1
            if state["consecutive"] >= config["max_consecutive_failures"]:
                state["stop"] = state["stop"] or "consecutive_failures"
        log("raw", question_id=c["question_id"], arm=arm, request_id=r["request_id"], request_body=prompt_text,
            response_body=(raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else ""))
        log("result", **{k: v for k, v in r.items()})
        return r

    t0 = monotonic()
    min_gap = 60.0 / float(config["max_starts_per_minute"])
    last_start = None
    futures = []
    with ThreadPoolExecutor(max_workers=int(config["max_parallel"])) as pool:
        sem = threading.Semaphore(int(config["max_parallel"]))
        for c, arm in pairs:
            key = (c["question_id"], arm)
            if key in done:
                continue
            sem.acquire()  # wait for a free slot FIRST, so stop/abort flags set by finished requests are seen
            with lock:
                reason = state["abort"] and "aborted" or state["stop"]
            if not reason and monotonic() - t0 > config["launch_window_s"]:
                reason = "launch_window_elapsed"
            if not reason and rec.reserved >= cap:
                reason = "request_cap_reached"
            if not reason and config["paid"] and state["cost"] + projected_max_cost(dict(config, max_requests=1), [c]) * 2 \
                    > config["cost_cap_usd"]:
                reason = "cost_cap_headroom"
            if reason:
                sem.release()
                results.append({"question_id": c["question_id"], "arm": arm, "attempted": False,
                                "status": "not_attempted:" + reason, "forecast_valid": False})
                continue
            if clock() + timedelta(seconds=config["close_margin_s"]) >= pf.ts(c["scheduled_close_at"]):
                sem.release()
                results.append({"question_id": c["question_id"], "arm": arm, "attempted": False,
                                "status": "missed_closed", "forecast_valid": False,
                                "scheduled_close_at": c["scheduled_close_at"]})
                continue
            if last_start is not None:
                wait = min_gap - (monotonic() - last_start)
                if wait > 0:
                    sleep(wait)
            last_start = monotonic()

            def task(c=c, arm=arm):
                try:
                    return one(c, arm)
                finally:
                    sem.release()
            futures.append(pool.submit(task))
        for f in futures:
            results.append(f.result())

    for r in results:
        if not r.get("attempted") and r["status"] != "missed_closed":
            log("result", **r)
        elif r["status"] == "missed_closed":
            log("result", **r)
    att = [r for r in results if r.get("attempted")]
    cand = [r for r in att if r["arm"] == "llm_candidate" and r.get("forecast_valid")]
    summary.update(
        requests=rec.reserved, request_records=len(rec.requests), cost_usd_reported=round(state["cost"], 8),
        valid_forecasts={a: sum(1 for r in att if r["arm"] == a and r.get("forecast_valid")) for a in ARMS},
        attempted={a: sum(1 for r in att if r["arm"] == a) for a in ARMS},
        audit_failures=sum(1 for r in cand if r.get("method_audit_valid") is not True),
        audit_status_counts=_count(r.get("method_audit_status") for r in cand),
        status_counts=_count(r["status"] for r in results),
        missed_closed=sorted({r["question_id"] for r in results if r["status"] == "missed_closed"}),
        abort=state["abort"], stop_reason=state["abort"] and "safety_abort" or state["stop"] or (
            "incomplete" if any(str(r["status"]).startswith("not_attempted") for r in results) else "complete"),
        method_audit_semantic_verified=None, finished_at=iso(clock()))
    if out_dir:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        try:
            summary["raw_manifest_sha256"], _ = rec.write(out)
        except UnsafeArtifact as e:
            summary["raw_artifact_error"] = str(e)[:300]
        (out / "results.jsonl").write_text("".join(json.dumps(r, sort_keys=True, ensure_ascii=False) + "\n"
                                                   for r in results), encoding="utf-8")
        (out / "summary.json").write_text(json.dumps(summary, indent=1, sort_keys=True, ensure_ascii=False) + "\n",
                                          encoding="utf-8")
    log("summary", **summary)
    summary["_results"] = results
    if state["abort"]:
        return 2, summary
    if summary["stop_reason"] != "complete":
        return 3, summary
    if any(not r.get("forecast_valid") for r in att) or summary["audit_failures"]:
        return 1, summary
    return 0, summary


def _count(values):
    out = {}
    for v in values:
        out[str(v)] = out.get(str(v), 0) + 1
    return out


def load_prior(paths):
    rows = []
    for p in paths or ():
        rows += [json.loads(x) for x in Path(p).read_text(encoding="utf-8").splitlines() if x.strip()]
    return rows


EXECUTED_LEDGER = "praxis/freeze_llm_executed.json"
EXECUTED_SCHEMA = "praxis-freeze-llm-executed/1"


def archived_results(batch_dir):
    """Archived result files of earlier runs of this batch: <batch>/llm_run_*/results.jsonl (sorted)."""
    return sorted(Path(batch_dir).glob("llm_run_*/results.jsonl"))


def executed_evidence(plan_sha, batch_dir, ledger_path):
    """Evidence that this plan commitment was already executed: ledger entries and archived attempted rows.

    Fail closed: an unreadable/invalid ledger or archive raises PreconditionFailed (never treated as 'not executed')."""
    found = []
    lp = Path(ledger_path)
    if lp.exists():
        try:
            ledger = json.loads(lp.read_text(encoding="utf-8"))
            if ledger.get("schema") != EXECUTED_SCHEMA or not isinstance(ledger.get("runs"), list):
                raise ValueError("bad ledger schema")
        except (ValueError, OSError) as e:
            raise PreconditionFailed("executed-runs ledger unreadable (%s); refusing to dispatch" % e)
        for run_ in ledger["runs"]:
            if run_.get("plan_commitment_sha256") == plan_sha:
                found.append({"source": str(lp.name), "run_id": run_.get("run_id"), "requests": run_.get("requests")})
    for path in archived_results(batch_dir):
        try:
            rows = load_prior([path])
        except (ValueError, OSError) as e:
            raise PreconditionFailed("archived results unreadable: %s (%s); refusing to dispatch" % (path, e))
        n = sum(1 for r in rows if r.get("plan_commitment_sha256") == plan_sha and r.get("attempted"))
        if n:
            found.append({"source": "%s/%s" % (path.parent.name, path.name), "attempted_rows": n,
                          "run_ids": sorted({str(r.get("run_id")) for r in rows if r.get("plan_commitment_sha256") == plan_sha})})
    return found


def rerun_guard(config, batch_dir, ledger_path, allow_rerun_sha=None):
    """Refuse to dispatch any request for a plan commitment that was already executed (GPT-014: prevent a rerun).

    Override only with the exact plan_commitment_sha256 (plan.json key allow_rerun_plan_sha256 or the CLI flag).
    Returns the evidence list (empty = never executed). Raises PreconditionFailed when refused."""
    plan_sha = config["plan_commitment_sha256"]
    found = executed_evidence(plan_sha, batch_dir, ledger_path)
    if found and allow_rerun_sha != plan_sha:
        raise PreconditionFailed("rerun refused: plan %s already executed %s; override requires "
                                 "allow_rerun_plan_sha256 == plan hash" % (plan_sha[:12], json.dumps(found)[:400]))
    return found


def main_from_plan(plan, root=None):
    """Entry from praxis/run_experiment.py (praxis_core.yaml) when plan.json has mode == freeze-batch-llm."""
    root = Path(root) if root else Path(__file__).resolve().parent.parent
    allowed = {"id", "mode", "batch", "run_config", "prior_results", "note", "allow_rerun_plan_sha256"}
    if plan.get("mode") != "freeze-batch-llm" or not set(plan) <= allowed or not {"id", "batch", "run_config"} <= set(plan):
        emit("summary", stop_reason="precondition_failed", error="invalid freeze-batch plan.json")
        return 4
    for key in ("batch", "run_config"):
        if not str(plan[key]).startswith("praxis/") or ".." in str(plan[key]):
            emit("summary", stop_reason="precondition_failed", error="path outside praxis/")
            return 4
    config = json.loads((root / plan["run_config"]).read_text(encoding="utf-8"))
    # Rerun guard first: before the API key, the plan comment lookup or the transport guard (no network before it).
    try:
        evidence = rerun_guard(config, root / plan["batch"], root / EXECUTED_LEDGER, plan.get("allow_rerun_plan_sha256"))
    except (PreconditionFailed, KeyError) as e:
        emit("summary", stop_reason="precondition_failed", error="%s: %s" % (type(e).__name__, str(e)[:500]), requests=0)
        return 4
    if evidence:
        emit("rerun_override", plan_commitment_sha256=config["plan_commitment_sha256"], evidence=evidence)
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key:
        emit("summary", stop_reason="precondition_failed", error="OPENROUTER_API_KEY not set")
        return 4
    paid = PAID_MODEL_ALLOWLIST if config.get("paid") else frozenset()
    transport = make_transport(key, config["request_timeout_s"])
    # Plan comment is checked inside run() before the guard is entered (api.github.com is not a guarded host).
    comment = None
    try:
        comment = check_plan_comment(config, github_fetch_json, utcnow())
    except Exception as e:
        emit("summary", stop_reason="precondition_failed", error="plan comment: %s" % str(e)[:300])
        return 4
    emit("plan_comment", **comment)
    with transport_guard(data_hosts=frozenset(), paid_allowlist=paid):
        code, _ = run(config, root / plan["batch"], transport=transport, out_dir=root / "praxis_freeze_llm_out",
                      prior_results=load_prior([root / p for p in plan.get("prior_results") or []]
                                               + archived_results(root / plan["batch"])),
                      check_comment=False)
    return code


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--plan", help="plan.json-style file (mode freeze-batch-llm)")
    ap.add_argument("--batch")
    ap.add_argument("--run-config")
    ap.add_argument("--dry-run", action="store_true", help="verify everything and print the schedule; no model call")
    ap.add_argument("--allow-rerun-plan-sha256", help="explicit override of the rerun guard: the exact plan hash")
    a = ap.parse_args(argv)
    if a.dry_run:
        config = json.loads(Path(a.run_config).read_text(encoding="utf-8"))
        root = Path(__file__).resolve().parent.parent
        try:  # report only: a dry run makes no model call
            emit("rerun_guard", evidence=executed_evidence(config["plan_commitment_sha256"], a.batch,
                                                           root / EXECUTED_LEDGER))
        except PreconditionFailed as e:
            emit("rerun_guard", error=str(e)[:300])
        code, s = run(config, a.batch, transport=None, dry_run=True, check_comment=False)
        return code
    plan = json.loads(Path(a.plan).read_text(encoding="utf-8"))
    if a.allow_rerun_plan_sha256:
        plan["allow_rerun_plan_sha256"] = a.allow_rerun_plan_sha256
    return main_from_plan(plan)


if __name__ == "__main__":
    sys.exit(main())
