"""Centralized rider status transition rules.

All rider state mutations (OFFLINE <-> ONLINE <-> BUSY) must flow through
this helper so capacity invariants stay consistent across API handlers,
dispatch workers, and background offline detection.
"""

from app.models.rider import Rider, RiderStatus


class RiderStateMachine:
    """Stateless transition helper operating on a locked Rider ORM row."""

    @staticmethod
    def go_online(rider: Rider) -> bool:
        """Transition OFFLINE -> ONLINE only when rider has remaining capacity."""
        if rider.status == RiderStatus.OFFLINE and rider.current_load < rider.capacity:
            rider.status = RiderStatus.ONLINE
            return True
        return False

    @staticmethod
    def assign_order(rider: Rider) -> None:
        """Increment load and transition ONLINE -> BUSY once capacity is reached."""
        rider.current_load += 1
        if rider.current_load >= rider.capacity:
            rider.status = RiderStatus.BUSY

    @staticmethod
    def complete_order(rider: Rider) -> None:
        """Decrement load (clamped at 0) and transition BUSY -> ONLINE if free."""
        rider.current_load = max(0, rider.current_load - 1)
        if rider.status == RiderStatus.BUSY and rider.current_load < rider.capacity:
            rider.status = RiderStatus.ONLINE

    @staticmethod
    def go_offline(rider: Rider) -> bool:
        """Transition ONLINE -> OFFLINE for stale riders."""
        if rider.status == RiderStatus.ONLINE:
            rider.status = RiderStatus.OFFLINE
            return True
        return False
