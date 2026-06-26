"""FastAPI app wiring Copilot onto the OpenAI Chat Completions API.

Multi-account aware: uses the session pool to route requests across accounts.
On failure, the failing account is throttled and the request retries with
a different account (up to MAX_RETRIES attempts).
"""

import sys
import time
from contextlib import contextmanager
from typing import Any, Generator

from fastapi import FastAPI
from fastapi.responses import JSONResponse, StreamingResponse

from copilot import CopilotClient
from copilot.driver import ClearanceRequired

from .config import MODEL_NAME, RATE_LIMIT_BURST, RATE_LIMIT_RPM
from .openai_format import (
    completion_response,
    new_id,
    sse_event,
    stream_chunk,
)
from .pool import account_pool
from .prompt import messages_to_prompt
from .ratelimit import TokenBucket
from .schemas import ChatCompletionRequest

app = FastAPI(title="Copilot OpenAI-compatible API (multi-account)", version="2.0.0")

# Single CopilotClient instance — thread-safe, auth is passed per request.
# Clearance recovery is handled by the pool (refresh_auth) rather than opening
# a visible browser, so interactive_clear=False.
client = CopilotClient(interactive_clear=False, headless_clear=False)

_CLEARANCE_HELP = (
    "Cloudflare clearance expired and could not be refreshed headlessly. "
    "Re-clear in a browser: run `python -m copilot login` "
    "(or `python -m copilot login --account <email>` for a specific account) "
    "and pass the 'verify you're human' check, then retry."
)

# Server-level rate limit (separate from per-account load balancing).
_rate_limiter = TokenBucket(RATE_LIMIT_RPM, RATE_LIMIT_BURST)

# Maximum retry attempts when an account fails.
MAX_RETRIES = 2


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _rate_limited_response():
    allowed, wait = _rate_limiter.try_acquire()
    if allowed:
        return None
    secs = max(1, round(wait))
    return JSONResponse(
        status_code=429,
        headers={"Retry-After": str(secs)},
        content={
            "error": {
                "message": f"Rate limit exceeded (>{RATE_LIMIT_RPM:g} req/min). Retry in {secs}s.",
                "type": "rate_limit_error",
                "code": "rate_limit_exceeded",
            }
        },
    )


def _do_chat(
    prompt: str,
    conversation_id: str | None,
    account_auth: dict | None,
):
    """Call Copilot's non-streaming chat with per-account auth."""
    return client.chat(
        prompt,
        conversation_id=conversation_id,
        cookies=account_auth.get("cookies") if account_auth else None,
        access_token=account_auth.get("access_token") if account_auth else None,
        identity_type=account_auth.get("identity_type") if account_auth else None,
    )


def _error_chunk(message: str, model: str):
    cid = new_id()
    created = int(time.time())
    yield sse_event(stream_chunk(cid, created, model, {"content": f"\n[error: {message}]"}, finish="error"))
    yield "data: [DONE]\n\n"


# ---------------------------------------------------------------------------
# Streaming generator
# ---------------------------------------------------------------------------

def _stream_with_auth(
    prompt: str,
    model: str,
    conversation_id: str | None,
    account_auth: dict | None,
    account_email: str,
) -> Generator[str, None, None]:
    """Yield SSE chunks from Copilot, releasing the account when done."""
    cid = new_id()
    created = int(time.time())
    try:
        stream = client.stream(
            prompt,
            conversation_id=conversation_id,
            cookies=account_auth.get("cookies") if account_auth else None,
            access_token=account_auth.get("access_token") if account_auth else None,
            identity_type=account_auth.get("identity_type") if account_auth else None,
        )
        for piece in stream:
            if isinstance(piece, str) and piece:
                yield sse_event(stream_chunk(cid, created, model, {"content": piece}))
    except ClearanceRequired:
        yield sse_event(
            stream_chunk(cid, created, model, {"content": f"\n[error: {_CLEARANCE_HELP}]"}, finish="error")
        )
    except Exception as exc:
        yield sse_event(
            stream_chunk(cid, created, model, {"content": f"\n[error: {exc}]"}, finish="error")
        )
    finally:
        # Always release the account — even on client disconnect.
        account_pool.release(account_email)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/v1/models")
def list_models():
    return {
        "object": "list",
        "data": [
            {"id": MODEL_NAME, "object": "model", "created": 0, "owned_by": "microsoft"}
        ],
    }


@app.post("/v1/chat/completions")
def chat_completions(req: ChatCompletionRequest):
    prompt = messages_to_prompt(req.messages)
    if not prompt.strip():
        return JSONResponse(
            status_code=400,
            content={
                "error": {
                    "message": "no text content in messages",
                    "type": "invalid_request_error",
                }
            },
        )

    model = req.model or MODEL_NAME

    # Server-level rate limit — fast 429 before touching the pool.
    limited = _rate_limited_response()
    if limited is not None:
        return limited

    # --- Non-streaming --------------------------------------------------------
    if not req.stream:
        for attempt in range(MAX_RETRIES + 1):
            account_auth: dict | None = None
            email: str | None = None
            try:
                auth_info = account_pool.acquire()
                email = auth_info["email"]
                account_auth = auth_info["auth"]

                reply = _do_chat(prompt, req.conversation_id, account_auth)
                account_pool.release(email)
                return completion_response(reply.text, model, reply.conversation_id)

            except ClearanceRequired:
                if email:
                    account_pool.refresh_auth(email)
                    account_pool.release(email)
                if attempt < MAX_RETRIES:
                    continue
                return JSONResponse(
                    status_code=503,
                    content={"error": {"message": _CLEARANCE_HELP, "type": "clearance_required"}},
                )

            except Exception as exc:
                if email:
                    account_pool.fail(email)
                if attempt < MAX_RETRIES:
                    continue
                return JSONResponse(
                    status_code=502,
                    content={"error": {"message": str(exc), "type": "upstream_error"}},
                )

    # --- Streaming -----------------------------------------------------------
    # Acquire an account, hand it to the generator.  The generator's finally
    # block calls release() so the account is always returned to the pool.
    try:
        auth_info = account_pool.acquire()
    except RuntimeError as exc:
        return StreamingResponse(
            _error_chunk(str(exc), model),
            media_type="text/event-stream",
        )

    return StreamingResponse(
        _stream_with_auth(
            prompt,
            model,
            req.conversation_id,
            auth_info["auth"],
            auth_info["email"],
        ),
        media_type="text/event-stream",
    )


@app.on_event("startup")
async def startup():
    account_pool.init()


@app.get("/")
def root():
    return {
        "service": "Copilot OpenAI-compatible API (multi-account)",
        "version": "2.0.0",
        "endpoints": ["/v1/models", "/v1/chat/completions"],
        "accounts": account_pool.get_stats(),
    }
