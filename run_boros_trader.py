#!/usr/bin/env python3
"""
Boros Funding Rate Trader - Main Entry Point

Isolated from market maker bot - run this independently to trade funding rates
on Boros/Pendle using Synth predictive volatility data.

Usage:
    python run_boros_trader.py --mode scan       # Scan for opportunities only
    python run_boros_trader.py --mode trade      # Run trading loop
    python run_boros_trader.py --status          # Check current status
"""

import os
import sys
import time
import argparse
from pathlib import Path
from typing import Optional

# Load .env.boros if present (Telegram tokens, wallet key, etc.)
_env_file = Path(__file__).parent / '.env.boros'
if _env_file.exists():
    with open(_env_file) as _f:
        for _line in _f:
            _line = _line.strip()
            if not _line or _line.startswith('#') or '=' not in _line:
                continue
            # Only take the part before any inline comment
            key, _, val = _line.partition('=')
            key = key.strip()
            # Skip lines with spaces in key (inline comments like "# 30%")
            if ' ' in key:
                continue
            # Strip inline comments: "value  # comment" -> "value"
            if '  #' in val:
                val = val[:val.index('  #')]
            val = val.strip().strip('"').strip("'")
            os.environ.setdefault(key, val)

# Add boros_trader to path
sys.path.insert(0, str(Path(__file__).parent))

from src.strategies.vol_regime_trader import VolRegimeTrader
from src.config.settings import DRY_RUN, TRADABLE_ASSETS, PRIMARY_ASSET
from src.api.boros_sdk_wrapper import BorosSDKWrapper


BANNER = """
=================================================================
                   BOROS FUNDING RATE TRADER

  Strategy: Volatility Regime -> Funding Rate Prediction
  Assets: BTC, ETH, SOL
  Synth Calls: ~216/day (3 assets x 1h refresh)
=================================================================
"""


def print_status(trader: VolRegimeTrader):
    """Print current trader status"""
    status    = trader.get_status()
    portfolio = status.get('portfolio', {})
    positions = status.get('positions', {})
    synth     = status.get('synth_stats', {})
    trades    = status.get('trade_stats', {})

    print("\n" + "="*60)
    print("STATUS REPORT")
    print("="*60)

    # Capital / exposure
    capital      = portfolio.get('total_capital', status.get('capital', 0))
    exposure_pct = portfolio.get('exposure_pct',  status.get('exposure_pct', 0))
    available    = portfolio.get('available_capacity', 0)
    unrealized   = portfolio.get('unrealized_pnl', status.get('unrealized_pnl', 0))
    print(f"\nCapital:    ${capital:,.2f}  |  Exposure: {exposure_pct:.1%}")
    print(f"Available:  ${available:,.0f}  |  Unrealized PnL: ${unrealized:+.2f}")

    # Open positions
    print(f"\nActive Positions: {len(positions)}")
    for asset, pos in positions.items():
        fixed   = pos.get('entry_fixed_rate', 0.0)
        flt     = pos.get('entry_funding', 0.0)
        pnl     = pos.get('unrealized_pnl', 0.0)
        notional = pos.get('notional', pos.get('size', 0.0))
        print(f"  {asset} [{pos.get('venue','?')}]: {pos['side']} YU  "
              f"collateral=${pos.get('size',0):.0f}  notional=${notional:,.0f}  "
              f"hold={pos.get('hold_hours',0):.1f}h")
        print(f"    Float: {flt:.2%}  Fixed: {fixed:.2%}  "
              f"Edge: {abs(fixed-flt)*10000:.0f}bps  Unrealized PnL: ${pnl:+.2f}")

    # Performance
    print(f"\nTrades: {trades.get('total_trades',0)}  |  "
          f"Win rate: {trades.get('win_rate',0):.1f}%  |  "
          f"Avg hold: {trades.get('avg_hold_time',0):.1f}h  |  "
          f"Total PnL: ${trades.get('total_pnl',0):+.2f}")

    # Health
    health = status.get('health_status', 'healthy')
    print(f"\nSystem health: {health.upper()}")

    # Synth API
    print(f"\nSynth API: {synth.get('calls_today',0)}/{synth.get('daily_limit',250)} "
          f"calls today ({synth.get('percentage',0):.1f}%)")
    print("="*60)


