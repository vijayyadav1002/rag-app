"""
Checks for the Copilot provider in llm.py. Run from src/: python test_copilot_provider.py

No real Copilot, no network, no real token. Two layers:
- unit tests patch urllib.request.urlopen (token exchange, cache, lock,
  /models filtering, 401/403/429) and the clock (expiry);
- gateway tests start a throwaway local HTTP server that plays both the token
  endpoint and api.githubcopilot.com, and drive the real openai SDK through
  complete() / stream() (headers, streaming, cancel, 429, 401).
  They are skipped when the openai package is not installed.
"""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import sys
import os
import tempfile
import threading
import time
import unittest
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import llm

try:
    import openai  # noqa: F401

    HAVE_OPENAI = True
except ImportError:
    HAVE_OPENAI = False

NOW = 1_800_000_000.0
PAT = "test-pat-not-real"


class FakeResponse:
    def __init__(self, body: dict) -> None:
        self._raw = json.dumps(body).encode()

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(code: int, headers: dict | None = None) -> urllib.error.HTTPError:
    msg = urllib.error.HTTPError("http://x", code, "err", headers or {}, None)  # type: ignore[arg-type]
    return msg


MODELS = {
    "data": [
        {"id": "text-embedding-3-small", "capabilities": {"type": "embeddings"}},
        {"id": "gpt-6-luna", "capabilities": {"type": "chat"}},
        {"id": "no-caps"},
        {"id": "claude-sonnet-4.5", "capabilities": {"type": "chat"}},
    ]
}


