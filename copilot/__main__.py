"""Command-line entry point.

    python -m copilot login                      # interactive sign-in (default profile)
    python -m copilot login --account user@x.com # interactive sign-in for a specific account
    python -m copilot ask "hi"                  # one-shot completion
"""

import argparse
import sys


def _login_for_account(email: str | None) -> int:
    from .browser import BrowserCopilot
    from server.config import SESSIONS_DIR

    if email:
        safe = email.lower().strip().replace("@", "_at_").replace(".", "_")
        profile_dir = f"{SESSIONS_DIR}/{safe}"
        print(f"[login] Signing in for account: {email}")
        print(f"[login] Profile directory: {profile_dir}")
        auth = BrowserCopilot(profile_dir=profile_dir, headless=False).login(
            path=f"{profile_dir}/token.json"
        )
    else:
        auth = BrowserCopilot(headless=False).login()

    if auth.get("access_token"):
        print("[login] Sign-in successful.")
    else:
        print("[login] Warning: no access token captured.")
    return 0


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]

    parser = argparse.ArgumentParser(prog="python -m copilot")
    parser.add_argument("command", choices=["login", "ask", "run"],
                        help="Command to run")
    parser.add_argument("args", nargs="*", help="Arguments for the command")
    parser.add_argument("--account",
                        dest="account",
                        default=None,
                        help="Email of the account to log in (login command only)")

    if not argv:
        # Default: interactive login
        return _login_for_account(None)

    cmd = argv[0]

    if cmd == "login":
        # Handle: python -m copilot login user@x.com
        #         python -m copilot login --account user@x.com
        account_email = None
        rest = argv[1:]
        if rest and not rest[0].startswith("--"):
            account_email = rest[0]
        args_parsed, _ = parser.parse_known_args(argv)
        if args_parsed.account:
            account_email = args_parsed.account
        return _login_for_account(account_email)

    if cmd == "ask":
        prompt = " ".join(argv[1:]) or "Hello!"
        from .client import CopilotClient

        for chunk in CopilotClient().stream(prompt):
            if isinstance(chunk, str):
                print(chunk, end="", flush=True)
        print()
        return 0

    print(f"Unknown command: {cmd!r}. Use 'login', 'ask', or 'run'.")
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
