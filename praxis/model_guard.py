"""Free-model allowlist and fail-closed outbound transport guard for Praxis.

Background (run 49037472169): the log line
  "Warning: Model openrouter/openai/gpt-4.1-mini does not support cost tracking."
is an import-time side effect of "from forecasting_tools import MetaculusClient"
(praxis/run_experiment.py:10) in forecasting-tools 0.3.5:
forecasting_tools/__init__.py:132 -> forecast_bots/official_bots/gpt_4_1_optimized_bot.py:7
-> template_bot_2025_fall.py:34 -> helpers/structure_output.py:12
(module-level DEFAULT_STRUCTURE_OUTPUT_MODEL = GeneralLlm("openrouter/openai/gpt-4.1-mini"))
-> ai_models/general_llm.py:247 -> ai_models/model_tracker.py:34.
Object construction sends no request, but nothing stopped a later call. This module
blocks non-allowlisted model requests *before* any network I/O:

* assert_model_allowed - explicit allowlist check (used by run_experiment.run_arm).
* static_model_literals / audit_source - AST scan of runner source for model IDs.
* transport_guard - context manager that patches urllib, requests and httpx send paths
  plus socket.getaddrinfo. Unknown hosts are refused; model-API hosts are reachable
  only through a wrapper that has inspected the JSON payload and approved its model.
  A client that bypasses the wrappers (e.g. aiohttp inside litellm) is refused at DNS.
  The DNS refusal is a best-effort tripwire, not a hard network isolation: code that uses
  an already-resolved IP, a raw socket or a C extension is not stopped by it. Redirects of
  model requests are refused outright; every hop of other requests is re-checked at the
  transport boundary (requests HTTPAdapter.send, httpx Client/AsyncClient._send_single_request).

Stdlib only; importing this module performs no network I/O.
"""
import ast
import contextlib
import contextvars
import json
import socket
from pathlib import Path
from urllib.parse import urlsplit

FREE_MODEL_ALLOWLIST = frozenset({"nvidia/nemotron-3.5-lightning:free"})
# Paid models are refused unless a caller passes paid_allowlist explicitly (default empty everywhere). Only the paid
# variant of the same weights is listed, for freeze-batch-001 under the user's 2026-12-14 budget (<= US$3/month; see
# praxis/run_freeze_llm.py cost cap and GROK-018). run_experiment.py never passes it.
PAID_MODEL_ALLOWLIST = frozenset({"nvidia/nemotron-3.5-lightning"})
MODEL_API_HOSTS = frozenset({"openrouter.ai"})
MODEL_API_PATH = "/api/v1/chat/completions"  # the only model endpoint; method must be POST, scheme https
FALLBACK_PAYLOAD_KEYS = frozenset({"models", "route"})  # OpenRouter model-fallback / routing controls
DATA_HOSTS = frozenset({"www.metaculus.com", "metaculus.com", "api.keenable.ai"})
GUARDED_SOURCES = ("praxis/run_experiment.py",)
_approved_model_host = contextvars.ContextVar("praxis_approved_model_host", default=None)


class PaidModelBlocked(RuntimeError):
    """Raised before network I/O when a request could reach a non-allowlisted model."""


def assert_model_allowed(model, allowlist=FREE_MODEL_ALLOWLIST, paid_allowlist=frozenset()):
    if isinstance(model, str) and model in paid_allowlist and model in PAID_MODEL_ALLOWLIST:
        return model
    if not isinstance(model, str) or model not in allowlist:
        raise PaidModelBlocked("Model not in FREE_MODEL_ALLOWLIST: %r" % (model,))
    if not model.endswith(":free"):
        raise PaidModelBlocked("Allowlisted model must be an explicit :free variant: %r" % (model,))
    return model


PROVIDERS = frozenset({"openai", "anthropic", "google", "meta-llama", "mistralai", "nvidia", "openrouter",
                       "deepseek", "qwen", "x-ai", "perplexity", "cohere", "moonshotai", "z-ai"})


def looks_like_model_id(text):
    if not isinstance(text, str) or " " in text or "://" in text or text.count("/") not in (1, 2):
        return False
    return text.split("/")[0] in PROVIDERS


def static_model_literals(source):
    """All string constants in *source* that look like provider/model IDs."""
    return sorted({n.value for n in ast.walk(ast.parse(source))
                   if isinstance(n, ast.Constant) and looks_like_model_id(n.value)})


