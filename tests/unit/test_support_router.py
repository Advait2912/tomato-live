from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import get_settings
from app.models.order import OrderStatus
from app.services import support_router as router
from app.services.ai_support_service import AISupportService


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case,reason",
    [
        (200, None),
        (429, "rate_limited"),
        (401, "authentication"),
        (503, "unavailable"),
        (404, "model_unavailable"),
        ("timeout", "timeout"),
        ("bad", "invalid_response"),
    ],
)
async def test_groq_selection_and_fallback(monkeypatch, case, reason):
    settings = get_settings()
    monkeypatch.setattr(settings, "AI_PROVIDER", "groq")
    monkeypatch.setattr(settings, "GROQ_API_KEY", SecretStr("test-only"))
    monkeypatch.setattr(router, "_resume_at", 0)
    monkeypatch.setattr(router, "_calls", router.deque())
    calls = []

    async def post(self, url, headers, json):
        calls.append(url)
        assert url.startswith("https://api.groq.com/")
        assert "private-id" not in str(json)
        if case == "timeout":
            raise httpx.ReadTimeout("simulated timeout")
        if case == "bad":
            return httpx.Response(200, json={"choices": []})
        message = {"tool_calls": [{"function": {"name": "get_order_status"}}]}
        return httpx.Response(
            case, headers={"Retry-After": "12"}, json={"choices": [{"message": message}]}
        )

    async def order(*args):
        return SimpleNamespace(status=OrderStatus.READY, rider_id="assigned")

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    monkeypatch.setattr(AISupportService, "_get_order_with_auth", order)
    service = AISupportService(None)
    result = await service.answer_question(
        "Where is my order?", "private-id", SimpleNamespace(id="a")
    )
    assert result.get("fallback_reason") == reason
    assert "assigned" in result["answer"]
    assert "test-only" not in str(result)
    if reason:
        assert "order records" in result["notice"]
    else:
        assert result["provider"] == "groq"
    if case == 429:
        assert not router.reserve_call("another")
        assert len(calls) == 1


def test_inference_budget(monkeypatch):
    monkeypatch.setattr(router, "_calls", router.deque())
    for actor in "abcd":
        assert all(router.reserve_call(actor) for _ in range(5))
        assert not router.reserve_call(actor)
    assert not router.reserve_call("e")
