"""
Boros Trader Configuration
Realistic Synth call limits for funding rate trading
"""

import os
from pathlib import Path
from dataclasses import dataclass, field
from typing import List

# Paths
BASE_DIR = Path(__file__).parent.parent.parent
DATA_DIR = BASE_DIR / "data"
CACHE_DIR = DATA_DIR / "cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)

# Persistent state files — survive process restarts and watchdog relaunches
STATE_FILE     = DATA_DIR / "trading_state.json"   # capital + session metadata
POSITIONS_FILE = DATA_DIR / "open_positions.json"  # open position snapshot
STATUS_SNAPSHOT_FILE = DATA_DIR / "status_snapshot.json"
BRIDGE_HEALTH_FILE   = DATA_DIR / "sdk_bridge_health.json"
RUNTIME_LOCK_FILE    = DATA_DIR / "runtime.lock"

# =============================================================================
# SYNTH API CONFIGURATION
# =============================================================================

# Daily call budget: 750/day.
# At 1h cache across the board with 4 assets all active:
#   vol+pred: 24 refreshes/day x 2 calls x 4 assets = 192
#   liq:      24 refreshes/day x 1 call  x 4 active  =  96
#   Total:    ~288/day (38% of budget) - room for a 5th asset.
SYNTH_DAILY_CALL_LIMIT = 750
SYNTH_SOFT_WARNING_THRESHOLD = 80  # warn at 600 calls (80% of 750)

# Per-asset in-memory refresh timers - all set to 1h, matching the cache TTL
# so every timer expiry coincides with a real HTTP call (no wasted checks).
BTC_SCANNING_REFRESH_SEC = 3600        # 1h scanning
BTC_ACTIVE_REFRESH_SEC = 3600          # 1h active (position open)

ETH_SCANNING_REFRESH_SEC = 3600        # 1h scanning
ETH_ACTIVE_REFRESH_SEC = 3600          # 1h active

# Liquidation refresh:
#   Scanning / stable vol: 1h — cascades are 6-12h events; 1h is sufficient
#   Active position: 5min — catch sharp cascade risk (test; was 30min)
#   Vol expanding: 5min — cascade risk accelerates
SYNTH_LIQ_REFRESH_SEC = 3600           # 1h — scanning / no position
SYNTH_LIQ_ACTIVE_REFRESH_SEC = 300     # 5min — position active (was 30min)
SYNTH_LIQ_EXPANDING_REFRESH_SEC = 300  # 5min — vol expanding (was 15min)

# Synth REST failure → WebSocket backup (liq only)
# After this many consecutive REST failures, connect Synth WS for that asset
SYNTH_WS_BACKUP_ENABLED = True
SYNTH_WS_BACKUP_FAIL_THRESHOLD = 3

# Prediction refresh:
#   Scanning: 1h (matches vol refresh)
#   Active position: 30min — fresher direction_bias and p5/p95 for stops
SYNTH_PRED_ACTIVE_REFRESH_SEC = 1800   # 30min — when position active

# High-resolution (1h) vol forecast:
#   Fetched via prompt_name="high" only when a position is active.
#   Used to modulate hold-time and stop thresholds with finer granularity.
SYNTH_HIGH_REFRESH_SEC = 1800          # 30min refresh for "high" (1h) vol prompt

# Legacy settings (covers SOL and any future assets)
SYNTH_SCANNING_REFRESH_SEC = 3600      # 1h default scanning
SYNTH_ACTIVE_REFRESH_SEC = 3600        # 1h default active

# Cache TTLs:
#   "low"  (24h forecast): 1h — every timer expiry is a real HTTP call
#   "high" (1h  forecast): 30min — matches SYNTH_HIGH_REFRESH_SEC
SYNTH_CACHE_TTL_VOLATILE_HOURS = 1     # 1h even in expanding markets
SYNTH_CACHE_TTL_STABLE_HOURS = 1       # 1h in normal/stable markets
SYNTH_CACHE_TTL_HIGH_HOURS = 0.5       # 30min for "high" (1h) forecast