def audit_source(paths=GUARDED_SOURCES, root=None, allowlist=FREE_MODEL_ALLOWLIST):
    root = Path(root) if root else Path(__file__).resolve().parent.parent
    report = {}
    for p in paths:
        found = static_model_literals((root / p).read_text(encoding="utf-8"))
        report[p] = {"model_literals": found, "unauthorized": [m for m in found if m not in allowlist]}
    return report


def _host(url):
    return (urlsplit(url).hostname or "").lower().rstrip(".")


def _payload_obj(body):
    if isinstance(body, (bytes, bytearray)):
        body = bytes(body).decode("utf-8", "replace")
    if not isinstance(body, str):
        return None
    try:
        data = json.loads(body)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _payload_model(body):
    if isinstance(body, (bytes, bytearray)):
        body = bytes(body).decode("utf-8", "replace")
    if not isinstance(body, str):
        return None
    try:
        data = json.loads(body)
    except ValueError:
        return None
    return data.get("model") if isinstance(data, dict) else None


def check_outbound(url, body, allowlist=FREE_MODEL_ALLOWLIST, data_hosts=DATA_HOSTS, method=None,
                   paid_allowlist=frozenset()):
    """Decide one outbound HTTP request. Returns the host or raises PaidModelBlocked.
    Model API: https only, exact endpoint path, POST (method=None means unknown and is refused),
    a single allowlisted 'model' and no fallback/routing keys ('models', 'route')."""
    parts = urlsplit(url)
    host = _host(url)
    if parts.scheme != "https" and (host in MODEL_API_HOSTS or host in data_hosts):
        raise PaidModelBlocked("Non-HTTPS request refused: %r" % (parts.scheme,))
    if host in MODEL_API_HOSTS:
        if parts.path != MODEL_API_PATH or parts.query or parts.port not in (None, 443):
            raise PaidModelBlocked("Model API endpoint not allowed: %r" % (parts.path,))
        if (method or "").upper() != "POST":
            raise PaidModelBlocked("Model API method must be POST, got %r" % (method,))
        obj = _payload_obj(body)
        if obj is None:
            raise PaidModelBlocked("Model API payload is not a JSON object")
        if FALLBACK_PAYLOAD_KEYS & set(obj):
            raise PaidModelBlocked("Model fallback/routing keys refused: %s" % sorted(FALLBACK_PAYLOAD_KEYS & set(obj)))
        assert_model_allowed(obj.get("model"), allowlist, paid_allowlist)
        return host
    if host in data_hosts:
        return host
    raise PaidModelBlocked("Outbound host not allowlisted: %r" % (host,))


