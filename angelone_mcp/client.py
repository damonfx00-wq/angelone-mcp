"""Angel One SmartAPI session handling: TOTP login, auto re-login, rate limiting."""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

PROJECT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.getenv("ANGEL_DATA_DIR", PROJECT_DIR / "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)

load_dotenv(PROJECT_DIR / ".env")

# Angel returns these when the JWT is invalid/expired (sessions expire around midnight IST).
TOKEN_ERRORS = {"AG8001", "AG8002", "AG8003", "AB8050", "AB8051", "AB1010"}

# Minimum spacing between calls (seconds), per endpoint family. Angel limits:
# historical candles ~3 req/s, quotes ~10 req/s, orders ~20 req/s.
_SPACING = {"getCandleData": 0.36, "getOIData": 0.36, "getMarketData": 0.11, "default": 0.11}


class AngelError(RuntimeError):
    pass


def _env(key: str) -> str:
    val = os.getenv(key, "").strip()
    if not val:
        raise AngelError(
            f"Missing {key}. Copy .env.example to .env in {PROJECT_DIR} and fill in your SmartAPI credentials."
        )
    return val


def trading_enabled() -> bool:
    return os.getenv("ANGEL_ENABLE_TRADING", "false").strip().lower() in {"1", "true", "yes"}


class AngelSession:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._api = None
        self._login_at = 0.0
        self._last_call: dict[str, float] = {}
        self.client_code: str | None = None

    # -- auth ---------------------------------------------------------------
    def login(self) -> dict:
        import pyotp
        from SmartApi import SmartConnect

        api_key = _env("ANGEL_API_KEY")
        client = _env("ANGEL_CLIENT_CODE")
        pin = _env("ANGEL_PIN")
        totp_secret = _env("ANGEL_TOTP_SECRET")

        # SmartConnect writes ./logs/<date>/app.log relative to CWD; keep it inside our data dir.
        cwd = os.getcwd()
        os.chdir(DATA_DIR)
        try:
            api = SmartConnect(api_key=api_key)
        finally:
            os.chdir(cwd)
        # SmartApi's logger dumps request headers (incl. API key) on errors; silence it.
        import logging
        import logzero
        logzero.loglevel(logging.CRITICAL + 10)
        logging.getLogger("SmartApi").setLevel(logging.CRITICAL + 10)

        resp = api.generateSession(client, pin, pyotp.TOTP(totp_secret).now())
        if not isinstance(resp, dict) or not resp.get("status"):
            msg = resp.get("message") if isinstance(resp, dict) else resp
            code = resp.get("errorcode") if isinstance(resp, dict) else ""
            raise AngelError(f"Login failed: {msg} {code}".strip())

        self._api = api
        self._login_at = time.time()
        self.client_code = client
        data = resp.get("data") or {}
        return {"client_code": client, "name": data.get("name"), "exchanges": data.get("exchanges")}

    @property
    def api(self):
        with self._lock:
            # Sessions die at midnight IST; refresh proactively after 8h too.
            if self._api is None or time.time() - self._login_at > 8 * 3600:
                self.login()
            return self._api

    def logged_in(self) -> bool:
        return self._api is not None

    # -- calls --------------------------------------------------------------
    def _throttle(self, name: str) -> None:
        spacing = _SPACING.get(name, _SPACING["default"])
        with self._lock:
            wait = self._last_call.get(name, 0.0) + spacing - time.time()
            if wait > 0:
                time.sleep(wait)
            self._last_call[name] = time.time()

    def call(self, method: str, *args: Any, retries: int = 5) -> Any:
        """Call a SmartConnect method, re-logging in on token errors and retrying on rate limits."""
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            self._throttle(method)
            try:
                resp = getattr(self.api, method)(*args)
            except Exception as exc:  # SmartApi raises on HTTP / token errors
                last_exc = exc
                text = str(exc)
                if "Token" in type(exc).__name__ or "token" in text.lower() or "403" in text:
                    self._api = None
                elif "rate" in text.lower() or "access denied" in text.lower():
                    time.sleep(1.5 * (attempt + 1))
                elif attempt == retries:
                    break
                continue

            if isinstance(resp, dict) and resp.get("status") is False:
                code = str(resp.get("errorcode") or "")
                if code in TOKEN_ERRORS and attempt < retries:
                    self._api = None
                    continue
                if (code == "AB1021" or "too many" in str(resp.get("message", "")).lower()) and attempt < retries:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                raise AngelError(f"{method} failed: {resp.get('message')} ({code})")
            return resp
        raise AngelError(f"{method} failed after retries: {last_exc}")

    def data(self, method: str, *args: Any) -> Any:
        resp = self.call(method, *args)
        return resp.get("data") if isinstance(resp, dict) else resp


session = AngelSession()
