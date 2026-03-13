"""
Risk Manager for Boros Funding Rate Trading
Position sizing, stop losses, position flipping, and exposure management
"""

import time
from typing import Dict, Any, Optional, Tuple
from dataclasses import dataclass, field

from ..config.settings import (
    MAX_POSITION_PCT_OF_CAPITAL,
    MAX_TOTAL_EXPOSURE_PCT,
    MAX_LOSS_PCT_PER_TRADE,
    BOROS_MAX_POSITION_USD,
    VOL_EXPANSION_THRESHOLD,
    STOP_LOSS_FUNDING_PCT,
    STOP_LOSS_TIME_HOURS,
    STOP_LOSS_EDGE_DECAY_BPS,
    DYNAMIC_SIZING_ENABLED,
    BASE_POSITION_PCT_OF_CAPITAL,
    MAX_POSITION_PCT_AT_SCALE,
    POSITION_PCT_SCALING_THRESHOLD,
    POSITION_FLIP_ENABLED,
    FLIP_MIN_CONFIDENCE,
    FLIP_COOLDOWN_HOURS,
    BOROS_MIN_EDGE_BPS,
    FUNDING_REVERSAL_THRESHOLD,
    CARRY_POSITION_SIZE_PCT,
    BOROS_DEFAULT_LEVERAGE,
    BOROS_LEVERAGE_BY_ASSET,
    STOP_LOSS_EDGE_DECAY_BPS_FLIP,
    STOP_LOSS_EDGE_DECAY_BPS_LIQ,
    FLIP_GRACE_PERIOD_HOURS,
    CARRY_TP_DAILY_CARRY_MULTIPLE,
    FLIP_TP_PCT_OF_PREDICTED,
    TRAILING_TP_ENABLED,
    TRAILING_TP_DRAWBACK_PCT,
    BOROS_OPENING_FEE_RATE,
    BOROS_SETTLEMENT_FEE_RATE,
    BOROS_SETTLEMENT_PERIOD_HOURS,
    BOROS_MIN_HOLD_HOURS_BEFORE_TP,
    MIN_HOLD_HOURS_BEFORE_EDGE_DECAY,
    TRAILING_TP_ACTIVATION_PCT,
    DAILY_MAX_LOSS_PCT,
    MIN_HOLD_HOURS_BEFORE_RATE_STOP,
    MIN_HOLD_HOURS_BEFORE_PRED_STOP,
    PRED_STOP_PROXIMITY_PCT,
    PRED_STOP_MIN_SPREAD_PCT,
    EMERGENCY_PNL_DRAWBACK_ENABLED,
    EMERGENCY_PNL_DRAWBACK_PCT,
    EMERGENCY_PNL_MIN_PEAK_USD,
    MAX_UNREALIZED_LOSS_PCT,
    LIQ_DEFENSE_ENABLED,
    LIQ_DEFENSE_PROB_THRESHOLD,
    LIQ_DEFENSE_DRAWBACK_PCT,
)
from .signal_generator import FundingSignal, SignalType


@dataclass
class RiskAssessment:
    """Risk assessment result"""
    can_trade: bool
    position_size_usd: float
    max_loss_usd: float
    reasoning: str
    risk_score: float  # 0-100
    flip_recommended: bool = False  # Signal to flip position
    flip_reason: str = ""


@dataclass
class Position:
    """Open position tracking - PER VENUE

    Boros accounting:
      size_usd     — USDC collateral (initial margin) committed. This is what we risk.
      notional_usd — Boros order size (YU notional) that the collateral controls.
                     Derived from: collateral × leverage / (implied_APR × time_to_maturity)
      maturity_days — Days to YU market maturity at position open (used for notional calc).

    All P&L is calculated on notional_usd, not size_usd.
    total_exposure_usd uses size_usd (actual capital at risk).
    """
    asset: str
    venue: str
    side: str
    size_usd: float         # Collateral / initial margin deposited
    notional_usd: float     # Boros notional (what the position controls)
    maturity_days: int      # Days to YU maturity at open
    entry_time: float
    entry_funding: float    # Floating funding rate at entry
    entry_fixed_rate: float # Fixed rate locked in (implied APR)
    predicted_funding: float
    entry_signal: str
    market_id: str = ""
    boros_position_id: str = ""   # SDK bridge positionId (live mode only)
    numeric_market_id: int = 0    # Numeric Boros market ID (for live close calls)
    market_acc: str = ""          # Packed on-chain marketAcc (for live order calls)
    max_funding_seen: float = field(default=0.0)
    last_flip_time: float = field(default=0.0)
    peak_pnl_usd: float = field(default=0.0)   # High-water mark for trailing stop
    opening_fee_usd: float = field(default=0.0) # Boros opening fee paid on entry

    @property
    def hold_duration_hours(self) -> float:
        return (time.time() - self.entry_time) / 3600

    @property
    def can_flip(self) -> bool:
        return (time.time() - self.last_flip_time) > (FLIP_COOLDOWN_HOURS * 3600)

    @property
    def effective_leverage(self) -> float:
        """How much notional each dollar of collateral controls."""
        if self.size_usd > 0:
            return self.notional_usd / self.size_usd
        return 1.0

    @property
    def daily_carry_usd(self) -> float:
        """Expected daily P&L from carry spread, calculated on the full notional."""
        carry = self.entry_fixed_rate - self.entry_funding
        if self.side == "LONG":
            carry = self.entry_funding - self.entry_fixed_rate
        return carry * self.notional_usd / 365