@contextlib.contextmanager
def transport_guard(allowlist=FREE_MODEL_ALLOWLIST, data_hosts=DATA_HOSTS, paid_allowlist=frozenset()):
    """Fail-closed guard for every outbound request made inside the block."""
    import urllib.request as ur
    patches = []

    def patch(obj, name, wrapper):
        original = getattr(obj, name)
        patches.append((obj, name, original))
        setattr(obj, name, wrapper(original))

    def approve(url, body, method=None):
        host = check_outbound(url, body, allowlist, data_hosts, method, paid_allowlist)
        return _approved_model_host.set(host if host in MODEL_API_HOSTS else None)

    def wrap_urllib(original):
        def open(self, fullurl, data=None, *args, **kwargs):
            url = fullurl if isinstance(fullurl, str) else fullurl.full_url
            body = data if data is not None or isinstance(fullurl, str) else fullurl.data
            method = "POST" if body is not None and isinstance(fullurl, str) else \
                (fullurl.get_method() if not isinstance(fullurl, str) else "GET")
            if not isinstance(fullurl, str) and data is not None:
                method = "POST" if fullurl.get_method() == "GET" else fullurl.get_method()
            token = approve(url, body, method)
            try:
                return original(self, fullurl, data, *args, **kwargs)
            finally:
                _approved_model_host.reset(token)
        return open

    def wrap_sync(original):
        def send(self, request, *args, **kwargs):
            body = getattr(request, "body", None)
            if body is None:
                try:
                    body = request.content
                except Exception:
                    body = None
            token = approve(str(request.url), body, request.method)
            try:
                return original(self, request, *args, **kwargs)
            finally:
                _approved_model_host.reset(token)
        return send

    def wrap_async(original):
        async def send(self, request, *args, **kwargs):
            token = approve(str(request.url), request.content, request.method)
            try:
                return await original(self, request, *args, **kwargs)
            finally:
                _approved_model_host.reset(token)
        return send

    REDIRECT_CODES = (301, 302, 303, 307, 308)

    def refuse_model_redirect(host, status, url):
        if host in MODEL_API_HOSTS and status in REDIRECT_CODES:
            raise PaidModelBlocked("Redirect from model API refused (%s from %s)" % (status, url))

    def wrap_adapter(original):
        def send(self, request, *args, **kwargs):
            token = approve(str(request.url), request.body, request.method)
            try:
                resp = original(self, request, *args, **kwargs)
                refuse_model_redirect(_host(str(request.url)), getattr(resp, "status_code", None), request.url)
                return resp
            finally:
                _approved_model_host.reset(token)
        return send

    def wrap_single_sync(original):
        def send(self, request, *args, **kwargs):
            token = approve(str(request.url), request.content if hasattr(request, "_content") else None, request.method)
            try:
                resp = original(self, request, *args, **kwargs)
                refuse_model_redirect(_host(str(request.url)), resp.status_code, request.url)
                return resp
            finally:
                _approved_model_host.reset(token)
        return send

    def wrap_single_async(original):
        async def send(self, request, *args, **kwargs):
            token = approve(str(request.url), request.content if hasattr(request, "_content") else None, request.method)
            try:
                resp = await original(self, request, *args, **kwargs)
                refuse_model_redirect(_host(str(request.url)), resp.status_code, request.url)
                return resp
            finally:
                _approved_model_host.reset(token)
        return send

    def wrap_dns(original):
        def getaddrinfo(host, *args, **kwargs):
            name = (host.decode() if isinstance(host, bytes) else str(host or "")).lower().rstrip(".")
            if name in data_hosts or (name in MODEL_API_HOSTS and _approved_model_host.get() == name):
                return original(host, *args, **kwargs)
            raise PaidModelBlocked("DNS for non-allowlisted or unapproved host refused: %r" % (name,))
        return getaddrinfo

    def wrap_redirect(original):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if _host(newurl) != _host(req.full_url) or urlsplit(newurl).scheme != "https":
                raise PaidModelBlocked("Cross-host or non-HTTPS redirect refused: %r -> %r" % (_host(req.full_url), _host(newurl)))
            return original(self, req, fp, code, msg, headers, newurl)
        return redirect_request

    try:
        patch(ur.HTTPRedirectHandler, "redirect_request", wrap_redirect)
        patch(ur.OpenerDirector, "open", wrap_urllib)
        patch(socket, "getaddrinfo", wrap_dns)
        with contextlib.suppress(ImportError):
            import requests
            patch(requests.Session, "send", wrap_sync)
            from requests.adapters import HTTPAdapter
            patch(HTTPAdapter, "send", wrap_adapter)  # also sees every redirect hop
        with contextlib.suppress(ImportError):
            import httpx
            patch(httpx.Client, "send", wrap_sync)
            patch(httpx.AsyncClient, "send", wrap_async)
            patch(httpx.Client, "_send_single_request", wrap_single_sync)  # redirect hops bypass Client.send
            patch(httpx.AsyncClient, "_send_single_request", wrap_single_async)
        yield
    finally:
        for obj, name, original in reversed(patches):
            setattr(obj, name, original)


def instantiated_models():
    """Model objects forecasting_tools has constructed so far (construction is not a request)."""
    try:
        from forecasting_tools.ai_models.model_tracker import ModelTracker
    except ImportError:
        return None
    return sorted(ModelTracker._model_trackers)


def main(argv=None):
    import argparse
    p = argparse.ArgumentParser(description="Praxis free-model guard audit (offline)")
    p.add_argument("--import-audit", action="store_true",
                   help="import forecasting_tools (needs the uv env) and list constructed model objects")
    args = p.parse_args(argv)
    out = {"allowlist": sorted(FREE_MODEL_ALLOWLIST), "static_audit": audit_source()}
    if args.import_audit:
        import forecasting_tools  # noqa: F401  (import side effects are what is audited)
        out["instantiated_not_requested"] = [m for m in (instantiated_models() or []) if m not in FREE_MODEL_ALLOWLIST]
    out["ok"] = not any(v["unauthorized"] for v in out["static_audit"].values())
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