# Predictability windows (hours)
VOL_PREDICTABILITY_WINDOW = 24          # Vol forecasts accurate for ~24h
FUNDING_PREDICTABILITY_WINDOW = 36      # Funding predictions valid for ~36h
CASCADE_PREDICTABILITY_WINDOW = 12      # Liquidation cascades predictable ~12h out

# Vol regime thresholds
VOL_EXPANSION_THRESHOLD = 1.3           # forecast/realized ratio
VOL_CONTRACTION_THRESHOLD = 0.8

# =============================================================================
# BOROS PLATFORM CONFIGURATION
# =============================================================================

BOROS_CHAIN_ID = 42161                  # Arbitrum
BOROS_COLLATERAL_ASSET = "USDC"
BOROS_MIN_EDGE_BPS = 100                # 1.0% minimum edge
LONG_YU_MIN_EDGE_BPS = 600              # Directional LONG YU entries are noisier; require 6.0% edge
                                        # Raised from 300 — live data shows LONG YU net -$69.49 at 300bps
BOROS_MAX_POSITION_USD = 500            # $500 max per position (mainnet first week — down from $2k)
BOROS_DEFAULT_LEVERAGE = 2              # Conservative leverage
# Per-asset max leverage from Boros SDK (maxLeverage field per market)
BOROS_LEVERAGE_BY_ASSET = {
    "BTC": 1,   # Boros market #60/#61: maxLeverage=1
    "ETH": 2,   # Boros market #41: maxLeverage=2
    "SOL": 1,   # Boros market #58: maxLeverage=1
    "XAU": 1,   # Boros market #64: maxLeverage=1
}
BOROS_MAX_ENTRY_SPREAD_BPS = 50        # Skip market if bid/ask spread wider than 50bps

# Boros Protocol Fees (from https://docs.pendle.finance/boros-dev/Mechanics/Fees)
# Opening fee:    Notional �- 0.05% �- time_to_maturity_years   (charged on open, taker only)
# Settlement fee: Notional �- 0.20% �- settlement_period_years  (every 8h while open)
# Entrance fee:   ~$1 USD per market, one-time ever - not modelled (negligible)
BOROS_OPENING_FEE_RATE   = 0.0005      # 0.05% of notional �- time_to_maturity
BOROS_SETTLEMENT_FEE_RATE = 0.002      # 0.20% of notional per settlement period
BOROS_SETTLEMENT_PERIOD_HOURS = 1      # HL markets settle every 1 hour (not 8h like Binance)

# Minimum hold time before any TP or trailing stop can fire.
# Must recover the opening fee before exiting - otherwise short-duration trades
# are fee-negative even if P&L looks positive in paper trading.
# Formula: opening_fee / (daily_carry) - typically 2-4h for our spreads.
# Set conservatively to 2h; positions with thin spreads will naturally need longer.
BOROS_MIN_HOLD_HOURS_BEFORE_TP = 2.0   # Don't exit via TP/trailing before 2h hold

# SDK Bridge (for order execution — placeOrder, closeActivePositions)
# PROD uses port 3002 to avoid conflict with DEV on port 3001.
# If running prod live, start a separate bridge: PORT=3002 node dist/server.js
BOROS_SDK_BRIDGE_URL = os.getenv("BOROS_SDK_BRIDGE_URL", "http://localhost:3002")
BOROS_SDK_BRIDGE_TIMEOUT = 30
SDK_BRIDGE_API_KEY = os.getenv("SDK_BRIDGE_API_KEY", "")

# Boros REST API (direct — for position tracking, PNL, collateral queries)
BOROS_API_BASE_URL = "https://api.boros.finance/core"
BOROS_WALLET_ADDRESS = os.getenv("BOROS_WALLET_ADDRESS", "")
BOROS_ACCOUNT_ID = int(os.getenv("BOROS_ACCOUNT_ID", "0"))

