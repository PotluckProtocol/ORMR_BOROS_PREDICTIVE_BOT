"""
Funding Rate Signal Generator
Converts Synth volatility forecasts into Boros YU trading signals
"""

import time
from typing import Optional, Dict, Any, List
from dataclasses import dataclass, field
from enum import Enum

from ..api.synth_client_lite import SynthClientLite, VolatilityData, PredictionPercentiles, LiquidationData
from ..api.funding_rate_fetcher import FundingRateFetcher, FundingRate
from ..core.logger import DataLogger, SynthSnapshot
from ..config.settings import (
    VOL_EXPANSION_THRESHOLD,
    VOL_CONTRACTION_THRESHOLD,
    VOL_REGIME_MIN_CONFIDENCE,
    BTC_SCANNING_REFRESH_SEC,
    BTC_ACTIVE_REFRESH_SEC,
    ETH_SCANNING_REFRESH_SEC,
    ETH_ACTIVE_REFRESH_SEC,
    SYNTH_SCANNING_REFRESH_SEC,
    SYNTH_ACTIVE_REFRESH_SEC,
    SYNTH_LIQ_REFRESH_SEC,
    SYNTH_LIQ_ACTIVE_REFRESH_SEC,
    SYNTH_LIQ_EXPANDING_REFRESH_SEC,
    SYNTH_PRED_ACTIVE_REFRESH_SEC,
    SYNTH_HIGH_REFRESH_SEC,
    SYNTH_CACHE_TTL_HIGH_HOURS,
    BOROS_MIN_EDGE_BPS,
    LONG_YU_MIN_EDGE_BPS,
    CARRY_TRADE_ENABLED,
    CARRY_ENTRY_THRESHOLD_BPS,
    CARRY_ENTRY_THRESHOLD_BPS_ETH,
    CARRY_ENTRY_THRESHOLD_BPS_SOL,
    CARRY_ENTRY_THRESHOLD_BPS_XAU,
    CARRY_MAX_CONFIDENCE,
    CARRY_MIN_CONFIDENCE,
    LIQ_CATALYST_MAX_NEG_FUNDING,
)


class SignalType(Enum):
    """Types of funding rate signals"""
    LONG_YU = "long_yu"                # Pay fixed, receive floating (funding will rise)
    LONG_YU_CARRY = "long_yu_carry"    # Negative fixed-rate market: pay negative fixed
                                       # (= receive premium) + collect float (e.g. SOL)
    SHORT_YU = "short_yu"              # Receive fixed, pay floating (funding will fall)
    NO_POSITION = "no_position"        # No edge detected
    LIQUIDATION_CATALYST = "liquidation_catalyst"  # High-prob cascade incoming


@dataclass
class FundingSignal:
    """Complete trading signal for Boros YU - PER VENUE"""
    asset: str
    signal_type: SignalType
    venue: str  # Which venue this signal is for (Hyperliquid, OKX, etc.)
    
    # Confidence and timing
    confidence: float  # 0.0 to 1.0
    timestamp: float = field(default_factory=time.time)
    
    # Market data - SPECIFIC TO VENUE
    current_price: float = 0.0
    current_funding_apr: float = 0.0  # Funding rate from THIS SPECIFIC VENUE
    boros_fixed_rate: float = 0.0
    
    # Synth predictions
    vol_ratio: float = 1.0
    vol_regime: str = "stable"
    predicted_funding_apr: float = 0.0
    direction_bias: float = 0.0  # -1 to 1
    
    # Edge calculation
    edge_bps: float = 0.0
    expected_hold_hours: int = 24
    
    # Liquidation context (if applicable)
    liquidation_proximity: Optional[Dict] = None
    
    # Metadata
    reasoning: str = ""
    synth_calls_used: int = 0
    
    # Market ID for Boros execution
    market_id: str = ""
    
    @property
    def is_valid(self) -> bool:
        """
        Check if signal meets minimum thresholds.

        Carry trades (stable vol, SHORT YU) use CARRY_MIN_CONFIDENCE (0.25)
        because their 'confidence' is derived from the rate gap size, not a
        probabilistic vol forecast. A 305bps gap is a real edge even at 31% conf.

        Vol regime and liquidation signals use the stricter VOL_REGIME_MIN_CONFIDENCE (0.50).
        """
        if self.signal_type == SignalType.NO_POSITION:
            return False
        # Carry trades include stable-vol SHORT YU carry, contracting-vol negative-funding
        # SHORT YU carry, and negative-fixed-rate LONG YU carry (e.g. SOL).
        # All use the wider CARRY_MIN_CONFIDENCE (0.25) because confidence is derived from
        # the rate gap size, not a probabilistic vol forecast.
        is_carry = (
            (
                self.signal_type == SignalType.SHORT_YU
                and "carry" in self.reasoning.lower()
                and self.vol_regime in ("stable", "contracting")
            )
            or self.signal_type == SignalType.LONG_YU_CARRY
        )
        min_conf = CARRY_MIN_CONFIDENCE if is_carry else VOL_REGIME_MIN_CONFIDENCE
        if self.confidence < min_conf:
            return False
        min_edge = LONG_YU_MIN_EDGE_BPS if self.signal_type == SignalType.LONG_YU else BOROS_MIN_EDGE_BPS
        if self.edge_bps < min_edge:
            return False
        return True
    
    @property
    def signal_strength(self) -> float:
        """Combined strength score (0-100)"""
        if not self.is_valid:
            return 0.0
        
        # Combine confidence, edge, and vol regime strength
        edge_score = min(self.edge_bps / 5, 40)  # Max 40 points for 5%+ edge
        conf_score = self.confidence * 30  # Max 30 points
        vol_score = abs(self.vol_ratio - 1) * 100 * 30  # Max 30 points for extreme vol
        
        return min(edge_score + conf_score + vol_score, 100)


