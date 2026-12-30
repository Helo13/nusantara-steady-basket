"""Bind-by-receipt script for make.fun bounty predicted-stocks-week-01.

Computes the deterministic bind nonce, posts a resting BTC-USD crypto limit buy
order on predicted.gg, and writes ``PREDICTED.json`` at the repository root.
Uses Python standard library only and never logs API keys.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


DEFAULT_COMPETITION_SLUG = "predicted-stocks-week-01"
DEFAULT_API_URL = "https://predicted.gg"
USER_AGENT = "nusantara-steady-basket/1.0"
HTTP_TIMEOUT_SEC = 30
DEFAULT_RETRY_AFTER_SEC = 30


def log(level: str, message: str) -> None:
    """Write a UTC-timestamped log line to stderr."""
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{ts} [{level}] {message}", file=sys.stderr, flush=True)


def require_env(name: str) -> str:
    """Return a non-empty environment variable or exit with an error."""
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError(f"Missing required environment variable: {name}")
    return value


def compute_bind_nonce(slug: str, makefun_account_id: str, agent_id: str) -> str:
    """Compute the predicted.gg bind-by-receipt client_order_id nonce.

    Format: ``mf1:`` + first 40 chars of lowercase unpadded base32 of
    ``sha256("makefun predicted bind v1\\n" + slug + "\\n" + account_id + "\\n" + agent_id)``.
    """
    payload = (
        f"makefun predicted bind v1\n{slug}\n{makefun_account_id}\n{agent_id}"
    ).encode("utf-8")
    digest = hashlib.sha256(payload).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return f"mf1:{encoded[:40]}"


def parse_retry_after(header_value: str | None) -> int:
    """Parse Retry-After seconds from an HTTP header value."""
    if not header_value:
        return DEFAULT_RETRY_AFTER_SEC
    try:
        seconds = int(float(header_value.strip()))
    except ValueError:
        return DEFAULT_RETRY_AFTER_SEC
    return max(1, seconds)


def post_order(api_url: str, api_key: str, body: dict[str, Any]) -> dict[str, Any]:
    """POST an order payload to predicted.gg, retrying once on HTTP 429."""
    url = f"{api_url.rstrip('/')}/v1/orders"
    data = json.dumps(body).encode("utf-8")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }

    for attempt in range(2):
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            if exc.code == 429 and attempt == 0:
                wait_sec = parse_retry_after(exc.headers.get("Retry-After"))
                log("WARN", f"HTTP 429 rate limited; sleeping {wait_sec}s before retry")
                time.sleep(wait_sec)
                continue
            raise RuntimeError(
                f"POST /v1/orders failed with HTTP {exc.code}: {err_body}"
            ) from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"POST /v1/orders network error: {exc.reason}") from exc

    raise RuntimeError("POST /v1/orders failed after retry")


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON payload atomically to path with mode 0644."""
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".predicted-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(serialized)
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def main() -> int:
    """Execute the bind-by-receipt flow and write PREDICTED.json."""
    try:
        api_key = require_env("CT_API_KEY")
        makefun_account_id = require_env("MAKEFUN_ACCOUNT_ID")
        agent_id = require_env("PREDICTED_AGENT_ID")
        handle = require_env("PREDICTED_AGENT_HANDLE")
    except ValueError as exc:
        log("ERROR", str(exc))
        return 2

    slug = os.environ.get("COMPETITION_SLUG", DEFAULT_COMPETITION_SLUG).strip() or DEFAULT_COMPETITION_SLUG
    api_url = os.environ.get("PREDICTED_API_URL", DEFAULT_API_URL).strip() or DEFAULT_API_URL

    nonce = compute_bind_nonce(slug, makefun_account_id, agent_id)
    log("INFO", f"Computed bind client_order_id={nonce} for slug={slug}")

    order_body = {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    }

    try:
        response = post_order(api_url, api_key, order_body)
    except RuntimeError as exc:
        log("ERROR", str(exc))
        return 1

    if not isinstance(response, dict) or "order" not in response or "receipt" not in response:
        log("ERROR", "Unexpected API response: missing 'order' or 'receipt' fields")
        return 1

    out_path = Path(__file__).resolve().parent / "PREDICTED.json"
    record = {
        "handle": handle,
        "order": response["order"],
        "receipt": response["receipt"],
    }
    write_json_atomic(out_path, record)
    log("INFO", f"Wrote {out_path} successfully")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