# Market data cache TTL — how long to reuse a market list before re-fetching from
# the SDK bridge. Protects against transient bridge hiccups during the scan cycle.
MARKETS_CACHE_TTL_SEC = 600   # 10 minutes

# Trading schedule (UTC hours)
TRADING_START_HOUR = 0                  # 00:00 UTC
TRADING_END_HOUR = 23                   # 23:00 UTC (effectively 24/7 for crypto)

# =============================================================================
# STRATEGY CONFIGURATION
# =============================================================================

# Primary strategy: Vol Regime Trading
VOL_REGIME_ENABLED = True
VOL_REGIME_MIN_CONFIDENCE = 0.50        # 50% confidence to enter
VOL_REGIME_SIZE_SCALE = True            # Scale position with vol ratio

# Secondary strategy: Liquidation Cascade Hunter
LIQUIDATION_HUNTER_ENABLED = True       # Active: fires even when carry position is held
LIQUIDATION_PROXIMITY_PCT = 1.0         # 1% from liq cluster to trigger
LIQUIDATION_PROB_THRESHOLD = 0.65       # 65% probability - raised from 25% for high-conviction only

# Liq-catalyst LONG entry guard: do not enter a LONG YU to bet on a short cascade
# when current funding is already deeper-negative than this floor.  At extreme
# negative funding the ongoing carry bleed ($150+/day on a full position) will
# overwhelm any realistic cascade gain before the spike materialises.
# Set to -3% (annualised) - beyond this, the risk/reward is too skewed.
LIQ_CATALYST_MAX_NEG_FUNDING = -0.03    # Don't enter LONG YU if funding < -3%

# Tertiary strategy: Cross-Tenor Curve Arbitrage
CURVE_ARB_ENABLED = False               # Enable after vol regime proven

# Active Boros markets: BTC, ETH, SOL, and XAU (GOLD) on Hyperliquid.
# Binance YU markets (>$2.8B volume) are shelved pending geo-block resolution.
# XAU added: Boros market #64 (GOLDUSDC-HL), fixed +11.36%, HL ticker PAXG.
# Backtest: 131 trades, 76% WR, +655% over 90 days. SHORT YU carry.
# ETH excluded: Boros market #41 uses WETH collateral (tokenId=2), not USDT (tokenId=3).
# Re-enabling requires: separate WETH capital pool, multi-collateral risk manager,
# WETH→USD price conversion for unified P&L, and WETH deposited to Boros.
# Deferred — focus on profitable BTC/SOL/XAU first.
TRADABLE_ASSETS = ["BTC", "XAU"]
# SOL removed 2026-03-11: backtest models settlement PnL only, but live trade PnL
# (entry/exit spread on thin SOL YU book) is 11x worse. allTimeTradePnl: -$143.92
# vs settlementPnl: -$12.51. The 300bps carry edge gets wiped by execution spread.
PRIMARY_ASSET = "BTC"

# Permitted Boros market venues.
# CRITICAL: Each Boros market settles P&L against ONE specific exchange's funding
# oracle. We must be able to fetch that oracle's live rate for accurate edge
# calculations, stop-loss checks, and P&L accounting.
# - Hyperliquid: our primary oracle — no geo-block, high liquidity, best edge
# - OKX: EXCLUDED. OKX ETH rates are too volatile (collapsed from 690→42bps in 2.7h in
#   live testing), and OKX markets are ~1387x leveraged vs HL ~700x, making opening fees
#   2× larger relative to collateral. Flip logic repeatedly selected OKX over Hyperliquid.
# - Binance: geo-blocked (451) — EXCLUDED. Cannot fetch its oracle → numbers wrong.
# - Gate / Lighter / Bybit: not verified accessible — EXCLUDED until confirmed.
PREFERRED_VENUES = ["Hyperliquid"]

# Asset types
ASSET_TYPES = {
    "BTC": "crypto",
    "ETH": "crypto",
    "SOL": "crypto",
    "XAU": "commodity",
}

