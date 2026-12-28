"""Defined Risk Theta — pure strategy logic for predicted-options-all-week-01.

Original design, written for this race. No I/O here: every function takes
plain values and returns plain values, so the whole policy is unit-testable
offline. The live shell (bot.py) owns curl transport, state persistence and
order placement.

Why this shape
--------------
Scoring is annualized MPPM(gamma=10) over five NYSE trading-day splits
(252/year). The variance penalty is roughly (gamma/2)*sigma^2 = 5*sigma^2,
cash scores par 0, and only MPPM > 0 is paid. Options are the highest
variance instrument in the league, so the only sane posture is:

* Defined risk only. Long options exclusively — never a naked short, never
  a legged spread (the venue takes single legs, so a "spread" would carry
  uncontrolled one-leg-fill risk; a small long option has its loss capped
  at the premium by construction).
* Tiny premium budget. Total open premium <= 1.5% of equity, one position
  <= 0.5% of equity. Even a total premium wipeout is a ~1.5% week, and the
  per-day sigma stays in the tenths of a percent, where the gamma=10
  penalty is negligible next to any real edge.
* Far expiry, tight spread. Contracts expiring < 10 days out are refused
  (near-expiry gamma/theta explosion), and quoted spread must be <= 4% of
  mid — stricter than the venue's 10% refusal and inside its 5% surcharge
  band, so fills never pay the extra 10%-of-spread toll.
* Mechanical exits. Premium stop -35%, take-profit +60%, max hold 20h,
  daily-loss brake and drawdown brake on new opens, everything flat before
  the deadline (US legs inside the final NYSE session, Deribit legs hours
  before the lock).
* Fill accounting. The gate needs >= 10 window fills; the bot targets 16
  accepted fills and, only if short near the deadline, tops up with minimum
  size round trips whose buy leg is placed > 2h before the lock in an open
  market. At least one US listed option fill is required for the NYSE
  252-day signing grid, so the US leg is scheduled first-class, not as an
  afterthought.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

# --------------------------------------------------------------------------
# Race constants
# --------------------------------------------------------------------------

RACE_OPEN = datetime(2026, 12, 27, 18, 38, tzinfo=timezone.utc)
RACE_DEADLINE = datetime(2027, 1, 4, 21, 30, tzinfo=timezone.utc)
NYSE_SESSIONS = frozenset(
    {date(2026, 12, 28), date(2026, 12, 29), date(2026, 12, 30),
     date(2026, 12, 31), date(2027, 1, 4)}
)
NY = ZoneInfo("America/New_York")
SESSION_OPEN = time(9, 30)
SESSION_CLOSE = time(16, 0)

# Risk budget (fractions of equity).
TOTAL_PREMIUM_FRAC = 0.015      # all open premium combined
PER_POSITION_FRAC = 0.005       # one position's premium
PLATFORM_ORDER_CAP_FRAC = 0.25  # venue hard cap on one opening order
DAY_LOSS_BRAKE_FRAC = 0.003     # stop opening after -0.3% in a UTC day
DRAWDOWN_BRAKE_FRAC = 0.008     # stop opening after -0.8% from peak equity

# Contract filters.
MAX_SPREAD_FRAC = 0.04          # stricter than venue 10% refusal / 5% toll
MIN_DAYS_TO_EXPIRY = 10         # refuse near-expiry gamma/theta blow-up
MAX_MONEYNESS = 0.06            # |strike/spot - 1| cap: near-the-money only

# Exits.
STOP_LOSS_FRAC = -0.35          # premium mark vs entry
TAKE_PROFIT_FRAC = 0.60
MAX_HOLD = timedelta(hours=20)

# Fill gate management.
FILL_GATE = 10
FILL_TARGET = 16
TOPUP_WINDOW = timedelta(hours=30)   # start considering top-ups this early
TOPUP_BUY_CUTOFF = timedelta(hours=2)  # buy leg only if >2h before deadline

# Flat-by times.
US_FLAT_BY = datetime(2027, 1, 4, 20, 30, tzinfo=timezone.utc)   # 15:30 NY
DERIBIT_FLAT_BY = RACE_DEADLINE - timedelta(hours=3)
NO_NEW_OPENS_AFTER = datetime(2027, 1, 4, 12, 0, tzinfo=timezone.utc)

# --------------------------------------------------------------------------
# Symbols
# --------------------------------------------------------------------------

OCC_RE = re.compile(r"^([A-Z]{1,6})(\d{2})(\d{2})(\d{2})([CP])(\d{8})$")
DERIBIT_RE = re.compile(
    r"^(BTC|ETH)_USDC-(\d{1,2})([A-Z]{3})(\d{2})-(\d+(?:[dD]\d+)?)-([CP])$"
)
_MONTHS = {m: i + 1 for i, m in enumerate(
    ["JAN", "FEB", "MAR", "APR", "MAY", "JUN",
     "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"])}


@dataclass(frozen=True)
class Contract:
    symbol: str
    venue: str            # "us" | "deribit"
    underlying: str
    expiry: date
    option_type: str      # "C" | "P"
    strike: float
    multiplier: int       # 100 US, 1 Deribit
    min_qty: float
    qty_step: float


def parse_occ(symbol: str) -> Contract | None:
    m = OCC_RE.fullmatch(symbol.strip().upper())
    if not m:
        return None
    root, yy, mm, dd, cp, strike8 = m.groups()
    try:
        expiry = date(2000 + int(yy), int(mm), int(dd))
    except ValueError:
        return None
    return Contract(symbol.strip().upper(), "us", root, expiry, cp,
                    int(strike8) / 1000.0, 100, 1.0, 1.0)


def build_occ(root: str, expiry: date, option_type: str, strike: float) -> str:
    return (f"{root.upper()}{expiry:%y%m%d}{option_type.upper()}"
            f"{round(strike * 1000):08d}")


def parse_deribit(symbol: str) -> Contract | None:
    m = DERIBIT_RE.fullmatch(symbol.strip().upper())
    if not m:
        return None
    coin, dd, mon, yy, strike_s, cp = m.groups()
    if mon not in _MONTHS:
        return None
    try:
        expiry = date(2000 + int(yy), _MONTHS[mon], int(dd))
    except ValueError:
        return None
    strike = float(strike_s.lower().replace("d", "."))
    min_qty = 0.01 if coin == "BTC" else 0.1
    return Contract(symbol.strip().upper(), "deribit", coin, expiry, cp,
                    strike, 1, min_qty, min_qty)


def parse_contract(symbol: str) -> Contract | None:
    return parse_occ(symbol) or parse_deribit(symbol)


# --------------------------------------------------------------------------
# Calendar
# --------------------------------------------------------------------------

def is_nyse_session_day(day: date) -> bool:
    return day in NYSE_SESSIONS


def us_market_open(now: datetime) -> bool:
    """True only inside a race NYSE session, 09:30-16:00 New York."""
    ny = now.astimezone(NY)
    if ny.date() not in NYSE_SESSIONS:
        return False
    return SESSION_OPEN <= ny.time() < SESSION_CLOSE


def deribit_market_open(now: datetime) -> bool:
    return RACE_OPEN <= now < RACE_DEADLINE  # 24/7 inside the window


# --------------------------------------------------------------------------
# Quote / contract filters
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Quote:
    bid: float
    ask: float

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    @property
    def spread_frac(self) -> float:
        return (self.ask - self.bid) / self.mid if self.mid > 0 else math.inf


def quote_acceptable(quote: Quote) -> bool:
    """Two-sided, sane, and spread inside our 4% cap (venue refuses >10%)."""
    if not (math.isfinite(quote.bid) and math.isfinite(quote.ask)):
        return False
    if quote.bid <= 0 or quote.ask < quote.bid:
        return False
    return quote.spread_frac <= MAX_SPREAD_FRAC


def contract_acceptable(contract: Contract, spot: float, now: datetime) -> bool:
    if spot <= 0 or not math.isfinite(spot):
        return False
    if (contract.expiry - now.date()).days < MIN_DAYS_TO_EXPIRY:
        return False
    if abs(contract.strike / spot - 1.0) > MAX_MONEYNESS:
        return False
    return True


# --------------------------------------------------------------------------
# Sizing
# --------------------------------------------------------------------------

def floor_to_step(qty: float, step: float) -> float:
    if step <= 0:
        return 0.0
    return math.floor(qty / step + 1e-9) * step


def size_position(equity: float, open_premium: float, premium_per_unit: float,
                  contract: Contract) -> float:
    """Qty whose premium fits both the per-position and total budgets.

    premium_per_unit is the cash cost of qty=1 (ask * multiplier).
    Returns 0.0 when even the minimum lot busts the budget — the bot then
    simply does not trade that contract.
    """
    if equity <= 0 or premium_per_unit <= 0:
        return 0.0
    budget = min(equity * PER_POSITION_FRAC,
                 equity * TOTAL_PREMIUM_FRAC - open_premium,
                 equity * PLATFORM_ORDER_CAP_FRAC)
    if budget <= 0:
        return 0.0
    qty = floor_to_step(budget / premium_per_unit, contract.qty_step)
    # Round-trip float dust (0.30000000004) back to the step grid.
    qty = round(qty, 8)
    if qty < contract.min_qty:
        return 0.0
    return qty


def format_qty(qty: float, contract: Contract) -> str:
    if contract.venue == "us":
        return str(int(round(qty)))
    decimals = 2 if contract.underlying == "BTC" else 1
    return f"{qty:.{decimals}f}"


# --------------------------------------------------------------------------
# Brakes and exits
# --------------------------------------------------------------------------

def brakes_engaged(equity: float, day_start_equity: float,
                   peak_equity: float) -> str | None:
    """Reason string when new opens are forbidden, else None."""
    if day_start_equity > 0 and equity <= day_start_equity * (1 - DAY_LOSS_BRAKE_FRAC):
        return "day_loss_brake"
    if peak_equity > 0 and equity <= peak_equity * (1 - DRAWDOWN_BRAKE_FRAC):
        return "drawdown_brake"
    return None


@dataclass(frozen=True)
class OpenPosition:
    symbol: str
    qty: float
    entry_premium_per_unit: float   # cash paid per qty=1 at entry
    opened_at: datetime


def exit_reason(pos: OpenPosition, mark_per_unit: float | None,
                now: datetime) -> str | None:
    """Why this long position should be sold now, or None to hold."""
    contract = parse_contract(pos.symbol)
    if contract is not None:
        flat_by = US_FLAT_BY if contract.venue == "us" else DERIBIT_FLAT_BY
        if now >= flat_by:
            return "deadline_flat"
    if now - pos.opened_at >= MAX_HOLD:
        return "max_hold"
    if mark_per_unit is not None and pos.entry_premium_per_unit > 0:
        pnl_frac = mark_per_unit / pos.entry_premium_per_unit - 1.0
        if pnl_frac <= STOP_LOSS_FRAC:
            return "premium_stop"
        if pnl_frac >= TAKE_PROFIT_FRAC:
            return "take_profit"
    return None


def may_open(now: datetime, venue: str) -> bool:
    if now >= NO_NEW_OPENS_AFTER:
        return False
    if venue == "us":
        return us_market_open(now)
    return deribit_market_open(now)


# --------------------------------------------------------------------------
# Fill-gate top-up
# --------------------------------------------------------------------------

def topup_needed(accepted_fills: int, now: datetime) -> bool:
    """True when fills are short of target and the deadline is near.

    Top-up round trips are minimum-size; the buy leg is only allowed while
    strictly more than TOPUP_BUY_CUTOFF remains before the deadline, so the
    closing leg always has room to land inside the window.
    """
    if accepted_fills >= FILL_TARGET:
        return False
    remaining = RACE_DEADLINE - now
    if remaining > TOPUP_WINDOW:
        return False
    return remaining > TOPUP_BUY_CUTOFF


def topup_venue(now: datetime, us_fill_done: bool) -> str | None:
    """Prefer Deribit (24/7) for top-ups, but a missing US fill comes first
    while the NYSE session is open — without it the window signs on the
    wrong (365-day) grid."""
    if not us_fill_done and us_market_open(now):
        return "us"
    if deribit_market_open(now):
        return "deribit"
    return None


# --------------------------------------------------------------------------
# Order tagging
# --------------------------------------------------------------------------

TAG_RE = re.compile(r"^mf1\.([0-9a-f]{8})\.(\d+)$")


def make_tag(commit8: str, seq: int) -> str:
    if not re.fullmatch(r"[0-9a-f]{8}", commit8):
        raise ValueError("commit8 must be 8 lowercase hex chars")
    if seq <= 0:
        raise ValueError("seq must be positive")
    return f"mf1.{commit8}.{seq}"


def next_seq(saved_seq: int, now_epoch: int) -> int:
    """Monotonic counter with an epoch floor: a restarted bot whose state
    file was lost still never reuses a client_order_id, and a surviving
    state file always wins over the clock."""
    return max(saved_seq, now_epoch)
