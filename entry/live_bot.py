#!/usr/bin/env python3
"""Dip Bank Crypto Desk — live bot for make.fun predicted-crypto-week-02.

Paper $100,000, crypto perpetuals only, scored by annualized MPPM
(gamma=10) over 8 UTC daily splits. Concentrated momentum with hard
caps, anti-churn adds, owner standing rules implemented exactly:

  1. One forced buy per UTC hour (minute >= 05), minimum $5,000
     notional, ignoring dip rules. The hour is recorded persistently
     BEFORE sending, so a restart never repeats it and a missed or
     blocked hour is never chased double.
  2. Capital-only reserve ledger for forced buys: starts at $100,000,
     debited by forced-buy notional, principal portion returns when
     that forced position closes normally. Take-profit profit and
     profit-lock proceeds never credit the reserve.
  3. Portfolio equity >= $105,000: close 25% of each open position
     once per crossing, re-arm only after equity falls below $105,000,
     proceeds locked. Runs before the forced buy in the same tick.
  4. Never resubmit to chase rank; fixes are local only.

Intraday peak guard: if equity falls >= 2% below the UTC-day peak
while day PnL is still positive, momentum targets are halved for the
rest of that UTC day (gamma=10 punishes giveback). The forced hourly
buy, exits, and daily bank/brake are unchanged.

Secrets: the predicted.gg API key is read from the JSON file named by
PREDICTED_AGENT_FILE (outside the repo) and is never printed or logged.
"""
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------
API_BASE = os.environ.get("PREDICTED_API_BASE", "https://api.predicted.gg")
HL_URL = "https://api.hyperliquid.xyz/info"
COINS = ["BTC", "ETH", "SOL", "XRP", "DOGE", "ZEC", "HYPE", "NEAR", "UNI", "ADA"]
BASKET = ["BTC", "ETH", "SOL", "ZEC", "HYPE", "NEAR"]
MIN_QTY = {
    "BTC": 0.00001, "ETH": 0.0001, "SOL": 0.01, "XRP": 1.0, "DOGE": 1.0,
    "ZEC": 0.01, "HYPE": 0.01, "NEAR": 0.1, "UNI": 0.1, "ADA": 1.0,
}
QTY_PRECISION = {
    "BTC": 5, "ETH": 4, "SOL": 2, "XRP": 0, "DOGE": 0,
    "ZEC": 2, "HYPE": 2, "NEAR": 1, "UNI": 1, "ADA": 0,
}
GROSS_CAP = 300_000.0
PER_NAME_CAP = 150_000.0
MAX_POSITIONS = 3
ENTRY_SLICE = 24_000.0          # one order may open/add at most 25% of equity
FORCED_MIN_USD = 5_000.0
PROFIT_LOCK_EQUITY = 105_000.0
PROFIT_LOCK_FRACTION = 0.25
DAILY_BANK_PCT = 0.05
DAILY_BRAKE_PCT = -0.03
PEAK_GUARD_GIVEBACK_PCT = 0.02   # equity >=2% below day peak triggers
PEAK_GUARD_TARGET_FACTOR = 0.5   # momentum targets halved once latched
EQUITY_BRAKE = 88_000.0
FEE_BRAKE_USD = 400.0
STOP_PCT = -0.05
TRAIL_ARM_PCT = 0.06
TRAIL_GIVEBACK = 0.025
FLIP_MIN_SCORE = 0.02
TIME_STOP_HOURS = 36.0
ADD_COOLDOWN_SEC = 30 * 60
MIN_ADD_USD = 1_000.0
FINAL_FLATTEN_AT = datetime(2027, 1, 4, 21, 30, tzinfo=timezone.utc)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORK_DIR = os.environ.get("BOT_WORK_DIR") or os.path.join(REPO_ROOT, "work")
DRY_RUN = os.environ.get("DRY_RUN") == "1"
COMMIT8 = (os.environ.get("COMMIT8") or "local000")[:8]


def symbol_for(coin):
    return f"{coin}-PERP.HYPERLIQUID"


def coin_of(symbol):
    return str(symbol or "").split("-")[0].upper()


def utcnow():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts > 1e12:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def to_float(value, default=0.0):
    try:
        if value is None or value == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------
