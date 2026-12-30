"""Nusantara Steady Basket — live US equities paper-trading bot for predicted.gg.

Designed for make.fun bounty predicted-stocks-week-01 (annualized MPPM gamma=10).
Aims for a small, low-variance positive session by allocating a modest equal-weight
basket across liquid US equities and ETFs, banking small gains early, cutting modest
drawdowns, executing one midday rebalance trim, and flattening before the close.

Uses Python standard library only. Never prints or stores API secrets.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, time as dtime, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


NY_TZ = ZoneInfo("America/New_York")
DEFAULT_API_URL = "https://predicted.gg"
DEFAULT_STATE_PATH = "./bot-state.json"
DEFAULT_SYMBOLS = "SPY,QQQ,AAPL,MSFT,NVDA,AMZN,GOOGL,META,BRK.B,JPM"
DEFAULT_GROSS_FRAC = Decimal("0.04")
DEFAULT_MAX_ORDERS = 40
DEFAULT_POLL_SEC = 120
SIMULATED_EQUITY = Decimal("100000.00")

# Strategy risk & scheduling thresholds (America/New_York)
OPEN_START = dtime(9, 45)
HOLD_START = dtime(10, 15)
REBALANCE_START = dtime(12, 0)
REBALANCE_END = dtime(13, 0)
FLATTEN_START = dtime(15, 30)
STOP_START = dtime(15, 55)
RUN_EXIT_AFTER = dtime(16, 5)

BANK_PNL_FRAC = Decimal("0.0006")      # +0.06% of start-of-day equity
CUT_PNL_FRAC = Decimal("-0.0010")      # -0.10% of start-of-day equity
REBALANCE_TRIM_FRAC = Decimal("0.25")  # 25% trim / top-up
MIN_ORDER_NOTIONAL = Decimal("1.00")

USER_AGENT = "nusantara-steady-basket/1.0"
HTTP_TIMEOUT_SEC = 30
DEFAULT_RETRY_AFTER_SEC = 30
COMMIT8_RE = re.compile(r"^[0-9A-Za-z]{8}$")


@dataclass(frozen=True)
class Config:
    """Runtime configuration parsed from environment variables."""

    api_url: str
    api_key: str
    commit8: str
    state_path: Path
    symbols: list[str]
    gross_frac: Decimal
    start_equity_override: Decimal | None
    max_orders: int
    poll_sec: int
    dry_run: bool


@dataclass(frozen=True)
class Position:
    """Normalized open position snapshot."""

    symbol: str
    qty: Decimal
    market_value: Decimal


class OrderRefusedError(RuntimeError):
    """Raised when predicted.gg refuses an order with HTTP 422."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def log(level: str, message: str) -> None:
    """Emit a UTC-timestamped log line to stdout."""
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"{ts} [{level}] {message}", flush=True)


def now_ny() -> datetime:
    """Return the current timestamp in America/New_York timezone."""
    return datetime.now(NY_TZ)


def to_decimal(value: Any, field_name: str) -> Decimal:
    """Parse a JSON numeric or string value into a Decimal."""
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"Invalid decimal for {field_name}: {value!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"Non-finite decimal for {field_name}: {value!r}")
    return dec


def format_notional(amount: Decimal) -> str:
    """Format a USD notional amount as a 2-decimal-place string rounded down."""
    quantized = amount.quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    return f"{quantized:.2f}"