class CopilotTestCase(unittest.TestCase):
    def setUp(self) -> None:
        llm._COPILOT_SESSIONS.clear()
        llm._COPILOT_DIRECT.clear()
        llm._COPILOT_CATALOG.clear()
        env = {
            "LLM_PROVIDER": "copilot",
            "GH_TOKEN": PAT,
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("LLM_MODEL", "LLM_BASE_URL", "COPILOT_INTEGRATION_ID", "COPILOT_TOKEN", "LLM_API_KEY"):
            os.environ.pop(name, None)
        clock = mock.patch.object(llm.time, "time", lambda: self.now)
        self.now = NOW
        clock.start()
        self.addCleanup(clock.stop)


class TokenExchangeTests(CopilotTestCase):
    def fake_urlopen(self, calls: list, expires_in: float = 1800):
        def urlopen(request, timeout=None):
            calls.append(request)
            if request.full_url == llm.COPILOT_TOKEN_URL:
                n = sum(1 for r in calls if r.full_url == llm.COPILOT_TOKEN_URL)
                return FakeResponse({"token": f"session-{n}", "expires_at": self.now + expires_in})
            if request.full_url.endswith("/models"):
                return FakeResponse(MODELS)
            raise AssertionError(request.full_url)

        return urlopen

    def exchanges(self, calls: list) -> int:
        return sum(1 for r in calls if r.full_url == llm.COPILOT_TOKEN_URL)

    def test_exchange_sends_bearer_and_api_version(self) -> None:
        calls: list = []
        with mock.patch("urllib.request.urlopen", self.fake_urlopen(calls)):
            token, expires_at = llm._copilot_exchange(PAT)
        self.assertEqual(token, "session-1")
        self.assertEqual(expires_at, NOW + 1800)
        req = calls[0]
        self.assertEqual(req.get_header("Authorization"), f"Bearer {PAT}")
        self.assertEqual(req.get_header("X-github-api-version"), "2022-11-28")

    def test_second_call_within_ttl_makes_zero_exchange_requests(self) -> None:
        calls: list = []
        with mock.patch("urllib.request.urlopen", self.fake_urlopen(calls)):
            first = llm._copilot_session(PAT)
            self.now += 600
            second = llm._copilot_session(PAT)
        self.assertEqual(first, second)
        self.assertEqual(self.exchanges(calls), 1)

    def test_refreshes_inside_the_five_minute_margin(self) -> None:
        calls: list = []
        with mock.patch("urllib.request.urlopen", self.fake_urlopen(calls)):
            llm._copilot_session(PAT)
            self.now += 1800 - 301  # 301 s left: still cached
            self.assertEqual(llm._copilot_session(PAT), "session-1")
            self.now += 2  # 299 s left: inside the margin
            self.assertEqual(llm._copilot_session(PAT), "session-2")
        self.assertEqual(self.exchanges(calls), 2)

    def test_expired_cache_entry_is_re_exchanged(self) -> None:
        calls: list = []
        llm._COPILOT_SESSIONS[PAT] = ("stale", self.now - 10)
        with mock.patch("urllib.request.urlopen", self.fake_urlopen(calls)):
            self.assertEqual(llm._copilot_session(PAT), "session-1")
        self.assertEqual(self.exchanges(calls), 1)

    def test_lock_collapses_concurrent_callers_to_one_exchange(self) -> None:
        calls: list = []
        gate = threading.Event()
        inner = self.fake_urlopen(calls)

        def slow(request, timeout=None):
            gate.wait(2)  # hold the exchange open so every thread piles up
            return inner(request, timeout)

        with mock.patch("urllib.request.urlopen", slow), ThreadPoolExecutor(20) as pool:
            futures = [pool.submit(llm._copilot_session, PAT) for _ in range(20)]
            gate.set()
            tokens = {f.result(timeout=10) for f in futures}
        self.assertEqual(tokens, {"session-1"})
        self.assertEqual(self.exchanges(calls), 1)

    def test_401_and_403_name_the_copilot_scope(self) -> None:
        for code in (401, 403):
            llm._COPILOT_SESSIONS.clear()
            with self.subTest(code=code), mock.patch(
                "urllib.request.urlopen", side_effect=http_error(code)
            ):
                with self.assertRaises(llm.LLMConfigError) as ctx:
                    llm._copilot_session(PAT)
                self.assertIn("`copilot` scope", str(ctx.exception))
                self.assertIn(str(code), str(ctx.exception))
                self.assertNotIn(PAT, str(ctx.exception))

    def test_exchange_failure_is_not_retried(self) -> None:
        urlopen = mock.Mock(side_effect=http_error(401))
        with mock.patch("urllib.request.urlopen", urlopen):
            with self.assertRaises(llm.LLMConfigError):
                llm._copilot_session(PAT)
        self.assertEqual(urlopen.call_count, 1)

    def test_429_on_exchange_gives_reset_message(self) -> None:
        reset = str(int(self.now + 600))
        with mock.patch("urllib.request.urlopen", side_effect=http_error(429, {"x-ratelimit-reset": reset})):
            with self.assertRaises(llm.LLMRateLimitError) as ctx:
                llm._copilot_session(PAT)
        self.assertIn("quota resets at", str(ctx.exception))
        self.assertIn("in 10 min", str(ctx.exception))

    def test_exchange_403_uses_the_github_token_on_the_account_host(self) -> None:
        calls: list[str] = []

        def urlopen(request, timeout=None):
            calls.append(request.full_url)
            if request.full_url == llm.COPILOT_TOKEN_URL:
                raise http_error(403)
            if request.full_url == llm.COPILOT_USER_URL:
                return FakeResponse({
                    "copilot_plan": "individual",
                    "endpoints": {"api": "https://api.individual.githubcopilot.com"},
                })
            if request.full_url == "https://api.individual.githubcopilot.com/models":
                self.assertEqual(request.get_header("Authorization"), f"Bearer {PAT}")
                return FakeResponse(MODELS)
            raise AssertionError(request.full_url)

        err = io.StringIO()
        settings = llm.Settings("copilot", "copilot", "gpt-6-luna", PAT, "https://api.githubcopilot.com")
        with mock.patch("urllib.request.urlopen", urlopen), contextlib.redirect_stderr(err):
            bearer, base = llm._copilot_bearer(settings)
            again, again_base = llm._copilot_bearer(settings)
            integration, ids = llm._copilot_resolve(settings)
        self.assertEqual(bearer, PAT)
        self.assertEqual(again, PAT)
        self.assertEqual(base, "https://api.individual.githubcopilot.com")
        self.assertEqual(again_base, base)
        self.assertEqual(integration, "vscode-chat")
        self.assertEqual(ids, ["gpt-6-luna", "claude-sonnet-4.5"])
        self.assertEqual(calls.count(llm.COPILOT_TOKEN_URL), 1)
        self.assertEqual(calls.count(llm.COPILOT_USER_URL), 1)
        self.assertIn("using the GitHub token directly", err.getvalue())
        self.assertNotIn(PAT, err.getvalue())
        if HAVE_OPENAI:
            client = llm._copilot_client(settings)
            self.assertEqual(client.api_key, PAT)
            self.assertIn("api.individual.githubcopilot.com", str(client.base_url))

    def test_classic_pat_names_the_token_type_and_does_not_call_the_model_host(self) -> None:
        token = "ghp_not-a-real-token"
        calls: list[str] = []

        def urlopen(request, timeout=None):
            calls.append(request.full_url)
            if request.full_url == llm.COPILOT_TOKEN_URL:
                raise http_error(404)
            raise AssertionError(request.full_url)

        settings = llm.Settings("copilot", "copilot", "m", token, "https://api.githubcopilot.com")
        with mock.patch("urllib.request.urlopen", urlopen):
            with self.assertRaises(llm.LLMConfigError) as ctx:
                llm._copilot_bearer(settings)
        self.assertIn("ghp_", str(ctx.exception))
        self.assertNotIn(token, str(ctx.exception))
        self.assertEqual(calls, [llm.COPILOT_TOKEN_URL])


class QuotaMessageTests(CopilotTestCase):
    def test_epoch_seconds(self) -> None:
        text = llm._copilot_reset_text({"x-ratelimit-reset": str(int(NOW + 125))})
        self.assertRegex(text, r"quota resets at \d{4}-\d\d-\d\d \d\d:\d\d UTC \(in 3 min\)")

    def test_relative_seconds(self) -> None:
        self.assertIn("in 2 min", llm._copilot_reset_text({"x-ratelimit-reset": "90"}))

    def test_epoch_milliseconds(self) -> None:
        self.assertIn("in 1 min", llm._copilot_reset_text({"x-ratelimit-reset": str(int((NOW + 30) * 1000))}))

    def test_iso_timestamp(self) -> None:
        self.assertIn("2027-01-15 08:00 UTC", llm._copilot_reset_text({"x-ratelimit-reset": "2027-01-15T08:00:00Z"}))

    def test_retry_after_fallback(self) -> None:
        self.assertIn("in 1 min", llm._copilot_reset_text({"retry-after": "30"}))

    def test_missing_header_still_explains_quota(self) -> None:
        msg = str(llm._copilot_rate_limit_error({}))
        self.assertIn("did not say when", msg)
        self.assertIn("GitHub AI Credits", msg)


class ModelDiscoveryTests(CopilotTestCase):
    def fake(self, calls: list, reject_ids: tuple[str, ...] = (), models: dict | None = None):
        def urlopen(request, timeout=None):
            calls.append(request)
            if request.full_url == llm.COPILOT_TOKEN_URL:
                return FakeResponse({"token": "session", "expires_at": self.now + 1800})
            integration = request.get_header("Copilot-integration-id")
            if integration in reject_ids:
                raise http_error(400)
            return FakeResponse(MODELS if models is None else models)

        return urlopen

    def test_only_chat_capable_models_are_kept(self) -> None:
        self.assertEqual(llm._copilot_chat_ids(MODELS), ["gpt-6-luna", "claude-sonnet-4.5"])

    def test_responses_only_models_are_left_out_of_chat_ids(self) -> None:
        payload = {"data": [
            {"id": "gpt-6-luna", "capabilities": {"type": "chat"}, "supported_endpoints": ["/responses"]},
            {"id": "gpt-4o", "capabilities": {"type": "chat"}},
            {"id": "kimi", "capabilities": {"type": "chat"}, "supported_endpoints": ["/chat/completions", "/v1/messages"]},
            {"id": "embed", "capabilities": {"type": "embeddings"}, "supported_endpoints": ["/embeddings"]},
        ]}
        self.assertEqual(llm._copilot_chat_ids(payload), ["gpt-4o", "kimi"])

    def test_unset_llm_model_auto_selects_first_chat_model(self) -> None:
        calls: list = []
        err = io.StringIO()
        with mock.patch("urllib.request.urlopen", self.fake(calls)), contextlib.redirect_stderr(err):
            s = llm.load_settings()
            again = llm.load_settings()  # catalog cached: no second /models
        self.assertEqual((s.provider, s.driver, s.model), ("copilot", "copilot", "gpt-6-luna"))
        self.assertEqual(again.model, "gpt-6-luna")
        self.assertEqual(sum(1 for r in calls if r.full_url.endswith("/models")), 1)
        self.assertEqual(s.base_url, "https://api.githubcopilot.com")
        self.assertIn("claude-sonnet-4.5", err.getvalue())
        self.assertNotIn("text-embedding", err.getvalue())

    def test_no_chat_models_is_a_config_error(self) -> None:
        with mock.patch("urllib.request.urlopen", self.fake([], models={"data": []})):
            with self.assertRaises(llm.LLMConfigError):
                llm.load_settings()

    def test_set_llm_model_skips_discovery(self) -> None:
        os.environ["LLM_MODEL"] = "gpt-6-luna"
        urlopen = mock.Mock(side_effect=AssertionError("no network expected"))
        with mock.patch("urllib.request.urlopen", urlopen):
            self.assertEqual(llm.load_settings().model, "gpt-6-luna")

    def test_set_but_missing_model_warns_and_does_not_fail(self) -> None:
        os.environ["LLM_MODEL"] = "gpt-9-missing"
        err = io.StringIO()
        with mock.patch("urllib.request.urlopen", self.fake([])), contextlib.redirect_stderr(err):
            llm.warn_model_mismatch()
        self.assertIn("'gpt-9-missing' is not in the Copilot catalog", err.getvalue())

    def test_present_model_does_not_warn(self) -> None:
        os.environ["LLM_MODEL"] = "gpt-6-luna"
        err = io.StringIO()
        with mock.patch("urllib.request.urlopen", self.fake([])), contextlib.redirect_stderr(err):
            llm.warn_model_mismatch()
        self.assertNotIn("not in the Copilot catalog", err.getvalue())

    def test_startup_logs_ai_credit_billing(self) -> None:
        os.environ["LLM_MODEL"] = "gpt-6-luna"
        err = io.StringIO()
        with mock.patch("urllib.request.urlopen", self.fake([])), contextlib.redirect_stderr(err):
            llm.warn_model_mismatch()
        self.assertIn("GitHub AI Credits against your Copilot plan's allowance, not an API key balance", err.getvalue())

    def test_startup_reports_bad_token_when_llm_model_is_set(self) -> None:
        # LLM_MODEL set: load_settings does no network, so the startup check is
        # the first place a bad/expired token shows up. It must not be hidden.
        os.environ["LLM_MODEL"] = "gpt-6-luna"
        for where_url, where in ((llm.COPILOT_TOKEN_URL, "token exchange"), ("/models", "model discovery")):
            for code in (401, 403):
                with self.subTest(where=where, code=code):
                    llm._COPILOT_SESSIONS.clear()
                    llm._COPILOT_CATALOG.clear()
                    calls: list = []

                    def urlopen(request, timeout=None, where_url=where_url, code=code):
                        calls.append(request)
                        if request.full_url == where_url or request.full_url.endswith(where_url):
                            raise http_error(code)
                        if request.full_url == llm.COPILOT_TOKEN_URL:
                            return FakeResponse({"token": "session", "expires_at": self.now + 1800})
                        return FakeResponse(MODELS)

                    err = io.StringIO()
                    with mock.patch("urllib.request.urlopen", urlopen), contextlib.redirect_stderr(err):
                        llm.warn_model_mismatch()  # must not raise: startup still binds
                    text = err.getvalue()
                    self.assertIn(f"GitHub rejected the token for Copilot ({where}, HTTP {code})", text)
                    self.assertIn("`copilot` scope", text)
                    # No other provider. A refused exchange may also read the account record.
                    for request in calls:
                        self.assertTrue(
                            request.full_url == llm.COPILOT_TOKEN_URL
                            or request.full_url == llm.COPILOT_USER_URL
                            or request.full_url.endswith("/models"),
                            request.full_url,
                        )

    def test_models_request_carries_session_token_and_headers(self) -> None:
        calls: list = []
        with mock.patch("urllib.request.urlopen", self.fake(calls)), contextlib.redirect_stderr(io.StringIO()):
            llm.load_settings()
        req = [r for r in calls if r.full_url.endswith("/models")][0]
        self.assertEqual(req.get_header("Authorization"), "Bearer session")
        self.assertEqual(req.get_header("Copilot-integration-id"), "vscode-chat")
        self.assertEqual(req.get_header("X-github-api-version"), "2025-04-01")

    def test_default_integration_id_is_not_probed_twice(self) -> None:
        calls: list = []
        with mock.patch("urllib.request.urlopen", self.fake(calls)), contextlib.redirect_stderr(io.StringIO()):
            llm.load_settings()
        self.assertEqual(sum(1 for r in calls if r.full_url.endswith("/models")), 1)

    def test_custom_integration_id_is_used_when_accepted(self) -> None:
        os.environ["COPILOT_INTEGRATION_ID"] = "rag-app"
        with mock.patch("urllib.request.urlopen", self.fake([])), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(llm._copilot_resolve(llm.Settings("copilot", "copilot", "m", PAT, "https://api.githubcopilot.com"))[0], "rag-app")

    def test_rejected_custom_integration_id_falls_back_to_vscode_chat(self) -> None:
        os.environ["COPILOT_INTEGRATION_ID"] = "rag-app"
        calls: list = []
        err = io.StringIO()
        s = llm.Settings("copilot", "copilot", "m", PAT, "https://api.githubcopilot.com")
        with mock.patch("urllib.request.urlopen", self.fake(calls, reject_ids=("rag-app",))), contextlib.redirect_stderr(err):
            integration, ids = llm._copilot_resolve(s)
        self.assertEqual(integration, "vscode-chat")
        self.assertEqual(ids, ["gpt-6-luna", "claude-sonnet-4.5"])
        self.assertIn("falling back to 'vscode-chat'", err.getvalue())

    def test_models_401_and_403_raise_scope_error(self) -> None:
        for code in (401, 403):
            llm._COPILOT_SESSIONS.clear()
            llm._COPILOT_CATALOG.clear()

            def urlopen(request, timeout=None, code=code):
                if request.full_url == llm.COPILOT_TOKEN_URL:
                    return FakeResponse({"token": "session", "expires_at": self.now + 1800})
                raise http_error(code)

            with self.subTest(code=code), mock.patch("urllib.request.urlopen", urlopen):
                with self.assertRaises(llm.LLMConfigError) as ctx:
                    llm.load_settings()
                self.assertIn("`copilot` scope", str(ctx.exception))

    def test_unknown_provider_error_lists_copilot(self) -> None:
        os.environ["LLM_PROVIDER"] = "nope"
        with self.assertRaises(llm.LLMConfigError) as ctx:
            llm.load_settings()
        self.assertIn("copilot", str(ctx.exception))

    def test_key_env_order(self) -> None:
        os.environ["LLM_MODEL"] = "m"
        os.environ["COPILOT_TOKEN"] = "from-copilot-token"
        os.environ["LLM_API_KEY"] = "from-llm-api-key"
        self.assertEqual(llm.load_settings().api_key, PAT)  # GH_TOKEN first
        del os.environ["GH_TOKEN"]
        self.assertEqual(llm.load_settings().api_key, "from-copilot-token")

    def test_no_silent_fallback_to_another_provider(self) -> None:
        os.environ.pop("GH_TOKEN")
        os.environ["ANTHROPIC_API_KEY"] = "sk-ant-should-not-be-used"
        os.environ["OPENAI_API_KEY"] = "sk-should-not-be-used"
        os.environ["LLM_MODEL"] = "gpt-6-luna"
        with self.assertRaises(llm.LLMConfigError):
            llm.load_settings()
        # a failing exchange surfaces the error instead of routing elsewhere
        os.environ["GH_TOKEN"] = PAT
        with mock.patch("urllib.request.urlopen", side_effect=http_error(403)):
            with self.assertRaises(llm.LLMConfigError):
                llm.complete("s", "u")


# Billing frames as the Copilot gateway sends them (shape from a live capture,
# https://github.com/can1357/oh-my-pi/issues/21875). 4285520000 nano-AIU = 4.28552 AI credits.
FINAL_USAGE = {"prompt_tokens": 20928, "completion_tokens": 35, "total_tokens": 20963,
               "prompt_tokens_details": {"cached_tokens": 10936}}
ZERO_USAGE = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
              "prompt_tokens_details": {"cached_tokens": 0}}


