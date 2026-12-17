"""
LLM transport only: turn (system, user) into text.

Generation policy (citations, "I don't know") lives in generate.py.
This file is the vendor boundary so the RAG prompt does not care whether
the model is Claude, a cloud OpenAI-compatible API, or Ollama on localhost.

Two wire formats, not a catalog of SDKs:
- anthropic — Anthropic Messages API
- openai    — Chat Completions (OpenAI, Ollama, vLLM, LM Studio, Groq,
              OpenRouter, xAI, …). LLM_BASE_URL points at any of them.

GitHub Copilot ("copilot") rides the openai wire format. A GitHub token is
exchanged for a short session token when GitHub allows it. Individual plans
and GitHub CLI OAuth tokens (gho_) are rejected by that exchange; those use
the token itself against the host named on the Copilot account. That lives
here, not in generate.py.

Copilot replies also carry what they cost (a `copilot_usage` frame in GitHub
AI Credits). llm.py reads it and keeps one usage entry per call; callers open
a scope with begin_usage_scope() and read it with collect_usage(). Other
providers record nothing.
"""

from __future__ import annotations

import json
import re
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Event

from dotenv import load_dotenv

# Shell exports take precedence (override=False). Missing file is a no-op.
load_dotenv(Path(__file__).parent / ".env")

# 1200 leaves room for one mermaid fence. The rewrite stays at 80 tokens.
MAX_TOKENS = 1200

# Preset name → driver + defaults. "openai" means the protocol, not the company.
PROVIDERS = {
    "anthropic": {
        "driver": "anthropic",
        "base_url": None,
        "key_envs": ("LLM_API_KEY", "ANTHROPIC_API_KEY"),
        "default_model": "claude-haiku-4-5",
        "default_key": None,
    },
    "openai": {
        "driver": "openai",
        "base_url": "https://api.openai.com/v1",
        "key_envs": ("LLM_API_KEY", "OPENAI_API_KEY"),
        "default_model": "gpt-4o-mini",
        "default_key": None,
    },
    "ollama": {
        "driver": "openai",
        "base_url": "http://127.0.0.1:11434/v1",
        "key_envs": ("LLM_API_KEY",),
        "default_model": "llama3.2",
        "default_key": "ollama",
    },
    "xai": {
        "driver": "openai",
        "base_url": "https://api.x.ai/v1",
        "key_envs": ("LLM_API_KEY", "XAI_API_KEY"),
        "default_model": "grok-4.5",
        "default_key": None,
    },
    "copilot": {
        "driver": "copilot",  # openai wire format, but token exchange + headers
        "base_url": "https://api.githubcopilot.com",
        "key_envs": ("GH_TOKEN", "COPILOT_TOKEN", "LLM_API_KEY"),
        # None: the catalog depends on the account and plan. Resolved from
        # GET /models when LLM_MODEL is unset. Documented pick: gpt-6-luna.
        "default_model": None,
        "default_key": None,
    },
}

COPILOT_TOKEN_URL = "https://api.github.com/copilot_internal/v2/token"
COPILOT_USER_URL = "https://api.github.com/copilot_internal/user"
COPILOT_API_VERSION = "2022-11-28"  # GitHub REST API, token exchange
# Copilot gateway (/models, chat). It rejects 2022-11-28 with
# 400 "invalid apiVersion"; 2025-04-01 is what current Copilot clients send.
COPILOT_GATEWAY_API_VERSION = "2025-04-01"
COPILOT_INTEGRATION_ID = "vscode-chat"
# Session tokens live ~30 min. Re-exchange 5 min before expires_at.
COPILOT_REFRESH_MARGIN = 300
COPILOT_RECOMMENDED_MODEL = "gpt-6-luna"
COPILOT_QUOTA_NOTE = (
    "Copilot usage is billed in GitHub AI Credits against your Copilot plan's "
    "allowance, not an API key balance."
)
NANO_AIU_PER_CREDIT = 1_000_000_000  # copilot_usage.total_nano_aiu -> AI credits


class LLMConfigError(Exception):
    """Missing provider/key/model — fix env vars, don't retry."""


class LLMTruncatedError(Exception):
    """The model stopped because it hit max_tokens."""


class LLMRateLimitError(Exception):
    """Copilot returned 429. The message says when the quota resets."""


