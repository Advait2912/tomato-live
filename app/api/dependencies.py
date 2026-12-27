from fastapi import Depends, Header
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.exceptions import AuthenticationError, AuthorizationError
from app.core.security import decode_token
from app.models.user import User


async def get_current_user(
    authorization: str | None = Header(None), db: AsyncSession = Depends(get_db)
) -> User:
    if not authorization or not authorization.startswith("Bearer "):
        raise AuthenticationError()

    token = authorization[7:]
    payload = decode_token(token)
    if not payload or payload.type == "refresh":
        raise AuthenticationError("Invalid or expired token")

    result = await db.execute(select(User).where(User.id == payload.sub))
    user = result.scalar_one_or_none()

    if not user or not user.is_active:
        raise AuthenticationError("User not found or inactive")

    return user


def require_role(*roles: str):
    async def role_checker(current_user: User = Depends(get_current_user)) -> User:
        if current_user.role.value not in roles:
            raise AuthorizationError(f"Required role: {', '.join(roles)}")
        return current_user

    return role_checker


async def get_optional_user(
    authorization: str | None = Header(None), db: AsyncSession = Depends(get_db)
) -> User | None:
    if not authorization or not authorization.startswith("Bearer "):
        return None

    token = authorization[7:]
    payload = decode_token(token)
    if not payload or payload.type == "refresh":
        return None

    result = await db.execute(select(User).where(User.id == payload.sub))
    return result.scalar_one_or_none()
