"""Live forex bot for predicted-forex-week-01 (Python 3.13, stdlib only).

Strategy in one paragraph
-------------------------
MPPM at gamma=10 over five daily splits pays for steady small gains and
punishes variance roughly as ``mean - 4.5 * variance`` per day, so this bot
never reaches for leverage.  It holds a diversified basket of the most
liquid dollar pairs predicted.gg lists, sized by a short-horizon
mean-reversion score (fade the last 5 and 20 days, each move normalised
by realised volatility; plain momentum lost money on every half of the
Kraken history checked, fading it did not), a modest static carry tilt
toward the higher-yielding side of each pair -- positions held through
17:00 New York earn or pay that financing -- and inverse-volatility
weights.  Gross exposure is capped at 100% of equity,
no pair may exceed 22% of equity, and one order may move at most 20% of
equity (the venue allows 25%), so entries stage in over successive runs
instead of crossing the whole spread at once.  Weak signals stay flat.
That keeps a normal day's portfolio volatility near 0.3% of equity, far
from any margin call, while still giving every split a chance to finish
above the cash-par floor the paid places require.

Modes
-----
``--plan``      Print today's targets and the orders they imply.  Needs no
                API key; equity defaults to the $100,000 paper start.
``--backtest``  Walk the same rules over Kraken daily history and report
                the MPPM(gamma=10) distribution of 5-day race weeks.
``--live``      Place the planned orders on predicted.gg, each tagged
                ``mf1.<commit8>.<n>``.  Requires RACE_COMMIT8 and the
                agent key in CT_API_KEY or CT_API_KEY_FILE (a 0600 file
                outside the repository).  Refuses to trade while the
                forex market is closed.

Prices come from Kraken's public API (no key): predicted.gg serves no
market quotes of its own.  EUR-JPY is left out because Kraken's book in
it is far too wide to signal from, and USD-MXN is left out for its
higher margin and volatility; both are still forex, just not worth it.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import statistics
import sys
import time
from typing import Any
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

API_BASE = "https://api.predicted.gg"
KRAKEN_BASE = "https://api.kraken.com/0/public"
USER_AGENT = "northline-carry-fx/1.0"
NEW_YORK = ZoneInfo("America/New_York")

# predicted.gg symbol -> Kraken pair used for prices and history.
UNIVERSE: dict[str, str] = {
    "EUR-USD.KRAKEN": "EUR/USD",
    "GBP-USD.KRAKEN": "GBP/USD",
    "AUD-USD.KRAKEN": "AUD/USD",
    "USD-CAD.KRAKEN": "USD/CAD",
    "USD-JPY.MASSIVE_FX": "USD/JPY",
    "USD-CHF.MASSIVE_FX": "USD/CHF",
    "EUR-GBP.MASSIVE_FX": "EUR/GBP",
}

PAIR_CAP = 0.22          # max |target| per pair, fraction of equity
GROSS_CAP = 1.00         # max sum |target|, fraction of equity
ORDER_CAP = 0.20         # max |delta| per order, fraction of equity
DEADBAND = 0.010         # ignore deltas smaller than this fraction
SIGNAL_FLOOR = 0.10      # |score| below this stays flat
COST_PER_TURNOVER = 0.0001  # backtest only: 1 bp of traded notional

# Approximate annual policy-rate gap, base currency minus quote currency.
# Only the sign and rough size matter: the tilt is squashed with tanh and
# weighted at 0.30, so a stale table can lean the basket the wrong way on
# one pair but can never dominate the price signal.  Long the base when
# the gap is positive and the position earns overnight financing.
CARRY_GAP: dict[str, float] = {
    "EUR-USD.KRAKEN": -0.020,
    "GBP-USD.KRAKEN": -0.005,
    "AUD-USD.KRAKEN": -0.010,
    "USD-CAD.KRAKEN": 0.010,
    "USD-JPY.MASSIVE_FX": 0.035,
    "USD-CHF.MASSIVE_FX": 0.035,
    "EUR-GBP.MASSIVE_FX": -0.015,
}
CARRY_WEIGHT = 0.30


# --------------------------------------------------------------------------
# Small HTTP helpers
# --------------------------------------------------------------------------

def fetch_json(url: str, *, api_key: str | None = None,
               payload: dict[str, Any] | None = None) -> Any:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = Request(url, data=data, headers=headers,
                      method="POST" if payload is not None else "GET")
    try:
        with urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {url}: {body[:300]}") from exc


def kraken(endpoint: str, params: dict[str, str]) -> dict[str, Any]:
    query = "&".join(f"{k}={quote(v, safe=',/')}" for k, v in params.items())
    doc = fetch_json(f"{KRAKEN_BASE}/{endpoint}?assetVersion=1&{query}")
    if doc.get("error"):
        raise RuntimeError(f"Kraken {endpoint}: {doc['error']}")
    return doc.get("result") or {}


def kraken_mids(pairs: list[str]) -> dict[str, float]:
    """Mid price per Kraken pair, one ticker call for the whole basket."""
    query = ",".join(pair.replace("/", "") for pair in pairs)
    result = kraken("Ticker", {"pair": query})
    mids: dict[str, float] = {}
    for pair in pairs:
        tick = result.get(pair)
        if not tick:
            continue
        ask, bid = float(tick["a"][0]), float(tick["b"][0])
        if ask > 0 and bid > 0:
            mids[pair] = (ask + bid) / 2.0
    return mids


def kraken_daily_closes(pair: str) -> list[tuple[int, float]]:
    """Daily closes as (unix time, close), oldest first, weekdays only."""
    result = kraken("OHLC", {"pair": pair.replace("/", ""), "interval": "1440"})
    rows = result.get(pair) or []
    closes: list[tuple[int, float]] = []
    for row in rows:
        stamp = int(row[0])
        weekday = datetime.fromtimestamp(stamp, timezone.utc).weekday()
        if weekday < 5:  # forex does not trade the weekend
            closes.append((stamp, float(row[4])))
    return closes


# --------------------------------------------------------------------------
# Signal and sizing
# --------------------------------------------------------------------------

@dataclass
class PairView:
    symbol: str          # predicted.gg symbol
    pair: str            # Kraken pair
    price: float         # latest mid
    score: float         # trend score in [-1, 1]
    daily_vol: float     # realised daily volatility of log returns
    target_frac: float = 0.0  # signed target, fraction of equity


def log_returns(closes: list[float]) -> list[float]:
    return [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]


def robust_volatility(closes: list[float]) -> float:
    """Daily volatility from the median absolute return.

    Kraken's daily forex history contains the odd bad tick (a USD-CAD
    close printed at the EUR-USD level, for instance).  A plain standard
    deviation lets one such print triple a pair's measured volatility
    for a month; the median absolute deviation shrugs it off.
    """
    returns = log_returns(closes[-31:])
    if len(returns) < 6:
        return 0.0
    centre = statistics.median(returns)
    mad = statistics.median([abs(r - centre) for r in returns])
    return max(0.001, 1.4826 * mad)


def trend_score(symbol: str, closes: list[float]) -> tuple[float, float]:
    """Mean-reversion-plus-carry score in [-1, 1] and daily volatility.

    Each horizon's log move -- measured between 3-day median closes, so
    one bad tick cannot fake a signal -- is divided by the move one
    standard deviation of daily returns would produce over that horizon,
    faded, and squashed with tanh so a single violent week cannot demand
    a full-size position.  The carry tilt then leans the score toward
    the side that earns overnight financing.
    """
    if len(closes) < 25:
        return 0.0, 0.0
    vol = robust_volatility(closes)
    if vol <= 0:
        return 0.0, 0.0
    now = statistics.median(closes[-3:])
    mom5 = math.log(now / statistics.median(closes[-8:-5])) / (vol * math.sqrt(5))
    mom20 = math.log(now / statistics.median(closes[-23:-20])) / (vol * math.sqrt(20))
    score = -0.75 * math.tanh(mom5) - 0.25 * math.tanh(mom20)
    score += CARRY_WEIGHT * math.tanh(CARRY_GAP.get(symbol, 0.0) / 0.02)
    return max(-1.0, min(1.0, score)), vol


def size_targets(views: list[PairView], gross_cap: float = GROSS_CAP) -> None:
    """Fill target_frac for every view, honouring pair and gross caps."""
    vols = [v.daily_vol for v in views if v.daily_vol > 0]
    median_vol = statistics.median(vols) if vols else 0.0
    for view in views:
        if abs(view.score) < SIGNAL_FLOOR or view.daily_vol <= 0:
            view.target_frac = 0.0
            continue
        vol_adj = median_vol / view.daily_vol if median_vol else 1.0
        vol_adj = max(0.7, min(1.3, vol_adj))
        view.target_frac = PAIR_CAP * view.score * vol_adj
    gross = sum(abs(v.target_frac) for v in views)
    if gross > gross_cap:
        scale = gross_cap / gross
        for view in views:
            view.target_frac *= scale


def usd_per_base(symbol: str, price: float, mids: dict[str, float]) -> float:
    """US dollars one unit of the base currency is worth at ``price``."""
    base, _, quoted = symbol.split(".")[0].partition("-")
    if quoted == "USD":
        return price
    if base == "USD":
        return 1.0
    # Cross such as EUR-GBP: value the quote currency in dollars first.
    direct = mids.get(f"{quoted}/USD")
    if direct:
        return price * direct
    inverse = mids.get(f"USD/{quoted}")
    if inverse:
        return price / inverse
    raise RuntimeError(f"no dollar conversion available for {symbol}")


def pair_usd_return(symbol: str, before: float, after: float) -> float:
    """Dollar return on a long position's notional over one price step.

    Quoted in dollars (EUR-USD) the notional buys ``1/before`` units, so
    the return is ``after/before - 1``.  With dollars as base (USD-JPY)
    the notional is the quantity itself and profit converts back at the
    new price, giving ``(after - before) / after``.  Crosses are treated
    like the first case; the backtest adds the quote leg separately.
    """
    base, _, quoted = symbol.split(".")[0].partition("-")
    if base == "USD" and quoted != "USD":
        return (after - before) / after
    return after / before - 1.0


# --------------------------------------------------------------------------
# Market hours (17:00 New York forex day)
# --------------------------------------------------------------------------

def market_open(now: datetime) -> tuple[bool, str]:
    """Whether predicted.gg should accept a forex order at ``now``."""
    ny = now.astimezone(NEW_YORK)
    # New Year closure: Thu 2026-12-31 17:00 to Sun 2027-01-03 17:00 NY.
    closure_start = datetime(2026, 12, 31, 17, 0, tzinfo=NEW_YORK)
    closure_end = datetime(2027, 1, 3, 17, 0, tzinfo=NEW_YORK)
    if closure_start <= ny < closure_end:
        return False, "New Year closure (31 Dec 17:00 to 3 Jan 17:00 NY)"
    race_end = datetime(2027, 1, 4, 16, 55, tzinfo=NEW_YORK)
    if ny >= race_end:
        return False, "race is over (last orders 4 Jan 16:55 NY)"
    minutes = ny.hour * 60 + ny.minute
    if ny.weekday() == 5:
        return False, "Saturday: forex market closed"
    if ny.weekday() == 4 and minutes >= 17 * 60:
        return False, "Friday after 17:00 NY: forex market closed"
    if ny.weekday() == 6 and minutes < 17 * 60:
        return False, "Sunday before 17:00 NY: forex market closed"
    if 16 * 60 + 55 <= minutes < 17 * 60 + 15:
        return False, "daily rollover pause 16:55-17:15 NY"
    return True, "open"


# --------------------------------------------------------------------------
# Planning
# --------------------------------------------------------------------------

@dataclass
class PlannedOrder:
    symbol: str
    side: str            # buy | sell
    qty: float           # base-currency quantity, positive
    notional_usd: float  # signed delta this order works toward
    target_frac: float
    current_frac: float
    score: float


def build_views(mids: dict[str, float],
                histories: dict[str, list[float]]) -> list[PairView]:
    views: list[PairView] = []
    for symbol, pair in UNIVERSE.items():
        price = mids.get(pair)
        closes = histories.get(pair) or []
        if not price or len(closes) < 25:
            continue
        score, vol = trend_score(symbol, closes)
        views.append(PairView(symbol, pair, price, score, vol))
    size_targets(views)
    return views


def plan_orders(views: list[PairView], equity: float,
                current_frac: dict[str, float],
                mids: dict[str, float]) -> list[PlannedOrder]:
    orders: list[PlannedOrder] = []
    for view in views:
        current = current_frac.get(view.symbol, 0.0)
        delta = view.target_frac - current
        if abs(delta) < DEADBAND:
            continue
        step = max(-ORDER_CAP, min(ORDER_CAP, delta))
        notional = step * equity
        qty = abs(notional) / usd_per_base(view.symbol, view.price, mids)
        orders.append(PlannedOrder(
            symbol=view.symbol,
            side="buy" if step > 0 else "sell",
            qty=qty,
            notional_usd=notional,
            target_frac=view.target_frac,
            current_frac=current,
            score=view.score,
        ))
    return orders


def load_market() -> tuple[dict[str, float], dict[str, list[float]]]:
    pairs = list(UNIVERSE.values())
    mids = kraken_mids(pairs)
    histories = {pair: [close for _, close in kraken_daily_closes(pair)]
                 for pair in pairs}
    return mids, histories


def print_plan(views: list[PairView], orders: list[PlannedOrder],
               equity: float) -> None:
    gross = sum(abs(v.target_frac) for v in views)
    print(f"equity ${equity:,.2f}  gross target {gross:.1%} of equity")
    for view in views:
        print(f"  {view.symbol:<18} px {view.price:<10.5f} "
              f"score {view.score:+.2f} vol {view.daily_vol:.3%} "
              f"target {view.target_frac:+.1%}")
    if not orders:
        print("no orders: every pair is inside the deadband")
    for order in orders:
        print(f"  ORDER {order.side:<4} {order.symbol:<18} "
              f"qty {order.qty:,.2f}  (~${order.notional_usd:+,.0f})")


# --------------------------------------------------------------------------
# Backtest oracle
# --------------------------------------------------------------------------

def mppm(daily_returns: list[float], gamma: float = 10.0,
         periods_per_year: int = 260) -> float:
    """Annualised MPPM of a series of daily split returns (rf = 0)."""
    if not daily_returns:
        return 0.0
    if any(1.0 + r <= 0 for r in daily_returns):
        return -100.0
    mean_g = statistics.fmean((1.0 + r) ** (1.0 - gamma)
                              for r in daily_returns)
    return (periods_per_year / (1.0 - gamma)) * math.log(mean_g)


def backtest(gross_cap: float) -> dict[str, float]:
    """Walk the live rules over Kraken history, one rebalance per day.

    Targets for day t use closes up to t-1 only.  Costs are charged on
    turnover; overnight financing is ignored, which flatters carry-heavy
    weeks slightly and is stated wherever the numbers are quoted.
    """
    series: dict[str, list[tuple[int, float]]] = {}
    for symbol, pair in UNIVERSE.items():
        series[symbol] = kraken_daily_closes(pair)
    stamps = sorted(set.intersection(
        *[ {stamp for stamp, _ in rows} for rows in series.values() ]))
    closes = {symbol: dict(rows) for symbol, rows in series.items()}
    daily: list[float] = []
    grosses: list[float] = []
    turnovers: list[float] = []
    previous: dict[str, float] = {symbol: 0.0 for symbol in UNIVERSE}
    for index in range(25, len(stamps)):
        views: list[PairView] = []
        for symbol, pair in UNIVERSE.items():
            history = [closes[symbol][s] for s in stamps[:index]]
            score, vol = trend_score(symbol, history)
            views.append(PairView(symbol, pair, history[-1], score, vol))
        size_targets(views, gross_cap=gross_cap)
        day_return = 0.0
        turnover = 0.0
        for view in views:
            before = closes[view.symbol][stamps[index - 1]]
            after = closes[view.symbol][stamps[index]]
            leg = pair_usd_return(view.symbol, before, after)
            if view.symbol == "EUR-GBP.MASSIVE_FX":
                gbp_before = closes["GBP-USD.KRAKEN"][stamps[index - 1]]
                gbp_after = closes["GBP-USD.KRAKEN"][stamps[index]]
                leg = (1.0 + leg) * (gbp_after / gbp_before) - 1.0
            # Winsorise at 3%: a major pair does not move that far in a
            # day outside a crisis, and Kraken's history has bad ticks
            # that would otherwise invent both crashes and windfalls.
            leg = max(-0.03, min(0.03, leg))
            day_return += view.target_frac * leg
            turnover += abs(view.target_frac - previous[view.symbol])
            previous[view.symbol] = view.target_frac
        daily.append(day_return - turnover * COST_PER_TURNOVER)
        grosses.append(sum(abs(v.target_frac) for v in views))
        turnovers.append(turnover)
    weeks = [mppm(daily[i:i + 5]) for i in range(0, len(daily) - 4, 5)]
    weeks_sorted = sorted(weeks)
    return {
        "gross_cap": gross_cap,
        "days": float(len(daily)),
        "weeks": float(len(weeks)),
        "daily_mppm": mppm(daily),
        "mean_daily_pct": statistics.fmean(daily) * 100,
        "daily_vol_pct": statistics.pstdev(daily) * 100,
        "week_mppm_median": statistics.median(weeks),
        "week_mppm_p25": weeks_sorted[len(weeks_sorted) // 4],
        "week_mppm_p75": weeks_sorted[3 * len(weeks_sorted) // 4],
        "share_weeks_above_par": sum(1 for w in weeks if w > 0) / len(weeks),
        "worst_week_mppm": weeks_sorted[0],
        "mean_gross": statistics.fmean(grosses),
        "mean_turnover": statistics.fmean(turnovers),
    }


# --------------------------------------------------------------------------
# Live execution
# --------------------------------------------------------------------------

def load_api_key() -> str:
    key = os.environ.get("CT_API_KEY", "").strip()
    if key:
        return key
    key_file = os.environ.get("CT_API_KEY_FILE", "").strip()
    if key_file:
        doc = json.loads(Path(key_file).read_text(encoding="utf-8"))
        for field in ("api_key", "key", "CT_API_KEY"):
            if doc.get(field):
                return str(doc[field])
    raise RuntimeError("set CT_API_KEY or CT_API_KEY_FILE (0600, outside repo)")


def next_sequence(state_path: Path) -> int:
    """Monotonic order counter, persisted so tags never repeat."""
    try:
        value = int(json.loads(state_path.read_text(encoding="utf-8"))["seq"])
    except (OSError, ValueError, KeyError, TypeError):
        value = int(time.time())
    value += 1
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({"seq": value}) + "\n", encoding="utf-8")
    return value


def round_qty(qty: float, increment: float, minimum: float) -> float:
    if increment > 0:
        qty = math.floor(qty / increment) * increment
    return qty if qty >= minimum else 0.0


def run_live(commit8: str) -> int:
    if not re.fullmatch(r"[0-9a-f]{8}", commit8):
        raise RuntimeError("RACE_COMMIT8 must be 8 lowercase hex characters")
    open_now, why = market_open(datetime.now(timezone.utc))
    if not open_now:
        print(f"market closed: {why}; no orders placed")
        return 2
    api_key = load_api_key()
    base = os.environ.get("PREDICTED_API_URL", API_BASE).rstrip("/")

    instruments_doc = fetch_json(f"{base}/v1/instruments?asset_class=fx",
                                 api_key=api_key)
    instruments = {str(item["symbol"]): item
                   for item in instruments_doc.get("items", [])}
    account = fetch_json(f"{base}/v1/account", api_key=api_key)
    equity = float(account.get("equity") or 0.0)
    if equity <= 0:
        raise RuntimeError("account equity unavailable")
    positions_doc = fetch_json(f"{base}/v1/positions", api_key=api_key)
    current_frac: dict[str, float] = {}
    for item in positions_doc.get("items", []):
        symbol = str(item.get("symbol"))
        value = item.get("market_value")
        if value is None:
            value = item.get("cost_basis") or 0
        current_frac[symbol] = float(value) / equity

    mids, histories = load_market()
    # Note: every pair reports tradable=false while the market is shut,
    # so that flag cannot gate entries; the hours check above does.
    # close_only is the real exclusion: a pair that left the list may
    # only be reduced, never opened.
    views = [v for v in build_views(mids, histories)
             if v.symbol in instruments
             and not instruments[v.symbol].get("close_only", False)]
    size_targets(views)
    orders = plan_orders(views, equity, current_frac, mids)
    print_plan(views, orders, equity)

    state_path = Path(os.environ.get(
        "BOT_STATE_FILE",
        str(Path.home() / ".cache" / "northline-carry-fx" / "state.json")))
    placed = 0
    for order in orders:
        spec = instruments[order.symbol]
        qty = round_qty(order.qty,
                        float(spec.get("qty_increment") or 0),
                        float(spec.get("min_qty") or 0))
        if qty <= 0:
            print(f"  skip {order.symbol}: below minimum quantity")
            continue
        seq = next_sequence(state_path)
        client_order_id = f"mf1.{commit8}.{seq}"
        payload = {
            "client_order_id": client_order_id,
            "symbol": order.symbol,
            "asset_class": "fx",
            "side": order.side,
            "type": "market",
            "qty": f"{qty:.8f}".rstrip("0").rstrip("."),
            "time_in_force": "gtc",
        }
        try:
            accepted = fetch_json(f"{base}/v1/orders", api_key=api_key,
                                  payload=payload)
        except RuntimeError as exc:
            print(f"  refused {order.symbol}: {exc}")
            continue
        placed += 1
        receipt = accepted.get("receipt") or {}
        print(f"  placed {client_order_id} {order.side} {order.symbol} "
              f"qty {payload['qty']} order {receipt.get('order_id', '?')}")
    account = fetch_json(f"{base}/v1/account", api_key=api_key)
    print(f"orders placed {placed}; equity now ${float(account['equity']):,.2f}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--plan", action="store_true",
                       help="print targets and implied orders, place nothing")
    group.add_argument("--backtest", action="store_true",
                       help="walk the rules over Kraken daily history")
    group.add_argument("--live", action="store_true",
                       help="place tagged orders on predicted.gg")
    parser.add_argument("--equity", type=float, default=100_000.0,
                        help="equity for --plan (default paper start)")
    args = parser.parse_args(argv)

    if args.backtest:
        for cap in (0.6, 1.0, 1.5):
            print(json.dumps(backtest(cap), indent=2))
        return 0
    if args.live:
        return run_live(os.environ.get("RACE_COMMIT8", "").strip().lower())
    mids, histories = load_market()
    views = build_views(mids, histories)
    orders = plan_orders(views, args.equity, {}, mids)
    open_now, why = market_open(datetime.now(timezone.utc))
    print(f"market: {why}")
    print_plan(views, orders, args.equity)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
