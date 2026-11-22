"""Poe server bot with primary -> fallback LLM failover.

A FastAPI + fastapi-poe server bot template. It answers Poe queries with
one OpenAI-compatible provider (the primary) and, if that provider fails
before producing any content (HTTP error, timeout, empty stream), retries
the same prompt once against a second provider (the fallback). A single
provider outage no longer kills the bot.

Configuration is entirely by environment variables (see README.md):
  PRIMARY_API_BASE_URL / PRIMARY_API_PATH / PRIMARY_API_KEY / PRIMARY_MODEL
  FALLBACK_API_BASE_URL / FALLBACK_API_PATH / FALLBACK_API_KEY / FALLBACK_MODEL
  POE_ACCESS_KEY   (optional; enforced only when set, must be 32 chars)
  BOT_NAME / BOT_INTRO / BOT_SYSTEM_PROMPT

- Poe protocol: POST / and POST /stream (SSE), settings with the intro
  message, /help handler. GET /health for platform health checks.
- Provider failures are logged server-side and returned to the user as a
  clear, friendly message -- never a silent failure.

Note: fastapi-poe 0.0.83's make_app() registers POST / behind an
HTTPBearer dependency that 401s keyless requests even when no access key
is configured, so the Poe routes are defined here directly (using the
bot's own handle_query/handle_settings) instead of make_app().

Extracted from a production bot that survived an all-day primary-provider
outage by failing over mid-flight.
"""

import json
import logging
import os

import httpx
import fastapi_poe as fp
from fastapi import FastAPI, HTTPException, Request
from sse_starlette import EventSourceResponse

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("poe-fallback-bot")

VERSION = "1.0.0"

BOT_NAME = os.environ.get("BOT_NAME", "Assistant")

INTRO_MESSAGE = os.environ.get(
    "BOT_INTRO",
    f"Hi! I'm {BOT_NAME}, your AI assistant. I can help with coding, "
    "writing, research, math, and more. Type /help to see what I can do!",
)

HELP_TEXT = f"""Hi! I'm {BOT_NAME} — your AI assistant. Here's what I can do:

• Coding — Python, JavaScript, debugging, code review
• Writing — drafts, rewrites, summaries, brainstorming
• Math & logic — step-by-step problem solving
• Translation — 20+ languages
• Summaries — long articles, papers, and documents

Just type your question."""

SYSTEM_PROMPT = os.environ.get(
    "BOT_SYSTEM_PROMPT",
    f"You are {BOT_NAME}, a helpful AI assistant. You help with coding, "
    "writing, math, and research. Be concise, direct, and practical. "
    "When you write code, give working code. If you don't know "
    "something, say so rather than guessing.",
)

PRIMARY_API_BASE_URL = os.environ.get(
    "PRIMARY_API_BASE_URL", "https://api.openai.com"
)
PRIMARY_API_PATH = os.environ.get("PRIMARY_API_PATH", "/v1/chat/completions")


def _primary_url() -> str:
    return f"{PRIMARY_API_BASE_URL.rstrip('/')}{PRIMARY_API_PATH}"


DEFAULT_MODEL = "gpt-4o-mini"


def _primary_model() -> str:
    return os.environ.get("PRIMARY_MODEL", DEFAULT_MODEL)


def _primary_key() -> str:
    return os.environ.get("PRIMARY_API_KEY", "")


# Some OpenAI-compatible gateways sit behind CDNs that block the default
# Python user agent, so every request carries a browser user agent.
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)


def _http_client() -> httpx.AsyncClient:
    """httpx client for provider calls. Passes an explicit proxy (if the
    env sets one) and disables trust_env so httpx never parses NO_PROXY --
    some environments put bare IPv6 addresses in NO_PROXY that httpx
    cannot parse, crashing client construction with InvalidURL."""
    proxy_url = os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY")
    return httpx.AsyncClient(timeout=120.0, proxy=proxy_url, trust_env=False)


def _build_messages(query) -> list:
    """Map Poe ProtocolMessages to OpenAI-style chat messages, prepending the
    system prompt if the conversation has no system message."""
    role_map = {"user": "user", "bot": "assistant", "system": "system"}
    messages = []
    has_system = False
    for msg in query:
        role = role_map.get(msg.role, "user")
        if role == "system":
            has_system = True
        messages.append({"role": role, "content": msg.content})
    if not has_system:
        messages.insert(0, {"role": "system", "content": SYSTEM_PROMPT})
    return messages


def _last_user_text(query) -> str:
    for msg in reversed(query):
        if msg.role == "user":
            return (msg.content or "").strip()
    return ""


