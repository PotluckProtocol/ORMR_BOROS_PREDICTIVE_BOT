#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Paper Trading Session for Boros Trader
Runs continuous dry-run cycles with a consolidated Telegram report every 30 min.

Usage:
    python paper_trade.py                        # 24-hour session, $1000 capital
    python paper_trade.py --hours 8              # explicit 8-hour session
    python paper_trade.py --capital 5000         # start with $5000
    python paper_trade.py --interval 300         # 5-min cycles (default)

Historical P&L from all previous session logs is loaded automatically on startup
and included in Telegram reports as the running all-time figure.
"""

import csv
import os
import sys
import time
import signal
import atexit
import subprocess
import argparse
from pathlib import Path
from datetime import datetime, timedelta

# Load boros environment first so all settings are available
from dotenv import load_dotenv
load_dotenv(Path(__file__).parent / '.env.boros')

sys.path.insert(0, str(Path(__file__).parent))

from src.strategies.vol_regime_trader import VolRegimeTrader
from src.api.boros_sdk_wrapper import BorosSDKWrapper
from src.config.settings import (
    DRY_RUN,
    TELEGRAM_NOTIFICATIONS,
    TRADABLE_ASSETS,
    SYNTH_DAILY_CALL_LIMIT,
    BOROS_MIN_EDGE_BPS,
    CARRY_ENTRY_THRESHOLD_BPS,
    HL_WEBSOCKET_ENABLED,
)


SDK_DIR   = Path(__file__).parent / 'sdk'
LOCK_FILE = Path(__file__).parent / '.paper_trade.lock'
LOG_ROOT  = Path(__file__).parent / 'data' / 'boros_logs'


def _load_historical_pnl() -> float:
    """
    Scan all previous session log directories and sum realized P&L from
    closed/flipped trades.  Called once at startup so the TG report carries
    a running all-time figure across restarts.
    """
    total = 0.0
    if not LOG_ROOT.exists():
        return total
    for csv_file in LOG_ROOT.glob("*/trades.csv"):
        try:
            with open(csv_file, newline='', encoding='utf-8') as f:
                reader = csv.DictReader(f)
                for row in reader:
                    if row.get('trade_type') in ('CLOSE', 'FLIP'):
                        raw = row.get('pnl_usd', '')
                        if raw:
                            try:
                                total += float(raw)
                            except ValueError:
                                pass
        except Exception:
            pass
    return total


# ---------------------------------------------------------------------------
# Single-instance process lock
# ---------------------------------------------------------------------------

def _release_lock() -> None:
    """Remove the PID lockfile on exit."""
    try:
        if LOCK_FILE.exists():
            LOCK_FILE.unlink()
    except Exception:
        pass


def _pid_is_alive(pid: int) -> bool:
    """Check if a PID is still running (Windows-compatible via tasklist)."""
    try:
        result = subprocess.run(
            ['tasklist', '/FI', f'PID eq {pid}', '/NH'],
            capture_output=True, text=True, timeout=5
        )
        return str(pid) in result.stdout
    except Exception:
        return False  # Can't determine — assume dead


def _acquire_lock() -> None:
    """Ensure only one paper_trade.py session runs at a time.

    Writes our PID to LOCK_FILE.  If a lockfile already exists and the
    recorded PID is still alive, we abort with a clear message.
    """
    if LOCK_FILE.exists():
        try:
            old_pid = int(LOCK_FILE.read_text().strip())
            if _pid_is_alive(old_pid):
                print(f"\n[Lock] A paper trading session is already running (PID {old_pid}).")
                print(f"[Lock] Stop it first (Ctrl+C in its terminal), then retry.")
                print(f"[Lock] Force-kill:  taskkill /PID {old_pid} /F")
                sys.exit(1)
            # else: stale lock from a dead process — overwrite it
        except (ValueError, IOError):
            pass  # Corrupt lockfile — overwrite it

    LOCK_FILE.write_text(str(os.getpid()))
    atexit.register(_release_lock)


def _start_sdk_bridge() -> subprocess.Popen:
    """
    Start the Boros SDK Node.js bridge in the background.
    Returns the Popen handle so the caller can terminate it on exit.
    """
    print("   [SDK] Starting Boros SDK bridge...")
    dist_js = SDK_DIR / 'dist' / 'server.js'

    if not dist_js.exists():
        print("   [SDK] dist/server.js not found -- building...")
        result = subprocess.run(
            'npm run build',
            shell=True,
            cwd=str(SDK_DIR),
            capture_output=True,
            text=True
        )
        if not dist_js.exists():
            print(f"   [SDK] Build failed:\n{result.stderr}")
            return None

    proc = subprocess.Popen(
        'node dist/server.js',
        shell=True,
        cwd=str(SDK_DIR),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    time.sleep(2)  # brief wait for the server to bind its port
    return proc


class PaperTradingSession:
    """Manages a dry-run trading session with monitoring."""

    def __init__(self, capital: float = 1000.0, duration_hours: float = 24.0,
                 cycle_interval: int = 300):
        self.capital        = capital
        self.duration_hours = duration_hours
        self.cycle_interval = cycle_interval
        self.trader: VolRegimeTrader = None
        self.start_time: datetime   = None
        self.end_time: datetime     = None
        self.running    = False
        self._sdk_proc: subprocess.Popen = None
        # Load all-time realized P&L from previous session logs
        self.historical_pnl: float = _load_historical_pnl()
        if self.historical_pnl != 0.0:
            print(f"[History] Loaded ${self.historical_pnl:+.4f} realized P&L from prior sessions")

        signal.signal(signal.SIGINT,  self._signal_handler)
        signal.signal(signal.SIGTERM, self._signal_handler)

    def _signal_handler(self, signum, frame):
        print("\n\n[Session] Shutdown signal received -- wrapping up...")
        self.running = False

    # ------------------------------------------------------------------
    # Prerequisite checks
    # ------------------------------------------------------------------

    def check_prerequisites(self) -> bool:
        print("=" * 70)
        print("PAPER TRADING SESSION -- PREREQUISITE CHECK")
        print("=" * 70)

        # 1. SDK bridge -- auto-start if not running
        print("\n[1] Checking Boros SDK bridge...")
        boros = BorosSDKWrapper()
        if boros.health_check():
            print("   [OK] SDK bridge already running")
        else:
            print("   [INFO] Bridge not running -- attempting auto-start...")
            self._sdk_proc = _start_sdk_bridge()
            if self._sdk_proc and boros.health_check():
                print("   [OK] SDK bridge started successfully")
            else:
                print("   [WARN] Could not auto-start bridge -- continuing in offline mode")
                print("          (signals will still be generated; SDK calls will fail silently)")

        # 2. Synth API key
        print("\n[2] Checking Synth API key...")
        api_key = os.getenv('SYNTH_API_KEY', '')
        if not api_key or api_key == 'your_synth_api_key_here':
            print("   [FAIL] SYNTH_API_KEY not set in .env.boros -- cannot generate signals")
            return False
        print(f"   [OK] Key: {api_key[:20]}...{api_key[-4:]}")

        # 3. Trading mode
        print("\n[3] Trading mode...")
        if not DRY_RUN:
            print("   [WARN] DRY_RUN=False in settings.py -- overriding to paper mode")
            print("          Set DRY_RUN=True in settings.py for safety")
        else:
            print("   [OK] DRY_RUN=True (paper trading)")

        # 4. Telegram
        print("\n[4] Telegram notifications...")
        if TELEGRAM_NOTIFICATIONS:
            token = os.getenv('TELEGRAM_BOT_TOKEN', '')
            chat  = os.getenv('TELEGRAM_CHAT_ID', '')
            if token and chat:
                from src.config.settings import TELEGRAM_INTERVAL_MINUTES as _TG_INT
                print(f"   [OK] Enabled -- reports every {_TG_INT} min (no per-trade spam)")
            else:
                print("   [WARN] TELEGRAM_NOTIFICATIONS=True but bot token/chat_id missing")
        else:
            print("   [INFO] Disabled")

        # 5. Show active strategy parameters
        print("\n[5] Strategy parameters...")
        print(f"   Assets:          {TRADABLE_ASSETS}")
        print(f"   Min edge:        {BOROS_MIN_EDGE_BPS}bps")
        print(f"   Carry threshold: {CARRY_ENTRY_THRESHOLD_BPS}bps (funding gap to enter carry)")
        print(f"   Cycle interval:  {self.cycle_interval}s")
        print(f"   Session:         {self.duration_hours}h")

        print("\n" + "=" * 70)
        print("READY TO START")
        print("=" * 70)
        return True

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------

    def _interruptible_sleep(self) -> None:
        """Sleep up to cycle_interval, but wake early on velocity alert or stop."""
        try:
            from src.api.hl_websocket import get_hl_ws_client
            hl = get_hl_ws_client()
        except Exception:
            hl = None
        remaining = self.cycle_interval
        while remaining > 0 and self.running:
            chunk = min(1, remaining)
            time.sleep(chunk)
            remaining -= chunk
            if hl:
                alerts = hl.consume_velocity_alerts()
                if alerts:
                    descs = [f"{a.asset} {a.direction} {abs(a.pct_change):.2f}%" for a in alerts]
                    print(f"\n  [Velocity] Early cycle triggered: {', '.join(descs)}")
                    break

    def run(self) -> int:
        if not self.check_prerequisites():
            return 1

        print(f"\n[Init] Capital: ${self.capital:,.2f}  |  Duration: {self.duration_hours}h  "
              f"|  Cycle: {self.cycle_interval}s")

        self.trader     = VolRegimeTrader(capital=self.capital, historical_pnl=self.historical_pnl)
        self.trader.load_state()   # restore capital + positions from last session
        self.start_time = datetime.now()
        self.end_time   = self.start_time + timedelta(hours=self.duration_hours)
        self.running    = True

        print(f"\n[Session] Started  {self.start_time.strftime('%Y-%m-%d %H:%M:%S')}")
        print(f"[Session] Ends at  {self.end_time.strftime('%Y-%m-%d %H:%M:%S')}")
        print(f"[Session] Ctrl+C to stop early\n")

        if HL_WEBSOCKET_ENABLED:
            try:
                from src.api.hl_websocket import get_hl_ws_client
                get_hl_ws_client()
                print("[Session] HL WebSocket started (funding + velocity)")
            except Exception as e:
                print(f"[Session] HL WebSocket skip: {e}")

        cycle = 0
        try:
            while self.running:
                cycle += 1
                now = datetime.now()

                if now >= self.end_time:
                    print(f"\n[Session] {self.duration_hours}h duration reached -- stopping")
                    break

                hours_left = (self.end_time - now).total_seconds() / 3600

                print(f"\n{'=' * 70}")
                print(f"CYCLE #{cycle}  |  {now.strftime('%H:%M:%S')}  |  {hours_left:.2f}h left")
                print('=' * 70)

                try:
                    executions = self.trader.run_cycle()
                except Exception as cycle_err:
                    import traceback
                    print(f"\n[Session] ERROR in cycle #{cycle}: {cycle_err}")
                    traceback.print_exc()
                    print(f"[Session] Recovering — sleeping {self.cycle_interval}s before next cycle...")
                    time.sleep(self.cycle_interval)
                    continue

                if executions:
                    for ex in executions:
                        if ex.trade_type == "OPEN":
                            print(f"  [OPEN ] {ex.side} YU {ex.asset}  ${ex.size:.0f}")
                        elif ex.trade_type == "CLOSE":
                            pnl_str = f"${ex.pnl:+.2f}" if ex.pnl is not None else "n/a"
                            print(f"  [CLOSE] {ex.side} YU {ex.asset}  PnL {pnl_str}"
                                  f"  |  {ex.exit_reason}")
                        elif ex.trade_type == "FLIP":
                            pnl_str = f"${ex.pnl:+.2f}" if ex.pnl is not None else "n/a"
                            print(f"  [FLIP ] -> {ex.side} YU {ex.asset}  PnL {pnl_str}")
                else:
                    print("  [No actions this cycle]")

                status   = self.trader.get_status()
                capital  = status['capital']
                exposure = status['exposure_pct']
                unreal   = status.get('unrealized_pnl', 0)

                print(f"\n  Capital:    ${capital:,.2f}  |  Exposure: {exposure:.1%}"
                      f"  |  Unrealized PnL: ${unreal:+.2f}")
                print(f"  Positions:  {status['active_positions']}"
                      f"  |  Synth: {status['synth_stats']['calls_today']}/{SYNTH_DAILY_CALL_LIMIT}")

                if status['positions']:
                    print("\n  Open positions:")
                    for asset, pos in status['positions'].items():
                        fixed     = pos.get('entry_fixed_rate', 0.0)
                        flt       = pos.get('entry_funding', 0.0)
                        pnl       = pos.get('unrealized_pnl', 0.0)
                        collat    = pos.get('size', 0.0)
                        notional  = pos.get('notional', collat)
                        lev       = pos.get('leverage', 1.0)
                        spread    = int(abs(fixed - flt) * 10_000)
                        # Daily carry and PnL both use notional (not collateral)
                        daily     = pos.get('daily_carry', abs(fixed - flt) * notional / 365)
                        pnl_str   = f"${pnl:+.4f}" if abs(pnl) < 0.01 else f"${pnl:+.2f}"
                        print(f"    [{pos['side']}] {asset} [{pos.get('venue','?')}] YU"
                              f"  collateral=${collat:.0f}  notional=${notional:,.0f}"
                              f"  ({lev:.0f}x)  hold={pos['hold_hours']:.1f}h")
                        print(f"      float={flt:.2%} fixed={fixed:.2%}"
                              f"  carry={spread}bps  daily=${daily:.4f}"
                              f"  unrealized={pnl_str}")

                if not self.running:
                    break

                print(f"\n  Sleeping {self.cycle_interval}s...")
                self._interruptible_sleep()

        except KeyboardInterrupt:
            print("\n\n[Session] Interrupted by user")
        except Exception as fatal_err:
            import traceback
            print(f"\n\n[Session] FATAL ERROR: {fatal_err}")
            traceback.print_exc()
            print("[Session] Exiting with code 2 so watchdog can restart...")
            self._shutdown()
            sys.exit(2)
        finally:
            self._shutdown()

        return 0

    def _shutdown(self):
        print("\n" + "=" * 70)
        print("SESSION COMPLETE -- FINAL SUMMARY")
        print("=" * 70)

        if self.trader:
            self.trader.save_state()   # ensure final capital is persisted
            status      = self.trader.get_status()
            trade_stats = status.get('trade_stats', {})
            portfolio   = status.get('portfolio', {})

            elapsed = (datetime.now() - self.start_time).total_seconds() / 3600 if self.start_time else 0
            print(f"\nRun time:       {elapsed:.1f}h  ({self.trader.cycle_count} cycles)")
            print(f"Capital:        ${portfolio.get('total_capital', self.capital):,.2f}")
            print(f"Unrealized PnL: ${portfolio.get('unrealized_pnl', 0):+.2f}")
            print(f"\nTrades: {trade_stats.get('total_trades', 0)}"
                  f"  |  Win rate: {trade_stats.get('win_rate', 0):.1f}%"
                  f"  |  Avg hold: {trade_stats.get('avg_hold_time', 0):.1f}h")
            print(f"Synth calls:    {status['synth_stats']['calls_today']}/{SYNTH_DAILY_CALL_LIMIT}")

            print(f"\nData files:")
            for name, path in status.get('log_paths', {}).items():
                print(f"  {name}: {path}")

            self.trader.shutdown()

        # Stop SDK bridge process if we started it
        if self._sdk_proc:
            try:
                self._sdk_proc.terminate()
                print("\n[SDK] Bridge stopped")
            except Exception:
                pass

        # Stop HL WebSocket if used
        if HL_WEBSOCKET_ENABLED:
            try:
                from src.api.hl_websocket import get_hl_ws_client
                c = get_hl_ws_client()
                if c:
                    c.stop()
                    print("\n[HL-WS] Stopped")
            except Exception:
                pass

        print("\n" + "=" * 70)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    _acquire_lock()   # Abort if another session is already running

    parser = argparse.ArgumentParser(
        description="Boros Funding Rate Paper Trader",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument('--hours',    type=float, default=24.0, help='Session duration in hours (default: 24)')
    parser.add_argument('--capital',  type=float, default=1000.0, help='Capital in USD (default: 1000)')
    parser.add_argument('--interval', type=int,   default=300,  help='Seconds between cycles (default: 300 = 5 min)')
    args = parser.parse_args()

    session = PaperTradingSession(
        capital=args.capital,
        duration_hours=args.hours,
        cycle_interval=args.interval,
    )
    sys.exit(session.run())


if __name__ == "__main__":
    main()
