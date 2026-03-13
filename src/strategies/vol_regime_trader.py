"""
Volatility Regime Trading Strategy with Full Risk Management
Primary Boros YU strategy with stop losses, position flipping, and data logging
"""

import json
import time
from enum import Enum
from typing import Optional, Dict, Any, List, Set, Tuple
from dataclasses import dataclass, asdict

from ..core.signal_generator import FundingSignalGenerator, FundingSignal, SignalType
from ..core.risk_manager import BorosRiskManager, RiskAssessment, Position
from ..core.logger import DataLogger, SignalLog, FundingRateLog, TradeLog, PortfolioSnapshot
from ..core.telegram_reporter import TelegramReporter
from ..api.boros_sdk_wrapper import BorosSDKWrapper, BorosMarket, BorosPosition, BorosRestAPI
from ..api.funding_rate_fetcher import FundingRateFetcher, FundingRate
from ..config.settings import (
    DRY_RUN,
    VOL_REGIME_ENABLED,
    TRADABLE_ASSETS,
    PRIMARY_ASSET,
    PREFERRED_VENUES,
    STOP_LOSS_TIME_HOURS,
    POSITION_FLIP_ENABLED,
    BOROS_MIN_EDGE_BPS,
    FUNDING_REVERSAL_THRESHOLD,
    TELEGRAM_NOTIFICATIONS,
    LIQUIDATION_HUNTER_ENABLED,
    LIQUIDATION_PROB_THRESHOLD,
    BOROS_MAX_ENTRY_SPREAD_BPS,
    FLIP_REENTRY_ENABLED,
    EDGE_DECAY_COOLDOWN_HOURS,
    FUNDING_STOP_COOLDOWN_HOURS,
    PRED_STOP_COOLDOWN_HOURS,
    STOP_LOSS_FUNDING_PCT,
    ORACLE_MAX_FAILURES,
    SDK_MAX_FAILURES,
    WIND_DOWN_FORCE_CLOSE_HOURS,
    HEALTH_ALERT_COOLDOWN_SEC,
    MARKETS_CACHE_TTL_SEC,
    DAILY_MAX_LOSS_PCT,
    STATE_FILE,
    POSITIONS_FILE,
    WS_VELOCITY_EXIT_PCT_CARRY,
    WS_VELOCITY_EXIT_PCT_DIRECTIONAL,
    BOROS_LEVERAGE_BY_ASSET,
    BOROS_DEFAULT_LEVERAGE,
    BOROS_OPENING_FEE_RATE,
)
from ..api.hl_websocket import get_hl_ws_client, VelocityAlert


class HealthStatus(str, Enum):
    """Overall health state of the trading system.

    Drives whether new positions can be opened and whether a graceful
    wind-down of existing positions should be triggered.
    """
    HEALTHY       = "healthy"        # All systems nominal — full operation
    DEGRADED      = "degraded"       # Non-critical system down (Synth API) — no new opens
    ORACLE_FAILED = "oracle_failed"  # Venue oracle repeatedly failing for an open position
    SDK_FAILED    = "sdk_failed"     # Boros SDK bridge unreachable — cannot trade
    WIND_DOWN     = "wind_down"      # Critical failure — actively closing all positions


@dataclass
class TradeExecution:
    """Trade execution result"""
    success: bool
    trade_type: str  # 'OPEN', 'CLOSE', 'FLIP', 'NO_ACTION'
    asset: str
    side: Optional[str] = None
    size: float = 0.0
    pnl: Optional[float] = None
    exit_reason: Optional[str] = None
    error: Optional[str] = None


