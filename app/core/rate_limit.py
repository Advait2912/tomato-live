"""Actor- and endpoint-aware sliding-window rate limiter middleware.

Authenticated requests are bucketed by JWT subject + endpoint class so a single
NAT/evaluator IP running 100 riders + 300 orders never collides in one tiny IP
bucket, while an aggregate per-IP guard still bounds abusive floods.
"""

import time
from collections import defaultdict, deque

from fastapi import Request, status
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app.core.config import get_settings
from app.core.security import decode_token


def _extract_actor_id(request: Request) -> str | None:
    auth = request.headers.get("authorization") or ""
    if not auth.startswith("Bearer "):
        return None
    token_data = decode_token(auth[7:])
    return token_data.sub if token_data else None


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Per-actor/endpoint limiter with an aggregate per-IP flood guard."""

    def __init__(self, app):
        super().__init__(app)
        self._hits: dict[tuple[str, str], deque[float]] = defaultdict(deque)

    def reset(self) -> None:
        self._hits.clear()

    def _check_bucket(self, key: tuple[str, str], limit: int, now: float) -> bool:
        dq = self._hits[key]
        cutoff = now - 60.0
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if len(dq) >= limit:
            return False
        dq.append(now)
        return True

    def _rate_limited(self, limit: int, bucket: str) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={
                "code": "RATE_LIMITED",
                "message": "Too many requests. Please slow down.",
                "details": {"limit_per_minute": limit, "bucket": bucket},
            },
            headers={"Retry-After": "60"},
        )

    async def dispatch(self, request: Request, call_next):
        settings = get_settings()
        path = request.url.path
        if not settings.RATE_LIMIT_ENABLED or path in (
            "/health",
            "/docs",
            "/redoc",
            "/openapi.json",
        ):
            return await call_next(request)

        now = time.monotonic()
        client_ip = request.client.host if request.client else "unknown"

        # Aggregate per-IP safety guard (prevents unbounded floods while allowing 100+ riders behind NAT)
        if not self._check_bucket(
            (f"ip:{client_ip}", "aggregate"), settings.AGGREGATE_IP_RATE_LIMIT_PER_MINUTE, now
        ):
            return self._rate_limited(settings.AGGREGATE_IP_RATE_LIMIT_PER_MINUTE, "aggregate_ip")

        if path.startswith("/api/auth/"):
            if not self._check_bucket(
                (f"ip:{client_ip}", "auth"), settings.AUTH_RATE_LIMIT_PER_MINUTE, now
            ):
                return self._rate_limited(settings.AUTH_RATE_LIMIT_PER_MINUTE, "auth")
            return await call_next(request)

        if path.startswith("/api/eval/"):
            if not self._check_bucket(
                (f"ip:{client_ip}", "eval"), settings.EVAL_RATE_LIMIT_PER_MINUTE, now
            ):
                return self._rate_limited(settings.EVAL_RATE_LIMIT_PER_MINUTE, "eval")
            return await call_next(request)

        actor_id = _extract_actor_id(request)
        if actor_id:
            subject = f"actor:{actor_id}"
            if path.startswith("/api/riders/") and path.endswith("/location"):
                bucket, limit = "location", settings.LOCATION_RATE_LIMIT_PER_MINUTE
            elif path.startswith("/api/riders/") and path.endswith("/offers"):
                bucket, limit = "offers", settings.OFFERS_RATE_LIMIT_PER_MINUTE
            else:
                bucket, limit = "api", settings.ACTOR_RATE_LIMIT_PER_MINUTE
        else:
            subject = f"ip:{client_ip}"
            bucket, limit = "unauth_api", settings.RATE_LIMIT_PER_MINUTE

        if not self._check_bucket((subject, bucket), limit, now):
            return self._rate_limited(limit, bucket)

        return await call_next(request)
