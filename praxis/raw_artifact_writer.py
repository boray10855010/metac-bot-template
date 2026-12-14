"""Runner-side recorder for the run-bound raw artifact (GPT-011 offline part; validator: praxis/raw_artifact.py).

Stdlib only. Nothing here opens a socket by itself: the caller passes the transport (urllib.request.urlopen in a
future runner, a fake in tests). praxis/run_experiment.py and every workflow are NOT changed by this module; wiring it
in (and adding an upload-artifact step) still needs the user's approval. Output is exploratory engineering evidence.

Rules (agreed in GPT-011 / GROK-013):
  * every request is counted when it is RESERVED, i.e. before any network I/O - successes, HTTP errors, timeouts and
    transport exceptions all use up one of the max_requests slots;
  * once max_requests (default 4, praxis/README.md) is reached, the next reserve() raises RequestBudgetExceeded and the
    transport is never called; a new question beyond max_questions is refused the same way;
  * there is no retry anywhere in this module (the four-request cap includes failures; GPT-011 "不增加重試");
  * only the request BODY (JSON object) and the raw response BODY bytes are stored - never headers, never the API key;
    a body containing a forbidden header/token key is refused before it is sent;
  * write() runs validate_raw_artifact + audit_budget (secret scan, forbidden keys, caps, request-body model) on the
    finished artifact with a local pre-upload window and refuses to write anything if either check fails.
"""
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

from praxis import raw_artifact as ra


class RequestBudgetExceeded(RuntimeError):
    """Raised BEFORE the transport is called; the refused request is not sent and not recorded."""


class UnsafeArtifact(RuntimeError):
    """Pre-upload self-check failed; nothing was written. Messages carry pattern names only, never matched text."""


