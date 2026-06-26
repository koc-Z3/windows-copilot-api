"""Session pool — hands an account's auth to a request, gets it back when done.

Mirrors qwen-gate's sessionPool.ts, adapted for Python and Copilot's fresh-WS-per-request model.

Key difference from qwen-gate:
  - qwen-gate's pool holds open chatId sessions and reuses them across turns.
  - This pool holds auth state (cookies + token) and the WebSocket is opened
    fresh inside CopilotClient.create_completion() each time.
  - So the pool's job is: give out auth, count in-flight, handle throttle.

Lazy init: auth is loaded on first acquire() per account, not at startup.
This means the server starts even if some accounts haven't been logged in yet.
"""

from __future__ import annotations

import threading
import time
from typing import Optional

from copilot.auth import load_auth

from .accounts import (
    AccountEntry,
    get_account,
    get_account_stats,
    get_available_count,
    get_entries,
    increment_in_flight,
    decrement_in_flight,
    increment_total_requests,
    pick_account,
    register_account,
    set_auth,
    throttle_account,
)
from .config import ACCOUNTS_FROM_ENV, DEFAULT_THROTTLE_MS


class AccountPool:
    """A pool of accounts. Call acquire() to get an account's auth; release()
    when done. Failed accounts are throttled and retried automatically.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._initialised = False

    # ------------------------------------------------------------------
    # Init
    # ------------------------------------------------------------------

    def init(self) -> None:
        """Register all accounts from config (call once at startup)."""
        if self._initialised:
            return
        with self._lock:
            if self._initialised:
                return
            if not ACCOUNTS_FROM_ENV:
                print("[pool] No multi-account config found — running single-account.")
                return
            for email, password in ACCOUNTS_FROM_ENV:
                entry = register_account(email, password)
                print(f"[pool] Registered account: {email} -> {entry.profile_dir}")
            self._initialised = True

    # ------------------------------------------------------------------
    # Auth loading
    # ------------------------------------------------------------------

    def _load_auth(self, entry: AccountEntry) -> None:
        """Load (or reload) auth for a single account from its browser profile.

        Called lazily on first acquire(), and again on refresh_auth().
        Uses copilot.auth.load_auth() which reads the cached token.json from
        the account's profile directory.
        """
        try:
            auth = load_auth(
                path=f"{entry.profile_dir}/token.json",
                profile_dir=entry.profile_dir,
                auto_login=False,
            )
            set_auth(entry.email, auth)
            print(f"[pool] Auth loaded for {entry.email}")
        except RuntimeError as exc:
            print(f"[pool] No saved auth for {entry.email} "
                  f"(run `python -m copilot login --account {entry.email}`): {exc}")
            # Leave auth as None — the account will be skipped by the picker.

    def refresh_auth(self, email: str) -> bool:
        """Re-load auth for an account after a token expiry or ClearanceRequired.

        Returns True if fresh auth was obtained.
        """
        entry = get_account(email)
        if entry is None:
            return False
        old_auth = entry.auth
        self._load_auth(entry)
        return entry.auth is not None and entry.auth != old_auth

    # ------------------------------------------------------------------
    # Acquire / Release
    # ------------------------------------------------------------------

    def acquire(self) -> dict:
        """Pick the best available account and mark it as in-flight.

        Returns:
            {
                "email": str,
                "profile_dir": str,
                "auth": dict,   # {cookies, access_token, identity_type, saved_at}
            }

        Raises:
            RuntimeError: if no accounts are registered or none are available.
        """
        # Lazy init
        self.init()

        # Pick
        entry = pick_account()
        if entry is None:
            raise RuntimeError(
                "No accounts available. Set ACCOUNT1=user@email.com:pass "
                "in your environment."
            )

        # Load auth lazily on first use
        if entry.auth is None:
            self._load_auth(entry)
            if entry.auth is None:
                # Not logged in yet — can't use this account
                raise RuntimeError(
                    f"Account {entry.email} has no saved auth. "
                    f"Run: python -m copilot login --account {entry.email}"
                )

        increment_in_flight(entry.email)
        return {
            "email": entry.email,
            "profile_dir": entry.profile_dir,
            "auth": entry.auth,
        }

    def release(self, email: str) -> None:
        """Record that a request is done with this account."""
        decrement_in_flight(email)
        increment_total_requests(email)

    # ------------------------------------------------------------------
    # Throttle / Failover
    # ------------------------------------------------------------------

    def fail(self, email: str, duration_ms: Optional[int] = None) -> None:
        """Throttle an account and decrement its in-flight count.

        Called when a request fails and should not be retried on this account.
        """
        throttle_account(email, duration_ms or DEFAULT_THROTTLE_MS)
        decrement_in_flight(email)

    # ------------------------------------------------------------------
    # Stats
    # ------------------------------------------------------------------

    def get_stats(self) -> dict:
        """Return a serialisable snapshot of pool state."""
        self.init()
        with self._lock:
            return {
                "account_count": len(get_entries()),
                "available_count": get_available_count(),
                "accounts": get_account_stats(),
            }


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

account_pool = AccountPool()
