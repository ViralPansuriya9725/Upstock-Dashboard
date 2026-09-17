"""
Run this once per trading day to refresh your Upstox access token.
Upstox access tokens expire daily around 3:30 AM IST, so this must be
re-run each morning before the paper trader (or a live trader) can work.

No copy-pasting required: this spins up a tiny local web server that
catches the login redirect automatically, grabs the auth code from it,
and shuts itself down.
"""
import os
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests
from dotenv import load_dotenv, set_key

ENV_PATH = os.path.join(os.path.dirname(__file__), ".env")
load_dotenv(ENV_PATH)

API_KEY = os.getenv("UPSTOX_API_KEY")
API_SECRET = os.getenv("UPSTOX_API_SECRET")
REDIRECT_URI = os.getenv("UPSTOX_REDIRECT_URI", "http://127.0.0.1:3000/callback")

CALLBACK_HOST = "127.0.0.1"
CALLBACK_PORT = int(urllib.parse.urlparse(REDIRECT_URI).port or 3000)


class CallbackHandler(BaseHTTPRequestHandler):
    received_code = None

    def do_GET(self):
        params = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        CallbackHandler.received_code = params.get("code", [None])[0]

        self.send_response(200)
        self.send_header("Content-type", "text/html")
        self.end_headers()
        if CallbackHandler.received_code:
            message = "<h2>Login successful.</h2><p>You can close this tab and go back to the terminal.</p>"
        else:
            message = "<h2>Login failed.</h2><p>No authorization code received. You can close this tab.</p>"
        self.wfile.write(f"<html><body style='font-family:sans-serif;text-align:center;margin-top:80px;'>{message}</body></html>".encode())

    def log_message(self, format, *args):
        pass  # keep the terminal quiet


def main():
    if not API_KEY or not API_SECRET:
        print("Missing UPSTOX_API_KEY or UPSTOX_API_SECRET in .env — set those first.")
        return

    auth_url = (
        "https://api.upstox.com/v2/login/authorization/dialog"
        f"?response_type=code&client_id={API_KEY}&redirect_uri={REDIRECT_URI}"
    )

    server = HTTPServer((CALLBACK_HOST, CALLBACK_PORT), CallbackHandler)

    print("Opening your browser to log in to Upstox...")
    print(f"If it doesn't open automatically, visit:\n{auth_url}\n")
    webbrowser.open(auth_url)

    print("Waiting for you to log in and approve in the browser...")
    server.handle_request()  # blocks until the one redirect request arrives

    code = CallbackHandler.received_code
    if not code:
        print("No authorization code received — please try again.")
        return

    resp = requests.post(
        "https://api.upstox.com/v2/login/authorization/token",
        data={
            "code": code,
            "client_id": API_KEY,
            "client_secret": API_SECRET,
            "redirect_uri": REDIRECT_URI,
            "grant_type": "authorization_code",
        },
        headers={"accept": "application/json"},
    )
    resp.raise_for_status()
    token = resp.json()["access_token"]

    set_key(ENV_PATH, "UPSTOX_ACCESS_TOKEN", token)
    print("\nAccess token saved to .env — valid until ~3:30 AM tomorrow.")


if __name__ == "__main__":
    main()
