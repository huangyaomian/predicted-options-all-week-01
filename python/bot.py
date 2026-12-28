"""Defined Risk Theta — live bot shell for predicted-options-all-week-01.

Runs outside the make.fun sandbox on the operator's machine (cron, ONCE=1
per tick, or a long-running loop). All policy lives in strategy.py; this
file is transport + reconciliation + persistence only.

Transport is curl via subprocess for every HTTP call (this VM's urllib
truncates large responses). The API key is passed through curl's stdin
config file, never in argv, never logged. GETs retry; order POSTs are
single-shot — an ambiguous POST is reconciled against /v1/positions on the
next tick instead of being retried into a duplicate.

Quotes: predicted.gg serves none. Deribit contracts use Deribit's public
ticker (best bid/ask + index). US listed options have no free keyless
option-chain quote we could verify (Yahoo's options endpoint answers
"Invalid Crumb" unauthenticated), so the US leg is deliberately minimal:
one SPY contract, strike chosen from the Yahoo chart spot with a
conservative Black-Scholes premium estimate capped by the same 0.5%
budget, only inside the NYSE session, with the venue's own >10%-spread
refusal as a backstop and mark-based stop-loss after the fill. See README.

Environment:
  CT_API_KEY      predicted.gg agent key (required unless DRY_RUN=1)
  RACE_COMMIT8    first 8 hex of the submitted commit (required)
  BOT_STATE_PATH  state JSON path (default: bot_state.json beside this file)
  DRY_RUN=1       print would-be orders, never POST
  ONCE=1          one tick and exit (cron mode)
  POLL_INTERVAL_SEC  loop interval when not ONCE (default 900)
  PREDICTED_API_URL / CT_API_URL  API base (default https://api.predicted.gg)
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import strategy as st  # noqa: E402

API_BASE = (os.environ.get("PREDICTED_API_URL") or os.environ.get("CT_API_URL")
            or "https://api.predicted.gg").rstrip("/")
DERIBIT_BASE = "https://www.deribit.com/api/v2/public"
USER_AGENT = "defined-risk-theta/1.0"


# --------------------------------------------------------------------------
# curl transport
# --------------------------------------------------------------------------

def curl_json(url: str, api_key: str | None = None,
              payload: dict | None = None, timeout: int = 30) -> dict:
    """One HTTP call through curl; key travels in the stdin config only."""
    cfg = [f'url = "{url}"',
           'header = "Accept: application/json"',
           f'header = "User-Agent: {USER_AGENT}"']
    if api_key:
        cfg.append(f'header = "Authorization: Bearer {api_key}"')
    stdin = "\n".join(cfg) + "\n"
    args = ["curl", "-sS", "--max-time", str(timeout), "-K", "-"]
    if payload is not None:
        args += ["-X", "POST", "-H", "Content-Type: application/json",
                 "--data-binary", "@-"]
        # Config on stdin and body on stdin conflict; use a temp-free split:
        # config via -K /dev/stdin is the same stream, so instead pass the
        # body through a second fd trick curl supports: --data-binary @-
        # reads stdin, therefore put config in argv-free env? No: use
        # --config with a process substitution is shell-only. Simplest safe
        # route: write config to a private temp file (0600), body on stdin.
        return _curl_post_with_temp_config(url, api_key, payload, timeout)
    proc = subprocess.run(args, input=stdin.encode(), capture_output=True,
                          timeout=timeout + 10)
    if proc.returncode != 0:
        raise RuntimeError(f"curl GET failed rc={proc.returncode}: "
                           f"{proc.stderr.decode('utf-8', 'replace')[:200]}")
    return json.loads(proc.stdout.decode("utf-8"))


def _curl_post_with_temp_config(url: str, api_key: str | None,
                                payload: dict, timeout: int) -> dict:
    import tempfile
    cfg = [f'url = "{url}"',
           'header = "Accept: application/json"',
           f'header = "User-Agent: {USER_AGENT}"',
           'header = "Content-Type: application/json"']
    if api_key:
        cfg.append(f'header = "Authorization: Bearer {api_key}"')
    fd, path = tempfile.mkstemp(prefix="drt-curl-", suffix=".cfg")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write("\n".join(cfg) + "\n")
        proc = subprocess.run(
            ["curl", "-sS", "--max-time", str(timeout), "-K", path,
             "-X", "POST", "--data-binary", "@-"],
            input=json.dumps(payload).encode(), capture_output=True,
            timeout=timeout + 10)
    finally:
        os.unlink(path)
    if proc.returncode != 0:
        raise RuntimeError(f"curl POST failed rc={proc.returncode}: "
                           f"{proc.stderr.decode('utf-8', 'replace')[:200]}")
    return json.loads(proc.stdout.decode("utf-8"))


def get_json(url: str, api_key: str | None = None, retries: int = 3) -> dict:
    last: Exception | None = None
    for attempt in range(retries):
        try:
            return curl_json(url, api_key=api_key)
        except Exception as exc:  # GETs are idempotent: safe to retry
            last = exc
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"GET {url} failed after {retries}: {last}")


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------

def load_state(path: Path) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            pass
    return {}


def save_state(path: Path, state: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True))
    tmp.replace(path)


# --------------------------------------------------------------------------
# Market data (public, keyless)
# --------------------------------------------------------------------------

def deribit_index(coin: str) -> float:
    doc = get_json(f"{DERIBIT_BASE}/get_index_price?index_name={coin.lower()}_usd")
    return float(doc["result"]["index_price"])


def deribit_ticker(symbol: str) -> dict:
    doc = get_json(f"{DERIBIT_BASE}/ticker?instrument_name={symbol}")
    return doc.get("result") or {}


def deribit_candidates(coin: str, spot: float, want_type: str,
                       now: datetime) -> list[st.Contract]:
    """Near-the-money, far-expiry contracts from Deribit's public list."""
    doc = get_json(f"{DERIBIT_BASE}/get_instruments?currency=USDC"
                   f"&kind=option&expired=false")
    out = []
    for item in doc.get("result", []):
        name = item.get("instrument_name", "")
        if not name.startswith(f"{coin}_USDC-"):
            continue
        c = st.parse_deribit(name)
        if c and c.option_type == want_type and st.contract_acceptable(c, spot, now):
            out.append(c)
    # Closest to the money first; cap ticker calls per tick.
    out.sort(key=lambda c: abs(c.strike / spot - 1.0))
    return out[:6]