# Funding rate sources by asset.
# Each Boros YU market references one specific venue's funding rate as its oracle.
# HL markets → Hyperliquid rate is the sole authoritative source. No cross-venue.
FUNDING_SOURCES = {
    "BTC": ["hyperliquid"],
    "ETH": ["hyperliquid"],
    "SOL": ["hyperliquid"],
    "XAU": ["hyperliquid"],
}

# =============================================================================
# CARRY TRADE STRATEGY (Static SHORT YU in stable vol regime)
# =============================================================================
# Enter SHORT YU (receive fixed, pay floating) when funding is structurally
# below the Boros fixed rate by more than CARRY_ENTRY_THRESHOLD_BPS.
# This captures baseline yield even when vol is not forecasting a regime shift.
# Example: BTC funding 8.5% vs Boros fixed 14% = 550bps gap → SHORT YU entry.

CARRY_TRADE_ENABLED = True
CARRY_ENTRY_THRESHOLD_BPS = 700       # Raised from 300 — live data backtest: 700bps → 71% WR, +$3935 (vs 57% WR, +$3512 at 300)
CARRY_ENTRY_THRESHOLD_BPS_ETH = 400   # ETH worst performer (39% WR at 200bps) — require 400bps
CARRY_ENTRY_THRESHOLD_BPS_SOL = 300   # SOL funding is noisier — require 300bps (backtest: 61%→69% WR)
CARRY_ENTRY_THRESHOLD_BPS_XAU = 800   # XAU (GOLD): raised from 300 — thinner book needs wider edge to cover spread
CARRY_MAX_CONFIDENCE = 0.60       # Cap confidence for carry (less certain than regime trades)
CARRY_MIN_CONFIDENCE = 0.25       # Floor for carry (lower than VOL_REGIME_MIN_CONFIDENCE=0.50)
CARRY_POSITION_SIZE_PCT = 0.33    # 33% of capital per carry trade

# =============================================================================
# FUNDING RATE DATA SOURCES
# =============================================================================

# Hyperliquid predicted fundings batch endpoint - one call returns HL + Binance + Bybit
# Use as a cross-venue comparison signal; Binance data is indirect (no geo-block risk)
HL_PREDICTED_FUNDINGS_CACHE_SEC = 300  # 5 min cache for the batch call

# Hyperliquid WebSocket: primary for funding + mark price; REST fallback when stale/disconnected
HL_WEBSOCKET_ENABLED = True
HL_WEBSOCKET_URL = "wss://api.hyperliquid.xyz/ws"
HL_WS_CACHE_STALE_SEC = 60
HL_WS_ASSETS = ["BTC", "ETH", "SOL", "PAXG"]  # PAXG = HL ticker for XAU/GOLD
HL_WS_VELOCITY_PCT = 1.0
HL_WS_VELOCITY_WINDOW_SEC = 120
HL_WS_PRICE_HISTORY_MAX = 20

# =============================================================================
# RISK MANAGEMENT
# =============================================================================

# Position sizing
MAX_POSITION_PCT_OF_CAPITAL = 0.3       # 30% max per position
MAX_TOTAL_EXPOSURE_PCT = 1.32           # 132% total — 4 assets × 33% = 132%. Boros carry
                                        # trades earn yield not speculative price exposure.
                                        # Hard safety remains BOROS_MAX_POSITION_USD ($500 cap)
                                        # and the per-trade CARRY_POSITION_SIZE_PCT (33%).

# Stop losses and take profits
MAX_LOSS_PCT_PER_TRADE = 5.0            # 5% max loss per trade

# Daily drawdown circuit breaker — no new opens once today's realized losses exceed
# this % of current capital. Resets automatically at UTC midnight.
# Set to 0 to disable. Recommended: 5% (you keep compounding but not recklessly).
DAILY_MAX_LOSS_PCT = 5.0                # 5% of capital max loss per calendar day (mainnet first week — tightened from 15%)
# Note: 15% was used during paper trading to avoid blocking during peak carry.
# For mainnet first week, 5% is conservative — with $500 positions and $1500 capital,
# that's $75 max daily loss. Widen back to 10-15% once live fee structure is confirmed.

