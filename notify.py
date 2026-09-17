"""
Native macOS notification helper via terminal-notifier
(brew install terminal-notifier) — more reliable than osascript's
'display notification', which doesn't register consistently on newer macOS.
"""
import shutil
import subprocess

TERMINAL_NOTIFIER = shutil.which("terminal-notifier") or "/opt/homebrew/bin/terminal-notifier"


def send_notification(title: str, message: str, sound: str = "Glass"):
    subprocess.run(
        [TERMINAL_NOTIFIER, "-title", title, "-message", message, "-sound", sound],
        check=False,
    )
