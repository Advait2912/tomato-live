from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, ForeignKey, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

if TYPE_CHECKING:
    from app.models import Order


class OrderTracking(Base):
    __tablename__ = "order_tracking"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    order_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("orders.id"), unique=True, nullable=False, index=True
    )
    rider_latitude: Mapped[Decimal | None] = mapped_column(Numeric(9, 6), nullable=True)
    rider_longitude: Mapped[Decimal | None] = mapped_column(Numeric(9, 6), nullable=True)
    rider_heading: Mapped[float | None] = mapped_column(nullable=True)
    rider_speed: Mapped[float | None] = mapped_column(nullable=True)
    eta_seconds: Mapped[int | None] = mapped_column(nullable=True)
    last_location_update: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
        nullable=False,
    )

    order: Mapped["Order"] = relationship("Order", back_populates="tracking")