def copilot_frame(nano: int, counts: tuple[int, int, int, int]) -> dict:
    kinds = ("input", "cache_read", "cache_write", "output")
    return {
        "token_details": [
            {"batch_size": 1000000, "cost_per_batch": 1, "model": "gemini-4-carbon", "token_count": n, "token_type": k}
            for k, n in zip(kinds, counts)
        ],
        "total_nano_aiu": nano,
    }


FINAL_FRAME = copilot_frame(4285520000, (9992, 10936, 7, 35))
PLACEHOLDER_FRAME = copilot_frame(0, (0, 0, 0, 0))


class GatewayHandler(BaseHTTPRequestHandler):
    server: "GatewayServer"

    def log_message(self, *args) -> None:
        pass

    def _json(self, code: int, body: dict, headers: dict | None = None) -> None:
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        gw = self.server
        gw.seen.append(("GET", self.path, dict(self.headers)))
        if self.path == "/copilot_internal/v2/token":
            gw.exchanges += 1
            return self._json(200, {"token": "session-abc", "expires_at": gw.clock() + 1800})
        if self.path == "/models":
            return self._json(200, MODELS)
        self._json(404, {})

    def do_POST(self) -> None:
        gw = self.server
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        gw.seen.append(("POST", self.path, dict(self.headers)))
        gw.bodies.append(body)
        if gw.chat_status == 429:
            return self._json(
                429,
                {"error": {"message": "quota"}},
                {"retry-after": gw.retry_after}
                if gw.retry_after is not None
                else {"x-ratelimit-reset": str(int(gw.clock() + 3600)), "x-should-retry": "false"},
            )
        if gw.chat_status in (401, 403):
            return self._json(gw.chat_status, {"error": {"message": "nope"}})
        if gw.chat_status == 400:
            error = gw.chat_error or {"message": "The requested model is not supported.", "code": "model_not_supported",
                                      "param": "model", "type": "invalid_request_error"}
            return self._json(400, {"error": error})
        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            for k, v in gw.extra_headers.items():
                self.send_header(k, v)
            self.end_headers()
            words = ("one ", "two ", "three")
            for i, word in enumerate(words):
                chunk: dict = {"choices": [{"index": 0, "delta": {"content": word}}]}
                last = i == len(words) - 1
                if gw.billing is not None:
                    chunk["model"] = "gemini-4-carbon"
                    chunk["choices"][0]["finish_reason"] = gw.finish if last else None
                if gw.billing == "gemini":  # zero placeholders on every chunk, real frame on the last
                    chunk["usage"] = FINAL_USAGE if last else ZERO_USAGE
                    chunk["copilot_usage"] = FINAL_FRAME if last else PLACEHOLDER_FRAME
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                self.wfile.flush()
            if gw.billing == "frame":  # trailing usage-only chunk
                tail = {"choices": [], "model": "gemini-4-carbon", "usage": FINAL_USAGE, "copilot_usage": FINAL_FRAME}
                self.wfile.write(f"data: {json.dumps(tail)}\n\n".encode())
            elif gw.billing == "tokens_only":
                tail = {"choices": [], "usage": FINAL_USAGE}
                self.wfile.write(f"data: {json.dumps(tail)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
            return
        reply: dict = {
            "id": "x", "object": "chat.completion", "created": 0, "model": body["model"],
            "choices": [{"index": 0, "finish_reason": gw.finish, "message": {"role": "assistant", "content": "hello from copilot"}}],
        }
        if gw.billing in ("frame", "gemini", "tokens_only"):
            reply["usage"] = FINAL_USAGE
        if gw.billing in ("frame", "gemini"):
            reply["copilot_usage"] = FINAL_FRAME
        self._json(200, reply, gw.extra_headers)


class GatewayServer(ThreadingHTTPServer):
    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), GatewayHandler)
        self.seen: list = []
        self.exchanges = 0
        self.chat_status = 200
        self.retry_after: str | None = None  # when set, 429 carries Retry-After and no x-should-retry
        self.chat_error: dict | None = None  # 400 body; None means model_not_supported
        self.clock = lambda: NOW
        self.bodies: list = []  # chat request bodies
        self.billing: str | None = None  # None, "frame", "gemini", or "tokens_only"
        self.finish = "stop"
        self.extra_headers: dict = {}


