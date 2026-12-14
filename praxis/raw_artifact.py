"""Offline validator for a run-bound raw LLM request/response artifact (GPT-009; design in RAW_ARTIFACT_DESIGN.md).

Stdlib only, no network, no model calls. It checks an artifact that a future runner would upload; the runner itself
(praxis/run_experiment.py) is NOT changed here - that needs the user's approval. Whatever the result, the output is an
EXPLORATORY engineering check: evidence_level is always "exploratory", strict and llm_output_provenance_verified are
always False. Wiring it into prospective_freeze.audit_proof is a later, separately reviewed step.

Inputs
  manifest : parsed raw_manifest.json written inside the run.
  files    : {path: bytes} of every file in the artifact zip except raw_manifest.json.
  expected : {"repo", "run_id", "run_attempt", "head_sha"} pinned BEFORE the run (plan / freeze), not read from the artifact.
  artifact : GitHub API artifact object {"name", "created_at", "workflow_run": {"id", "head_sha"}}.
  attempt  : GitHub API run-attempt object (repos/O/R/actions/runs/{id}/attempts/{n}):
             {"run_attempt", "status", "conclusion", "head_sha", "run_started_at", "updated_at"}.
A re-run keeps the same run_id, and the artifact API's workflow_run carries no attempt number, so the attempt is bound by
three independent facts: the manifest's run_attempt, the artifact name praxis-raw-<run_id>-<run_attempt>, and the
artifact's created_at lying inside that attempt's [run_started_at, updated_at] window.

GPT-010: the result has two separate verdicts. format_ok/errors = format and run/attempt binding; budget_ok/
budget_errors (audit_budget) = request cap, question cap, request-BODY model/plan vs a budget pinned before the run,
and every request's started/completed time inside [attempt.run_started_at, artifact.created_at]. ok = both. With no
pinned budget, budget_ok is False (fail closed), so ok can no longer be read as "stayed within the experiment budget"
unless the budget was actually audited.
"""
import hashlib
import json
import re
from datetime import datetime

TRUSTED_REPO = "boray10855010/metac-bot-template"
SCHEMA = "praxis-raw/1"
MANIFEST_KEYS = ("schema", "repo", "run_id", "run_attempt", "head_sha", "model", "request_count", "success_count",
                 "failure_count", "requests", "files")
REQUEST_KEYS = ("request_id", "question_id", "arm", "model", "http_status", "started_at", "completed_at",
                "request_path", "response_path")
FORBIDDEN_KEYS = frozenset({"headers", "request_headers", "response_headers", "authorization", "api_key", "apikey",
                            "token", "access_token", "cookie", "set-cookie"})