@dataclass(frozen=True)
class Settings:
    provider: str
    driver: str
    model: str
    api_key: str
    base_url: str | None


def _cancelled(cancel: Event | None) -> bool:
    return cancel is not None and cancel.is_set()


def load_settings() -> Settings:
    raw = (os.environ.get("LLM_PROVIDER") or "").strip().lower()
    if not raw:
        if os.environ.get("ANTHROPIC_API_KEY"):
            raw = "anthropic"
        else:
            raise LLMConfigError(
                "Set LLM_PROVIDER to anthropic, openai, ollama, xai, or copilot "
                "(or set ANTHROPIC_API_KEY to keep the previous default)."
            )
    if raw not in PROVIDERS:
        known = ", ".join(sorted(PROVIDERS))
        raise LLMConfigError(f"Unknown LLM_PROVIDER={raw!r}. Use one of: {known}.")

    spec = PROVIDERS[raw]
    model = (os.environ.get("LLM_MODEL") or spec["default_model"] or "").strip()
    if not model and spec["default_model"] is not None:
        raise LLMConfigError("LLM_MODEL is empty.")

    api_key = ""
    for env_name in spec["key_envs"]:
        api_key = (os.environ.get(env_name) or "").strip()
        if api_key:
            break
    if not api_key and spec["default_key"]:
        api_key = spec["default_key"]
    if not api_key:
        needed = " or ".join(spec["key_envs"])
        raise LLMConfigError(f"No API key set. Export {needed}.")

    base_url = (os.environ.get("LLM_BASE_URL") or "").strip() or spec["base_url"]
    if not model:  # copilot: pick the first chat-capable model from /models
        model = _copilot_pick_model(
            Settings(raw, spec["driver"], "", api_key, base_url)
        )
    return Settings(
        provider=raw,
        driver=spec["driver"],
        model=model,
        api_key=api_key,
        base_url=base_url,
    )


def warn_model_mismatch() -> None:
    """One stderr line when Ollama is up and does not serve LLM_MODEL.

    Connection failures stay quiet. Startup must still bind.
    """
    try:
        settings = load_settings()
    except LLMConfigError as exc:
        if (os.environ.get("LLM_PROVIDER") or "").strip().lower() == "copilot":
            print(f"copilot: {exc}", file=sys.stderr)
        return
    if settings.provider == "copilot":
        _copilot_startup(settings)
        return
    if settings.provider != "ollama":
        return
    base = settings.base_url
    if not isinstance(base, str) or not base.strip():
        return
    import urllib.request

    url = base.rstrip("/") + "/models"
    try:
        with urllib.request.urlopen(url, timeout=1) as response:
            payload = json.loads(response.read().decode("utf-8"))
        ids: list[str] = []
        data = payload.get("data") if isinstance(payload, dict) else None
        for item in data or []:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                ids.append(item["id"])
    except Exception:
        return
    if ids and settings.model not in ids:
        print(
            f"LLM_MODEL={settings.model!r} is not served by {settings.base_url}. "
            f"Served: {', '.join(ids)}",
            file=sys.stderr,
        )


def complete(system: str, user: str, max_tokens: int | None = None) -> str:
    settings = load_settings()
    limit = MAX_TOKENS if max_tokens is None else max_tokens
    if settings.driver == "anthropic":
        return _anthropic_complete(settings, system, user, limit)
    if settings.driver == "copilot":
        return _copilot_complete(settings, system, user, limit)
    return _openai_complete(settings, system, user, limit)


def stream(
    system: str, user: str, cancel: Event | None = None
) -> Iterator[str]:
    settings = load_settings()
    if settings.driver == "anthropic":
        yield from _anthropic_stream(settings, system, user, cancel)
        return
    if settings.driver == "copilot":
        yield from _copilot_stream(settings, system, user, cancel)
        return
    yield from _openai_stream(settings, system, user, cancel)


def _anthropic_client(settings: Settings):
    from anthropic import Anthropic

    kwargs: dict = {"api_key": settings.api_key}
    if settings.base_url:
        kwargs["base_url"] = settings.base_url
    return Anthropic(**kwargs)


def _openai_client(settings: Settings):
    if settings.driver == "copilot":
        return _copilot_client(settings)
    from openai import OpenAI

    return OpenAI(api_key=settings.api_key, base_url=settings.base_url)


