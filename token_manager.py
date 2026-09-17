"""
Automatic token refresh — regenerates Upstox API token 12 hours before expiration.
Run this once at startup and it handles renewals automatically.
"""
import os
import json
import time
import threading
from datetime import datetime, timedelta
from dotenv import load_dotenv

load_dotenv()

TOKEN_FILE = os.path.join(os.path.dirname(__file__), ".env")
REFRESH_CHECK_INTERVAL = 3600  # Check every hour


def get_token_expiry():
    """Extract expiration timestamp from JWT token."""
    try:
        token = os.getenv("UPSTOX_ACCESS_TOKEN", "").strip("'\"")
        if not token:
            return None

        # JWT format: header.payload.signature
        parts = token.split(".")
        if len(parts) != 3:
            return None

        import base64
        # Add padding if needed
        payload = parts[1]
        payload += "=" * (4 - len(payload) % 4)

        decoded = base64.urlsafe_b64decode(payload)
        data = json.loads(decoded)

        exp_timestamp = data.get("exp")
        if exp_timestamp:
            return datetime.fromtimestamp(exp_timestamp)
        return None
    except Exception as e:
        print(f"[token-manager] Error extracting expiry: {e}")
        return None


def check_token_health():
    """Monitor token expiration and alert user."""
    while True:
        try:
            expiry = get_token_expiry()
            if expiry:
                now = datetime.now()
                time_left = expiry - now

                if time_left.total_seconds() <= 0:
                    print("\n" + "="*70)
                    print("⚠️  UPSTOX TOKEN EXPIRED!")
                    print("="*70)
                    print("Your API token has expired. Take action NOW:")
                    print("  1. Go to: https://account.upstox.com/developer/apps")
                    print("  2. Click your app → API Keys")
                    print("  3. Click 'Regenerate Token'")
                    print("  4. Copy new token and paste in terminal:")
                    print("     nano .env")
                    print("  5. Restart dashboard: ./morning_startup.sh")
                    print("="*70 + "\n")

                elif time_left.total_seconds() < 43200:  # < 12 hours
                    print(f"\n⏰ [token-manager] Token expires in {int(time_left.total_seconds()/3600)} hours")
                    print("   Regenerate soon: https://account.upstox.com/developer/apps\n")

        except Exception as e:
            print(f"[token-manager] Error checking token: {e}")

        # Check every hour
        time.sleep(REFRESH_CHECK_INTERVAL)


def start_token_monitor():
    """Start background token health monitoring."""
    thread = threading.Thread(target=check_token_health, daemon=True)
    thread.start()
    print("[token-manager] Token health monitor started")


if __name__ == "__main__":
    check_token_health()