def yahoo_spot(symbol: str = "SPY") -> float | None:
    try:
        doc = get_json("https://query2.finance.yahoo.com/v8/finance/chart/"
                       f"{symbol}?range=1d&interval=5m", retries=2)
        meta = doc["chart"]["result"][0]["meta"]
        price = float(meta["regularMarketPrice"])
        return price if price > 0 else None
    except Exception:
        return None


def bs_call_estimate(spot: float, strike: float, days: float,
                     iv: float = 0.25) -> float:
    """Conservative Black-Scholes call premium per share (US-leg sizing)."""
    t = max(days, 1.0) / 365.0
    d1 = (math.log(spot / strike) + 0.5 * iv * iv * t) / (iv * math.sqrt(t))
    d2 = d1 - iv * math.sqrt(t)
    cdf = lambda x: 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))  # noqa: E731
    return max(spot * cdf(d1) - strike * cdf(d2), 0.01)


# --------------------------------------------------------------------------
# Bot
# --------------------------------------------------------------------------

class Bot:
    def __init__(self, api_key: str, commit8: str, state_path: Path,
                 dry_run: bool):
        self.api_key = api_key
        self.commit8 = commit8
        self.state_path = state_path
        self.dry_run = dry_run
        self.state = load_state(state_path)
        self.state.setdefault("seq", 0)
        self.state.setdefault("accepted_fills", 0)
        self.state.setdefault("us_fill_done", False)
        self.state.setdefault("positions_meta", {})
        self.state.setdefault("index_ema", {})
        self.state.setdefault("us_attempts", [])

    # -- orders ------------------------------------------------------------
    def place(self, symbol: str, side: str, qty_text: str, why: str) -> bool:
        self.state["seq"] = st.next_seq(int(self.state["seq"]),
                                        int(time.time())) + 1
        tag = st.make_tag(self.commit8, int(self.state["seq"]))
        order = {"client_order_id": tag, "symbol": symbol,
                 "asset_class": "option", "side": side, "type": "market",
                 "qty": qty_text, "time_in_force": "day"}
        if self.dry_run:
            print(f"DRY_RUN would place {side} {qty_text} {symbol} "
                  f"tag={tag} ({why})")
            save_state(self.state_path, self.state)
            return True
        try:
            resp = curl_json(f"{API_BASE}/v1/orders", api_key=self.api_key,
                             payload=order)  # single-shot, never retried
        except Exception as exc:
            print(f"order POST ambiguous/failed ({why}): {exc}; "
                  f"reconcile next tick", file=sys.stderr)
            save_state(self.state_path, self.state)
            return False
        status = str((resp.get("order") or {}).get("status", ""))
        print(f"{side} {qty_text} {symbol} tag={tag} status={status} ({why})")
        if status and status not in ("rejected", "refused", "cancelled"):
            self.state["accepted_fills"] = int(self.state["accepted_fills"]) + 1
            if side == "buy" and st.parse_occ(symbol):
                self.state["us_fill_done"] = True
            save_state(self.state_path, self.state)
            return True
        save_state(self.state_path, self.state)
        return False

    # -- one tick ----------------------------------------------------------
    def tick(self, now: datetime | None = None) -> None:
        now = now or datetime.now(timezone.utc)
        account = get_json(f"{API_BASE}/v1/account", api_key=self.api_key)
        equity = float(account.get("equity") or 0.0)
        if equity <= 0:
            print("equity unavailable; skipping tick", file=sys.stderr)
            return
        pos_doc = get_json(f"{API_BASE}/v1/positions", api_key=self.api_key)
        positions = {}
        for item in pos_doc.get("items", []):
            qty = float(item.get("qty") or 0.0)
            if qty != 0:
                positions[str(item["symbol"])] = {
                    "qty": qty,
                    "mark": (float(item["mark_price"])
                             if item.get("mark_price") is not None else None),
                }
        # Day / peak tracking for the brakes.
        today = now.date().isoformat()
        if self.state.get("day") != today:
            self.state["day"] = today
            self.state["day_start_equity"] = equity
        self.state["peak_equity"] = max(float(self.state.get("peak_equity", 0)),
                                        equity)
        meta: dict = self.state["positions_meta"]
        for sym in list(meta):
            if sym not in positions:
                del meta[sym]

        # 1) Exits first — including covering any unexpected short at once.
        open_premium = 0.0
        for sym, pos in sorted(positions.items()):
            contract = st.parse_contract(sym)
            if contract is None:
                continue
            mult = contract.multiplier
            if pos["qty"] < 0:  # must never happen; defined-risk guard
                self.place(sym, "buy", st.format_qty(abs(pos["qty"]), contract),
                           "cover unexpected short")
                continue
            entry = meta.get(sym, {})
            entry_premium = float(entry.get("entry_premium_per_unit") or
                                  ((pos["mark"] or 0) * mult))
            opened = entry.get("opened_at")
            opened_at = (datetime.fromisoformat(opened) if opened else now)
            meta.setdefault(sym, {"entry_premium_per_unit": entry_premium,
                                  "opened_at": opened_at.isoformat()})
            open_premium += entry_premium * pos["qty"]
            mark_unit = pos["mark"] * mult if pos["mark"] is not None else None
            reason = st.exit_reason(
                st.OpenPosition(sym, pos["qty"], entry_premium, opened_at),
                mark_unit, now)
            if (reason is None and st.topup_needed(
                    int(self.state["accepted_fills"]), now)
                    and (now - opened_at).total_seconds() > 3600):
                reason = "topup_cycle"  # bank the fill, reopen minimum size
            if reason and (contract.venue == "deribit"
                           or st.us_market_open(now)):
                if self.place(sym, "sell", st.format_qty(pos["qty"], contract),
                              reason):
                    meta.pop(sym, None)
                    open_premium -= entry_premium * pos["qty"]

        # 2) Opens, subject to brakes and the calendar.
        brake = st.brakes_engaged(equity,
                                  float(self.state.get("day_start_equity", equity)),
                                  float(self.state.get("peak_equity", equity)))
        fills = int(self.state["accepted_fills"])
        topup = st.topup_needed(fills, now)
        if brake and not topup:
            print(f"brake engaged: {brake}; no new opens")
            save_state(self.state_path, self.state)
            return
        if now >= st.NO_NEW_OPENS_AFTER and not topup:
            save_state(self.state_path, self.state)
            return

        us_positions = [s for s in positions if st.parse_occ(s)]
        deribit_positions = [s for s in positions if st.parse_deribit(s)]

        # 2a) US leg: one contract, session only, until a US fill is banked
        #     (then at most one US position at a time on later sessions).
        if (st.us_market_open(now) and not us_positions
                and self.state.get("last_us_open_day") != now.date().isoformat()
                and (not self.state["us_fill_done"] or topup
                     or now < st.NO_NEW_OPENS_AFTER)):
            if self._open_us(equity, open_premium, now):
                save_state(self.state_path, self.state)
                return

        # 2b) Deribit leg: up to two concurrent small long positions.
        if st.may_open(now, "deribit") or topup:
            if len(deribit_positions) < 2:
                self._open_deribit(equity, open_premium, now,
                                   min_size_only=topup)
        save_state(self.state_path, self.state)

    def _open_us(self, equity: float, open_premium: float,
                 now: datetime) -> bool:
        spot = yahoo_spot("SPY")
        if spot is None:
            print("no SPY spot quote; skipping US leg this tick")
            return False
        # Nearest listed Friday expiry at least MIN_DAYS_TO_EXPIRY out.
        from datetime import timedelta
        expiry = now.date() + timedelta(days=st.MIN_DAYS_TO_EXPIRY)
        while expiry.weekday() != 4:  # Friday
            expiry += timedelta(days=1)
        budget = min(equity * st.PER_POSITION_FRAC,
                     equity * st.TOTAL_PREMIUM_FRAC - open_premium)
        days = (expiry - now.date()).days
        # Walk strikes outward until the conservative premium estimate fits
        # the budget for exactly one contract; skip symbols already refused.
        for pct in (0.01, 0.02, 0.03, 0.04, 0.05):
            strike = round(spot * (1 + pct) / 5.0) * 5.0
            symbol = st.build_occ("SPY", expiry, "C", strike)
            if symbol in self.state["us_attempts"]:
                continue
            est = bs_call_estimate(spot, strike, days) * 100.0
            if est > budget:
                continue
            self.state["last_us_open_day"] = now.date().isoformat()
            ok = self.place(symbol, "buy", "1",
                            f"us leg spot={spot:.2f} est_premium={est:.0f}")
            if ok:
                self.state["positions_meta"][symbol] = {
                    "entry_premium_per_unit": est,
                    "opened_at": now.isoformat()}
                return True
            self.state["us_attempts"].append(symbol)
            return False
        print("no SPY strike fits the premium budget estimate this tick")
        return False

    def _open_deribit(self, equity: float, open_premium: float,
                      now: datetime, min_size_only: bool = False) -> bool:
        for coin in ("BTC", "ETH"):
            held = [s for s in self.state["positions_meta"]
                    if s.startswith(f"{coin}_USDC-")]
            if held:
                continue
            try:
                spot = deribit_index(coin)
            except Exception as exc:
                print(f"deribit index {coin} failed: {exc}", file=sys.stderr)
                continue
            ema = float(self.state["index_ema"].get(coin, spot))
            self.state["index_ema"][coin] = 0.8 * ema + 0.2 * spot
            want = "C" if spot >= ema else "P"  # lean with the slow trend
            try:
                candidates = deribit_candidates(coin, spot, want, now)
            except Exception as exc:
                print(f"deribit instruments failed: {exc}", file=sys.stderr)
                continue
            best = None
            for c in candidates:
                try:
                    t = deribit_ticker(c.symbol)
                except Exception:
                    continue
                bid, ask = t.get("best_bid_price"), t.get("best_ask_price")
                if bid is None or ask is None:
                    continue
                quote = st.Quote(float(bid), float(ask))
                if not st.quote_acceptable(quote):
                    continue
                if best is None or quote.spread_frac < best[1].spread_frac:
                    best = (c, quote)
            if best is None:
                continue
            contract, quote = best
            if min_size_only:
                qty = contract.min_qty
                if quote.ask * qty > equity * 0.01:
                    continue
            else:
                qty = st.size_position(equity, open_premium, quote.ask, contract)
            if qty <= 0:
                continue
            ok = self.place(contract.symbol, "buy",
                            st.format_qty(qty, contract),
                            f"deribit {coin} spot={spot:.0f} "
                            f"bid={quote.bid:g} ask={quote.ask:g}")
            if ok:
                self.state["positions_meta"][contract.symbol] = {
                    "entry_premium_per_unit": quote.ask,
                    "opened_at": now.isoformat()}
                return True
        return False


def main() -> int:
    dry_run = os.environ.get("DRY_RUN") == "1"
    api_key = os.environ.get("CT_API_KEY", "").strip()
    if not api_key and not dry_run:
        print("CT_API_KEY is required (or set DRY_RUN=1)", file=sys.stderr)
        return 2
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if len(commit8) != 8:
        print("RACE_COMMIT8 must be the first 8 hex of the submitted commit",
              file=sys.stderr)
        return 2
    state_path = Path(os.environ.get(
        "BOT_STATE_PATH",
        str(Path(__file__).resolve().parent / "bot_state.json")))
    bot = Bot(api_key, commit8, state_path, dry_run)
    if os.environ.get("ONCE") == "1":
        bot.tick()
        return 0
    interval = max(60, int(os.environ.get("POLL_INTERVAL_SEC", "900")))
    while True:
        try:
            bot.tick()
        except Exception as exc:
            print(f"tick error: {exc}", file=sys.stderr)
        time.sleep(interval)


if __name__ == "__main__":
    raise SystemExit(main())