def run_scan(trader: VolRegimeTrader):
    """Run a single scan cycle"""
    print("\n[Scan] Running opportunity scan...")
    executions = trader.run_cycle()
    
    if executions:
        print(f"\n[Results] {len(executions)} action(s) taken:")
        for ex in executions:
            status = "[OK]" if ex.success else "[FAIL]"
            print(f"  {status} {ex.trade_type} {ex.asset}: {ex.error or 'Success'}")
    else:
        print("\n[Results] No actions taken")


def run_trading_loop(trader: VolRegimeTrader, interval_sec: int = 300):
    """Run continuous trading loop"""
    print(f"\n[Trader] Starting trading loop (interval: {interval_sec}s)")
    print(f"[Trader] DRY_RUN = {DRY_RUN}")
    print(f"[Trader] Press Ctrl+C to stop\n")
    
    cycle = 0
    try:
        while True:
            cycle += 1
            print(f"\n{'='*60}")
            print(f"Cycle #{cycle} - {time.strftime('%Y-%m-%d %H:%M:%S')}")
            print('='*60)
            
            # Run trading cycle
            executions = trader.run_cycle()
            
            # Print results
            if executions:
                for ex in executions:
                    status = "[OK]" if ex.success else "[FAIL]"
                    if ex.trade_type == "OPEN":
                        print(f"  {status} OPENED {ex.side} YU on {ex.asset} (${ex.size:.0f})")
                    elif ex.trade_type == "CLOSE":
                        print(f"  {status} CLOSED {ex.side} YU on {ex.asset} (PnL: ${ex.pnl:.2f})")
            else:
                print("  No actions this cycle")
            
            # Print status every 5 cycles
            if cycle % 5 == 0:
                print_status(trader)
            
            # Wait for next cycle
            print(f"\n  [Sleeping {interval_sec}s...]")
            time.sleep(interval_sec)
            
    except KeyboardInterrupt:
        print("\n\n[Trader] Stopped by user")
        trader.save_state()
        trader.shutdown()
        print_status(trader)


def check_sdk_bridge() -> bool:
    """Check if Boros SDK bridge is running"""
    boros = BorosSDKWrapper()
    if boros.health_check():
        print("[OK] Boros SDK bridge is running")
        return True
    else:
        print("[FAIL] Boros SDK bridge is NOT running")
        print("\nTo start the bridge:")
        print("  cd boros_trader/sdk")
        print("  npm start")
        print("\nThe bridge must be running before trading.")
        return False


def main():
    parser = argparse.ArgumentParser(
        description="Boros Funding Rate Trader",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python run_boros_trader.py --check       # Check SDK bridge status
  python run_boros_trader.py --status      # Print current status
  python run_boros_trader.py --mode scan   # Single scan for opportunities
  python run_boros_trader.py --mode trade  # Start trading loop
        """
    )
    
    parser.add_argument(
        '--mode',
        choices=['scan', 'trade'],
        default='scan',
        help='Operation mode (default: scan)'
    )
    
    parser.add_argument(
        '--interval',
        type=int,
        default=300,
        help='Trading loop interval in seconds (default: 300 = 5 min)'
    )
    
    parser.add_argument(
        '--status',
        action='store_true',
        help='Print current status and exit'
    )
    
    parser.add_argument(
        '--check',
        action='store_true',
        help='Check SDK bridge and exit'
    )
    
    parser.add_argument(
        '--capital',
        type=float,
        default=1000.0,
        help='Trading capital in USD (default: 1000)'
    )
    
    args = parser.parse_args()
    
    print(BANNER)
    
    # Check mode
    if args.check:
        check_sdk_bridge()
        return
    
    # Check SDK bridge before proceeding
    if not check_sdk_bridge():
        return
    
    # Initialize trader
    print(f"\n[Init] Initializing trader with ${args.capital:.0f} capital")
    print(f"[Init] Assets: {', '.join(TRADABLE_ASSETS)}")
    print(f"[Init] Primary: {PRIMARY_ASSET}")
    print(f"[Init] DRY_RUN: {DRY_RUN}")
    
    trader = VolRegimeTrader(capital=args.capital)
    trader.load_state()

    # Send Telegram startup notification
    from src.core.telegram_reporter import TelegramReporter
    if trader.telegram.config.enabled:
        trader.telegram.send_startup_report(args.capital, TRADABLE_ASSETS)

    # Status mode
    if args.status:
        print_status(trader)
        return
    
    # Scan mode
    if args.mode == 'scan':
        run_scan(trader)
        print_status(trader)
    
    # Trade mode
    elif args.mode == 'trade':
        run_trading_loop(trader, interval_sec=args.interval)


if __name__ == "__main__":
    main()
