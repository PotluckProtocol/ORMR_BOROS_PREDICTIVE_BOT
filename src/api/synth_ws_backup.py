"""
Synth WebSocket backup for liquidation data.
Used only when REST fails repeatedly (SYNTH_WS_BACKUP_FAIL_THRESHOLD).
Liq-only; does not consume credits for vol/pred.
"""

import json
import os
import threading
import time
from typing import Optional, Dict, Any

import websocket

from ..config.settings import (
    SYNTH_WS_BACKUP_ENABLED,
    SYNTH_WS_BACKUP_FAIL_THRESHOLD,
)

# Per-asset WS clients and cache
_ws_clients: Dict[str, "_SynthWSClient"] = {}
_lock = threading.Lock()


class _SynthWSClient:
    """Single-asset Synth liquidation WebSocket client."""

    def __init__(self, asset: str, api_key: str):
        self.asset = asset
        self.api_key = api_key
        self._ws: Optional[websocket.WebSocketApp] = None
        self._thread: Optional[threading.Thread] = None
        self._cache: Optional[Dict[str, Any]] = None
        self._cache_lock = threading.Lock()
        self._running = False
        self._url = (
            f"wss://api.synthdata.co/ws/insights/liquidation"
            f"?asset={asset}&horizon=1h&apikey={api_key}"
        )

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        if self._ws:
            try:
                self._ws.close()
            except Exception:
                pass
            self._ws = None

    def _run(self) -> None:
        while self._running and SYNTH_WS_BACKUP_ENABLED:
            try:
                self._ws = websocket.WebSocketApp(
                    self._url,
                    on_message=self._on_message,
                    on_error=lambda ws, err: None if not err else print(f"[Synth-WS] {self.asset}: {err}"),
                    on_close=lambda ws, *_: None,
                )
                self._ws.run_forever(ping_interval=30, ping_timeout=10)
            except Exception:
                pass
            if self._running:
                time.sleep(5)

    def _on_message(self, ws, raw: str) -> None:
        try:
            data = json.loads(raw)
            with self._cache_lock:
                self._cache = data
        except Exception:
            pass

    def get_cached(self) -> Optional[Dict[str, Any]]:
        """Return latest cached liquidation data (REST-compatible shape if possible)."""
        with self._cache_lock:
            if self._cache is None:
                return None
            # Normalize to REST shape: { current_price, data: levels }
            if isinstance(self._cache, dict):
                levels = self._cache.get("data") or self._cache.get("levels") or self._cache.get("liquidation_levels", [])
                return {
                    "current_price": self._cache.get("current_price", 0),
                    "data": levels if isinstance(levels, list) else [],
                }
            return None


def get_synth_liq_ws_backup(asset: str) -> Optional[Dict[str, Any]]:
    """
    Get liquidation data from Synth WebSocket backup.
    Starts WS for this asset if not already running.
    Returns None if WS not enabled, not connected, or no data yet.
    """
    if not SYNTH_WS_BACKUP_ENABLED:
        return None
    api_key = os.getenv("SYNTH_API_KEY", "")
    if not api_key:
        return None
    with _lock:
        if asset not in _ws_clients:
            _ws_clients[asset] = _SynthWSClient(asset, api_key)
            _ws_clients[asset].start()
        client = _ws_clients[asset]
    return client.get_cached()
