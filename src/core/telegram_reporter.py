"""
Telegram Reporter for Boros Trader
Sends a single batched status report every 30 minutes.
Trade events (OPEN/CLOSE/FLIP) are queued and flushed inside that report,
so the bot sends exactly one message per interval — no immediate spam.
"""

import os
import time
import requests
from datetime import datetime
from typing import Dict, Any, Optional, List
from dataclasses import dataclass, field

from ..config.settings import (
    TELEGRAM_NOTIFICATIONS,
    TELEGRAM_INTERVAL_MINUTES,
    DRY_RUN,
    SYNTH_DAILY_CALL_LIMIT
)


@dataclass
class TelegramConfig:
    """Telegram configuration"""
    bot_token: str
    chat_id: str
    enabled: bool


class TelegramReporter:
    """
    Sends consolidated status reports to Telegram every TELEGRAM_INTERVAL_MINUTES.
    Trade events are buffered and included in the next scheduled report so the
    bot never sends more than one message per interval.
    """

    def __init__(self):
        self.config = self._load_config()
        # Start the clock from now so the first report fires after a full interval,
        # not immediately on cycle 1.
        self.last_report_time: float = time.time()
        self.message_count: int = 0
        # Buffer for trade events — flushed into each 30-min status report
        self._trade_buffer: List[str] = []

    def _load_config(self) -> TelegramConfig:
        """Load Telegram configuration from environment"""
        token   = os.getenv('TELEGRAM_BOT_TOKEN', '')
        chat_id = os.getenv('TELEGRAM_CHAT_ID', '')
        enabled = TELEGRAM_NOTIFICATIONS and bool(token) and bool(chat_id)

        if TELEGRAM_NOTIFICATIONS and not enabled:
            print("[Telegram] WARNING: Notifications enabled but TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID not set")

        return TelegramConfig(bot_token=token, chat_id=chat_id, enabled=enabled)

    def should_send_report(self) -> bool:
        """Return True when it is time to send the next periodic report."""
        if not self.config.enabled:
            return False
        return (time.time() - self.last_report_time) > TELEGRAM_INTERVAL_MINUTES * 60

    def send_message(self, message: str, parse_mode: str = 'Markdown') -> bool:
        """Send a raw message to Telegram with one retry for transient errors."""
        if not self.config.enabled:
            return False

        url     = f"https://api.telegram.org/bot{self.config.bot_token}/sendMessage"
        payload = {
            'chat_id':                  self.config.chat_id,
            'text':                     message,
            'disable_web_page_preview': True
        }
        if parse_mode:
            payload['parse_mode'] = parse_mode

        for attempt in range(2):  # max 2 attempts (initial + 1 retry)
            try:
                response = requests.post(url, json=payload, timeout=10)
                if response.status_code >= 400 and response.status_code < 500:
                    # 4xx = client error (bad request / markdown issue) — don't retry
                    print(f"[Telegram] Send failed ({response.status_code}): {response.text[:200]}")
                    return False
                response.raise_for_status()
                self.message_count += 1
                return True
            except Exception as e:
                print(f"[Telegram] Send failed (attempt {attempt + 1}/2): {e}")
                if attempt == 0:
                    import time as _time
                    _time.sleep(2)  # brief delay before retry
        return False

    # ------------------------------------------------------------------
    # Trade event buffer — avoids immediate pings per trade
    # ------------------------------------------------------------------

    def buffer_trade_event(self, execution: Any) -> None:
        """
        Queue a trade event string into the buffer.
        It will be included in the next scheduled 30-min status report.
        """
        if not execution or execution.trade_type == 'NO_ACTION':
            return

        emoji_map = {'OPEN': '🟢', 'CLOSE': '🔴', 'FLIP': '🔄'}
        emoji = emoji_map.get(execution.trade_type, '•')

        line = f"{emoji} *{execution.trade_type}* {execution.asset} {execution.side} YU ${execution.size:.0f}"
        if execution.pnl is not None:
            sign = '+' if execution.pnl >= 0 else ''
            line += f"  =>  `${sign}{execution.pnl:.2f}`"
        if execution.exit_reason:
            line += f"\n   _{execution.exit_reason}_"

        self._trade_buffer.append(line)

    # ------------------------------------------------------------------
    # Scheduled reports
    # ------------------------------------------------------------------

    def send_startup_report(self, capital: float, assets: list) -> None:
        """Send a single startup notification (not rate-limited)."""
        mode = "PAPER TRADING 📋" if DRY_RUN else "⚠️ LIVE TRADING"
        message = (
            f"🚀 *BOROS TRADER STARTED*\n\n"
            f"📊 Mode: *{mode}*\n"
            f"💰 Capital: `${capital:,.2f}`\n"
            f"📈 Assets: {', '.join(assets)}\n"
            f"⏱ Status report every {TELEGRAM_INTERVAL_MINUTES} min\n"
            f"🔕 Trade events batched into reports (no spam)"
        )
        self.send_message(message)

    def send_status_report(self, status: Dict[str, Any]) -> None:
        """
        Send the consolidated 30-minute status report.
        Includes any buffered trade events and clears the buffer.
        Only fires if should_send_report() is True.
        """
        if not self.should_send_report():
            return

        # status keys from get_status() in vol_regime_trader.py:
        #   capital, exposure_pct, active_positions, positions{},
        #   unrealized_pnl, portfolio{}, trade_stats{}, synth_stats{}
        portfolio    = status.get('portfolio', {})
        trade_stats  = status.get('trade_stats', {})
        synth_stats  = status.get('synth_stats', {})
        positions    = status.get('positions', {})

        capital          = portfolio.get('total_capital',    status.get('capital', 0))
        exposure_pct     = portfolio.get('exposure_pct',     status.get('exposure_pct', 0))
        available        = portfolio.get('available_capacity', 0)
        open_count       = portfolio.get('open_positions',   status.get('active_positions', 0))
        unrealized_pnl   = portfolio.get('unrealized_pnl',  status.get('unrealized_pnl', 0))
        session_pnl      = trade_stats.get('total_pnl', 0)
        historical_pnl   = status.get('historical_pnl', 0.0)
        total_pnl        = session_pnl + historical_pnl
        pnl_emoji        = "🟢" if total_pnl >= 0 else "🔴"
        unreal_emoji     = "🟢" if unrealized_pnl >= 0 else "🔴"
        calls_used       = synth_stats.get('calls_today', 0)
        usage_pct        = (calls_used / SYNTH_DAILY_CALL_LIMIT) * 100
        usage_bar        = self._progress_bar(usage_pct)

        # Positions section
        pos_lines = ""
        for asset, pos in positions.items():
            side_emoji  = "📈" if pos['side'] == 'LONG' else "📉"
            fixed_rate  = pos.get('entry_fixed_rate', 0.0)
            float_rate  = pos.get('entry_funding', 0.0)
            pnl         = pos.get('unrealized_pnl', 0.0)
            hold        = pos.get('hold_hours', 0.0)
            collateral   = pos.get('size', 0.0)
            notional     = pos.get('notional', collateral)
            leverage     = pos.get('leverage', 1.0)
            # Underscores in signal names break Telegram Markdown v1 — replace with dash
            signal_label = pos.get('entry_signal', '?').replace('_', '-')

            # Carry spread (bps)
            if pos['side'] == 'SHORT':
                spread_bps = int((fixed_rate - float_rate) * 10_000)
            else:
                spread_bps = int((float_rate - fixed_rate) * 10_000)

            # Use pre-calculated daily carry from get_status() (uses notional correctly)
            daily_carry = pos.get('daily_carry', abs(fixed_rate - float_rate) * notional / 365)

            # PnL with enough decimal places to be non-zero for slow carry
            pnl_str   = f"${pnl:+.4f}" if abs(pnl) < 0.01 else f"${pnl:+.2f}"
            pnl_emoji = "🟢" if pnl >= 0 else "🔴"

            pos_lines += (
                f"\n{side_emoji} *{asset}* [{pos.get('venue','?')}] — {pos['side']} YU"
                f"\n   Collateral: `${collateral:.0f}`  Notional: `${notional:,.0f}`  ({leverage:.0f}x)"
                f"\n   Hold: {hold:.1f}h  |  Signal: {signal_label}"
                f"\n   Float: {float_rate:.2%}  Fixed: {fixed_rate:.2%}  Gap: *{spread_bps}bps*"
                f"\n   Daily carry: `${daily_carry:.4f}` /day (on notional)"
                f"\n   {pnl_emoji} Unrealized: `{pnl_str}` ({pos.get('pnl_source', 'sim')})"
            )
            if pos.get('can_flip'):
                pos_lines += "  🔄"
            pos_lines += "\n"

        if not pos_lines:
            pos_lines = "\nNo open positions\n"

        # Buffered trade events since last report
        trades_section = ""
        if self._trade_buffer:
            trades_section = "\n\n📋 *TRADES THIS PERIOD*\n" + "\n".join(self._trade_buffer)
            self._trade_buffer.clear()

        # Build performance section — show all-time if we have prior session data
        perf_lines = f"  {pnl_emoji} Realized P&L (session): `${session_pnl:+.2f}`\n"
        if historical_pnl != 0.0:
            perf_lines += f"  {pnl_emoji} Realized P&L (all-time): `${total_pnl:+.2f}` _(incl. {historical_pnl:+.2f} prior)_\n"
        perf_lines += (
            f"  Trades: {trade_stats.get('total_trades', 0)}  |  "
            f"Win: {trade_stats.get('win_rate', 0):.0f}%  |  "
            f"Avg hold: {trade_stats.get('avg_hold_time', 0):.1f}h"
        )

        # System health section — only shown when not fully HEALTHY
        health_status   = status.get('health_status', 'healthy')
        oracle_failures = status.get('oracle_failures', {})
        sdk_failures    = status.get('sdk_failures', 0)
        wind_down       = status.get('wind_down_active', False)

        health_emoji_map = {
            'healthy':       '✅',
            'degraded':      '⚠️',
            'oracle_failed': '🚨',
            'sdk_failed':    '🚨',
            'wind_down':     '🆘',
        }
        health_emoji = health_emoji_map.get(health_status, '❓')

        health_section = ""
        if health_status != 'healthy':
            oracle_str = (
                "  Oracle failures: "
                + ", ".join(f"{v}: {c}" for v, c in oracle_failures.items() if c > 0)
                if oracle_failures
                else ""
            )
            sdk_str    = f"  SDK bridge failures: {sdk_failures}" if sdk_failures > 0 else ""
            wd_str     = "  ⏳ Wind-down timer active" if wind_down else ""
            detail     = "\n".join(x for x in [oracle_str, sdk_str, wd_str] if x)
            health_section = (
                f"\n\n{health_emoji} *SYSTEM HEALTH: {health_status.upper().replace('_', ' ')}*\n"
                + (detail + "\n" if detail else "")
            )

        message = (
            f"📊 *BOROS TRADER — {datetime.utcnow().strftime('%H:%M UTC')}*\n\n"
            f"💰 *CAPITAL*\n"
            f"  Balance: `${capital:,.2f}`  |  Exposure: {exposure_pct:.1%}\n"
            f"  Available: `${available:,.0f}`\n"
            f"  {unreal_emoji} Unrealized P&L: `${unrealized_pnl:+.2f}`\n\n"
            f"📈 *POSITIONS ({open_count} open)*{pos_lines}\n"
            f"📉 *PERFORMANCE*\n"
            f"{perf_lines}\n\n"
            f"🔋 *SYNTH API*  {usage_bar} {calls_used}/{SYNTH_DAILY_CALL_LIMIT}"
            f"{health_section}"
            f"{trades_section}"
        )
        if self.send_message(message):
            self.last_report_time = time.time()
        else:
            # Markdown failed — retry as plain text so report isn't lost
            if self.send_message(message, parse_mode=None):
                self.last_report_time = time.time()
                print("[Telegram] Sent report as plain text (Markdown fallback)")

    def send_shutdown_report(self, final_status: Dict[str, Any]) -> None:
        """Send final summary on shutdown (not rate-limited)."""
        portfolio      = final_status.get('portfolio', {})
        trade_stats    = final_status.get('trade_stats', {})

        capital        = portfolio.get('total_capital',  final_status.get('capital', 0))
        session_pnl    = trade_stats.get('total_pnl', 0)
        historical_pnl = final_status.get('historical_pnl', 0.0)
        total_pnl      = session_pnl + historical_pnl
        pnl_emoji      = "🟢" if total_pnl >= 0 else "🔴"

        # Flush any remaining buffered trades
        trades_section = ""
        if self._trade_buffer:
            trades_section = "\n\n📋 *FINAL TRADES*\n" + "\n".join(self._trade_buffer)
            self._trade_buffer.clear()

        alltime_line = ""
        if historical_pnl != 0.0:
            alltime_line = f"{pnl_emoji} All-time P&L: `${total_pnl:+.2f}` _(incl. {historical_pnl:+.2f} prior)_\n"

        message = (
            f"🏁 *BOROS SESSION COMPLETE*\n\n"
            f"💰 Final capital: `${capital:,.2f}`\n"
            f"{pnl_emoji} Session P&L: `${session_pnl:+.2f}`\n"
            f"{alltime_line}"
            f"\n📊 Trades: {trade_stats.get('total_trades', 0)}"
            f"  |  Won: {trade_stats.get('winning_trades', 0)}"
            f"  |  Lost: {trade_stats.get('losing_trades', 0)}\n"
            f"Win rate: {trade_stats.get('win_rate', 0):.1f}%"
            f"  |  Avg hold: {trade_stats.get('avg_hold_time', 0):.1f}h"
            f"{trades_section}\n\n"
            f"Messages sent: {self.message_count + 1}"
        )
        self.send_message(message)

    def _progress_bar(self, percentage: float, length: int = 10) -> str:
        """Create a text progress bar."""
        filled = int(length * percentage / 100)
        bar    = '█' * filled + '░' * (length - filled)
        return f"[{bar}] {percentage:.0f}%"