def _anthropic_complete(settings: Settings, system: str, user: str, max_tokens: int) -> str:
    response = _anthropic_client(settings).messages.create(
        model=settings.model,
        max_tokens=max_tokens,
        system=system,
        messages=[{"role": "user", "content": user}],
    )
    if response.stop_reason == "max_tokens":
        raise LLMTruncatedError("Formatting hit the token limit.")
    return response.content[0].text


def _anthropic_stream(
    settings: Settings, system: str, user: str, cancel: Event | None
) -> Iterator[str]:
    with _anthropic_client(settings).messages.stream(
        model=settings.model,
        max_tokens=MAX_TOKENS,
        system=system,
        messages=[{"role": "user", "content": user}],
    ) as stream_cm:
        for text in stream_cm.text_stream:
            if _cancelled(cancel):
                return
            if text:
                yield text


def _openai_complete(settings: Settings, system: str, user: str, max_tokens: int) -> str:
    response = _openai_client(settings).chat.completions.create(
        model=settings.model,
        max_tokens=max_tokens,
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    )
    choice = response.choices[0]
    if choice.finish_reason == "length":
        raise LLMTruncatedError("Formatting hit the token limit.")
    return choice.message.content or ""


def _openai_stream(
    settings: Settings, system: str, user: str, cancel: Event | None
) -> Iterator[str]:
    stream_cm = _openai_client(settings).chat.completions.create(
        model=settings.model,
        max_tokens=MAX_TOKENS,
        stream=True,
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
    )
    for chunk in stream_cm:
        if _cancelled(cancel):
            return
        choice = chunk.choices[0] if chunk.choices else None
        text = choice.delta.content if choice is not None else None
        if text:
            yield text


# --- GitHub Copilot -------------------------------------------------------
# Two credentials. When the exchange works, the GitHub token is traded for a
# ~30 min session token. GitHub CLI OAuth tokens (gho_) are refused there
# (HTTP 403) and classic PATs (ghp_) are refused by the model host. Individual
# plans then take the GitHub token itself to endpoints.api from
# /copilot_internal/user (https://api.individual.githubcopilot.com).
# _openai_client hands out the Copilot client when settings.driver == "copilot".
# _copilot_complete / _copilot_stream send the same request as _openai_complete /
# _openai_stream, but read headers and copilot_usage to record what it cost.

_COPILOT_LOCK = threading.Lock()  # guards sessions, the direct-token cache, and the exchange
_COPILOT_SESSIONS: dict[str, tuple[str, float]] = {}  # gh token -> (session, expires_at)
_COPILOT_DIRECT: dict[str, str] = {}  # gh token -> api base, when the raw token is the bearer
_COPILOT_MODELS_LOCK = threading.Lock()  # lock order: models, then session
_COPILOT_CATALOG: dict[tuple[str, str, str], tuple[str, list[str]]] = {}


class _CopilotHTTPError(Exception):
    def __init__(self, code: int, headers) -> None:
        super().__init__(f"HTTP {code}")
        self.code = code
        self.headers = headers


def _copilot_scope_error(code: int, where: str) -> LLMConfigError:
    return LLMConfigError(
        f"GitHub rejected the token for Copilot ({where}, HTTP {code}). "
        "The token needs the `copilot` scope (or be an OAuth token from the "
        "Copilot device flow), and the account needs an active Copilot plan. "
        "Set GH_TOKEN (or COPILOT_TOKEN / LLM_API_KEY) to such a token."
    )


