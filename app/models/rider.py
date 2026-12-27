import enum
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, Enum, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

if TYPE_CHECKING:
    from app.models import Offer, RiderLocation, User


class RiderStatus(str, enum.Enum):
    ONLINE = "online"
    OFFLINE = "offline"
    BUSY = "busy"


class Rider(Base):
    __tablename__ = "riders"

    id: Mapped[str] = mapped_column(String(36), ForeignKey("users.id"), primary_key=True)
    capacity: Mapped[int] = mapped_column(Integer, default=2, nullable=False)
    current_load: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    status: Mapped[RiderStatus] = mapped_column(
        Enum(RiderStatus, values_callable=lambda x: [e.value for e in x]),
        default=RiderStatus.OFFLINE,
        nullable=False,
        index=True,
    )
    vehicle_type: Mapped[str | None] = mapped_column(String(50), nullable=True)
    license_plate: Mapped[str | None] = mapped_column(String(20), nullable=True)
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

    user: Mapped["User"] = relationship("User", back_populates="rider_profile")
    locations: Mapped[list["RiderLocation"]] = relationship(
        "RiderLocation", back_populates="rider", cascade="all, delete-orphan"
    )
    offers: Mapped[list["Offer"]] = relationship(
        "Offer", back_populates="rider", cascade="all, delete-orphan"
    )

    __table_args__ = (Index("ix_riders_status_load", "status", "current_load"),)

    @property
    def available_capacity(self) -> int:
        return self.capacity - self.current_load

    @property
    def is_available(self) -> bool:
        return self.status == RiderStatus.ONLINE and self.available_capacity > 0
