"""OpenAI-compatible HTTP server for Microsoft Copilot.

Start it::

    from server import app
    app()

``python app.py`` in the project root does exactly this. The server runs on
http://127.0.0.1:8000 — set HOST / PORT to override.

Code is split by concern::

    config.py         constants and multi-account env parsing
    accounts.py       account registry, least-loaded picker, throttle
    pool.py           session pool — acquire/release per request
    schemas.py         pydantic request models
    prompt.py         flatten OpenAI messages -> one Copilot prompt
    openai_format.py  build OpenAI response/chunk shapes
    api.py            FastAPI app, routes, pool-based upstream routing
"""

import os

from .api import app as _api


def app(host=None, port=None) -> None:
    """Start the server (blocks while uvicorn runs)."""
    import uvicorn

    from .accounts import init_accounts
    from .pool import account_pool

    if host is None:
        host = os.environ.get("HOST", "127.0.0.1")
    if port is None:
        port = int(os.environ.get("PORT", "8000"))

    # Register and warm up accounts from ACCOUNT1=, ACCOUNT2=, ... env vars.
    # Each account's auth is loaded lazily on first use (not here), so the
    # server starts even if some accounts haven't been logged in yet.
    init_accounts()
    account_pool.init()

    print(f"Copilot OpenAI-compatible API on http://{host}:{port}  "
          f"(POST /v1/chat/completions)")
    uvicorn.run(_api, host=host, port=port)


__all__ = ["app"]
