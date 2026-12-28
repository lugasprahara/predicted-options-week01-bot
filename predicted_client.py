"""Minimal predicted.gg HTTP client built on curl.

Why curl: the venue's responses have proven unreliable through Python's
urllib in this environment (truncated bodies), while curl with gzip
negotiation is stable. The API key is passed to curl through a config
document on stdin, never through argv, so it does not show up in the
process list and is never printed or logged.

Retry policy: idempotent GETs retry a few times on transient failures
(network errors, 5xx). POSTs are never retried automatically -- a timed
out order may or may not have landed, and re-posting could double it.
HTTP 429 raises RateLimited so the caller can back off instead of dying.
"""

from __future__ import annotations

import json
import subprocess
import time


class ApiError(Exception):
    def __init__(self, status: int, body: str):
        super().__init__(f"HTTP {status}: {body[:200]}")
        self.status = status
        self.body = body


class RateLimited(ApiError):
    def __init__(self, body: str, retry_after: float = 900.0):
        super().__init__(429, body)
        self.retry_after = retry_after


class PredictedClient:
    def __init__(self, base_url: str, api_key: str, timeout: int = 30):
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self.timeout = timeout

    def _curl(self, method: str, path: str, payload: dict | None) -> tuple[int, str]:
        config_lines = [
            f'url = "{self.base_url}{path}"',
            f'request = "{method}"',
            f'header = "Authorization: Bearer {self._api_key}"',
            'header = "Accept: application/json"',
            "compressed",
            "silent",
            "show-error",
            f"max-time = {self.timeout}",
            'write-out = "\\n%{http_code}"',
        ]
        if payload is not None:
            config_lines.append('header = "Content-Type: application/json"')
            body = json.dumps(payload).replace("\\", "\\\\").replace('"', '\\"')
            config_lines.append(f'data = "{body}"')
        proc = subprocess.run(
            ["curl", "-K", "-"],
            input="\n".join(config_lines) + "\n",
            capture_output=True,
            text=True,
            timeout=self.timeout + 10,
        )
        if proc.returncode != 0 and not proc.stdout.strip():
            raise ApiError(0, proc.stderr.strip()[:200] or "curl failed")
        text, _, code = proc.stdout.rpartition("\n")
        try:
            status = int(code)
        except ValueError:
            raise ApiError(0, f"unparsable curl output: {proc.stdout[:200]}")
        return status, text

    def get_json(self, path: str, retries: int = 3) -> dict:
        last: Exception | None = None
        for attempt in range(retries):
            try:
                status, text = self._curl("GET", path, None)
            except (ApiError, subprocess.TimeoutExpired) as exc:
                last = exc
                time.sleep(2 ** attempt)
                continue
            if status == 429:
                raise RateLimited(text)
            if status >= 500:
                last = ApiError(status, text)
                time.sleep(2 ** attempt)
                continue
            if status != 200:
                raise ApiError(status, text)
            return json.loads(text)
        raise last if last else ApiError(0, "GET failed")

    def post_order(self, payload: dict) -> dict:
        """Single attempt, no retry: order placement is not idempotent here."""
        status, text = self._curl("POST", "/v1/orders", payload)
        if status == 429:
            raise RateLimited(text)
        if status not in (200, 201):
            raise ApiError(status, text)
        return json.loads(text) if text.strip() else {}
