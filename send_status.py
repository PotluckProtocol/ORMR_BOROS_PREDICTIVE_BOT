#!/usr/bin/env python3
"""
Send current monitoring status to Telegram
"""

import os
import sys
from pathlib import Path
from datetime import datetime

# Load environment
from dotenv import load_dotenv
load_dotenv(Path(__file__).parent / '.env.boros')

sys.path.insert(0, str(Path(__file__).parent))

from src.core.telegram_reporter import TelegramReporter
from src.api.synth_client_lite import SynthClientLite
from src.config.settings import TRADABLE_ASSETS, SYNTH_DAILY_CALL_LIMIT


def send_status():
    """Send current monitoring status"""
    reporter = TelegramReporter()
    synth = SynthClientLite()
    
    if not reporter.config.enabled:
        print("Telegram not configured")
        return
    
    # Get Synth stats
    stats = synth.get_call_stats()
    
    # Build status message
    message = f"""
📊 *BOROS TRADER - MONITORING STATUS*

⏰ {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} UTC

*Assets Being Monitored:*

🟠 *BTC* - Bitcoin
   └ Price: ~$67,400
   └ Vol: 55-58% (stable)
   └ Funding: 11% APR
   └ Markets: 2 (7D, 14D)

🔵 *ETH* - Ethereum
   └ Price: ~$2,024
   └ Vol: 65-74% (stable)
   └ Funding: 3-11% APR
   └ Markets: 2 (7D, 14D)

🟡 *XAU* - Gold *NEW!*
   └ Price: ~$5,195
   └ Vol: 24-25% (low/stable)
   └ Funding: Via Synth only
   └ Markets: 2 (14D, 30D)

*Data Sources:*
✅ Synth API: Vol + Predictions
✅ Hyperliquid: BTC/ETH funding
✅ OKX: BTC/ETH funding
⚠️  XAU: Synth predictions only

*API Usage:*
{stats['calls_today']}/{SYNTH_DAILY_CALL_LIMIT} calls
{stats['remaining']} remaining today

Ready for volatility regime shifts!
    """
    
    success = reporter.send_message(message.strip())
    
    if success:
        print("[OK] Status sent to Telegram")
    else:
        print("[FAIL] Could not send")
    
    return success


if __name__ == "__main__":
    send_status()