class FundingSignalGenerator:
    """
    Generates Boros YU trading signals from Synth volatility predictions
    
    Core thesis: Volatility expansion predicts funding rate increases
    Timeframe: 6-48 hour prediction window
    """
    
    @staticmethod
    def _carry_threshold(asset: str) -> float:
        """Per-asset carry entry threshold in bps."""
        if asset == "SOL":
            return CARRY_ENTRY_THRESHOLD_BPS_SOL
        elif asset == "ETH":
            return CARRY_ENTRY_THRESHOLD_BPS_ETH
        elif asset == "XAU":
            return CARRY_ENTRY_THRESHOLD_BPS_XAU
        return CARRY_ENTRY_THRESHOLD_BPS

    def __init__(self,
                 synth_client: Optional[SynthClientLite] = None,
                 logger: Optional[DataLogger] = None):
        self.synth = synth_client or SynthClientLite()
        self.funding_fetcher = FundingRateFetcher()
        self._logger = logger  # Optional — if None, snapshots are silently skipped

        # State tracking
        self._last_vol_check: Dict[str, float] = {}
        self._last_liq_check: Dict[str, float] = {}
        self._last_signal: Dict[str, FundingSignal] = {}

        # Per-asset Synth data cache — reused between hourly refresh cycles so
        # that every 5-min scan cycle has vol_data, not just the refresh cycle.
        self._vol_cache: Dict[str, VolatilityData] = {}
        self._pred_cache: Dict[str, PredictionPercentiles] = {}
        self._liq_cache: Dict[str, LiquidationData] = {}

        # High-resolution (1h) vol forecast cache — fetched only when mode=="active"
        # at 30-min intervals for finer hold-time and stop intelligence.
        self._last_vol_high_check: Dict[str, float] = {}
        self._vol_high_cache: Dict[str, VolatilityData] = {}

        # Prediction "low" (24h) and "high" (1h) — pred "low" refreshes at 30min when
        # active (SYNTH_PRED_ACTIVE_REFRESH_SEC); pred "high" only when active, 30min.
        self._last_pred_check: Dict[str, float] = {}
        self._last_pred_high_check: Dict[str, float] = {}
        self._pred_high_cache: Dict[str, PredictionPercentiles] = {}
    
    def should_refresh_vol(self, asset: str, mode: str = "scanning") -> bool:
        """Check if we should make a Synth volatility call - per-asset rates"""
        last = self._last_vol_check.get(asset, 0)

        if asset == "BTC":
            interval = BTC_SCANNING_REFRESH_SEC if mode == "scanning" else BTC_ACTIVE_REFRESH_SEC
        elif asset == "ETH":
            interval = ETH_SCANNING_REFRESH_SEC if mode == "scanning" else ETH_ACTIVE_REFRESH_SEC
        else:
            interval = SYNTH_SCANNING_REFRESH_SEC if mode == "scanning" else SYNTH_ACTIVE_REFRESH_SEC

        return (time.time() - last) > interval
    
    def should_refresh_liq(self, asset: str,
                           interval: int = SYNTH_LIQ_REFRESH_SEC) -> bool:
        """Check if we should make a Synth liquidation call.

        Pass SYNTH_LIQ_ACTIVE_REFRESH_SEC (30 min) when a position is active
        or vol is expanding; otherwise the default 1h cadence is used.
        """
        last = self._last_liq_check.get(asset, 0)
        return (time.time() - last) > interval

    def should_refresh_vol_high(self, asset: str) -> bool:
        """Check if it is time to refresh the high-resolution (1h) vol forecast.

        This is only called when mode == 'active'.  30-min cadence.
        """
        last = self._last_vol_high_check.get(asset, 0)
        return (time.time() - last) > SYNTH_HIGH_REFRESH_SEC

    def should_refresh_pred(self, asset: str, mode: str) -> bool:
        """Check if it is time to refresh prediction percentiles.

        Scanning: 1h.  Active: 30min (SYNTH_PRED_ACTIVE_REFRESH_SEC).
        """
        last = self._last_pred_check.get(asset, 0)
        interval = SYNTH_PRED_ACTIVE_REFRESH_SEC if mode == "active" else 3600
        return (time.time() - last) > interval

    def should_refresh_pred_high(self, asset: str) -> bool:
        """Check if it is time to refresh 1h-horizon prediction percentiles.

        Only used when mode == 'active'.  30-min cadence.
        """
        last = self._last_pred_high_check.get(asset, 0)
        return (time.time() - last) > SYNTH_HIGH_REFRESH_SEC

    def get_latest_synth_snapshot(self, asset: str) -> Optional[Dict[str, float]]:
        """Return a lightweight dict of the latest cached liq/vol data for risk checks.

        Keys: liq_max_long_prob, liq_max_short_prob, liq_clusters_count, vol_ratio.
        Returns None if no liq data is available for this asset.
        """
        liq_data = self._liq_cache.get(asset)
        vol_data = self._vol_cache.get(asset)
        if not liq_data:
            return None
        current_price = vol_data.current_price if vol_data else 0
        clusters = liq_data.get_high_prob_clusters(threshold=0.10) if current_price > 0 else []
        max_long = max((c.get('long_prob', 0) for c in clusters), default=0.0)
        max_short = max((c.get('short_prob', 0) for c in clusters), default=0.0)
        return {
            'liq_max_long_prob': max_long,
            'liq_max_short_prob': max_short,
            'liq_clusters_count': len(clusters),
            'vol_ratio': vol_data.vol_ratio if vol_data else 1.0,
        }

    def get_prediction_bounds(self, asset: str,
                             prefer_high: bool = True) -> Optional[tuple]:
        """Return (p5, p95, current_price) from prediction data for dynamic stop logic.

        When prefer_high=True and pred_high is available, use 1h-horizon.
        Otherwise use 24h pred.  Returns None if no data.
        """
        if prefer_high and asset in self._pred_high_cache:
            p = self._pred_high_cache[asset]
        elif asset in self._pred_cache:
            p = self._pred_cache[asset]
        else:
            return None
        p5 = p.get_percentile(0.05)
        p95 = p.get_percentile(0.95)
        if p5 is None or p95 is None or not p.current_price:
            return None
        return (float(p5), float(p95), float(p.current_price))
    
    def generate_signals_for_venues(
        self,
        asset: str,
        boros_markets: List,  # List of BorosMarket objects for different venues
        mode: str = "scanning"
    ) -> List[FundingSignal]:
        """
        Generate funding rate trading signals PER VENUE
        Each venue gets its own signal using venue-specific funding data
        
        Args:
            asset: Trading pair (BTC, ETH, etc.)
            boros_markets: List of BorosMarket objects (one per venue)
            mode: "scanning" (looking for entry) or "active" (monitoring position)
        
        Returns:
            List of FundingSignal - one per venue with valid data
        """
        synth_calls = 0
        
        # Step 1: Fetch ALL venue-specific funding rates
        all_funding_rates = self.funding_fetcher.get_all_funding_rates(asset)
        
        # Create mapping: venue -> funding rate
        venue_funding_map = {rate.venue.lower(): rate for rate in all_funding_rates}
        
        # Step 2: Get Synth volatility forecast (rate-limited) - SHARED across venues
        # Always fall back to the last known cached value between refresh cycles so
        # that every 5-min scan has vol_data, not just the hourly refresh cycle.
        vol_data: Optional[VolatilityData] = None
        if self.should_refresh_vol(asset, mode):
            try:
                vol_data = self.synth.get_volatility(asset, prompt_name="low")
                self._last_vol_check[asset] = time.time()
                self._vol_cache[asset] = vol_data
                synth_calls += 1
            except Exception as e:
                print(f"[SignalGen] Volatility fetch failed: {e}")
        if vol_data is None:
            vol_data = self._vol_cache.get(asset)

        # Step 3: Get Synth directional prediction (rate-limited) - SHARED across venues.
        # Pred "low" (24h) refreshes at 30min when active, 1h when scanning.
        pred_data: Optional[PredictionPercentiles] = None
        if self.should_refresh_pred(asset, mode):
            try:
                pred_data = self.synth.get_prediction_percentiles(asset, prompt_name="low")
                self._last_pred_check[asset] = time.time()
                self._pred_cache[asset] = pred_data
                synth_calls += 1
            except Exception as e:
                print(f"[SignalGen] Prediction fetch failed: {e}")
        if pred_data is None:
            pred_data = self._pred_cache.get(asset)

        # Step 3b: 1h-horizon prediction percentiles — only when actively in a position.
        # Used for p5/p95 dynamic stop logic and fresher direction_bias at 1h horizon.
        pred_high_data: Optional[PredictionPercentiles] = None
        if mode == "active" and self.should_refresh_pred_high(asset):
            try:
                pred_high_data = self.synth.get_prediction_percentiles(
                    asset, prompt_name="high"
                )
                self._last_pred_high_check[asset] = time.time()
                self._pred_high_cache[asset] = pred_high_data
                synth_calls += 1
            except Exception as e:
                print(f"[SignalGen] Prediction high fetch failed: {e}")
        if pred_high_data is None:
            pred_high_data = self._pred_high_cache.get(asset)

        # Step 4: High-resolution (1h) vol forecast — only when actively in a position.
        # Gives finer hold-time and stop intelligence without burning budget on scanning.
        vol_high_data: Optional[VolatilityData] = None
        if mode == "active" and self.should_refresh_vol_high(asset):
            try:
                vol_high_data = self.synth.get_volatility(asset, prompt_name="high")
                self._last_vol_high_check[asset] = time.time()
                self._vol_high_cache[asset] = vol_high_data
                synth_calls += 1
            except Exception as e:
                print(f"[SignalGen] High-res vol fetch failed: {e}")
        if vol_high_data is None:
            vol_high_data = self._vol_high_cache.get(asset)

        # Step 5: Liquidation clusters — cadence and prompt vary by regime.
        # Expanding vol: 15min. Active/stable: 30min. Scanning: 1h.
        # Use prompt "high" (1h horizon) when active for faster cascade detection.
        vol_expanding = vol_data and vol_data.regime == "expanding"
        liq_interval = (
            SYNTH_LIQ_EXPANDING_REFRESH_SEC if vol_expanding
            else (SYNTH_LIQ_ACTIVE_REFRESH_SEC if mode == "active" else SYNTH_LIQ_REFRESH_SEC)
        )
        liq_data: Optional[LiquidationData] = None
        check_liq = mode == "active" or vol_expanding
        liq_prompt = "high" if mode == "active" else "low"
        if check_liq and self.should_refresh_liq(asset, interval=liq_interval):
            try:
                liq_data = self.synth.get_liquidation(asset, prompt_name=liq_prompt)
                self._last_liq_check[asset] = time.time()
                self._liq_cache[asset] = liq_data
                synth_calls += 1
            except Exception as e:
                print(f"[SignalGen] Liquidation fetch failed: {e}")
        if liq_data is None:
            liq_data = self._liq_cache.get(asset)

        # Archive full Synth snapshot whenever fresh data was fetched this cycle.
        # We log "low" (24h) when vol_data was just refreshed, and "high" (1h)
        # when vol_high_data was just refreshed — giving a separate row for each.
        if vol_data is not None and self._logger is not None:
            # Log "low" snapshot whenever the 24h vol refreshed this cycle
            if (time.time() - self._last_vol_check.get(asset, 0)) < 5:
                self._log_synth_snapshot(asset, "low", vol_data, pred_data, liq_data)
            # Log "high" snapshot whenever the 1h vol refreshed this cycle
            if vol_high_data is not None and (time.time() - self._last_vol_high_check.get(asset, 0)) < 5:
                self._log_synth_snapshot(asset, "high", vol_high_data, pred_data, liq_data)

        # Step 6: Generate PER-venue signals
        signals = []
        for market in boros_markets:
            venue = market.venue.lower()

            # PRIMARY rate: Hyperliquid 8h-settlement (our markets' oracle).
            # This is the best estimate of the FUTURE floating rate we'll pay —
            # it represents the current market equilibrium rate, not a historical
            # accumulation.  Boros floatingApr accumulates over the market's life
            # and is backwards-looking, so we use it only as a divergence warning.
            funding_rate_obj = venue_funding_map.get(venue)
            if funding_rate_obj:
                current_funding = funding_rate_obj.funding_rate_annualized
            else:
                # Venue-specific fetch failed. Skip this market rather than substituting
                # a cross-venue average — the wrong oracle rate produces incorrect edge
                # calculations and can trigger invalid entries or miss real stop conditions.
                print(f"[SignalGen] {asset}@{market.venue}: "
                      f"oracle fetch failed — skipping market signal this cycle")
                continue

            # Log Boros oracle divergence as a warning (not used for entry).
            # Large divergence = Boros oracle is tracking a different rate accumulation.
            boros_oracle_rate = market.current_funding_rate
            if funding_rate_obj:
                discrepancy = abs(boros_oracle_rate - current_funding)
                if discrepancy > 0.05:  # More than 5% APR divergence
                    print(
                        f"[SignalGen] {asset}@{market.venue}: "
                        f"Boros oracle={boros_oracle_rate:.2%}  live={current_funding:.2%}  "
                        f"diff={discrepancy:.2%} APR  (oracle is historical; signal uses live rate)"
                    )

            # Generate signal for THIS SPECIFIC VENUE
            signal = self._calculate_signal(
                asset=asset,
                venue=market.venue,
                market_id=market.market_id,
                current_price=vol_data.current_price if vol_data else 0,
                current_funding=current_funding,
                boros_fixed_rate=market.fixed_rate,
                vol_data=vol_data,
                pred_data=pred_data,
                liq_data=liq_data,
                synth_calls=0,  # Shared across venues, don't count multiple times
                vol_high_data=vol_high_data,
            )
            signals.append(signal)
        
        # Update synth call count on first signal only
        if signals:
            signals[0].synth_calls_used = synth_calls
        
        return signals
    
    def generate_signal(
        self,
        asset: str,
        boros_fixed_rate: float,
        current_funding: Optional[float] = None,
        mode: str = "scanning",
        venue: str = "aggregate",
        market_id: str = ""
    ) -> FundingSignal:
        """
        Generate funding rate trading signal (legacy single-venue method)
        
        Args:
            asset: Trading pair (BTC, ETH, etc.)
            boros_fixed_rate: Current fixed rate offered on Boros YU
            current_funding: Current funding rate (if None, will fetch)
            mode: "scanning" (looking for entry) or "active" (monitoring position)
            venue: Which venue this signal is for
            market_id: Boros market ID for execution
        
        Returns:
            FundingSignal with trading recommendation
        """
        synth_calls = 0
        
        # Step 1: Fetch current funding rate if not provided
        if current_funding is None:
            funding_data = self.funding_fetcher.get_average_funding(asset)
            current_funding = funding_data or 0.0
        
        # Step 2: Get Synth volatility forecast (rate-limited)
        vol_data: Optional[VolatilityData] = None
        if self.should_refresh_vol(asset, mode):
            try:
                vol_data = self.synth.get_volatility(asset, prompt_name="low")
                self._last_vol_check[asset] = time.time()
                self._vol_cache[asset] = vol_data
                synth_calls += 1
            except Exception as e:
                print(f"[SignalGen] Volatility fetch failed: {e}")
        if vol_data is None:
            vol_data = self._vol_cache.get(asset)

        # Step 3: Get Synth directional prediction (rate-limited)
        pred_data: Optional[PredictionPercentiles] = None
        if self.should_refresh_pred(asset, mode):
            try:
                pred_data = self.synth.get_prediction_percentiles(asset, prompt_name="low")
                self._last_pred_check[asset] = time.time()
                self._pred_cache[asset] = pred_data
                synth_calls += 1
            except Exception as e:
                print(f"[SignalGen] Prediction fetch failed: {e}")
        if pred_data is None:
            pred_data = self._pred_cache.get(asset)

        # Step 3b: 1h-horizon prediction — only when active
        pred_high_data: Optional[PredictionPercentiles] = None
        if mode == "active" and self.should_refresh_pred_high(asset):
            try:
                pred_high_data = self.synth.get_prediction_percentiles(
                    asset, prompt_name="high"
                )
                self._last_pred_high_check[asset] = time.time()
                self._pred_high_cache[asset] = pred_high_data
                synth_calls += 1
            except Exception as e:
                print(f"[SignalGen] Prediction high fetch failed: {e}")
        if pred_high_data is None:
            pred_high_data = self._pred_high_cache.get(asset)

        # Step 4: High-resolution (1h) vol forecast — only when actively in a position.
        vol_high_data: Optional[VolatilityData] = None
        if mode == "active" and self.should_refresh_vol_high(asset):
            try:
                vol_high_data = self.synth.get_volatility(asset, prompt_name="high")
                self._last_vol_high_check[asset] = time.time()
                self._vol_high_cache[asset] = vol_high_data
                synth_calls += 1
            except Exception as e:
                print(f"[SignalGen] High-res vol fetch failed: {e}")
        if vol_high_data is None:
            vol_high_data = self._vol_high_cache.get(asset)

        # Step 5: Liquidation — 15min when expanding, 30min when active, 1h when scanning.
        # Use prompt "high" when active for 1h-horizon cascade detection.
        vol_expanding = vol_data and vol_data.regime == "expanding"
        liq_interval = (
            SYNTH_LIQ_EXPANDING_REFRESH_SEC if vol_expanding
            else (SYNTH_LIQ_ACTIVE_REFRESH_SEC if mode == "active" else SYNTH_LIQ_REFRESH_SEC)
        )
        liq_data: Optional[LiquidationData] = None
        check_liq = mode == "active" or vol_expanding
        liq_prompt = "high" if mode == "active" else "low"
        if check_liq and self.should_refresh_liq(asset, interval=liq_interval):
            try:
                liq_data = self.synth.get_liquidation(asset, prompt_name=liq_prompt)
                self._last_liq_check[asset] = time.time()
                self._liq_cache[asset] = liq_data
                synth_calls += 1
            except Exception as e:
                print(f"[SignalGen] Liquidation fetch failed: {e}")
        if liq_data is None:
            liq_data = self._liq_cache.get(asset)

        # Archive Synth snapshot on fresh data
        if vol_data is not None and self._logger is not None:
            if (time.time() - self._last_vol_check.get(asset, 0)) < 5:
                self._log_synth_snapshot(asset, "low", vol_data, pred_data, liq_data)
            if vol_high_data is not None and (time.time() - self._last_vol_high_check.get(asset, 0)) < 5:
                self._log_synth_snapshot(asset, "high", vol_high_data, pred_data, liq_data)

        # Generate signal from available data
        return self._calculate_signal(
            asset=asset,
            venue=venue,
            market_id=market_id,
            current_price=vol_data.current_price if vol_data else 0,
            current_funding=current_funding,
            boros_fixed_rate=boros_fixed_rate,
            vol_data=vol_data,
            pred_data=pred_data,
            liq_data=liq_data,
            synth_calls=synth_calls,
            vol_high_data=vol_high_data,
        )
    
    # ------------------------------------------------------------------
    # Synth snapshot logger
    # ------------------------------------------------------------------

    def _log_synth_snapshot(
        self,
        asset: str,
        prompt_name: str,
        vol_data: Optional[VolatilityData],
        pred_data: Optional[PredictionPercentiles],
        liq_data: Optional[LiquidationData],
    ) -> None:
        """Persist a full Synth API snapshot to synth_snapshots.csv.

        Called once per (asset, prompt_name) refresh inside generate_signals_for_venues
        and generate_signal.  Silently skipped if no logger was injected.
        """
        if self._logger is None or vol_data is None:
            return

        # Prediction percentile values — full range including tails used by pred-stop
        p5  = pred_data.get_percentile(0.05) if pred_data else None
        p25 = pred_data.get_percentile(0.25) if pred_data else None
        p50 = pred_data.get_percentile(0.5)  if pred_data else None
        p75 = pred_data.get_percentile(0.75) if pred_data else None
        p95 = pred_data.get_percentile(0.95) if pred_data else None
        direction_bias = pred_data.direction_bias if pred_data else 0.0
        spread_pct: Optional[float] = None
        if p25 is not None and p75 is not None and vol_data.current_price > 0:
            spread_pct = abs(p75 - p25) / vol_data.current_price * 100

        # Liquidation cluster details + summary
        liq_clusters_count = 0
        liq_max_long  = 0.0
        liq_max_short = 0.0
        liq_nearest: Optional[float] = None
        liq_clusters_json: Optional[str] = None
        if liq_data and vol_data.current_price > 0:
            clusters = liq_data.get_high_prob_clusters(threshold=0.10)
            liq_clusters_count = len(clusters)
            for c in clusters:
                liq_max_long  = max(liq_max_long,  c.get('long_prob',  0.0))
                liq_max_short = max(liq_max_short, c.get('short_prob', 0.0))
            if clusters:
                liq_nearest = min(
                    (abs(c['price_change']) for c in clusters), default=None
                )
                import json as _json
                liq_clusters_json = _json.dumps([
                    {
                        'pct': round(c.get('price_change', 0), 4),
                        'dir': c.get('direction', ''),
                        'prob': round(max(c.get('long_prob', 0), c.get('short_prob', 0)), 4),
                    }
                    for c in clusters
                ])

        snap = SynthSnapshot(
            timestamp=time.time(),
            asset=asset,
            prompt_name=prompt_name,
            current_price=vol_data.current_price,
            forecast_future_avg_vol=vol_data.forecast_future_avg_vol,
            forecast_past_avg_vol=vol_data.forecast_past_avg_vol,
            realized_avg_vol=vol_data.realized_avg_vol,
            vol_ratio=vol_data.vol_ratio,
            vol_regime=vol_data.regime,
            p5=p5,
            p25=p25,
            p50=p50,
            p75=p75,
            p95=p95,
            direction_bias=direction_bias,
            spread_pct=spread_pct,
            liq_clusters_count=liq_clusters_count,
            liq_max_long_prob=liq_max_long,
            liq_max_short_prob=liq_max_short,
            liq_nearest_pct=liq_nearest,
            liq_clusters_json=liq_clusters_json,
        )
        try:
            self._logger.log_synth_snapshot(snap)
        except Exception as e:
            print(f"[SynthLog] Failed to write snapshot for {asset}: {e}")

    # ------------------------------------------------------------------
    # Carry modifier helper
    # ------------------------------------------------------------------

    def _apply_carry_modifiers(
        self,
        signal: FundingSignal,
        direction_bias: float,
        pred_data: Optional[PredictionPercentiles],
        vol_high_data: Optional[VolatilityData],
        current_price: float,
    ) -> None:
        """Apply direction_bias, percentile-spread, and 1h vol modifiers in-place.

        Called for every Case-4 carry signal (SHORT YU carry, LONG YU carry,
        negative-funding carry) before the early ``return signal``.

        Modifier summary
        ----------------
        direction_bias (SHORT YU)
          < -0.3  bearish prediction → funding likely falls → carry MORE profitable
                  confidence +10–20%,  hold_hours +12
          > +0.5  bullish prediction → funding spike risk
                  confidence  -0–10%,  hold_hours -12

        direction_bias (LONG YU carry — e.g. SOL negative-fixed-rate market)
          > +0.3  bullish → float rises → LONG YU MORE profitable
                  confidence +10–20%,  hold_hours +12
          < -0.5  bearish → float falls → risk
                  confidence  -0–10%,  hold_hours -12

        Percentile spread  (0.25 → 0.75 band)
          < 3% of price  tight / high-conviction  → confidence +5%
          > 8% of price  wide  / uncertain        → confidence -5%

        1h vol (vol_high_data — active positions only)
          expanding   → hold_hours -6  (short-term vol rising = funding spike risk)
          contracting → hold_hours +6  (short-term vol calming = carry can ride longer)
        """
        db_mod    = 0.0
        spread_mod = 0.0
        hold_mod  = 0
        notes: list = []

        # --- Direction-bias modifier ---
        if signal.signal_type in (SignalType.SHORT_YU,):
            if direction_bias < -0.3:
                db_mod = 0.10 + (abs(direction_bias) - 0.3) * 0.15
                db_mod = min(db_mod, 0.20)
                notes.append(f"bearish_bias={direction_bias:+.2f}+{db_mod:.0%}conf")
                hold_mod += 12
            elif direction_bias > 0.5:
                db_mod = -(direction_bias - 0.5) * 0.20
                db_mod = max(db_mod, -0.10)
                notes.append(f"bullish_risk={direction_bias:+.2f}{db_mod:.0%}conf")
                hold_mod -= 12
        elif signal.signal_type == SignalType.LONG_YU_CARRY:
            if direction_bias > 0.3:
                db_mod = 0.10 + (direction_bias - 0.3) * 0.15
                db_mod = min(db_mod, 0.20)
                notes.append(f"bullish_bias={direction_bias:+.2f}+{db_mod:.0%}conf")
                hold_mod += 12
            elif direction_bias < -0.5:
                db_mod = -(abs(direction_bias) - 0.5) * 0.20
                db_mod = max(db_mod, -0.10)
                notes.append(f"bearish_risk={direction_bias:+.2f}{db_mod:.0%}conf")
                hold_mod -= 12

        # --- Percentile spread modifier ---
        if pred_data and current_price > 0:
            p25 = pred_data.get_percentile(0.25)
            p75 = pred_data.get_percentile(0.75)
            if p25 is not None and p75 is not None:
                spread_pct = abs(p75 - p25) / current_price * 100
                if spread_pct < 3.0:
                    spread_mod = 0.05
                    notes.append(f"tight_spread={spread_pct:.1f}%+5%conf")
                elif spread_pct > 8.0:
                    spread_mod = -0.05
                    notes.append(f"wide_spread={spread_pct:.1f}%-5%conf")

        # --- 1h vol high-res hold-time nudge (active positions only) ---
        if vol_high_data:
            hr_regime = vol_high_data.regime
            if hr_regime == "expanding":
                hold_mod -= 6
                notes.append(f"1h_vol={vol_high_data.vol_ratio:.2f}x_exp-6h")
            elif hr_regime == "contracting":
                hold_mod += 6
                notes.append(f"1h_vol={vol_high_data.vol_ratio:.2f}x_ctr+6h")

        # --- Apply ---
        total_conf_mod = db_mod + spread_mod
        if total_conf_mod != 0.0:
            signal.confidence = max(
                0.0,
                min(CARRY_MAX_CONFIDENCE, signal.confidence + total_conf_mod)
            )
        if hold_mod != 0:
            signal.expected_hold_hours = max(
                12, min(60, signal.expected_hold_hours + hold_mod)
            )
        if notes:
            signal.reasoning += " [" + ", ".join(notes) + "]"

    # ------------------------------------------------------------------

    def _calculate_signal(
        self,
        asset: str,
        venue: str,
        market_id: str,
        current_price: float,
        current_funding: float,
        boros_fixed_rate: float,
        vol_data: Optional[VolatilityData],
        pred_data: Optional[PredictionPercentiles],
        liq_data: Optional[LiquidationData],
        synth_calls: int,
        vol_high_data: Optional[VolatilityData] = None,
    ) -> FundingSignal:
        """Calculate trading signal from all data sources"""
        
        # Default signal (no position)
        signal = FundingSignal(
            asset=asset,
            venue=venue,
            market_id=market_id,
            signal_type=SignalType.NO_POSITION,
            confidence=0.0,
            current_price=current_price,
            current_funding_apr=current_funding,
            boros_fixed_rate=boros_fixed_rate,
            synth_calls_used=synth_calls,
            reasoning="Insufficient data"
        )
        
        # Need volatility data to proceed for regime-based signals.
        # Exception: if there is no Synth coverage (commodity assets like XAU),
        # fall through to carry-only signal if the edge is large enough.
        if not vol_data:
            edge_bps = (boros_fixed_rate - current_funding) * 10000
            if edge_bps >= self._carry_threshold(asset) and edge_bps >= BOROS_MIN_EDGE_BPS:
                # Pure carry signal — no Synth data, but edge is compelling on its own
                signal.signal_type = SignalType.SHORT_YU
                signal.edge_bps = edge_bps
                signal.confidence = CARRY_MIN_CONFIDENCE
                signal.vol_regime = "stable"
                signal.reasoning = (
                    f"Carry-only (no Synth coverage): funding {current_funding:.2%} "
                    f"< fixed {boros_fixed_rate:.2%} by {edge_bps:.0f}bps"
                )
                return signal
            signal.reasoning = "No volatility data available"
            return signal
        
        # Calculate vol regime
        vol_ratio = vol_data.vol_ratio
        vol_regime = vol_data.regime
        
        signal.vol_ratio = vol_ratio
        signal.vol_regime = vol_regime
        
        # Get directional bias from predictions
        direction_bias = 0.0
        if pred_data:
            direction_bias = pred_data.direction_bias
        signal.direction_bias = direction_bias
        
        # Check for liquidation catalysts
        liq_proximity = None
        if liq_data and current_price > 0:
            clusters = liq_data.get_high_prob_clusters(threshold=0.25)
            for cluster in clusters:
                distance_pct = abs(cluster['price_level'] - current_price) / current_price
                if distance_pct < 0.02:  # Within 2%
                    liq_proximity = cluster
                    break
        
        signal.liquidation_proximity = liq_proximity

        # === CORE SIGNAL LOGIC ===
        # Priority: liquidation cascade > vol expansion > vol contraction > carry trade

        # Case 1: Liquidation cascade imminent (highest priority)
        if liq_proximity:
            if liq_proximity['long_prob'] > liq_proximity['short_prob']:
                # Longs liquidated → price drop → funding goes negative
                signal.signal_type = SignalType.SHORT_YU
                signal.predicted_funding_apr = -abs(current_funding * 2)
                signal.confidence = min(liq_proximity['long_prob'] * 1.5, 0.95)
                signal.reasoning = (
                    f"Long liquidation cascade at {liq_proximity['price_change']:.1%} "
                    f"(prob: {liq_proximity['long_prob']:.0%})"
                )
                signal.expected_hold_hours = 12
            else:
                # Shorts liquidated → price rise → funding spikes positive
                # Guard: if current funding is too deeply negative, the ongoing carry
                # bleed while waiting for the cascade will exceed any realistic gain.
                # Skip this signal and let the carry strategy handle the position.
                if current_funding < LIQ_CATALYST_MAX_NEG_FUNDING:
                    signal.signal_type = SignalType.NO_POSITION
                    signal.reasoning = (
                        f"Liq catalyst LONG blocked: funding {current_funding:.2%} < "
                        f"{LIQ_CATALYST_MAX_NEG_FUNDING:.0%} floor — carry bleed too high "
                        f"(prob: {liq_proximity['short_prob']:.0%})"
                    )
                else:
                    signal.signal_type = SignalType.LONG_YU
                    signal.predicted_funding_apr = abs(current_funding * 3)
                    signal.confidence = min(liq_proximity['short_prob'] * 1.5, 0.95)
                    signal.reasoning = (
                        f"Short liquidation cascade at {liq_proximity['price_change']:.1%} "
                        f"(prob: {liq_proximity['short_prob']:.0%})"
                    )
                    signal.expected_hold_hours = 12

        # Case 2: Volatility expansion → funding will rise → LONG YU
        elif vol_regime == "expanding":
            # Multiplier scales with vol ratio: 1.3x → 1.5x funding, 2.0x → 3.0x funding
            multiplier = 1.5 + (vol_ratio - 1.3) * 2
            multiplier = max(multiplier, 1.2)

            predicted_funding = current_funding * multiplier

            # Strong directional trend amplifies expected funding move
            if abs(direction_bias) > 0.3:
                predicted_funding *= (1 + abs(direction_bias) * 0.5)

            signal.predicted_funding_apr = predicted_funding

            if predicted_funding > boros_fixed_rate:
                signal.signal_type = SignalType.LONG_YU
                signal.confidence = min((vol_ratio - 1.0) * 0.8, 0.9)
                signal.reasoning = (
                    f"Vol expanding ({vol_ratio:.2f}x), funding predicted to rise "
                    f"to {predicted_funding:.1%} vs fixed {boros_fixed_rate:.1%}"
                )
                signal.expected_hold_hours = 24
            else:
                signal.reasoning = (
                    f"Vol expanding ({vol_ratio:.2f}x) but predicted funding "
                    f"{predicted_funding:.1%} < fixed {boros_fixed_rate:.1%}"
                )

        # Case 3: Volatility contraction
        elif vol_regime == "contracting":
            if current_funding < 0:
                # Negative funding + contracting vol = market calming while longs are
                # being paid. Funding is expected to normalise toward zero. SHORT YU is
                # EXTRA profitable: we receive fixed AND the magnitude of the negative rate.
                spread_bps = (boros_fixed_rate - current_funding) * 10000  # both additive
                predicted_funding = 0.0  # expect normalisation, not further drop
                signal.predicted_funding_apr = predicted_funding
                signal.signal_type = SignalType.SHORT_YU
                signal.confidence = min((1.0 - vol_ratio) * 1.2, 0.9)
                signal.reasoning = (
                    f"Negative funding carry + contraction: spread {spread_bps:.0f}bps "
                    f"(fixed {boros_fixed_rate:.2%}, funding {current_funding:.2%}) "
                    f"vol contracting {vol_ratio:.2f}x, expect normalisation"
                )
                signal.expected_hold_hours = 10  # Shorter — negative funding resolves faster
            else:
                # Positive funding + contracting vol → funding predicted to fall → SHORT YU
                contraction_factor = max(0.3, vol_ratio)
                predicted_funding = current_funding * contraction_factor
                signal.predicted_funding_apr = predicted_funding

                if predicted_funding < boros_fixed_rate:
                    signal.signal_type = SignalType.SHORT_YU
                    signal.confidence = min((1.0 - vol_ratio) * 1.2, 0.9)
                    signal.reasoning = (
                        f"Vol contracting ({vol_ratio:.2f}x), funding predicted to fall "
                        f"to {predicted_funding:.1%} vs fixed {boros_fixed_rate:.1%}"
                    )
                    signal.expected_hold_hours = 36
                else:
                    signal.reasoning = (
                        f"Vol contracting ({vol_ratio:.2f}x) but predicted funding "
                        f"{predicted_funding:.1%} > fixed {boros_fixed_rate:.1%}"
                    )

        # Case 4: Stable vol regime — carry trade (positive or negative funding)
        else:
            if not CARRY_TRADE_ENABLED:
                signal.reasoning = f"Vol regime stable ({vol_ratio:.2f}x) — carry disabled"
            elif boros_fixed_rate < 0:
                # Negative fixed-rate market (e.g. SOL YU-HL).
                # LONG YU = pay the negative fixed rate (receive premium) + receive float.
                # P&L = (float − fixed) × notional × time.  Edge = float − fixed (both
                # additive since fixed is negative, so a 0% float vs -3.7% fixed = 370bps).
                long_carry_bps = (current_funding - boros_fixed_rate) * 10000
                if long_carry_bps >= self._carry_threshold(asset):
                    signal.signal_type = SignalType.LONG_YU_CARRY
                    signal.predicted_funding_apr = current_funding  # conservative: stable, no change expected
                    signal.confidence = min(long_carry_bps / 1000, CARRY_MAX_CONFIDENCE)
                    signal.edge_bps = long_carry_bps
                    signal.reasoning = (
                        f"Neg-rate carry LONG: float {current_funding:.2%} > fixed "
                        f"{boros_fixed_rate:.2%} by {long_carry_bps:.0f}bps "
                        f"(vol stable {vol_ratio:.2f}x)"
                    )
                    signal.expected_hold_hours = 48
                    self._apply_carry_modifiers(
                        signal, direction_bias, pred_data, vol_high_data, current_price
                    )
                    self._last_signal[asset] = signal
                    return signal
                else:
                    signal.reasoning = (
                        f"Vol stable ({vol_ratio:.2f}x), neg-rate LONG carry gap "
                        f"{long_carry_bps:.0f}bps < {self._carry_threshold(asset)}bps threshold"
                    )
            elif current_funding >= 0:
                # Standard positive carry: receive fixed, pay positive float
                carry_gap_bps = (boros_fixed_rate - current_funding) * 10000
                if carry_gap_bps >= self._carry_threshold(asset):
                    signal.signal_type = SignalType.SHORT_YU
                    signal.predicted_funding_apr = current_funding  # stable — no change expected
                    signal.confidence = min(carry_gap_bps / 1000, CARRY_MAX_CONFIDENCE)
                    signal.edge_bps = carry_gap_bps
                    signal.reasoning = (
                        f"Static carry: funding {current_funding:.2%} < fixed "
                        f"{boros_fixed_rate:.2%} by {carry_gap_bps:.0f}bps "
                        f"(vol stable at {vol_ratio:.2f}x)"
                    )
                    signal.expected_hold_hours = 48
                    self._apply_carry_modifiers(
                        signal, direction_bias, pred_data, vol_high_data, current_price
                    )
                    # Edge already set — skip the generic recalculation below
                    self._last_signal[asset] = signal
                    return signal
                else:
                    signal.reasoning = (
                        f"Vol regime stable ({vol_ratio:.2f}x), carry gap "
                        f"{carry_gap_bps:.0f}bps < {self._carry_threshold(asset)}bps threshold"
                    )
            else:
                # Negative funding carry: SHORT YU receives fixed + abs(negative float).
                # The spread is wider than any positive-funding carry trade. Funding is
                # expected to normalise toward zero (stable vol = no directional catalyst).
                neg_spread_bps = (boros_fixed_rate - current_funding) * 10000  # both additive
                if neg_spread_bps >= self._carry_threshold(asset):
                    signal.signal_type = SignalType.SHORT_YU
                    signal.predicted_funding_apr = current_funding  # conservative: stays negative
                    # Confidence scales with spread size (matching positive-carry formula).
                    # Using abs(funding)*10 was wrong — it penalised deeply-negative funding
                    # that actually makes SHORT YU MORE profitable, not less.
                    signal.confidence = min(neg_spread_bps / 1000, CARRY_MAX_CONFIDENCE)
                    signal.edge_bps = neg_spread_bps
                    signal.reasoning = (
                        f"Negative carry: funding {current_funding:.2%} + fixed "
                        f"{boros_fixed_rate:.2%} = {neg_spread_bps:.0f}bps spread "
                        f"(vol stable {vol_ratio:.2f}x, expect normalisation)"
                    )
                    signal.expected_hold_hours = 12  # Shorter hold for negative funding
                    self._apply_carry_modifiers(
                        signal, direction_bias, pred_data, vol_high_data, current_price
                    )
                    self._last_signal[asset] = signal
                    return signal
                else:
                    signal.reasoning = (
                        f"Vol stable ({vol_ratio:.2f}x), negative carry gap "
                        f"{neg_spread_bps:.0f}bps < {self._carry_threshold(asset)}bps threshold"
                    )

        # Calculate edge in basis points for regime-based signals
        if signal.signal_type == SignalType.LONG_YU:
            signal.edge_bps = (signal.predicted_funding_apr - boros_fixed_rate) * 10000
        elif signal.signal_type == SignalType.SHORT_YU:
            signal.edge_bps = (boros_fixed_rate - signal.predicted_funding_apr) * 10000

        self._last_signal[asset] = signal
        return signal
    
    def get_last_signal(self, asset: str) -> Optional[FundingSignal]:
        """Get last generated signal for asset"""
        return self._last_signal.get(asset)
    
    def get_synth_stats(self) -> Dict[str, Any]:
        """Get Synth API call statistics"""
        return self.synth.get_call_stats()
