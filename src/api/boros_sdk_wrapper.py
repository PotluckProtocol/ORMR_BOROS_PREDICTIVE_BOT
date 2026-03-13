"""
Boros SDK Python Wrapper
HTTP client to communicate with Node.js SDK bridge
"""

import requests
import json
import time
from typing import Optional, List, Dict, Any
from dataclasses import dataclass
from urllib.parse import urljoin

from ..config.settings import (
    BOROS_SDK_BRIDGE_URL, BOROS_SDK_BRIDGE_TIMEOUT,
    BOROS_API_BASE_URL, BOROS_WALLET_ADDRESS, BOROS_ACCOUNT_ID,
    SDK_BRIDGE_API_KEY,
)


@dataclass
class BorosMarket:
    """Boros YU (Yield Unit) market"""
    market_id: str
    underlying: str
    venue: str
    fixed_rate: float       # Annualized fixed rate you pay/receive (markApr / impliedApr)
    current_funding_rate: float  # Current floating rate
    maturity_days: int
    collateral_asset: str
    total_liquidity: float
    numeric_market_id: int = 0  # Numeric SDK ID — required for getMarketData() and order book
    market_acc: str = ""        # Packed on-chain marketAcc — required for live placeOrder/close

    @property
    def funding_premium(self) -> float:
        """Difference between fixed and funding"""
        return self.fixed_rate - self.current_funding_rate

    @property
    def edge_long_yu(self) -> float:
        """Edge for going LONG YU (pay fixed, receive floating)"""
        return self.current_funding_rate - self.fixed_rate

    @property
    def edge_short_yu(self) -> float:
        """Edge for going SHORT YU (receive fixed, pay floating)"""
        return self.fixed_rate - self.current_funding_rate


@dataclass
class BorosPosition:
    """Active position on Boros"""
    position_id: str
    market_id: str
    side: str  # 'LONG' or 'SHORT'
    size: float
    entry_fixed_rate: float
    margin: float
    unrealized_pnl: float
    open_time: int


@dataclass
class OnchainPosition:
    """On-chain position from Boros REST API (/v1/pnl/positions).

    All PNL/size values are 18-decimal BigInt strings from the API.
    The properties convert to float USD for easy consumption.
    """
    market_id: int
    market_acc: str
    notional_size_raw: str      # 18-decimal BigInt string (negative = SHORT)
    fixed_apr: float            # fixedApr (f field / 1e18)
    trade_pnl_raw: str          # tradePnl — PNL from opening/closing at different implied APRs
    cumulative_pnl_raw: str     # cumulativePnl — total realized PNL
    event_index: int = 0
    block_timestamp: int = 0

    @property
    def side(self) -> str:
        try:
            return "SHORT" if float(self.notional_size_raw) < 0 else "LONG"
        except (ValueError, TypeError):
            return "UNKNOWN"

    @property
    def notional_usd(self) -> float:
        try:
            return abs(float(self.notional_size_raw)) / 1e18
        except (ValueError, TypeError):
            return 0.0

    @property
    def trade_pnl_usd(self) -> float:
        try:
            return float(self.trade_pnl_raw) / 1e18
        except (ValueError, TypeError):
            return 0.0

    @property
    def cumulative_pnl_usd(self) -> float:
        try:
            return float(self.cumulative_pnl_raw) / 1e18
        except (ValueError, TypeError):
            return 0.0


@dataclass
class CollateralSummary:
    """Per-market collateral state from /v1/collaterals/summary.

    Includes margin, PNL, and position details for a single market account.
    """
    market_acc: str
    market_id: int
    token_id: int
    is_cross: bool
    side: str                   # 'LONG', 'SHORT', or 'NONE'
    notional_size_raw: str
    net_balance_raw: str
    available_balance_raw: str
    initial_margin_raw: str
    maint_margin_raw: str
    margin_ratio: float
    unrealised_pnl_raw: str
    rate_settlement_pnl_raw: str
    fixed_apr: float
    mark_apr: float
    liquidation_apr: float
    settled_pct: float          # settledProgressPercentage

    @property
    def notional_usd(self) -> float:
        try:
            return abs(float(self.notional_size_raw)) / 1e18
        except (ValueError, TypeError):
            return 0.0

    @property
    def net_balance_usd(self) -> float:
        try:
            return float(self.net_balance_raw) / 1e18
        except (ValueError, TypeError):
            return 0.0

    @property
    def unrealised_pnl_usd(self) -> float:
        try:
            return float(self.unrealised_pnl_raw) / 1e18
        except (ValueError, TypeError):
            return 0.0

    @property
    def rate_settlement_pnl_usd(self) -> float:
        try:
            return float(self.rate_settlement_pnl_raw) / 1e18
        except (ValueError, TypeError):
            return 0.0

    @property
    def has_position(self) -> bool:
        return self.notional_usd > 0


