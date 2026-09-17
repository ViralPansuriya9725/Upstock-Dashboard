"""
Combined watchlist — all F&O stocks plus the 3 major indices.
Use this in scripts that should cover everything; use watchlist.py or
index_watchlist.py directly if you want just one or the other.
"""
from index_watchlist import INDEX_WATCHLIST
from watchlist import WATCHLIST

FULL_WATCHLIST = {**WATCHLIST, **INDEX_WATCHLIST}
