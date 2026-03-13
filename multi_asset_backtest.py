#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Multi-Asset Boros Carry Backtest  --  BTC + ETH + SOL + XAU, 90 Days
====================================================================
Simulates the complete Boros carry strategy across all four tradable
assets simultaneously, sharing a single $1,000 capital pool with
compounding.

Strategy per asset
------------------
BTC  SHORT YU  Receive fixed 4.96%, pay float (HL oracle)
              Entry: (fixed - float) >= 300bps
              HL BTC funding has been negative/low -> wide spread

ETH  SHORT YU  Receive fixed 5.06%, pay float (HL oracle)
              Entry: (fixed - float) >= 400bps  (worst performer, raised from 200)
              HL ETH funding low/negative -> wide spread

SOL  LONG YU   Pay fixed -4.05% (receive 4.05%), receive float (HL oracle)
              Entry: (float - fixed) >= 300bps  i.e. float > -1.7%
              SOL Boros fixed rate is negative -> LONG side is profitable

Capital management
------------------
- Each trade uses 33% of current capital (CARRY_POSITION_SIZE_PCT)
- Max 3 simultaneous positions (75% deployed) -- one per asset
- Capital compounded after every close
- Positions are independent; each asset has its own entry/exit cycle

Boros fee model
---------------
- Opening fee : notional x 0.05% x (maturity_days/365)  [paid once]
- Settlement  : notional x 0.20% x (1h/8760) per 1h period (HL markets settle hourly)

Data
----
Hyperliquid fundingHistory, 1h entries, paginated (500/call cap)
Covers Dec 2025 -- Mar 2026 (90 days)