class BorosRiskManager:
    """
    Risk management for Boros YU trading
    - Dynamic position sizing based on account equity
    - Multiple stop loss triggers (funding, time, edge decay)
    - Position flipping when signal reverses
    - Funding trailing stops
    """

    @staticmethod
    def calculate_opening_fee(notional_usd: float, maturity_days: int) -> float:
        """Boros opening fee: Notional × 0.05% × time_to_maturity_years.

        Charged once when the position is opened (taker side).
        Maker orders (limit orders) are free — but we always trade as taker.
        """
        time_fraction = maturity_days / 365.0
        return notional_usd * BOROS_OPENING_FEE_RATE * time_fraction

    @staticmethod
    def calculate_settlement_fees(notional_usd: float, hold_hours: float) -> float:
        """Boros settlement fee: Notional × 0.20% × settlement_period_years, per period.

        Source: https://docs.pendle.finance/boros-dev/Mechanics/Fees
        "Settlement Fee = Notional × 0.20% × (Settlement Period / 1 year)"
        Settlement period is configured in settings (1h for HL markets).
        Total fee = per-period fee × number of periods elapsed.

        Charged periodically while the position is open.
        """
        periods = hold_hours / BOROS_SETTLEMENT_PERIOD_HOURS
        period_years = BOROS_SETTLEMENT_PERIOD_HOURS / 8760
        return notional_usd * BOROS_SETTLEMENT_FEE_RATE * period_years * periods

    @staticmethod
    def calculate_boros_notional(
        collateral_usd: float,
        implied_apr: float,
        maturity_days: int = 14,
        leverage: float = None,
        asset: str = None,
    ) -> float:
        """Convert USDC collateral to Boros YU notional (order size).

        Boros initial margin formula:
          initial_margin = (notional × time_to_maturity_years × implied_apr) / leverage

        Rearranging:
          notional = initial_margin × leverage / (time_to_maturity_years × implied_apr)

        This is the notional that should be passed as `size` to placeOrder() in the SDK.
        """
        if leverage is None:
            leverage = BOROS_LEVERAGE_BY_ASSET.get(asset, BOROS_DEFAULT_LEVERAGE) if asset else BOROS_DEFAULT_LEVERAGE
        time_fraction = maturity_days / 365.0
        # Use absolute value: negative fixed-rate markets (e.g. SOL) still have real
        # margin requirements based on the magnitude of the rate, not its sign.
        abs_apr = abs(implied_apr)
        if abs_apr < 1e-6 or time_fraction <= 0:
            return collateral_usd  # near-zero rate: fallback 1:1
        return (collateral_usd * leverage) / (time_fraction * abs_apr)

    def __init__(self, total_capital: float = 1000.0):
        self.total_capital = total_capital
        self.open_positions: Dict[str, Position] = {}
        self.total_exposure_usd = 0.0
        self.trade_history: list = []
        # Daily drawdown circuit breaker
        self._daily_pnl: float = 0.0
        self._daily_date: str = ""
        
    def update_capital(self, new_capital: float):
        """Update capital for dynamic sizing"""
        self.total_capital = new_capital
    

    def _reset_daily_pnl_if_new_day(self) -> None:
        """Roll the daily P&L bucket over at UTC midnight."""
        from datetime import datetime, timezone
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if today != self._daily_date:
            self._daily_pnl = 0.0
            self._daily_date = today

    def is_daily_loss_limit_reached(self) -> bool:
        """Return True when today realized losses have hit DAILY_MAX_LOSS_PCT.

        When True, _scan_for_opportunities will skip new opens for the rest of
        the UTC calendar day, then automatically re-enable at midnight.
        """
        if DAILY_MAX_LOSS_PCT <= 0:
            return False  # disabled
        self._reset_daily_pnl_if_new_day()
        limit_usd = self.total_capital * (DAILY_MAX_LOSS_PCT / 100)
        return self._daily_pnl < -limit_usd
    def calculate_position_size(self, signal: FundingSignal) -> float:
        """
        Calculate position size based on capital and signal strength.

        Boros-specific sizing rules:
          - Carry trade (stable vol, SHORT YU): use CARRY_POSITION_SIZE_PCT (33%)
            Rationale: carry is low-confidence, slow-accruing — smaller size is right
          - Vol expansion / liquidation: use dynamic BASE_POSITION_PCT (40%)
            Rationale: these are high-conviction, time-sensitive moves
        """
        is_carry = (
            (
                signal.vol_regime == "stable"
                and signal.signal_type.value == "short_yu"
                and "carry" in signal.reasoning.lower()
            )
            or signal.signal_type.value == "long_yu_carry"
        )

        if not DYNAMIC_SIZING_ENABLED:
            base_size = self.total_capital * (
                CARRY_POSITION_SIZE_PCT if is_carry else MAX_POSITION_PCT_OF_CAPITAL
            )
        else:
            if is_carry:
                # Carry trades: fixed 25% regardless of account size
                base_size = self.total_capital * CARRY_POSITION_SIZE_PCT
            elif self.total_capital < POSITION_PCT_SCALING_THRESHOLD:
                base_size = self.total_capital * BASE_POSITION_PCT_OF_CAPITAL
            else:
                scale_factor = min(
                    (self.total_capital / POSITION_PCT_SCALING_THRESHOLD),
                    MAX_POSITION_PCT_AT_SCALE / BASE_POSITION_PCT_OF_CAPITAL
                )
                position_pct = min(BASE_POSITION_PCT_OF_CAPITAL * scale_factor, MAX_POSITION_PCT_AT_SCALE)
                base_size = self.total_capital * position_pct

        # Scale by confidence (0.5 to 1.0)
        confidence_scale = 0.5 + (signal.confidence * 0.5)

        # Scale by vol regime (reduce in extreme vol)
        vol_ratio = signal.vol_ratio
        if vol_ratio > VOL_EXPANSION_THRESHOLD * 1.5:
            vol_scale = 0.5   # extreme vol → smaller
        elif vol_ratio > VOL_EXPANSION_THRESHOLD:
            vol_scale = 0.8
        elif vol_ratio < 0.8:
            vol_scale = 1.1   # low vol → slightly larger
        else:
            vol_scale = 1.0

        # Scale by edge size (0.5x to 1.5x)
        edge_scale = min(signal.edge_bps / 200, 1.5)
        edge_scale = max(edge_scale, 0.5)

        position_size = base_size * confidence_scale * vol_scale * edge_scale
        return min(position_size, BOROS_MAX_POSITION_USD)
    
    def assess_signal(self, signal: FundingSignal, 
                      current_position: Optional[Position] = None) -> RiskAssessment:
        """
        Assess risk for a potential trade
        Considers: flip recommendations, sizing, capital limits
        """
        # Check if signal is valid
        if not signal.is_valid:
            return RiskAssessment(
                can_trade=False,
                position_size_usd=0.0,
                max_loss_usd=0.0,
                reasoning=f"Signal invalid: confidence={signal.confidence:.0%}, edge={signal.edge_bps:.0f}bps",
                risk_score=100,
                flip_recommended=False
            )
        
        # Check if we should flip existing position
        flip_recommended = False
        flip_reason = ""
        
        if current_position and POSITION_FLIP_ENABLED and current_position.can_flip:
            current_side = current_position.side
            signal_side = "LONG" if signal.signal_type in (SignalType.LONG_YU, SignalType.LONG_YU_CARRY) else "SHORT"

            if current_side != signal_side and signal.confidence >= FLIP_MIN_CONFIDENCE:
                # Flip guard 1: new signal must have real positive edge.
                # Prevents flipping a profitable carry (e.g. 518bps SHORT YU) into
                # a negative-edge directional bet (e.g. -85bps LONG YU on OKX).
                if signal.edge_bps < BOROS_MIN_EDGE_BPS:
                    print(f"[FlipGuard] {signal.asset}: flip to {signal_side} blocked — "
                          f"new edge {signal.edge_bps:.0f}bps < min {BOROS_MIN_EDGE_BPS}bps")
                # Flip guard 2: new edge must be at least 50% of the current position's edge.
                # Stops replacing a high-carry trade with a weaker one.
                else:
                    current_edge_bps = abs(
                        current_position.entry_fixed_rate - current_position.entry_funding
                    ) * 10_000
                    min_flip_edge = max(BOROS_MIN_EDGE_BPS, current_edge_bps * 0.50)
                    if signal.edge_bps < min_flip_edge:
                        print(f"[FlipGuard] {signal.asset}: flip to {signal_side} blocked — "
                              f"new edge {signal.edge_bps:.0f}bps < 50% of current "
                              f"{current_edge_bps:.0f}bps (min {min_flip_edge:.0f}bps)")
                    else:
                        flip_recommended = True
                        flip_reason = f"Signal flipped to {signal_side} with {signal.confidence:.0%} confidence"

        # Calculate position size up-front so we can check prospective exposure
        position_size = self.calculate_position_size(signal)

        # Check exposure limits.
        # For flips we check whether the replacement position fits within the cap —
        # a flip closes the old position, so we subtract it from current exposure first.
        if flip_recommended and current_position:
            other_exposure = self.total_exposure_usd - current_position.size_usd
            prospective_pct = (other_exposure + position_size) / self.total_capital
        else:
            prospective_pct = (self.total_exposure_usd + position_size) / self.total_capital

        if prospective_pct > MAX_TOTAL_EXPOSURE_PCT:
            label = "flip" if flip_recommended else "new position"
            print(f"[ExposureCap] {signal.asset}: {label} blocked — "
                  f"prospective {prospective_pct:.0%} > {MAX_TOTAL_EXPOSURE_PCT:.0%}")
            return RiskAssessment(
                can_trade=False,
                position_size_usd=0.0,
                max_loss_usd=0.0,
                reasoning=(
                    f"Max exposure reached: {label} ${position_size:.0f} would take "
                    f"exposure to {prospective_pct:.0%} > {MAX_TOTAL_EXPOSURE_PCT:.0%}"
                ),
                risk_score=100,
                flip_recommended=False
            )
        
        # Calculate max loss based on stop loss parameters
        max_loss_pct = STOP_LOSS_FUNDING_PCT  # Primary stop: funding move
        max_loss_usd = position_size * max_loss_pct
        
        # Alternative: max loss based on capital
        capital_based_loss = self.total_capital * (MAX_LOSS_PCT_PER_TRADE / 100)
        max_loss_usd = min(max_loss_usd, capital_based_loss)
        
        # Risk score calculation
        risk_score = 100 - (signal.confidence * 40) - (signal.edge_bps / 15)
        risk_score -= min(signal.vol_ratio * 10, 20)  # Reduce score for extreme vol
        risk_score = max(0, min(100, risk_score))
        
        return RiskAssessment(
            can_trade=True,
            position_size_usd=position_size,
            max_loss_usd=max_loss_usd,
            reasoning=f"Size: ${position_size:.0f} (conf={signal.confidence:.0%}, vol={signal.vol_ratio:.2f}x, edge={signal.edge_bps:.0f}bps)",
            risk_score=risk_score,
            flip_recommended=flip_recommended,
            flip_reason=flip_reason
        )
    
    def check_stop_loss(self, position: Position,
                        current_funding: float,
                        current_edge_bps: float,
                        pred_bounds: Optional[Tuple[float, float, float]] = None,
                        current_pnl_usd: Optional[float] = None
                        ) -> Tuple[bool, str]:
        """
        Check if position should be closed based on stop loss rules.
        Returns: (should_close, reason)

        Time stops are signal-type aware:
          - liquidation_catalyst: 12h max hold (cascade resolves quickly)
          - all others:           STOP_LOSS_TIME_HOURS (default 48h)

        Edge decay is signal-type aware:
          - carry/stable SHORT:   tight 50bps floor from entry (STOP_LOSS_EDGE_DECAY_BPS)
          - flip/liq LONG:        wide -600bps floor for first FLIP_GRACE_PERIOD_HOURS hours
                                  so the position can breathe while waiting for the predicted
                                  spike; normal floor kicks in after the grace window.
        """
        # 0. Absolute unrealized loss stop — NO hold gate, NO minimum peak.
        # This is the fundamental "losing too much money" safety net.
        if current_pnl_usd is not None and position.size_usd > 0:
            loss_limit = position.size_usd * MAX_UNREALIZED_LOSS_PCT / 100
            if current_pnl_usd < -loss_limit:
                return True, (
                    f"Absolute loss stop: ${current_pnl_usd:.2f} exceeds "
                    f"{MAX_UNREALIZED_LOSS_PCT}% of ${position.size_usd:.0f} collateral "
                    f"(limit -${loss_limit:.2f})"
                )

        # 1. Time-based stop loss
        LIQ_MAX_HOLD_HOURS = 12
        # Treat as liq-catalyst if explicitly tagged OR if it was entered as a
        # liq-proximity LONG (deeply negative funding + high predicted spike) — these
        # come from _scan_for_opportunities where _calculate_signal returns LONG_YU for
        # liq-proximity scenarios, so entry_signal is "long_yu" not "liquidation_catalyst".
        is_liq = (
            position.entry_signal == "liquidation_catalyst"
            or (
                position.side == "LONG"
                and position.entry_funding < -0.02     # deeply negative entry funding
                and position.predicted_funding > 0.08  # high predicted spike
            )
        )
        max_hold = LIQ_MAX_HOLD_HOURS if is_liq else STOP_LOSS_TIME_HOURS
        if position.hold_duration_hours >= max_hold:
            label = "liq catalyst max 12h" if is_liq else f"max {STOP_LOSS_TIME_HOURS}h"
            return True, f"Time stop: Held {position.hold_duration_hours:.1f}h ({label})"

        # 2. Edge decay stop loss — threshold depends on signal type and hold duration
        # Gated behind MIN_HOLD_HOURS_BEFORE_EDGE_DECAY for carry/standard positions.
        # Backtest evidence: 0% win rate on positions closed <2h by edge decay — pure
        # hourly funding noise. 3h gate eliminated 106 quick losers, +6pp win rate.
        #
        # Liquidation catalyst LONGs and flip/vol-expansion LONGs use signal-type-aware
        # thresholds during their grace period (these are directional, not carry).
        is_flip_or_liq = is_liq or position.entry_signal == "long_yu"
        in_grace = position.hold_duration_hours < FLIP_GRACE_PERIOD_HOURS
        if in_grace and is_liq:
            edge_floor = STOP_LOSS_EDGE_DECAY_BPS_LIQ  # -2000bps — widest, liq catalyst
        elif in_grace and is_flip_or_liq:
            edge_floor = STOP_LOSS_EDGE_DECAY_BPS_FLIP  # -600bps — flip/vol-expansion grace
        else:
            edge_floor = STOP_LOSS_EDGE_DECAY_BPS  # standard tight floor

        # Hold gate: skip edge-decay for carry/standard positions in the first N hours.
        # Flip/liq positions have their own grace thresholds above so they're always checked.
        #
        # UNIVERSAL minimum hold: no edge-decay stop can fire within the first 0.5h on ANY
        # position type. This prevents the 0.1h stop-out pattern where positions enter at
        # edge-of-threshold and immediately get killed by instantaneous funding noise.
        # The flip/liq grace thresholds (-600/-2000 bps) still protect against truly
        # catastrophic moves after 0.5h.
        EDGE_DECAY_UNIVERSAL_MIN_HOLD = 0.5  # 30 minutes absolute floor
        edge_decay_gated = (
            position.hold_duration_hours < EDGE_DECAY_UNIVERSAL_MIN_HOLD
            or (
                not is_flip_or_liq
                and position.hold_duration_hours < MIN_HOLD_HOURS_BEFORE_EDGE_DECAY
            )
        )

        if not edge_decay_gated and current_edge_bps < edge_floor:
            label = "liq grace" if (in_grace and is_liq) else ("flip grace" if in_grace else "standard")
            return True, (
                f"Edge decay ({label}): {current_edge_bps:.0f}bps < {edge_floor:.0f}bps "
                + (f"({position.hold_duration_hours:.1f}h / {FLIP_GRACE_PERIOD_HOURS}h grace)" if in_grace else "")
            )

        # 2.5. Synth prediction percentile stop (p5/p95)
        # When price approaches the adverse tail of Synth's forecast, exit to protect capital.
        # SHORT YU: stop if price >= p95 (upside tail).  LONG YU: stop if price <= p5 (downside tail).
        #
        # Two guards prevent false exits:
        #   a) Hold gate: MIN_HOLD_HOURS_BEFORE_PRED_STOP (6h) — must recoup opening fee first
        #   b) Band width: the p5-to-p95 spread must be >= PRED_STOP_MIN_SPREAD_PCT of price.
        #      In stable vol, Synth returns very narrow bands (p95 ≈ price) making the stop
        #      fire on every check. Skip entirely when the data isn't informative.
        #
        # pred_bounds = (p5, p95, current_price)
        _pred_stop_active = position.hold_duration_hours >= MIN_HOLD_HOURS_BEFORE_PRED_STOP
        if pred_bounds and len(pred_bounds) >= 3 and pred_bounds[2] > 0 and _pred_stop_active:
            p5, p95, current_price = pred_bounds[0], pred_bounds[1], pred_bounds[2]

            band_width_pct = (p95 - p5) / current_price * 100 if current_price > 0 else 0
            band_wide_enough = band_width_pct >= PRED_STOP_MIN_SPREAD_PCT

            if band_wide_enough:
                tol = 1.0 - PRED_STOP_PROXIMITY_PCT / 100.0  # e.g. 0.975 for 2.5%
                if position.side == "SHORT" and p95 > 0 and current_price >= p95 * tol:
                    return True, (
                        f"Pred stop: price ${current_price:,.0f} within {PRED_STOP_PROXIMITY_PCT}% "
                        f"of p95 ${p95:,.0f} (SHORT YU upside tail, band={band_width_pct:.1f}%)"
                    )
                if position.side == "LONG" and p5 > 0 and current_price <= p5 * (2.0 - tol):
                    return True, (
                        f"Pred stop: price ${current_price:,.0f} within {PRED_STOP_PROXIMITY_PCT}% "
                        f"of p5 ${p5:,.0f} (LONG YU downside tail, band={band_width_pct:.1f}%)"
                    )

        # 3. Funding-based stop loss
        # Rate-based stops (funding reversal / 50%-of-predicted) are gated behind a
        # minimum hold time. In the first hour after open, live rates bounce freely
        # and every stop here is a false positive. Edge-decay and time-stop are exempt.
        rate_stops_active = position.hold_duration_hours >= MIN_HOLD_HOURS_BEFORE_RATE_STOP

        if position.side == "LONG":
            # LONG YU carry (negative fixed-rate markets, e.g. SOL): the profitable edge is
            # float − |fixed|, and the edge-decay stop at step 2 is the primary exit.
            # Funding-reversal checks are intentionally skipped for these positions — a small
            # dip in the float rate should not close a position that still has a wide spread
            # above the negative fixed rate.  Edge-decay fires first at 50bps.
            is_long_carry = position.entry_signal == "long_yu_carry"
            is_carry_pos  = abs(position.predicted_funding - position.entry_funding) < 0.005

            if rate_stops_active and not is_long_carry:
                if is_carry_pos:
                    # LONG YU carry: stop only when float drops near the fixed rate.
                    # Small dips in float do not harm a position with a wide structural spread.
                    reversal_level = position.entry_fixed_rate + (BOROS_MIN_EDGE_BPS / 10_000)
                    if current_funding < reversal_level:
                        return True, (
                            f"Carry edge evaporated: float {current_funding:.3%} near fixed "
                            f"{position.entry_fixed_rate:.3%} (edge < {BOROS_MIN_EDGE_BPS}bps)"
                        )
                else:
                    # Directional LONG: 50%-of-predicted stop
                    if position.predicted_funding > position.entry_funding:
                        predicted_gain = position.predicted_funding - position.entry_funding
                        stop_level = position.entry_funding - (predicted_gain * STOP_LOSS_FUNDING_PCT)
                        if current_funding <= stop_level:
                            return True, f"Funding stop: {current_funding:.4f} <= {stop_level:.4f} (50% of predicted)"

                    # Directional LONG reversal
                    if position.entry_funding >= 0:
                        if current_funding < position.entry_funding * 0.7:
                            return True, f"Funding reversal: {current_funding:.4f} << entry {position.entry_funding:.4f}"
                    else:
                        reversal_threshold = position.entry_funding * 1.5
                        if current_funding < reversal_threshold:
                            return True, (
                                f"Funding reversal: {current_funding:.4f} << entry {position.entry_funding:.4f} "
                                f"(liq-catalyst 1.5x threshold)"
                            )
        
        else:  # SHORT position
            # For SHORT YU: We want funding < entry (receive fixed, pay float).
            # Distinguish carry trades (predicted == entry) from directional bets.
            is_carry_pos = abs(position.predicted_funding - position.entry_funding) < 0.005

            if rate_stops_active:
                if is_carry_pos:
                    # CARRY SHORT YU: only stop when float approaches fixed rate.
                    # The old "1.3x entry" rule fired at 0.169% when fixed was 4.63% APR —
                    # a 430bps carry was killed by a trivial 0.2% move.
                    # Now: exit only when carry edge is nearly gone (float near fixed).
                    reversal_level = position.entry_fixed_rate - (BOROS_MIN_EDGE_BPS / 10_000)
                    if current_funding > reversal_level:
                        return True, (
                            f"Carry edge evaporated: float {current_funding:.3%} near fixed "
                            f"{position.entry_fixed_rate:.3%} (edge < {BOROS_MIN_EDGE_BPS}bps)"
                        )
                else:
                    # Directional SHORT: 50%-of-predicted stop
                    if position.predicted_funding < position.entry_funding:
                        predicted_drop = position.entry_funding - position.predicted_funding
                        stop_level = position.entry_funding + (predicted_drop * STOP_LOSS_FUNDING_PCT)
                        if current_funding >= stop_level:
                            return True, f"Funding stop: {current_funding:.4f} >= {stop_level:.4f} (50% of predicted)"

                    # Directional SHORT reversal — sign-aware
                    if position.entry_funding < 0:
                        reversal_threshold = max(abs(position.entry_funding) * 0.5, 0.01)
                        if current_funding > reversal_threshold:
                            return True, (
                                f"Funding reversal: {current_funding:.4f} > +{reversal_threshold:.4f} "
                                f"(entry was {position.entry_funding:.4f})"
                            )
                    else:
                        if current_funding > position.entry_funding * 1.3:
                            return True, f"Funding reversal: {current_funding:.4f} >> entry {position.entry_funding:.4f}"
        
        # 4. Trailing stop (lock in profits)
        # Update max funding seen
        if position.side == "LONG" and current_funding > position.max_funding_seen:
            position.max_funding_seen = current_funding
        elif position.side == "SHORT" and current_funding < position.max_funding_seen:
            position.max_funding_seen = current_funding
        
        return False, ""
    
    def check_take_profit(self, position: Position,
                         current_funding: float,
                         current_pnl_usd: float = 0.0,
                         liq_max_adverse_prob: float = 0.0) -> Tuple[bool, str]:
        """
        Check if position should be closed for take profit.

        Five layered mechanisms — evaluated in order:

        0. Always-on peak P&L tracking (runs every call, no gates)

        1. Carry SHORT/LONG dollar TP

        2. Flip / vol-expansion rate TP (70% of predicted move)

        3. Rate-activated trailing stop (existing)

        4. Emergency P&L drawback (always-on, catches fast crashes between cycles)

        Args:
            liq_max_adverse_prob: highest liquidation cascade probability in the
                direction AGAINST this position (SHORT → short-liq prob,
                LONG → long-liq prob). Used for liq-defense tightening.
        """
        is_carry = (
            position.entry_signal in ("short_yu", "long_yu_carry")
            and abs(position.predicted_funding - position.entry_funding) < 0.001
        )

        # --- 0. Always track peak P&L (before any gates) ---
        if current_pnl_usd > position.peak_pnl_usd:
            position.peak_pnl_usd = current_pnl_usd

        # --- 0a. Minimum hold gate ---
        if position.hold_duration_hours < BOROS_MIN_HOLD_HOURS_BEFORE_TP:
            return False, ""

        # --- 0b. Must have actual profit — never "take profit" at a net loss ---
        if current_pnl_usd <= 0:
            # Even at a loss, check the emergency drawback which is NOT a "take profit"
            # but a capital preservation mechanism.
            return self._check_emergency_drawback(position, current_pnl_usd)

        # --- 1a. Carry SHORT dollar-based take profit ---
        if is_carry and position.side == "SHORT":
            carry_tp_target = position.daily_carry_usd * CARRY_TP_DAILY_CARRY_MULTIPLE
            if carry_tp_target > 0 and current_pnl_usd >= carry_tp_target:
                return True, (
                    f"Carry TP: P&L ${current_pnl_usd:.4f} >= "
                    f"{CARRY_TP_DAILY_CARRY_MULTIPLE:.0f}× daily carry "
                    f"(${carry_tp_target:.4f})"
                )

        # --- 1b. Carry LONG dollar-based take profit (negative fixed-rate, e.g. SOL) ---
        if is_carry and position.side == "LONG":
            carry_tp_target = position.daily_carry_usd * CARRY_TP_DAILY_CARRY_MULTIPLE
            if carry_tp_target > 0 and current_pnl_usd >= carry_tp_target:
                return True, (
                    f"Carry LONG TP: P&L ${current_pnl_usd:.4f} >= "
                    f"{CARRY_TP_DAILY_CARRY_MULTIPLE:.0f}× daily carry "
                    f"(${carry_tp_target:.4f})"
                )

        # --- 2. Flip/vol-expansion rate-based take profit ---
        if position.side == "LONG":
            if position.predicted_funding > position.entry_funding:
                target = position.entry_funding + (
                    (position.predicted_funding - position.entry_funding)
                    * FLIP_TP_PCT_OF_PREDICTED
                )
                if current_funding >= target:
                    return True, (
                        f"Take profit: Funding reached {FLIP_TP_PCT_OF_PREDICTED:.0%} "
                        f"of target ({current_funding:.4f} >= {target:.4f})"
                    )
        elif not is_carry:
            if position.predicted_funding < position.entry_funding:
                target = position.entry_funding - (
                    (position.entry_funding - position.predicted_funding)
                    * FLIP_TP_PCT_OF_PREDICTED
                )
                if current_funding <= target:
                    return True, (
                        f"Take profit: Funding reached {FLIP_TP_PCT_OF_PREDICTED:.0%} "
                        f"of target ({current_funding:.4f} <= {target:.4f})"
                    )

        # --- 3. Rate-activated trailing stop ---
        if TRAILING_TP_ENABLED and current_pnl_usd > 0:
            trailing_active = False
            if position.side == "LONG" and position.predicted_funding > position.entry_funding:
                move = position.predicted_funding - position.entry_funding
                activation_level = position.entry_funding + move * (TRAILING_TP_ACTIVATION_PCT / 100)
                trailing_active = current_funding >= activation_level
            elif position.side == "SHORT" and position.predicted_funding < position.entry_funding:
                move = position.entry_funding - position.predicted_funding
                activation_level = position.entry_funding - move * (TRAILING_TP_ACTIVATION_PCT / 100)
                trailing_active = current_funding <= activation_level

            if trailing_active:
                # Determine the effective drawback threshold: tighten when liq data is alarming
                effective_drawback = TRAILING_TP_DRAWBACK_PCT
                if (LIQ_DEFENSE_ENABLED
                        and liq_max_adverse_prob >= LIQ_DEFENSE_PROB_THRESHOLD):
                    effective_drawback = LIQ_DEFENSE_DRAWBACK_PCT

                if position.peak_pnl_usd > 0:
                    drawback_pct = (
                        (position.peak_pnl_usd - current_pnl_usd)
                        / position.peak_pnl_usd * 100
                    )
                    liq_tag = (
                        f" [LIQ DEFENSE: adverse cascade prob {liq_max_adverse_prob:.0%}]"
                        if effective_drawback < TRAILING_TP_DRAWBACK_PCT else ""
                    )
                    if drawback_pct >= effective_drawback:
                        return True, (
                            f"Trailing stop: P&L retraced {drawback_pct:.1f}% from peak "
                            f"(${position.peak_pnl_usd:.4f} -> ${current_pnl_usd:.4f}) "
                            f"[threshold {effective_drawback:.0f}%]"
                            + liq_tag
                        )

        # --- 4. Emergency P&L drawback (always-on, no rate activation needed) ---
        return self._check_emergency_drawback(position, current_pnl_usd)

    def _check_emergency_drawback(
        self, position: Position, current_pnl_usd: float
    ) -> Tuple[bool, str]:
        """Capital preservation: exit if P&L collapsed from a significant peak."""
        if not EMERGENCY_PNL_DRAWBACK_ENABLED:
            return False, ""
        if position.peak_pnl_usd < EMERGENCY_PNL_MIN_PEAK_USD:
            return False, ""
        drawback_pct = (
            (position.peak_pnl_usd - current_pnl_usd)
            / position.peak_pnl_usd * 100
        )
        if drawback_pct >= EMERGENCY_PNL_DRAWBACK_PCT:
            return True, (
                f"Emergency drawback: P&L collapsed {drawback_pct:.1f}% from peak "
                f"(${position.peak_pnl_usd:.2f} -> ${current_pnl_usd:.2f}) "
                f"[threshold {EMERGENCY_PNL_DRAWBACK_PCT:.0f}%, min peak ${EMERGENCY_PNL_MIN_PEAK_USD:.0f}]"
            )
        return False, ""
    
    def open_position(self, asset: str, side: str, size_usd: float,
                     entry_funding: float, entry_fixed_rate: float,
                     predicted_funding: float, signal_type: str,
                     venue: str = "", market_id: str = "",
                     maturity_days: int = 14) -> Position:
        """Register a new open position with Boros notional accounting.

        size_usd is the COLLATERAL (initial margin) committed.
        notional_usd is derived via calculate_boros_notional() and represents
        the actual YU order size — the rate exposure the collateral controls.
        All P&L accrues on notional_usd, not size_usd.
        """
        notional_usd = self.calculate_boros_notional(
            collateral_usd=size_usd,
            implied_apr=entry_fixed_rate,
            maturity_days=maturity_days,
            asset=asset,
        )
        opening_fee = self.calculate_opening_fee(notional_usd, maturity_days)
        position = Position(
            asset=asset,
            venue=venue,
            side=side,
            size_usd=size_usd,
            notional_usd=notional_usd,
            maturity_days=maturity_days,
            entry_time=time.time(),
            entry_funding=entry_funding,
            entry_fixed_rate=entry_fixed_rate,
            predicted_funding=predicted_funding,
            entry_signal=signal_type,
            market_id=market_id,
            max_funding_seen=entry_funding,
            opening_fee_usd=opening_fee,
        )
        print(f"[Fee] {asset} opening fee: ${opening_fee:.4f} "
              f"(notional=${notional_usd:,.0f} x {maturity_days}D)")

        self.open_positions[asset] = position
        self.total_exposure_usd += size_usd  # track collateral at risk, not notional

        return position
    
    def close_position(self, asset: str, pnl_usd: float = 0.0) -> Optional[Position]:
        """Close a position and update capital"""
        if asset not in self.open_positions:
            return None
        
        position = self.open_positions.pop(asset)
        self.total_exposure_usd -= position.size_usd
        
        # Update capital with P&L and track daily realized P&L
        self.total_capital += pnl_usd
        self._reset_daily_pnl_if_new_day()
        self._daily_pnl += pnl_usd
        
        # Record trade
        self.trade_history.append({
            'position': position,
            'pnl_usd': pnl_usd,
            'close_time': time.time()
        })
        
        return position
    
    def flip_position(self, asset: str, new_side: str, new_size: float,
                     entry_funding: float, entry_fixed_rate: float,
                     predicted_funding: float, signal_type: str,
                     venue: str = "", market_id: str = "",
                     maturity_days: int = 14) -> Position:
        """Flip position direction (close current, open new), preserving venue/market_id."""
        self.close_position(asset, pnl_usd=0.0)  # P&L calculated separately by caller

        new_position = self.open_position(
            asset=asset,
            side=new_side,
            size_usd=new_size,
            entry_funding=entry_funding,
            entry_fixed_rate=entry_fixed_rate,
            predicted_funding=predicted_funding,
            signal_type=signal_type,
            venue=venue,
            market_id=market_id,
            maturity_days=maturity_days,
        )

        new_position.last_flip_time = time.time()
        return new_position
    
    def get_position(self, asset: str) -> Optional[Position]:
        """Get current position for an asset"""
        return self.open_positions.get(asset)
    
    def has_position(self, asset: str) -> bool:
        """Check if we have an open position"""
        return asset in self.open_positions
    
    def calculate_unrealized_pnl(self, current_fundings: Dict[str, float] = None) -> float:
        """Calculate total unrealized P&L across all open positions.

        Uses the Boros notional_usd (not collateral/size_usd) for P&L:
          LONG:  pnl = (current_funding - entry_fixed_rate) × notional × (hold_hours / 8760)
          SHORT: pnl = (entry_fixed_rate - current_funding) × notional × (hold_hours / 8760)

        The notional is derived from collateral × leverage / (APR × time) and can be
        orders of magnitude larger than the collateral. This is Boros's capital efficiency.

        Args:
            current_fundings: {asset: annualized_funding_rate}.
                              If None, uses each position's entry_funding as proxy.
        """
        per_position = self.calculate_per_position_pnl(current_fundings)
        return sum(per_position.values())

    def calculate_per_position_pnl(
        self, current_fundings: Dict[str, float] = None
    ) -> Dict[str, float]:
        """Return {asset: gross_unrealized_pnl} for every open position."""
        current_fundings = current_fundings or {}
        result: Dict[str, float] = {}

        for asset, position in self.open_positions.items():
            current_funding = current_fundings.get(asset, position.entry_funding)
            hold_fraction = position.hold_duration_hours / 8760
            notional = position.notional_usd if position.notional_usd > 0 else position.size_usd

            if position.side == "LONG":
                pnl = (current_funding - position.entry_fixed_rate) * notional * hold_fraction
            else:
                pnl = (position.entry_fixed_rate - current_funding) * notional * hold_fraction

            result[asset] = pnl

        return result

    def reconcile_pnl(
        self,
        onchain_pnl_by_market: Dict[int, float],
        current_fundings: Dict[str, float] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """Compare local PNL calculations against on-chain PNL from Boros.

        Args:
            onchain_pnl_by_market: {numeric_market_id: unrealised_pnl_usd} from
                bridge /positions/live endpoint.
            current_fundings: {asset: annualized_rate} for local PNL calc.

        Returns dict keyed by asset with:
            local_pnl, onchain_pnl, divergence_pct, divergence_usd, warning
        """
        local_pnls = self.calculate_per_position_pnl(current_fundings)
        results: Dict[str, Dict[str, Any]] = {}

        for asset, position in self.open_positions.items():
            local_pnl = local_pnls.get(asset, 0.0)
            onchain_pnl = onchain_pnl_by_market.get(position.numeric_market_id)

            if onchain_pnl is None:
                results[asset] = {
                    'local_pnl': local_pnl,
                    'onchain_pnl': None,
                    'divergence_pct': None,
                    'divergence_usd': None,
                    'warning': 'no on-chain PNL data',
                }
                continue

            divergence_usd = abs(local_pnl - onchain_pnl)
            # Use collateral as denominator to avoid divide-by-zero on small PNL
            denom = max(abs(onchain_pnl), abs(local_pnl), position.size_usd * 0.01, 0.01)
            divergence_pct = (divergence_usd / denom) * 100

            warning = ''
            if divergence_pct > 20:
                warning = f'HIGH divergence {divergence_pct:.0f}% (${divergence_usd:.2f})'
            elif divergence_pct > 10:
                warning = f'moderate divergence {divergence_pct:.0f}%'

            results[asset] = {
                'local_pnl': local_pnl,
                'onchain_pnl': onchain_pnl,
                'divergence_pct': divergence_pct,
                'divergence_usd': divergence_usd,
                'warning': warning,
            }

        return results

    def get_portfolio_state(self, current_fundings: Dict[str, float] = None) -> Dict[str, Any]:
        """
        Get current portfolio state including live unrealized P&L.

        Args:
            current_fundings: optional dict of {asset: annualized_funding_rate}
                              for accurate P&L. Fetched externally each cycle.
        """
        per_position_pnl = self.calculate_per_position_pnl(current_fundings)
        unrealized_pnl = sum(per_position_pnl.values())

        return {
            'total_capital': self.total_capital,
            'total_exposure_usd': self.total_exposure_usd,
            'exposure_pct': self.total_exposure_usd / self.total_capital if self.total_capital > 0 else 0,
            'open_positions': len(self.open_positions),
            'position_assets': list(self.open_positions.keys()),
            'unrealized_pnl': unrealized_pnl,
            'per_position_pnl': per_position_pnl,
            'available_capacity': self.total_capital * MAX_TOTAL_EXPOSURE_PCT - self.total_exposure_usd,
            'trade_count': len(self.trade_history)
        }