class GatewayCase(CopilotTestCase):
    """Starts the fake gateway and points the Copilot provider at it."""

    def setUp(self) -> None:
        super().setUp()
        self.gw = GatewayServer()
        threading.Thread(target=self.gw.serve_forever, daemon=True).start()
        self.addCleanup(self.gw.server_close)
        self.addCleanup(self.gw.shutdown)
        base = f"http://127.0.0.1:{self.gw.server_address[1]}"
        os.environ["LLM_BASE_URL"] = base
        os.environ["LLM_MODEL"] = "gpt-6-luna"
        patcher = mock.patch.object(llm, "COPILOT_TOKEN_URL", f"{base}/copilot_internal/v2/token")
        patcher.start()
        self.addCleanup(patcher.stop)

    def posts(self) -> list:
        return [s for s in self.gw.seen if s[0] == "POST"]


@unittest.skipUnless(HAVE_OPENAI, "openai package not installed")
class GatewayTests(GatewayCase):
    def test_complete_sends_session_token_and_copilot_headers(self) -> None:
        self.assertEqual(llm.complete("sys", "hi"), "hello from copilot")
        headers = {k.lower(): v for k, v in self.posts()[0][2].items()}
        self.assertEqual(headers["authorization"], "Bearer session-abc")
        self.assertEqual(headers["copilot-integration-id"], "vscode-chat")
        self.assertEqual(headers["x-github-api-version"], "2025-04-01")

    def test_session_is_exchanged_once_and_reused(self) -> None:
        llm.complete("sys", "one")
        llm.complete("sys", "two")
        self.assertEqual(self.gw.exchanges, 1)

    def test_expiry_triggers_automatic_re_exchange(self) -> None:
        llm.complete("sys", "one")
        self.now += 1700  # inside the 5 min margin of a 1800 s token
        self.gw.clock = lambda: self.now
        llm.complete("sys", "two")
        self.assertEqual(self.gw.exchanges, 2)

    def test_stream_yields_chunks(self) -> None:
        self.assertEqual(list(llm.stream("sys", "hi")), ["one ", "two ", "three"])

    def test_streaming_chat_request_sends_gateway_api_version(self) -> None:
        list(llm.stream("sys", "hi"))
        posts = self.posts()
        self.assertEqual(len(posts), 1)
        headers = {k.lower(): v for k, v in posts[0][2].items()}
        self.assertEqual(headers["x-github-api-version"], "2025-04-01")
        self.assertEqual(headers["copilot-integration-id"], "vscode-chat")

    def test_stream_honors_cancel(self) -> None:
        cancel = threading.Event()
        got = []
        for piece in llm.stream("sys", "hi", cancel):
            got.append(piece)
            cancel.set()
        self.assertEqual(got, ["one "])

    def test_gateway_429_gives_quota_message_not_sdk_traceback(self) -> None:
        self.gw.chat_status = 429
        with self.assertRaises(llm.LLMRateLimitError) as ctx:
            llm.complete("sys", "hi")
        self.assertIn("Copilot rate limit hit; quota resets at", str(ctx.exception))
        self.assertIn("in 60 min", str(ctx.exception))
        with self.assertRaises(llm.LLMRateLimitError):
            list(llm.stream("sys", "hi"))

    def test_400_model_not_supported_names_model_and_lists_models(self) -> None:
        os.environ["LLM_MODEL"] = "gpt-6-luna"
        self.gw.chat_status = 400
        for call in (lambda: llm.complete("sys", "hi"), lambda: list(llm.stream("sys", "hi"))):
            with self.subTest(call=call):
                with self.assertRaises(llm.LLMConfigError) as ctx:
                    call()
                msg = str(ctx.exception)
                self.assertIn("LLM_MODEL='gpt-6-luna'", msg)
                self.assertIn("HTTP 400", msg)
                self.assertIn("The requested model is not supported.", msg)
                self.assertIn("Chat models from /models: claude-sonnet-4.5", msg)
                self.assertNotIn("text-embedding", msg)
                listed = msg.split("Chat models from /models:")[1]
                self.assertNotIn("gpt-6-luna", listed)  # the failing model is not suggested

    def test_400_context_length_exceeded_is_plain_without_model_advice(self) -> None:
        os.environ["LLM_MODEL"] = "gpt-6-luna"
        self.gw.chat_status = 400
        self.gw.chat_error = {
            "message": "This model's maximum context length is 128000 tokens.",
            "code": "context_length_exceeded", "type": "invalid_request_error",
        }
        for call in (lambda: llm.complete("sys", "hi"), lambda: list(llm.stream("sys", "hi"))):
            with self.subTest(call=call):
                with self.assertRaises(llm.LLMConfigError) as ctx:
                    call()
                self.assertEqual(
                    str(ctx.exception),
                    "Copilot rejected the request (HTTP 400): This model's maximum context length is 128000 tokens.",
                )
                self.assertNotIn("LLM_MODEL", str(ctx.exception))
                self.assertNotIn("Chat models from /models", str(ctx.exception))

    def test_400_invalid_api_version_is_plain_without_model_advice(self) -> None:
        settings = llm.load_settings()
        err = llm._copilot_bad_request_error(Exception("bad request: error: invalid apiVersion"), settings)
        self.assertEqual(str(err), "Copilot rejected the request (HTTP 400): bad request: error: invalid apiVersion.")

    def test_400_model_error_by_message_without_code_gets_advice(self) -> None:
        os.environ["LLM_MODEL"] = "gpt-6-luna"
        settings = llm.load_settings()
        llm._COPILOT_CATALOG[(settings.base_url or "", settings.api_key, "")] = (
            "vscode-chat", ["gpt-6-luna", "claude-sonnet-4.5"],
        )
        err = llm._copilot_bad_request_error(Exception("The model `gpt-6-luna` does not exist"), settings)
        self.assertIn("LLM_MODEL='gpt-6-luna'", str(err))
        self.assertIn("Chat models from /models: claude-sonnet-4.5.", str(err))

    def test_400_model_error_drops_list_when_only_current_model_listed(self) -> None:
        os.environ["LLM_MODEL"] = "gpt-6-luna"
        settings = llm.load_settings()
        llm._COPILOT_CATALOG[(settings.base_url or "", settings.api_key, "")] = ("vscode-chat", ["gpt-6-luna"])
        exc = Exception("unsupported")
        exc.body = {"error": {"code": "model_not_found", "message": "model not found"}}
        err = llm._copilot_bad_request_error(exc, settings)
        self.assertIn("LLM_MODEL='gpt-6-luna'", str(err))
        self.assertNotIn("Chat models from /models", str(err))
        self.assertNotIn("Set LLM_MODEL", str(err))

    def test_400_uses_cached_discovery_without_another_models_request(self) -> None:
        self.gw.chat_status = 400
        with self.assertRaises(llm.LLMConfigError):
            llm.complete("sys", "hi")
        models_gets = [x for x in self.gw.seen if x[0] == "GET" and x[1] == "/models"]
        self.assertEqual(len(models_gets), 1)  # the one made while building the client

    def test_400_without_cached_list_just_names_the_model(self) -> None:
        settings = llm.load_settings()
        with mock.patch.object(llm, "_copilot_models", side_effect=llm.LLMConfigError("down")):
            err = llm._copilot_bad_request_error(Exception("bad"), settings)
        self.assertIsInstance(err, llm.LLMConfigError)
        self.assertEqual(str(err), "Copilot rejected the request (HTTP 400): bad.")
        self.assertNotIn("LLM_MODEL", str(err))

    def test_gateway_401_names_scope_and_drops_cached_session(self) -> None:
        llm.complete("sys", "warm")
        self.gw.chat_status = 401
        with self.assertRaises(llm.LLMConfigError) as ctx:
            llm.complete("sys", "hi")
        self.assertIn("`copilot` scope", str(ctx.exception))
        self.gw.chat_status = 200
        llm.complete("sys", "again")
        self.assertEqual(self.gw.exchanges, 2)  # re-exchanged after the rejection

    def test_openai_driver_client_is_untouched(self) -> None:
        s = llm.Settings("openai", "openai", "m", "k", "http://127.0.0.1:1/v1")
        client = llm._openai_client(s)
        self.assertEqual(client.api_key, "k")
        self.assertNotIn("Copilot-Integration-Id", dict(client.default_headers))



    def test_429_retry_after_is_not_retried_and_fails_fast(self) -> None:
        # No x-should-retry header: the SDK would retry by default and wait out
        # Retry-After. Copilot must make one attempt and report the quota.
        self.gw.chat_status = 429
        self.gw.retry_after = "60"

        start = time.monotonic()
        with self.assertRaises(llm.LLMRateLimitError) as ctx:
            llm.complete("sys", "hi")
        self.assertLess(time.monotonic() - start, 5)
        self.assertIn("Copilot rate limit hit; quota resets at", str(ctx.exception))
        self.assertEqual(len(self.posts()), 1)

        start = time.monotonic()
        with self.assertRaises(llm.LLMRateLimitError) as ctx:
            list(llm.stream("sys", "hi"))
        self.assertLess(time.monotonic() - start, 5)
        self.assertIn("Copilot rate limit hit; quota resets at", str(ctx.exception))
        self.assertEqual(len(self.posts()), 2)  # one more attempt, no retries


