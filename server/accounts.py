"""Account registry, least-loaded routing, and throttle logic.

Mirrors qwen-gate's accountManager.ts, adapted for Python.

Responsibilities:
  - Track registered accounts (email, password, auth state, throttle status).
  - pick_account() — least-loaded algorithm: idle first, fewest total requests.
  - throttle_account() — mark an account as unavailable for a cooldown period.
  - Thread-safe in-flight and total-request counters per account.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Optional

from .config import ACCOUNTS_FROM_ENV, SESSIONS_DIR, DEFAULT_THROTTLE_MS


@dataclass
class AccountEntry:
    """One registered Copilot account."""

    email: str
    password: str
    profile_dir: str
    # Auth state: dict from load_auth() with keys
    #   cookies        dict[str, str]
    #   access_token   str
    #   identity_type  str | None
    #   saved_at       float
    auth: Optional[dict] = None
    last_used: float = 0.0           # epoch seconds
    throttled_until: float = 0.0     # epoch seconds — skip if now < this
    in_flight: int = 0               # active requests using this account
    total_requests: int = 0           # lifetime request count
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def is_available(self) -> bool:
        """True when the account is signed in and not throttled."""
        if self.auth is None:
            return False
        if self.throttled_until > time.time():
            return False
        return True


# ---------------------------------------------------------------------------
# Module-level registry + global lock
# ---------------------------------------------------------------------------

_registry_lock = threading.Lock()
_accounts: dict[str, AccountEntry] = {}   # email_lower -> AccountEntry


def _profile_dir_for(email: str) -> str:
    """Per-account browser profile directory.

    Mirrors qwen-gate's getProfileDirForEmail(). Safe characters only.
    """
    safe = email.lower().strip().replace("@", "_at_").replace(".", "_")
    return f"{SESSIONS_DIR}/{safe}"


def register_account(email: str, password: str) -> AccountEntry:
    """Add or return an existing account entry for ``email``."""
    key = email.lower().strip()
    with _registry_lock:
        if key in _accounts:
            return _accounts[key]
        entry = AccountEntry(
            email=email.strip(),
            password=password,
            profile_dir=_profile_dir_for(email),
        )
        _accounts[key] = entry
        return entry


def _get_entry(email: str) -> Optional[AccountEntry]:
    """Look up an account by email (case-insensitive)."""
    return _accounts.get(email.lower().strip())


# ---------------------------------------------------------------------------
# Picker
# ---------------------------------------------------------------------------

def pick_account() -> Optional[AccountEntry]:
    """Return the best available account, or None if no accounts exist.

    Algorithm (mirrors qwen-gate's pickAccount()):
      1. Filter to accounts that are signed in and not throttled.
      2. If any are idle (in_flight == 0), pick from idle.
      3. Otherwise pick from the least-busy non-idle.
      4. Within candidates, sort by total_requests ascending.
      5. If no available accounts, fall back to the signed-in account
         with the earliest throttle expiry (don't block entirely).
    """
    with _registry_lock:
        if not _accounts:
            return None

        # Step 1: available
        available = [a for a in _accounts.values() if a.is_available()]

        if not available:
            # All throttled — pick the signed-in one with the earliest expiry
            signed_in = [a for a in _accounts.values() if a.auth is not None]
            if not signed_in:
                return None
            return min(signed_in, key=lambda a: a.throttled_until)

        # Step 2: idle
        idle = [a for a in available if a.in_flight == 0]
        candidates = idle if idle else available

        # Step 3+4: fewest total requests
        return min(candidates, key=lambda a: a.total_requests)


# ---------------------------------------------------------------------------
# Atomic counters
# ---------------------------------------------------------------------------

def increment_in_flight(email: str) -> None:
    entry = _get_entry(email)
    if entry is None:
        return
    with entry._lock:
        entry.in_flight += 1


def decrement_in_flight(email: str) -> None:
    entry = _get_entry(email)
    if entry is None:
        return
    with entry._lock:
        if entry.in_flight > 0:
            entry.in_flight -= 1


def increment_total_requests(email: str) -> None:
    entry = _get_entry(email)
    if entry is None:
        return
    with entry._lock:
        entry.total_requests += 1
        entry.last_used = time.time()


# ---------------------------------------------------------------------------
# Throttle
# ---------------------------------------------------------------------------

def throttle_account(email: str, duration_ms: Optional[int] = None) -> None:
    """Mark an account as unavailable for ``duration_ms``.

    Defaults to DEFAULT_THROTTLE_MS (2 minutes) if not specified.
    """
    entry = _get_entry(email)
    if entry is None:
        return
    duration = (duration_ms or DEFAULT_THROTTLE_MS) / 1000.0
    with entry._lock:
        entry.throttled_until = time.time() + duration
    print(f"[accounts] Throttled {email} for {int(duration)}s")


def is_account_throttled(email: str) -> bool:
    entry = _get_entry(email)
    if entry is None:
        return True
    return entry.throttled_until > time.time()


# ---------------------------------------------------------------------------
# Auth state
# ---------------------------------------------------------------------------

def set_auth(email: str, auth: dict) -> None:
    """Store the auth dict (cookies + token) for an account."""
    entry = _get_entry(email)
    if entry is None:
        return
    with entry._lock:
        entry.auth = auth


def get_auth(email: str) -> Optional[dict]:
    """Return the stored auth dict for an account, or None."""
    entry = _get_entry(email)
    if entry is None:
        return None
    return entry.auth


# ---------------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------------

def get_account_stats() -> list[dict]:
    """Return a serialisable snapshot of all account states."""
    with _registry_lock:
        now = time.time()
        return [
            {
                "email": a.email,
                "authenticated": a.auth is not None,
                "throttled": a.throttled_until > now,
                "throttled_remaining_s": max(0, int(a.throttled_until - now)),
                "in_flight": a.in_flight,
                "total_requests": a.total_requests,
                "last_used_ago_s": int(now - a.last_used) if a.last_used else -1,
            }
            for a in _accounts.values()
        ]


def get_account_count() -> int:
    return len(_accounts)


def get_available_count() -> int:
    with _registry_lock:
        return sum(1 for a in _accounts.values() if a.is_available())


def get_all_emails() -> list[str]:
    with _registry_lock:
        return [a.email for a in _accounts.values()]


def get_entries() -> list[AccountEntry]:
    with _registry_lock:
        return list(_accounts.values())


# ---------------------------------------------------------------------------
# Initialise from config
# ---------------------------------------------------------------------------

def init_accounts() -> None:
    """Register all accounts from ACCOUNTS_FROM_ENV (server/config.py)."""
    if not ACCOUNTS_FROM_ENV:
        print("[accounts] No ACCOUNT1=, ACCOUNT2=, ... found in environment; "
              "running in single-account mode.")
        return
    for email, password in ACCOUNTS_FROM_ENV:
        entry = register_account(email, password)
        print(f"[accounts] Registered {email} -> {entry.profile_dir}")
    print(f"[accounts] {get_account_count()} account(s) loaded.")