# --- Carry SHORT take profit ---
# Carry trades don't have a "predicted move" to target, so we use a dollar-based TP.
# Close if unrealized P&L exceeds N�- the expected daily carry - i.e. you've collected
# multiple days of carry in one session (suggests an unusual spike worth locking in).
CARRY_TP_DAILY_CARRY_MULTIPLE = 3.0     # Close carry SHORT at 3�- daily carry earned

# --- Flip / vol-expansion LONG take profit ---
# Tighter than 80% to lock in sooner; the spike can reverse fast.
FLIP_TP_PCT_OF_PREDICTED = 0.70         # Close flip LONG at 70% of predicted move (was 80%)

# --- Trailing stop (activated after meaningful profit) ---
# Tracks a P&L high-water mark; fires if profit retraces beyond the drawback threshold.
# Applies to ALL position types once activated.
TRAILING_TP_ENABLED = True
TRAILING_TP_ACTIVATION_PCT = 50.0       # Activate after 50% of predicted move is captured
TRAILING_TP_DRAWBACK_PCT = 20.0         # Close if P&L drops 20% from the peak P&L seen

# Funding rate reversal protection
FUNDING_REVERSAL_THRESHOLD = 0.5        # Close if funding reverses 50% of predicted

# Stop Loss Parameters (multiple triggers)
STOP_LOSS_FUNDING_PCT = 0.50            # Close if funding moves 50% against prediction
STOP_LOSS_TIME_HOURS = 48               # Max hold time (close after 48h regardless)
STOP_LOSS_EDGE_DECAY_BPS = 50           # Close if edge drops below 50 bps (carry/stable)
# Minimum hold before any rate-based stop (funding reversal / 50%-of-predicted) can fire.
# Funding rates oscillate within each 8h settlement window — 1h was pure noise.
# 3.5h gives almost half a settlement cycle for the rate to stabilize.
MIN_HOLD_HOURS_BEFORE_RATE_STOP = 5.0  # 5 hours — raised from 3.5h. Funding oscillates within
                                       # 8h settlement windows; 3.5h was triggering on noise.
                                       # Live data: funding reversal stops cost -$73.36 across 16 trades.

# Minimum hold before edge-decay stop can fire.
# Backtest showed 0% win rate on positions closed <2h by edge decay — pure hourly
# funding noise, not real edge loss. 3h gate eliminated 106 quick losers ($3,875 saved),
# lifted win rate from 49% to 55% with no P&L reduction.
MIN_HOLD_HOURS_BEFORE_EDGE_DECAY = 3.0  # 3h — let carry accrue through hourly noise

# Synth prediction percentile stop (p5/p95): close when price approaches adverse tail.
# SHORT YU: stop if price >= p95 * (1 - proximity).  LONG YU: stop if price <= p5 * (1 + proximity).
PRED_STOP_PROXIMITY_PCT = 2.5  # 2.5% — widened from 1.0%. Narrow bands were triggering false exits.

# Minimum band width for pred stop to be actionable. When p95 ≈ p5 ≈ current price
# (stable vol → tight confidence interval), the prediction data isn't informative enough
# to justify an exit. Skip the pred stop entirely unless the p5-to-p95 spread exceeds
# this % of current price.
PRED_STOP_MIN_SPREAD_PCT = 1.5  # p5/p95 band must be >= 1.5% of price to fire

MIN_HOLD_HOURS_BEFORE_PRED_STOP = 2.0  # Reduced from 6h — capital preservation > fee recovery.
# 2h matches BOROS_MIN_HOLD_HOURS_BEFORE_TP; enough to see if direction is right.
PRED_STOP_COOLDOWN_HOURS = 2.0  # Block re-entry after pred stop (2h = two pred refresh cycles)