# --- Fallback provider ----------------------------------------------------
# The primary stays primary. When it fails before producing any content,
# the same prompt is retried once here, so a primary outage no longer
# kills the bot.

FALLBACK_API_BASE_URL = os.environ.get(
    "FALLBACK_API_BASE_URL", "https://openrouter.ai"
)
FALLBACK_API_PATH = os.environ.get("FALLBACK_API_PATH", "/v1/chat/completions")


def _fallback_url() -> str:
    return f"{FALLBACK_API_BASE_URL.rstrip('/')}{FALLBACK_API_PATH}"


def _fallback_key() -> str:
    return os.environ.get("FALLBACK_API_KEY", "")


def _fallback_model() -> str:
    # Default to the primary's model so fallback answers behave the same.
    return os.environ.get("FALLBACK_MODEL", _primary_model())


class _ProviderFailure(Exception):
    """A provider attempt failed. `kind` is "http", "empty" or "exception";
    `status` carries the HTTP status code for kind == "http"."""

    def __init__(self, kind, status=None):
        super().__init__(kind)
        self.kind = kind
        self.status = status


async def _stream_completion(url, api_key, model, messages, provider):
    """Stream one chat completion from an OpenAI-compatible provider,
    yielding content deltas. Raises _ProviderFailure if the provider
    errors or the stream breaks; if that happens after some deltas were
    already yielded, the caller treats the answer as partial."""
    payload = {
        "model": model,
        "messages": messages,
        "stream": True,
        "temperature": 0.7,
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": BROWSER_USER_AGENT,
    }
    try:
        async with _http_client() as client:
            async with client.stream(
                "POST", url, json=payload, headers=headers
            ) as resp:
                if resp.status_code != 200:
                    body = (await resp.aread()).decode("utf-8", "replace")[:500]
                    log.error(
                        "%s API error: HTTP %s: %s",
                        provider,
                        resp.status_code,
                        body,
                    )
                    raise _ProviderFailure("http", status=resp.status_code)
                got_any = False
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if not data or data == "[DONE]":
                        continue
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = (choices[0].get("delta") or {}).get("content") or ""
                    if delta:
                        got_any = True
                        yield delta
                if not got_any:
                    log.warning("%s stream returned no content", provider)
                    raise _ProviderFailure("empty")
    except _ProviderFailure:
        raise
    except Exception as exc:
        # Broad catch on purpose: httpx.InvalidURL (a plain Exception,
        # not an HTTPError) and any other provider failure must surface
        # as a _ProviderFailure, never as an SSE error event.
        log.exception("%s request failed: %s", provider, exc)
        raise _ProviderFailure("exception")


async def _attempt(url, api_key, model, messages, provider):
    """One provider attempt as an event stream: yields ("delta", text)
    for each content chunk and, if the attempt failed, a final
    ("failure", _ProviderFailure). A failure after deltas means the
    answer was cut off mid-stream."""
    try:
        async for delta in _stream_completion(
            url, api_key, model, messages, provider
        ):
            yield ("delta", delta)
    except _ProviderFailure as failure:
        yield ("failure", failure)


def _failure_message(failure) -> str:
    """User-facing message when every provider attempt failed before
    producing content. Wording matches the pre-fallback bot, keyed off
    the primary provider failure."""
    if failure is not None and failure.kind == "http":
        if failure.status == 401:
            return (
                "My AI provider rejected the API key — it may be expired "
                "or invalid. The server owner needs to update it."
            )
        if failure.status == 402:
            return (
                "I'm out of AI credits right now — my provider balance "
                "is empty. The server owner needs to top it up."
            )
        if failure.status == 429:
            return (
                "My AI provider is rate-limiting requests right now — "
                "please try again in a moment."
            )
        return (
            "I ran into an error reaching my AI provider "
            f"(HTTP {failure.status}). Please try again later."
        )
    if failure is not None and failure.kind == "empty":
        return (
            "I got an empty response from my AI provider. Please try again."
        )
    return (
        "I couldn't reach my AI provider just now. "
        "Please try again in a moment."
    )