def _copilot_reset_text(headers) -> str:
    """'quota resets at <UTC time> (in N min)' from x-ratelimit-reset, or ''."""
    raw = (headers.get("x-ratelimit-reset") if headers else None) or ""
    raw = str(raw).strip()
    now = time.time()
    when: float | None = None
    try:
        value = float(raw)
        if value > 1e12:  # epoch milliseconds
            value /= 1000
        when = value if value > 1e9 else now + value  # epoch s, else seconds from now
    except ValueError:
        if raw:
            try:
                parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                when = (
                    parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
                ).timestamp()
            except ValueError:
                when = None
    if when is None:
        retry = str((headers.get("retry-after") if headers else None) or "").strip()
        if retry.isdigit():
            when = now + int(retry)
    if when is None:
        return ""
    stamp = datetime.fromtimestamp(when, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    minutes = max(0, int((when - now + 59) // 60))
    return f"quota resets at {stamp} (in {minutes} min)"


def _copilot_rate_limit_error(headers) -> LLMRateLimitError:
    reset = _copilot_reset_text(headers)
    detail = reset or "GitHub did not say when the quota resets"
    return LLMRateLimitError(f"Copilot rate limit hit; {detail}. {COPILOT_QUOTA_NOTE}")


def _copilot_get(url: str, headers: dict[str, str], where: str) -> dict:
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise _CopilotHTTPError(exc.code, exc.headers) from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise LLMConfigError(f"Copilot {where} failed: {exc}") from None
    if not isinstance(payload, dict):
        raise LLMConfigError(f"Copilot {where} returned an unexpected body.")
    return payload


def _copilot_exchange(github_token: str) -> tuple[str, float]:
    """GitHub token -> (session token, expires_at epoch seconds). One GET."""
    try:
        payload = _copilot_get(
            COPILOT_TOKEN_URL,
            {
                "Authorization": f"Bearer {github_token}",
                "X-GitHub-Api-Version": COPILOT_API_VERSION,
                "Accept": "application/json",
                "User-Agent": "rag-app",
            },
            "token exchange",
        )
    except _CopilotHTTPError as exc:
        if exc.code in (401, 403):
            raise _copilot_scope_error(exc.code, "token exchange") from None
        if exc.code == 429:
            raise _copilot_rate_limit_error(exc.headers) from None
        raise LLMConfigError(
            f"Copilot token exchange failed: HTTP {exc.code}. Check that the "
            "account has a Copilot plan and the token type is accepted."
        ) from None
    token = payload.get("token")
    expires_at = payload.get("expires_at")
    if not isinstance(token, str) or not token or isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
        raise LLMConfigError("Copilot token exchange returned no token/expires_at.")
    return token, float(expires_at)


def _copilot_session(github_token: str) -> str:
    """Cached session token. Exchanges once, again 5 min before expiry."""
    with _COPILOT_LOCK:
        cached = _COPILOT_SESSIONS.get(github_token)
        if cached and time.time() < cached[1] - COPILOT_REFRESH_MARGIN:
            return cached[0]
        session, expires_at = _copilot_exchange(github_token)
        _COPILOT_SESSIONS[github_token] = (session, expires_at)
        until = datetime.fromtimestamp(expires_at, tz=timezone.utc).strftime("%H:%M UTC")
        print(f"copilot: exchanged session token (valid until {until})", file=sys.stderr)
        return session


def _copilot_account(github_token: str) -> dict | None:
    """Plan record from /copilot_internal/user, or None when GitHub refuses it."""
    try:
        payload = _copilot_get(
            COPILOT_USER_URL,
            {
                "Authorization": f"Bearer {github_token}",
                "Accept": "application/json",
                "User-Agent": "rag-app",
                "X-GitHub-Api-Version": COPILOT_API_VERSION,
            },
            "account lookup",
        )
    except (_CopilotHTTPError, LLMConfigError):
        return None
    endpoints = payload.get("endpoints")
    has_api = isinstance(endpoints, dict) and isinstance(endpoints.get("api"), str)
    if not isinstance(payload.get("copilot_plan"), str) and not has_api:
        return None
    return payload


def _copilot_api_base(settings: Settings, account: dict | None) -> str:
    """Explicit LLM_BASE_URL wins. Otherwise the account host, else the preset."""
    explicit = (os.environ.get("LLM_BASE_URL") or "").strip()
    if explicit:
        return explicit.rstrip("/")
    endpoints = (account or {}).get("endpoints")
    if isinstance(endpoints, dict):
        api = endpoints.get("api")
        if isinstance(api, str) and api.startswith("https://"):
            return api.rstrip("/")
    return (settings.base_url or "").rstrip("/")


def _copilot_bearer(settings: Settings) -> tuple[str, str]:
    """(bearer, api base).

    The exchange is the normal path. HTTP 403/404 there is what GitHub CLI
    OAuth tokens and individual plans get; the model host then accepts the
    GitHub token itself. A classic ghp_ token is rejected with a specific
    message instead of being sent on.
    """
    with _COPILOT_LOCK:
        direct = _COPILOT_DIRECT.get(settings.api_key)
    if direct:
        return settings.api_key, direct
    try:
        session = _copilot_session(settings.api_key)
    except LLMConfigError as exc:
        text = str(exc)
        if "HTTP 403" not in text and "HTTP 404" not in text:
            raise
        if settings.api_key.startswith("ghp_"):
            raise LLMConfigError(
                "Classic personal access tokens (ghp_) are not supported by Copilot. "
                "Run `gh auth token` or `copilot login` and put that OAuth token in GH_TOKEN."
            ) from exc
        account = _copilot_account(settings.api_key)
        if account is None and not (os.environ.get("LLM_BASE_URL") or "").strip():
            raise
        base = _copilot_api_base(settings, account)
        with _COPILOT_LOCK:
            _COPILOT_DIRECT[settings.api_key] = base
        print(
            f"copilot: token exchange was rejected; using the GitHub token directly at {base}.",
            file=sys.stderr,
        )
        return settings.api_key, base
    return session, (settings.base_url or "").rstrip("/")


def _copilot_headers(integration_id: str) -> dict[str, str]:
    return {
        "Copilot-Integration-Id": integration_id,
        "X-GitHub-Api-Version": COPILOT_GATEWAY_API_VERSION,
    }


def _copilot_chat_ids(payload: dict) -> list[str]:
    """Chat-capable ids only. Embedding-only entries have capabilities.type != chat."""
    ids: list[str] = []
    for item in payload.get("data") or []:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        caps = item.get("capabilities")
        if not isinstance(caps, dict) or caps.get("type") != "chat" or item["id"] in ids:
            continue
        # Some catalog rows are chat-typed but only speak /responses. This
        # client posts to /chat/completions. No endpoint list means the older
        # models, which do accept that path.
        endpoints = item.get("supported_endpoints")
        if isinstance(endpoints, list) and endpoints and "/chat/completions" not in endpoints:
            continue
        ids.append(item["id"])
    return ids


def _copilot_resolve(settings: Settings) -> tuple[str, list[str]]:
    """(integration id, chat model ids). One GET /models per process per key.

    COPILOT_INTEGRATION_ID may name a custom id. If the gateway rejects it,
    warn and use vscode-chat. Unset means vscode-chat with no probing.
    """
    wanted = (os.environ.get("COPILOT_INTEGRATION_ID") or "").strip()
    candidates = [wanted, COPILOT_INTEGRATION_ID] if wanted and wanted != COPILOT_INTEGRATION_ID else [COPILOT_INTEGRATION_ID]
    key = (settings.base_url or "", settings.api_key, wanted)
    with _COPILOT_MODELS_LOCK:
        if key in _COPILOT_CATALOG:
            return _COPILOT_CATALOG[key]
        bearer, base = _copilot_bearer(settings)
        for index, integration_id in enumerate(candidates):
            last = index == len(candidates) - 1
            try:
                payload = _copilot_get(
                    f"{base}/models",
                    {
                        "Authorization": f"Bearer {bearer}",
                        "Accept": "application/json",
                        "User-Agent": "rag-app",
                        **_copilot_headers(integration_id),
                    },
                    "model discovery",
                )
            except _CopilotHTTPError as exc:
                if exc.code == 429:
                    raise _copilot_rate_limit_error(exc.headers) from None
                if exc.code == 401:
                    with _COPILOT_LOCK:
                        _COPILOT_SESSIONS.pop(settings.api_key, None)
                        _COPILOT_DIRECT.pop(settings.api_key, None)
                if not last and exc.code != 401:
                    print(
                        f"copilot: Copilot-Integration-Id {integration_id!r} was rejected "
                        f"(HTTP {exc.code}); falling back to {COPILOT_INTEGRATION_ID!r}.",
                        file=sys.stderr,
                    )
                    continue
                if exc.code in (401, 403):
                    raise _copilot_scope_error(exc.code, "model discovery") from None
                raise LLMConfigError(f"Copilot model discovery failed: HTTP {exc.code}.") from None
            ids = _copilot_chat_ids(payload)
            _COPILOT_CATALOG[key] = (integration_id, ids)
            advice = (
                f" Set LLM_MODEL={COPILOT_RECOMMENDED_MODEL} (recommended) to pin one."
                if COPILOT_RECOMMENDED_MODEL in ids
                else " Set LLM_MODEL to one of them."
            )
            print(
                f"copilot: chat models: {', '.join(ids) or '(none)'}.{advice if ids else ''}",
                file=sys.stderr,
            )
            return _COPILOT_CATALOG[key]
    raise LLMConfigError("Copilot model discovery failed.")  # unreachable


def _copilot_models(settings: Settings) -> list[str]:
    return _copilot_resolve(settings)[1]


def _copilot_pick_model(settings: Settings) -> str:
    models = _copilot_models(settings)
    if not models:
        raise LLMConfigError(
            "Copilot lists no chat-capable models for this account. "
            f"Set LLM_MODEL (recommended: {COPILOT_RECOMMENDED_MODEL})."
        )
    return models[0]


def _copilot_startup(settings: Settings) -> None:
    """Startup lines: quota note, and a warning when LLM_MODEL is not served."""
    print(f"copilot: {COPILOT_QUOTA_NOTE}", file=sys.stderr)
    if not (os.environ.get("LLM_MODEL") or "").strip():
        return  # model came from /models, so it is served by definition
    try:
        ids = _copilot_models(settings)
    except LLMConfigError as exc:
        # A bad/expired token or a failed exchange is a real config problem.
        # Report it now with the same message the first request would raise.
        print(f"copilot: {exc}", file=sys.stderr)
        return
    except Exception:
        return  # advisory only; the first real call reports the failure
    if ids and settings.model not in ids:
        print(
            f"LLM_MODEL={settings.model!r} is not in the Copilot catalog. "
            f"Chat models: {', '.join(ids)}",
            file=sys.stderr,
        )


def _copilot_client(settings: Settings):
    integration_id, _ids = _copilot_resolve(settings)
    bearer, base = _copilot_bearer(settings)
    from openai import OpenAI

    return OpenAI(
        api_key=bearer,
        base_url=base,
        default_headers=_copilot_headers(integration_id),
        # The SDK retries 429 by default and honors Retry-After, which can
        # stall for minutes before the quota message. Fail on the first 429.
        max_retries=0,
    )


def _copilot_map_error(exc: Exception, settings: Settings) -> Exception | None:
    """Turn SDK errors into messages a person can act on. None = leave as is."""
    if isinstance(exc, (LLMConfigError, LLMRateLimitError)):
        return None  # already a readable message from the exchange/discovery step
    import openai

    if isinstance(exc, openai.RateLimitError):
        return _copilot_rate_limit_error(getattr(exc.response, "headers", None))
    if isinstance(exc, (openai.AuthenticationError, openai.PermissionDeniedError)):
        with _COPILOT_LOCK:  # next call re-exchanges instead of reusing a bad token
            _COPILOT_SESSIONS.pop(settings.api_key, None)
            _COPILOT_DIRECT.pop(settings.api_key, None)
        return _copilot_scope_error(exc.status_code, "model request")
    if isinstance(exc, openai.BadRequestError):
        return _copilot_bad_request_error(exc, settings)
    return None


def _copilot_cached_chat_ids(settings: Settings) -> list[str] | None:
    """Chat ids from the cached /models result, or None. Never makes a request."""
    wanted = (os.environ.get("COPILOT_INTEGRATION_ID") or "").strip()
    cached = _COPILOT_CATALOG.get((settings.base_url or "", settings.api_key, wanted))
    return cached[1] if cached else None


_COPILOT_MODEL_ERROR_CODES = {"model_not_supported", "model_not_found"}
# "model ... unsupported/unknown/not found/does not exist", or the reverse order.
_COPILOT_MODEL_ERROR_TEXT = re.compile(
    r"model.{0,60}\b(not supported|unsupported|unknown|not found|does not exist|invalid)\b"
    r"|\b(unknown|unsupported|invalid)\b.{0,20}model",
    re.IGNORECASE,
)


def _copilot_is_model_error(code: str, message: str) -> bool:
    code = code.lower()
    if code in _COPILOT_MODEL_ERROR_CODES:
        return True
    if code:  # any other explicit code (e.g. context_length_exceeded) is not about the model choice
        return False
    return bool(_COPILOT_MODEL_ERROR_TEXT.search(message))


def _copilot_bad_request_error(exc: Exception, settings: Settings) -> LLMConfigError:
    """400 from chat. Model advice only when the error is about the model."""
    body = getattr(exc, "body", None)
    code = message = ""
    if isinstance(body, dict):
        err = body.get("error") if isinstance(body.get("error"), dict) else body
        code = str(err.get("code") or "").strip()
        message = str(err.get("message") or "").strip()
    message = message or str(getattr(exc, "message", "") or "").strip() or str(exc).strip()
    detail = message or code
    reason = f": {detail}" if detail else ""
    if reason and not reason.endswith("."):
        reason += "."

    if not _copilot_is_model_error(code, message):
        return LLMConfigError(f"Copilot rejected the request (HTTP 400){reason or '.'}")

    msg = f"Copilot rejected the request for LLM_MODEL={settings.model!r} (HTTP 400){reason or '.'}"
    ids = _copilot_cached_chat_ids(settings)
    if ids is None:
        try:
            ids = _copilot_models(settings)
        except Exception:
            ids = None  # listing failed; just name the model
    others = [i for i in ids or [] if i != settings.model]
    if others:
        msg += f" Chat models from /models: {', '.join(others)}. Set LLM_MODEL to one of the listed chat models."
    else:
        msg += " Check LLM_MODEL."
    return LLMConfigError(msg)


# --- Per-request usage (Copilot) ------------------------------------------
# One scope per thread: server.py opens it in the answer worker, generate.answer
# opens it for the CLI. Calls outside a scope are still summarized on stderr
# (format_md runs that way) but are not kept.

_USAGE = threading.local()


def begin_usage_scope() -> None:
    """Start collecting usage for LLM calls made on this thread."""
    _USAGE.calls = []


def collect_usage() -> dict | None:
    """End this thread's scope. None when no Copilot call was made in it."""
    calls = getattr(_USAGE, "calls", None)
    _USAGE.calls = None
    if not calls:
        return None
    reported = [c["credits"] for c in calls if c["credits_source"] == "reported"]
    return {
        "provider": "copilot",
        "calls": calls,
        "credits_total": round(sum(reported), 9) if reported else None,
        "credits_missing": len(calls) - len(reported),
    }


def _usage_add(call: dict) -> None:
    calls = getattr(_USAGE, "calls", None)
    if calls is not None:
        calls.append(call)


def _int_or_none(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return None
    return int(value)


def _extra(obj: object, name: str) -> object:
    """A field the openai SDK does not declare (kept in model_extra), or None."""
    extra = getattr(obj, "model_extra", None)
    return extra.get(name) if isinstance(extra, dict) else None


def _quota_snapshot(headers) -> dict | None:
    """x-quota-snapshot-* headers (form-encoded, account-wide), or None."""
    out: dict[str, dict[str, str]] = {}
    for name, value in (headers.items() if headers is not None else []):
        key = str(name).lower()
        if key.startswith("x-quota-snapshot-") and value:
            out[key[len("x-quota-snapshot-"):]] = dict(urllib.parse.parse_qsl(str(value)))
    return out or None


class _CopilotCall:
    """Usage for one chat request. Billing data is unknown until a frame says otherwise."""

    def __init__(self, settings: Settings, kind: str) -> None:
        self.entry: dict = {
            "kind": kind,
            "model": settings.model,
            "served_model": None,
            "auth_path": None,  # set once the client has chosen the credential
            "outcome": None,
            "prompt_tokens": None,
            "completion_tokens": None,
            "cached_tokens": None,
            "cache_write_tokens": None,
            "nano_aiu": None,
            "credits": None,
            "credits_source": "missing",
            "quota_snapshot": None,
        }

    def auth_path(self, settings: Settings) -> None:
        with _COPILOT_LOCK:
            direct = settings.api_key in _COPILOT_DIRECT
        self.entry["auth_path"] = "direct" if direct else "exchange"

    def headers(self, headers) -> None:
        self.entry["quota_snapshot"] = _quota_snapshot(headers)

    def read(self, obj: object, terminal: bool) -> None:
        """Take usage from a response or chunk. Zero placeholders before the end are ignored."""
        model = getattr(obj, "model", None)
        if isinstance(model, str) and model:
            self.entry["served_model"] = model
        usage = getattr(obj, "usage", None)
        frame = _extra(obj, "copilot_usage")
        if usage is not None:
            prompt = _int_or_none(getattr(usage, "prompt_tokens", None))
            completion = _int_or_none(getattr(usage, "completion_tokens", None))
            if terminal or prompt or completion:
                details = getattr(usage, "prompt_tokens_details", None)
                self.entry["prompt_tokens"] = prompt
                self.entry["completion_tokens"] = completion
                self.entry["cached_tokens"] = _int_or_none(getattr(details, "cached_tokens", None))
        if isinstance(frame, dict):
            nano = _int_or_none(frame.get("total_nano_aiu"))
            rows = frame.get("token_details")
            rows = [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
            counted = any(_int_or_none(r.get("token_count")) for r in rows)
            if nano is not None and (terminal or nano > 0 or counted):
                self.entry["nano_aiu"] = nano
                self.entry["credits"] = nano / NANO_AIU_PER_CREDIT
                self.entry["credits_source"] = "reported"
                for row in rows:
                    if row.get("token_type") == "cache_write":
                        self.entry["cache_write_tokens"] = _int_or_none(row.get("token_count"))

    def fail(self, exc: BaseException) -> None:
        if self.entry["outcome"] is None:
            self.entry["outcome"] = "rate_limited" if isinstance(exc, LLMRateLimitError) else "error"

    def finish(self) -> None:
        if self.entry["outcome"] is None:
            self.entry["outcome"] = "error"
        _usage_add(self.entry)
        e = self.entry
        credits = "unknown" if e["credits"] is None else f"{e['credits']:.6f}"
        print(
            f"copilot: {e['kind']} model={e['served_model'] or e['model']} "
            f"outcome={e['outcome']} AI credits={credits}",
            file=sys.stderr,
        )


def _copilot_mapped(exc: Exception, settings: Settings) -> Exception:
    mapped = _copilot_map_error(exc, settings)
    return exc if mapped is None else mapped


def _copilot_complete(settings: Settings, system: str, user: str, max_tokens: int) -> str:
    """_openai_complete plus usage: same request, read through with_raw_response."""
    call = _CopilotCall(settings, "complete")
    try:
        try:
            client = _openai_client(settings)
            call.auth_path(settings)
            raw = client.chat.completions.with_raw_response.create(
                model=settings.model,
                max_tokens=max_tokens,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
            )
        except Exception as exc:
            mapped = _copilot_mapped(exc, settings)
            call.fail(mapped)
            if mapped is exc:
                raise
            raise mapped from exc
        call.headers(raw.headers)
        response = raw.parse()
        call.read(response, terminal=True)
        choice = response.choices[0]
        if choice.finish_reason == "length":
            call.entry["outcome"] = "truncated"
            raise LLMTruncatedError("Formatting hit the token limit.")
        call.entry["outcome"] = "ok"
        return choice.message.content or ""
    finally:
        call.finish()


def _copilot_stream(
    settings: Settings, system: str, user: str, cancel: Event | None
) -> Iterator[str]:
    """_openai_stream plus usage. Credits arrive on the last chunks, so read to the end."""
    call = _CopilotCall(settings, "stream")
    try:
        try:
            client = _openai_client(settings)
            call.auth_path(settings)
            raw = client.chat.completions.with_raw_response.create(
                model=settings.model,
                max_tokens=MAX_TOKENS,
                stream=True,
                # Ask for the final usage chunk. Unverified against the real
                # gateway; copilot_usage was observed with it set.
                stream_options={"include_usage": True},
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
            )
            call.headers(raw.headers)
            for chunk in raw.parse():
                choice = chunk.choices[0] if chunk.choices else None
                finish = choice.finish_reason if choice is not None else None
                call.read(chunk, terminal=choice is None or finish is not None)
                if finish == "length":
                    call.entry["outcome"] = "truncated"
                if _cancelled(cancel):
                    call.entry["outcome"] = "cancelled"
                    return
                text = choice.delta.content if choice is not None else None
                if text:
                    yield text
        except GeneratorExit:
            call.entry["outcome"] = "cancelled"  # the caller stopped reading
            raise
        except Exception as exc:
            mapped = _copilot_mapped(exc, settings)
            call.fail(mapped)
            if mapped is exc:
                raise
            raise mapped from exc
        if call.entry["outcome"] is None:
            call.entry["outcome"] = "ok"
    finally:
        call.finish()


if __name__ == "__main__":
    try:
        s = load_settings()
    except LLMConfigError as exc:
        print(f"config error: {exc}")
        raise SystemExit(1) from exc
    print(f"provider={s.provider} driver={s.driver} model={s.model}")
    print(f"base_url={s.base_url or '(sdk default)'}")
    print(f"api_key_set={'yes' if s.api_key else 'no'}")
    if s.provider == "copilot":
        warn_model_mismatch()
