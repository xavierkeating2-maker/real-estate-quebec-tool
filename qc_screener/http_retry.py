"""Retry des coupures reseau transitoires, partage par les crawlers.

Centris, DuProprio et ProprioDirect coupent la connexion par intermittence
(ReadTimeout, "Server disconnected without sending a response"), et toute
socket meurt quand le Mac se rendort en plein run. Sans retry, une seule
coupure sur une page de resultats abandonnait toute la source.
"""
import time

import httpx

MAX_RETRIES = 3
RETRY_BACKOFF_BASE = 2.0  # seconds between attempts: 2, 4 (then raise)
TRANSIENT_ERRORS = (
    httpx.RemoteProtocolError,   # "Server disconnected without sending a response"
    httpx.ReadTimeout,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.ConnectError,
    httpx.ReadError,
    httpx.WriteError,
)


def send_with_retry(send, *, what: str, tag: str):
    """Execute an httpx request `send()`, retrying transient network drops.

    Returns the response on success; re-raises the last transient error after
    MAX_RETRIES. Non-transient errors propagate immediately.
    """
    last: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            return send()
        except TRANSIENT_ERRORS as e:
            last = e
            if attempt == MAX_RETRIES:
                break
            wait = RETRY_BACKOFF_BASE * (2 ** (attempt - 1))
            print(f"[{tag}] {what}: {type(e).__name__} "
                  f"(tentative {attempt}/{MAX_RETRIES}) — retry dans {wait:.0f}s")
            time.sleep(wait)
    assert last is not None
    raise last