# Signal-type-aware edge decay thresholds:
#   Carry/stable SHORT positions: tight 50bps stop - edge should be positive from entry.
#   Flip/liq LONG positions: wide negative allowance for the first N hours so the
#   position has time to breathe while waiting for the predicted spike to materialise.
#   After the grace period the normal 50bps floor kicks in.
STOP_LOSS_EDGE_DECAY_BPS_FLIP = -600    # Allow up to -600bps during flip/liq grace window
# Cooldown: after an edge-decay stop, block re-entry for this many hours.
# Prevents the scanner from immediately re-opening a thesis that was just invalidated.
EDGE_DECAY_COOLDOWN_HOURS = 2.0        # 2h cooldown after edge-decay stop (was 1h — too short, re-entry loops)
# Cooldown after a funding-stop or funding-reversal exit.  Prevents re-entry when
# live funding has moved against us - the same stale cached funding would fire
# the stop again immediately on the very next position management check.
# 30 min was too short — funding can bounce back within a single settlement window.
FUNDING_STOP_COOLDOWN_HOURS = 1.5      # 1.5h cooldown after funding stop/reversal
# Generic post-stop re-entry cooldown: after any hard stop (absolute loss, time,
# velocity, emergency drawback), don't re-enter the same asset for this long.
# Prevents the BTC churn pattern: stop → immediate re-open → stop → repeat.
REENTRY_COOLDOWN_AFTER_STOP_HOURS = 1.0
# Liquidation catalyst LONGs are entered when current funding is deeply negative (e.g. -4%)
# while the predicted spike is +12%.  Current edge will always be deeply negative until the
# cascade fires, so the grace threshold must be wider than the flip threshold.
STOP_LOSS_EDGE_DECAY_BPS_LIQ  = -2000  # Allow up to -2000bps for liq catalyst during grace
FLIP_GRACE_PERIOD_HOURS = 6             # Grace window before tightening flip stop

# --- Emergency P&L drawback protection (always-on, independent of rate activation) ---
# Unlike the trailing stop which only activates after a rate threshold is hit, this
# fires whenever peak unrealized P&L drops by more than EMERGENCY_PNL_DRAWBACK_PCT.
# Catches the scenario where a position was +$40 but crashes to -$10 in one cycle.
EMERGENCY_PNL_DRAWBACK_ENABLED = True
EMERGENCY_PNL_DRAWBACK_PCT = 60.0       # 60% — slightly wider since peak threshold is lower
EMERGENCY_PNL_MIN_PEAK_USD = 10.0       # Activate after peak P&L exceeds $10 (was $1 — too sensitive,
                                        # triggered on $5 noise peaks after restart causing BTC churn)

# --- Liquidation-defense stop tightening ---
# When Synth liq data shows a high-prob cascade AGAINST our position direction,
# tighten the trailing drawback threshold to lock in more profit.
# SHORT YU + high short-liq probability = short squeeze risk → tighten stops.
# LONG YU + high long-liq probability = cascading longs → tighten stops.
LIQ_DEFENSE_ENABLED = True
LIQ_DEFENSE_PROB_THRESHOLD = 0.65       # Tighten when cascade prob >= 65%
LIQ_DEFENSE_DRAWBACK_PCT = 10.0         # Reduce drawback to 10% (from 20%) when liq defense active

# --- Absolute unrealized loss stop (always-on, no hold gate) ---
# Capital preservation safety net: close if unrealized P&L exceeds this % of collateral.
# No minimum hold time — losing too much money always trumps fee recovery.
MAX_UNREALIZED_LOSS_PCT = 8.0           # 8% of collateral → $40 loss on $500 position

# --- WS velocity-based rapid exit thresholds ---
# When the HL WebSocket detects a mark price move exceeding HL_WS_VELOCITY_PCT in
# HL_WS_VELOCITY_WINDOW_SEC, check if the move is adverse to our open position.
# If the adverse price move exceeds these thresholds, close immediately.
WS_VELOCITY_EXIT_PCT_CARRY = 1.5       # 1.5% adverse move closes carry positions
WS_VELOCITY_EXIT_PCT_DIRECTIONAL = 2.5 # 2.5% adverse move closes flip/liq positions