class VolRegimeTrader:
    """
    Primary strategy: Trade volatility regime shifts with full risk management
    
    Features:
    - Multiple stop loss triggers (funding, time, edge decay)
    - Position flipping when signals reverse
    - Dynamic sizing based on account equity
    - Comprehensive data logging
    - Funding rate tracking for close decisions
    """
    
    def __init__(self, capital: float = 1000.0, historical_pnl: float = 0.0):
        self.risk_manager = BorosRiskManager(total_capital=capital)
        self.boros = BorosSDKWrapper()
        self.boros_api = BorosRestAPI()  # Direct Boros REST API for position/PNL tracking
        self.funding_fetcher = FundingRateFetcher()
        self.logger = DataLogger()
        # Pass logger so signal_generator can persist Synth snapshots
        self.signal_gen = FundingSignalGenerator(logger=self.logger)
        self.telegram = TelegramReporter()
        # Realized P&L carried in from previous sessions (read from CSV on startup)
        self.historical_pnl: float = historical_pnl
        
        # State
        self.last_scan_time: float = 0
        self.cycle_count: int = 0

        # Per-asset cooldown after an edge-decay stop.  Keyed by asset name, value is
        # the unix timestamp when the block was recorded.  Prevents same-cycle AND
        # cross-cycle re-entry on a thesis that was just shown to be invalid.
        self._edge_decay_blocked: Dict[str, float] = {}

        # Per-asset cooldown after a funding-stop or funding-reversal exit.
        # Prevents the loop where: funding moves against us â†’ stop fires â†’ stale
        # cached funding makes signal look valid â†’ position re-opened â†’ repeat.
        self._funding_stop_blocked: Dict[str, float] = {}

        # Per-asset cooldown after a pred stop (p5/p95). Prevents re-entering on
        # the same or barely-refreshed pred data when price hovered near the tail.
        self._pred_stop_blocked: Dict[str, float] = {}

        # ── Health / Failsafe tracking ─────────────────────────────────────────
        # Consecutive oracle fetch failures keyed by lowercase venue name.
        # Reset to 0 on the first successful fetch after a run of failures.
        self._oracle_failure_counts: Dict[str, int] = {}

        # Consecutive Boros SDK bridge failures (periodic health_check or execute).
        self._sdk_failure_count: int = 0

        # Current aggregate health state — drives open-position and new-scan gating.
        self._health_status: HealthStatus = HealthStatus.HEALTHY

        # Unix timestamp when the oracle-failure escalation timer was started.
        # None means no active escalation toward wind-down.
        self._wind_down_triggered_at: Optional[float] = None

        # Rate-limit health-change Telegram alerts (avoid alert flooding).
        self._last_health_alert_ts: float = 0.0

        # Market data cache — avoids hitting the SDK bridge on every 5-min scan
        # cycle. Key: asset name. Value: (markets_list, fetch_timestamp).
        self._markets_cache: Dict[str, tuple] = {}

        # On-chain PNL cache — avoids hammering Boros REST API every cycle.
        # Key: numeric_market_id. Value: (pnl_usd, fetch_timestamp).
        # PNL refreshes at most every 60s (positions settle hourly anyway).
        self._onchain_pnl_cache: Dict[int, Tuple[float, float]] = {}
        self._ONCHAIN_PNL_CACHE_TTL: float = 60.0  # seconds

        # Send startup notification
        if TELEGRAM_NOTIFICATIONS:
            self.telegram.send_startup_report(capital, TRADABLE_ASSETS)

        # Check SDK bridge at startup
        if not self.boros.health_check():
            print("[VolRegimeTrader] WARNING: Boros SDK bridge not available")
            print("[VolRegimeTrader] Start the bridge: cd boros_trader/sdk && npm start")
            self._sdk_failure_count = 1
    
    def run_cycle(self) -> List[TradeExecution]:
        """
        Run one trading cycle with full risk management, logging, and health gating.

        Health gate (evaluated first every cycle):
          WIND_DOWN     -> close all positions immediately; skip all other steps
          SDK_FAILED    -> manage existing positions (paper); no new opens
          ORACLE_FAILED -> manage existing positions; no new opens on affected assets
          DEGRADED      -> manage existing positions; no new opens (Synth data stale)
          HEALTHY       -> full normal operation
        """
        if not VOL_REGIME_ENABLED:
            return []

        self.cycle_count += 1
        executions: List[TradeExecution] = []

        # Step 0: Health assessment
        health = self._assess_health()
        if health == HealthStatus.WIND_DOWN:
            return self._run_wind_down_cycle()

        # Step 1: Log portfolio state
        self._log_portfolio_state()

        # Step 2: Fetch and log current funding rates
        self._fetch_and_log_funding_rates()

        # Step 3: Manage existing positions (stop losses, flips)
        manage_execs, edge_decay_this_cycle = self._manage_positions()
        executions.extend(manage_execs)

        # Step 4: Periodic SDK bridge health probe (every 5 cycles)
        if self.cycle_count % 5 == 0:
            if self.boros.health_check():
                if self._sdk_failure_count > 0:
                    print(f"[Health] SDK bridge recovered "
                          f"(was {self._sdk_failure_count} consecutive failures)")
                self._sdk_failure_count = 0
            else:
                self._sdk_failure_count += 1
                print(f"[Health] SDK bridge check failed "
                      f"(count={self._sdk_failure_count}/{SDK_MAX_FAILURES})")
                self._send_health_alert(
                    f"[SDK BRIDGE] Health check failed "
                    f"({self._sdk_failure_count}/{SDK_MAX_FAILURES} consecutive). "
                    f"{'New opens paused.' if self._sdk_failure_count >= SDK_MAX_FAILURES else 'Monitoring...'}"
                )

        # Step 5: Scan for new opportunities (HEALTHY only)
        if health == HealthStatus.HEALTHY:
            executions.extend(
                self._scan_for_opportunities(exclude_assets=edge_decay_this_cycle)
            )
        else:
            print(f"[Health] New-position scan PAUSED — system status: {health.value}")

        # Step 5.5: Periodic on-chain reconciliation + PNL check (every 10 cycles)
        if not DRY_RUN and self.cycle_count % 10 == 0:
            self._periodic_reconciliation()

        # Step 6: Send Telegram status report
        if TELEGRAM_NOTIFICATIONS and self.telegram.should_send_report():
            status = self.get_status()
            self.telegram.send_status_report(status)

        # Step 7: Persist state after any trade this cycle
        if executions:
            self.save_state()

        # Step 8: Write summary every 10 cycles
        if self.cycle_count % 10 == 0:
            self._write_summary()

        return executions

    def _get_current_fundings(self) -> dict:
        """Fetch current annualized funding rates for all open positions (for P&L).

        Uses the venue-specific rate for each position so that unrealised P&L and
        portfolio snapshots reflect the actual oracle the Boros market settles against.
        """
        fundings = {}
        for asset, position in list(self.risk_manager.open_positions.items()):
            venue = position.venue or "Hyperliquid"
            rate = self._get_venue_funding(asset, venue)
            if rate is not None:
                fundings[asset] = rate
        return fundings

    def _log_portfolio_state(self):
        """Log current portfolio state with live unrealized P&L."""
        current_fundings = self._get_current_fundings()
        portfolio = self.risk_manager.get_portfolio_state(current_fundings)
        synth_stats = self.signal_gen.get_synth_stats()

        per_pos = portfolio.get('per_position_pnl', {})
        per_pos_json = json.dumps(
            {k: round(v, 4) for k, v in per_pos.items()}
        ) if per_pos else None
        
        snapshot = PortfolioSnapshot(
            timestamp=time.time(),
            total_capital=portfolio['total_capital'],
            total_exposure_usd=portfolio['total_exposure_usd'],
            exposure_pct=portfolio['exposure_pct'],
            open_positions=portfolio['open_positions'],
            unrealized_pnl=portfolio['unrealized_pnl'],
            synth_calls_today=synth_stats['calls_today'],
            per_position_pnl=per_pos_json,
        )
        
        self.logger.log_portfolio(snapshot)
    
    def _fetch_and_log_funding_rates(self):
        """Fetch current funding rates and log them"""
        for asset in TRADABLE_ASSETS:
            rates = self.funding_fetcher.get_all_funding_rates(asset)
            for rate in rates:
                funding_log = FundingRateLog(
                    timestamp=time.time(),
                    asset=asset,
                    venue=rate.venue,
                    funding_rate_1h=rate.funding_rate_1h,
                    funding_rate_annualized=rate.funding_rate_annualized,
                    direction=rate.direction
                )
                self.logger.log_funding_rate(funding_log)
    
    def _edge_decay_cooldown_remaining(self, asset: str) -> float:
        """Return hours remaining on edge-decay cooldown for asset (0 = not blocked)."""
        blocked_at = self._edge_decay_blocked.get(asset)
        if blocked_at is None:
            return 0.0
        cooldown_sec = EDGE_DECAY_COOLDOWN_HOURS * 3600
        elapsed = time.time() - blocked_at
        remaining = (cooldown_sec - elapsed) / 3600
        if remaining <= 0:
            del self._edge_decay_blocked[asset]
            return 0.0
        return remaining

    def _funding_stop_cooldown_remaining(self, asset: str) -> float:
        """Return hours remaining on funding-stop cooldown for asset (0 = not blocked)."""
        blocked_at = self._funding_stop_blocked.get(asset)
        if blocked_at is None:
            return 0.0
        cooldown_sec = FUNDING_STOP_COOLDOWN_HOURS * 3600
        elapsed = time.time() - blocked_at
        remaining = (cooldown_sec - elapsed) / 3600
        if remaining <= 0:
            del self._funding_stop_blocked[asset]
            return 0.0
        return remaining

    def _pred_stop_cooldown_remaining(self, asset: str) -> float:
        """Return hours remaining on pred-stop cooldown for asset (0 = not blocked)."""
        blocked_at = self._pred_stop_blocked.get(asset)
        if blocked_at is None:
            return 0.0
        cooldown_sec = PRED_STOP_COOLDOWN_HOURS * 3600
        elapsed = time.time() - blocked_at
        remaining = (cooldown_sec - elapsed) / 3600
        if remaining <= 0:
            del self._pred_stop_blocked[asset]
            return 0.0
        return remaining

    def _manage_positions(self) -> Tuple[List[TradeExecution], Set[str]]:
        """Manage open positions - check stop losses and flips.

        Returns (executions, blocked_this_cycle).
        blocked_this_cycle: assets whose position was closed this cycle by edge-decay
        OR a funding stop/reversal.  The caller passes this set to _scan_for_opportunities
        as exclude_assets so these cannot re-open in the SAME cycle.
        Cross-cycle blocking is handled by the cooldown dicts.
        """
        executions = []
        reentry_candidates: List[str] = []
        edge_decay_this_cycle: Set[str] = set()
        funding_stop_this_cycle: Set[str] = set()
        pred_stop_this_cycle: Set[str] = set()

        # --- WS velocity rapid exit check (runs before normal stop cascade) ---
        velocity_exits = self._check_velocity_exits()
        executions.extend(velocity_exits)

        for asset in list(self.risk_manager.open_positions.keys()):
            position = self.risk_manager.get_position(asset)
            if not position:
                continue

            # Use the venue-specific rate — each Boros market settles against ONE
            # exchange's oracle (always Hyperliquid for our YU-HL markets).
            # A cross-venue average would dilute the signal with OKX/Bybit rates
            # that are irrelevant to the on-chain settlement.
            venue = position.venue or "Hyperliquid"
            current_funding = self._get_venue_funding(asset, venue)
            if current_funding is None:
                continue

            # Check for position flip first
            if POSITION_FLIP_ENABLED:
                flip_execution = self._check_flip(asset, position, current_funding)
                if flip_execution:
                    executions.append(flip_execution)
                    continue  # Skip stop loss check if we flipped

            # Check stop losses
            stop_execution = self._check_stop_loss(asset, position, current_funding)
            if stop_execution:
                executions.append(stop_execution)
                # Re-entry only makes sense after a FUNDING or TIME stop â€” not after an
                # edge-decay stop, which means the trade thesis was wrong from the start.
                # Re-entering after edge decay just burns opening fees in a loop.
                is_edge_decay_stop = (
                    stop_execution.exit_reason
                    and "edge decay" in stop_execution.exit_reason.lower()
                )
                if is_edge_decay_stop:
                    # Record cooldown so the scanner skips this asset for the next hour.
                    self._edge_decay_blocked[asset] = time.time()
                    edge_decay_this_cycle.add(asset)
                    print(f"[EdgeDecay] {asset}: cooldown started - "
                          f"no re-entry for {EDGE_DECAY_COOLDOWN_HOURS:.1f}h")
                else:
                    # Check for funding-stop / reversal exit â€” live funding moved against us.
                    # Record a shorter cooldown so we don't immediately re-enter with stale
                    # cached data that would fire the same stop on the very next cycle.
                    exit_reason_lower = (stop_execution.exit_reason or "").lower()
                    is_funding_stop = (
                        "funding stop" in exit_reason_lower
                        or "funding reversal" in exit_reason_lower
                    )
                    if is_funding_stop:
                        self._funding_stop_blocked[asset] = time.time()
                        funding_stop_this_cycle.add(asset)
                        print(f"[FundingStop] {asset}: cooldown started - "
                              f"no re-entry for {FUNDING_STOP_COOLDOWN_HOURS * 60:.0f}min (same-cycle + cross-cycle)")
                    else:
                        # Check for pred stop — block re-entry to avoid same-data whipsaw
                        exit_reason_lower = (stop_execution.exit_reason or "").lower()
                        if "pred stop" in exit_reason_lower:
                            self._pred_stop_blocked[asset] = time.time()
                            pred_stop_this_cycle.add(asset)
                            print(f"[PredStop] {asset}: cooldown started - "
                                  f"no re-entry for {PRED_STOP_COOLDOWN_HOURS:.1f}h")

                if (FLIP_REENTRY_ENABLED
                        and stop_execution.trade_type == "CLOSE"
                        and position.side == "LONG"
                        and position.entry_signal in ("long_yu", "liquidation_catalyst")):
                    reentry_candidates.append(asset)

        # Same-cycle re-entry: re-scan just for assets that were freed above.
        # Funding-stop and pred-stop assets are excluded even from re-entry.
        for asset in reentry_candidates:
            if asset in funding_stop_this_cycle or asset in pred_stop_this_cycle:
                print(f"[ReEntry] {asset}: skipped - funding/pred-stop block active this cycle")
                continue
            print(f"[ReEntry] {asset}: flip/liq LONG stopped out - scanning for re-entry this cycle")
            reentry_executions = self._scan_for_opportunities(assets_override=[asset])
            if reentry_executions:
                print(f"[ReEntry] {asset}: re-entered successfully")
                executions.extend(reentry_executions)
            else:
                print(f"[ReEntry] {asset}: no valid re-entry signal this cycle")

        # Merge both block sets for the caller â€” _scan_for_opportunities uses this
        # as exclude_assets so neither edge-decay NOR funding-stop assets can re-open
        # in the same cycle they were closed.
        blocked_this_cycle = edge_decay_this_cycle | funding_stop_this_cycle | pred_stop_this_cycle
        return executions, blocked_this_cycle
    
    def _check_velocity_exits(self) -> List[TradeExecution]:
        """Check WS velocity alerts against open positions — close if adverse move exceeds threshold.

        Runs at the top of _manage_positions() before the normal stop-loss cascade.
        Only fires for assets where we hold a position AND the price move is adverse.
        """
        executions: List[TradeExecution] = []
        ws_client = get_hl_ws_client()
        if not ws_client or not ws_client.is_connected():
            return executions

        alerts = ws_client.consume_velocity_alerts()
        if not alerts:
            return executions

        for alert in alerts:
            position = self.risk_manager.get_position(alert.asset)
            if not position:
                continue  # velocity on an asset we don't hold — ignore

            # Determine if the move is adverse to our position
            # LONG YU profits when funding rises (price up is generally neutral/good)
            # SHORT YU profits when funding drops (price down is generally neutral/good)
            # But for mark-to-market risk:
            #   - A sharp price move in either direction during carry = vol risk
            #   - Use absolute pct_change vs threshold
            is_carry = position.entry_signal in ("short_yu", "long_yu_carry")
            threshold = WS_VELOCITY_EXIT_PCT_CARRY if is_carry else WS_VELOCITY_EXIT_PCT_DIRECTIONAL

            abs_move = abs(alert.pct_change)
            if abs_move < threshold:
                continue

            # Get current mark price for P&L approximation
            mark_px = alert.mark_px
            venue = position.venue or "Hyperliquid"
            current_funding = self._get_venue_funding(alert.asset, venue)
            if current_funding is None:
                current_funding = position.entry_funding

            pnl, pnl_source = self._get_position_pnl(position, current_funding)
            reason = (
                f"Velocity exit: {alert.direction} {abs_move:.2f}% in {alert.asset} "
                f"(mark=${mark_px:,.2f}, threshold={threshold}%, "
                f"signal={position.entry_signal})"
            )
            print(f"[VELOCITY] {alert.asset}: {reason} (pnl={pnl:+.2f} [{pnl_source}])")

            if DRY_RUN:
                closed = self.risk_manager.close_position(alert.asset, pnl)
                self._log_trade(
                    alert.asset, "CLOSE", position.side, position.size_usd,
                    position.entry_funding, position.predicted_funding,
                    position.entry_fixed_rate, current_funding, pnl,
                    reason, position.hold_duration_hours,
                    venue=position.venue, market_id=position.market_id,
                    notional_usd=position.notional_usd,
                    maturity_days=position.maturity_days,
                )
                execution = TradeExecution(
                    success=True, trade_type="CLOSE", asset=alert.asset,
                    side=position.side, size=position.size_usd,
                    pnl=pnl, exit_reason=reason,
                )
                if TELEGRAM_NOTIFICATIONS:
                    self.telegram.buffer_trade_event(execution)
                executions.append(execution)
            else:
                # Live execution — close on-chain via SDK bridge
                if not position.boros_position_id:
                    # Ghost position — check if actually on-chain
                    if position.numeric_market_id and not self.boros.verify_position_closed(position.numeric_market_id):
                        print(f"[VELOCITY] {alert.asset}: no boros_position_id but on-chain -- manual close needed")
                        executions.append(TradeExecution(
                            success=False, trade_type="CLOSE", asset=alert.asset,
                            error="no boros_position_id but position on-chain"
                        ))
                        continue
                    # Not on-chain — clean up ghost
                    print(f"[VELOCITY] {alert.asset}: ghost position (no SDK ID, not on-chain) -- removing")
                    self.risk_manager.close_position(alert.asset, pnl)
                    executions.append(TradeExecution(
                        success=True, trade_type="CLOSE", asset=alert.asset,
                        side=position.side, size=position.size_usd,
                        pnl=pnl, exit_reason=f"{reason} (ghost cleanup)"
                    ))
                    continue
                try:
                    result = self.boros.close_position(
                        position_id=position.boros_position_id,
                        numeric_market_id=position.numeric_market_id or None,
                        market_acc=position.market_acc or None,
                        side=position.side,
                    )
                    pnl_live = result.get('pnl', pnl)
                    self.risk_manager.close_position(alert.asset, pnl_live)
                    self._log_trade(
                        alert.asset, "CLOSE", position.side, position.size_usd,
                        position.entry_funding, position.predicted_funding,
                        position.entry_fixed_rate, current_funding, pnl_live,
                        reason, position.hold_duration_hours,
                        venue=position.venue, market_id=position.market_id,
                        notional_usd=position.notional_usd,
                        maturity_days=position.maturity_days,
                    )
                    execution = TradeExecution(
                        success=True, trade_type="CLOSE", asset=alert.asset,
                        side=position.side, size=position.size_usd,
                        pnl=pnl_live, exit_reason=reason,
                    )
                    if TELEGRAM_NOTIFICATIONS:
                        self.telegram.buffer_trade_event(execution)
                    executions.append(execution)
                except Exception as e:
                    print(f"[VELOCITY] {alert.asset}: live close failed: {e}")
                    print(f"[WARN] {alert.asset}: keeping position in tracker -- will retry next cycle")
                    executions.append(TradeExecution(
                        success=False, trade_type="CLOSE", asset=alert.asset, error=str(e)
                    ))

        return executions

    def _check_flip(self, asset: str, position: Position,
                    current_funding: float) -> Optional[TradeExecution]:
        """Check if position should be flipped"""
        if not position.can_flip:
            return None
        
        # Generate current signal
        markets = self._get_markets_for_asset(asset)
        if not markets:
            return None
        
        market = markets[0]
        signal = self.signal_gen.generate_signal(
            asset=asset,
            boros_fixed_rate=market.fixed_rate,
            current_funding=current_funding,
            mode="active"
        )
        
        # Log the signal
        self._log_signal(signal)
        
        # Check risk assessment
        risk = self.risk_manager.assess_signal(signal, position)
        
        if risk.flip_recommended:
            # Execute flip
            new_side = "LONG" if signal.signal_type in (SignalType.LONG_YU, SignalType.LONG_YU_CARRY) else "SHORT"
            
            print(f"[FLIP] {asset}: {position.side} -> {new_side}")
            print(f"[FLIP] Reason: {risk.flip_reason}")
            
            if DRY_RUN:
                pnl, pnl_source = self._get_position_pnl(position, current_funding)

                # Flip position â€” preserve venue and market_id; pass maturity for notional
                self.risk_manager.flip_position(
                    asset=asset,
                    new_side=new_side,
                    new_size=risk.position_size_usd,
                    entry_funding=current_funding,
                    entry_fixed_rate=market.fixed_rate,
                    predicted_funding=signal.predicted_funding_apr,
                    signal_type=signal.signal_type.value,
                    venue=market.venue,
                    market_id=market.market_id,
                    maturity_days=market.maturity_days,
                )
                
                # Retrieve the new position for its notional
                new_pos = self.risk_manager.get_position(asset)
                # Log the flip with full notional accounting
                self._log_trade(asset, "FLIP", new_side, risk.position_size_usd,
                              position.entry_funding, signal.predicted_funding_apr,
                              market.fixed_rate, current_funding, pnl,
                              f"Signal flipped: {risk.flip_reason}",
                              position.hold_duration_hours,
                              venue=market.venue, market_id=market.market_id,
                              notional_usd=new_pos.notional_usd if new_pos else 0.0,
                              maturity_days=new_pos.maturity_days if new_pos else 0)
                
                return TradeExecution(
                    success=True,
                    trade_type="FLIP",
                    asset=asset,
                    side=new_side,
                    size=risk.position_size_usd,
                    pnl=pnl,
                    exit_reason=f"Signal flipped: {risk.flip_reason}"
                )
            else:
                # Live execution — close old position, open new one
                if not position.boros_position_id:
                    # Ghost position — verify on-chain state before deciding
                    if position.numeric_market_id:
                        still_open = not self.boros.verify_position_closed(position.numeric_market_id)
                        if still_open:
                            print(f"[FLIP] {asset}: no boros_position_id but position IS on-chain -- cannot flip")
                            return TradeExecution(
                                success=False, trade_type="FLIP", asset=asset,
                                error="no boros_position_id but position on-chain"
                            )
                    # Ghost — remove from tracker so flip can proceed as fresh open
                    print(f"[FLIP] {asset}: no boros_position_id and not on-chain -- clearing ghost, opening fresh")
                    self.risk_manager.close_position(asset, 0.0)

                pnl, pnl_source = self._get_position_pnl(position, current_funding)

                # Step 1: Close old position
                try:
                    close_result = self.boros.close_position(
                        position_id=position.boros_position_id,
                        numeric_market_id=position.numeric_market_id or None,
                        market_acc=position.market_acc or None,
                        side=position.side,
                    )
                    pnl_live = close_result.get('pnl', pnl)

                    # Verify close succeeded on-chain before proceeding with flip
                    if position.numeric_market_id:
                        confirmed = self.boros.verify_position_closed(position.numeric_market_id)
                        if not confirmed:
                            print(f"[FLIP] {asset}: close returned ok but position still on-chain -- aborting flip")
                            return TradeExecution(
                                success=False, trade_type="FLIP", asset=asset,
                                error="close returned ok but position still on-chain"
                            )

                    print(f"[FLIP] {asset}: old {position.side} closed (PnL: ${pnl_live:+.2f})")
                except Exception as e:
                    print(f"[FLIP] {asset}: close failed: {e}")
                    print(f"[WARN] {asset}: keeping position in tracker -- will retry next cycle")
                    return TradeExecution(
                        success=False, trade_type="FLIP", asset=asset, error=f"close failed: {e}"
                    )

                # Step 2: Open new position in opposite direction
                try:
                    boros_pos = self.boros.open_position(
                        market_id=market.market_id,
                        side=new_side,
                        size=risk.position_size_usd,
                        collateral=risk.position_size_usd,
                        implied_apr=market.fixed_rate,
                        maturity_days=market.maturity_days,
                        leverage=BOROS_LEVERAGE_BY_ASSET.get(asset, BOROS_DEFAULT_LEVERAGE),
                        numeric_market_id=market.numeric_market_id,
                        market_acc=getattr(market, 'market_acc', None),
                    )
                    # Both succeeded — flip in risk manager
                    self.risk_manager.flip_position(
                        asset=asset,
                        new_side=new_side,
                        new_size=risk.position_size_usd,
                        entry_funding=current_funding,
                        entry_fixed_rate=market.fixed_rate,
                        predicted_funding=signal.predicted_funding_apr,
                        signal_type=signal.signal_type.value,
                        venue=market.venue,
                        market_id=market.market_id,
                        maturity_days=market.maturity_days,
                    )
                    # Store SDK identifiers on new position
                    new_pos = self.risk_manager.get_position(asset)
                    if new_pos:
                        new_pos.boros_position_id = boros_pos.position_id
                        new_pos.numeric_market_id = market.numeric_market_id
                        new_pos.market_acc = getattr(market, 'market_acc', '')

                    self._log_trade(asset, "FLIP", new_side, risk.position_size_usd,
                                    position.entry_funding, signal.predicted_funding_apr,
                                    market.fixed_rate, current_funding, pnl_live,
                                    f"Signal flipped: {risk.flip_reason}",
                                    position.hold_duration_hours,
                                    venue=market.venue, market_id=market.market_id,
                                    notional_usd=new_pos.notional_usd if new_pos else 0.0,
                                    maturity_days=new_pos.maturity_days if new_pos else 0)

                    execution = TradeExecution(
                        success=True, trade_type="FLIP", asset=asset,
                        side=new_side, size=risk.position_size_usd,
                        pnl=pnl_live, exit_reason=f"Signal flipped: {risk.flip_reason}"
                    )
                    if TELEGRAM_NOTIFICATIONS:
                        self.telegram.buffer_trade_event(execution)
                    return execution

                except Exception as e:
                    # Close succeeded but open failed — position is gone on-chain
                    print(f"[FLIP] {asset}: open new {new_side} failed: {e}")
                    print(f"[WARN] {asset}: old position closed on-chain but new open failed -- closing in tracker")
                    self.risk_manager.close_position(asset, pnl_live)
                    return TradeExecution(
                        success=False, trade_type="FLIP", asset=asset,
                        error=f"open failed after close: {e}"
                    )

        return None
    
    def _check_stop_loss(self, asset: str, position: Position,
                        current_funding: float) -> Optional[TradeExecution]:
        """Check if position should be closed due to stop loss"""

        # Calculate current edge using the ENTRY fixed rate (the rate we locked in),
        # not the live Boros markApr which can drift after position open.
        # This prevents false edge-decay stops when the market APR moves but our
        # locked-in carry is still positive.
        entry_fixed = position.entry_fixed_rate
        if position.side == "LONG":
            current_edge_bps = (current_funding - entry_fixed) * 10000
        else:
            current_edge_bps = (entry_fixed - current_funding) * 10000
        
        # Pred bounds (p5, p95, current_price) for Synth dynamic stop — prefer 1h when active
        pred_bounds = self.signal_gen.get_prediction_bounds(asset, prefer_high=True)

        # Calculate P&L FIRST so it can be passed to both stop-loss and take-profit checks
        # Prefer on-chain PNL (includes Trade PNL component) with simulated fallback
        current_pnl, pnl_source = self._get_position_pnl(position, current_funding)

        # Check stop loss conditions (now with P&L for absolute loss stop)
        should_close, reason = self.risk_manager.check_stop_loss(
            position, current_funding, current_edge_bps,
            pred_bounds=pred_bounds, current_pnl_usd=current_pnl,
        )

        # Also check take profit (pass live unrealized P&L and liq data for defense)
        if not should_close:

            # Fetch the adverse liquidation probability for this position's direction:
            # SHORT YU is hurt by short squeezes → look at short-liq prob
            # LONG YU is hurt by long cascades → look at long-liq prob
            liq_max_adverse = 0.0
            synth_snap = self.signal_gen.get_latest_synth_snapshot(asset)
            if synth_snap:
                if position.side == "SHORT":
                    liq_max_adverse = synth_snap.get('liq_max_short_prob', 0.0)
                else:
                    liq_max_adverse = synth_snap.get('liq_max_long_prob', 0.0)

            should_close, reason = self.risk_manager.check_take_profit(
                position, current_funding,
                current_pnl_usd=current_pnl,
                liq_max_adverse_prob=liq_max_adverse,
            )
        
        if should_close:
            print(f"[STOP] {asset}: {position.side} YU - {reason} (pnl={current_pnl:+.2f} [{pnl_source}])")

            # Reuse the already-computed PNL (on-chain or simulated)
            pnl = current_pnl
            
            if DRY_RUN:
                # Close position
                closed_position = self.risk_manager.close_position(asset, pnl)
                
                # Log the close with full notional accounting
                self._log_trade(asset, "CLOSE", position.side, position.size_usd,
                              position.entry_funding, position.predicted_funding,
                              position.entry_fixed_rate, current_funding, pnl,
                              reason, position.hold_duration_hours,
                              venue=position.venue, market_id=position.market_id,
                              notional_usd=position.notional_usd,
                              maturity_days=position.maturity_days)
                
                execution = TradeExecution(
                    success=True,
                    trade_type="CLOSE",
                    asset=asset,
                    side=position.side,
                    size=position.size_usd,
                    pnl=pnl,
                    exit_reason=reason
                )
                
                if TELEGRAM_NOTIFICATIONS:
                    self.telegram.buffer_trade_event(execution)

                return execution
            else:
                # Live execution — call SDK bridge to close on-chain
                if not position.boros_position_id:
                    # Ghost position — has no SDK ID so it was never confirmed on-chain.
                    # Verify it's really not on-chain before removing from tracker.
                    if position.numeric_market_id:
                        still_open = not self.boros.verify_position_closed(position.numeric_market_id)
                        if still_open:
                            print(f"[CLOSE] {asset}: no boros_position_id but position IS on-chain "
                                  f"(market {position.numeric_market_id}) -- manual close required")
                            if TELEGRAM_NOTIFICATIONS:
                                self.telegram.send_message(
                                    f"STUCK POSITION: {asset} has no SDK ID but is still on-chain. "
                                    f"Manual close required on Boros UI."
                                )
                            return TradeExecution(
                                success=False, trade_type="CLOSE", asset=asset,
                                error="no boros_position_id but position visible on-chain"
                            )
                    # Not on-chain (or no market ID to check) — safe to remove ghost
                    print(f"[CLOSE] {asset}: no boros_position_id and not on-chain -- removing ghost position")
                    self.risk_manager.close_position(asset, pnl)
                    self._log_trade(asset, "CLOSE", position.side, position.size_usd,
                                    position.entry_funding, position.predicted_funding,
                                    position.entry_fixed_rate, current_funding, pnl,
                                    f"{reason} (ghost cleanup)", position.hold_duration_hours,
                                    venue=position.venue, market_id=position.market_id,
                                    notional_usd=position.notional_usd,
                                    maturity_days=position.maturity_days)
                    return TradeExecution(
                        success=True, trade_type="CLOSE", asset=asset,
                        side=position.side, size=position.size_usd,
                        pnl=pnl, exit_reason=f"{reason} (ghost cleanup)"
                    )
                try:
                    result = self.boros.close_position(
                        position_id=position.boros_position_id,
                        numeric_market_id=position.numeric_market_id or None,
                        market_acc=position.market_acc or None,
                        side=position.side,
                    )
                    pnl_live = result.get('pnl', pnl)

                    # Verify position is actually gone on-chain
                    if position.numeric_market_id:
                        confirmed = self.boros.verify_position_closed(position.numeric_market_id)
                        if not confirmed:
                            print(f"[CLOSE] {asset}: WARNING -- position still visible on-chain after close call")
                            if TELEGRAM_NOTIFICATIONS:
                                self.telegram.send_message(
                                    f"WARNING: {asset} close returned success but position "
                                    f"still visible on-chain. Will retry next cycle."
                                )
                            return TradeExecution(
                                success=False, trade_type="CLOSE", asset=asset,
                                error="close returned ok but position still on-chain"
                            )

                    # PnL sanity check: compare bridge vs simulated
                    if abs(pnl_live - pnl) > 0 and pnl != 0:
                        div_pct = abs(pnl_live - pnl) / max(abs(pnl), 0.01) * 100
                        if div_pct > 20:
                            print(f"[CLOSE] {asset}: PnL divergence {div_pct:.0f}% "
                                  f"(bridge=${pnl_live:+.2f} vs sim=${pnl:+.2f}) -- using bridge value")
                            if TELEGRAM_NOTIFICATIONS:
                                self.telegram.send_message(
                                    f"PnL DIVERGENCE on {asset} close: "
                                    f"bridge=${pnl_live:+.2f} vs sim=${pnl:+.2f} ({div_pct:.0f}%)"
                                )

                    closed_position = self.risk_manager.close_position(asset, pnl_live)
                    self._log_trade(asset, "CLOSE", position.side, position.size_usd,
                                    position.entry_funding, position.predicted_funding,
                                    position.entry_fixed_rate, current_funding, pnl_live,
                                    reason, position.hold_duration_hours,
                                    venue=position.venue, market_id=position.market_id,
                                    notional_usd=position.notional_usd,
                                    maturity_days=position.maturity_days)
                    execution = TradeExecution(
                        success=True, trade_type="CLOSE", asset=asset,
                        side=position.side, size=position.size_usd,
                        pnl=pnl_live, exit_reason=reason
                    )
                    if TELEGRAM_NOTIFICATIONS:
                        self.telegram.buffer_trade_event(execution)
                    return execution
                except Exception as e:
                    print(f"[CLOSE] {asset}: live close failed: {e}")
                    print(f"[WARN] {asset}: keeping position in tracker -- will retry next cycle")
                    return TradeExecution(
                        success=False, trade_type="CLOSE", asset=asset, error=str(e)
                    )

        return None
    
    def _refresh_live_market_apr(self, markets: List[BorosMarket]) -> None:
        """Refresh each market's fixed_rate with the live implied APR from the SDK.

        In live mode, getMarketData() returns the real-time order-book mid (impliedApr)
        which is what you actually transact at â€” more accurate than the cached markApr
        returned by getMarkets(). In mock mode the server returns the mock fixedRate
        unchanged, so this is a no-op in paper-trading.
        Also logs if a market should be skipped due to an excessively wide bid/ask spread.
        """
        for market in markets:
            if not market.numeric_market_id:
                continue
            live = self.boros.get_market_data(market.numeric_market_id)
            if not live:
                continue

            # Use impliedApr (live order-book mid) over markApr (TWAP) when available
            implied = live.get('impliedApr') or live.get('markApr')
            if implied and implied > 0:
                old = market.fixed_rate
                market.fixed_rate = implied
                if abs(old - implied) > 0.001:  # Only log if meaningful difference
                    print(f"[Market] {market.market_id}: APR updated {old:.2%} -> {implied:.2%} (live)")

            # Check bid/ask spread â€” flag markets with excessive spread
            bid = live.get('bestBidApr')
            ask = live.get('bestAskApr')
            # Refresh floating rate (Boros oracle floatingApr = actual settlement reference)
            floating = live.get('floatingApr')
            if floating is not None:
                old_float = market.current_funding_rate
                market.current_funding_rate = floating
                if abs(old_float - floating) > 0.005:
                    print(f"[Market] {market.market_id}: floatingApr {old_float:.2%} -> {floating:.2%}")

            # Check bid/ask spread - flag markets with excessive spread
            if bid is not None and ask is not None:
                spread_bps = abs(ask - bid) * 10_000
                market._spread_bps = spread_bps
            else:
                market._spread_bps = 0  # no order book data = assume liquid (mock mode)

    def _scan_for_opportunities(
        self,
        assets_override: Optional[List[str]] = None,
        exclude_assets: Optional[Set[str]] = None,
    ) -> List[TradeExecution]:
        """Scan for new trading opportunities - one position per asset, per venue.

        assets_override: when provided, scan only these assets (used for same-cycle
        re-entry after a flip/liq stop-out). Otherwise scans all configured assets.
        exclude_assets: assets to skip entirely this call â€” set by _manage_positions
        when it closes a position due to edge-decay so the same-cycle main scan
        cannot immediately re-open it.  Cross-cycle blocking is handled by the
        per-asset cooldown in self._edge_decay_blocked.
        """
        executions = []

        # Daily drawdown circuit breaker
        if assets_override is None and self.risk_manager.is_daily_loss_limit_reached():
            print(f"[DailyLimit] Daily loss limit ({DAILY_MAX_LOSS_PCT}% of capital) reached "
                  f"today — no new opens until UTC midnight")
            return executions

        # Scan assets
        if assets_override is not None:
            assets_to_scan = assets_override
        else:
            assets_to_scan = [PRIMARY_ASSET] + [a for a in TRADABLE_ASSETS if a != PRIMARY_ASSET]

        for asset in assets_to_scan:
            # Same-cycle edge-decay block (passed from _manage_positions)
            if exclude_assets and asset in exclude_assets:
                print(f"[Scan] {asset}: skipped â€” edge-decay block (same cycle)")
                continue

            # Cross-cycle edge-decay cooldown
            cooldown_h = self._edge_decay_cooldown_remaining(asset)
            if cooldown_h > 0:
                print(f"[Scan] {asset}: skipped â€” edge-decay cooldown ({cooldown_h:.1f}h remaining)")
                continue

            # Cross-cycle funding-stop cooldown (live funding moved against us)
            fs_cooldown_h = self._funding_stop_cooldown_remaining(asset)
            if fs_cooldown_h > 0:
                print(f"[Scan] {asset}: skipped â€” funding-stop cooldown ({fs_cooldown_h * 60:.0f}min remaining)")
                continue


            # Cross-cycle pred-stop cooldown (price near p5/p95 tail)
            pred_cooldown_h = self._pred_stop_cooldown_remaining(asset)
            if pred_cooldown_h > 0:
                print(f"[Scan] {asset}: skipped - pred-stop cooldown ({pred_cooldown_h:.1f}h remaining)")
                continue

            # If a position is already open, check for a liquidation catalyst override
            if self.risk_manager.has_position(asset):
                if LIQUIDATION_HUNTER_ENABLED:
                    liq_exec = self._check_liq_override(asset)
                    if liq_exec:
                        executions.append(liq_exec)
                continue

            # Get markets for this asset (may have multiple venues)
            markets = self._get_markets_for_asset(asset)
            if not markets:
                continue

            # Refresh live implied APR and bid/ask spread from the SDK before scanning
            self._refresh_live_market_apr(markets)

            # Generate PER-VENUE signals (uses the freshly updated fixed_rate)
            signals = self.signal_gen.generate_signals_for_venues(
                asset=asset,
                boros_markets=markets,
                mode="scanning"
            )

            # Find the best valid signal across venues
            best_signal = None
            best_market = None
            best_score  = 0

            for signal in signals:
                self._log_signal(signal)

                print(f"[Scan] {asset} on {signal.venue}: {signal.signal_type.value}, "
                      f"conf={signal.confidence:.0%}, edge={signal.edge_bps:.0f}bps, "
                      f"regime={signal.vol_regime}")

                # Skip LIQUIDATION_CATALYST signals if the hunter is disabled
                if not LIQUIDATION_HUNTER_ENABLED and signal.signal_type == SignalType.LIQUIDATION_CATALYST:
                    print(f"[Scan] {asset}: Liq catalyst skipped (LIQUIDATION_HUNTER_ENABLED=False)")
                    continue

                if signal.is_valid:
                    score = signal.signal_strength
                    if score > best_score:
                        # Boros maturity routing:
                        #   vol-expansion / liquidation â†’ 7D (quick settlement)
                        #   carry / stable vol         â†’ 14D (collect more carry)
                        venue_markets = [m for m in markets if m.venue == signal.venue]
                        if not venue_markets:
                            continue
                        prefer = 7 if signal.vol_regime in ("expanding", "liquidation_catalyst") else 14
                        market = self._select_best_market(venue_markets, prefer_maturity=prefer, signal_type=signal.signal_type.value)

                        # Spread guard: skip markets with excessively wide bid/ask
                        spread_bps = getattr(market, '_spread_bps', 0)
                        if spread_bps > BOROS_MAX_ENTRY_SPREAD_BPS:
                            print(f"[Scan] {asset} {market.market_id}: spread {spread_bps:.0f}bps "
                                  f"> max {BOROS_MAX_ENTRY_SPREAD_BPS}bps â€” skipping")
                            continue

                        best_score  = score
                        best_signal = signal
                        best_market = market

            # Execute on the best venue
            if best_signal and best_market:
                # Pre-entry stale-data guard: verify that live funding hasn't already
                # moved past the would-be funding stop level.  The signal uses cached
                # funding data (up to 5 min old); if funding moved between the cache
                # refresh and now, the stop would fire immediately on the first management
                # check, re-opening the same loop the funding-stop cooldown is designed
                # to prevent on the NEXT cycle.
                #
                # IMPORTANT: use the VENUE-SPECIFIC rate, not a cross-venue average.
                # Each Boros YU market settles against exactly one exchange's oracle
                # (e.g. the ETH-HL-14 market settles against Hyperliquid, not OKX).
                # Averaging in OKX/Bybit rates would make the guard compare apples to
                # oranges and incorrectly block valid HL-market entries.
                signal_venue = best_signal.venue or "Hyperliquid"
                live_funding = self._get_venue_funding(asset, signal_venue, force_refresh=True)
                if live_funding is not None:
                    sig_funding = best_signal.current_funding_apr
                    sig_pred    = best_signal.predicted_funding_apr
                    _pre_entry_blocked = False

                    if best_signal.signal_type.value in ("short_yu",):
                        # --- Funding-stop check (applies when funding expected to drop) ---
                        if sig_pred < sig_funding:
                            predicted_move = sig_funding - sig_pred
                            would_be_stop = sig_funding + predicted_move * STOP_LOSS_FUNDING_PCT
                            if live_funding >= would_be_stop:
                                _pre_entry_blocked = True
                                print(
                                    f"[Scan] {asset}: pre-entry guard blocked (funding-stop) â€” "
                                    f"live {live_funding:.2%} >= would-be stop {would_be_stop:.2%} "
                                    f"(cached {sig_funding:.2%})"
                                )

                        # --- Funding-reversal check (mirrors risk_manager SHORT reversal logic) ---
                        # Risk manager fires: current > entry Ã- 1.3 (positive entry)
                        #                or: current > max(abs(entry) Ã- 0.5, 1%) (negative entry)
                        # Check both here so we don't enter a position that would be
                        # immediately stopped by the reversal guard on the very next cycle.
                        if not _pre_entry_blocked:
                            if sig_funding >= 0:
                                reversal_level = sig_funding * 1.3
                            else:
                                reversal_level = max(abs(sig_funding) * 0.5, 0.01)
                            if live_funding > reversal_level:
                                _pre_entry_blocked = True
                                print(
                                    f"[Scan] {asset}: pre-entry guard blocked (reversal) â€” "
                                    f"live {live_funding:.2%} > reversal level {reversal_level:.2%} "
                                    f"(cached entry {sig_funding:.2%})"
                                )

                    elif best_signal.signal_type.value in ("long_yu", "liquidation_catalyst"):
                        # --- Funding-stop check (applies when funding expected to rise) ---
                        if sig_pred > sig_funding:
                            predicted_move = sig_pred - sig_funding
                            would_be_stop = sig_funding - predicted_move * STOP_LOSS_FUNDING_PCT
                            if live_funding <= would_be_stop:
                                _pre_entry_blocked = True
                                print(
                                    f"[Scan] {asset}: pre-entry guard blocked (funding-stop) â€” "
                                    f"live {live_funding:.2%} <= would-be stop {would_be_stop:.2%} "
                                    f"(cached {sig_funding:.2%})"
                                )

                        # --- Funding-reversal check for LONG (funding drops 30% from entry) ---
                        if not _pre_entry_blocked and sig_funding >= 0:
                            reversal_level = sig_funding * 0.7
                            if live_funding < reversal_level:
                                _pre_entry_blocked = True
                                print(
                                    f"[Scan] {asset}: pre-entry guard blocked (reversal) â€” "
                                    f"live {live_funding:.2%} < reversal level {reversal_level:.2%} "
                                    f"(cached entry {sig_funding:.2%})"
                                )

                    if _pre_entry_blocked:
                        self._funding_stop_blocked[asset] = time.time()
                        continue

                risk = self.risk_manager.assess_signal(best_signal)

                if risk.can_trade:
                    execution = self._open_position(asset, best_signal, best_market, risk)
                    executions.append(execution)
                    break  # One position per cycle
                else:
                    print(f"[Risk] {asset}: Cannot trade - {risk.reasoning}")
        
        return executions

    def _check_liq_override(self, asset: str) -> Optional[TradeExecution]:
        """Check if a high-confidence liquidation cascade warrants closing the current
        position and entering a liq-catalyst YU trade on the 7D market.

        This fires even when a carry or vol-regime position is already open. It uses the
        signal generator in 'active' mode (which always fetches fresh liq data) and only
        acts if:
          - LIQUIDATION_HUNTER_ENABLED is True
          - A LIQUIDATION_CATALYST signal is valid (confidence >= LIQUIDATION_PROB_THRESHOLD)
          - The selected 7D market has an acceptable bid/ask spread
        """
        position = self.risk_manager.get_position(asset)
        if not position:
            return None

        markets = self._get_markets_for_asset(asset)
        if not markets:
            return None

        # Refresh live APRs so the signal uses the most recent fixed rate
        self._refresh_live_market_apr(markets)

        # Generate fresh signals in 'active' mode to force a liquidation data check
        signals = self.signal_gen.generate_signals_for_venues(
            asset=asset,
            boros_markets=markets,
            mode="active",
        )

        for signal in signals:
            if signal.signal_type != SignalType.LIQUIDATION_CATALYST:
                continue
            if signal.confidence < LIQUIDATION_PROB_THRESHOLD:
                continue
            if not signal.is_valid:
                continue

            # Found a valid liq catalyst â€” select the 7D market for fast settlement
            venue_markets = [m for m in markets if m.venue == signal.venue]
            if not venue_markets:
                venue_markets = markets
            target_market = self._select_best_market(venue_markets, prefer_maturity=7, signal_type=signal.signal_type.value)

            # Spread guard
            spread_bps = getattr(target_market, '_spread_bps', 0)
            if spread_bps > BOROS_MAX_ENTRY_SPREAD_BPS:
                print(f"[LiqHunter] {asset}: spread {spread_bps:.0f}bps too wide â€” not overriding")
                return None

            print(f"[LiqHunter] {asset}: Liq cascade detected (conf={signal.confidence:.0%}) "
                  f"â€” overriding {position.side} position")

            pnl, pnl_source = self._get_position_pnl(position, signal.current_funding_apr)
            reason = f"Liq override: {signal.reasoning}"
            new_side = "LONG" if signal.signal_type in (SignalType.LONG_YU, SignalType.LONG_YU_CARRY) else "SHORT"

            if not DRY_RUN:
                # Live execution — close old position, open liq-catalyst
                if not position.boros_position_id:
                    if position.numeric_market_id and not self.boros.verify_position_closed(position.numeric_market_id):
                        print(f"[LiqHunter] {asset}: no boros_position_id but on-chain -- manual close needed")
                        return TradeExecution(
                            success=False, trade_type="LIQ_OVERRIDE", asset=asset,
                            error="no boros_position_id but position on-chain"
                        )
                    print(f"[LiqHunter] {asset}: ghost position -- clearing for liq override")
                    self.risk_manager.close_position(asset, pnl)

                # Step 1: Close old position on-chain
                try:
                    close_result = self.boros.close_position(
                        position_id=position.boros_position_id,
                        numeric_market_id=position.numeric_market_id or None,
                        market_acc=position.market_acc or None,
                        side=position.side,
                    )
                    pnl_live = close_result.get('pnl', pnl)
                    print(f"[LiqHunter] {asset}: old {position.side} closed (PnL: ${pnl_live:+.2f})")
                except Exception as e:
                    print(f"[LiqHunter] {asset}: close failed: {e}")
                    print(f"[WARN] {asset}: keeping position in tracker -- will retry next cycle")
                    return TradeExecution(
                        success=False, trade_type="LIQ_OVERRIDE", asset=asset,
                        error=f"close failed: {e}"
                    )

                self._log_trade(
                    asset, "CLOSE", position.side, position.size_usd,
                    position.entry_funding, position.predicted_funding,
                    position.entry_fixed_rate, signal.current_funding_apr,
                    pnl_live, reason, position.hold_duration_hours,
                    venue=position.venue, market_id=position.market_id,
                    notional_usd=position.notional_usd,
                    maturity_days=position.maturity_days,
                )

                # Step 2: Open new liq-catalyst position
                risk = self.risk_manager.assess_signal(signal)
                if not risk.can_trade:
                    print(f"[LiqHunter] {asset}: Cannot enter liq trade -- {risk.reasoning}")
                    self.risk_manager.close_position(asset, pnl_live)
                    return None

                try:
                    boros_pos = self.boros.open_position(
                        market_id=target_market.market_id,
                        side=new_side,
                        size=risk.position_size_usd,
                        collateral=risk.position_size_usd,
                        implied_apr=target_market.fixed_rate,
                        maturity_days=target_market.maturity_days,
                        leverage=BOROS_LEVERAGE_BY_ASSET.get(asset, BOROS_DEFAULT_LEVERAGE),
                        numeric_market_id=target_market.numeric_market_id,
                        market_acc=getattr(target_market, 'market_acc', None),
                    )
                    new_position = self.risk_manager.open_position(
                        asset=asset,
                        venue=signal.venue or target_market.venue,
                        side=new_side,
                        size_usd=risk.position_size_usd,
                        entry_funding=signal.current_funding_apr,
                        entry_fixed_rate=target_market.fixed_rate,
                        predicted_funding=signal.predicted_funding_apr,
                        signal_type=signal.signal_type.value,
                        market_id=target_market.market_id,
                        maturity_days=target_market.maturity_days,
                    )
                    # Store SDK identifiers
                    new_position.boros_position_id = boros_pos.position_id
                    new_position.numeric_market_id = target_market.numeric_market_id
                    new_position.market_acc = getattr(target_market, 'market_acc', '')

                    self._log_trade(
                        asset, "OPEN", new_position.side, risk.position_size_usd,
                        signal.current_funding_apr, signal.predicted_funding_apr,
                        target_market.fixed_rate, None, None, None, None,
                        venue=new_position.venue, market_id=target_market.market_id,
                        notional_usd=new_position.notional_usd,
                        maturity_days=new_position.maturity_days,
                    )

                    execution = TradeExecution(
                        success=True,
                        trade_type="LIQ_OVERRIDE",
                        asset=asset,
                        side=new_position.side,
                        size=risk.position_size_usd,
                        pnl=pnl_live,
                        exit_reason=reason,
                    )
                    if TELEGRAM_NOTIFICATIONS:
                        self.telegram.buffer_trade_event(execution)
                    return execution

                except Exception as e:
                    print(f"[LiqHunter] {asset}: open new {new_side} failed: {e}")
                    print(f"[WARN] {asset}: old position closed on-chain but new open failed -- closing in tracker")
                    self.risk_manager.close_position(asset, pnl_live)
                    return TradeExecution(
                        success=False, trade_type="LIQ_OVERRIDE", asset=asset,
                        error=f"open failed after close: {e}"
                    )

            # DRY_RUN path
            closed = self.risk_manager.close_position(asset, pnl)
            self._log_trade(
                asset, "CLOSE", position.side, position.size_usd,
                position.entry_funding, position.predicted_funding,
                position.entry_fixed_rate, signal.current_funding_apr,
                pnl, reason, position.hold_duration_hours,
                venue=position.venue, market_id=position.market_id,
                notional_usd=position.notional_usd,
                maturity_days=position.maturity_days,
            )

            # Open the liq-catalyst position
            risk = self.risk_manager.assess_signal(signal)
            if not risk.can_trade:
                print(f"[LiqHunter] {asset}: Cannot enter liq trade â€” {risk.reasoning}")
                return None

            new_position = self.risk_manager.open_position(
                asset=asset,
                venue=signal.venue or target_market.venue,
                side=new_side,
                size_usd=risk.position_size_usd,
                entry_funding=signal.current_funding_apr,
                entry_fixed_rate=target_market.fixed_rate,
                predicted_funding=signal.predicted_funding_apr,
                signal_type=signal.signal_type.value,
                market_id=target_market.market_id,
                maturity_days=target_market.maturity_days,
            )

            self._log_trade(
                asset, "OPEN", new_position.side, risk.position_size_usd,
                signal.current_funding_apr, signal.predicted_funding_apr,
                target_market.fixed_rate, None, None, None, None,
                venue=new_position.venue, market_id=target_market.market_id,
                notional_usd=new_position.notional_usd,
                maturity_days=new_position.maturity_days,
            )

            execution = TradeExecution(
                success=True,
                trade_type="LIQ_OVERRIDE",
                asset=asset,
                side=new_position.side,
                size=risk.position_size_usd,
                pnl=pnl,
                exit_reason=reason,
            )
            if TELEGRAM_NOTIFICATIONS:
                self.telegram.buffer_trade_event(execution)

            return execution

        return None

    def _open_position(self, asset: str, signal: FundingSignal,
                      market: BorosMarket, risk: RiskAssessment) -> TradeExecution:
        """Open a new position on specific venue"""
        side = "LONG" if signal.signal_type in (SignalType.LONG_YU, SignalType.LONG_YU_CARRY) else "SHORT"
        venue = signal.venue or market.venue
        
        print(f"[Trade] OPEN {side} YU on {asset} ({venue})")
        print(f"[Trade] Size: ${risk.position_size_usd:.0f} (dynamic sizing based on ${self.risk_manager.total_capital:.0f} capital)")
        print(f"[Trade] Venue Funding: {signal.current_funding_apr:.2%} APR")
        print(f"[Trade] Signal: {signal.reasoning}")
        
        if DRY_RUN:
            # Guard: don't open if a position already exists (prevents duplicate logs)
            if self.risk_manager.has_position(asset):
                print(f"[Trade] {asset}: position already open â€” skipping duplicate open")
                return TradeExecution(success=False, trade_type='NO_ACTION', asset=asset)

            # Open position with venue tracking; maturity_days drives notional calc
            position = self.risk_manager.open_position(
                asset=asset,
                venue=venue,
                side=side,
                size_usd=risk.position_size_usd,
                entry_funding=signal.current_funding_apr,
                entry_fixed_rate=market.fixed_rate,
                predicted_funding=signal.predicted_funding_apr,
                signal_type=signal.signal_type.value,
                market_id=market.market_id,
                maturity_days=market.maturity_days,
            )

            # Log the trade with full notional accounting
            self._log_trade(asset, "OPEN", side, risk.position_size_usd,
                          signal.current_funding_apr, signal.predicted_funding_apr,
                          market.fixed_rate, None, None, None, None,
                          venue=venue, market_id=market.market_id,
                          notional_usd=position.notional_usd,
                          maturity_days=position.maturity_days)
            
            # Send Telegram notification
            execution = TradeExecution(
                success=True,
                trade_type="OPEN",
                asset=asset,
                side=side,
                size=risk.position_size_usd
            )
            
            if TELEGRAM_NOTIFICATIONS:
                self.telegram.buffer_trade_event(execution)

            return execution
        else:
            # Live execution — call SDK bridge to open on-chain
            try:
                leverage = BOROS_LEVERAGE_BY_ASSET.get(asset, BOROS_DEFAULT_LEVERAGE)
                # Reserve margin for Boros opening fee to avoid on-chain revert.
                # Fee = notional * 0.05% * time_years; apply 2x safety margin.
                implied_apr = market.fixed_rate or 0.10
                fee_estimate = (risk.position_size_usd * leverage * BOROS_OPENING_FEE_RATE / implied_apr) * 2.0
                effective_collateral = risk.position_size_usd - fee_estimate
                print(f"[OPEN] {asset}: ${risk.position_size_usd:.0f} - ${fee_estimate:.2f} fee reserve = ${effective_collateral:.2f} effective")

                boros_pos = self.boros.open_position(
                    market_id=market.market_id,
                    side=side,
                    size=effective_collateral,
                    collateral=effective_collateral,
                    implied_apr=market.fixed_rate,
                    maturity_days=market.maturity_days,
                    leverage=leverage,
                    numeric_market_id=market.numeric_market_id,
                    market_acc=getattr(market, 'market_acc', None),
                )
                position = self.risk_manager.open_position(
                    asset=asset,
                    venue=venue,
                    side=side,
                    size_usd=risk.position_size_usd,
                    entry_funding=signal.current_funding_apr,
                    entry_fixed_rate=market.fixed_rate,
                    predicted_funding=signal.predicted_funding_apr,
                    signal_type=signal.signal_type.value,
                    market_id=market.market_id,
                    maturity_days=market.maturity_days,
                )
                # Store SDK identifiers for live closes
                position.boros_position_id = boros_pos.position_id
                position.numeric_market_id = market.numeric_market_id
                position.market_acc        = getattr(market, 'market_acc', '')

                # Post-execution verification: confirm position exists on-chain
                self._verify_open_position(asset, position, boros_pos)

                self._log_trade(asset, "OPEN", side, risk.position_size_usd,
                                signal.current_funding_apr, signal.predicted_funding_apr,
                                market.fixed_rate, None, None, None, None,
                                venue=venue, market_id=market.market_id,
                                notional_usd=position.notional_usd,
                                maturity_days=position.maturity_days)
                execution = TradeExecution(
                    success=True, trade_type="OPEN", asset=asset,
                    side=side, size=risk.position_size_usd
                )
                if TELEGRAM_NOTIFICATIONS:
                    self.telegram.buffer_trade_event(execution)
                return execution
            except Exception as e:
                print(f"[OPEN] {asset}: live open failed: {e}")
                return TradeExecution(
                    success=False, trade_type="OPEN", asset=asset, error=str(e)
                )
    
    def _get_markets_for_asset(self, asset: str) -> List[BorosMarket]:
        """Get Boros markets for an asset, restricted to PREFERRED_VENUES.

        CRITICAL: Every Boros market settles P&L against one specific exchange's
        funding oracle.  We only trade markets whose oracle we can reliably fetch
        in real time.  Markets on geo-blocked or unverified venues (Binance, Gate,
        Lighter, etc.) are excluded — using them would mean our edge calculations,
        stop-losses, and P&L accounting are all based on the wrong rate.

        Results are cached for MARKETS_CACHE_TTL_SEC (10 min) so transient SDK
        bridge hiccups do not cause the scan to silently skip all assets.
        """
        # Serve from cache if fresh
        cached = self._markets_cache.get(asset)
        if cached:
            markets_list, fetched_at = cached
            if time.time() - fetched_at < MARKETS_CACHE_TTL_SEC:
                return markets_list

        try:
            markets = self.boros.get_markets()
            allowed = [
                m for m in markets
                if m.underlying == asset and m.venue in PREFERRED_VENUES
            ]
            if not allowed:
                # Diagnostic: show what was excluded so we can extend PREFERRED_VENUES if needed
                all_asset = [m for m in markets if m.underlying == asset]
                excluded = {m.venue for m in all_asset} - set(PREFERRED_VENUES)
                if excluded:
                    print(f"[Market] {asset}: no preferred-venue markets found "
                          f"(excluded venues: {excluded}). "
                          f"Extend PREFERRED_VENUES in settings.py to trade these.")
            # Only cache non-empty results; if fetch returned nothing let the next
            # cycle retry rather than caching an empty list for 10 minutes.
            if allowed:
                self._markets_cache[asset] = (allowed, time.time())
            return allowed
        except Exception as e:
            print(f"[Market] Error fetching markets for {asset}: {e}")
            # On exception, serve stale cache rather than returning empty
            if cached:
                stale_h = (time.time() - cached[1]) / 3600
                print(f"[Market] {asset}: serving stale cache ({stale_h:.1f}h old)")
                return cached[0]
            return []
    
    def _select_best_market(
        self,
        markets: List[BorosMarket],
        prefer_maturity: int = 14,
        signal_type: str = "short_yu",
    ) -> BorosMarket:
        """
        Select the best market for a given signal.

        Routing heuristic (Boros-specific):
          - Vol expansion / liquidation catalyst -> prefer 7D (settle quickly)
          - Carry / stable vol               -> prefer 14D (collect more carry)

        Rate selection depends on signal direction:
          - SHORT YU: want highest fixed rate (maximize carry received)
          - LONG YU / LIQUIDATION_CATALYST: want lowest fixed rate (minimize cost paid)

        Falls back to highest-liquidity market if preferred maturity is missing.
        """
        want_long = signal_type in ("long_yu", "long_yu_carry", "liquidation_catalyst")
        preferred = [m for m in markets if m.maturity_days == prefer_maturity and m.total_liquidity > 500_000]
        if preferred:
            if want_long:
                return min(preferred, key=lambda m: m.fixed_rate)  # lowest fixed = cheapest LONG
            return max(preferred, key=lambda m: m.fixed_rate)  # highest fixed = best carry
        return max(markets, key=lambda m: m.total_liquidity)
    
    def _get_venue_funding(self, asset: str, venue: str, force_refresh: bool = False) -> Optional[float]:
        """Return the funding rate for the specific venue that is the oracle for the
        Boros market.  Returns None on failure — does NOT fall back to a cross-venue
        average.  Using the wrong oracle is worse than skipping one management cycle.

        Each Boros market settles against ONE exchange's funding oracle (Hyperliquid
        for YU-HL markets, OKX for YU-OKX markets).  A cross-venue average dilutes
        the signal with irrelevant rates and can cause incorrect stop-loss decisions.

        Failure tracking: consecutive failures are counted in _oracle_failure_counts.
        After ORACLE_MAX_FAILURES consecutive failures the health assessor will:
          1. Stop opening new positions on the affected venue.
          2. After WIND_DOWN_FORCE_CLOSE_HOURS, gracefully close affected positions.
        """
        rate = self.funding_fetcher.get_venue_funding(asset, venue, force_refresh=force_refresh)
        if rate is not None:
            venue_key = venue.lower()
            prior = self._oracle_failure_counts.get(venue_key, 0)
            if prior > 0:
                print(f"[Health] {venue} oracle RECOVERED for {asset} "
                      f"(was {prior} consecutive failures)")
            self._oracle_failure_counts[venue_key] = 0
            return rate

        venue_key = venue.lower()
        count = self._oracle_failure_counts.get(venue_key, 0) + 1
        self._oracle_failure_counts[venue_key] = count
        print(f"[Health] {venue} oracle FAILED for {asset} "
              f"(consecutive failures: {count}/{ORACLE_MAX_FAILURES}) — skipping cycle")
        return None


    def _assess_health(self) -> HealthStatus:
        """Assess current system health, update self._health_status, return it.

        Priority ordering (highest overrides lower):
          WIND_DOWN > SDK_FAILED > ORACLE_FAILED > DEGRADED > HEALTHY

        WIND_DOWN is sticky until all positions are closed, then resets to HEALTHY.
        """
        # Sticky wind-down: stay until all positions are cleared
        if self._health_status == HealthStatus.WIND_DOWN:
            if not self.risk_manager.open_positions:
                print("[Health] Wind-down complete — all positions closed. Resuming HEALTHY.")
                self._wind_down_triggered_at = None
                self._health_status = HealthStatus.HEALTHY
            return self._health_status

        new_status = HealthStatus.HEALTHY

        # SDK bridge failure check
        if self._sdk_failure_count >= SDK_MAX_FAILURES:
            new_status = HealthStatus.SDK_FAILED

        # Oracle failure check: any open position whose venue oracle is repeatedly failing?
        oracle_failed_venue: Optional[str] = None
        for _asset, position in list(self.risk_manager.open_positions.items()):
            venue_key = (position.venue or "Hyperliquid").lower()
            if self._oracle_failure_counts.get(venue_key, 0) >= ORACLE_MAX_FAILURES:
                oracle_failed_venue = venue_key
                break

        if oracle_failed_venue:
            if WIND_DOWN_FORCE_CLOSE_HOURS > 0:
                if self._wind_down_triggered_at is None:
                    self._wind_down_triggered_at = time.time()
                    print(f"[Health] Oracle escalation timer started: "
                          f"{oracle_failed_venue} oracle is down — "
                          f"force-close in {WIND_DOWN_FORCE_CLOSE_HOURS:.1f}h if not recovered")
                elapsed_h = (time.time() - self._wind_down_triggered_at) / 3600
                if elapsed_h >= WIND_DOWN_FORCE_CLOSE_HOURS:
                    print(f"[Health] WIND DOWN triggered — {oracle_failed_venue} "
                          f"oracle has been down {elapsed_h:.1f}h with open position(s)")
                    new_status = HealthStatus.WIND_DOWN
                else:
                    new_status = HealthStatus.ORACLE_FAILED
            else:
                new_status = HealthStatus.ORACLE_FAILED
        else:
            # All oracle failures resolved — cancel any pending escalation timer
            if self._wind_down_triggered_at is not None:
                print("[Health] Oracle failures resolved — cancelling wind-down timer")
                self._wind_down_triggered_at = None

        if new_status != self._health_status:
            self._alert_health_change(new_status)
        self._health_status = new_status
        return new_status

    def _alert_health_change(self, new_status: HealthStatus) -> None:
        """Send Telegram alert on health state change (rate-limited to avoid flooding)."""
        now = time.time()
        if now - self._last_health_alert_ts < HEALTH_ALERT_COOLDOWN_SEC:
            return
        self._last_health_alert_ts = now

        messages = {
            HealthStatus.DEGRADED: (
                "[DEGRADED] Synth API unresponsive. No new position opens. "
                "Existing positions managed by funding-rate stops."
            ),
            HealthStatus.ORACLE_FAILED: (
                f"[ORACLE FAILED] Venue oracle unreachable. No new opens. "
                f"Positions will be force-closed in {WIND_DOWN_FORCE_CLOSE_HOURS:.1f}h "
                f"if oracle does not recover."
            ),
            HealthStatus.SDK_FAILED: (
                "[SDK BRIDGE DOWN] Boros SDK bridge is unreachable. Cannot open or "
                "close positions on-chain. Manual check required."
            ),
            HealthStatus.WIND_DOWN: (
                "[WIND DOWN TRIGGERED] Critical system failure. Closing all open "
                "positions at current P&L. Bot will resume once all positions are cleared."
            ),
            HealthStatus.HEALTHY: (
                "[RECOVERED] All systems nominal. Resuming full trading operation."
            ),
        }
        msg = messages.get(new_status, f"Health state changed to: {new_status.value}")
        print(f"[Health] STATE CHANGE: {self._health_status.value} -> {new_status.value}")
        if TELEGRAM_NOTIFICATIONS:
            try:
                self.telegram.send_message(msg)
            except Exception as e:
                print(f"[Health] Telegram alert failed: {e}")

    def _send_health_alert(self, message: str) -> None:
        """Send a rate-limited health alert via Telegram (reuses the same cooldown)."""
        if not TELEGRAM_NOTIFICATIONS:
            return
        now = time.time()
        if now - self._last_health_alert_ts < HEALTH_ALERT_COOLDOWN_SEC:
            return
        self._last_health_alert_ts = now
        try:
            self.telegram.send_message(message)
        except Exception as e:
            print(f"[Health] Telegram health alert failed: {e}")

    def _run_wind_down_cycle(self) -> List[TradeExecution]:
        """Close all open positions gracefully during a wind-down.

        Uses each position's entry_funding as a conservative fallback P&L proxy
        when the oracle is unavailable.  Stopping further unmonitored exposure is
        the priority over P&L precision.  In live mode attempts SDK close; if the
        SDK is also unreachable the position is paper-closed and an alert is sent
        requiring manual on-chain verification.
        """
        executions: List[TradeExecution] = []
        n = len(self.risk_manager.open_positions)
        print(f"[WIND DOWN] Closing {n} open position(s)...")

        for asset in list(self.risk_manager.open_positions.keys()):
            position = self.risk_manager.get_position(asset)
            if not position:
                continue

            # Try to obtain a live rate; fall back to entry_funding if oracle is still down
            venue = position.venue or "Hyperliquid"
            live_funding = self.funding_fetcher.get_venue_funding(asset, venue)
            funding_used = live_funding if live_funding is not None else position.entry_funding
            funding_src = "live" if live_funding is not None else "entry_funding (oracle down)"
            pnl, pnl_source = self._get_position_pnl(position, funding_used)

            print(f"[WIND DOWN] {asset} {position.side} YU: "
                  f"pnl={pnl:+.2f} USD [{pnl_source}] (funding={funding_used:.2%}, source={funding_src})")

            if DRY_RUN:
                self.risk_manager.close_position(asset, pnl)
                self._log_trade(
                    asset, "CLOSE", position.side, position.size_usd,
                    position.entry_funding, position.predicted_funding,
                    position.entry_fixed_rate, funding_used, pnl,
                    "system_wind_down", position.hold_duration_hours,
                    venue=position.venue, market_id=position.market_id,
                    notional_usd=position.notional_usd,
                    maturity_days=position.maturity_days,
                )
                exec_result = TradeExecution(
                    success=True, trade_type="CLOSE", asset=asset,
                    side=position.side, size=position.size_usd, pnl=pnl,
                    exit_reason="system_wind_down",
                )
            else:
                try:
                    result = self.boros.close_position(
                        position_id=position.boros_position_id,
                        numeric_market_id=position.numeric_market_id or None,
                        market_acc=position.market_acc or None,
                        side=position.side,
                    )
                    pnl_live = result.get("pnl", pnl)
                    self.risk_manager.close_position(asset, pnl_live)
                    self._log_trade(
                        asset, "CLOSE", position.side, position.size_usd,
                        position.entry_funding, position.predicted_funding,
                        position.entry_fixed_rate, funding_used, pnl_live,
                        "system_wind_down", position.hold_duration_hours,
                        venue=position.venue, market_id=position.market_id,
                        notional_usd=position.notional_usd,
                        maturity_days=position.maturity_days,
                    )
                    exec_result = TradeExecution(
                        success=True, trade_type="CLOSE", asset=asset,
                        side=position.side, size=position.size_usd, pnl=pnl_live,
                        exit_reason="system_wind_down",
                    )
                except Exception as exc:
                    print(f"[WIND DOWN] {asset}: live close failed -- {exc}")
                    print(f"[WIND DOWN] {asset}: keeping in tracker; will retry next wind-down cycle")
                    exec_result = TradeExecution(
                        success=False, trade_type="CLOSE", asset=asset,
                        error=str(exc), exit_reason="system_wind_down",
                    )

            if TELEGRAM_NOTIFICATIONS:
                try:
                    self.telegram.buffer_trade_event(exec_result)
                except Exception as e:
                    print(f"[Telegram] Wind-down trade buffer failed: {e}")
            executions.append(exec_result)

        if not self.risk_manager.open_positions:
            msg = ("[WIND DOWN COMPLETE] All positions closed. "
                   "Monitoring for system recovery before resuming.")
            print(msg)
            if TELEGRAM_NOTIFICATIONS:
                try:
                    self.telegram.send_message(msg)
                except Exception as e:
                    print(f"[Telegram] Wind-down complete alert failed: {e}")

        return executions

    def _get_average_funding(self, asset: str) -> Optional[float]:
        """Cross-venue average funding rate.  Only use where no specific venue is
        known (e.g. initial scanning before a market/venue is selected).
        For all position management and pre-entry checks, prefer _get_venue_funding."""
        return self.funding_fetcher.get_average_funding(asset)
    
    def _get_position_pnl(self, position: Position,
                          current_funding: float) -> Tuple[float, str]:
        """Get position PNL, preferring on-chain data with simulated fallback.

        Returns (pnl_usd, source) where source is 'onchain' or 'simulated'.
        On-chain PNL includes both Trade PNL and Settlement PNL, giving a more
        accurate view than the simulated approximation (which misses Trade PNL).
        Results are cached for 60s per market to avoid hammering the API.
        """
        market_id = getattr(position, 'numeric_market_id', None)
        if market_id:
            now = time.time()
            # Check cache first
            cached = self._onchain_pnl_cache.get(market_id)
            if cached and (now - cached[1]) < self._ONCHAIN_PNL_CACHE_TTL:
                return cached[0], 'onchain'
            # Fetch fresh from Boros REST API
            try:
                result = self.boros_api.get_position_pnl(market_id)
                if result:
                    # unrealised_pnl from Boros API is the total unrealized P&L
                    # (includes both Trade PNL and rate settlement components)
                    total = result['unrealised_pnl']
                    self._onchain_pnl_cache[market_id] = (total, now)
                    return total, 'onchain'
            except Exception as e:
                # API down — fall through to simulated
                pass
        return self._calculate_simulated_pnl(position, current_funding), 'simulated'

    def _calculate_simulated_pnl(self, position: Position,
                                  current_funding: float) -> float:
        """Calculate simulated net P&L on the Boros notional after protocol fees.

        Gross P&L = (rate_diff) Ã- notional_usd Ã- (hold_hours / 8760)

        Fees deducted:
          - Opening fee:    notional Ã- 0.05% Ã- maturity_years  (paid once at open)
          - Settlement fee: notional Ã- 0.20% Ã- period_years Ã- periods_elapsed
                            where each period = 8h

        Net P&L = Gross P&L - opening_fee - settlement_fees
        """
        if position.side == "LONG":
            funding_diff = current_funding - position.entry_fixed_rate
        else:
            funding_diff = position.entry_fixed_rate - current_funding

        notional = position.notional_usd if position.notional_usd > 0 else position.size_usd
        hold_hours = position.hold_duration_hours
        hold_fraction = hold_hours / 8760

        gross_pnl = funding_diff * notional * hold_fraction

        # Deduct opening fee (stored on position at open)
        opening_fee = position.opening_fee_usd

        # Deduct settlement fees accrued so far
        settlement_fees = self.risk_manager.calculate_settlement_fees(notional, hold_hours)

        return gross_pnl - opening_fee - settlement_fees
    
    def _log_signal(self, signal: FundingSignal):
        """Log a signal to the data logger"""
        log = SignalLog(
            timestamp=signal.timestamp,
            asset=signal.asset,
            signal_type=signal.signal_type.value,
            confidence=signal.confidence,
            vol_ratio=signal.vol_ratio,
            vol_regime=signal.vol_regime,
            current_price=signal.current_price,
            current_funding_apr=signal.current_funding_apr,
            boros_fixed_rate=signal.boros_fixed_rate,
            predicted_funding_apr=signal.predicted_funding_apr,
            edge_bps=signal.edge_bps,
            direction_bias=signal.direction_bias,
            reasoning=signal.reasoning,
            synth_calls_used=signal.synth_calls_used
        )
        self.logger.log_signal(log)
    
    def _log_trade(self, asset: str, trade_type: str, side: str, size: float,
                  entry_funding: float, predicted_funding: float,
                  boros_fixed_rate: float, exit_funding: Optional[float] = None,
                  pnl: Optional[float] = None, exit_reason: Optional[str] = None,
                  hold_hours: Optional[float] = None,
                  venue: str = "", market_id: str = "",
                  notional_usd: float = 0.0, maturity_days: int = 0):
        """Log a trade execution with full Boros accounting fields."""
        log = TradeLog(
            timestamp=time.time(),
            trade_type=trade_type,
            asset=asset,
            side=side,
            size_usd=size,
            notional_usd=notional_usd,
            maturity_days=maturity_days,
            entry_funding=entry_funding,
            predicted_funding=predicted_funding,
            boros_fixed_rate=boros_fixed_rate,
            exit_funding=exit_funding,
            pnl_usd=pnl,
            exit_reason=exit_reason,
            hold_duration_hours=hold_hours,
            venue=venue,
            market_id=market_id,
        )
        self.logger.log_trade(log)
    
    def _write_summary(self):
        """Write summary to file"""
        current_fundings = self._get_current_fundings()
        portfolio = self.risk_manager.get_portfolio_state(current_fundings)
        stats = self.logger.get_trade_stats()
        
        summary = self.logger.write_summary({
            'portfolio': portfolio,
            'trade_stats': stats,
            'cycle_count': self.cycle_count
        })
        
        print(f"\n[Summary] Cycle {self.cycle_count}")
        print(f"[Summary] Capital: ${portfolio['total_capital']:.2f}")
        print(f"[Summary] Trades: {stats['total_trades']}, Win Rate: {stats['win_rate']:.1f}%, P&L: ${stats['total_pnl']:.2f}")
        print(f"[Summary] Log files: {self.logger.get_log_paths()['session_dir']}")
    
    def get_status(self) -> Dict[str, Any]:
        """Get current trader status with live unrealized P&L."""
        current_fundings = self._get_current_fundings()
        portfolio    = self.risk_manager.get_portfolio_state(current_fundings)
        synth_stats  = self.signal_gen.get_synth_stats()
        trade_stats  = self.logger.get_trade_stats()

        # Per-position unrealized net P&L â€” gross carry minus Boros protocol fees
        per_position_pnl: Dict[str, float] = {}
        per_position_pnl_source: Dict[str, str] = {}
        for asset, pos in self.risk_manager.open_positions.items():
            cf = current_fundings.get(asset, pos.entry_funding)
            pnl_val, pnl_src = self._get_position_pnl(pos, cf)
            per_position_pnl[asset] = pnl_val
            per_position_pnl_source[asset] = pnl_src

        return {
            # Flat keys (legacy compat)
            'active_positions': portfolio['open_positions'],
            'capital':          portfolio['total_capital'],
            'exposure_pct':     portfolio['exposure_pct'],
            'unrealized_pnl':   portfolio['unrealized_pnl'],
            # Cross-session carry-in P&L (loaded from previous sessions' CSVs on startup)
            'historical_pnl':   self.historical_pnl,
            # System health
            'health_status':    self._health_status.value,
            'oracle_failures':  dict(self._oracle_failure_counts),
            'sdk_failures':     self._sdk_failure_count,
            'wind_down_active': self._wind_down_triggered_at is not None,
            # Nested portfolio dict (used by telegram_reporter and shutdown)
            'portfolio': portfolio,
            'positions': {
                asset: {
                    'side':              pos.side,
                    'size':              pos.size_usd,       # collateral committed
                    'notional':          pos.notional_usd,   # what the position controls
                    'leverage':          pos.effective_leverage,
                    'maturity_days':     pos.maturity_days,
                    'entry_funding':     pos.entry_funding,
                    'entry_fixed_rate':  pos.entry_fixed_rate,
                    'predicted_funding': pos.predicted_funding,
                    'hold_hours':        pos.hold_duration_hours,
                    'can_flip':          pos.can_flip,
                    'unrealized_pnl':    per_position_pnl.get(asset, 0.0),
                    'pnl_source':        per_position_pnl_source.get(asset, 'simulated'),
                    'daily_carry':       pos.daily_carry_usd,
                    'venue':             pos.venue,
                    'market_id':         pos.market_id,
                    'entry_signal':      pos.entry_signal,
                }
                for asset, pos in self.risk_manager.open_positions.items()
            },
            'synth_stats': synth_stats,
            'trade_stats':  trade_stats,
            'log_paths':    {k: str(v) for k, v in self.logger.get_log_paths().items()}
        }
    

    # ──────────────────────────────────────────────────────────────────────────
    # State persistence — survive process restarts and watchdog relaunches
    # ──────────────────────────────────────────────────────────────────────────

    def save_state(self) -> None:
        """Persist current capital and open positions to disk.

        Called after every OPEN / CLOSE / FLIP so that a crash or watchdog
        restart can resume from the last known state rather than starting fresh.

        Capital file (trading_state.json):
          {"capital": float, "saved_at": unix_ts}

        Positions file (open_positions.json):
          {"positions": {asset: {<Position fields>}}, "exposure_usd": float, "saved_at": unix_ts}
        """
        try:
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            # Capital snapshot
            state_data = {
                "capital":  self.risk_manager.total_capital,
                "saved_at": time.time(),
            }
            STATE_FILE.write_text(json.dumps(state_data, indent=2))

            # Open positions snapshot — serialize each Position dataclass
            pos_data = {}
            for asset, pos in self.risk_manager.open_positions.items():
                d = asdict(pos)
                pos_data[asset] = d

            positions_data = {
                "positions":    pos_data,
                "exposure_usd": self.risk_manager.total_exposure_usd,
                "saved_at":     time.time(),
            }
            POSITIONS_FILE.write_text(json.dumps(positions_data, indent=2))

        except Exception as exc:
            print(f"[State] WARNING: could not save state: {exc}")

    def load_state(self) -> None:
        """Restore capital and open positions from disk (called at startup).

        Only loads positions if the state file is less than 24 hours old —
        older data is considered stale and discarded to avoid managing ghost
        positions from sessions that ended days ago.

        Capital is restored independently of positions: even if no positions
        file exists, the saved capital value ensures correct sizing from the
        compounded balance.

        After restoring local state, reconciles against on-chain positions
        from the SDK bridge (if available) to detect orphans or stale entries.
        """
        MAX_STATE_AGE_HOURS = 24

        # --- Restore capital ---
        if STATE_FILE.exists():
            try:
                data = json.loads(STATE_FILE.read_text())
                age_h = (time.time() - data.get("saved_at", 0)) / 3600
                if age_h < MAX_STATE_AGE_HOURS:
                    restored = float(data["capital"])
                    self.risk_manager.update_capital(restored)
                    print(f"[State] Restored capital: ${restored:,.2f} "
                          f"(saved {age_h:.1f}h ago)")
                else:
                    print(f"[State] Capital state too old ({age_h:.1f}h) — starting fresh")
            except Exception as exc:
                print(f"[State] WARNING: could not load capital state: {exc}")

        # --- Restore open positions ---
        if POSITIONS_FILE.exists():
            try:
                data = json.loads(POSITIONS_FILE.read_text())
                age_h = (time.time() - data.get("saved_at", 0)) / 3600
                if age_h >= MAX_STATE_AGE_HOURS:
                    print(f"[State] Positions file too old ({age_h:.1f}h) — discarding")
                    return

                from ..core.risk_manager import Position
                pos_dict = data.get("positions", {})
                if not pos_dict:
                    return

                restored_count = 0
                for asset, d in pos_dict.items():
                    try:
                        pos = Position(**d)
                        self.risk_manager.open_positions[asset] = pos
                        self.risk_manager.total_exposure_usd += pos.size_usd
                        restored_count += 1
                    except Exception as pexc:
                        print(f"[State] WARNING: could not restore position for {asset}: {pexc}")

                if restored_count:
                    print(f"[State] Restored {restored_count} open position(s): "
                          f"{list(pos_dict.keys())} (saved {age_h:.1f}h ago)")

            except Exception as exc:
                print(f"[State] WARNING: could not load positions: {exc}")

        # --- Reconcile with on-chain positions (prefer direct Boros API) ---
        if not DRY_RUN:
            self._reconcile_onchain_positions_v2()

    def _periodic_reconciliation(self) -> None:
        """Run on-chain reconciliation + PNL accuracy check mid-session.

        Called every 10 cycles in live mode. Uses the Boros REST API directly
        (not the bridge) for accurate position tracking and PNL.

        Does three things:
        1. Reconciles local vs on-chain positions (detect orphans/ghosts)
        2. Compares local PNL calculations against on-chain unrealisedPnl
        3. Logs real on-chain PNL for each position (trade + settlement components)
        """
        # 1. Position reconciliation using direct API
        self._reconcile_onchain_positions_v2()

        # 2. PNL accuracy check
        if not self.risk_manager.open_positions:
            return

        try:
            onchain_positions = self.boros_api.get_collateral_summary()
            if not onchain_positions:
                return

            # Build {numeric_market_id: unrealised_pnl_usd}
            onchain_pnl: dict = {}
            for op in onchain_positions:
                if op.has_position:
                    onchain_pnl[op.market_id] = op.unrealised_pnl_usd

            if not onchain_pnl:
                return

            # Compare against local calculations
            current_fundings = self._get_current_fundings()
            results = self.risk_manager.reconcile_pnl(onchain_pnl, current_fundings)

            for asset, r in results.items():
                if r.get('warning'):
                    print(f"[PnL Check] {asset}: {r['warning']} "
                          f"(local=${r['local_pnl']:+.2f}, "
                          f"on-chain=${r.get('onchain_pnl', 0):+.2f})")
                    if 'HIGH' in r.get('warning', '') and TELEGRAM_NOTIFICATIONS:
                        self.telegram.send_message(
                            f"PnL DIVERGENCE: {asset} -- "
                            f"local=${r['local_pnl']:+.2f} vs "
                            f"on-chain=${r['onchain_pnl']:+.2f} "
                            f"({r['divergence_pct']:.0f}%)"
                        )
                else:
                    onchain = r.get('onchain_pnl')
                    if onchain is not None:
                        print(f"[PnL Check] {asset}: OK "
                              f"(local=${r['local_pnl']:+.4f}, on-chain=${onchain:+.4f})")

            # 3. Log detailed on-chain PNL per position
            for op in onchain_positions:
                if op.has_position:
                    asset = self.boros_api.MARKET_ASSETS.get(op.market_id, f"MKT-{op.market_id}")
                    print(f"[OnChain] {asset} {op.side}: "
                          f"notional=${op.notional_usd:,.0f}, "
                          f"unrealised=${op.unrealised_pnl_usd:+.4f}, "
                          f"settlement=${op.rate_settlement_pnl_usd:+.4f}, "
                          f"margin_ratio={op.margin_ratio:.3f}, "
                          f"settled={op.settled_pct:.1f}%")

        except Exception as exc:
            print(f"[PnL Check] Failed: {exc}")

    def _reconcile_onchain_positions(self) -> None:
        """Reconcile local position state against SDK bridge on-chain positions.

        - On-chain position exists but NOT in local state → log warning, add stub
        - Local position exists but NOT on-chain → remove from local state
        """
        try:
            onchain = self.boros.get_positions()
        except Exception as exc:
            print(f"[Reconcile] SDK bridge unavailable — skipping reconciliation: {exc}")
            return

        print(f"[Reconcile] Reconciling {len(self.risk_manager.open_positions)} local "
              f"vs {len(onchain)} on-chain positions")

        # Build lookup of on-chain positions by position_id
        onchain_ids = {p.position_id for p in onchain}

        # Check for local positions missing on-chain
        for asset in list(self.risk_manager.open_positions.keys()):
            local_pos = self.risk_manager.open_positions[asset]
            if local_pos.boros_position_id and local_pos.boros_position_id not in onchain_ids:
                print(f"[Reconcile] WARNING: {asset} position {local_pos.boros_position_id} "
                      f"exists locally but NOT on-chain — removing from local state")
                self.risk_manager.total_exposure_usd -= local_pos.size_usd
                del self.risk_manager.open_positions[asset]

        # Check for on-chain positions missing locally
        local_position_ids = {
            pos.boros_position_id
            for pos in self.risk_manager.open_positions.values()
            if pos.boros_position_id
        }
        for ocp in onchain:
            if ocp.position_id not in local_position_ids:
                print(f"[Reconcile] WARNING: on-chain position {ocp.position_id} "
                      f"(market={ocp.market_id}, side={ocp.side}, size={ocp.size:.2f}) "
                      f"exists but NOT in local state — manual review recommended")

        print(f"[Reconcile] Done — {len(self.risk_manager.open_positions)} positions after reconciliation")

    def _reconcile_onchain_positions_v2(self) -> None:
        """Reconcile local state against Boros REST API (direct, not bridge).

        Uses /v1/collaterals/summary which returns actual on-chain positions
        with margins and PNL — the same data the Boros UI shows.

        - On-chain position exists but NOT in local state → log warning
        - Local position exists but NOT on-chain → remove from local state
        """
        try:
            onchain = self.boros_api.get_collateral_summary()
        except Exception as exc:
            print(f"[Reconcile] Boros API unavailable — falling back to bridge: {exc}")
            self._reconcile_onchain_positions()
            return

        # Build set of on-chain market IDs with active positions
        onchain_market_ids = {p.market_id for p in onchain if p.has_position}

        print(f"[Reconcile] {len(self.risk_manager.open_positions)} local "
              f"vs {len(onchain_market_ids)} on-chain positions (via Boros API)")

        # Check for local positions missing on-chain
        for asset in list(self.risk_manager.open_positions.keys()):
            local_pos = self.risk_manager.open_positions[asset]
            if local_pos.numeric_market_id and local_pos.numeric_market_id not in onchain_market_ids:
                print(f"[Reconcile] {asset} (market {local_pos.numeric_market_id}) "
                      f"exists locally but NOT on-chain — removing from local state")
                self.risk_manager.total_exposure_usd -= local_pos.size_usd
                del self.risk_manager.open_positions[asset]

        # Check for on-chain positions missing locally
        local_market_ids = {
            pos.numeric_market_id
            for pos in self.risk_manager.open_positions.values()
            if pos.numeric_market_id
        }
        for oc_pos in onchain:
            if oc_pos.has_position and oc_pos.market_id not in local_market_ids:
                asset_name = self.boros_api.MARKET_ASSETS.get(oc_pos.market_id, f"MKT-{oc_pos.market_id}")
                print(f"[Reconcile] WARNING: on-chain position on {asset_name} "
                      f"(market={oc_pos.market_id}, {oc_pos.side}, "
                      f"notional=${oc_pos.notional_usd:,.0f}) "
                      f"exists but NOT in local state — manual review recommended")
                if TELEGRAM_NOTIFICATIONS:
                    self.telegram.send_message(
                        f"ORPHANED POSITION: {asset_name} {oc_pos.side} "
                        f"(${oc_pos.notional_usd:,.0f} notional) found on-chain "
                        f"but not tracked locally. Manual review required."
                    )

        print(f"[Reconcile] Done — {len(self.risk_manager.open_positions)} positions after reconciliation")

    def _verify_open_position(self, asset: str, local_pos: Position, boros_pos) -> None:
        """Post-execution verification: confirm newly opened position exists on-chain.

        Called after a live open_position() succeeds. Checks that the SDK bridge
        can see the position and warns if notional differs significantly.
        """
        try:
            onchain_positions = self.boros.get_positions()
            found = None
            for p in onchain_positions:
                if p.position_id == boros_pos.position_id:
                    found = p
                    break

            if found is None:
                print(f"[Verify] WARNING: {asset} position {boros_pos.position_id} "
                      f"NOT found on-chain after open — marking UNVERIFIED")
                if TELEGRAM_NOTIFICATIONS:
                    self.telegram.send_message(
                        f"⚠️ *UNVERIFIED POSITION*\n"
                        f"{asset} {local_pos.side} YU opened but not found on-chain.\n"
                        f"Position ID: `{boros_pos.position_id}`\n"
                        f"Manual verification required."
                    )
                return

            # Check notional discrepancy (>10%)
            if found.size > 0 and local_pos.notional_usd > 0:
                diff_pct = abs(found.size - local_pos.notional_usd) / local_pos.notional_usd * 100
                if diff_pct > 10:
                    print(f"[Verify] WARNING: {asset} notional mismatch — "
                          f"local=${local_pos.notional_usd:,.0f} vs on-chain=${found.size:,.0f} "
                          f"({diff_pct:.1f}% difference)")
                else:
                    print(f"[Verify] {asset}: position {boros_pos.position_id} confirmed on-chain")
            else:
                print(f"[Verify] {asset}: position {boros_pos.position_id} confirmed on-chain")

        except Exception as exc:
            print(f"[Verify] WARNING: post-execution check failed for {asset}: {exc}")

    def shutdown(self):
        """Send final shutdown report"""
        # Write final summary
        self._write_summary()
        
        # Send Telegram shutdown report
        if TELEGRAM_NOTIFICATIONS:
            status = self.get_status()
            self.telegram.send_shutdown_report(status)
        
        print("\n[Trader] Shutdown complete")
