"""
Synth Client Lite for Boros Trader
Minimal, rate-limited Synth client with realistic call budget
"""

import hashlib
import os
import json
import time
import threading
from pathlib import Path
from typing import Optional, Dict, Any, List
from dataclasses import dataclass, field
from datetime import datetime, timezone
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from ..config.settings import (
    SYNTH_DAILY_CALL_LIMIT,
    SYNTH_SOFT_WARNING_THRESHOLD,
    SYNTH_CACHE_TTL_VOLATILE_HOURS,
    SYNTH_CACHE_TTL_STABLE_HOURS,
    SYNTH_CACHE_TTL_HIGH_HOURS,
    SYNTH_WS_BACKUP_ENABLED,
    SYNTH_WS_BACKUP_FAIL_THRESHOLD,
    CACHE_DIR
)


# Thread-safe rate limiting
_rate_lock = threading.Lock()
_last_request_ts: float = 0.0
_call_count: int = 0
_call_date: str = ""
_COUNTER_FILE = CACHE_DIR / "boros_synth_calls.json"


def _load_counter():
    """Load persisted call counter from disk"""
    global _call_count, _call_date
    try:
        if _COUNTER_FILE.exists():
            data = json.loads(_COUNTER_FILE.read_text())
            _call_date = data.get("date", "")
            _call_count = data.get("count", 0)
    except Exception:
        pass


def _save_counter():
    """Persist call counter to disk"""
    try:
        _COUNTER_FILE.parent.mkdir(parents=True, exist_ok=True)
        _COUNTER_FILE.write_text(json.dumps({
            "date": _call_date,
            "count": _call_count
        }))
    except Exception:
        pass


def _check_daily_budget() -> bool:
    """Check if we still have budget, increment counter"""
    global _call_count, _call_date
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    
    with _rate_lock:
        if _call_date != today:
            _call_count = 0
            _call_date = today
        _call_count += 1
        _save_counter()
        
        # Soft warning at 80%
        if _call_count == int(SYNTH_DAILY_CALL_LIMIT * SYNTH_SOFT_WARNING_THRESHOLD / 100):
            print(f"[SYNTH WARNING] At 80% of daily budget ({_call_count}/{SYNTH_DAILY_CALL_LIMIT})")
        
        # Hard stop at 100%
        if _call_count > SYNTH_DAILY_CALL_LIMIT:
            print(f"[SYNTH ERROR] Daily limit reached ({SYNTH_DAILY_CALL_LIMIT}). Stopping.")
            return False
        
        return True


def get_daily_call_count() -> int:
    """Get current day's call count (re-reads from disk for accuracy)."""
    _load_counter()
    return _call_count


def get_calls_remaining() -> int:
    """Get remaining calls for today."""
    _load_counter()
    return max(0, SYNTH_DAILY_CALL_LIMIT - _call_count)


@dataclass
class VolatilityData:
    """Volatility forecast from Synth"""
    asset: str
    current_price: float
    forecast_future_avg_vol: float
    forecast_past_avg_vol: float
    realized_avg_vol: float
    timestamp: float = field(default_factory=time.time)
    
    @property
    def vol_ratio(self) -> float:
        """Forecast / Realized ratio"""
        if self.realized_avg_vol <= 0:
            return 1.0
        return self.forecast_future_avg_vol / self.realized_avg_vol
    
    @property
    def regime(self) -> str:
        """Volatility regime classification"""
        if self.vol_ratio > 1.3:
            return "expanding"
        elif self.vol_ratio < 0.8:
            return "contracting"
        return "stable"


@dataclass
class PredictionPercentiles:
    """Price prediction percentiles from Synth"""
    asset: str
    current_price: float
    percentiles: List[Dict[str, float]]  # e.g., [{"0.5": 45000}, {"0.75": 47000}]
    timestamp: float = field(default_factory=time.time)
    
    def get_percentile(self, p: float) -> Optional[float]:
        """Get specific percentile value (e.g., 0.5 for median)"""
        key = str(p)
        for pct_map in self.percentiles:
            if key in pct_map:
                return float(pct_map[key])
        return None
    
    @property
    def median_prediction(self) -> Optional[float]:
        return self.get_percentile(0.5)
    
    @property
    def direction_bias(self) -> float:
        """
        Directional bias on a -1 to +1 scale. Positive = bullish.
        Scaled so a 10% predicted move = ±1.0 (max signal).
        Clamped to [-1, 1] to prevent downstream amplification overflow.
        """
        median = self.median_prediction
        if not median or not self.current_price or self.current_price <= 0:
            return 0.0
        raw = (median - self.current_price) / self.current_price
        return max(-1.0, min(1.0, raw * 10))


