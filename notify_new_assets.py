#!/usr/bin/env python3
"""
Notify about new assets added to monitoring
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


def notify_new_assets():
    """Send notification about asset expansion"""
    reporter = TelegramReporter()
    
    if not reporter.config.enabled:
        print("Telegram not configured")
        return False
    
    message = """
📊 *BOROS TRADER - ASSET EXPANSION*

*Now Monitoring:*

🟠 *BTC* (Bitcoin)
   └ Crypto perp leader

🔵 *ETH* (Ethereum) 
   └ Secondary crypto

🟡 *XAU* (Gold)
   └ Precious metal - NEW!

*Asset Coverage:*
• Crypto: BTC, ETH
• Commodities: XAU (Gold)

*Data Sources:*
• Synth API: Volatility + predictions ✅
• Hyperliquid: BTC, ETH funding ✅
• Binance/OKX: All assets ✅
• Note: XAU has limited perp venues

*Strategy:*
Each asset uses Synth vol predictions
for funding rate forecasting.

Ready to trade across all markets!
    """
    
    success = reporter.send_message(message.strip())
    
    if success:
        print("[OK] Asset expansion notification sent!")
    else:
        print("[FAIL] Could not send notification")
    
    return success


if __name__ == "__main__":
    notify_new_assets()