@dataclass
class ClosedPositionSummary:
    """Per-market closed position summary from /v1/pnl/closed-positions."""
    market_id: int
    market_acc: str
    token_id: int
    trade_pnl_raw: str
    settlement_pnl_raw: str
    total_pnl_raw: str
    max_capital_raw: str
    pnl_percentage: float
    status: str

    @property
    def trade_pnl_usd(self) -> float:
        try:
            return float(self.trade_pnl_raw) / 1e18
        except (ValueError, TypeError):
            return 0.0

    @property
    def settlement_pnl_usd(self) -> float:
        try:
            return float(self.settlement_pnl_raw) / 1e18
        except (ValueError, TypeError):
            return 0.0

    @property
    def total_pnl_usd(self) -> float:
        try:
            return float(self.total_pnl_raw) / 1e18
        except (ValueError, TypeError):
            return 0.0


class BorosRestAPI:
    """Direct client for Boros REST API (https://api.boros.finance/core).

    Used for READ operations: position tracking, PNL queries, collateral.
    Does not require wallet signing — all endpoints are public reads
    authenticated by wallet address.
    """

    # Market ID → asset symbol mapping
    MARKET_ASSETS: Dict[int, str] = {
        41: "ETH",
        58: "SOL",
        60: "BTC",
        64: "XAU",
    }

    def __init__(
        self,
        base_url: str = None,
        wallet_address: str = None,
        account_id: int = None,
        timeout: int = 15,
    ):
        self.base_url = (base_url or BOROS_API_BASE_URL).rstrip("/")
        self.wallet = wallet_address or BOROS_WALLET_ADDRESS
        self.account_id = account_id if account_id is not None else BOROS_ACCOUNT_ID
        self.timeout = timeout
        self.session = requests.Session()

    def _get(self, path: str, params: Dict[str, Any] = None) -> Any:
        url = f"{self.base_url}{path}"
        resp = self.session.get(url, params=params, timeout=self.timeout)
        resp.raise_for_status()
        return resp.json()

    # ------------------------------------------------------------------
    # Collateral / live positions
    # ------------------------------------------------------------------

    def get_collateral_summary(self) -> List[CollateralSummary]:
        """GET /v1/collaterals/summary — live positions, margins, unrealised PNL.

        This is the source of truth matching the Boros UI.
        Returns one CollateralSummary per isolated market with an active position.
        """
        data = self._get("/v1/collaterals/summary", {
            "userAddress": self.wallet,
            "accountId": self.account_id,
        })

        results: List[CollateralSummary] = []
        for coll in data.get("collaterals", []):
            token_id = coll.get("tokenId", 0)

            for iso in coll.get("isolatedPositions", []):
                for mp in iso.get("marketPositions", []):
                    notional = mp.get("notionalSize", "0")
                    if notional == "0" or notional == "":
                        continue
                    side_num = mp.get("side", -1)
                    side = "LONG" if side_num == 0 else ("SHORT" if side_num == 1 else "NONE")
                    pnl = mp.get("pnl", {})

                    results.append(CollateralSummary(
                        market_acc=iso.get("marketAcc", ""),
                        market_id=mp.get("marketId", 0),
                        token_id=token_id,
                        is_cross=False,
                        side=side,
                        notional_size_raw=notional,
                        net_balance_raw=iso.get("netBalance", "0"),
                        available_balance_raw=iso.get("availableBalance", "0"),
                        initial_margin_raw=mp.get("initialMargin", "0"),
                        maint_margin_raw=mp.get("maintMargin", "0"),
                        margin_ratio=iso.get("marginRatio", 0),
                        unrealised_pnl_raw=pnl.get("unrealisedPnl", "0"),
                        rate_settlement_pnl_raw=pnl.get("rateSettlementPnl", "0"),
                        fixed_apr=mp.get("fixedApr", 0),
                        mark_apr=mp.get("markApr", 0),
                        liquidation_apr=mp.get("liquidationApr", 0),
                        settled_pct=mp.get("settledProgressPercentage", 0),
                    ))

            # Cross positions
            cross = coll.get("crossPosition", {})
            for mp in cross.get("marketPositions", []):
                notional = mp.get("notionalSize", "0")
                if notional == "0" or notional == "":
                    continue
                side_num = mp.get("side", -1)
                side = "LONG" if side_num == 0 else ("SHORT" if side_num == 1 else "NONE")
                pnl = mp.get("pnl", {})

                results.append(CollateralSummary(
                    market_acc=cross.get("marketAcc", ""),
                    market_id=mp.get("marketId", 0),
                    token_id=token_id,
                    is_cross=True,
                    side=side,
                    notional_size_raw=notional,
                    net_balance_raw=cross.get("netBalance", "0"),
                    available_balance_raw=cross.get("availableBalance", "0"),
                    initial_margin_raw=mp.get("initialMargin", "0"),
                    maint_margin_raw=mp.get("maintMargin", "0"),
                    margin_ratio=cross.get("marginRatio", 0),
                    unrealised_pnl_raw=pnl.get("unrealisedPnl", "0"),
                    rate_settlement_pnl_raw=pnl.get("rateSettlementPnl", "0"),
                    fixed_apr=mp.get("fixedApr", 0),
                    mark_apr=mp.get("markApr", 0),
                    liquidation_apr=mp.get("liquidationApr", 0),
                    settled_pct=mp.get("settledProgressPercentage", 0),
                ))

        return results

    def get_collateral_balances(self) -> Dict[int, float]:
        """Get net balance per tokenId (total across isolated + cross).

        Returns {tokenId: balance_usd}. Useful for tracking total capital.
        """
        data = self._get("/v1/collaterals/summary", {
            "userAddress": self.wallet,
            "accountId": self.account_id,
        })
        balances: Dict[int, float] = {}
        for coll in data.get("collaterals", []):
            token_id = coll.get("tokenId", 0)
            raw = coll.get("totalNetBalance", "0")
            try:
                balances[token_id] = float(raw) / 1e18
            except (ValueError, TypeError):
                pass
        return balances

    # ------------------------------------------------------------------
    # PNL queries
    # ------------------------------------------------------------------

    def get_active_positions(self) -> List[OnchainPosition]:
        """GET /v1/pnl/positions — all active positions with PNL.

        Filters to our wallet. Returns positions with notionalSize != 0.
        """
        data = self._get("/v1/pnl/positions", {
            "root": self.wallet,
            "accountId": self.account_id,
        })

        results: List[OnchainPosition] = []
        for p in data.get("results", []):
            notional = p.get("notionalSize", p.get("s", "0"))
            if notional == "0":
                continue
            fixed_raw = p.get("f", "0")
            try:
                fixed_apr = float(fixed_raw) / 1e18
            except (ValueError, TypeError):
                fixed_apr = 0.0

            results.append(OnchainPosition(
                market_id=p.get("marketId", 0),
                market_acc=p.get("marketAcc", ""),
                notional_size_raw=str(notional),
                fixed_apr=fixed_apr,
                trade_pnl_raw=str(p.get("pnl", "0")),
                cumulative_pnl_raw=str(p.get("cumulativePnl", "0")),
                event_index=p.get("eventIndex", 0),
                block_timestamp=p.get("blockTimestamp", 0),
            ))
        return results

    def get_closed_positions(self) -> List[ClosedPositionSummary]:
        """GET /v1/pnl/closed-positions — closed position PNL summaries."""
        data = self._get("/v1/pnl/closed-positions", {
            "root": self.wallet,
            "accountId": self.account_id,
            "status": "closed",
        })

        results: List[ClosedPositionSummary] = []
        for p in data.get("results", []):
            results.append(ClosedPositionSummary(
                market_id=p.get("marketId", 0),
                market_acc=p.get("marketAcc", ""),
                token_id=p.get("tokenId", 0),
                trade_pnl_raw=str(p.get("tradePnl", "0")),
                settlement_pnl_raw=str(p.get("settlementPnl", "0")),
                total_pnl_raw=str(p.get("totalPnl", "0")),
                max_capital_raw=str(p.get("maxCapital", "0")),
                pnl_percentage=p.get("pnlPercentage", 0),
                status=p.get("status", ""),
            ))
        return results

    def get_cumulative_pnl(self, market_acc: str, market_id: int) -> float:
        """GET /v1/pnl/market-acc-cumulative-pnl — cumulative trade PNL for a market.

        Returns PNL in USD (18-decimal converted).
        """
        data = self._get("/v1/pnl/market-acc-cumulative-pnl", {
            "marketAcc": market_acc,
            "marketId": market_id,
        })
        raw = data.get("cumulativeTradePnl", "0")
        try:
            return float(raw) / 1e18
        except (ValueError, TypeError):
            return 0.0

    def is_position_open(self, market_id: int) -> bool:
        """Check if we have an active position on a given market."""
        positions = self.get_collateral_summary()
        for p in positions:
            if p.market_id == market_id and p.has_position:
                return True
        return False

    def get_position_pnl(self, market_id: int) -> Optional[Dict[str, float]]:
        """Get real-time PNL for a specific market position.

        Returns dict with unrealised_pnl, settlement_pnl, notional_usd, net_balance
        or None if no position found.
        """
        positions = self.get_collateral_summary()
        for p in positions:
            if p.market_id == market_id and p.has_position:
                return {
                    "unrealised_pnl": p.unrealised_pnl_usd,
                    "settlement_pnl": p.rate_settlement_pnl_usd,
                    "notional_usd": p.notional_usd,
                    "net_balance": p.net_balance_usd,
                    "margin_ratio": p.margin_ratio,
                    "fixed_apr": p.fixed_apr,
                    "mark_apr": p.mark_apr,
                    "liquidation_apr": p.liquidation_apr,
                    "side": p.side,
                    "settled_pct": p.settled_pct,
                }
        return None