@unittest.skipUnless(HAVE_OPENAI, "openai package not installed")
class UsageTests(GatewayCase):
    """Per-request usage from the fake gateway: tokens, AI credits, and outcome."""

    def calls(self, run) -> tuple[dict | None, str]:
        err = io.StringIO()
        llm.begin_usage_scope()
        with contextlib.redirect_stderr(err):
            try:
                run()
            finally:
                usage = llm.collect_usage()
        return usage, err.getvalue()

    def only_call(self, usage: dict | None) -> dict:
        self.assertIsNotNone(usage)
        self.assertEqual(usage["provider"], "copilot")
        self.assertEqual(len(usage["calls"]), 1)
        return usage["calls"][0]

    def assert_reported(self, call: dict) -> None:
        self.assertEqual(call["credits_source"], "reported")
        self.assertEqual(call["nano_aiu"], 4285520000)
        self.assertAlmostEqual(call["credits"], 4.28552)
        self.assertEqual(call["prompt_tokens"], 20928)
        self.assertEqual(call["completion_tokens"], 35)
        self.assertEqual(call["cached_tokens"], 10936)
        self.assertEqual(call["cache_write_tokens"], 7)

    def assert_missing(self, usage: dict | None) -> None:
        call = self.only_call(usage)
        self.assertEqual(call["credits_source"], "missing")
        self.assertIsNone(call["credits"])
        self.assertIsNone(call["nano_aiu"])
        self.assertIsNone(usage["credits_total"])
        self.assertEqual(usage["credits_missing"], 1)

    def test_complete_records_copilot_usage(self) -> None:
        self.gw.billing = "frame"
        usage, err = self.calls(lambda: llm.complete("sys", "hi"))
        call = self.only_call(usage)
        self.assert_reported(call)
        self.assertEqual(call["kind"], "complete")
        self.assertEqual(call["outcome"], "ok")
        self.assertEqual(call["model"], "gpt-6-luna")
        self.assertEqual(call["auth_path"], "exchange")
        self.assertAlmostEqual(usage["credits_total"], 4.28552)
        self.assertEqual(usage["credits_missing"], 0)
        self.assertIn("copilot: complete model=gpt-6-luna outcome=ok AI credits=4.285520", err)

    def test_stream_records_copilot_usage_from_trailing_chunk(self) -> None:
        self.gw.billing = "frame"
        got: list = []
        usage, _ = self.calls(lambda: got.extend(llm.stream("sys", "hi")))
        self.assertEqual(got, ["one ", "two ", "three"])
        call = self.only_call(usage)
        self.assert_reported(call)
        self.assertEqual(call["kind"], "stream")
        self.assertEqual(call["outcome"], "ok")
        self.assertEqual(call["served_model"], "gemini-4-carbon")
        self.assertEqual(self.gw.bodies[-1]["stream_options"], {"include_usage": True})

    def test_gemini_zero_placeholders_do_not_replace_final_frame(self) -> None:
        self.gw.billing = "gemini"
        usage, _ = self.calls(lambda: list(llm.stream("sys", "hi")))
        self.assert_reported(self.only_call(usage))

    def test_placeholders_only_count_as_missing_not_zero(self) -> None:
        self.gw.billing = "gemini"
        cancel = threading.Event()

        def run() -> None:
            for _piece in llm.stream("sys", "hi", cancel):
                cancel.set()

        usage, _ = self.calls(run)
        self.assert_missing(usage)
        self.assertEqual(usage["calls"][0]["outcome"], "cancelled")

    def test_no_billing_data_is_missing_not_zero(self) -> None:
        for run in (lambda: llm.complete("sys", "hi"), lambda: list(llm.stream("sys", "hi"))):
            with self.subTest(run=run):
                usage, err = self.calls(run)
                self.assert_missing(usage)
                self.assertEqual(usage["calls"][0]["outcome"], "ok")
                self.assertIn("AI credits=unknown", err)

    def test_tokens_without_copilot_usage_keep_tokens_and_mark_credits_missing(self) -> None:
        self.gw.billing = "tokens_only"
        usage, _ = self.calls(lambda: list(llm.stream("sys", "hi")))
        self.assert_missing(usage)
        self.assertEqual(usage["calls"][0]["prompt_tokens"], 20928)

    def test_429_is_rate_limited(self) -> None:
        self.gw.chat_status = 429
        for run in (lambda: llm.complete("sys", "hi"), lambda: list(llm.stream("sys", "hi"))):
            with self.subTest(run=run):
                def guarded() -> None:
                    with self.assertRaises(llm.LLMRateLimitError):
                        run()

                usage, _ = self.calls(guarded)
                self.assert_missing(usage)
                self.assertEqual(usage["calls"][0]["outcome"], "rate_limited")

    def test_truncated_complete_keeps_its_credits(self) -> None:
        self.gw.billing = "frame"
        self.gw.finish = "length"

        def run() -> None:
            with self.assertRaises(llm.LLMTruncatedError):
                llm.complete("sys", "hi")

        usage, _ = self.calls(run)
        call = self.only_call(usage)
        self.assertEqual(call["outcome"], "truncated")
        self.assert_reported(call)

    def test_truncated_stream(self) -> None:
        self.gw.billing = "gemini"
        self.gw.finish = "length"
        usage, _ = self.calls(lambda: list(llm.stream("sys", "hi")))
        self.assertEqual(self.only_call(usage)["outcome"], "truncated")

    def test_cancelled_stream(self) -> None:
        cancel = threading.Event()

        def run() -> None:
            for _piece in llm.stream("sys", "hi", cancel):
                cancel.set()

        usage, _ = self.calls(run)
        self.assertEqual(self.only_call(usage)["outcome"], "cancelled")

    def test_caller_that_stops_reading_counts_as_cancelled(self) -> None:
        def run() -> None:
            gen = llm.stream("sys", "hi")
            next(gen)
            gen.close()

        usage, _ = self.calls(run)
        self.assertEqual(self.only_call(usage)["outcome"], "cancelled")

    def test_quota_snapshot_headers_are_kept(self) -> None:
        self.gw.billing = "frame"
        self.gw.extra_headers = {"x-quota-snapshot-chat": "ent=0&rem=82.5&rst=2027-01-01T00%3A00%3A00Z"}
        usage, _ = self.calls(lambda: llm.complete("sys", "hi"))
        self.assertEqual(
            self.only_call(usage)["quota_snapshot"],
            {"chat": {"ent": "0", "rem": "82.5", "rst": "2027-01-01T00:00:00Z"}},
        )

    def test_two_calls_in_one_scope_add_up(self) -> None:
        self.gw.billing = "frame"

        def run() -> None:
            llm.complete("rewrite", "q", max_tokens=80)
            list(llm.stream("sys", "hi"))

        usage, _ = self.calls(run)
        self.assertEqual([c["kind"] for c in usage["calls"]], ["complete", "stream"])
        self.assertAlmostEqual(usage["credits_total"], 2 * 4.28552)

    def test_partial_credits_total_counts_missing_calls(self) -> None:
        def run() -> None:
            self.gw.billing = "frame"
            llm.complete("sys", "a")
            self.gw.billing = None
            llm.complete("sys", "b")

        usage, _ = self.calls(run)
        self.assertAlmostEqual(usage["credits_total"], 4.28552)
        self.assertEqual(usage["credits_missing"], 1)

    def test_calls_outside_a_scope_are_not_kept(self) -> None:
        self.gw.billing = "frame"
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            llm.complete("sys", "hi")
        self.assertIn("copilot: complete", err.getvalue())  # format_md runs this way
        self.assertIsNone(llm.collect_usage())

    def test_other_providers_record_nothing(self) -> None:
        os.environ.update(LLM_PROVIDER="openai", LLM_API_KEY="k", LLM_BASE_URL=f"http://127.0.0.1:{self.gw.server_address[1]}")
        self.gw.billing = "frame"
        usage, err = self.calls(lambda: llm.complete("sys", "hi"))
        self.assertIsNone(usage)
        self.assertNotIn("copilot:", err)
        self.assertNotIn("stream_options", self.gw.bodies[-1])