def _now():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class RawArtifactRecorder:
    def __init__(self, *, run_id, run_attempt, head_sha, model, max_requests=4, max_questions=2,
                 question_ids=None, arms=None, max_tokens=None, plan_id=None, clock=_now):
        if type(max_requests) is not int or max_requests < 1 or type(max_questions) is not int or max_questions < 1:
            raise ValueError("max_requests/max_questions must be positive ints pinned before the run")
        if type(run_attempt) is not int:
            raise ValueError("run_attempt must be an int ($GITHUB_RUN_ATTEMPT)")
        self.run_id, self.run_attempt, self.head_sha, self.model = str(run_id), run_attempt, head_sha, model
        self.budget = {"model": model, "max_requests": max_requests, "max_questions": max_questions}
        for k, v in (("question_ids", question_ids), ("arms", arms), ("max_tokens", max_tokens), ("plan_id", plan_id)):
            if v is not None:
                self.budget[k] = list(v) if k in ("question_ids", "arms") else v
        self.plan_id, self.clock = plan_id, clock
        self.started_at = clock()
        self.requests, self.files, self.reserved, self.questions = [], {}, 0, []

    @classmethod
    def from_github_env(cls, model, env=None, **kw):
        """Bind to the current Actions run ($GITHUB_RUN_ID / $GITHUB_RUN_ATTEMPT / $GITHUB_SHA); no network."""
        env = os.environ if env is None else env
        return cls(run_id=env["GITHUB_RUN_ID"], run_attempt=int(env["GITHUB_RUN_ATTEMPT"]), head_sha=env["GITHUB_SHA"],
                   model=model, **kw)

    # ---- counting -------------------------------------------------------------------------------------------------
    def reserve(self, question_id, arm):
        """Take one request slot or raise RequestBudgetExceeded. Call BEFORE any network I/O."""
        q = str(question_id)
        if self.reserved >= self.budget["max_requests"]:
            raise RequestBudgetExceeded("request %d refused: max_requests=%d already used (failures count)"
                                        % (self.reserved + 1, self.budget["max_requests"]))
        if q not in self.questions and len(self.questions) >= self.budget["max_questions"]:
            raise RequestBudgetExceeded("question %s refused: max_questions=%d" % (q, self.budget["max_questions"]))
        if "question_ids" in self.budget and q not in {str(x) for x in self.budget["question_ids"]}:
            raise RequestBudgetExceeded("question %s not in pinned question_ids" % q)
        if "arms" in self.budget and arm not in self.budget["arms"]:
            raise RequestBudgetExceeded("arm %s not in pinned arms" % arm)
        if q not in self.questions:
            self.questions.append(q)
        self.reserved += 1
        return "r%02d" % (self.reserved - 1)

    # ---- one request ------------------------------------------------------------------------------------------------
    def call(self, question_id, arm, body, transport):
        """Send ONE request (no retry). transport(body_bytes) -> (http_status:int, response_bytes).

        Transport exceptions are recorded as failures (an exception carrying .code/.read(), like urllib HTTPError,
        keeps its status and body; anything else is http_status 0) and then re-raised. Returns response bytes on 200.
        """
        if not isinstance(body, dict):
            raise ValueError("request body must be a JSON object")
        bad = ra._forbidden(body)
        if bad or ra.secret_findings("request body", json.dumps(body)):
            raise UnsafeArtifact("request body carries header/token-like content; not sent")
        if body.get("model") != self.model:
            raise RequestBudgetExceeded("request body model != pinned model; not sent")
        data = json.dumps(body, ensure_ascii=False, sort_keys=True).encode()
        rid = self.reserve(question_id, arm)  # counted from here on, whatever happens next
        started, status, resp, error, exc = self.clock(), 0, b"", None, None
        try:
            status, resp = transport(data)
        except Exception as e:  # recorded, then re-raised: a failure still used a slot
            exc = e
            status = e.code if type(getattr(e, "code", None)) is int else 0
            try:
                resp = e.read() if hasattr(e, "read") else b""
            except Exception:
                resp = b""
            error = "%s: %s" % (type(e).__name__, str(e)[:200])
        completed = self.clock()
        if not isinstance(resp, (bytes, bytearray)):
            resp = json.dumps(resp).encode() if resp is not None else b""
        if not resp:
            resp = json.dumps({"error": {"code": status, "message": "no response body"}}).encode()
        rp, sp = "raw/%s.request.json" % rid, "raw/%s.response.json" % rid
        self.files[rp], self.files[sp] = data, bytes(resp)
        rec = {"request_id": rid, "question_id": str(question_id), "arm": arm, "model": self.model,
               "http_status": int(status), "started_at": started, "completed_at": completed,
               "request_path": rp, "response_path": sp}
        if status == 200 and exc is None:
            try:
                parsed = json.loads(resp)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                rec["provider_response_id"] = parsed.get("id")
                rec["usage"] = parsed.get("usage")
        else:
            rec["error"] = error or "HTTP %s" % status
        self.requests.append(rec)
        if exc is not None:
            raise exc
        return bytes(resp)

    def urlopen(self, question_id, arm, real_urlopen):
        """Adapter for runner.run_arm: returns a urlopen-compatible callable for ONE (question, arm) slot.

        The Request's headers (Authorization) are never read or stored; only Request.data (the JSON body) is.
        """
        import io

        def opener(request, timeout=None):
            body = json.loads(request.data)

            def transport(data):
                with real_urlopen(request, timeout=timeout) as response:
                    return getattr(response, "status", 200) or 200, response.read()
            raw = self.call(question_id, arm, body, transport)
            return _Resp(io.BytesIO(raw))
        return opener

    # ---- artifact -----------------------------------------------------------------------------------------------
    def manifest(self):
        reqs = list(self.requests)
        ok = sum(1 for r in reqs if r["http_status"] == 200 and "error" not in r)
        m = {"schema": ra.SCHEMA, "repo": ra.TRUSTED_REPO, "run_id": self.run_id, "run_attempt": self.run_attempt,
             "head_sha": self.head_sha, "model": self.model, "request_count": len(reqs), "success_count": ok,
             "failure_count": len(reqs) - ok, "requests": reqs,
             "files": {p: hashlib.sha256(b).hexdigest() for p, b in sorted(self.files.items())}}
        if self.plan_id is not None:
            m["plan_id"] = self.plan_id
        return m

    def preflight(self):
        """Full validator + budget audit against a LOCAL window [recorder start, now]. Not evidence; a gate only."""
        now = self.clock()
        expected = {"repo": ra.TRUSTED_REPO, "run_id": self.run_id, "run_attempt": self.run_attempt, "head_sha": self.head_sha}
        artifact = {"name": ra.artifact_name(self.run_id, self.run_attempt), "created_at": now,
                    "workflow_run": {"id": self.run_id, "head_sha": self.head_sha}}
        attempt = {"run_attempt": self.run_attempt, "status": "completed", "conclusion": "success",
                   "head_sha": self.head_sha, "run_started_at": self.started_at, "updated_at": now}
        rep = ra.validate_raw_artifact(self.manifest(), dict(self.files), expected, artifact, attempt, budget=self.budget)
        return dict(rep, preflight_note="local pre-upload window, synthetic attempt object; not provenance evidence")

    def write(self, out_dir):
        """Write raw_manifest.json + raw/* only if preflight passes; returns (manifest_sha256, report)."""
        rep = self.preflight()
        if not rep["ok"]:
            raise UnsafeArtifact("pre-upload check failed; nothing written: %s" % "; ".join(rep["errors"] + rep["budget_errors"]))
        out = Path(out_dir)
        (out / "raw").mkdir(parents=True, exist_ok=True)
        for p, b in self.files.items():
            (out / p).write_bytes(b)
        text = json.dumps(self.manifest(), ensure_ascii=False, sort_keys=True, indent=1).encode()
        (out / "raw_manifest.json").write_bytes(text)
        return hashlib.sha256(text).hexdigest(), rep


class _Resp:
    def __init__(self, fp):
        self.fp = fp

    def read(self, *a):
        return self.fp.read(*a)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False