class BorosSDKWrapper:
    """
    Python wrapper for Boros SDK Node.js bridge
    Handles HTTP communication with the TypeScript service
    """
    
    def __init__(self, base_url: str = None, timeout: int = None):
        self.base_url = base_url or BOROS_SDK_BRIDGE_URL
        self.timeout = timeout or BOROS_SDK_BRIDGE_TIMEOUT
        self.session = requests.Session()
        if SDK_BRIDGE_API_KEY:
            self.session.headers['x-api-key'] = SDK_BRIDGE_API_KEY
        
    def health_check(self) -> bool:
        """Check if SDK bridge is running"""
        try:
            response = self.session.get(
                urljoin(self.base_url, '/health'),
                timeout=5
            )
            return response.status_code == 200
        except requests.RequestException:
            return False
    
    def get_markets(self) -> List[BorosMarket]:
        """Fetch all available YU markets"""
        try:
            response = self.session.get(
                urljoin(self.base_url, '/markets'),
                timeout=self.timeout
            )
            response.raise_for_status()
            data = response.json()
            
            if not data.get('success'):
                raise BorosAPIError(data.get('error', 'Unknown error'))
            
            markets = []
            for m in data['data']:
                markets.append(BorosMarket(
                    market_id=m['marketId'],
                    underlying=m['underlying'],
                    venue=m['venue'],
                    fixed_rate=m['fixedRate'],
                    current_funding_rate=m['currentFundingRate'],
                    maturity_days=m['maturityDays'],
                    collateral_asset=m['collateralAsset'],
                    total_liquidity=m['totalLiquidity'],
                    numeric_market_id=m.get('numericMarketId', 0),
                    market_acc=m.get('marketAcc', ''),
                ))
            return markets
            
        except requests.RequestException as e:
            raise BorosAPIError(f"Failed to fetch markets: {e}")
    
    def get_market(self, market_id: str) -> Optional[BorosMarket]:
        """Fetch specific market details"""
        try:
            response = self.session.get(
                urljoin(self.base_url, f'/market/{market_id}'),
                timeout=self.timeout
            )
            response.raise_for_status()
            data = response.json()
            
            if not data.get('success') or not data.get('data'):
                return None
            
            m = data['data']
            return BorosMarket(
                market_id=m['marketId'],
                underlying=m['underlying'],
                venue=m['venue'],
                fixed_rate=m['fixedRate'],
                current_funding_rate=m['currentFundingRate'],
                maturity_days=m['maturityDays'],
                collateral_asset=m['collateralAsset'],
                total_liquidity=m['totalLiquidity'],
                numeric_market_id=m.get('numericMarketId', 0),
                market_acc=m.get('marketAcc', ''),
            )

        except requests.RequestException:
            return None
    
    def get_market_data(self, numeric_market_id: int) -> Optional[Dict[str, Any]]:
        """Fetch live market APR data for a market by its numeric SDK ID.

        Returns dict with keys:
          impliedApr     — live order-book mid price (use for signal generation)
          markApr        — time-weighted mark APR (same as fixed_rate in BorosMarket)
          bestBidApr     — best bid APR (None if no orders)
          bestAskApr     — best ask APR (None if no orders)
          lastTradedApr  — last executed trade APR

        In mock mode the server returns the market's fixedRate / currentFundingRate
        as markApr / floatingApr, so callers always get a usable value.
        """
        try:
            response = self.session.get(
                urljoin(self.base_url, f'/market-data/{numeric_market_id}'),
                timeout=self.timeout
            )
            response.raise_for_status()
            data = response.json()
            if not data.get('success'):
                return None
            return data.get('data')
        except requests.RequestException:
            return None

    def get_order_book(self, numeric_market_id: int) -> Optional[Dict[str, Any]]:
        """Fetch live order book for a market.

        Returns the raw order book from the SDK (bids / asks arrays).
        In mock mode returns empty bids/asks arrays.
        Used to estimate bid/ask spread before entry — wide spread = skip market.
        """
        try:
            response = self.session.get(
                urljoin(self.base_url, f'/order-book/{numeric_market_id}'),
                timeout=self.timeout
            )
            response.raise_for_status()
            data = response.json()
            if not data.get('success'):
                return None
            return data.get('data')
        except requests.RequestException:
            return None

    def open_position(
        self,
        market_id: str,
        side: str,  # 'LONG' or 'SHORT'
        size: float,
        collateral: float,
        max_fixed_rate: Optional[float] = None,
        implied_apr: Optional[float] = None,
        maturity_days: int = 14,
        leverage: int = 2,
        numeric_market_id: Optional[int] = None,
        market_acc: Optional[str] = None,
    ) -> BorosPosition:
        """Open a YU position on Boros.

        The server uses collateral + impliedApr + maturityDays to derive the correct
        Boros notional (order size) via:
            notional = (collateral × leverage) / (maturityDays/365 × impliedApr)
        The SDK placeOrder call then uses the notional as `size`.
        """
        payload = {
            'marketId':    market_id,
            'side':        side,
            'collateral':  collateral,
            'size':        size,        # legacy field — server ignores it if collateral is set
            'impliedApr':  implied_apr if implied_apr is not None else max_fixed_rate or 0.14,
            'maturityDays': maturity_days,
            'leverage':    leverage,
        }
        if max_fixed_rate:
            payload['maxFixedRate'] = max_fixed_rate
        if numeric_market_id is not None:
            payload['numericMarketId'] = numeric_market_id
        if market_acc:
            payload['marketAcc'] = market_acc
        
        try:
            response = self.session.post(
                urljoin(self.base_url, '/open-position'),
                json=payload,
                timeout=self.timeout
            )
            response.raise_for_status()
            data = response.json()
            
            if not data.get('success'):
                raise BorosAPIError(data.get('error', 'Failed to open position'))
            
            p = data['data']
            return BorosPosition(
                position_id=p['positionId'],
                market_id=p['marketId'],
                side=p['side'],
                size=p['size'],
                entry_fixed_rate=p['entryFixedRate'],
                margin=p['margin'],
                unrealized_pnl=p['unrealizedPnl'],
                open_time=p['openTime']
            )
            
        except requests.RequestException as e:
            raise BorosAPIError(f"Failed to open position: {e}")
    
    def close_position(
        self,
        position_id: str,
        size: Optional[float] = None,
        numeric_market_id: Optional[int] = None,
        market_acc: Optional[str] = None,
        side: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Close or partially close a position.

        In live mode the SDK bridge requires numericMarketId, marketAcc, and side
        to call exchange.closeActivePositions(). Pass these from the BorosMarket
        object held by the strategy.
        """
        payload: Dict[str, Any] = {'positionId': position_id}
        if size:
            payload['size'] = size
        if numeric_market_id is not None:
            payload['numericMarketId'] = numeric_market_id
        if market_acc is not None:
            payload['marketAcc'] = market_acc
        if side is not None:
            payload['side'] = side

        try:
            response = self.session.post(
                urljoin(self.base_url, '/close-position'),
                json=payload,
                timeout=self.timeout
            )
            response.raise_for_status()
            data = response.json()

            if not data.get('success'):
                raise BorosAPIError(data.get('error', 'Failed to close position'))

            return data['data']

        except requests.RequestException as e:
            raise BorosAPIError(f"Failed to close position: {e}")
    
    def get_positions(self) -> List[BorosPosition]:
        """Get all open positions"""
        try:
            response = self.session.get(
                urljoin(self.base_url, '/positions'),
                timeout=self.timeout
            )
            response.raise_for_status()
            data = response.json()
            
            if not data.get('success'):
                return []
            
            positions = []
            for p in data['data']:
                positions.append(BorosPosition(
                    position_id=p['positionId'],
                    market_id=p['marketId'],
                    side=p['side'],
                    size=p['size'],
                    entry_fixed_rate=p['entryFixedRate'],
                    margin=p['margin'],
                    unrealized_pnl=p['unrealizedPnl'],
                    open_time=p['openTime']
                ))
            return positions
            
        except requests.RequestException:
            return []
    
    def get_position(self, position_id: str) -> Optional[BorosPosition]:
        """Get specific position details"""
        try:
            response = self.session.get(
                urljoin(self.base_url, f'/position/{position_id}'),
                timeout=self.timeout
            )
            response.raise_for_status()
            data = response.json()
            
            if not data.get('success') or not data.get('data'):
                return None
            
            p = data['data']
            return BorosPosition(
                position_id=p['positionId'],
                market_id=p['marketId'],
                side=p['side'],
                size=p['size'],
                entry_fixed_rate=p['entryFixedRate'],
                margin=p['margin'],
                unrealized_pnl=p['unrealizedPnl'],
                open_time=p['openTime']
            )
            
        except requests.RequestException:
            return None


    def get_live_positions(self) -> List[Dict[str, Any]]:
        """Fetch on-chain positions with real PNL from Boros via getCollaterals().

        Returns list of dicts with keys:
          marketId (int), side ('LONG'/'SHORT'), notionalSize (str),
          unrealisedPnl (str), rateSettlementPnl (str),
          sinceOpenRateSettlementPnl (str), initialMargin (str),
          maintMargin (str), marginRatio (float), netBalance (str),
          availableBalance (str), markApr (float), fixedApr (float),
          liquidationApr (float), settledPosition (str),
          remainingPosition (str), marketAcc (str), tokenId (int)

        All string values are BigInt-encoded (divide by 1e18 for USD).
        In mock mode returns empty list.
        """
        try:
            response = self.session.get(
                urljoin(self.base_url, '/positions/live'),
                timeout=self.timeout
            )
            response.raise_for_status()
            data = response.json()

            if not data.get('success'):
                return []

            return data.get('data', {}).get('positions', [])
        except requests.RequestException:
            return []

    def verify_position_closed(self, numeric_market_id: int) -> bool:
        """Check if a position on a given market is still open on-chain.

        Uses the Boros REST API directly (no bridge dependency).
        Returns True if no active position found (confirmed closed).
        Returns False if position still exists on-chain.
        """
        try:
            api = BorosRestAPI()
            return not api.is_position_open(numeric_market_id)
        except Exception:
            # Fallback: try the bridge
            try:
                live = self.get_live_positions()
                for pos in live:
                    if pos.get('marketId') == numeric_market_id:
                        return False
                return True
            except Exception:
                return False  # assume not closed if we can't verify


class BorosAPIError(Exception):
    """Boros API error"""
    pass