# Runs one CLI entry point in a child process with retrieval stubbed to one
# chunk, sentence_transformers stubbed (not needed here), and the Copilot token
# endpoint pointed at the local fake gateway. No network beyond 127.0.0.1.
CLI_DRIVER = r"""
import runpy, sys, types
from unittest import mock

stub = types.ModuleType("sentence_transformers")
stub.CrossEncoder = stub.SentenceTransformer = object
sys.modules.setdefault("sentence_transformers", stub)

import llm
llm.COPILOT_TOKEN_URL = sys.argv[1] + "/copilot_internal/v2/token"
import query_log
from pathlib import Path
query_log.LOG_PATH = Path(sys.argv[3])
import retrieve
from retrieve import RetrievedChunk

chunk = RetrievedChunk(chunk_id="c1", source_file="pto_policy.md", text="PTO is 15 days.", vector_score=0.9)
_trace = {
    "best_logit": 1.0,
    "trusted": True,
    "rank_source": "rerank",
    "vector": [],
    "rerank": [],
    "lexical": [],
    "queries": [],
}
retrieve.retrieve_explained = lambda *a, **k: ([chunk], dict(_trace))
retrieve.assemble_passages = lambda *a, **k: ([chunk], dict(_trace))
script = sys.argv[2]
sys.argv = [script, "How many days of PTO do I get per year?"]
runpy.run_path(script, run_name="__main__")
"""


