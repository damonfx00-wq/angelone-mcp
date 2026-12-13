"""Angel One SmartAPI session handling: TOTP login, auto re-login, rate limiting."""
from __future__ import annotations

import os
import re
import logging
import threading
import time
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
import requests

PROJECT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.getenv("ANGEL_DATA_DIR", PROJECT_DIR / "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)

load_dotenv(PROJECT_DIR / ".env")

# Angel returns these when the JWT is invalid/expired (sessions expire around midnight IST).
TOKEN_ERRORS = {"AG8001", "AG8002", "AG8003", "AB8050", "AB8051", "AB1010"}

# Minimum spacing between calls (seconds), per endpoint family. Angel limits:
# Space market snapshots at least one second apart, including spot lookups.
_SPACING = {"getCandleData": 0.36, "getOIData": 0.36, "getMarketData": 1.05, "default": 0.11}


class AngelError(RuntimeError):
    pass


class BrokerFailure(AngelError):
    """Only predefined messages and broker code formats may reach public callers."""
    def __init__(self, stage: str, code=None):
        self.stage = stage
        self.code = code if isinstance(code, str) and re.fullmatch(r"A[BG]\d{4}", code) else None
        super().__init__(stage + (f" ({self.code})" if self.code else ""))


def history_error(exc: Exception) -> str:
    if isinstance(exc, BrokerFailure):
        return str(exc)
    if isinstance(exc, AngelError) and str(exc).startswith("Symbol "):
        return "Instrument lookup failed. Check symbol and exchange with search_instruments."
    if isinstance(exc, requests.RequestException):
        return "Instrument directory download failed. Check Render network access."
    logging.warning("History processing failed (%s)", type(exc).__name__)
    return "History processing failed. Check the Render service logs."


def _failure(stage: str, exc: Exception) -> BrokerFailure:
    logging.warning("Angel One %s failed (%s)", stage, type(exc).__name__)
    if isinstance(exc, requests.RequestException):
        return BrokerFailure(f"Angel One {stage} network failure. Check service connectivity.")
    if type(exc).__name__ == "DataException":
        return BrokerFailure(f"Angel One {stage} returned a non-JSON response. Check broker access from Render.")
    return BrokerFailure(f"Angel One {stage} failed. Check the Render service logs.")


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
        self._login_retry_at = 0.0
        self._login_failure = None
        self._last_call: dict[str, float] = {}
        self.client_code: str | None = None

    # -- auth ---------------------------------------------------------------
    def login(self) -> dict:
        with self._lock:
            if self._login_failure and time.monotonic() < self._login_retry_at:
                raise BrokerFailure(self._login_failure.stage, self._login_failure.code)
            try:
                return self._login()
            except Exception as exc:
                failure = exc if isinstance(exc, BrokerFailure) else _failure("login", exc)
                self._login_failure = BrokerFailure(failure.stage, failure.code)
                self._login_retry_at = time.monotonic() + 60
                raise failure from None

    def _login(self) -> dict:
        import pyotp

        api_key = _env("ANGEL_API_KEY")
        client = _env("ANGEL_CLIENT_CODE")
        pin = _env("ANGEL_PIN")
        totp_secret = "".join(_env("ANGEL_TOTP_SECRET").split())
        try:
            totp = pyotp.TOTP(totp_secret)
        except ValueError:
            raise BrokerFailure("Invalid TOTP setup secret. Configure the Base32 secret, not a rotating code.") from None

        from SmartApi import SmartConnect

        # SmartConnect writes ./logs/<date>/app.log relative to CWD; keep it inside our data dir.
        cwd = os.getcwd()
        os.chdir(DATA_DIR)
        try:
            api = SmartConnect(api_key=api_key)
        finally:
            os.chdir(cwd)
        # SmartApi's logger dumps request headers (incl. API key) on errors; silence it.
        import logzero
        logzero.loglevel(logging.CRITICAL + 10)
        logging.getLogger("SmartApi").setLevel(logging.CRITICAL + 10)

        resp = api.generateSession(client, pin, totp.now())
        if not isinstance(resp, dict) or not resp.get("status"):
            code = resp.get("errorcode") if isinstance(resp, dict) else ""
            raise BrokerFailure("Angel One rejected login. Verify the four broker credentials in Render.", code)

        self._api = api
        self._login_failure = None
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
            api = self.api  # Login failures must not retry the same credentials in this loop.
            self._throttle(method)
            try:
                resp = getattr(api, method)(*args)
            except Exception as exc:  # SmartApi raises on HTTP / token errors
                last_exc = exc
                text = str(exc)
                if "Token" in type(exc).__name__ and attempt == 0:
                    self._api = None
                elif "rate" in text.lower() or "access denied" in text.lower():
                    time.sleep(1.5 * (attempt + 1))
                elif attempt == retries or (method == "getCandleData" and not isinstance(exc, (requests.Timeout, requests.ConnectionError))):
                    break
                continue

            if isinstance(resp, dict) and resp.get("status") is False:
                code = str(resp.get("errorcode") or "")
                if code in TOKEN_ERRORS and attempt == 0 and retries:
                    self._api = None
                    continue
                if (code == "AB1021" or "too many" in str(resp.get("message", "")).lower()) and attempt < retries:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                if method == "getCandleData" and code != "AB9019" and "No Data" not in str(resp.get("message")):
                    raise BrokerFailure("Angel One rejected the historical data request. Check API access and instrument.", code)
                raise AngelError(f"{method} failed: {resp.get('message')} ({code})")
            return resp
        if method == "getCandleData" and last_exc:
            raise _failure("historical data request", last_exc) from None
        raise AngelError(f"{method} failed after retries: {last_exc}")

    def data(self, method: str, *args: Any) -> Any:
        resp = self.call(method, *args)
        return resp.get("data") if isinstance(resp, dict) else resp


session = AngelSession()
