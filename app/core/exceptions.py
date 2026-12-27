from enum import Enum
from typing import Any

from fastapi import Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.exceptions import HTTPException


class ErrorCode(str, Enum):
    VALIDATION_ERROR = "VALIDATION_ERROR"
    AUTHENTICATION_ERROR = "AUTHENTICATION_ERROR"
    AUTHORIZATION_ERROR = "AUTHORIZATION_ERROR"
    NOT_FOUND = "NOT_FOUND"
    CONFLICT = "CONFLICT"
    IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
    INVALID_STATE_TRANSITION = "INVALID_STATE_TRANSITION"
    CAPACITY_EXCEEDED = "CAPACITY_EXCEEDED"
    RIDER_OFFLINE = "RIDER_OFFLINE"
    OFFER_EXPIRED = "OFFER_EXPIRED"
    OFFER_ALREADY_ACCEPTED = "OFFER_ALREADY_ACCEPTED"
    PAYMENT_REQUIRED = "PAYMENT_REQUIRED"
    WEBHOOK_SIGNATURE_INVALID = "WEBHOOK_SIGNATURE_INVALID"
    WEBHOOK_STALE_EVENT = "WEBHOOK_STALE_EVENT"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class ErrorDetail(BaseModel):
    code: ErrorCode
    message: str
    details: dict[str, Any] | None = None


class AppException(HTTPException):
    def __init__(
        self, status_code: int, code: ErrorCode, message: str, details: dict[str, Any] | None = None
    ):
        self.error_detail = ErrorDetail(code=code, message=message, details=details)
        super().__init__(status_code=status_code, detail=self.error_detail.model_dump())


class ValidationError(AppException):
    def __init__(self, message: str, details: dict[str, Any] | None = None):
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY, ErrorCode.VALIDATION_ERROR, message, details
        )


class AuthenticationError(AppException):
    def __init__(self, message: str = "Authentication required"):
        super().__init__(status.HTTP_401_UNAUTHORIZED, ErrorCode.AUTHENTICATION_ERROR, message)


class AuthorizationError(AppException):
    def __init__(self, message: str = "Insufficient permissions"):
        super().__init__(status.HTTP_403_FORBIDDEN, ErrorCode.AUTHORIZATION_ERROR, message)


class NotFoundError(AppException):
    def __init__(self, resource: str, identifier: str):
        super().__init__(
            status.HTTP_404_NOT_FOUND,
            ErrorCode.NOT_FOUND,
            f"{resource} not found",
            {"resource": resource, "identifier": identifier},
        )


class ConflictError(AppException):
    def __init__(self, message: str, details: dict[str, Any] | None = None):
        super().__init__(status.HTTP_409_CONFLICT, ErrorCode.CONFLICT, message, details)


class IdempotencyConflictError(AppException):
    def __init__(self, idempotency_key: str):
        super().__init__(
            status.HTTP_409_CONFLICT,
            ErrorCode.IDEMPOTENCY_CONFLICT,
            "Request with this idempotency key already processed",
            {"idempotency_key": idempotency_key},
        )


class InvalidStateTransitionError(AppException):
    def __init__(self, current_state: str, requested_state: str):
        super().__init__(
            status.HTTP_409_CONFLICT,
            ErrorCode.INVALID_STATE_TRANSITION,
            f"Invalid state transition from {current_state} to {requested_state}",
            {"current_state": current_state, "requested_state": requested_state},
        )


class CapacityExceededError(AppException):
    def __init__(self, rider_id: str, capacity: int, current_load: int):
        super().__init__(
            status.HTTP_409_CONFLICT,
            ErrorCode.CAPACITY_EXCEEDED,
            "Rider capacity exceeded",
            {"rider_id": rider_id, "capacity": capacity, "current_load": current_load},
        )


class RiderOfflineError(AppException):
    def __init__(self, rider_id: str):
        super().__init__(
            status.HTTP_409_CONFLICT,
            ErrorCode.RIDER_OFFLINE,
            "Rider is offline",
            {"rider_id": rider_id},
        )


class OfferExpiredError(AppException):
    def __init__(self, offer_id: str):
        super().__init__(
            status.HTTP_409_CONFLICT,
            ErrorCode.OFFER_EXPIRED,
            "Offer has expired",
            {"offer_id": offer_id},
        )


class OfferAlreadyAcceptedError(AppException):
    def __init__(self, offer_id: str):
        super().__init__(
            status.HTTP_409_CONFLICT,
            ErrorCode.OFFER_ALREADY_ACCEPTED,
            "Offer already accepted",
            {"offer_id": offer_id},
        )


class PaymentRequiredError(AppException):
    def __init__(self, order_id: str):
        super().__init__(
            status.HTTP_402_PAYMENT_REQUIRED,
            ErrorCode.PAYMENT_REQUIRED,
            "Payment must succeed before order can be accepted",
            {"order_id": order_id},
        )


class WebhookSignatureInvalidError(AppException):
    def __init__(self):
        super().__init__(
            status.HTTP_401_UNAUTHORIZED,
            ErrorCode.WEBHOOK_SIGNATURE_INVALID,
            "Invalid webhook signature",
        )


class WebhookStaleEventError(AppException):
    def __init__(self):
        super().__init__(
            status.HTTP_409_CONFLICT,
            ErrorCode.WEBHOOK_STALE_EVENT,
            "Stale or replayed webhook event",
        )


async def app_exception_handler(request: Request, exc: AppException) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content=exc.error_detail.model_dump())


async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    # Omit raw inputs, which may contain passwords or bearer tokens.
    fields = [{"field": ".".join(map(str, e["loc"])), "type": e["type"]} for e in exc.errors()]
    return JSONResponse(
        status_code=422,
        content=ErrorDetail(
            code=ErrorCode.VALIDATION_ERROR, message="Invalid request", details={"fields": fields}
        ).model_dump(),
    )


async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    if isinstance(exc.detail, dict) and "code" in exc.detail:
        return JSONResponse(status_code=exc.status_code, content=exc.detail)
    return JSONResponse(
        status_code=exc.status_code,
        headers=exc.headers,
        content=ErrorDetail(
            code={
                401: ErrorCode.AUTHENTICATION_ERROR,
                403: ErrorCode.AUTHORIZATION_ERROR,
                404: ErrorCode.NOT_FOUND,
                409: ErrorCode.CONFLICT,
            }.get(
                exc.status_code,
                ErrorCode.VALIDATION_ERROR if exc.status_code < 500 else ErrorCode.INTERNAL_ERROR,
            ),
            message=str(exc.detail),
        ).model_dump(),
    )


async def generic_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content=ErrorDetail(
            code=ErrorCode.INTERNAL_ERROR, message="Internal server error"
        ).model_dump(),
    )