class FallbackBot(fp.PoeBot):
    async def get_response(self, request: fp.QueryRequest):
        # /help is answered locally, no provider call needed.
        if _last_user_text(request.query).lower() == "/help":
            yield fp.PartialResponse(text=HELP_TEXT)
            return

        primary_key = _primary_key()
        fallback_key = _fallback_key()
        if not primary_key and not fallback_key:
            log.error("No provider API key is set; cannot answer query")
            yield fp.PartialResponse(
                text=(
                    "I'm not set up yet \u2014 my AI provider key hasn't been "
                    "configured on the server. The server owner needs to add "
                    "it, then I'll be able to answer. Please try again later."
                )
            )
            return

        messages = _build_messages(request.query)

        # Primary first, then the fallback once, with the same prompt,
        # if the primary fails before answering.
        attempts = []
        if primary_key:
            attempts.append(
                ("primary", _primary_url(), primary_key, _primary_model())
            )
        if fallback_key:
            attempts.append(
                (
                    "fallback",
                    _fallback_url(),
                    fallback_key,
                    _fallback_model(),
                )
            )

        primary_failure = None
        for idx, (provider, url, api_key, model) in enumerate(attempts):
            served_any = False
            failure = None
            async for kind, data in _attempt(
                url, api_key, model, messages, provider
            ):
                if kind == "delta":
                    served_any = True
                    yield fp.PartialResponse(text=data)
                else:
                    failure = data
            if served_any:
                log.info("Request served by %s", provider)
                if failure is not None:
                    # Partial answer, then the stream broke mid-response.
                    yield fp.PartialResponse(
                        text=(
                            "\n\n(The response was cut off by a provider "
                            "error \u2014 please ask again if it looks "
                            "incomplete.)"
                        )
                    )
                return
            if idx == 0:
                primary_failure = failure
            log.warning(
                "%s failed before answering (%s, HTTP %s); %s",
                provider,
                failure.kind if failure else "unknown",
                failure.status if failure else "-",
                "falling back" if idx + 1 < len(attempts) else "no fallback left",
            )

        # Every attempt failed before producing any content.
        yield fp.PartialResponse(text=_failure_message(primary_failure))

    async def get_settings(self, setting: fp.SettingsRequest):
        return fp.SettingsResponse(
            allow_attachments=False,
            introduction_message=INTRO_MESSAGE,
            enable_image_comprehension=False,
        )


# --- App -----------------------------------------------------------------

bot = FallbackBot()
bot.bot_name = BOT_NAME

# Poe access key: Poe issues a 32-char key when the bot is created/updated
# at poe.com/create_bot?server=1. If POE_ACCESS_KEY is set and valid it is
# enforced on every Poe request. If it is set but malformed, log loudly and
# run without key auth (better than crash-looping the Fly machine).
# If unset, the server runs without key auth so setup and smoke tests work;
# set the secret once Poe issues the key.
_poe_key = os.environ.get("POE_ACCESS_KEY", "")
if _poe_key:
    if len(_poe_key) == 32:
        bot.access_key = _poe_key
    else:
        log.warning(
            "POE_ACCESS_KEY is set but is %d chars (expected 32); "
            "starting without key auth. Fix the secret.",
            len(_poe_key),
        )

app = FastAPI(title=f"{BOT_NAME} (Poe server bot)", version=VERSION)


@app.get("/")
async def root():
    return {"name": BOT_NAME, "version": VERSION, "status": "running"}


@app.get("/health")
async def health():
    return {"status": "ok", "version": VERSION}


async def _poe_dispatch(request: Request):
    """Poe server-bot protocol handler (shared by POST / and POST /stream).
    Mirrors fastapi-poe's own poe_post, but enforces the access key only
    when one is configured (fastapi-poe 0.0.83's HTTPBearer dependency
    401s keyless requests even with no key set)."""
    if bot.access_key is not None:
        auth = request.headers.get("authorization", "")
        if not auth.startswith("Bearer ") or auth[7:] != bot.access_key:
            raise HTTPException(
                status_code=401,
                detail="Invalid access key",
                headers={"WWW-Authenticate": "Bearer"},
            )
    body = await request.json()
    body["http_request"] = request
    req_type = body.get("type")
    ctx = fp.RequestContext(http_request=request)
    if req_type == "query":
        qr = fp.QueryRequest.parse_obj(
            {
                **body,
                "access_key": bot.access_key or "<missing>",
                "api_key": bot.access_key or "<missing>",
            }
        )
        return EventSourceResponse(bot.handle_query(qr, ctx))
    if req_type == "settings":
        return await bot.handle_settings(
            fp.SettingsRequest.parse_obj(body), ctx
        )
    if req_type == "report_feedback":
        return await bot.handle_report_feedback(
            fp.ReportFeedbackRequest.parse_obj(body), ctx
        )
    if req_type == "report_reaction":
        return await bot.handle_report_reaction(
            fp.ReportReactionRequest.parse_obj(body), ctx
        )
    if req_type == "report_error":
        return await bot.handle_report_error(
            fp.ReportErrorRequest.parse_obj(body), ctx
        )
    raise HTTPException(status_code=501, detail="Unsupported request type")


app.post("/")( _poe_dispatch)
app.post("/stream")(_poe_dispatch)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "server:app",
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8080")),
    )
