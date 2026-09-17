"""
Cache historical data locally for instant startup.
Saves data after warm-up, loads from cache on next start (instant).
Refreshes cache in background without blocking dashboard.
"""
import os
import json
import gzip
import time
from datetime import datetime

CACHE_DIR = os.path.join(os.path.dirname(__file__), ".cache")
CACHE_FILE = os.path.join(CACHE_DIR, "historical_data.json.gz")
CACHE_METADATA = os.path.join(CACHE_DIR, "cache_metadata.json")


def ensure_cache_dir():
    """Create cache directory if it doesn't exist."""
    os.makedirs(CACHE_DIR, exist_ok=True)


def save_cache(data: dict):
    """Save historical data to compressed cache file."""
    try:
        ensure_cache_dir()
        with gzip.open(CACHE_FILE, 'wt', encoding='utf-8') as f:
            json.dump(data, f)

        # Save metadata
        metadata = {
            "saved_at": datetime.now().isoformat(),
            "keys_count": len(data),
            "size_mb": os.path.getsize(CACHE_FILE) / (1024*1024)
        }
        with open(CACHE_METADATA, 'w') as f:
            json.dump(metadata, f, indent=2)

        print(f"[cache] Saved {len(data)} instruments to cache ({metadata['size_mb']:.2f} MB)")
        return True
    except Exception as e:
        print(f"[cache] Error saving cache: {e}")
        return False


def load_cache() -> dict:
    """Load historical data from cache (instant)."""
    try:
        if not os.path.exists(CACHE_FILE):
            print("[cache] No cache found — will fetch from API")
            return None

        with gzip.open(CACHE_FILE, 'rt', encoding='utf-8') as f:
            data = json.load(f)

        if os.path.exists(CACHE_METADATA):
            with open(CACHE_METADATA, 'r') as f:
                metadata = json.load(f)
            age_hours = (datetime.now() - datetime.fromisoformat(metadata["saved_at"])).total_seconds() / 3600
            print(f"[cache] ✅ Loaded {len(data)} instruments from cache (age: {age_hours:.1f}h)")
        else:
            print(f"[cache] ✅ Loaded {len(data)} instruments from cache")

        return data
    except Exception as e:
        print(f"[cache] Error loading cache: {e}")
        return None


def clear_cache():
    """Clear all cached data."""
    try:
        if os.path.exists(CACHE_FILE):
            os.remove(CACHE_FILE)
        if os.path.exists(CACHE_METADATA):
            os.remove(CACHE_METADATA)
        print("[cache] Cache cleared")
        return True
    except Exception as e:
        print(f"[cache] Error clearing cache: {e}")
        return False
