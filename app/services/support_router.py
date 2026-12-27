"""Bound external inference cost. Only send the question and tool definitions."""

import asyncio
import time
from collections import deque
from typing import Any

import httpx

from app.core.config import get_settings

# One Uvicorn process serves the demo. Each entry expires within a minute.
_calls: deque[tuple[float, str]] = deque()
_resume_at = 0.0


def reserve_call(actor: str) -> bool:
    now = time.monotonic()
    while _calls and _calls[0][0] <= now - 60:
        _calls.popleft()
    if now < _resume_at or len(_calls) >= 20 or sum(a == actor for _, a in _calls) >= 5:
        return False
    _calls.append((now, actor))
    return True


async def select_tools(
    provider: str, question: str, actor: str, schemas: list[dict[str, Any]]
) -> tuple[str | None, str | None]:
    """Return a validated tool name or a safe fallback reason without provider error text."""
    global _resume_at
    settings = get_settings()
    if provider == "mock":
        return None, None
    if provider == "groq":
        url = "https://api.groq.com/openai/v1/chat/completions"
        key = settings.GROQ_API_KEY.get_secret_value() if settings.GROQ_API_KEY else None
        model = settings.GROQ_MODEL
    elif provider == "openai":
        url = "https://api.openai.com/v1/chat/completions"
        key, model = settings.AI_API_KEY, settings.AI_MODEL
    else:
        return None, "not_configured"
    if not key:
        return None, "not_configured"
    if not reserve_call(actor):
        return None, "rate_limited"

    body = {
        "model": model,
        "temperature": 0,
        "max_tokens": 96,
        "messages": [
            {
                "role": "system",
                "content": "Select one tool for the order question. Use classify_delay_reason for delays, get_order_eta for arrival times, get_rider_location for GPS and get_order_status for order progress. Never provide text or arguments.",
            },
            {"role": "user", "content": question},
        ],
        "tools": schemas,
        "tool_choice": "required",
    }
    if provider == "groq" and model.startswith("openai/gpt-oss-"):
        # Reasoning tokens and the tool call share the completion budget.
        body.pop("max_tokens")
        body.update(max_completion_tokens=512, reasoning_effort="low")
    try:
        async with asyncio.timeout(3), httpx.AsyncClient(timeout=2.8) as client:
            response = await client.post(url, headers={"Authorization": f"Bearer {key}"}, json=body)
        if response.status_code == 429:
            try:
                wait = int(response.headers.get("Retry-After", "60"))
            except ValueError:
                wait = 60
            _resume_at = max(_resume_at, time.monotonic() + max(1, min(wait, 86400)))
            return None, "rate_limited"
        if response.status_code in (401, 403):
            return None, "authentication"
        if response.status_code == 404:
            return None, "model_unavailable"
        if not response.is_success:
            return None, "unavailable"
        calls = response.json()["choices"][0]["message"]["tool_calls"]
        name = calls[0]["function"]["name"]
        if isinstance(name, str) and name in {s["function"]["name"] for s in schemas}:
            return name, None
        return None, "invalid_response"
    except (TimeoutError, httpx.TimeoutException):
        return None, "timeout"
    except httpx.HTTPError:
        return None, "unavailable"
    except (ValueError, KeyError, IndexError, TypeError):
        return None, "invalid_response"
