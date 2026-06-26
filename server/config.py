"""Server configuration — shared constants."""

import os
import re

# The single model id this bridge advertises (Copilot has no model selector).
MODEL_NAME = "copilot"

# Self-imposed rate limit (Copilot publishes none). Tune to whatever ceiling the
# probe in tests/ratelimit.py shows your account tolerates.
#   RATE_LIMIT_RPM   requests/minute the bridge will accept; 0 disables limiting.
#   RATE_LIMIT_BURST max requests allowed back-to-back before pacing kicks in.
# Default 12 rpm sits safely below the ~15 rpm where one account starts seeing
# upstream 502s, so the limiter only bites when callers try to exceed that.
RATE_LIMIT_RPM = float(os.environ.get("RATE_LIMIT_RPM", "12"))
RATE_LIMIT_BURST = int(os.environ.get("RATE_LIMIT_BURST", "4"))

# --- Multi-account configuration -------------------------------------------

# Root directory under which each account's browser profile lives.
# Each ACCOUNTn from the environment gets its own sub-folder:
#   session/user1@example.com/   <- profile for ACCOUNT1
#   session/user2@example.com/   <- profile for ACCOUNT2
SESSIONS_DIR = os.environ.get("SESSIONS_DIR", "session")

# Default throttle cooldown (ms) when an account is flagged or fails.
# Accounts are excluded from routing for this duration after a failure.
DEFAULT_THROTTLE_MS = int(os.environ.get("DEFAULT_THROTTLE_MS", "120000"))

# How often (in minutes) to refresh auth tokens proactively.
AUTH_REFRESH_BEFORE_MINUTES = int(os.environ.get("AUTH_REFRESH_BEFORE_MINUTES", "50"))


def _parse_account_env():
    """Return [(email, password), ...] parsed from ACCOUNT1=, ACCOUNT2=, etc.

    Matches ACCOUNT<number> (case-insensitive) in os.environ.
    Value format: "email@example.com:password"  (split at first colon).
    """
    accounts = []
    pattern = re.compile(r"^ACCOUNT\d+$", re.IGNORECASE)
    for key, value in sorted(os.environ.items()):
        if not pattern.match(key) or not value:
            continue
        value = value.strip()
        if not value:
            continue
        colon = value.index(":")
        if colon <= 0:
            continue
        email = value[:colon].strip()
        password = value[colon + 1 :].strip()
        if email and password:
            accounts.append((email, password))
    return accounts


ACCOUNTS_FROM_ENV = _parse_account_env()
