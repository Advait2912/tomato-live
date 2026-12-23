import asyncio
import os
import uuid
from typing import AsyncGenerator

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import Settings
from app.core.database import Base, get_db
from app.core.security import create_access_token, get_password_hash
from app.main import create_app
from app.models.user import User, UserRole
from app.models.rider import Rider, RiderStatus


os.environ["APP_ENV"] = "test"
os.environ["DATABASE_URL"] = "postgresql+asyncpg://postgres:postgres@localhost:5432/tomato_live_test"
os.environ["REDIS_URL"] = "redis://localhost:6379/1"
os.environ["SECRET_KEY"] = "test-secret-key-for-testing-only-32-chars"
os.environ["JWT_SECRET_KEY"] = "test-jwt-secret-key-for-testing-only-32-chars"
os.environ["WEBHOOK_SECRET"] = "whsec_aiopen_r2_test"
os.environ["EVAL_ENABLED"] = "true"


@pytest.fixture(scope="session")
def event_loop():
    loop = asyncio.get_event_loop_policy().new_event_loop()
    yield loop
    loop.close()


@pytest_asyncio.fixture(scope="session")
async def test_engine():
    engine = create_async_engine(
        "postgresql+asyncpg://postgres:postgres@localhost:5432/tomato_live_test",
        poolclass=NullPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest_asyncio.fixture
async def db_session(test_engine) -> AsyncGenerator[AsyncSession, None]:
    async_session = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with async_session() as session:
        yield session


@pytest_asyncio.fixture
async def client(db_session: AsyncSession) -> AsyncGenerator[AsyncClient, None]:
    app = create_app()

    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac

    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def test_customer(db_session: AsyncSession) -> User:
    user = User(
        id=str(uuid.uuid4()),
        email=f"customer_{uuid.uuid4().hex[:8]}@test.com",
        phone=f"+919000000000",
        password_hash=get_password_hash("test1234"),
        full_name="Test Customer",
        role=UserRole.CUSTOMER,
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


@pytest_asyncio.fixture
async def test_restaurant(db_session: AsyncSession) -> User:
    user = User(
        id=str(uuid.uuid4()),
        email=f"restaurant_{uuid.uuid4().hex[:8]}@test.com",
        phone=f"+919100000000",
        password_hash=get_password_hash("test1234"),
        full_name="Test Restaurant",
        role=UserRole.RESTAURANT,
    )
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    return user


@pytest_asyncio.fixture
async def test_rider(db_session: AsyncSession) -> User:
    user = User(
        id=str(uuid.uuid4()),
        email=f"rider_{uuid.uuid4().hex[:8]}@test.com",
        phone=f"+919200000000",
        password_hash=get_password_hash("test1234"),
        full_name="Test Rider",
        role=UserRole.RIDER,
    )
    db_session.add(user)
    await db_session.flush()

    rider = Rider(
        id=user.id,
        user_id=user.id,
        capacity=2,
        current_load=0,
        status=RiderStatus.ONLINE,
    )
    db_session.add(rider)
    await db_session.commit()
    await db_session.refresh(user)
    return user


@pytest_asyncio.fixture
def customer_token(test_customer: User) -> str:
    return create_access_token({"sub": test_customer.id, "role": test_customer.role.value})


@pytest_asyncio.fixture
def restaurant_token(test_restaurant: User) -> str:
    return create_access_token({"sub": test_restaurant.id, "role": test_restaurant.role.value})


@pytest_asyncio.fixture
def rider_token(test_rider: User) -> str:
    return create_access_token({"sub": test_rider.id, "role": test_rider.role.value})


@pytest_asyncio.fixture
def auth_headers_customer(customer_token: str) -> dict:
    return {"Authorization": f"Bearer {customer_token}"}


@pytest_asyncio.fixture
def auth_headers_restaurant(restaurant_token: str) -> dict:
    return {"Authorization": f"Bearer {restaurant_token}"}


@pytest_asyncio.fixture
def auth_headers_rider(rider_token: str) -> dict:
    return {"Authorization": f"Bearer {rider_token}"}