# Dynamic Position Sizing (grows with account)
DYNAMIC_SIZING_ENABLED = True
BASE_POSITION_PCT_OF_CAPITAL = 0.40     # 40% for $1000 = $400 base position
MAX_POSITION_PCT_AT_SCALE = 0.50        # Max 50% when account grows
POSITION_PCT_SCALING_THRESHOLD = 3000   # Above $3k, use max sizing

# Position Flipping (reverse when signal changes)
POSITION_FLIP_ENABLED = True
FLIP_MIN_CONFIDENCE = 0.75              # Higher threshold for flips (avoid whipsaws)
FLIP_COOLDOWN_HOURS = 4                 # Wait 4h between flips

# Re-entry after flip/liq position closes: if a flip LONG is stopped out and the
# same-cycle scan still shows a valid signal, allow one immediate re-entry rather
# than waiting for the next full cycle (which could be 5 min away).
FLIP_REENTRY_ENABLED = True             # Allow same-cycle re-entry after flip stop-out

# =============================================================================
# FAILSAFE / GRACEFUL WIND-DOWN CONFIGURATION
# =============================================================================

# Consecutive oracle fetch failures per venue before the affected asset's
# positions enter wind-down.  Resets to 0 on the next successful fetch.
ORACLE_MAX_FAILURES = 3

# Consecutive Boros SDK bridge health-check or execute failures before new
# position opens are paused.  Existing positions are still paper-tracked.
SDK_MAX_FAILURES = 3

# If the venue oracle has been failing for this many hours AND we hold an open
# position that depends on it, force-close using the last known funding rate.
# Position supervision is impossible without the oracle — better to exit at a
# slightly imprecise P&L than to hold blind indefinitely.
# Set to 0 to disable forced closure (positions are held until oracle recovers).
WIND_DOWN_FORCE_CLOSE_HOURS = 2.0

# Minimum interval between health-state-change Telegram alerts.
# Prevents alert flooding when an API is repeatedly timing out.
HEALTH_ALERT_COOLDOWN_SEC = 300         # 5 minutes between repeated alerts

# =============================================================================
# EXECUTION
# =============================================================================

DRY_RUN = True                          # PAPER mode — prod is now a paper shadow of dev.
                                        # DEV (boros_trader) is the primary live build.
                                        # Set back to False ONLY if you want prod to trade live
                                        # AND you've assigned it a separate wallet/account.
LOG_LEVEL = "INFO"
TELEGRAM_NOTIFICATIONS = True           # ENABLED - Send reports to Telegram
TELEGRAM_INTERVAL_MINUTES = 30          # Send updates every 30 minutes

# Build identification — distinguishes dev vs prod in logs, Telegram alerts, and state files.
BUILD_LABEL = "PROD"                    # Paper-mode shadow build

# --- Settings synced from DEV (were previously missing in prod) ---
BOROS_DEPOSITED_USDT = float(os.getenv("BOROS_DEPOSITED_USDT", "0"))  # Total USDT deposited to Boros (set via env)
RESTORED_POSITION_PEAK_GRACE_CYCLES = 2 # Grace cycles after restart before peak-based stops fire

@dataclass
class TradingSession:
    """Tracks current trading session state"""
    asset: str
    mode: str = "scanning"              # "scanning" or "active"
    position_open: bool = False
    last_vol_check: float = 0.0
    last_liq_check: float = 0.0
    synth_calls_today: int = 0

    def should_check_vol(self) -> bool:
        """Determine if we should make a Synth volatility call"""
        import time
        if self.mode == "scanning":
            return (time.time() - self.last_vol_check) > SYNTH_SCANNING_REFRESH_SEC
        else:
            return (time.time() - self.last_vol_check) > SYNTH_ACTIVE_REFRESH_SEC

    def should_check_liq(self) -> bool:
        """Determine if we should make a Synth liquidation call"""
        import time
        return (time.time() - self.last_liq_check) > SYNTH_LIQ_REFRESH_SEC
