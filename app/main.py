from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from starlette.exceptions import HTTPException

from app.api import auth, evaluation, orders, payments, riders, support, tracking
from app.core.config import get_settings
from app.core.database import close_db, init_db
from app.core.exceptions import (
    AppException,
    app_exception_handler,
    generic_exception_handler,
    http_exception_handler,
    validation_exception_handler,
)
from app.core.logging import configure_logging, get_logger
from app.core.rate_limit import RateLimitMiddleware
from app.services.tracking_service import start_pubsub_listener, stop_pubsub_listener

settings = get_settings()
logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    configure_logging()
    logger.info("Starting Tomato Live application", env=settings.APP_ENV)
    await init_db()
    if settings.APP_ENV != "test":
        start_pubsub_listener()
    yield
    if settings.APP_ENV != "test":
        await stop_pubsub_listener()
    logger.info("Shutting down Tomato Live application")
    await close_db()


def create_app() -> FastAPI:
    app = FastAPI(
        title="Tomato Live",
        description="Order Dispatch and Live Tracking Backend",
        version="1.0.0",
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        lifespan=lifespan,
    )

    allow_credentials = "*" not in settings.CORS_ORIGINS
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.CORS_ORIGINS,
        allow_credentials=allow_credentials,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(RateLimitMiddleware)

    app.add_exception_handler(RequestValidationError, validation_exception_handler)
    app.add_exception_handler(AppException, app_exception_handler)
    app.add_exception_handler(HTTPException, http_exception_handler)
    app.add_exception_handler(Exception, generic_exception_handler)

    app.include_router(auth.router, prefix="/api/auth", tags=["auth"])
    app.include_router(orders.router, prefix="/api/orders", tags=["orders"])
    app.include_router(riders.router, prefix="/api/riders", tags=["riders"])
    app.include_router(payments.router, prefix="/api/payments", tags=["payments"])
    app.include_router(support.router, prefix="/api/support", tags=["support"])
    app.include_router(evaluation.router, prefix="/api/eval", tags=["evaluation"])
    app.include_router(tracking.router, prefix="/api/orders", tags=["tracking"])

    @app.get("/", include_in_schema=False)
    async def home():
        from fastapi.responses import RedirectResponse

        return RedirectResponse("/docs")

    @app.get("/health", tags=["health"])
    async def health_check():
        return {"status": "healthy", "service": "tomato-live"}

    return app


app = create_app()
