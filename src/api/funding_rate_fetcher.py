"""
Funding Rate Fetcher
Fetches real-time funding rates from perp venues for BTC and ETH.

Active sources (no geo-blocking, free):
  1. Hyperliquid  — authoritative oracle for HL Boros markets (WS primary, REST fallback)
  2. HL predictedFundings — batch endpoint: HL + Binance + Bybit in one call (5-min cache)

Shelved:
  - Binance direct (fapi.binance.com) — geo-block risk from US IPs
  - CoinGlass — $29/month; add COINGLASS_API_KEY to .env when ready
"""

import os
import time
import requests
import json
from typing import Optional, Dict, List
from dataclasses import dataclass
from datetime import datetime


@dataclass
class FundingRate:
    """Funding rate data for a specific asset/venue"""
    asset: str
    venue: str
    funding_rate_1h: float
    funding_rate_8h: float
    funding_rate_annualized: float
    next_funding_time: Optional[datetime]
    timestamp: float

    @property
    def direction(self) -> str:
        """Funding direction indicator"""
        if self.funding_rate_annualized > 0.1:    # > 10% APR
            return "longs_pay"
        elif self.funding_rate_annualized < -0.1:  # < -10% APR
            return "shorts_pay"
        return "neutral"


# Sanity bound: reject any annualized funding rate beyond ±100%.
# Protects against API glitches or parsing errors that would cause
# absurd edge calculations and immediate entries on phantom signals.
MAX_FUNDING_RATE_ABS = 1.0  # 100% annualized

# Module-level cache for the HL predictedFundings batch response
_hl_predicted_cache: Dict = {}
_hl_predicted_cache_ts: float = 0.0
_HL_PREDICTED_CACHE_SEC = 300  # 5-minute cache


