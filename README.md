# poe-fallback-bot

A [Poe](https://poe.com) server-bot template with **primary → fallback LLM
failover**. It answers Poe queries with one OpenAI-compatible provider; if
that provider fails before producing any content — HTTP error, timeout,
empty stream — the same prompt is retried once against a second provider.
One provider's outage no longer kills your bot.

Extracted from a production bot that kept answering through an all-day
primary-provider outage (HTTP 503s) by failing over mid-flight.

## How the failover works

- Providers are tried in order: primary, then fallback, same prompt.
- Failover triggers only when a provider fails **before any content** —
  a partial answer is never restarted (the user gets the partial answer
  plus a short "cut off" note if the stream breaks mid-response).
- If every provider fails, the user gets a clear, specific message
  (bad key / out of credits / rate-limited / unreachable) instead of a
  silent failure or a raw stack trace.
- `/help` is answered locally with no provider call.
- Poe access key auth is enforced only when `POE_ACCESS_KEY` is set —
  keyless smoke tests work out of the box.

## Quick start

```bash
pip install -r requirements.txt

export PRIMARY_API_BASE_URL=https://api.openai.com
export PRIMARY_API_KEY=sk-...
export PRIMARY_MODEL=gpt-4o-mini
export FALLBACK_API_BASE_URL=https://openrouter.ai
export FALLBACK_API_KEY=sk-or-...
# FALLBACK_MODEL defaults to PRIMARY_MODEL

python3 server.py          # serves on $PORT (default 8080)
```

Then point your Poe server bot at `https://<your-host>/` and, once Poe
issues an access key, set `POE_ACCESS_KEY` (32 chars) and restart.

Any OpenAI-compatible endpoint works as a provider (OpenAI, OpenRouter,
local gateways, …). If a provider's chat path differs from
`/v1/chat/completions`, set `PRIMARY_API_PATH` / `FALLBACK_API_PATH`.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `PRIMARY_API_BASE_URL` | `https://api.openai.com` | Primary provider base URL |
| `PRIMARY_API_PATH` | `/v1/chat/completions` | Chat completions path |
| `PRIMARY_API_KEY` | — | Primary provider key |
| `PRIMARY_MODEL` | `gpt-4o-mini` | Primary model |
| `FALLBACK_API_BASE_URL` | `https://openrouter.ai` | Fallback provider base URL |
| `FALLBACK_API_PATH` | `/v1/chat/completions` | Chat completions path |
| `FALLBACK_API_KEY` | — | Fallback provider key |
| `FALLBACK_MODEL` | = primary model | Fallback model |
| `POE_ACCESS_KEY` | — | Poe access key (enforced only when set) |
| `BOT_NAME` | `Assistant` | Bot display name |
| `BOT_INTRO` | generic | Poe introduction message |
| `BOT_SYSTEM_PROMPT` | generic | System prompt |
| `PORT` | `8080` | Listen port |

At least one provider key must be set, or the bot replies that it is not
configured yet.

## Smoke test

`tests/smoke_test.py` boots two mock providers plus the bot and verifies
both paths: primary answers when healthy; fallback answers when the
primary rejects its key.

```bash
pip install -r requirements.txt
python3 tests/smoke_test.py
```

## Deploy

The included `Dockerfile` runs the bot anywhere containers run. On Fly.io:
`fly launch` with this Dockerfile, set the provider keys as secrets, and
point Poe at the app URL.

## License

MIT — see `LICENSE`.

---
<!-- manteclaw-funnel -->
**More from Manteclaw:** free MCP server with 100 tools (no API key) — add `https://manteclaw-mcp-lite.fly.dev/mcp` to your MCP client. Paid per-call x402 APIs (signed receipts, five chains): https://manteclaw-x402.fly.dev/ · Offline dev-tool bundles: [Protocol Dev Toolkit](https://payhip.com/b/ek1vQ) and more at https://payhip.com/Manteclaw