@unittest.skipUnless(HAVE_OPENAI, "openai package not installed")
class NonStreamingRateLimitTests(CopilotTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.gw = GatewayServer()
        threading.Thread(target=self.gw.serve_forever, daemon=True).start()
        self.addCleanup(self.gw.server_close)
        self.addCleanup(self.gw.shutdown)
        self.gw.clock = lambda: self.now

    def run_cli(self, script: str) -> subprocess.CompletedProcess:
        base = f"http://127.0.0.1:{self.gw.server_address[1]}"
        env = dict(os.environ, LLM_PROVIDER="copilot", LLM_MODEL="gpt-6-luna", GH_TOKEN=PAT, LLM_BASE_URL=base)
        here = os.path.dirname(os.path.abspath(__file__))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log_path = os.path.join(tmp.name, "query_log.jsonl")
        return subprocess.run(
            [sys.executable, "-c", CLI_DRIVER, base, os.path.join(here, script), self.log_path],
            cwd=here, env=env, capture_output=True, text=True, timeout=60,
        )

    def logged(self) -> list[dict]:
        with open(self.log_path, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle]

    def test_429_shows_friendly_message_no_traceback_nonzero_exit(self) -> None:
        self.gw.chat_status = 429
        for script in ("cli.py", "generate.py"):
            with self.subTest(script=script):
                result = self.run_cli(script)
                output = result.stdout + result.stderr
                self.assertNotEqual(result.returncode, 0, output)
                self.assertIn("Generation failed: Copilot rate limit hit; quota resets at", result.stderr)
                self.assertIn("GitHub AI Credits", result.stderr)
                self.assertNotIn("Traceback", output)
                (row,) = self.logged()
                self.assertEqual(row["llm_usage"]["calls"][0]["outcome"], "rate_limited")
                self.assertNotIn("RateLimitError", output.replace("LLMRateLimitError", ""))

    def test_429_retry_after_cli_prints_message_quickly(self) -> None:
        self.gw.chat_status = 429
        self.gw.retry_after = "60"
        for script in ("cli.py", "generate.py"):
            with self.subTest(script=script):
                before = len([x for x in self.gw.seen if x[0] == "POST"])
                start = time.monotonic()
                result = self.run_cli(script)
                elapsed = time.monotonic() - start
                output = result.stdout + result.stderr
                self.assertLess(elapsed, 5, output)
                self.assertNotEqual(result.returncode, 0, output)
                self.assertIn("Generation failed: Copilot rate limit hit; quota resets at", result.stderr)
                self.assertNotIn("Traceback", output)
                self.assertEqual(len([x for x in self.gw.seen if x[0] == "POST"]) - before, 1)

    def test_400_cli_prints_clear_message_without_traceback(self) -> None:
        self.gw.chat_status = 400
        for script in ("cli.py", "generate.py"):
            with self.subTest(script=script):
                result = self.run_cli(script)
                output = result.stdout + result.stderr
                self.assertIn("LLM_MODEL='gpt-6-luna'", output)
                self.assertIn("Chat models from /models: claude-sonnet-4.5", output)
                self.assertNotIn("Traceback", output)
                self.assertNotIn("BadRequestError", output)
                # Exit code is 0 because generate.answer() returns LLMConfigError
                # text as the answer. Whether the CLI should exit non-zero for
                # config errors (same as the 401 case) is pending Vijay's decision.
                self.assertEqual(result.returncode, 0, output)

    def test_success_still_prints_answer_and_exits_zero(self) -> None:
        self.gw.chat_status = 200
        for script in ("cli.py", "generate.py"):
            with self.subTest(script=script):
                result = self.run_cli(script)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("hello from copilot", result.stdout)
                (row,) = self.logged()
                self.assertEqual((row["v"], row["session_id"]), (2, "cli"))
                self.assertEqual(row["answer"], "hello from copilot")
                self.assertEqual(row["citations"], ["pto_policy.md"])
                calls = row["llm_usage"]["calls"]
                self.assertEqual(len(calls), 2)
                self.assertTrue(all(
                    (call["kind"], call["outcome"]) == ("complete", "ok") for call in calls
                ))


if __name__ == "__main__":
    unittest.main(verbosity=2)