class FundingRateFetcher:
    """
    Fetch funding rates from multiple perp venues.

    Each Boros YU market references a specific venue's funding rate as its
    oracle. Always request the matching venue's rate, not an average, when
    computing signal edge against the Boros fixed rate.
    """

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({"Content-Type": "application/json"})

    # ------------------------------------------------------------------
    # Per-venue fetchers
    # ------------------------------------------------------------------

    # Hyperliquid uses different tickers for some assets than Boros/Synth naming.
    _HL_TICKER_MAP: Dict[str, str] = {
        "XAU": "PAXG",   # PAX Gold token perp on Hyperliquid (not "GOLD" which doesn't exist)
        "XAG": "SILVER", # Silver futures are named SILVER on Hyperliquid
    }

    def _get_hl_ws_client(self):
        """Lazy import to avoid circular deps and optional HL WS."""
        try:
            from .hl_websocket import get_hl_ws_client
            return get_hl_ws_client()
        except Exception:
            return None

    def get_hyperliquid_funding(self, asset: str, force_refresh: bool = False) -> Optional[FundingRate]:
        """Fetch current funding rate from Hyperliquid using the 8h settlement rate.

        Args:
            force_refresh: If True, skip WS cache and always hit REST API.
                           Used for pre-entry live funding verification.

        Prefers HL WebSocket cache when available and fresh; falls back to REST
        when cache is stale or disconnected.
        Uses metaAndAssetCtxs (ctx.funding = next 8h settlement amount) rather than
        fundingHistory (instantaneous 1h rates). The 8h settlement rate is:
          - What the Boros oracle actually accumulates for settlement
          - Far more stable than 1h history (less false entries/exits)
        Annualised: rate_8h * 3 * 365 (3 settlements/day * 365 days).
        """
        try:
            hl_client = self._get_hl_ws_client() if not force_refresh else None
            if hl_client:
                ent = hl_client.get_cached_funding(asset)
                if ent:
                    annualized = ent.funding_8h * 3 * 365
                    if abs(annualized) > MAX_FUNDING_RATE_ABS:
                        print(f"[FundingRate] {asset} WS rate rejected: {annualized:.2%} exceeds "
                              f"±{MAX_FUNDING_RATE_ABS:.0%} sanity bound")
                        return None
                    return FundingRate(
                        asset=asset,
                        venue="Hyperliquid",
                        funding_rate_1h=ent.funding_8h / 8,
                        funding_rate_8h=ent.funding_8h,
                        funding_rate_annualized=annualized,
                        next_funding_time=None,
                        timestamp=ent.timestamp,
                    )
            hl_coin = self._HL_TICKER_MAP.get(asset, asset)
            response = self.session.post(
                "https://api.hyperliquid.xyz/info",
                json={"type": "metaAndAssetCtxs"},
                timeout=10
            )
            response.raise_for_status()
            data = response.json()

            universe = data[0].get("universe", [])
            asset_ctxs = data[1]

            # Find the coin index
            coin_idx = next(
                (i for i, u in enumerate(universe) if u.get("name") == hl_coin),
                None
            )
            if coin_idx is None:
                print(f"[FundingRate] Hyperliquid: {hl_coin} not found in universe")
                return None

            ctx = asset_ctxs[coin_idx]
            # ctx.funding = next 8h settlement rate (fraction of position size)
            funding_8h = float(ctx.get("funding", 0))
            annualized  = funding_8h * 3 * 365  # 3 settlements/day * 365 days

            if abs(annualized) > MAX_FUNDING_RATE_ABS:
                print(f"[FundingRate] {asset} REST rate rejected: {annualized:.2%} exceeds "
                      f"±{MAX_FUNDING_RATE_ABS:.0%} sanity bound")
                return None

            return FundingRate(
                asset=asset,
                venue="Hyperliquid",
                funding_rate_1h=funding_8h / 8,   # approximate 1h equivalent
                funding_rate_8h=funding_8h,
                funding_rate_annualized=annualized,
                next_funding_time=None,
                timestamp=datetime.now().timestamp()
            )
        except Exception as e:
            print(f"[FundingRate] Hyperliquid fetch failed for {asset}: {e}")
            return None

    def get_okx_funding(self, asset: str) -> Optional[FundingRate]:
        """Fetch current funding rate from OKX (8-hour funding)."""
        try:
            inst_id = f"{asset}-USDT-SWAP"
            response = self.session.get(
                f"https://www.okx.com/api/v5/public/funding-rate?instId={inst_id}",
                timeout=10
            )
            response.raise_for_status()
            data = response.json()

            if data.get("code") != "0" or not data.get("data"):
                return None

            funding_data = data["data"][0]
            funding_rate = float(funding_data.get("fundingRate", 0))
            annualized = funding_rate * 1095  # 8h → annual (3 × 365)

            return FundingRate(
                asset=asset,
                venue="OKX",
                funding_rate_1h=funding_rate / 8,
                funding_rate_8h=funding_rate,
                funding_rate_annualized=annualized,
                next_funding_time=None,
                timestamp=datetime.now().timestamp()
            )
        except Exception as e:
            print(f"[FundingRate] OKX fetch failed for {asset}: {e}")
            return None

    def get_bybit_funding(self, asset: str) -> Optional[FundingRate]:
        """
        Fetch current funding rate from Bybit (8-hour funding).
        Endpoint: GET /v5/market/tickers?category=linear&symbol=BTCUSDT
        No auth required. Note: Bybit may geo-restrict certain IP ranges.
        """
        try:
            symbol = f"{asset}USDT"
            response = self.session.get(
                "https://api.bybit.com/v5/market/tickers",
                params={"category": "linear", "symbol": symbol},
                timeout=10
            )
            if response.status_code == 403:
                # Bybit geo-blocks some IP ranges — skip silently
                return None
            response.raise_for_status()
            data = response.json()

            if data.get("retCode") != 0 or not data.get("result", {}).get("list"):
                return None

            ticker       = data["result"]["list"][0]
            funding_rate = float(ticker.get("fundingRate", 0))
            annualized   = funding_rate * 1095  # 8h → annual

            return FundingRate(
                asset=asset,
                venue="Bybit",
                funding_rate_1h=funding_rate / 8,
                funding_rate_8h=funding_rate,
                funding_rate_annualized=annualized,
                next_funding_time=None,
                timestamp=datetime.now().timestamp()
            )
        except Exception as e:
            print(f"[FundingRate] Bybit fetch failed for {asset}: {e}")
            return None

    def get_binance_funding(self, asset: str) -> Optional[FundingRate]:
        """
        Fetch funding rate from Binance (shelved — geo-block risk from US IPs).
        Kept for future use when running on a non-US server.
        """
        try:
            symbol = f"{asset}USDT"
            response = self.session.get(
                f"https://fapi.binance.com/fapi/v1/fundingRate?symbol={symbol}&limit=1",
                timeout=10
            )
            response.raise_for_status()
            data = response.json()

            if not data:
                return None

            latest = data[0]
            funding_rate = float(latest.get("fundingRate", 0))
            annualized = funding_rate * 1095  # 8h → annual

            return FundingRate(
                asset=asset,
                venue="Binance",
                funding_rate_1h=funding_rate / 8,
                funding_rate_8h=funding_rate,
                funding_rate_annualized=annualized,
                next_funding_time=None,
                timestamp=datetime.now().timestamp()
            )
        except Exception as e:
            print(f"[FundingRate] Binance fetch failed for {asset}: {e}")
            return None

    # ------------------------------------------------------------------
    # Batch endpoint: HL predictedFundings (HL + Binance + Bybit in one call)
    # ------------------------------------------------------------------

    def get_hl_predicted_fundings(self) -> Dict[str, List[Dict]]:
        """
        Fetch Hyperliquid's predicted funding rates for all assets.

        Returns a single batch response covering Hyperliquid, Binance, and
        Bybit predicted rates — one unauthenticated POST, cached 5 minutes.

        Response structure:
          {
            "BTC": [
              {"venue": "Hyperliquid", "fundingRate": 0.0001},
              {"venue": "Binance",     "fundingRate": 0.0001},
              {"venue": "Bybit",       "fundingRate": 0.0001},
            ],
            "ETH": [...],
            ...
          }

        The Binance rate here comes from HL's oracle feed — no direct Binance
        API call is made, so there is no geo-block risk.
        """
        global _hl_predicted_cache, _hl_predicted_cache_ts

        if time.time() - _hl_predicted_cache_ts < _HL_PREDICTED_CACHE_SEC and _hl_predicted_cache:
            return _hl_predicted_cache

        try:
            response = self.session.post(
                "https://api.hyperliquid.xyz/info",
                json={"type": "predictedFundings"},
                timeout=10
            )
            response.raise_for_status()
            raw = response.json()

            # Normalize into {coin: [{venue, fundingRate}]} structure.
            # API format: [coin, [[venue, rate_obj_or_float], ...]]
            # rate_obj may be a plain float OR a dict like:
            #   {"fundingRate": "0.0000024", "nextFundingTime": ..., "fundingIntervalHours": N}
            result: Dict[str, List[Dict]] = {}
            for item in raw:
                if isinstance(item, list) and len(item) == 2:
                    coin = item[0]
                    venue_rates = item[1]
                    entries = []
                    for vr in venue_rates:
                        if not (isinstance(vr, list) and len(vr) == 2):
                            continue
                        venue_name, rate_val = vr[0], vr[1]
                        # rate_val is either a float/str or a dict with fundingRate key.
                        # Some venues return null fundingRate for unsupported assets — skip.
                        if isinstance(rate_val, dict):
                            fr_raw = rate_val.get("fundingRate")
                            if fr_raw is None:
                                continue
                            raw_rate = float(fr_raw)
                            interval = int(rate_val.get("fundingIntervalHours") or 1)
                        else:
                            if rate_val is None:
                                continue
                            raw_rate = float(rate_val)
                            interval = 1  # assume hourly if plain value
                        entries.append({
                            "venue":       venue_name,
                            "fundingRate": raw_rate,
                            "intervalHours": interval,
                        })
                    result[coin] = entries

            _hl_predicted_cache = result
            _hl_predicted_cache_ts = time.time()
            return result

        except Exception as e:
            print(f"[FundingRate] HL predictedFundings fetch failed: {e}")
            return _hl_predicted_cache  # return stale cache on failure

    def get_predicted_funding_for_asset(self, asset: str) -> Dict[str, float]:
        """
        Get predicted funding rates from HL batch endpoint for a specific asset.

        Returns: {"Hyperliquid": 0.0823, "Binance": 0.0791, "Bybit": 0.0810}
        Values are annualized APR (multiplied from the raw hourly HL rate).
        """
        batch = self.get_hl_predicted_fundings()
        asset_data = batch.get(asset, [])

        result = {}
        for entry in asset_data:
            venue      = entry.get("venue", "")
            raw_rate   = float(entry.get("fundingRate", 0))
            interval_h = int(entry.get("intervalHours", 1))
            # Annualize: periods_per_year = 8760 / interval_hours
            annualized = raw_rate * (8760 / interval_h)
            if abs(annualized) > MAX_FUNDING_RATE_ABS:
                print(f"[FundingRate] {asset} predicted rate from {venue} rejected: "
                      f"{annualized:.2%} exceeds ±{MAX_FUNDING_RATE_ABS:.0%} sanity bound")
                continue
            result[venue] = annualized

        return result

    # ------------------------------------------------------------------
    # Aggregation helpers
    # ------------------------------------------------------------------

    def get_all_funding_rates(
        self,
        asset: str,
        venue: Optional[str] = None,
        force_refresh: bool = False,
    ) -> List[FundingRate]:
        """
        Fetch funding rates from active venues.

        Args:
            asset: Asset ticker (BTC, ETH).
            venue: If provided, return ONLY the rate for this specific venue.
                   Use this when the Boros market oracle is a specific exchange
                   (e.g. 'Hyperliquid' for YU-BTC-HL markets).

        Returns:
            List of FundingRate objects. When venue is specified, the list
            contains at most one entry — the authoritative rate for that venue.
        """
        rates: List[FundingRate] = []

        # When a specific venue is requested, fetch only that one
        # HL only — our markets settle against HL oracle.
        if venue:
            venue_lower = venue.lower()
            fetcher_map = {
                "hyperliquid": lambda: self.get_hyperliquid_funding(asset, force_refresh=force_refresh),
                "binance":     lambda: self.get_binance_funding(asset),
            }
            fetch_fn = fetcher_map.get(venue_lower)
            if fetch_fn:
                rate = fetch_fn()
                if rate:
                    rate.asset = asset
                    rates.append(rate)
            return rates

        # Default: HL only — our markets settle against HL oracle; no cross-venue.
        hl_rate = self.get_hyperliquid_funding(asset, force_refresh=force_refresh)
        if hl_rate:
            hl_rate.asset = asset
            rates.append(hl_rate)

        if not rates:
            print(f"[FundingRate] No funding data available for {asset}")

        return rates

    def get_average_funding(self, asset: str) -> Optional[float]:
        """Get average funding rate across all active venues."""
        rates = self.get_all_funding_rates(asset)
        if not rates:
            return None
        return sum(r.funding_rate_annualized for r in rates) / len(rates)

    def get_venue_funding(self, asset: str, venue: str, force_refresh: bool = False) -> Optional[float]:
        """
        Get the funding rate for a specific venue (annualized APR).
        Returns None if the venue is unavailable.
        """
        rates = self.get_all_funding_rates(asset, venue=venue, force_refresh=force_refresh)
        if not rates:
            return None
        return rates[0].funding_rate_annualized

    def get_best_venue(self, asset: str, side: str = "short") -> Optional[str]:
        """
        Get best venue for opening a position.
        side 'short' → want highest funding (longs pay us most).
        side 'long'  → want lowest funding (shorts pay us most).
        """
        rates = self.get_all_funding_rates(asset)
        if not rates:
            return None

        if side == "short":
            best = max(rates, key=lambda r: r.funding_rate_annualized)
        else:
            best = min(rates, key=lambda r: r.funding_rate_annualized)

        return best.venue

    def get_coinglass_funding(self, asset: str) -> Optional[FundingRate]:
        """
        Fetch OI-weighted funding rate from CoinGlass (requires paid API key).
        Set COINGLASS_API_KEY in .env to enable. Hobbyist plan: $29/month.
        """
        api_key = os.getenv("COINGLASS_API_KEY", "")
        if not api_key:
            return None

        try:
            response = self.session.get(
                "https://open-api.coinglass.com/api/futures/funding-rate/exchange-list",
                headers={"CG-API-KEY": api_key},
                params={"symbol": asset},
                timeout=10
            )
            response.raise_for_status()
            data = response.json()

            if not data or "data" not in data:
                return None

            # Use the first exchange entry as aggregate reference
            exchange_data = data["data"][0] if data["data"] else {}
            funding_rate = float(exchange_data.get("fundingRate", 0))
            annualized = funding_rate * 1095

            return FundingRate(
                asset=asset,
                venue="CoinGlass",
                funding_rate_1h=funding_rate / 8,
                funding_rate_8h=funding_rate,
                funding_rate_annualized=annualized,
                next_funding_time=None,
                timestamp=datetime.now().timestamp()
            )
        except Exception:
            return None
