"""Lightweight in-memory sliding-window rate limiter middleware (bonus feature)."""
import time
from collections import defaultdict, deque
from typing import Deque, Dict, Tuple

from fastapi import Request, status
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app.core.config import get_settings


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Per-client-IP sliding-window limiter with stricter bounds on /api/auth/*."""

    def __init__(self, app):
        super().__init__(app)
        self._hits: Dict[Tuple[str, str], Deque[float]] = defaultdict(deque)

    def reset(self) -> None:
        self._hits.clear()

    async def dispatch(self, request: Request, call_next):
        settings = get_settings()
        if not settings.RATE_LIMIT_ENABLED or request.url.path in ("/health", "/docs", "/redoc", "/openapi.json"):
            return await call_next(request)

        now = time.monotonic()
        window = 60.0
        client_ip = request.client.host if request.client else "unknown"
        is_auth = request.url.path.startswith("/api/auth/")
        bucket = "auth" if is_auth else "api"
        limit = settings.AUTH_RATE_LIMIT_PER_MINUTE if is_auth else settings.RATE_LIMIT_PER_MINUTE

        key = (client_ip, bucket)
        dq = self._hits[key]
        cutoff = now - window
        while dq and dq[0] <= cutoff:
            dq.popleft()

        if len(dq) >= limit:
            return JSONResponse(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                content={
                    "code": "RATE_LIMITED",
                    "message": "Too many requests. Please slow down.",
                    "details": {"limit_per_minute": limit, "bucket": bucket},
                },
                headers={"Retry-After": "60"},
            )

        dq.append(now)
        return await call_next(request)