# Logging / state / heartbeat / lock
# --------------------------------------------------------------------------
def log(msg):
    line = f"{iso(utcnow())} {'[dry] ' if DRY_RUN else ''}{msg}"
    print(line, flush=True)
    try:
        os.makedirs(WORK_DIR, exist_ok=True)
        with open(os.path.join(WORK_DIR, "bot.log"), "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def default_state():
    return {
        "counter": 0,
        "last_forced_hour": None,
        "last_forced_result": None,
        "capital_reserve_usd": 100_000.0,
        "forced_lots": [],            # [{symbol, qty, principal_usd}]
        "profit_lock_armed": True,
        "day_key": None,
        "day_start_equity": None,
        "day_peak_equity": None,
        "peak_guard_latched": False,
        "fees_day_start": None,
        "halt_day": None,
        "halt_reason": None,
        "peak_pct": {},               # symbol -> peak unrealized fraction
        "opened_at": {},              # symbol -> ISO first-seen time
        "last_add_at": {},            # coin -> ISO last entry/add time
        "dry_run": DRY_RUN,
    }


def state_path():
    name = "live_state.dry.json" if DRY_RUN else "live_state.json"
    return os.path.join(WORK_DIR, name)


def load_state():
    path = state_path()
    state = default_state()
    try:
        with open(path, encoding="utf-8") as fh:
            saved = json.load(fh)
        if isinstance(saved, dict):
            state.update(saved)
    except (OSError, ValueError):
        pass
    state["dry_run"] = DRY_RUN
    return state


def _atomic_write_json(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


def save_state(state):
    """Persist state atomically. A dry run writes its own state file and
    never consumes the live forced-buy hour or reserve; it only seeds a
    pristine live_state.json if none exists yet."""
    _atomic_write_json(state_path(), state)
    if DRY_RUN:
        live_path = os.path.join(WORK_DIR, "live_state.json")
        if not os.path.exists(live_path):
            pristine = default_state()
            pristine["dry_run"] = False
            _atomic_write_json(live_path, pristine)


def write_heartbeat(note=""):
    try:
        os.makedirs(WORK_DIR, exist_ok=True)
        with open(os.path.join(WORK_DIR, "heartbeat.txt"), "w", encoding="utf-8") as fh:
            fh.write(f"{iso(utcnow())} pid={os.getpid()} dry={int(DRY_RUN)} {note}\n")
    except OSError as exc:
        log(f"heartbeat write failed: {exc}")


def acquire_lock():
    """Refuse a second instance. Returns True if we own the lock."""
    os.makedirs(WORK_DIR, exist_ok=True)
    path = os.path.join(WORK_DIR, "bot.lock")
    try:
        with open(path, encoding="utf-8") as fh:
            other = int((fh.read() or "0").strip() or 0)
    except (OSError, ValueError):
        other = 0
    if other and other != os.getpid():
        try:
            os.kill(other, 0)
            log(f"another bot instance is running (pid {other}); refusing to start")
            return False
        except OSError:
            pass  # stale lock
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(str(os.getpid()))
    return True


def release_lock():
    path = os.path.join(WORK_DIR, "bot.lock")
    try:
        with open(path, encoding="utf-8") as fh:
            if (fh.read() or "").strip() == str(os.getpid()):
                os.remove(path)
    except OSError:
        pass


# --------------------------------------------------------------------------
# Pure sizing / decision helpers (unit-checked by --selftest)
# --------------------------------------------------------------------------
def round_qty_down(coin, qty):
    prec = QTY_PRECISION.get(coin, 4)
    factor = 10 ** prec
    return math.floor(qty * factor + 1e-9) / factor


def round_qty_up(coin, qty):
    prec = QTY_PRECISION.get(coin, 4)
    factor = 10 ** prec
    return math.ceil(qty * factor - 1e-9) / factor


def qty_for_notional(coin, price, notional, round_up=False):
    """Qty for a USD notional; never below the instrument minimum.
    round_up=True guarantees notional >= target (forced buy);
    otherwise rounds down so a slice never exceeds its cap."""
    if price <= 0 or notional <= 0:
        return 0.0
    raw = notional / price
    qty = round_qty_up(coin, raw) if round_up else round_qty_down(coin, raw)
    if qty < MIN_QTY.get(coin, 0.0):
        qty = MIN_QTY.get(coin, qty)
    return qty


def format_qty(coin, qty):
    prec = QTY_PRECISION.get(coin, 4)
    text = f"{qty:.{prec}f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def target_for_score(score):
    a = abs(score)
    if a >= 0.06:
        return 150_000.0
    if a >= 0.03:
        return 100_000.0
    return 60_000.0


def peak_guard_triggered(equity, day_peak_equity, day_start_equity):
    """True when equity has given back >= 2% from the UTC-day peak
    while day PnL is still positive (equity above day start)."""
    peak = to_float(day_peak_equity)
    start = to_float(day_start_equity)
    if peak <= 0 or start <= 0 or equity <= start:
        return False
    return (peak - equity) / peak >= PEAK_GUARD_GIVEBACK_PCT - 1e-12


def update_peak_guard(state, equity, day_start_equity):
    """Latch the peak guard for the rest of the UTC day once triggered;
    a later recovery (or day PnL turning negative) does not unlatch it.
    Reset happens with the daily reset in tick(). Returns guard active."""
    if state.get("peak_guard_latched"):
        return True
    if peak_guard_triggered(equity, state.get("day_peak_equity"),
                            day_start_equity):
        state["peak_guard_latched"] = True
        return True
    return False


def guarded_target(target, guard_active):
    return target * PEAK_GUARD_TARGET_FACTOR if guard_active else target


def pick_leader(signals):
    """signals: coin -> {score, ret1h, ret6h, ret24h}. Leader is the
    highest |score| passing the movement threshold, else None."""
    best = None
    for coin, sig in signals.items():
        if abs(sig.get("ret24h", 0.0)) < 0.02 and abs(sig.get("ret6h", 0.0)) < 0.015:
            continue
        if best is None or abs(sig["score"]) > abs(signals[best]["score"]):
            best = coin
    return best


def momentum_score(ret1h, ret6h, ret24h):
    return 0.5 * ret6h + 0.35 * ret24h + 0.15 * ret1h


def slice_room(current_notional, target, gross):
    """USD room for one more entry slice under target/gross/slice caps."""
    return max(0.0, min(ENTRY_SLICE, target - current_notional, GROSS_CAP - gross))


def profit_lock_decision(equity, armed, open_positions):
    """Returns (should_lock, new_armed). One 25% close per crossing of
    $105,000; re-arm only after equity falls back below it."""
    if equity < PROFIT_LOCK_EQUITY:
        return False, True
    if armed and open_positions > 0:
        return True, False
    return False, armed


def forced_block_reason(state, halt_reason, gross, now):
    """Blockers that apply before coin selection. Returns reason or None.
    A blocked forced buy is recorded and never shrunk below $5,000."""
    if now >= FINAL_FLATTEN_AT:
        return "final_flatten"
    if halt_reason:
        return halt_reason
    if to_float(state.get("capital_reserve_usd"), 0.0) < FORCED_MIN_USD:
        return "capital_reserve_insufficient"
    if gross + FORCED_MIN_USD > GROSS_CAP:
        return "gross_cap"
    return None


def reserve_debit(state, symbol, qty, notional):
    state["capital_reserve_usd"] = to_float(state.get("capital_reserve_usd")) - notional
    state.setdefault("forced_lots", []).append(
        {"symbol": symbol, "qty": qty, "principal_usd": notional})


def reserve_credit_on_close(state, symbol, qty_closed, close_notional, reason):
    """Return the principal portion of forced lots closed here.
    Profit-lock proceeds never credit the reserve; take-profit profit
    never credits it either (credit is capped at principal)."""
    lots = state.get("forced_lots") or []
    remaining = qty_closed
    credited = 0.0
    for lot in lots:
        if remaining <= 0:
            break
        if lot.get("symbol") != symbol or to_float(lot.get("qty")) <= 0:
            continue
        part_qty = min(remaining, to_float(lot["qty"]))
        frac = part_qty / to_float(lot["qty"])
        principal_part = to_float(lot.get("principal_usd")) * frac
        if reason != "profit_lock" and qty_closed > 0:
            proceeds_part = close_notional * (part_qty / qty_closed)
            credited += min(principal_part, proceeds_part)
        lot["qty"] = to_float(lot["qty"]) - part_qty
        lot["principal_usd"] = to_float(lot.get("principal_usd")) - principal_part
        remaining -= part_qty
    state["forced_lots"] = [l for l in lots if to_float(l.get("qty")) > 1e-12]
    state["capital_reserve_usd"] = to_float(state.get("capital_reserve_usd")) + credited
    return credited


# --------------------------------------------------------------------------
# HTTP clients
# --------------------------------------------------------------------------
def http_json(method, url, payload=None, headers=None, timeout=20):
    data = None
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
            return resp.status, (json.loads(body) if body.strip() else {})
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(body) if body.strip() else {}
        except ValueError:
            parsed = {"raw": body[:300]}
        return exc.code, parsed


class PredictedClient:
    def __init__(self):
        path = os.environ.get("PREDICTED_AGENT_FILE", "")
        self.api_key = ""
        self.handle = ""
        if path:
            with open(os.path.expanduser(path), encoding="utf-8") as fh:
                agent = json.load(fh)
            self.api_key = str(agent.get("api_key") or "")
            self.handle = str(agent.get("handle") or "")
        if not self.api_key:
            raise RuntimeError("PREDICTED_AGENT_FILE missing or has no api_key")

    def _call(self, method, path, payload=None):
        return http_json(method, API_BASE + path, payload,
                         headers={"Authorization": f"Bearer {self.api_key}"})

    def account(self):
        status, body = self._call("GET", "/v1/account")
        if status >= 400:
            raise RuntimeError(f"GET /v1/account -> {status}: {str(body)[:200]}")
        if isinstance(body, dict):
            for key in ("account", "data"):
                if isinstance(body.get(key), dict):
                    return body[key]
        return body if isinstance(body, dict) else {}

    def _items(self, path):
        status, body = self._call("GET", path)
        if status >= 400:
            raise RuntimeError(f"GET {path} -> {status}: {str(body)[:200]}")
        if isinstance(body, list):
            return body
        if isinstance(body, dict):
            for key in ("items", "positions", "orders", "data", "results"):
                if isinstance(body.get(key), list):
                    return body[key]
        return []

    def positions(self):
        return [normalize_position(p) for p in self._items("/v1/positions")]

    def orders(self):
        return self._items("/v1/orders")

    def place_order(self, payload):
        return self._call("POST", "/v1/orders", payload)


def normalize_position(raw):
    if not isinstance(raw, dict):
        return {"symbol": "", "qty": 0.0, "avg_price": 0.0}
    symbol = str(raw.get("symbol") or raw.get("instrument") or raw.get("ticker") or "")
    qty = 0.0
    for key in ("qty", "quantity", "size", "position_qty", "net_qty", "amount",
                "contracts", "units"):
        if raw.get(key) is not None:
            qty = to_float(raw.get(key))
            break
    side = str(raw.get("side") or raw.get("direction") or "").lower()
    if qty > 0 and side in ("short", "sell"):
        qty = -qty
    avg = 0.0
    for key in ("avg_price", "average_price", "entry_price", "avg_entry_price",
                "cost_basis_price", "open_price", "price"):
        if raw.get(key) is not None:
            avg = to_float(raw.get(key))
            break
    return {"symbol": symbol, "qty": qty, "avg_price": avg}


def fetch_mids():
    status, body = http_json("POST", HL_URL, {"type": "allMids"})
    if status >= 400 or not isinstance(body, dict):
        raise RuntimeError(f"allMids -> {status}")
    return {coin: to_float(body.get(coin)) for coin in COINS if to_float(body.get(coin)) > 0}


def fetch_signals(mids):
    signals = {}
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - 26 * 3600 * 1000
    for coin in COINS:
        try:
            status, candles = http_json("POST", HL_URL, {
                "type": "candleSnapshot",
                "req": {"coin": coin, "interval": "1h",
                        "startTime": start_ms, "endTime": now_ms},
            })
            if status >= 400 or not isinstance(candles, list) or len(candles) < 8:
                continue
            closes = [to_float(c.get("c")) for c in candles if isinstance(c, dict)]
            closes = [c for c in closes if c > 0]
            if len(closes) < 8:
                continue
            last = closes[-1]

            def ret(hours_ago):
                idx = max(0, len(closes) - 1 - hours_ago)
                return last / closes[idx] - 1.0 if closes[idx] > 0 else 0.0

            r1, r6, r24 = ret(1), ret(6), ret(24)
            signals[coin] = {
                "score": momentum_score(r1, r6, r24),
                "ret1h": r1, "ret6h": r6, "ret24h": r24,
                "price": mids.get(coin) or last,
            }
        except Exception as exc:  # one bad coin must not kill the tick
            log(f"signal fetch failed for {coin}: {exc}")
    return signals


# --------------------------------------------------------------------------
# Bot
# --------------------------------------------------------------------------
class Bot:
    def __init__(self, client, state):
        self.client = client
        self.state = state
        self.sent_this_tick = set()   # (symbol, side) anti-duplicate

    # -- order plumbing ----------------------------------------------------
    def next_tag(self):
        self.state["counter"] = int(self.state.get("counter") or 0) + 1
        return f"mf1.{COMMIT8}.{self.state['counter']}"

    def duplicate_pending(self, orders, symbol, side, now):
        if (symbol, side) in self.sent_this_tick:
            return True
        for order in orders or []:
            if not isinstance(order, dict):
                continue
            if str(order.get("symbol") or "") != symbol:
                continue
            if str(order.get("side") or "").lower() != side:
                continue
            status = str(order.get("status") or order.get("state") or "").lower()
            if status and status not in ("open", "pending", "accepted", "new",
                                         "partially_filled", "working", "queued"):
                continue
            created = parse_time(order.get("created_at") or order.get("createdAt")
                                 or order.get("timestamp") or order.get("time"))
            if created is None or (now - created) <= timedelta(minutes=10):
                return True
        return False

    def send_order(self, orders, symbol, side, qty_text, reason, now,
                   closing=False):
        """Send one market order. Returns True if accepted (or dry-run
        intended). Rejection is logged; there is no retry loop."""
        if self.duplicate_pending(orders, symbol, side, now):
            log(f"skip duplicate pending {side} {qty_text} {symbol} ({reason})")
            return False
        tag = self.next_tag()
        payload = {
            "symbol": symbol,
            "side": side,
            "qty": qty_text,
            "type": "market",
            "asset_class": "crypto",
            "client_order_id": tag,
            "time_in_force": "gtc",
        }
        if closing:
            payload["position_effect"] = "close"
        save_state(self.state)  # counter/tag durable before sending
        self.sent_this_tick.add((symbol, side))
        if DRY_RUN:
            log(f"DRY intended order {side} {qty_text} {symbol} tag={tag} ({reason})")
            return True
        try:
            status, body = self.client.place_order(payload)
        except Exception as exc:
            log(f"order error {side} {qty_text} {symbol} tag={tag} ({reason}): {exc}")
            return False
        if status >= 400:
            log(f"order rejected {side} {qty_text} {symbol} tag={tag} "
                f"({reason}): HTTP {status} {str(body)[:200]}")
            return False
        log(f"order accepted {side} {qty_text} {symbol} tag={tag} ({reason})")
        return True

    def close_position(self, orders, pos, price, fraction, reason, now):
        coin = coin_of(pos["symbol"])
        qty_abs = abs(pos["qty"])
        if qty_abs <= 0:
            return False
        if fraction >= 1.0:
            close_qty = qty_abs
            qty_text = f"{qty_abs:.8f}".rstrip("0").rstrip(".")
        else:
            close_qty = round_qty_down(coin, qty_abs * fraction)
            if close_qty <= 0:
                close_qty = min(qty_abs, MIN_QTY.get(coin, qty_abs))
            qty_text = format_qty(coin, close_qty)
        side = "sell" if pos["qty"] > 0 else "buy"
        ok = self.send_order(orders, pos["symbol"], side, qty_text, reason,
                             now, closing=True)
        if ok:
            credited = reserve_credit_on_close(
                self.state, pos["symbol"], close_qty, close_qty * price, reason)
            if credited:
                log(f"reserve principal returned ${credited:,.2f} "
                    f"-> ${to_float(self.state['capital_reserve_usd']):,.2f}")
            if fraction >= 1.0:
                self.state["peak_pct"].pop(pos["symbol"], None)
                self.state["opened_at"].pop(pos["symbol"], None)
            save_state(self.state)
        return ok

    def flatten_all(self, orders, positions, prices, reason, now):
        for pos in positions:
            price = prices.get(coin_of(pos["symbol"])) or pos["avg_price"]
            self.close_position(orders, pos, price, 1.0, reason, now)

    # -- forced hourly buy ---------------------------------------------------
    def forced_buy(self, orders, positions, prices, signals, leader,
                   halt_reason, gross, now):
        hour_key = now.strftime("%Y-%m-%dT%H")
        if now.minute < 5 or self.state.get("last_forced_hour") == hour_key:
            return
        # Record the hour persistently BEFORE sending or blocking, so a
        # restart never repeats it and it is never chased double.
        self.state["last_forced_hour"] = hour_key
        self.state["last_forced_result"] = "pending"
        save_state(self.state)

        def blocked(reason):
            self.state["last_forced_result"] = f"blocked:{reason}"
            save_state(self.state)
            log(f"forced buy blocked hour={hour_key} reason={reason}")

        reason = forced_block_reason(self.state, halt_reason, gross, now)
        if reason:
            blocked(reason)
            return

        preferred = leader if (leader and signals[leader]["score"] > 0) else "BTC"
        candidates = [preferred] + [c for c in BASKET if c != preferred]
        by_symbol = {p["symbol"]: p for p in positions}
        chosen = None
        saw_per_name_cap = False
        saw_max_positions = False
        for coin in candidates:
            price = prices.get(coin) or (signals.get(coin) or {}).get("price") or 0.0
            if price <= 0:
                continue
            qty = qty_for_notional(coin, price, FORCED_MIN_USD, round_up=True)
            notional = qty * price
            pos = by_symbol.get(symbol_for(coin))
            current = abs(pos["qty"]) * price if pos else 0.0
            if current + notional > PER_NAME_CAP:
                saw_per_name_cap = True
                continue
            if pos is None and len(positions) >= MAX_POSITIONS:
                saw_max_positions = True
                continue
            if gross + notional > GROSS_CAP:
                blocked("gross_cap")
                return
            chosen = (coin, price, qty, notional)
            break
        if chosen is None:
            if saw_per_name_cap and not saw_max_positions:
                blocked("per_name_cap")
            elif saw_max_positions:
                blocked("max_positions")
            else:
                blocked("no_price")
            return

        coin, price, qty, notional = chosen
        symbol = symbol_for(coin)
        if self.duplicate_pending(orders, symbol, "buy", now):
            blocked("duplicate_pending")
            return
        # Debit the capital-only reserve before sending; refund on reject.
        reserve_debit(self.state, symbol, qty, notional)
        save_state(self.state)
        ok = self.send_order(orders, symbol, "buy", format_qty(coin, qty),
                             f"forced_hourly ${notional:,.2f}", now)
        if ok:
            self.state["last_forced_result"] = f"bought:{coin}:${notional:.2f}"
            self.state["last_add_at"][coin] = iso(now)
            log(f"forced buy {coin} ${notional:,.2f} reserve left "
                f"${to_float(self.state['capital_reserve_usd']):,.2f}")
        else:
            reserve_credit_on_close(self.state, symbol, qty, notional,
                                    "forced_rejected_refund")
            self.state["last_forced_result"] = "blocked:order_rejected"
            log("forced buy rejected; reserve debit refunded")
        save_state(self.state)

    # -- momentum entries ----------------------------------------------------
    def momentum_entries(self, orders, positions, prices, signals, leader,
                         gross, now, peak_guard=False):
        if not leader:
            log("no momentum leader above threshold; no entries")
            return
        ranked = sorted(signals, key=lambda c: abs(signals[c]["score"]),
                        reverse=True)
        picks = [leader]
        for coin in ranked:
            if coin == leader:
                continue
            sig = signals[coin]
            if (abs(sig["score"]) >= 0.6 * abs(signals[leader]["score"])
                    and (abs(sig["ret24h"]) >= 0.02 or abs(sig["ret6h"]) >= 0.015)):
                picks.append(coin)
                break
        by_symbol = {p["symbol"]: p for p in positions}
        open_count = len(positions)
        for idx, coin in enumerate(picks):
            sig = signals[coin]
            target = target_for_score(sig["score"])
            if idx == 1:
                target = target_for_score(signals[leader]["score"]) / 2.0
            target = guarded_target(target, peak_guard)
            price = prices.get(coin) or sig.get("price") or 0.0
            if price <= 0:
                continue
            symbol = symbol_for(coin)
            pos = by_symbol.get(symbol)
            direction = 1 if sig["score"] > 0 else -1
            if pos and ((pos["qty"] > 0) != (direction > 0)):
                log(f"skip {coin}: open position opposite to signal")
                continue
            current = abs(pos["qty"]) * price if pos else 0.0
            room = slice_room(current, target, gross)
            if room < MIN_ADD_USD:
                log(f"skip {coin}: room ${room:,.0f} to target ${target:,.0f} "
                    f"(current ${current:,.0f}, gross ${gross:,.0f})")
                continue
            if pos is None and open_count >= MAX_POSITIONS:
                log(f"skip {coin}: max {MAX_POSITIONS} positions open")
                continue
            last_add = parse_time(self.state["last_add_at"].get(coin))
            if last_add and (now - last_add).total_seconds() < ADD_COOLDOWN_SEC:
                log(f"skip {coin}: add cooldown (anti-churn 30m)")
                continue
            qty = qty_for_notional(coin, price, room, round_up=False)
            notional = qty * price
            if qty <= 0 or notional < MIN_ADD_USD or notional > ENTRY_SLICE + 1:
                log(f"skip {coin}: slice qty {qty} notional ${notional:,.0f} invalid")
                continue
            side = "buy" if direction > 0 else "sell"
            if self.send_order(orders, symbol, side, format_qty(coin, qty),
                               f"momentum score={sig['score']:+.2%} "
                               f"target=${target:,.0f} slice=${notional:,.0f}", now):
                self.state["last_add_at"][coin] = iso(now)
                gross += notional
                if pos is None:
                    open_count += 1
                save_state(self.state)

    # -- one tick --------------------------------------------------------------
    def tick(self):
        now = utcnow()
        self.sent_this_tick = set()
        account = self.client.account()
        equity = to_float(account.get("equity"))
        fees_total = to_float(account.get("fees_total"))
        positions = [p for p in self.client.positions()
                     if p["symbol"] and abs(p["qty"]) > 0]
        try:
            orders = self.client.orders()
        except Exception as exc:
            log(f"orders fetch failed, treating as none: {exc}")
            orders = []
        prices = fetch_mids()
        signals = fetch_signals(prices)
        leader = pick_leader(signals)
        gross = sum(abs(p["qty"]) * (prices.get(coin_of(p["symbol"]))
                                     or p["avg_price"]) for p in positions)
        log(f"tick equity=${equity:,.2f} cash=${to_float(account.get('cash')):,.2f} "
            f"fees_total=${fees_total:,.2f} positions={len(positions)} "
            f"gross=${gross:,.0f} leader={leader or '-'} "
            + (f"score={signals[leader]['score']:+.2%}" if leader else ""))
        for p in positions:
            log(f"  position {p['symbol']} qty={p['qty']} avg={p['avg_price']}")
        write_heartbeat(f"equity={equity:.2f} positions={len(positions)}")

        # Position bookkeeping: first-seen time + peak unrealized %.
        live_symbols = set()
        for pos in positions:
            live_symbols.add(pos["symbol"])
            self.state["opened_at"].setdefault(pos["symbol"], iso(now))
            price = prices.get(coin_of(pos["symbol"])) or pos["avg_price"]
            if pos["avg_price"] > 0 and price > 0:
                pct = ((price - pos["avg_price"]) / pos["avg_price"]
                       if pos["qty"] > 0
                       else (pos["avg_price"] - price) / pos["avg_price"])
                peak = to_float(self.state["peak_pct"].get(pos["symbol"]), pct)
                self.state["peak_pct"][pos["symbol"]] = max(peak, pct)
        for symbol in list(self.state["opened_at"]):
            if symbol not in live_symbols:
                self.state["opened_at"].pop(symbol, None)
                self.state["peak_pct"].pop(symbol, None)

        # Daily (UTC) reset.
        day_key = now.strftime("%Y-%m-%d")
        new_day = self.state.get("day_key") != day_key
        if new_day:
            self.state["day_key"] = day_key
            self.state["day_start_equity"] = equity
            self.state["day_peak_equity"] = equity
            self.state["peak_guard_latched"] = False
            self.state["fees_day_start"] = fees_total
            self.state["halt_day"] = None
            self.state["halt_reason"] = None
            log(f"new UTC day {day_key}: day_start_equity=${equity:,.2f}")
        day_start = to_float(self.state.get("day_start_equity"), equity) or equity
        fees_today = fees_total - to_float(self.state.get("fees_day_start"), fees_total)
        day_pnl_pct = (equity - day_start) / day_start if day_start else 0.0

        # Intraday peak guard: track the UTC-day equity peak; once equity
        # gives back >= 2% from it while day PnL is still positive, latch
        # halved momentum targets for the rest of the day. Forced buy,
        # exits and daily bank/brake below are unaffected.
        prev_peak = to_float(self.state.get("day_peak_equity"))
        day_peak = max(prev_peak, equity) if prev_peak > 0 else equity
        self.state["day_peak_equity"] = day_peak
        was_latched = bool(self.state.get("peak_guard_latched"))
        peak_guard = update_peak_guard(self.state, equity, day_start)
        if peak_guard and not was_latched:
            log(f"peak guard latched: equity ${equity:,.2f} is "
                f"{(day_peak - equity) / day_peak:.2%} below day peak "
                f"${day_peak:,.2f} with day PnL {day_pnl_pct:+.2%}; "
                f"momentum targets halved for the rest of {day_key}")
        elif peak_guard:
            log(f"peak guard active: day peak ${day_peak:,.2f}, "
                f"momentum targets halved")
        if new_day or day_peak != prev_peak or peak_guard != was_latched:
            save_state(self.state)

        halt_reason = (self.state.get("halt_reason")
                       if self.state.get("halt_day") == day_key else None)

        def set_halt(reason):
            nonlocal halt_reason
            halt_reason = reason
            self.state["halt_day"] = day_key
            self.state["halt_reason"] = reason
            save_state(self.state)

        # Final flatten before the race deadline.
        if now >= FINAL_FLATTEN_AT:
            log("final flatten window: closing everything, no new entries")
            self.flatten_all(orders, positions, prices, "final_flatten", now)
            self.forced_buy(orders, [], prices, signals, leader,
                            "final_flatten", 0.0, now)
            save_state(self.state)
            return

        # Daily bank / brakes.
        flattened = False
        if day_pnl_pct >= DAILY_BANK_PCT:
            if halt_reason != "daily_bank":
                log(f"daily bank: day PnL {day_pnl_pct:+.2%} >= +5%; flatten + halt")
            set_halt("daily_bank")
            self.flatten_all(orders, positions, prices, "daily_bank", now)
            flattened = True
        elif day_pnl_pct <= DAILY_BRAKE_PCT:
            if halt_reason != "daily_brake":
                log(f"daily brake: day PnL {day_pnl_pct:+.2%} <= -3%; flatten + halt")
            set_halt("daily_brake")
            self.flatten_all(orders, positions, prices, "daily_brake", now)
            flattened = True
        elif equity < EQUITY_BRAKE:
            if halt_reason != "equity_brake":
                log(f"equity brake: equity ${equity:,.2f} < $88,000; flatten + halt")
            set_halt("equity_brake")
            self.flatten_all(orders, positions, prices, "equity_brake", now)
            flattened = True
        elif fees_today > FEE_BRAKE_USD and halt_reason is None:
            log(f"fee brake: fees today ${fees_today:,.2f} > $400; halt entries")
            set_halt("fee_brake")

        if flattened:
            positions = []
            gross = 0.0
        else:
            # Exits: stop, trailing take-profit, momentum flip, time stop.
            remaining = []
            for pos in positions:
                coin = coin_of(pos["symbol"])
                price = prices.get(coin) or pos["avg_price"]
                reason = None
                if pos["avg_price"] > 0 and price > 0:
                    pct = ((price - pos["avg_price"]) / pos["avg_price"]
                           if pos["qty"] > 0
                           else (pos["avg_price"] - price) / pos["avg_price"])
                    peak = to_float(self.state["peak_pct"].get(pos["symbol"]), pct)
                    if pct <= STOP_PCT:
                        reason = f"stop {pct:+.2%}"
                    elif peak >= TRAIL_ARM_PCT and pct <= peak - TRAIL_GIVEBACK:
                        reason = f"trailing_tp peak={peak:+.2%} now={pct:+.2%}"
                if reason is None and coin in signals:
                    score = signals[coin]["score"]
                    if abs(score) >= FLIP_MIN_SCORE and ((score > 0) != (pos["qty"] > 0)):
                        reason = f"momentum_flip score={score:+.2%}"
                if reason is None:
                    opened = parse_time(self.state["opened_at"].get(pos["symbol"]))
                    if opened and (now - opened) >= timedelta(hours=TIME_STOP_HOURS):
                        reason = "time_stop_36h"
                if reason and self.close_position(orders, pos, price, 1.0,
                                                  reason, now):
                    gross -= abs(pos["qty"]) * price
                else:
                    remaining.append(pos)
            positions = remaining

            # Portfolio +5% profit lock, before the forced buy.
            should_lock, new_armed = profit_lock_decision(
                equity, bool(self.state.get("profit_lock_armed", True)),
                len(positions))
            self.state["profit_lock_armed"] = new_armed
            if should_lock:
                log(f"profit lock: equity ${equity:,.2f} >= $105,000; "
                    f"closing 25% of each position, proceeds locked")
                save_state(self.state)  # disarmed durably before sending
                for pos in positions:
                    price = prices.get(coin_of(pos["symbol"])) or pos["avg_price"]
                    self.close_position(orders, pos, price,
                                        PROFIT_LOCK_FRACTION, "profit_lock", now)

        # Owner rule 1+2: forced hourly buy (records blocked reasons).
        self.forced_buy(orders, positions, prices, signals, leader,
                        halt_reason, max(gross, 0.0), now)

        # Momentum entries, unless halted for the day.
        if halt_reason:
            log(f"entries halted today: {halt_reason}")
        else:
            self.momentum_entries(orders, positions, prices, signals,
                                  leader, max(gross, 0.0), now,
                                  peak_guard=peak_guard)
        save_state(self.state)
        write_heartbeat(f"equity={equity:.2f} positions={len(positions)} done")


# --------------------------------------------------------------------------
# Self-test (offline, fake data)
# --------------------------------------------------------------------------
def selftest():
    checks = []

    def check(name, cond):
        checks.append(cond)
        print(f"{'PASS' if cond else 'FAIL'} {name}")

    # Sizing: forced qty rounds up to at least $5,000.
    q = qty_for_notional("BTC", 100_000.0, 5_000.0, round_up=True)
    check("forced qty notional >= 5000", q * 100_000.0 >= 5_000.0)
    q = qty_for_notional("NEAR", 3.33, 5_000.0, round_up=True)
    check("forced qty rounds up (NEAR)", q * 3.33 >= 5_000.0)
    # Entry slice rounds down, never above $24,000.
    q = qty_for_notional("ETH", 3_333.0, 24_000.0, round_up=False)
    check("slice qty notional <= 24000", q * 3_333.0 <= 24_000.0)
    check("qty never below min", qty_for_notional("ADA", 10_000.0, 5.0) >= 1.0)
    check("format_qty trims", format_qty("BTC", 0.05) == "0.05")

    # Targets by score strength.
    check("target strong 150k", target_for_score(0.07) == 150_000.0)
    check("target medium 100k", target_for_score(-0.04) == 100_000.0)
    check("target weak 60k", target_for_score(0.01) == 60_000.0)

    # Intraday peak guard: day start $100k, day peak $105k.
    check("peak guard inactive above threshold",
          not peak_guard_triggered(103_500.0, 105_000.0, 100_000.0)
          and guarded_target(150_000.0, False) == 150_000.0)
    check("peak guard active at exactly 2% giveback, day PnL positive",
          peak_guard_triggered(102_900.0, 105_000.0, 100_000.0)
          and guarded_target(150_000.0, True) == 75_000.0)
    check("peak guard active beyond 2% giveback",
          peak_guard_triggered(101_000.0, 105_000.0, 100_000.0))
    check("peak guard inactive when day PnL negative",
          not peak_guard_triggered(103_000.0, 106_000.0, 104_000.0))
    check("peak guard inactive when day PnL zero",
          not peak_guard_triggered(100_000.0, 103_000.0, 100_000.0))
    check("peak guard inactive without a day peak",
          not peak_guard_triggered(101_000.0, None, 100_000.0))
    guard_state = default_state()
    guard_state["day_peak_equity"] = 105_000.0
    check("peak guard latches for rest of day",
          update_peak_guard(guard_state, 102_900.0, 100_000.0)
          and update_peak_guard(guard_state, 104_900.0, 100_000.0)
          and guard_state["peak_guard_latched"] is True)

    # Leader selection: threshold + direction.
    sigs = {
        "BTC": {"score": 0.01, "ret1h": 0.0, "ret6h": 0.005, "ret24h": 0.01},
        "ZEC": {"score": -0.08, "ret1h": -0.01, "ret6h": -0.04, "ret24h": -0.09},
        "SOL": {"score": 0.03, "ret1h": 0.01, "ret6h": 0.02, "ret24h": 0.03},
    }
    check("leader is strongest above threshold", pick_leader(sigs) == "ZEC")
    check("no leader below threshold",
          pick_leader({"BTC": sigs["BTC"]}) is None)
    check("momentum score weights",
          abs(momentum_score(0.01, 0.02, 0.03) - 0.022) < 1e-9)

    # Slice room respects target, gross cap and slice cap.
    check("slice room capped at 24k", slice_room(0, 150_000, 0) == 24_000.0)
    check("slice room target", slice_room(140_000, 150_000, 140_000) == 10_000.0)
    check("slice room gross cap", slice_room(0, 150_000, 290_000) == 10_000.0)
    check("slice room zero at cap", slice_room(150_000, 150_000, 300_000) == 0.0)

    # Profit lock: once per crossing, re-arm below $105k.
    lock, armed = profit_lock_decision(106_000, True, 2)
    check("profit lock fires at >=105k armed", lock and not armed)
    lock, armed = profit_lock_decision(107_000, False, 2)
    check("profit lock does not repeat", not lock and not armed)
    lock, armed = profit_lock_decision(104_000, False, 2)
    check("profit lock re-arms below 105k", not lock and armed)
    lock, armed = profit_lock_decision(106_000, True, 0)
    check("profit lock stays armed when flat", not lock and armed)

    # Forced-buy blockers.
    state = default_state()
    now = datetime(2026, 12, 30, 12, 10, tzinfo=timezone.utc)
    check("forced ok when funded", forced_block_reason(state, None, 0, now) is None)
    state["capital_reserve_usd"] = 4_999.0
    check("forced blocked reserve",
          forced_block_reason(state, None, 0, now) == "capital_reserve_insufficient")
    state["capital_reserve_usd"] = 100_000.0
    check("forced blocked daily_bank",
          forced_block_reason(state, "daily_bank", 0, now) == "daily_bank")
    check("forced blocked gross cap",
          forced_block_reason(state, None, 296_000, now) == "gross_cap")
    late = datetime(2027, 1, 4, 21, 35, tzinfo=timezone.utc)
    check("forced blocked final flatten",
          forced_block_reason(state, None, 0, late) == "final_flatten")

    # Reserve ledger: debit, principal-only return, profit-lock locked.
    state = default_state()
    reserve_debit(state, symbol_for("BTC"), 0.05, 5_000.0)
    check("reserve debited", state["capital_reserve_usd"] == 95_000.0)
    credited = reserve_credit_on_close(state, symbol_for("BTC"), 0.05,
                                       6_000.0, "trailing_tp")
    check("TP returns principal only, profit not credited",
          credited == 5_000.0 and state["capital_reserve_usd"] == 100_000.0)
    reserve_debit(state, symbol_for("ETH"), 2.0, 5_000.0)
    credited = reserve_credit_on_close(state, symbol_for("ETH"), 0.5,
                                       1_400.0, "profit_lock")
    check("profit-lock proceeds never credit reserve",
          credited == 0.0 and state["capital_reserve_usd"] == 95_000.0)
    credited = reserve_credit_on_close(state, symbol_for("ETH"), 1.5,
                                       3_000.0, "stop")
    check("loss close returns only recovered principal",
          credited == 3_000.0 and state["capital_reserve_usd"] == 98_000.0)

    print(f"selftest: {sum(checks)}/{len(checks)} passed")
    return 0 if all(checks) else 1


# --------------------------------------------------------------------------
def main(argv):
    if "--selftest" in argv:
        return selftest()
    tick_sec = max(10, int(to_float(os.environ.get("TICK_SEC"), 300)) or 300)
    once = os.environ.get("ONCE") == "1"
    if not acquire_lock():
        return 2
    try:
        client = PredictedClient()
        state = load_state()
        log(f"starting dip-bank-crypto-desk handle={client.handle or '-'} "
            f"commit8={COMMIT8} tick={tick_sec}s dry={DRY_RUN} once={once} "
            f"reserve=${to_float(state['capital_reserve_usd']):,.2f} "
            f"last_forced_hour={state.get('last_forced_hour')}")
        bot = Bot(client, state)
        while True:
            try:
                bot.tick()
            except Exception as exc:  # loop must survive API/network faults
                log(f"tick failed: {type(exc).__name__}: {exc}")
                write_heartbeat(f"tick_error={type(exc).__name__}")
            if once:
                break
            time.sleep(tick_sec)
        return 0
    finally:
        release_lock()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