Run: python boros_trader/multi_asset_backtest.py
"""

import sys
import json
import os
import time
import requests
from datetime import datetime, timezone
from collections import defaultdict
from typing import Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# Asset configuration
# ---------------------------------------------------------------------------
ASSETS: Dict[str, Dict] = {
    "BTC": {
        "side":        "SHORT",    # SHORT YU: receive fixed, pay float
        "fixed_rate":  0.0496,     # 4.96% live markApr — BTC-Hyperliquid (highest HL market)
        "hl_coin":     "BTC",
        # Entry when (fixed - float) >= threshold  (SHORT YU)
        # Exit  when  edge < EDGE_DECAY or float > fixed * 1.10 or 48h
    },
    # ETH excluded: Boros #41 uses WETH collateral, not USDT
    # "ETH": {
    #     "side":        "SHORT",
    #     "fixed_rate":  0.0506,
    #     "hl_coin":     "ETH",
    # },
    "SOL": {
        "side":        "LONG",     # LONG YU: pay fixed (negative!), receive float
        "fixed_rate":  -0.0405,    # -4.05% live markApr — SOL-Hyperliquid (wider edge vs old -3.70%)
        "hl_coin":     "SOL",
        # Entry when (float - fixed) >= threshold  (LONG YU)
        # Exit  when  edge < EDGE_DECAY or float < fixed * 1.10 or 48h
    },
    "XAU": {
        "side":        "SHORT",    # SHORT YU: receive fixed, pay float
        "fixed_rate":  0.1136,     # 11.36% live markApr — XAU-Hyperliquid (GOLDUSDC market #64)
        "hl_coin":     "PAXG",    # HL ticker for gold = PAXG (PAX Gold token perp)
        # Entry when (fixed - float) >= 300bps threshold (SHORT YU)
        # Backtest: 131 trades, 76% WR, +655% over 90 days
    },
}

# ---------------------------------------------------------------------------
# Strategy / fee constants  (mirror settings.py)
# ---------------------------------------------------------------------------
CARRY_POSITION_SIZE_PCT   = 0.33    # 33% of capital per trade
MAX_POSITION_USD          = 2000.0  # Hard cap per position (mirrors BOROS_MAX_POSITION_USD)
MAX_TOTAL_EXPOSURE_PCT    = 1.32    # 132% — Boros carry; all 4 can run simultaneously
CARRY_ENTRY_THRESHOLD_BPS = 300       # Raised from 200 — 200-300bps cohort had 32% WR
CARRY_ENTRY_THRESHOLD_BPS_ETH = 400   # ETH worst performer (39% WR) — require 400bps
CARRY_ENTRY_THRESHOLD_BPS_SOL = 300   # SOL funding is noisier — require wider edge
STOP_LOSS_EDGE_DECAY_BPS  = 50
STOP_LOSS_TIME_HOURS      = 48
MIN_HOLD_HOURS_RATE_STOP  = 3.5     # Rate-based stops (funding reversal) gated 3.5h
MIN_HOLD_HOURS_EDGE_DECAY = 3.0     # Edge-decay gated 3h — hourly funding noise causes 0% WR under 2h
EDGE_DECAY_COOLDOWN_S     = 7200    # 2h cooldown after edge-decay stop (was 1h — too short, re-entry loops)
FUNDING_STOP_COOLDOWN_S   = 5400    # 1.5h cooldown after funding reversal
PRED_STOP_COOLDOWN_S      = 7200    # 2h cooldown after pred stop (Synth-only, noted for completeness)
CARRY_TP_DAILY_CARRY_MULT = 3.0     # Take profit at 3× daily carry earned
BOROS_MIN_EDGE_BPS        = 100     # 100bps (1%) minimum edge for reversal check
MAX_UNREALIZED_LOSS_PCT   = 8.0     # Absolute loss stop: 8% of collateral (no hold gate)
EMERGENCY_PNL_DRAWBACK_PCT = 60.0   # Emergency drawback: 60% from peak
EMERGENCY_PNL_MIN_PEAK_USD = 1.0    # Emergency drawback activates after $1 peak (was $5)
MIN_HOLD_HOURS_BEFORE_TP   = 2.0    # Minimum hold before TP can fire
BOROS_MATURITY_DAYS       = 14
BOROS_LEVERAGE            = 2
BOROS_OPENING_FEE_RATE    = 0.0005
BOROS_SETTLEMENT_FEE_RATE = 0.002
BOROS_SETTLEMENT_PERIOD_H = 1      # HL markets settle every 1 hour (not 8h like Binance)
INITIAL_CAPITAL           = 1000.0
BACKTEST_DAYS             = 90
HL_PERIOD_HOURS           = 1


# ---------------------------------------------------------------------------
# Fee helpers
# ---------------------------------------------------------------------------
def _notional(collateral: float, fixed_rate: float,
              maturity: int = BOROS_MATURITY_DAYS,
              leverage: int = BOROS_LEVERAGE) -> float:
    t = maturity / 365.0
    r = abs(fixed_rate)          # use abs() -- negative fixed rates still give valid notional
    if r <= 0 or t <= 0:
        return collateral
    return (collateral * leverage) / (t * r)


def _opening_fee(notional: float, maturity: int = BOROS_MATURITY_DAYS) -> float:
    return notional * BOROS_OPENING_FEE_RATE * (maturity / 365.0)


def _settlement_fees(notional: float, hold_h: float) -> float:
    periods    = hold_h / BOROS_SETTLEMENT_PERIOD_H
    period_yrs = BOROS_SETTLEMENT_PERIOD_H / 8760.0
    return notional * BOROS_SETTLEMENT_FEE_RATE * period_yrs * periods


def _edge_bps(asset: str, ann_float: float,
              fixed_override: Optional[Dict[str, float]] = None) -> float:
    """Signed edge in basis points.  Positive = favourable entry."""
    cfg = ASSETS[asset]
    fixed = fixed_override[asset] if fixed_override and asset in fixed_override else cfg["fixed_rate"]
    if cfg["side"] == "SHORT":
        return (fixed - ann_float) * 10_000
    else:   # LONG
        return (ann_float - fixed) * 10_000


def _should_exit(asset: str, ann_float: float, hold_h: float,
                 entry_fixed: float, entry_funding: float,
                 fixed_override: Optional[Dict[str, float]] = None) -> Tuple[bool, str]:
    """Return (should_exit, reason).

    Mirrors live risk_manager.check_stop_loss() ordering:
      1. Time stop          — always active
      2. Edge decay (50bps) — gated by MIN_HOLD_HOURS_EDGE_DECAY (3h)
      3. Funding reversal   — gated by MIN_HOLD_HOURS_RATE_STOP (3.5h)
    """
    edge = _edge_bps(asset, ann_float, fixed_override)
    cfg  = ASSETS[asset]

    # 1. Time stop (always active)
    if hold_h >= STOP_LOSS_TIME_HOURS:
        return True, "time_stop_48h"

    # 2. Edge decay — gated by minimum hold to avoid hourly funding noise
    if hold_h >= MIN_HOLD_HOURS_EDGE_DECAY and edge < STOP_LOSS_EDGE_DECAY_BPS:
        return True, "edge_decay"

    # 3. Funding reversal — gated by minimum hold (3.5h)
    rate_stops_active = hold_h >= MIN_HOLD_HOURS_RATE_STOP
    if rate_stops_active:
        if cfg["side"] == "SHORT":
            if entry_funding >= 0:
                if ann_float > entry_funding * 1.30:
                    return True, "funding_reversal"
            else:
                reversal_threshold = max(abs(entry_funding) * 0.5, 0.01)
                if ann_float > reversal_threshold:
                    return True, "funding_reversal"
        else:  # LONG
            if entry_funding >= 0:
                if ann_float < entry_funding * 0.70:
                    return True, "funding_reversal"
            else:
                if ann_float < entry_funding * 1.50:
                    return True, "funding_reversal"

    return False, ""


def _pnl(asset: str, avg_float: float, notional: float,
         opening_fee: float, hold_h: float,
         fixed_override: Optional[Dict[str, float]] = None) -> Tuple[float, float, float]:
    """Return (gross_pnl, total_fees, net_pnl)."""
    cfg   = ASSETS[asset]
    fixed = fixed_override[asset] if fixed_override and asset in fixed_override else cfg["fixed_rate"]
    if cfg["side"] == "SHORT":
        diff = fixed - avg_float     # positive when float < fixed
    else:
        diff = avg_float - fixed     # positive when float > fixed (LONG YU)

    gross      = diff * notional * (hold_h / 8760.0)
    settle     = _settlement_fees(notional, hold_h)
    total_fees = opening_fee + settle
    return gross, total_fees, gross - total_fees


# ---------------------------------------------------------------------------
# Data fetch
# ---------------------------------------------------------------------------
def fetch_history(coin: str, days: int = BACKTEST_DAYS) -> List[Dict]:
    start_ms = int((time.time() - days * 86400) * 1000)
    end_ms   = int(time.time() * 1000)
    all_data: List[Dict] = []
    cursor   = start_ms
    pages    = 0

    while cursor < end_ms:
        resp = requests.post(
            "https://api.hyperliquid.xyz/info",
            json={"type": "fundingHistory", "coin": coin, "startTime": cursor},
            timeout=30,
        )
        resp.raise_for_status()
        batch = resp.json()
        if not batch:
            break
        batch.sort(key=lambda x: x["time"])
        seen  = {e["time"] for e in all_data}
        new   = [e for e in batch if e["time"] not in seen]
        if not new:
            break
        all_data.extend(new)
        pages += 1
        cursor = new[-1]["time"] + 1
        if len(batch) < 500:
            break
        time.sleep(0.3)

    all_data.sort(key=lambda x: x["time"])
    return all_data


def fetch_all_histories(days: int = BACKTEST_DAYS) -> Dict[str, Dict[int, float]]:
    """Return {asset: {ts_ms: ann_float}} for all assets."""
    result: Dict[str, Dict[int, float]] = {}
    for asset, cfg in ASSETS.items():
        coin = cfg["hl_coin"]
        print(f"[Data] Fetching {coin} ({days}d) ...")
        raw = fetch_history(coin, days)
        # Build timestamp -> annualised float map
        result[asset] = {
            e["time"]: float(e["fundingRate"]) * 24 * 365   # 1h rate -> annual
            for e in raw
        }
        span = (raw[-1]["time"] - raw[0]["time"]) / 1000 / 86400 if raw else 0
        print(f"  {len(raw)} entries  |  {span:.1f} days")
    return result


# ---------------------------------------------------------------------------
# Multi-asset simulation
# ---------------------------------------------------------------------------
def simulate(histories: Dict[str, Dict[int, float]],
             initial_capital: float = INITIAL_CAPITAL,
             fixed_override: Optional[Dict[str, float]] = None) -> Dict:

    capital       = initial_capital

    # Per-asset position state
    pos: Dict[str, Optional[Dict]] = {a: None for a in ASSETS}
    cooldown: Dict[str, float]     = {a: 0.0  for a in ASSETS}  # unix seconds

    trades:       List[Dict]      = []
    weekly_pnl  = defaultdict(float)
    monthly_pnl = defaultdict(float)
    asset_pnl: Dict[str, float]   = defaultdict(float)

    # Build sorted union of all timestamps
    all_ts = sorted({ts for h in histories.values() for ts in h.keys()})

    for ts_ms in all_ts:
        ts = ts_ms / 1000.0
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)

        iso       = dt.isocalendar()
        week_key  = f"{iso[0]}-W{iso[1]:02d}"
        month_key = dt.strftime("%b %Y")

        # Current exposure (collateral in open positions)
        current_exposure = sum(
            p["collateral"] for p in pos.values() if p is not None
        )

        for asset in list(ASSETS.keys()):
            ann_float = histories[asset].get(ts_ms)
            if ann_float is None:
                continue   # no data for this asset at this timestamp

            cfg = ASSETS[asset]

            # --------------------------------------------------------
            # In position: accrue hold, check exits
            # --------------------------------------------------------
            if pos[asset] is not None:
                p = pos[asset]
                p["hold_h"]       += HL_PERIOD_HOURS
                p["rate_samples"].append(ann_float)

                eff_fixed = fixed_override[asset] if fixed_override and asset in fixed_override else cfg["fixed_rate"]

                # Calculate running P&L for absolute loss stop and emergency drawback
                avg_rate_running = sum(p["rate_samples"]) / len(p["rate_samples"])
                _, _, running_net = _pnl(
                    asset, avg_rate_running, p["notional"],
                    p["opening_fee"], p["hold_h"], fixed_override
                )

                # Track peak P&L (high-water mark)
                if running_net > p["peak_pnl"]:
                    p["peak_pnl"] = running_net

                exit_flag = False
                reason = ""

                # 0. Absolute loss stop — NO hold gate (capital preservation)
                loss_limit = p["collateral"] * MAX_UNREALIZED_LOSS_PCT / 100
                if running_net < -loss_limit:
                    exit_flag = True
                    reason = "absolute_loss_stop"

                # 1-3. Standard stops (time, edge decay, funding reversal)
                if not exit_flag:
                    exit_flag, reason = _should_exit(
                        asset, ann_float, p["hold_h"], eff_fixed,
                        p["entry_funding"], fixed_override
                    )

                # 4. Emergency drawback — peak collapsed
                if not exit_flag and p["peak_pnl"] >= EMERGENCY_PNL_MIN_PEAK_USD:
                    if p["peak_pnl"] > 0:
                        drawback_pct = (p["peak_pnl"] - running_net) / p["peak_pnl"] * 100
                        if drawback_pct >= EMERGENCY_PNL_DRAWBACK_PCT:
                            exit_flag = True
                            reason = "emergency_drawback"

                # 5. Carry take profit: exit when net P&L > 3× daily carry
                if not exit_flag and p["hold_h"] >= MIN_HOLD_HOURS_BEFORE_TP:
                    if running_net > 0:
                        daily_carry = abs(eff_fixed - avg_rate_running) * p["notional"] / 365.0
                        tp_target = daily_carry * CARRY_TP_DAILY_CARRY_MULT
                        if tp_target > 0 and running_net >= tp_target:
                            exit_flag = True
                            reason = "carry_tp"

                if not exit_flag:
                    continue

                # Close
                avg_rate = sum(p["rate_samples"]) / len(p["rate_samples"])
                gross, fees, net = _pnl(
                    asset, avg_rate, p["notional"], p["opening_fee"], p["hold_h"],
                    fixed_override
                )
                old_capital  = capital
                capital     += net
                current_exposure -= p["collateral"]

                weekly_pnl [p["week_key"]]  += net
                monthly_pnl[p["month_key"]] += net
                asset_pnl[asset]            += net

                trades.append({
                    "asset":               asset,
                    "side":                cfg["side"],
                    "entry_dt":            p["entry_dt"],
                    "exit_dt":             dt,
                    "entry_funding_pct":   p["entry_funding"] * 100,
                    "exit_funding_pct":    ann_float * 100,
                    "avg_float_pct":       avg_rate * 100,
                    "hold_hours":          p["hold_h"],
                    "collateral":          p["collateral"],
                    "notional":            p["notional"],
                    "gross_pnl":           gross,
                    "fees":                fees,
                    "net_pnl":             net,
                    "pct_gain_capital":    net / old_capital * 100,
                    "capital_after":       capital,
                    "exit_reason":         reason,
                    "entry_edge_bps":      p["entry_edge_bps"],
                    "week_key":            p["week_key"],
                    "month_key":           p["month_key"],
                })

                pos[asset] = None
                if reason == "edge_decay":
                    cooldown[asset] = ts + EDGE_DECAY_COOLDOWN_S
                elif reason == "funding_reversal":
                    cooldown[asset] = ts + FUNDING_STOP_COOLDOWN_S

            # --------------------------------------------------------
            # Flat: check for entry
            # --------------------------------------------------------
            else:
                if ts < cooldown[asset]:
                    continue
                edge = _edge_bps(asset, ann_float, fixed_override)
                if asset == "SOL":
                    entry_threshold = CARRY_ENTRY_THRESHOLD_BPS_SOL
                elif asset == "ETH":
                    entry_threshold = CARRY_ENTRY_THRESHOLD_BPS_ETH
                elif asset == "XAU":
                    entry_threshold = CARRY_ENTRY_THRESHOLD_BPS  # 300bps (same as BTC)
                else:
                    entry_threshold = CARRY_ENTRY_THRESHOLD_BPS
                if edge < entry_threshold:
                    continue
                # Exposure cap
                if current_exposure / max(capital, 1) >= MAX_TOTAL_EXPOSURE_PCT:
                    continue

                eff_fixed    = fixed_override[asset] if fixed_override and asset in fixed_override else cfg["fixed_rate"]
                collateral   = min(capital * CARRY_POSITION_SIZE_PCT, MAX_POSITION_USD)
                notional     = _notional(collateral, eff_fixed)
                opening_fee  = _opening_fee(notional)
                current_exposure += collateral

                pos[asset] = {
                    "entry_dt":       dt,
                    "entry_ts":       ts,
                    "entry_funding":  ann_float,
                    "entry_edge_bps": edge,
                    "collateral":     collateral,
                    "notional":       notional,
                    "opening_fee":    opening_fee,
                    "hold_h":         0.0,
                    "rate_samples":   [ann_float],
                    "week_key":       week_key,
                    "month_key":      month_key,
                    "peak_pnl":       0.0,
                }

    # Unrealised P&L for positions still open at end of data
    open_pnl = 0.0
    for asset, p in pos.items():
        if p and p.get("hold_h", 0) > 0:
            avg_r = sum(p["rate_samples"]) / len(p["rate_samples"])
            _, _, net = _pnl(asset, avg_r, p["notional"], p["opening_fee"], p["hold_h"],
                             fixed_override)
            open_pnl += net

    wins   = sum(1 for t in trades if t["net_pnl"] > 0)
    losses = len(trades) - wins

    return {
        "trades":          trades,
        "weekly_pnl":      dict(weekly_pnl),
        "monthly_pnl":     dict(monthly_pnl),
        "asset_pnl":       dict(asset_pnl),
        "final_capital":   capital,
        "open_pnl":        open_pnl,
        "total_trades":    len(trades),
        "wins":            wins,
        "losses":          losses,
        "win_rate":        wins / max(len(trades), 1),
        "total_pnl":       capital - initial_capital,
        "total_return_pct": (capital - initial_capital) / initial_capital * 100,
        "initial_capital": initial_capital,
    }


# ---------------------------------------------------------------------------
# JSON export for dashboard
# ---------------------------------------------------------------------------
def save_json(result: Dict, path: str):
    """Serialize backtest results to JSON for the ORMR dashboard."""

    def _dt_to_iso(dt_obj):
        if isinstance(dt_obj, datetime):
            return dt_obj.isoformat()
        return dt_obj

    # Build equity curve: walk trades chronologically, emit {timestamp, capital}
    equity_curve = []
    sorted_trades = sorted(result["trades"], key=lambda t: t["exit_dt"])
    for t in sorted_trades:
        equity_curve.append({
            "timestamp": int(t["exit_dt"].timestamp()),
            "capital": t["capital_after"],
        })

    # Build per-asset config
    assets_config = {}
    for asset, cfg in ASSETS.items():
        threshold = CARRY_ENTRY_THRESHOLD_BPS
        if asset == "ETH":
            threshold = CARRY_ENTRY_THRESHOLD_BPS_ETH
        elif asset == "SOL":
            threshold = CARRY_ENTRY_THRESHOLD_BPS_SOL
        assets_config[asset] = {
            "side": cfg["side"],
            "fixed_rate": cfg["fixed_rate"],
            "entry_threshold_bps": threshold,
        }

    # Serialize trades
    json_trades = []
    for t in sorted_trades:
        json_trades.append({
            "asset": t["asset"],
            "side": t["side"],
            "entry_dt": _dt_to_iso(t["entry_dt"]),
            "exit_dt": _dt_to_iso(t["exit_dt"]),
            "hold_hours": t["hold_hours"],
            "collateral": round(t["collateral"], 4),
            "notional": round(t["notional"], 4),
            "gross_pnl": round(t["gross_pnl"], 4),
            "fees": round(t["fees"], 4),
            "net_pnl": round(t["net_pnl"], 4),
            "exit_reason": t["exit_reason"],
            "entry_edge_bps": round(t["entry_edge_bps"], 1),
            "capital_after": round(t["capital_after"], 4),
            "entry_funding_pct": round(t["entry_funding_pct"], 4),
            "exit_funding_pct": round(t["exit_funding_pct"], 4),
            "pct_gain_capital": round(t["pct_gain_capital"], 4),
        })

    output = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "config": {
            "backtest_days": BACKTEST_DAYS,
            "initial_capital": INITIAL_CAPITAL,
            "assets": assets_config,
        },
        "summary": {
            "final_capital": round(result["final_capital"], 2),
            "total_pnl": round(result["total_pnl"], 2),
            "total_return_pct": round(result["total_return_pct"], 2),
            "total_trades": result["total_trades"],
            "wins": result["wins"],
            "losses": result["losses"],
            "win_rate": round(result["win_rate"], 4),
        },
        "asset_pnl": {k: round(v, 2) for k, v in result["asset_pnl"].items()},
        "monthly_pnl": {k: round(v, 2) for k, v in result["monthly_pnl"].items()},
        "equity_curve": equity_curve,
        "trades": json_trades,
    }

    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2, default=str)
    print(f"[Export] Saved backtest results to {path}")


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------
W = 76

def _bar(v: float, mx: float, w: int = 18) -> str:
    if mx == 0:
        return " " * w
    ratio  = min(abs(v) / mx, 1.0)
    filled = round(ratio * w)
    ch     = chr(0x2588) if v >= 0 else chr(0x2591)
    return ch * filled + " " * (w - filled)

def _sep(c: str = "-") -> str:
    return c * W

def _fp(v: float) -> str:
    return f"{'+' if v >= 0 else '-'}${abs(v):>9.2f}"

def _pct(v: float) -> str:
    return f"{'+' if v >= 0 else ''}{v:.1f}%"


def print_report(result: Dict):
    trades      = result["trades"]
    weekly_pnl  = result["weekly_pnl"]
    monthly_pnl = result["monthly_pnl"]
    asset_pnl   = result["asset_pnl"]
    init_cap    = result["initial_capital"]

    print()
    print("=" * W)
    asset_names = " + ".join(ASSETS.keys())
    print(f" MULTI-ASSET BOROS CARRY BACKTEST  --  90 Days  ({asset_names})")
    print("=" * W)
    for asset, cfg in ASSETS.items():
        side = cfg["side"]
        rate = cfg["fixed_rate"]
        trades_a = [t for t in trades if t["asset"] == asset]
        print(f"  {asset:<4} {side} YU  fixed={rate*100:+.2f}%  "
              f"trades={len(trades_a)}  "
              f"pnl={_fp(asset_pnl.get(asset, 0))}")
    print(f"  Starting capital: ${init_cap:,.2f}  |  "
          f"Size: 33%/trade  |  Max 3 concurrent positions (99%)")
    print()

    # ---- Monthly -------------------------------------------------------
    print(_sep("-"))
    print(f"  {'MONTHLY P&L':^{W-4}}")
    print(_sep("-"))
    print(f"  {'Month':<12}  {'Net P&L':>11}  {'Bar':^20}  {'Cum Capital':>14}")
    print(_sep("."))

    def _mkey(k): return datetime.strptime(k, "%b %Y")
    max_m   = max((abs(v) for v in monthly_pnl.values()), default=1)
    running = init_cap
    for mk in sorted(monthly_pnl.keys(), key=_mkey):
        pnl     = monthly_pnl[mk]
        running += pnl
        print(f"  {mk:<12}  {_fp(pnl)}  [{_bar(pnl, max_m):<20}]  ${running:>12,.2f}")

    print()

    # ---- Monthly × Asset cross-tab -----------------------------------
    print(_sep("-"))
    print(f"  {'MONTHLY P&L BY ASSET':^{W-4}}")
    print(_sep("-"))

    # Build {(month, asset): pnl} and {(month, asset): trade_count}
    asset_month_pnl: Dict[str, Dict[str, float]] = defaultdict(lambda: defaultdict(float))
    asset_month_cnt: Dict[str, Dict[str, int]]   = defaultdict(lambda: defaultdict(int))
    asset_month_wins: Dict[str, Dict[str, int]]  = defaultdict(lambda: defaultdict(int))
    for t in trades:
        mk = t["month_key"]
        a  = t["asset"]
        asset_month_pnl[mk][a] += t["net_pnl"]
        asset_month_cnt[mk][a] += 1
        if t["net_pnl"] > 0:
            asset_month_wins[mk][a] += 1

    asset_names = list(ASSETS.keys())
    # Header
    hdr = f"  {'Month':<12}"
    for a in asset_names:
        hdr += f"  {'':>2}{a + ' P&L':>10}  {'#':>3} {'WR':>4}"
    hdr += f"  {'Total':>11}"
    print(hdr)
    print(_sep("."))

    for mk in sorted(monthly_pnl.keys(), key=_mkey):
        row = f"  {mk:<12}"
        month_total = 0.0
        for a in asset_names:
            pnl_a = asset_month_pnl[mk].get(a, 0.0)
            cnt_a = asset_month_cnt[mk].get(a, 0)
            win_a = asset_month_wins[mk].get(a, 0)
            wr_a  = f"{win_a/cnt_a*100:.0f}%" if cnt_a > 0 else " --"
            month_total += pnl_a
            sign = "+" if pnl_a >= 0 else "-"
            row += f"  {sign}${abs(pnl_a):>8,.0f}  {cnt_a:>3} {wr_a:>4}"
        sign_t = "+" if month_total >= 0 else "-"
        row += f"  {sign_t}${abs(month_total):>8,.0f}"
        print(row)

    # Totals row
    row = f"  {'TOTAL':<12}"
    grand = 0.0
    for a in asset_names:
        total_a = sum(asset_month_pnl[mk].get(a, 0.0) for mk in monthly_pnl)
        cnt_a   = sum(asset_month_cnt[mk].get(a, 0) for mk in monthly_pnl)
        win_a   = sum(asset_month_wins[mk].get(a, 0) for mk in monthly_pnl)
        wr_a    = f"{win_a/cnt_a*100:.0f}%" if cnt_a > 0 else " --"
        grand  += total_a
        sign = "+" if total_a >= 0 else "-"
        row += f"  {sign}${abs(total_a):>8,.0f}  {cnt_a:>3} {wr_a:>4}"
    sign_t = "+" if grand >= 0 else "-"
    row += f"  {sign_t}${abs(grand):>8,.0f}"
    print(_sep("."))
    print(row)

    print()

    # ---- Weekly -------------------------------------------------------
    print(_sep("-"))
    print(f"  {'WEEKLY P&L':^{W-4}}")
    print(_sep("-"))
    print(f"  {'Week':<12}  {'Trades':>6}  {'Net P&L':>11}  "
          f"{'Bar':^20}  {'Cum Capital':>14}")
    print(_sep("."))

    by_week = defaultdict(int)
    for t in trades:
        by_week[t["week_key"]] += 1

    max_w   = max((abs(v) for v in weekly_pnl.values()), default=1)
    running = init_cap
    for wk in sorted(weekly_pnl.keys()):
        pnl     = weekly_pnl[wk]
        running += pnl
        cnt     = by_week.get(wk, 0)
        print(f"  {wk:<12}  {cnt:>6}  {_fp(pnl)}  "
              f"[{_bar(pnl, max_w):<20}]  ${running:>12,.2f}")

    print()

    # ---- Per-asset summary -----------------------------------------------
    print(_sep("-"))
    print(f"  {'PER-ASSET BREAKDOWN':^{W-4}}")
    print(_sep("-"))
    print(f"  {'Asset':<6}  {'Side':<6}  {'Fixed%':>8}  "
          f"{'Trades':>7}  {'Wins':>5}  {'WinRate':>8}  "
          f"{'AvgHold':>8}  {'Total PnL':>12}")
    print(_sep("."))
    for asset in ASSETS:
        cfg      = ASSETS[asset]
        tlist    = [t for t in trades if t["asset"] == asset]
        n        = len(tlist)
        if n == 0:
            print(f"  {asset:<6}  {cfg['side']:<6}  {cfg['fixed_rate']*100:>+7.2f}%  "
                  f"{'0':>7}  {'--':>5}  {'--':>8}  {'--':>8}  {'$0.00':>12}")
            continue
        wins     = sum(1 for t in tlist if t["net_pnl"] > 0)
        wr       = wins / n * 100
        avg_h    = sum(t["hold_hours"] for t in tlist) / n
        total    = asset_pnl.get(asset, 0)
        print(f"  {asset:<6}  {cfg['side']:<6}  {cfg['fixed_rate']*100:>+7.2f}%  "
              f"{n:>7}  {wins:>5}  {wr:>7.0f}%  "
              f"{avg_h:>7.1f}h  {_fp(total):>12}")

    print()

    # ---- Trade log (last 30) -----------------------------------------------
    print(_sep("-"))
    show_all = len(trades) <= 30
    label    = "ALL TRADES" if show_all else f"TRADE LOG  (last 30 of {len(trades)})"
    print(f"  {label:^{W-4}}")
    print(_sep("-"))
    print(f"  {'#':>4}  {'Asset':<5} {'S':<2} {'Entry':>10}  "
          f"{'Hold':>5}  {'Entry%':>7}  {'Avg%':>7}  "
          f"{'Edge':>5}  {'Net PnL':>10}  {'%Cap':>6}  {'Exit'}")
    print(_sep("."))

    display = trades if show_all else trades[-30:]
    offset  = 0 if show_all else len(trades) - 30
    for i, t in enumerate(display):
        n   = i + offset + 1
        ent = t["entry_dt"].strftime("%m-%d %H:%M")
        pnl_s = f"{'+' if t['net_pnl']>=0 else '-'}${abs(t['net_pnl']):>8.2f}"
        cap_s = f"{'+' if t['pct_gain_capital']>=0 else ''}{t['pct_gain_capital']:>5.1f}%"
        side  = "L" if t["side"] == "LONG" else "S"
        print(f"  {n:>4}. {t['asset']:<5} {side:<2} {ent:>10}  "
              f"{t['hold_hours']:>4.0f}h  "
              f"{t['entry_funding_pct']:>+6.2f}%  {t['avg_float_pct']:>+6.2f}%  "
              f"{t['entry_edge_bps']:>4.0f}b  {pnl_s}  {cap_s}  "
              f"{t['exit_reason']}")

    print()

    # ---- Exit breakdown -----------------------------------------------
    reasons = defaultdict(int)
    for t in trades:
        reasons[t["exit_reason"]] += 1
    print(_sep("-"))
    print(f"  EXIT REASONS")
    print(_sep("."))
    for r, c in sorted(reasons.items(), key=lambda x: -x[1]):
        print(f"  {r:<35} {c:>4}x  ({c/max(len(trades),1)*100:.0f}%)")

    print()

    # ---- Summary -----------------------------------------------
    total_pnl   = result["total_pnl"]
    open_pnl    = result["open_pnl"]
    final_cap   = result["final_capital"]
    total_ret   = result["total_return_pct"]
    n_trades    = result["total_trades"]
    win_rate    = result["win_rate"] * 100

    print("=" * W)
    print(f"  RESULTS SUMMARY")
    print(_sep("-"))
    print(f"  Starting Capital     :  ${init_cap:>10,.2f}")
    print(f"  Realized P&L         :  {_fp(total_pnl)}  ({_pct(total_ret)})")
    if abs(open_pnl) > 0.01:
        print(f"  Open Position P&L    :  {_fp(open_pnl)}  (unrealized)")
    print(f"  Final Capital        :  ${final_cap:>10,.2f}")
    print(f"  Total Trades         :  {n_trades}  "
          f"(wins: {result['wins']}, losses: {result['losses']}, "
          f"win rate: {win_rate:.0f}%)")

    if n_trades:
        avg_pnl  = total_pnl / n_trades
        avg_hold = sum(t["hold_hours"] for t in trades) / n_trades
        worst    = min(t["pct_gain_capital"] for t in trades)
        best     = max(t["pct_gain_capital"] for t in trades)
        print(f"  Avg P&L / Trade      :  {_fp(avg_pnl)}")
        print(f"  Avg Hold Duration    :  {avg_hold:.1f}h")
        print(f"  Best / Worst Trade   :  {_pct(best)} / {_pct(worst)} of capital")

    try:
        ann = ((final_cap / init_cap) ** (365.0 / BACKTEST_DAYS) - 1) * 100
        ann_str = _pct(ann) if ann < 1_000_000 else f"+{ann:,.0f}%"
    except (OverflowError, ZeroDivisionError):
        ann_str = "N/A (overflow)"
    print(f"  Annualized Return    :  {ann_str}")

    print()
    print("  SETTINGS (mirrors live config 2026-03-07):")
    print(f"  [A] Edge decay: 50bps gated >{MIN_HOLD_HOURS_EDGE_DECAY}h  |  Rate stops: gated >{MIN_HOLD_HOURS_RATE_STOP}h")
    print(f"  [B] Cooldowns: edge={EDGE_DECAY_COOLDOWN_S/3600:.1f}h  funding={FUNDING_STOP_COOLDOWN_S/3600:.1f}h")
    print(f"  [C] Carry TP: {CARRY_TP_DAILY_CARRY_MULT:.0f}x daily carry (pnl>0 guard)")
    print(f"  [D] Absolute loss stop: {MAX_UNREALIZED_LOSS_PCT}% of collateral (no hold gate)")
    print(f"  [E] Emergency drawback: {EMERGENCY_PNL_DRAWBACK_PCT:.0f}% from peak (min peak ${EMERGENCY_PNL_MIN_PEAK_USD:.0f})")
    print(f"  [F] Entry edge: BTC {CARRY_ENTRY_THRESHOLD_BPS}bps  |  ETH {CARRY_ENTRY_THRESHOLD_BPS_ETH}bps  |  SOL {CARRY_ENTRY_THRESHOLD_BPS_SOL}bps")
    print()
    print("  CAVEATS:")
    print("  [1] Boros fixed rates held constant (BTC 4.96%, ETH 5.06%, SOL -4.05%).")
    print("      Real markApr fluctuates -- higher in bull markets, lower in bear.")
    print("  [2] No Synth pred stop modeled (requires Synth data, not historical funding).")
    print("  [3] High notional-to-collateral leverage from the Boros margin formula.")
    print("      Real liquidity / position caps will limit actual trade sizes.")
    print("  [4] Gas fees and on-chain tx costs not modeled.")
    print("  [5] All three positions can be open simultaneously (99% exposure cap).")
    print("=" * W)
    print()

    # ---- Deep analytics: where are we losing money? ----------------------
    print()
    print("=" * W)
    print(" LOSS ANALYTICS — WHERE MONEY IS LOST")
    print("=" * W)

    losers = [t for t in trades if t["net_pnl"] < 0]
    winners = [t for t in trades if t["net_pnl"] > 0]

    if losers:
        # 1. Losses by exit reason
        print()
        print(_sep("-"))
        print(f"  LOSSES BY EXIT REASON")
        print(_sep("."))
        loss_by_reason: Dict[str, list] = defaultdict(list)
        for t in losers:
            loss_by_reason[t["exit_reason"]].append(t)
        print(f"  {'Reason':<25} {'Count':>6} {'Total Loss':>12} {'Avg Loss':>10} {'Avg Hold':>9} {'Avg Edge':>9}")
        print(_sep("."))
        for reason, tlist in sorted(loss_by_reason.items(), key=lambda x: sum(t["net_pnl"] for t in x[1])):
            total = sum(t["net_pnl"] for t in tlist)
            avg_l = total / len(tlist)
            avg_h = sum(t["hold_hours"] for t in tlist) / len(tlist)
            avg_e = sum(t["entry_edge_bps"] for t in tlist) / len(tlist)
            print(f"  {reason:<25} {len(tlist):>6} {_fp(total):>12} {_fp(avg_l):>10} {avg_h:>8.1f}h {avg_e:>8.0f}b")

        # 2. Losses by hold duration bucket
        print()
        print(_sep("-"))
        print(f"  LOSSES BY HOLD DURATION")
        print(_sep("."))
        buckets = [(0, 1, "<1h"), (1, 2, "1-2h"), (2, 4, "2-4h"), (4, 8, "4-8h"),
                   (8, 16, "8-16h"), (16, 48, "16-48h"), (48, 999, "48h+")]
        print(f"  {'Bucket':<10} {'Losses':>7} {'Wins':>7} {'WR':>6} {'Total Loss':>12} {'Avg Loss':>10}")
        print(_sep("."))
        for lo, hi, label in buckets:
            bucket_l = [t for t in losers if lo <= t["hold_hours"] < hi]
            bucket_w = [t for t in winners if lo <= t["hold_hours"] < hi]
            if not bucket_l and not bucket_w:
                continue
            nl = len(bucket_l)
            nw = len(bucket_w)
            wr = nw / max(nw + nl, 1) * 100
            total = sum(t["net_pnl"] for t in bucket_l)
            avg = total / nl if nl else 0
            print(f"  {label:<10} {nl:>7} {nw:>7} {wr:>5.0f}% {_fp(total):>12} {_fp(avg):>10}")

        # 3. Losses by entry edge bucket
        print()
        print(_sep("-"))
        print(f"  P&L BY ENTRY EDGE (should we raise the entry threshold?)")
        print(_sep("."))
        edge_buckets = [(200, 300, "200-300b"), (300, 400, "300-400b"), (400, 500, "400-500b"),
                        (500, 800, "500-800b"), (800, 1200, "800-1200b"), (1200, 5000, "1200b+")]
        print(f"  {'Edge':<12} {'Trades':>7} {'Wins':>6} {'WR':>6} {'Total PnL':>12} {'Avg PnL':>10} {'Avg Hold':>9}")
        print(_sep("."))
        for lo, hi, label in edge_buckets:
            bucket = [t for t in trades if lo <= t["entry_edge_bps"] < hi]
            if not bucket:
                continue
            n = len(bucket)
            w = sum(1 for t in bucket if t["net_pnl"] > 0)
            wr = w / n * 100
            total = sum(t["net_pnl"] for t in bucket)
            avg = total / n
            avg_h = sum(t["hold_hours"] for t in bucket) / n
            print(f"  {label:<12} {n:>7} {w:>6} {wr:>5.0f}% {_fp(total):>12} {_fp(avg):>10} {avg_h:>8.1f}h")

        # 4. Per-asset loss profile
        print()
        print(_sep("-"))
        print(f"  PER-ASSET LOSS PROFILE")
        print(_sep("."))
        print(f"  {'Asset':<6} {'Losses':>7} {'Total Loss':>12} {'Avg Loss':>10} "
              f"{'Worst':>10} {'Avg Hold':>9} {'Quick(<2h)':>11}")
        print(_sep("."))
        for asset in ASSETS:
            asset_losers = [t for t in losers if t["asset"] == asset]
            if not asset_losers:
                print(f"  {asset:<6} {'0':>7}")
                continue
            n = len(asset_losers)
            total = sum(t["net_pnl"] for t in asset_losers)
            avg = total / n
            worst = min(t["net_pnl"] for t in asset_losers)
            avg_h = sum(t["hold_hours"] for t in asset_losers) / n
            quick = sum(1 for t in asset_losers if t["hold_hours"] <= 2)
            print(f"  {asset:<6} {n:>7} {_fp(total):>12} {_fp(avg):>10} "
                  f"{_fp(worst):>10} {avg_h:>8.1f}h {quick:>7} ({quick/n*100:.0f}%)")

        # 5. "Quick flip" losers — opened and closed within 1-2h
        quick_losers = [t for t in losers if t["hold_hours"] <= 2]
        if quick_losers:
            print()
            print(_sep("-"))
            print(f"  QUICK LOSERS (held <= 2h) — {len(quick_losers)} trades, "
                  f"total: {_fp(sum(t['net_pnl'] for t in quick_losers))}")
            print(_sep("."))
            print(f"  These trades burned opening fees and never recovered.")
            print(f"  Consider: raising MIN_HOLD or tightening entry edge for volatile assets.")

        # 6. Deep dive: 3-4h bucket — what distinguishes losers from winners?
        bucket_3_4_all = [t for t in trades if 3 <= t["hold_hours"] < 4]
        bucket_3_4_lose = [t for t in bucket_3_4_all if t["net_pnl"] < 0]
        bucket_3_4_win  = [t for t in bucket_3_4_all if t["net_pnl"] > 0]
        if bucket_3_4_all:
            print()
            print(_sep("-"))
            print(f"  3-4h BUCKET DEEP DIVE — {len(bucket_3_4_all)} trades "
                  f"({len(bucket_3_4_lose)} losses, {len(bucket_3_4_win)} wins)")
            print(_sep("."))

            # By entry edge
            print(f"\n  By entry edge:")
            print(f"  {'Edge Range':<14} {'Losses':>7} {'Wins':>6} {'WR':>6} {'Avg Loss':>10} {'Avg Win':>10}")
            print(f"  {'.'*60}")
            for lo, hi, label in [(200,400,"200-400b"),(400,600,"400-600b"),(600,1000,"600-1000b"),(1000,5000,"1000b+")]:
                bl = [t for t in bucket_3_4_lose if lo <= t["entry_edge_bps"] < hi]
                bw = [t for t in bucket_3_4_win if lo <= t["entry_edge_bps"] < hi]
                if not bl and not bw:
                    continue
                wr = len(bw) / max(len(bl)+len(bw), 1) * 100
                avg_l = sum(t["net_pnl"] for t in bl) / len(bl) if bl else 0
                avg_w = sum(t["net_pnl"] for t in bw) / len(bw) if bw else 0
                print(f"  {label:<14} {len(bl):>7} {len(bw):>6} {wr:>5.0f}% {_fp(avg_l):>10} {_fp(avg_w):>10}")

            # By asset
            print(f"\n  By asset:")
            print(f"  {'Asset':<8} {'Losses':>7} {'Wins':>6} {'WR':>6} {'Total Loss':>12} {'Avg Loss':>10}")
            print(f"  {'.'*60}")
            for asset in ASSETS:
                bl = [t for t in bucket_3_4_lose if t["asset"] == asset]
                bw = [t for t in bucket_3_4_win if t["asset"] == asset]
                if not bl and not bw:
                    continue
                wr = len(bw) / max(len(bl)+len(bw), 1) * 100
                total_l = sum(t["net_pnl"] for t in bl)
                avg_l = total_l / len(bl) if bl else 0
                print(f"  {asset:<8} {len(bl):>7} {len(bw):>6} {wr:>5.0f}% {_fp(total_l):>12} {_fp(avg_l):>10}")

            # By exit reason
            print(f"\n  By exit reason:")
            print(f"  {'Reason':<25} {'Losses':>7} {'Wins':>6} {'WR':>6}")
            print(f"  {'.'*60}")
            reasons_3_4: Dict[str, list] = defaultdict(list)
            for t in bucket_3_4_all:
                reasons_3_4[t["exit_reason"]].append(t)
            for reason, tlist in sorted(reasons_3_4.items()):
                nl = sum(1 for t in tlist if t["net_pnl"] < 0)
                nw = sum(1 for t in tlist if t["net_pnl"] > 0)
                wr = nw / max(nl+nw, 1) * 100
                print(f"  {reason:<25} {nl:>7} {nw:>6} {wr:>5.0f}%")

            # Edge trajectory: did losers enter with edge already declining?
            # Compare entry edge vs avg edge at exit
            print(f"\n  Edge trajectory (entry edge vs exit-time rate):")
            print(f"  {'Type':<10} {'Avg Entry Edge':>15} {'Avg Exit Edge':>15} {'Avg Δ':>10}")
            print(f"  {'.'*55}")
            if bucket_3_4_lose:
                avg_entry_l = sum(t["entry_edge_bps"] for t in bucket_3_4_lose) / len(bucket_3_4_lose)
                # Approximate exit edge from exit funding
                avg_exit_edge_l = []
                for t in bucket_3_4_lose:
                    cfg = ASSETS[t["asset"]]
                    fixed = cfg["fixed_rate"]
                    exit_f = t["exit_funding_pct"] / 100.0
                    if cfg["side"] == "SHORT":
                        avg_exit_edge_l.append((fixed - exit_f) * 10000)
                    else:
                        avg_exit_edge_l.append((exit_f - fixed) * 10000)
                avg_exit_l = sum(avg_exit_edge_l) / len(avg_exit_edge_l)
                print(f"  {'Losers':<10} {avg_entry_l:>14.0f}b {avg_exit_l:>14.0f}b {avg_exit_l-avg_entry_l:>+9.0f}b")
            if bucket_3_4_win:
                avg_entry_w = sum(t["entry_edge_bps"] for t in bucket_3_4_win) / len(bucket_3_4_win)
                avg_exit_edge_w = []
                for t in bucket_3_4_win:
                    cfg = ASSETS[t["asset"]]
                    fixed = cfg["fixed_rate"]
                    exit_f = t["exit_funding_pct"] / 100.0
                    if cfg["side"] == "SHORT":
                        avg_exit_edge_w.append((fixed - exit_f) * 10000)
                    else:
                        avg_exit_edge_w.append((exit_f - fixed) * 10000)
                avg_exit_w = sum(avg_exit_edge_w) / len(avg_exit_edge_w)
                print(f"  {'Winners':<10} {avg_entry_w:>14.0f}b {avg_exit_w:>14.0f}b {avg_exit_w-avg_entry_w:>+9.0f}b")

    # ---- Phase 3a: P&L by Entry UTC Hour (0-23) --------------------------
    print()
    print("=" * W)
    print(" ENTRY HOUR ANALYTICS — P&L BY UTC HOUR (0-23)")
    print("=" * W)
    print(f"  {'Hour':>4}  {'Trades':>7}  {'Wins':>5}  {'WR':>6}  {'Total PnL':>12}  {'Avg PnL':>10}  {'Avg Edge':>9}")
    print(_sep("."))
    hour_trades: Dict[int, list] = defaultdict(list)
    for t in trades:
        hour_trades[t["entry_dt"].hour].append(t)
    weak_hours = []
    for h in range(24):
        tlist = hour_trades.get(h, [])
        if not tlist:
            continue
        n = len(tlist)
        w = sum(1 for t in tlist if t["net_pnl"] > 0)
        wr = w / n * 100
        total = sum(t["net_pnl"] for t in tlist)
        avg = total / n
        avg_e = sum(t["entry_edge_bps"] for t in tlist) / n
        flag = "  <<<" if wr < 40 else ""
        print(f"  {h:>4}  {n:>7}  {w:>5}  {wr:>5.0f}%  {_fp(total):>12}  {_fp(avg):>10}  {avg_e:>8.0f}b{flag}")
        if wr < 40:
            weak_hours.append(h)
    if weak_hours:
        print(f"\n  WEAK HOURS (<40% WR): {weak_hours}")
        print(f"  Consider blocking or raising threshold +100bps during these hours.")
    print()

    # ---- Phase 3b: P&L by Settlement Window Position (0-7) ---------------
    print(_sep("-"))
    print(" SETTLEMENT WINDOW POSITION — P&L BY HOURS-SINCE-SETTLEMENT (0-7)")
    print(_sep("-"))
    print(f"  {'Pos':>4}  {'Trades':>7}  {'Wins':>5}  {'WR':>6}  {'Total PnL':>12}  {'Avg PnL':>10}  {'Meaning'}")
    print(_sep("."))
    settle_trades: Dict[int, list] = defaultdict(list)
    for t in trades:
        hours_since_settlement = t["entry_dt"].hour % 8
        settle_trades[hours_since_settlement].append(t)
    settle_labels = {
        0: "settlement hour",
        1: "+1h after settle",
        2: "+2h after settle",
        3: "+3h after settle",
        4: "mid-window",
        5: "mid-window",
        6: "pre-settle -2h",
        7: "pre-settle -1h",
    }
    for sp in range(8):
        tlist = settle_trades.get(sp, [])
        if not tlist:
            continue
        n = len(tlist)
        w = sum(1 for t in tlist if t["net_pnl"] > 0)
        wr = w / n * 100
        total = sum(t["net_pnl"] for t in tlist)
        avg = total / n
        flag = "  <<<" if wr < 40 else ""
        print(f"  {sp:>4}  {n:>7}  {w:>5}  {wr:>5.0f}%  {_fp(total):>12}  {_fp(avg):>10}  {settle_labels.get(sp, '')}{flag}")

    print()
    print("=" * W)
    print()


# ---------------------------------------------------------------------------
# Sensitivity sweep — realistic fixed-rate scenarios
# ---------------------------------------------------------------------------
SENSITIVITY_SCENARIOS = {
    "Bear (40% haircut)": 0.60,
    "Cautious (25% haircut)": 0.75,
    "Current rates": 1.00,
    "Bull (+25%)": 1.25,
}


def _compute_avg_float(histories: Dict[str, Dict[int, float]]) -> Dict[str, float]:
    """90-day average annualized floating rate per asset."""
    avgs = {}
    for asset, ts_map in histories.items():
        vals = list(ts_map.values())
        avgs[asset] = sum(vals) / len(vals) if vals else 0.0
    return avgs


def run_sensitivity(histories: Dict[str, Dict[int, float]]):
    """Re-run the simulation at multiple fixed-rate levels and print a comparison."""
    avg_floats = _compute_avg_float(histories)

    print()
    print("=" * W)
    print(" FIXED-RATE SENSITIVITY ANALYSIS")
    print("=" * W)
    print()
    print("  The backtest holds Boros fixed rates constant.  In reality they fluctuate")
    print("  with market conditions.  This sweep re-runs the full simulation at multiple")
    print("  fixed-rate scenarios to bound the realistic profit range.")
    print()

    # Show actual average floating rates for context
    print("  90-day avg Hyperliquid floating rates (actual historical data):")
    for asset, avg_f in avg_floats.items():
        cfg = ASSETS[asset]
        spread = abs(cfg["fixed_rate"] - avg_f) * 10_000
        print(f"    {asset:<4} float={avg_f*100:+.2f}%  fixed={cfg['fixed_rate']*100:+.2f}%  "
              f"spread={spread:.0f}bps")
    print()

    # Header
    print(_sep("-"))
    # Dynamic header based on active assets
    asset_names = list(ASSETS.keys())
    hdr_cols = "  ".join(f"{a+'%':>7}" for a in asset_names)
    print(f"  {'Scenario':<25} {hdr_cols}  "
          f"{'Trades':>7} {'WinRate':>8} {'Final Cap':>12} {'Return':>10}")
    print(_sep("."))

    for label, mult in SENSITIVITY_SCENARIOS.items():
        override = {}
        for asset, cfg in ASSETS.items():
            override[asset] = cfg["fixed_rate"] * mult

        result = simulate(histories, INITIAL_CAPITAL, fixed_override=override)
        n = result["total_trades"]
        wr = result["win_rate"] * 100 if n else 0
        ret = result["total_return_pct"]
        cap = result["final_capital"]

        rate_cols = "  ".join(f"{override[a]*100:>+6.2f}%" for a in asset_names)

        marker = "  <-- live" if mult == 1.00 else ""
        print(f"  {label:<25} {rate_cols}  "
              f"{n:>7}  {wr:>7.0f}%  ${cap:>11,.0f}  {_pct(ret):>9}{marker}")

    # Also run with 90-day average floating as the fixed rate (worst case: zero edge)
    # but add a small premium to simulate realistic "floor" conditions
    premium = 0.015  # 1.5% premium over avg float
    floor_override = {}
    for asset, cfg in ASSETS.items():
        avg_f = avg_floats[asset]
        if cfg["side"] == "SHORT":
            floor_override[asset] = avg_f + premium
        else:
            floor_override[asset] = avg_f - premium

    floor_result = simulate(histories, INITIAL_CAPITAL, fixed_override=floor_override)
    n = floor_result["total_trades"]
    wr = floor_result["win_rate"] * 100 if n else 0
    ret = floor_result["total_return_pct"]
    cap = floor_result["final_capital"]
    floor_cols = "  ".join(f"{floor_override[a]*100:>+6.2f}%" for a in asset_names)
    print(f"  {'Avg float + 1.5% prem':<25} {floor_cols}  "
          f"{n:>7}  {wr:>7.0f}%  ${cap:>11,.0f}  {_pct(ret):>9}  <-- floor")

    print()
    print("  NOTE: 'Avg float + 1.5% premium' uses the actual 90-day average HL floating")
    print("  rate + 1.5% as the fixed rate.  This is the realistic floor — the minimum")
    print("  spread Boros would need to offer to attract any carry traders.")
    print("=" * W)
    print()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    if sys.platform == "win32":
        import io
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

    try:
        histories = fetch_all_histories(days=BACKTEST_DAYS)
        result    = simulate(histories, initial_capital=INITIAL_CAPITAL)
        print_report(result)
        run_sensitivity(histories)

        # Export JSON for dashboard
        json_path = os.path.join(os.path.dirname(__file__), "data", "backtest_results.json")
        save_json(result, json_path)
    except requests.RequestException as e:
        print(f"[Error] Failed to fetch HL funding data: {e}")
        raise