# Names only are ever reported, never the matched text (so a leaked secret is not re-published in logs/reports).
SECRET_PATTERNS = (
    ("openrouter_key", re.compile(r"sk-or-(?:v1-)?[A-Za-z0-9]{16,}")),
    ("sk_style_key", re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}")),
    ("bearer_token", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/\-]{8,}=*")),
    ("authorization_field", re.compile(r"(?i)[\"']?\bauthorization\b[\"']?\s*[:=]")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
)
SAFE_PATH = re.compile(r"raw/[A-Za-z0-9._\-]+")
HEX64 = re.compile(r"[0-9a-f]{64}")
BUDGET_KEYS = ("model", "max_requests", "max_questions")


def _ts(value):
    d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if d.tzinfo is None:
        raise ValueError("naive timestamp")
    return d


def artifact_name(run_id, run_attempt):
    return "praxis-raw-%s-%s" % (run_id, run_attempt)


def secret_findings(label, data):
    """[(label, pattern_name)] for secret-like text in data (bytes or str); the match itself is never returned."""
    text = data.decode("utf-8", "replace") if isinstance(data, (bytes, bytearray)) else str(data)
    return [(label, name) for name, rx in SECRET_PATTERNS if rx.search(text)]


def _forbidden(obj, where="$"):
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in FORBIDDEN_KEYS:
                out.append("%s.%s" % (where, k))
            out.extend(_forbidden(v, "%s.%s" % (where, k)))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            out.extend(_forbidden(v, "%s[%d]" % (where, i)))
    return out


def validate_raw_artifact(manifest, files, expected, artifact=None, attempt=None, budget=None):
    errors = []
    report = {"evidence_level": "exploratory", "strict": False, "llm_output_provenance_verified": False,
              "note": "offline engineering check only; never strict, never sets provenance (GPT-009)"}
    if not isinstance(manifest, dict):
        return dict(report, ok=False, format_ok=False, budget_ok=False, errors=["manifest is not a JSON object"],
                    budget_errors=["not audited: manifest unreadable"])
    errors += ["manifest missing %s" % k for k in MANIFEST_KEYS if manifest.get(k) in (None, "")]
    if errors:
        return dict(report, ok=False, format_ok=False, budget_ok=False, errors=errors,
                    budget_errors=["not audited: manifest incomplete"])
    exp = dict(expected or {})
    if manifest["schema"] != SCHEMA:
        errors.append("manifest schema %r != %r" % (manifest["schema"], SCHEMA))
    # ---- run / attempt binding --------------------------------------------------------------------------------
    if manifest["repo"] != TRUSTED_REPO or exp.get("repo") != TRUSTED_REPO:
        errors.append("repo is not the trusted repo")
    if str(manifest["run_id"]) != str(exp.get("run_id")):
        errors.append("manifest run_id != pinned run_id")
    if type(manifest["run_attempt"]) is not int or manifest["run_attempt"] != exp.get("run_attempt"):
        errors.append("manifest run_attempt != pinned run_attempt (re-run of the same run_id?)")
    if manifest["head_sha"] != exp.get("head_sha"):
        errors.append("manifest head_sha != pinned head_sha")
    if not isinstance(artifact, dict) or not isinstance(attempt, dict):
        errors.append("artifact/attempt API evidence missing (attempt binding cannot be checked)")
    else:
        wr = artifact.get("workflow_run") or {}
        if str(wr.get("id")) != str(exp.get("run_id")) or wr.get("head_sha") != exp.get("head_sha"):
            errors.append("artifact workflow_run id/head_sha != pinned run")
        if artifact.get("name") != artifact_name(exp.get("run_id"), exp.get("run_attempt")):
            errors.append("artifact name is not %s" % artifact_name(exp.get("run_id"), exp.get("run_attempt")))
        if attempt.get("run_attempt") != exp.get("run_attempt") or attempt.get("head_sha") != exp.get("head_sha"):
            errors.append("API run attempt/head_sha != pinned attempt")
        if attempt.get("status") != "completed" or attempt.get("conclusion") != "success":
            errors.append("run attempt not completed/successful")
        try:
            if not _ts(attempt["run_started_at"]) <= _ts(artifact["created_at"]) <= _ts(attempt["updated_at"]):
                errors.append("artifact created_at outside the pinned attempt's window (belongs to another attempt?)")
        except (KeyError, TypeError, ValueError):
            errors.append("artifact/attempt times unreadable")
    # ---- files ------------------------------------------------------------------------------------------------
    listed = manifest["files"] if isinstance(manifest["files"], dict) else {}
    if not listed:
        errors.append("manifest files must be a non-empty {path: sha256} object")
    files = dict(files or {})
    for path in sorted(set(listed) | set(files)):
        if not SAFE_PATH.fullmatch(str(path)):
            errors.append("unsafe or unexpected path %r" % path)
        elif path not in files:
            errors.append("%s listed in manifest but missing from artifact" % path)
        elif path not in listed:
            errors.append("%s present in artifact but not in manifest" % path)
        elif not (isinstance(listed[path], str) and HEX64.fullmatch(listed[path])) or \
                hashlib.sha256(files[path]).hexdigest() != listed[path]:
            errors.append("%s sha256 != manifest" % path)
    # ---- requests ---------------------------------------------------------------------------------------------
    reqs = manifest["requests"] if isinstance(manifest["requests"], list) else []
    if not reqs:
        errors.append("manifest requests must be a non-empty list")
    seen_ids, ok_slots, used_paths, n_ok, n_fail = set(), set(), set(), 0, 0
    for i, r in enumerate(reqs):
        tag = "request[%d]" % i
        if not isinstance(r, dict):
            errors.append("%s is not an object" % tag); continue
        missing = [k for k in REQUEST_KEYS if r.get(k) in (None, "")]
        if missing:
            errors.append("%s missing %s" % (tag, ", ".join(missing))); continue
        tag = "request %s" % r["request_id"]
        if r["request_id"] in seen_ids:
            errors.append("%s: duplicate request_id" % tag)
        seen_ids.add(r["request_id"])
        if r["model"] != manifest["model"]:
            errors.append("%s: model != manifest model" % tag)
        for k in ("request_path", "response_path"):
            if r[k] in used_paths:
                errors.append("%s: %s reused by another request" % (tag, k))
            used_paths.add(r[k])
            if r[k] not in listed:
                errors.append("%s: %s not in manifest files" % (tag, k))
        try:
            if _ts(r["completed_at"]) < _ts(r["started_at"]):
                errors.append("%s: completed_at before started_at" % tag)
        except ValueError:
            errors.append("%s: times unreadable" % tag)
        if type(r["http_status"]) is not int:
            errors.append("%s: http_status must be int" % tag); continue
        if r["http_status"] == 200:
            n_ok += 1
            slot = (r["question_id"], r["arm"])
            if slot in ok_slots:
                errors.append("%s: second successful response for %s/%s (which one is used is ambiguous)" % ((tag,) + slot))
            ok_slots.add(slot)
            if not r.get("provider_response_id"):
                errors.append("%s: missing provider_response_id" % tag)
            u = r.get("usage")
            if not (isinstance(u, dict) and all(type(u.get(k)) is int for k in ("prompt_tokens", "completion_tokens"))):
                errors.append("%s: usage must carry int prompt_tokens/completion_tokens" % tag)
            body = files.get(r["response_path"])
            try:
                resp = json.loads(body) if body is not None else None
            except ValueError:
                resp = None
            if not isinstance(resp, dict):
                errors.append("%s: response body is not a JSON object" % tag)
            else:
                if resp.get("id") != r.get("provider_response_id"):
                    errors.append("%s: provider_response_id != response body id" % tag)
                if resp.get("model") != r["model"]:
                    errors.append("%s: response body model != request model" % tag)
                if resp.get("usage") != r.get("usage"):
                    errors.append("%s: recorded usage != response body usage" % tag)
        else:
            n_fail += 1
            if not (isinstance(r.get("error"), str) and r["error"].strip()):
                errors.append("%s: failed request (HTTP %s) needs an error record" % (tag, r["http_status"]))
    if not (manifest["request_count"] == len(reqs) == len(seen_ids)):
        errors.append("request_count %r != number of distinct request records %d" % (manifest["request_count"], len(seen_ids)))
    if manifest["success_count"] != n_ok or manifest["failure_count"] != n_fail:
        errors.append("success_count/failure_count != recorded outcomes (%d ok, %d failed)" % (n_ok, n_fail))
    if 2 * len(reqs) != len(listed):
        errors.append("artifact has %d files for %d requests (expected one request + one response file each)" % (len(listed), len(reqs)))
    # ---- no headers / tokens; secret scan ---------------------------------------------------------------------
    errors += ["forbidden header/token field %s in manifest" % w for w in _forbidden(manifest)]
    for path, data in sorted(files.items()):
        try:
            obj = json.loads(data)
        except ValueError:
            obj = None
        errors += ["forbidden header/token field %s in %s" % (w, path) for w in _forbidden(obj)]
    findings = secret_findings("raw_manifest.json", json.dumps(manifest, sort_keys=True))
    for path, data in sorted(files.items()):
        findings += secret_findings(path, data)
    errors += ["secret-like text (%s) in %s: do not publish this artifact" % (name, label) for label, name in findings]
    fmt = dict(report, format_ok=not errors, errors=errors, requests=len(reqs), successes=n_ok, failures=n_fail)
    bud = audit_budget(manifest, files, budget, artifact, attempt)
    # `ok` now means BOTH format/binding and budget passed (GPT-010): a well-formed artifact that overspent is not ok.
    return dict(fmt, budget_ok=bud["budget_ok"], budget_errors=bud["budget_errors"], budget=bud,
                ok=fmt["format_ok"] and bud["budget_ok"])


def audit_budget(manifest, files, budget, artifact=None, attempt=None):
    """Budget audit, separate from the format/binding check (GPT-010). Offline, exploratory, never strict.

    budget is pinned BEFORE the run (plan comment / freeze), never read from the artifact:
      required: model, max_requests, max_questions
      optional: question_ids (allow-list), arms (allow-list), max_tokens, plan_id (must equal manifest plan_id),
                arm_instructions {arm: text that must appear verbatim in that arm's request messages}
    Every request record counts against max_requests, failed ones included (a failed/retried call still hits the
    provider). Per-request times must lie in [attempt.run_started_at, artifact.created_at] (created_at is itself
    bounded by the attempt's updated_at in the format check). The request BODY (not only the manifest record) is parsed:
    its model must equal the pinned model. Source of the default numbers: praxis/README.md ("Maximum four requests per
    run") and run_experiment.py (max_requests=4, two PRACTICE_IDS x two arms); praxis/plan.json does NOT state them.
    """
    errs = []
    out = {"evidence_level": "exploratory", "strict": False, "budget_pinned": None}
    if not isinstance(budget, dict) or any(budget.get(k) in (None, "") for k in BUDGET_KEYS):
        return dict(out, budget_ok=False, budget_errors=["budget not pinned (need %s); budget not audited" % ", ".join(BUDGET_KEYS)])
    b = dict(budget)
    out["budget_pinned"] = {k: b[k] for k in sorted(b)}
    if not all(type(b[k]) is int and b[k] > 0 for k in ("max_requests", "max_questions")):
        return dict(out, budget_ok=False, budget_errors=["max_requests/max_questions must be positive ints"])
    m = manifest if isinstance(manifest, dict) else {}
    reqs = [r for r in (m.get("requests") if isinstance(m.get("requests"), list) else []) if isinstance(r, dict)]
    files = dict(files or {})
    # ---- request / question counts ---------------------------------------------------------------------------
    claimed = m.get("request_count") if type(m.get("request_count")) is int else 0
    n_req = max(len(reqs), claimed)
    if n_req > b["max_requests"]:
        errs.append("over budget: %d requests (records %d, manifest request_count %r) > max_requests %d"
                    % (n_req, len(reqs), m.get("request_count"), b["max_requests"]))
    qids = sorted({str(r.get("question_id")) for r in reqs})
    if len(qids) > b["max_questions"]:
        errs.append("over budget: %d distinct questions > max_questions %d" % (len(qids), b["max_questions"]))
    if b.get("question_ids") is not None:
        errs += ["question %s not in pinned question_ids" % q for q in qids if q not in {str(x) for x in b["question_ids"]}]
    if b.get("arms") is not None:
        errs += ["arm %s not in pinned arms" % a for a in sorted({str(r.get("arm")) for r in reqs}) if a not in set(b["arms"])]
    # ---- model / plan -----------------------------------------------------------------------------------------
    if m.get("model") != b["model"]:
        errs.append("manifest model != pinned model")
    if b.get("plan_id") is not None and m.get("plan_id") != b["plan_id"]:
        errs.append("manifest plan_id != pinned plan_id")
    instr = b.get("arm_instructions") or {}
    # ---- attempt time window ----------------------------------------------------------------------------------
    lo = hi = None
    try:
        lo, hi = _ts(attempt["run_started_at"]), _ts(artifact["created_at"])
    except (KeyError, TypeError, ValueError):
        errs.append("attempt/artifact times unavailable: per-request time window cannot be audited")
    for i, r in enumerate(reqs):
        tag = "request %s" % (r.get("request_id") or "[%d]" % i)
        if r.get("model") != b["model"]:
            errs.append("%s: record model != pinned model" % tag)
        if lo is not None:
            try:
                st, ct = _ts(r.get("started_at")), _ts(r.get("completed_at"))
                if not lo <= st <= ct <= hi:
                    errs.append("%s: started/completed outside attempt window [run_started_at, artifact created_at]" % tag)
            except (TypeError, ValueError):
                errs.append("%s: times unreadable" % tag)
        raw = files.get(r.get("request_path"))
        try:
            body = json.loads(raw) if raw is not None else None
        except ValueError:
            body = None
        if not isinstance(body, dict):
            errs.append("%s: request body missing or not a JSON object (model cannot be audited)" % tag); continue
        if body.get("model") != b["model"]:
            errs.append("%s: request body model != pinned model" % tag)
        if body.get("model") != r.get("model"):
            errs.append("%s: request body model != record model" % tag)
        if b.get("max_tokens") is not None and not (type(body.get("max_tokens")) is int and body["max_tokens"] <= b["max_tokens"]):
            errs.append("%s: request body max_tokens missing or > pinned max_tokens" % tag)
        need = instr.get(r.get("arm"))
        if need:
            msgs = body.get("messages") if isinstance(body.get("messages"), list) else []
            text = "\n".join(str(x.get("content", "")) for x in msgs if isinstance(x, dict))
            if need not in text:
                errs.append("%s: request body lacks the pinned instruction for arm %s (plan mismatch)" % (tag, r.get("arm")))
    return dict(out, budget_ok=not errs, budget_errors=errs, request_total=n_req, questions=qids)