def format_qty(qty: Decimal) -> str:
    """Format a share quantity as a plain decimal string without exponent."""
    text = format(qty.normalize(), "f") if qty != 0 else "0"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def load_config(require_commit8: bool = True) -> Config:
    """Load and validate bot configuration from environment variables."""
    dry_run = os.environ.get("DRY_RUN", "").strip() == "1"
    api_url = (os.environ.get("PREDICTED_API_URL") or DEFAULT_API_URL).strip().rstrip("/")
    api_key = os.environ.get("CT_API_KEY", "").strip()
    if not dry_run and not api_key:
        raise ValueError("Missing required environment variable: CT_API_KEY")

    commit8 = os.environ.get("RACE_COMMIT8", "").strip()
    if require_commit8 and not COMMIT8_RE.fullmatch(commit8):
        raise ValueError(
            "RACE_COMMIT8 must be an 8-character alphanumeric commit prefix"
        )

    state_path = Path(os.environ.get("BOT_STATE") or DEFAULT_STATE_PATH)

    raw_symbols = os.environ.get("TRADE_SYMBOLS") or DEFAULT_SYMBOLS
    symbols: list[str] = []
    seen: set[str] = set()
    for part in raw_symbols.split(","):
        sym = part.strip().upper()
        if sym and sym not in seen:
            seen.add(sym)
            symbols.append(sym)
    if not symbols:
        raise ValueError("TRADE_SYMBOLS must contain at least one symbol")

    gross_frac = to_decimal(
        os.environ.get("GROSS_FRAC") or DEFAULT_GROSS_FRAC, "GROSS_FRAC"
    )
    if gross_frac <= 0 or gross_frac > Decimal("1"):
        raise ValueError("GROSS_FRAC must be in (0, 1]")

    start_eq_raw = os.environ.get("START_EQUITY", "").strip()
    start_equity_override = (
        to_decimal(start_eq_raw, "START_EQUITY") if start_eq_raw else None
    )
    if start_equity_override is not None and start_equity_override <= 0:
        raise ValueError("START_EQUITY must be positive")

    max_orders = int(os.environ.get("MAX_ORDERS") or DEFAULT_MAX_ORDERS)
    if max_orders <= 0:
        raise ValueError("MAX_ORDERS must be positive")

    poll_sec = int(os.environ.get("POLL_SEC") or DEFAULT_POLL_SEC)
    if poll_sec <= 0:
        raise ValueError("POLL_SEC must be positive")

    return Config(
        api_url=api_url,
        api_key=api_key,
        commit8=commit8,
        state_path=state_path,
        symbols=symbols,
        gross_frac=gross_frac,
        start_equity_override=start_equity_override,
        max_orders=max_orders,
        poll_sec=poll_sec,
        dry_run=dry_run,
    )


def default_state(session_date: str) -> dict[str, Any]:
    """Return a fresh daily state dictionary."""
    return {
        "next_seq": 1,
        "session_date": session_date,
        "start_equity": None,
        "stopped": False,
        "stop_reason": None,
        "exit_mode": None,
        "rebalance_done": False,
        "phase_done": {},
        "orders": [],
    }


def load_state(path: Path, session_date: str) -> dict[str, Any]:
    """Load persisted bot state, rolling daily fields forward on a new NY date."""
    if not path.is_file():
        return default_state(session_date)

    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"State file {path} must contain a JSON object")

    next_seq = max(1, int(raw.get("next_seq", 1)))
    if raw.get("session_date") != session_date:
        state = default_state(session_date)
        state["next_seq"] = next_seq
        return state

    state = default_state(session_date)
    state.update(raw)
    state["next_seq"] = next_seq
    state.setdefault("phase_done", {})
    state.setdefault("orders", [])
    return state