@dataclass
class LiquidationData:
    """Liquidation probability levels from Synth"""
    asset: str
    current_price: float
    levels: List[Dict[str, Any]]  # Price change % and liquidation probabilities
    timestamp: float = field(default_factory=time.time)
    
    def get_high_prob_clusters(self, threshold: float = 0.25) -> List[Dict]:
        """Get liquidation clusters with probability > threshold"""
        clusters = []
        for level in self.levels:
            long_prob = level.get('long_liquidation_probability', {}).get('24', 0)
            short_prob = level.get('short_liquidation_probability', {}).get('24', 0)
            
            # Parse price_change (could be string like "-5%" or float)
            price_change_raw = level.get('price_change', 0)
            try:
                if isinstance(price_change_raw, str):
                    price_change = float(price_change_raw.replace('%', '')) / 100
                else:
                    price_change = float(price_change_raw)
            except (ValueError, TypeError):
                price_change = 0
            
            if long_prob > threshold or short_prob > threshold:
                clusters.append({
                    'price_change': price_change,
                    'price_level': self.current_price * (1 + price_change),
                    'long_prob': long_prob,
                    'short_prob': short_prob
                })
        return clusters


class SynthClientLite:
    """
    Minimal Synth client for Boros trader
    - 100 calls/day limit (realistic for active trading)
    - Tiered caching (6h volatile, 24h stable)
    - Focused on: volatility, predictions, liquidation data
    """
    
    BASE_URL = "https://api.synthdata.co"
    RATE_LIMIT_INTERVAL = 0.35  # seconds between requests
    
    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key or os.getenv("SYNTH_API_KEY", "")
        self.session = requests.Session()
        
        # Set up retries
        retry = Retry(
            total=3,
            backoff_factor=1,
            status_forcelist=[429, 500, 502, 503, 504]
        )
        self.session.mount("https://", HTTPAdapter(max_retries=retry))
        self.session.headers.update({"Authorization": f"Apikey {self.api_key}"})
        
        # Ensure cache dir exists
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
    
    def _get_cache_path(self, endpoint: str, params: Dict) -> Path:
        """Generate cache file path for request using a stable MD5 key."""
        stable_key = hashlib.md5(
            json.dumps(params, sort_keys=True).encode()
        ).hexdigest()
        safe_endpoint = endpoint.strip("/").replace("/", "_")
        return CACHE_DIR / f"synth_{safe_endpoint}_{stable_key}.json"
    
    def _load_cache(self, cache_path: Path, ttl_hours: int) -> Optional[Dict]:
        """Load cached response if still valid"""
        try:
            if not cache_path.exists():
                return None
            
            # Check TTL
            age_hours = (time.time() - cache_path.stat().st_mtime) / 3600
            if age_hours > ttl_hours:
                return None
            
            return json.loads(cache_path.read_text())
        except Exception:
            return None
    
    def _save_cache(self, cache_path: Path, data: Dict):
        """Save response to cache"""
        try:
            cache_path.write_text(json.dumps(data, indent=2))
        except Exception:
            pass
    
    def _get_ttl(self, vol_regime: str = "stable") -> int:
        """Get cache TTL based on volatility regime"""
        if vol_regime == "expanding":
            return SYNTH_CACHE_TTL_VOLATILE_HOURS
        return SYNTH_CACHE_TTL_STABLE_HOURS
    
    def _make_request(self, endpoint: str, params: Dict, cache_ttl: int = 24) -> Dict:
        """Make rate-limited API request with caching"""
        cache_path = self._get_cache_path(endpoint, params)
        
        # Check cache first
        cached = self._load_cache(cache_path, cache_ttl)
        if cached:
            return cached
        
        # Check budget
        if not _check_daily_budget():
            raise RuntimeError(f"Synth daily call limit reached ({SYNTH_DAILY_CALL_LIMIT})")
        
        # Rate limiting
        global _last_request_ts
        with _rate_lock:
            elapsed = time.monotonic() - _last_request_ts
            if elapsed < self.RATE_LIMIT_INTERVAL:
                time.sleep(self.RATE_LIMIT_INTERVAL - elapsed)
            _last_request_ts = time.monotonic()
        
        # Make request
        url = f"{self.BASE_URL}{endpoint}"
        response = self.session.get(url, params=params, timeout=30)
        response.raise_for_status()
        data = response.json()
        
        # Cache response
        self._save_cache(cache_path, data)
        
        return data
    
    def get_volatility(self, asset: str, prompt_name: str = "low") -> VolatilityData:
        """
        Get volatility forecast.
        prompt_name: "low"  = 24h forecast (standard, 1h cache)
                     "high" = 1h  forecast (active positions, 30min cache)
        """
        ttl = (
            SYNTH_CACHE_TTL_HIGH_HOURS
            if prompt_name == "high"
            else self._get_ttl("stable")
        )
        data = self._make_request(
            "/insights/volatility",
            {"asset": asset, "prompt_name": prompt_name, "days": 14, "limit": 10},
            cache_ttl=ttl
        )
        
        ff = data.get("forecast_future", {})
        fp = data.get("forecast_past", {})
        rl = data.get("realized", {})
        
        return VolatilityData(
            asset=asset,
            current_price=data.get("current_price", 0),
            forecast_future_avg_vol=ff.get("average_volatility", 0),
            forecast_past_avg_vol=fp.get("average_volatility", 0),
            realized_avg_vol=rl.get("average_volatility", 0)
        )
    
    def get_prediction_percentiles(self, asset: str, prompt_name: str = "low") -> PredictionPercentiles:
        """
        Get price prediction percentiles
        prompt_name: "low" = 24h forecast, "high" = 1h forecast
        """
        data = self._make_request(
            "/insights/prediction-percentiles",
            {"asset": asset, "prompt_name": prompt_name, "days": 14, "limit": 10},
            cache_ttl=self._get_ttl("stable")
        )
        
        percentiles = []
        if "forecast_future" in data and "percentiles" in data["forecast_future"]:
            percentiles = data["forecast_future"]["percentiles"]
        
        return PredictionPercentiles(
            asset=asset,
            current_price=data.get("current_price", 0),
            percentiles=percentiles
        )
    
    def get_liquidation(self, asset: str, prompt_name: str = "low") -> LiquidationData:
        """
        Get liquidation probability levels.
        prompt_name: "low" = 24h forecast.
        On 3+ consecutive REST failures, falls back to Synth WebSocket if enabled.
        """
        if not hasattr(self, "_liq_fail_count"):
            self._liq_fail_count = {}
        try:
            data = self._make_request(
                "/insights/liquidation",
                {"asset": asset, "prompt_name": prompt_name, "days": 14, "limit": 10},
                cache_ttl=6
            )
            self._liq_fail_count[asset] = 0
            return LiquidationData(
                asset=asset,
                current_price=data.get("current_price", 0),
                levels=data.get("data", [])
            )
        except Exception as e:
            self._liq_fail_count[asset] = self._liq_fail_count.get(asset, 0) + 1
            if (SYNTH_WS_BACKUP_ENABLED
                    and self._liq_fail_count[asset] >= SYNTH_WS_BACKUP_FAIL_THRESHOLD):
                try:
                    from .synth_ws_backup import get_synth_liq_ws_backup
                    backup = get_synth_liq_ws_backup(asset)
                    if backup:
                        print(f"[Synth] Using WS backup for {asset} liq (REST failed {self._liq_fail_count[asset]}x)")
                        return LiquidationData(
                            asset=asset,
                            current_price=backup.get("current_price", 0),
                            levels=backup.get("data", [])
                        )
                except Exception as ws_err:
                    print(f"[Synth] WS backup failed for {asset}: {ws_err}")
            raise
    
    def get_call_stats(self) -> Dict[str, Any]:
        """Get current call statistics"""
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        global _call_date, _call_count
        
        # Reset if new day
        if _call_date != today:
            _call_count = 0
            _call_date = today
        
        return {
            "calls_today": _call_count,
            "daily_limit": SYNTH_DAILY_CALL_LIMIT,
            "remaining": get_calls_remaining(),
            "percentage": (_call_count / SYNTH_DAILY_CALL_LIMIT * 100) if SYNTH_DAILY_CALL_LIMIT > 0 else 0
        }


# Initialize counter on module load
_load_counter()
