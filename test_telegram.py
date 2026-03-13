#!/usr/bin/env python3
"""
Test Telegram Bot Connection
Sends a test message without affecting the paper trading session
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


def send_test_message():
    """Send test message to Telegram"""
    print("="*70)
    print("TELEGRAM BOT TEST")
    print("="*70)
    
    # Initialize reporter
    reporter = TelegramReporter()
    
    if not reporter.config.enabled:
        print("\n[ERROR] Telegram not configured properly")
        print("Check that TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are set in .env.boros")
        return False
    
    print(f"\nBot Token: {reporter.config.bot_token[:20]}...{reporter.config.bot_token[-4:]}")
    print(f"Chat ID: {reporter.config.chat_id}")
    print(f"Time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    
    # Send test message
    message = f"""
🧪 *TEST MESSAGE FROM BOROS TRADER*

⏰ {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} UTC

✅ Bot is working correctly!
Paper trading session continues in background.

You'll receive updates every 15 minutes.
    """
    
    print("\nSending test message...")
    success = reporter.send_message(message.strip())
    
    if success:
        print("[OK] Test message sent successfully!")
        print(f"Total messages sent: {reporter.message_count}")
    else:
        print("[FAIL] Failed to send message")
        print("Check bot token and chat ID")
    
    return success


if __name__ == "__main__":
    success = send_test_message()
    sys.exit(0 if success else 1)
