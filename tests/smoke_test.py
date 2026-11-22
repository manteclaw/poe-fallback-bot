#!/usr/bin/env python3
"""Smoke test: boot two mock providers + the bot, verify both paths.

Case A: primary healthy -> primary answers.
Case B: primary rejects its key (HTTP 401) -> fallback answers.

Run with the repo's dependencies installed:  python3 tests/smoke_test.py
Exits 0 on PASS, 1 on FAIL.
"""
import json
import os
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable
PRIMARY_PORT, FALLBACK_PORT, BOT_PORT = 18099, 18098, 18097

QUERY = {
    "version": "1.0",
    "type": "query",
    "query": [
        {
            "role": "user",
            "content": "What is 2+2?",
            "message_id": "m1",
            "content_type": "text/markdown",
        }
    ],
    "user_id": "u1",
    "conversation_id": "c1",
    "message_id": "m1",
}


def wait_health(port, proc, timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"process on port {port} exited early")
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/health", timeout=2
            ) as r:
                if r.status == 200:
                    return
        except Exception:
            time.sleep(0.3)
    raise RuntimeError(f"port {port} never became healthy")


def ask_bot():
    req = urllib.request.Request(
        f"http://127.0.0.1:{BOT_PORT}/",
        data=json.dumps(QUERY).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", "replace")


def start_bot(primary_key):
    env = dict(os.environ)
    # The bot honors HTTP(S)_PROXY for provider calls; the mocks are local,
    # so strip proxy settings for the test processes.
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        env.pop(var, None)
    env.update(
        {
            "PRIMARY_API_BASE_URL": f"http://127.0.0.1:{PRIMARY_PORT}",
            "PRIMARY_API_KEY": primary_key,
            "PRIMARY_MODEL": "test-model",
            "FALLBACK_API_BASE_URL": f"http://127.0.0.1:{FALLBACK_PORT}",
            "FALLBACK_API_KEY": "valid-test-key",
            "FALLBACK_MODEL": "test-model",
            "PORT": str(BOT_PORT),
        }
    )
    return subprocess.Popen(
        [PY, os.path.join(ROOT, "server.py")],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def main():
    procs = []
    try:
        for port in (PRIMARY_PORT, FALLBACK_PORT):
            procs.append(
                subprocess.Popen(
                    [PY, os.path.join(ROOT, "mock_provider.py"), str(port)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            )
        time.sleep(0.5)

        bot = start_bot("valid-test-key")
        procs.append(bot)
        wait_health(BOT_PORT, bot)
        body = ask_bot()
        assert "2 + 2 = " in body and '"4"' in body, f"primary path: {body[:300]}"
        print("Case A PASS: primary answered")
        bot.terminate()
        bot.wait(timeout=10)

        bot = start_bot("wrong-key")
        procs.append(bot)
        wait_health(BOT_PORT, bot)
        body = ask_bot()
        assert "2 + 2 = " in body and '"4"' in body, f"fallback path: {body[:300]}"
        print("Case B PASS: primary 401 -> fallback answered")
        print("SMOKE TEST PASS")
        return 0
    except Exception as e:
        print(f"SMOKE TEST FAIL: {e}")
        return 1
    finally:
        for p in procs:
            try:
                p.terminate()
            except Exception:
                pass


if __name__ == "__main__":
    sys.exit(main())