def save_state(path: Path, state: dict[str, Any], dry_run: bool) -> None:
    """Persist bot state atomically unless running in DRY_RUN mode."""
    if dry_run:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(state, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=".bot-state-", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(serialized)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def parse_retry_after(header_value: str | None) -> int:
    """Parse Retry-After seconds from an HTTP header, defaulting to 30s."""
    if not header_value:
        return DEFAULT_RETRY_AFTER_SEC
    try:
        seconds = int(float(header_value.strip()))
    except ValueError:
        return DEFAULT_RETRY_AFTER_SEC
    return max(1, seconds)


def extract_error_reason(raw_body: str) -> str:
    """Extract a concise human-readable refusal reason from an API error body."""
    try:
        parsed = json.loads(raw_body)
    except json.JSONDecodeError:
        return raw_body.strip() or "order_refused"
    if isinstance(parsed, dict):
        for key in ("reason", "message", "error", "detail", "code"):
            val = parsed.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
            if isinstance(val, dict):
                nested = val.get("message") or val.get("reason") or val.get("code")
                if isinstance(nested, str) and nested.strip():
                    return nested.strip()
    return raw_body.strip() or "order_refused"


class PredictedClient:
    """Minimal stdlib HTTP client for the predicted.gg paper-trading API."""

    def __init__(self, api_url: str, api_key: str) -> None:
        self._api_url = api_url.rstrip("/")
        self._api_key = api_key

    def _request(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> Any:
        url = f"{self._api_url}{path}"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"

        for attempt in range(2):
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT_SEC) as resp:
                    raw = resp.read().decode("utf-8")
                    return json.loads(raw) if raw else {}
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")
                if exc.code == 429 and attempt == 0:
                    wait_sec = parse_retry_after(exc.headers.get("Retry-After"))
                    log(
                        "WARN",
                        f"HTTP 429 on {method} {path}; sleeping {wait_sec}s before retry",
                    )
                    time.sleep(wait_sec)
                    continue
                if exc.code == 422 and method == "POST" and path == "/v1/orders":
                    raise OrderRefusedError(extract_error_reason(err_body)) from exc
                raise RuntimeError(
                    f"{method} {path} failed with HTTP {exc.code}: {err_body}"
                ) from exc
            except urllib.error.URLError as exc:
                raise RuntimeError(
                    f"{method} {path} network error: {exc.reason}"
                ) from exc

        raise RuntimeError(f"{method} {path} failed after retry")

    def get_status(self) -> Any:
        """Call GET /v1/status."""
        return self._request("GET", "/v1/status")

    def get_account(self) -> dict[str, Any]:
        """Call GET /v1/account."""
        return self._request("GET", "/v1/account")

    def get_positions(self) -> list[dict[str, Any]]:
        """Call GET /v1/positions and return a normalized list of dicts."""
        data = self._request("GET", "/v1/positions")
        if isinstance(data, list):
            return data
        if isinstance(data, dict) and isinstance(data.get("positions"), list):
            return data["positions"]
        return []

    def get_orders(self, after: int = 0) -> Any:
        """Call GET /v1/orders?after=<after>."""
        return self._request("GET", f"/v1/orders?after={after}")

    def post_order(self, body: dict[str, Any]) -> dict[str, Any]:
        """Call POST /v1/orders."""
        return self._request("POST", "/v1/orders", body=body)

    def delete_order(self, order_id: str) -> Any:
        """Call DELETE /v1/orders/{id}."""
        return self._request("DELETE", f"/v1/orders/{order_id}")


def parse_equity(account: dict[str, Any]) -> Decimal:
    """Extract account equity as Decimal from GET /v1/account payload."""
    if "equity" in account and account["equity"] is not None:
        return to_decimal(account["equity"], "equity")
    if "portfolio_value" in account and account["portfolio_value"] is not None:
        return to_decimal(account["portfolio_value"], "portfolio_value")
    raise ValueError("Account payload missing 'equity'")


def parse_positions(raw_positions: list[dict[str, Any]]) -> list[Position]:
    """Normalize raw API position dicts into Position objects."""
    result: list[Position] = []
    for item in raw_positions:
        if not isinstance(item, dict):
            continue
        symbol = str(item.get("symbol", "")).strip().upper()
        if not symbol:
            continue
        qty = to_decimal(item.get("qty", "0"), f"positions[{symbol}].qty")
        if qty == 0:
            continue
        if item.get("market_value") is not None:
            mv = to_decimal(item["market_value"], f"positions[{symbol}].market_value")
        elif item.get("current_price") is not None:
            mv = qty * to_decimal(
                item["current_price"], f"positions[{symbol}].current_price"
            )
        else:
            mv = Decimal("0")
        result.append(Position(symbol=symbol, qty=qty, market_value=abs(mv)))
    return result


def fetch_snapshot(
    cfg: Config, client: PredictedClient | None
) -> tuple[dict[str, Any], Decimal, list[Position]]:
    """Fetch account and positions, or return simulated data in DRY_RUN mode."""
    if cfg.dry_run:
        account = {
            "equity": f"{SIMULATED_EQUITY:.2f}",
            "cash": f"{SIMULATED_EQUITY:.2f}",
            "simulated": True,
        }
        return account, SIMULATED_EQUITY, []

    if client is None:
        raise RuntimeError("HTTP client required when DRY_RUN is not enabled")
    account = client.get_account()
    equity = parse_equity(account)
    positions = parse_positions(client.get_positions())
    return account, equity, positions


def determine_phase(ny_dt: datetime) -> str:
    """Map an America/New_York timestamp to the active strategy phase."""
    t = ny_dt.time()
    if t < OPEN_START:
        return "wait"
    if t < HOLD_START:
        return "open"
    if t < FLATTEN_START:
        return "hold"
    if t < STOP_START:
        return "flatten"
    return "stop"


def phase_key(phase: str, symbol: str) -> str:
    """Build the state idempotency key for a phase and symbol."""
    return f"{phase}:{symbol}"


def next_client_order_id(cfg: Config, state: dict[str, Any]) -> str:
    """Allocate and persist the next monotonic mf1.<commit8>.<n> order tag."""
    seq = int(state.get("next_seq", 1))
    state["next_seq"] = seq + 1
    save_state(cfg.state_path, state, cfg.dry_run)
    return f"mf1.{cfg.commit8}.{seq}"


def build_market_order_body(
    client_order_id: str,
    symbol: str,
    side: str,
    *,
    notional: Decimal | None = None,
    qty: Decimal | None = None,
) -> dict[str, Any]:
    """Build a predicted.gg stock market order payload with allowed fields only."""
    if (notional is None) == (qty is None):
        raise ValueError("Specify exactly one of notional or qty")
    body: dict[str, Any] = {
        "client_order_id": client_order_id,
        "symbol": symbol,
        "asset_class": "stock",
        "side": side,
        "type": "market",
        "time_in_force": "day",
        "extended_hours": False,
    }
    if notional is not None:
        body["notional"] = format_notional(notional)
    else:
        assert qty is not None
        body["qty"] = format_qty(qty)
    return body


def orders_count(state: dict[str, Any]) -> int:
    """Count orders recorded in today's state toward the MAX_ORDERS cap."""
    return len(state.get("orders", []))


def submit_order(
    cfg: Config,
    client: PredictedClient | None,
    state: dict[str, Any],
    phase: str,
    symbol: str,
    side: str,
    *,
    notional: Decimal | None = None,
    qty: Decimal | None = None,
) -> str:
    """Submit one idempotent market order and record its result in state.

    Returns one of: ``"accepted"``, ``"skipped"``, ``"dry_run"``, ``"cap"``, or ``"error"``.
    """
    key = phase_key(phase, symbol)
    if key in state["phase_done"]:
        log("INFO", f"Skipping already-processed {key} ({state['phase_done'][key]})")
        return "skipped"

    if orders_count(state) >= cfg.max_orders:
        log("WARN", f"MAX_ORDERS cap ({cfg.max_orders}) reached; skipping {key}")
        return "cap"

    cid = next_client_order_id(cfg, state)
    body = build_market_order_body(cid, symbol, side, notional=notional, qty=qty)
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    if cfg.dry_run:
        log("DRY_RUN", f"phase={phase} order={json.dumps(body, sort_keys=True)}")
        state["phase_done"][key] = "dry_run"
        state["orders"].append(
            {
                "client_order_id": cid,
                "phase": phase,
                "symbol": symbol,
                "side": side,
                "status": "dry_run",
                "ts": ts,
            }
        )
        return "dry_run"

    if client is None:
        raise RuntimeError("HTTP client required when DRY_RUN is not enabled")

    try:
        response = client.post_order(body)
    except OrderRefusedError as exc:
        log("WARN", f"HTTP 422 order_refused for {key} ({cid}): {exc.reason}")
        state["phase_done"][key] = "skipped"
        state["orders"].append(
            {
                "client_order_id": cid,
                "phase": phase,
                "symbol": symbol,
                "side": side,
                "status": f"refused:{exc.reason}",
                "ts": ts,
            }
        )
        save_state(cfg.state_path, state, cfg.dry_run)
        return "skipped"
    except RuntimeError as exc:
        log("ERROR", f"Order failed for {key} ({cid}): {exc}")
        return "error"

    order_obj = response.get("order", {}) if isinstance(response, dict) else {}
    status = str(order_obj.get("status", "accepted"))
    state["phase_done"][key] = "accepted"
    state["orders"].append(
        {
            "client_order_id": cid,
            "phase": phase,
            "symbol": symbol,
            "side": side,
            "status": status,
            "ts": ts,
        }
    )
    save_state(cfg.state_path, state, cfg.dry_run)
    detail = f"notional={body['notional']}" if "notional" in body else f"qty={body['qty']}"
    log("INFO", f"Accepted {cid} phase={phase} {side} {symbol} {detail} status={status}")
    return "accepted"


def ensure_start_equity(cfg: Config, state: dict[str, Any], equity: Decimal) -> Decimal:
    """Resolve and persist start-of-day equity, respecting START_EQUITY override."""
    if cfg.start_equity_override is not None:
        if state.get("start_equity") != str(cfg.start_equity_override):
            state["start_equity"] = str(cfg.start_equity_override)
            save_state(cfg.state_path, state, cfg.dry_run)
        return cfg.start_equity_override

    if state.get("start_equity") is None:
        state["start_equity"] = f"{equity:.2f}"
        save_state(cfg.state_path, state, cfg.dry_run)
    return to_decimal(state["start_equity"], "state.start_equity")


def run_open_phase(
    cfg: Config,
    client: PredictedClient | None,
    state: dict[str, Any],
    equity: Decimal,
) -> None:
    """Open equal-weight notional basket totaling GROSS_FRAC of equity."""
    total_notional = equity * cfg.gross_frac
    slice_notional = (total_notional / Decimal(len(cfg.symbols))).quantize(
        Decimal("0.01"), rounding=ROUND_DOWN
    )
    if slice_notional < MIN_ORDER_NOTIONAL:
        log("WARN", f"Computed slice notional {slice_notional} below minimum {MIN_ORDER_NOTIONAL}")
        return

    log(
        "INFO",
        f"Open basket: equity={equity:.2f} gross_frac={cfg.gross_frac} "
        f"symbols={len(cfg.symbols)} slice={slice_notional:.2f}",
    )
    for symbol in cfg.symbols:
        submit_order(
            cfg,
            client,
            state,
            "open",
            symbol,
            "buy",
            notional=slice_notional,
        )


def close_all_positions(
    cfg: Config,
    client: PredictedClient | None,
    state: dict[str, Any],
    phase: str,
    positions: list[Position],
) -> bool:
    """Submit market closing orders for all open positions.

    Returns True when no unattempted actionable positions remain.
    """
    all_handled = True
    for pos in positions:
        side = "sell" if pos.qty > 0 else "buy"
        qty = abs(pos.qty)
        outcome = submit_order(cfg, client, state, phase, pos.symbol, side, qty=qty)
        if outcome in ("error",):
            all_handled = False
    return all_handled


def maybe_rebalance(
    cfg: Config,
    client: PredictedClient | None,
    state: dict[str, Any],
    positions: list[Position],
) -> None:
    """Perform one midday rebalance: sell 25% of largest, buy 25% more of smallest."""
    if state.get("rebalance_done"):
        return

    long_positions = [p for p in positions if p.qty > 0 and p.market_value > 0]
    if len(long_positions) < 2:
        log("INFO", "Skipping rebalance trim: fewer than 2 valued long positions")
        return

    largest = max(long_positions, key=lambda p: (p.market_value, p.symbol))
    smallest = min(long_positions, key=lambda p: (p.market_value, p.symbol))
    if largest.symbol == smallest.symbol:
        log("INFO", "Skipping rebalance trim: largest and smallest symbols match")
        return

    trim_qty = largest.qty * REBALANCE_TRIM_FRAC
    if largest.qty == largest.qty.to_integral_value() and trim_qty >= 1:
        trim_qty = trim_qty.to_integral_value(rounding=ROUND_DOWN)
    else:
        trim_qty = trim_qty.quantize(Decimal("0.000001"), rounding=ROUND_DOWN)

    topup_notional = (smallest.market_value * REBALANCE_TRIM_FRAC).quantize(
        Decimal("0.01"), rounding=ROUND_DOWN
    )

    log(
        "INFO",
        f"Rebalance trim: sell {format_qty(trim_qty)} {largest.symbol} "
        f"(mv={largest.market_value:.2f}), buy {topup_notional:.2f} {smallest.symbol} "
        f"(mv={smallest.market_value:.2f})",
    )

    sell_done = True
    if trim_qty > 0:
        sell_outcome = submit_order(
            cfg, client, state, "rebalance_sell", largest.symbol, "sell", qty=trim_qty
        )
        sell_done = sell_outcome != "error"
    else:
        log("INFO", f"Trim qty rounds to 0 for {largest.symbol}; skipping sell leg")

    buy_done = True
    if topup_notional >= MIN_ORDER_NOTIONAL:
        buy_outcome = submit_order(
            cfg,
            client,
            state,
            "rebalance_buy",
            smallest.symbol,
            "buy",
            notional=topup_notional,
        )
        buy_done = buy_outcome != "error"
    else:
        log("INFO", f"Top-up notional {topup_notional} below minimum; skipping buy leg")

    if sell_done and buy_done:
        state["rebalance_done"] = True
        save_state(cfg.state_path, state, cfg.dry_run)


def run_hold_phase(
    cfg: Config,
    client: PredictedClient | None,
    state: dict[str, Any],
    ny_dt: datetime,
    equity: Decimal,
    start_equity: Decimal,
    positions: list[Position],
) -> None:
    """Monitor day P&L for bank/cut triggers and perform one midday rebalance."""
    pnl = equity - start_equity
    pnl_frac = pnl / start_equity if start_equity > 0 else Decimal("0")
    log(
        "INFO",
        f"Hold check: equity={equity:.2f} start={start_equity:.2f} "
        f"pnl={pnl:+.2f} ({pnl_frac * 100:+.4f}%) positions={len(positions)}",
    )

    exit_mode = state.get("exit_mode")
    if exit_mode is None:
        if pnl_frac >= BANK_PNL_FRAC:
            exit_mode = "bank"
            state["exit_mode"] = exit_mode
            save_state(cfg.state_path, state, cfg.dry_run)
            log("INFO", f"Bank threshold hit ({pnl_frac * 100:+.4f}%); exiting all positions")
        elif pnl_frac <= CUT_PNL_FRAC:
            exit_mode = "cut"
            state["exit_mode"] = exit_mode
            save_state(cfg.state_path, state, cfg.dry_run)
            log("INFO", f"Cut threshold hit ({pnl_frac * 100:+.4f}%); exiting all positions")

    if exit_mode in ("bank", "cut"):
        all_handled = close_all_positions(cfg, client, state, exit_mode, positions)
        if all_handled:
            state["stopped"] = True
            state["stop_reason"] = exit_mode
            save_state(cfg.state_path, state, cfg.dry_run)
            log("INFO", f"Stopped for the day (reason={exit_mode})")
        return

    t = ny_dt.time()
    if REBALANCE_START <= t < REBALANCE_END:
        maybe_rebalance(cfg, client, state, positions)


def run_tick(cfg: Config, client: PredictedClient | None = None) -> dict[str, Any]:
    """Execute one strategy cycle and return the updated state dictionary."""
    ny_dt = now_ny()
    session_date = ny_dt.strftime("%Y-%m-%d")
    phase = determine_phase(ny_dt)
    state = load_state(cfg.state_path, session_date)

    log(
        "INFO",
        f"Tick ny={ny_dt.strftime('%Y-%m-%d %H:%M:%S %Z')} phase={phase} "
        f"dry_run={cfg.dry_run} stopped={state.get('stopped')}",
    )

    if state.get("stopped"):
        log("INFO", f"Bot already stopped for {session_date} (reason={state.get('stop_reason')})")
        return state

    if phase == "wait":
        log("INFO", "Before 09:45 NY; waiting for open window")
        return state

    if phase == "stop":
        state["stopped"] = True
        state["stop_reason"] = state.get("stop_reason") or "after_close"
        save_state(cfg.state_path, state, cfg.dry_run)
        log("INFO", "After 15:55 NY; stopping for the day")
        return state

    _, equity, positions = fetch_snapshot(cfg, client)
    start_equity = ensure_start_equity(cfg, state, equity)

    if phase == "open":
        run_open_phase(cfg, client, state, equity)
    elif phase == "hold":
        run_hold_phase(cfg, client, state, ny_dt, equity, start_equity, positions)
    elif phase == "flatten":
        log("INFO", f"Flatten window: closing {len(positions)} positions")
        all_handled = close_all_positions(cfg, client, state, "flatten", positions)
        if all_handled:
            state["stopped"] = True
            state["stop_reason"] = "flatten"
            save_state(cfg.state_path, state, cfg.dry_run)
            log("INFO", "Flatten complete; stopped for the day")

    return state


def cmd_tick(cfg: Config) -> int:
    """CLI handler for ``bot.py tick``."""
    client = None if cfg.dry_run else PredictedClient(cfg.api_url, cfg.api_key)
    run_tick(cfg, client)
    return 0


def cmd_run(cfg: Config) -> int:
    """CLI handler for ``bot.py run``."""
    client = None if cfg.dry_run else PredictedClient(cfg.api_url, cfg.api_key)
    log("INFO", f"Starting run loop (poll_sec={cfg.poll_sec}, dry_run={cfg.dry_run})")
    while True:
        try:
            state = run_tick(cfg, client)
        except RuntimeError as exc:
            log("ERROR", f"Tick error: {exc}")
            state = {"stopped": False}

        ny_dt = now_ny()
        if state.get("stopped"):
            log("INFO", "Exiting run loop because bot is stopped")
            return 0
        if ny_dt.time() >= RUN_EXIT_AFTER:
            log("INFO", "Exiting run loop after 16:05 NY")
            return 0
        time.sleep(cfg.poll_sec)


def cmd_status(cfg: Config) -> int:
    """CLI handler for ``bot.py status``."""
    ny_dt = now_ny()
    session_date = ny_dt.strftime("%Y-%m-%d")
    state = load_state(cfg.state_path, session_date)
    client = None if cfg.dry_run else PredictedClient(cfg.api_url, cfg.api_key)
    account, equity, positions = fetch_snapshot(cfg, client)

    summary = {
        "ny_time": ny_dt.isoformat(),
        "phase": determine_phase(ny_dt),
        "dry_run": cfg.dry_run,
        "account": {
            "equity": f"{equity:.2f}",
            "cash": str(account.get("cash", "")),
        },
        "positions": [
            {
                "symbol": p.symbol,
                "qty": format_qty(p.qty),
                "market_value": f"{p.market_value:.2f}",
            }
            for p in positions
        ],
        "state": {
            "session_date": state.get("session_date"),
            "next_seq": state.get("next_seq"),
            "start_equity": state.get("start_equity"),
            "stopped": state.get("stopped"),
            "stop_reason": state.get("stop_reason"),
            "rebalance_done": state.get("rebalance_done"),
            "orders_today": len(state.get("orders", [])),
            "phase_done_count": len(state.get("phase_done", {})),
        },
    }
    print(json.dumps(summary, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint supporting ``tick``, ``run``, and ``status``."""
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1 or args[0] not in ("tick", "run", "status"):
        print("Usage: python3 bot.py <tick|run|status>", file=sys.stderr)
        return 2

    command = args[0]
    try:
        cfg = load_config(require_commit8=(command != "status"))
    except ValueError as exc:
        log("ERROR", str(exc))
        return 2

    try:
        if command == "tick":
            return cmd_tick(cfg)
        if command == "run":
            return cmd_run(cfg)
        return cmd_status(cfg)
    except (RuntimeError, ValueError) as exc:
        log("ERROR", str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
