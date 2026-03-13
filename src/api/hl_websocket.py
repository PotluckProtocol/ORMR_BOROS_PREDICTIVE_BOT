"""
Hyperliquid WebSocket client for live funding + mark price.
Primary source for HL funding; REST fallback when cache stale or disconnected.
Price-velocity interrupt: triggers early cycle if mark moves >1% in 2 min.
"""

import json
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

import websocket

from ..config.settings import (
    HL_WEBSOCKET_ENABLED,
    HL_WEBSOCKET_URL,
    HL_WS_ASSETS,
    HL_WS_CACHE_STALE_SEC,
    HL_WS_PRICE_HISTORY_MAX,
    HL_WS_VELOCITY_PCT,
    HL_WS_VELOCITY_WINDOW_SEC,
)

_HL_TICKER_MAP = {"XAU": "PAXG", "XAG": "SILVER"}


@dataclass
class HLCacheEntry:
    """Cached funding + mark price for one asset."""
    funding_8h: float
    mark_px: float
    timestamp: float


@dataclass
class VelocityAlert:
    """Directional velocity alert with magnitude."""
    asset: str
    direction: str      # "up" or "down"
    pct_change: float   # signed percentage change (positive = up)
    mark_px: float      # current mark price at alert time
    timestamp: float


class HLWebSocketClient:
    """
    Connects to HL WebSocket, subscribes to activeAssetCtx for BTC/ETH/SOL.
    Maintains thread-safe cache and price history for velocity detection.
    """

    def __init__(self):
        self._ws: Optional[websocket.WebSocketApp] = None
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.RLock()
        self._cache: Dict[str, HLCacheEntry] = {}
        self._price_history: Dict[str, deque] = {}  # asset -> deque of (ts, px)
        self._velocity_alerts: Dict[str, VelocityAlert] = {}
        self._connected = False
        self._running = False

    def start(self) -> None:
        """Start WebSocket connection in a daemon thread."""
        if not HL_WEBSOCKET_ENABLED:
            return
        self._running = True
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()
        time.sleep(0.5)

    def stop(self) -> None:
        """Stop WebSocket connection."""
        self._running = False
        if self._ws:
            try:
                self._ws.close()
            except Exception:
                pass
            self._ws = None

    def _run_loop(self) -> None:
        while self._running and HL_WEBSOCKET_ENABLED:
            try:
                self._connect()  # blocks until disconnect
                if self._running:
                    time.sleep(2)
            except Exception as e:
                print(f"[HL-WS] Error: {e}")
                self._connected = False
                if self._running:
                    time.sleep(5)

    def _connect(self) -> None:
        def on_open(ws):
            self._connected = True
            print("[HL-WS] Connected")
            for asset in HL_WS_ASSETS:
                hl_coin = _HL_TICKER_MAP.get(asset, asset)
                sub = {"method": "subscribe", "subscription": {"type": "activeAssetCtx", "coin": hl_coin}}
                ws.send(json.dumps(sub))

        def on_message(ws, raw: str):
            try:
                msg = json.loads(raw)
                ch = msg.get("channel", "")
                if ch != "activeAssetCtx":
                    return
                data = msg.get("data", {})
                coin = data.get("coin", "")
                ctx = data.get("ctx", {})
                if not ctx:
                    return
                funding_8h = float(ctx.get("funding", 0))
                mark_px = float(ctx.get("markPx", 0))
                if not mark_px:
                    return
                ts = time.time()
                asset = coin
                for k, v in _HL_TICKER_MAP.items():
                    if v == coin:
                        asset = k
                        break
                with self._lock:
                    self._cache[asset] = HLCacheEntry(
                        funding_8h=funding_8h, mark_px=mark_px, timestamp=ts
                    )
                    if asset not in self._price_history:
                        self._price_history[asset] = deque(maxlen=HL_WS_PRICE_HISTORY_MAX)
                    self._price_history[asset].append((ts, mark_px))
                    self._check_velocity(asset)
            except Exception as e:
                print(f"[HL-WS] Parse error: {e}")

        def on_close(ws, status, reason):
            self._connected = False
            print(f"[HL-WS] Disconnected: {reason or status}")

        def on_error(ws, err):
            if err:
                print(f"[HL-WS] Error: {err}")

        self._ws = websocket.WebSocketApp(
            HL_WEBSOCKET_URL,
            on_open=on_open,
            on_message=on_message,
            on_close=on_close,
            on_error=on_error,
        )
        self._ws.run_forever(ping_interval=20, ping_timeout=10)

    def _check_velocity(self, asset: str) -> None:
        """Check if mark price moved >HL_WS_VELOCITY_PCT in HL_WS_VELOCITY_WINDOW_SEC."""
        hist = self._price_history.get(asset)
        if not hist or len(hist) < 2:
            return
        now = time.time()
        cutoff = now - HL_WS_VELOCITY_WINDOW_SEC
        recent = [(t, p) for t, p in hist if t >= cutoff]
        if len(recent) < 2:
            return
        old_ts, old_px = min(recent, key=lambda x: x[0])
        new_ts, new_px = max(recent, key=lambda x: x[0])
        if new_px <= 0 or old_px <= 0:
            return
        pct_change = (new_px - old_px) / old_px * 100  # signed: positive = up
        if abs(pct_change) >= HL_WS_VELOCITY_PCT:
            direction = "up" if pct_change > 0 else "down"
            self._velocity_alerts[asset] = VelocityAlert(
                asset=asset,
                direction=direction,
                pct_change=pct_change,
                mark_px=new_px,
                timestamp=now,
            )
            print(f"[HL-WS] Velocity alert: {asset} {direction} {abs(pct_change):.2f}% "
                  f"in {HL_WS_VELOCITY_WINDOW_SEC}s (mark=${new_px:,.2f})")

    def get_cached_funding(self, asset: str) -> Optional[HLCacheEntry]:
        """Return cached entry if fresh; else None."""
        if not HL_WEBSOCKET_ENABLED:
            return None
        with self._lock:
            ent = self._cache.get(asset)
            if not ent:
                return None
            if time.time() - ent.timestamp > HL_WS_CACHE_STALE_SEC:
                return None
            return ent

    def consume_velocity_alerts(self) -> List[VelocityAlert]:
        """Return and clear current velocity alerts (now with direction + magnitude)."""
        with self._lock:
            out = list(self._velocity_alerts.values())
            self._velocity_alerts.clear()
            return out

    def get_mark_price(self, asset: str) -> Optional[float]:
        """Return latest cached mark price for asset, or None if stale/missing."""
        with self._lock:
            ent = self._cache.get(asset)
            if not ent:
                return None
            if time.time() - ent.timestamp > HL_WS_CACHE_STALE_SEC:
                return None
            return ent.mark_px

    def is_connected(self) -> bool:
        return self._connected


# Singleton for use by funding fetcher and paper_trade
_client: Optional[HLWebSocketClient] = None
_client_lock = threading.Lock()


def get_hl_ws_client() -> Optional[HLWebSocketClient]:
    global _client
    with _client_lock:
        if _client is None:
            try:
                from ..config.settings import HL_WEBSOCKET_ENABLED as _EN
                if _EN:
                    _client = HLWebSocketClient()
                    _client.start()
            except ImportError:
                pass
        return _client
