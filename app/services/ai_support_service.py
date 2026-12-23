import json
from typing import Optional, Dict, Any, List
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.core.config import get_settings
from app.models.order import Order, OrderStatus
from app.models.rider import Rider
from app.models.rider_location import RiderLocation
from app.models.user import User
from app.services.eta_service import ETAService

settings = get_settings()


class AISupportService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.eta_service = ETAService(db)

    async def answer_question(self, question: str, order_id: Optional[str], current_user) -> Dict[str, Any]:
        question_lower = question.lower()

        if "where is my order" in question_lower or "track my order" in question_lower:
            return await self._handle_where_is_order(order_id, current_user)

        if "why is my order late" in question_lower or "delay" in question_lower:
            return await self._handle_why_late(order_id, current_user)

        if "when will my order arrive" in question_lower or "eta" in question_lower:
            return await self._handle_eta(order_id, current_user)

        return {
            "answer": "I can help you with order tracking, delivery status, and delay reasons. Please ask about your order location, why it's late, or when it will arrive.",
            "sources": [],
            "confidence": 0.5,
        }

    async def _handle_where_is_order(self, order_id: Optional[str], current_user) -> Dict[str, Any]:
        if not order_id:
            return {
                "answer": "Please provide an order ID to check the location.",
                "sources": [],
                "confidence": 0.9,
            }

        order = await self._get_order_with_auth(order_id, current_user)
        if not order:
            return {
                "answer": "Order not found or you don't have permission to view it.",
                "sources": [],
                "confidence": 0.9,
            }

        status_map = {
            OrderStatus.PLACED: "Your order has been placed and is waiting for the restaurant to accept it.",
            OrderStatus.ACCEPTED: "The restaurant has accepted your order and is preparing it.",
            OrderStatus.READY: "Your order is ready for pickup. A rider will be assigned shortly.",
            OrderStatus.PICKED_UP: "A rider has picked up your order and is on the way.",
            OrderStatus.DELIVERED: "Your order has been delivered.",
            OrderStatus.CANCELLED: "Your order was cancelled.",
        }

        answer = status_map.get(order.status, f"Order status: {order.status.value}")

        if order.rider_id and order.status in [OrderStatus.PICKED_UP]:
            rider_location = await self._get_latest_rider_location(order.rider_id)
            if rider_location:
                answer += f" The rider is currently at latitude {rider_location['latitude']}, longitude {rider_location['longitude']}."

        return {
            "answer": answer,
            "sources": ["order_status", "rider_location"] if order.rider_id else ["order_status"],
            "confidence": 0.95,
        }

    async def _handle_why_late(self, order_id: Optional[str], current_user) -> Dict[str, Any]:
        if not order_id:
            return {
                "answer": "Please provide an order ID to check delay reasons.",
                "sources": [],
                "confidence": 0.9,
            }

        order = await self._get_order_with_auth(order_id, current_user)
        if not order:
            return {
                "answer": "Order not found or you don't have permission to view it.",
                "sources": [],
                "confidence": 0.9,
            }

        reasons = []

        if order.status in [OrderStatus.PLACED, OrderStatus.ACCEPTED]:
            reasons.append("The restaurant is still preparing your order.")
        elif order.status == OrderStatus.READY:
            reasons.append("The order is ready but waiting for a rider to be assigned.")
        elif order.status == OrderStatus.PICKED_UP:
            eta = await self.eta_service.calculate_eta(order)
            if eta and eta > 1800:
                reasons.append("The rider is taking longer than expected due to traffic or distance.")
            else:
                reasons.append("The order is on the way.")
        else:
            reasons.append("No delay detected for the current order status.")

        answer = " ".join(reasons)

        return {
            "answer": answer,
            "sources": ["order_status", "rider_location", "eta_calculation"],
            "confidence": 0.85,
        }

    async def _handle_eta(self, order_id: Optional[str], current_user) -> Dict[str, Any]:
        if not order_id:
            return {
                "answer": "Please provide an order ID to check ETA.",
                "sources": [],
                "confidence": 0.9,
            }

        order = await self._get_order_with_auth(order_id, current_user)
        if not order:
            return {
                "answer": "Order not found or you don't have permission to view it.",
                "sources": [],
                "confidence": 0.9,
            }

        if order.status == OrderStatus.DELIVERED:
            return {
                "answer": "Your order has already been delivered.",
                "sources": ["order_status"],
                "confidence": 0.95,
            }

        if order.status == OrderStatus.CANCELLED:
            return {
                "answer": "Your order was cancelled.",
                "sources": ["order_status"],
                "confidence": 0.95,
            }

        eta = await self.eta_service.calculate_eta(order)

        if eta is None:
            if order.status in [OrderStatus.PLACED, OrderStatus.ACCEPTED]:
                return {
                    "answer": "The restaurant is still preparing your order. ETA will be available once a rider picks it up.",
                    "sources": ["order_status"],
                    "confidence": 0.8,
                }
            return {
                "answer": "Unable to calculate ETA at this time. No rider location available.",
                "sources": ["order_status"],
                "confidence": 0.5,
            }

        minutes = eta // 60
        seconds = eta % 60

        if minutes > 0:
            answer = f"Estimated delivery time: {minutes} minute{'s' if minutes != 1 else ''}."
        else:
            answer = f"Estimated delivery time: {seconds} seconds."

        return {
            "answer": answer,
            "sources": ["eta_calculation", "rider_location"],
            "confidence": 0.8,
        }

    async def _get_order_with_auth(self, order_id: str, current_user) -> Optional[Order]:
        query = select(Order).where(Order.id == order_id)

        if current_user.role.value == "customer":
            query = query.where(Order.customer_id == current_user.id)
        elif current_user.role.value == "restaurant":
            query = query.where(Order.restaurant_id == current_user.id)
        elif current_user.role.value == "rider":
            query = query.where(Order.rider_id == current_user.id)

        result = await self.db.execute(query)
        return result.scalar_one_or_none()

    async def _get_latest_rider_location(self, rider_id: str) -> Optional[Dict[str, Any]]:
        result = await self.db.execute(
            select(RiderLocation)
            .where(RiderLocation.rider_id == rider_id)
            .order_by(RiderLocation.timestamp.desc())
            .limit(1)
        )
        location = result.scalar_one_or_none()
        if location:
            return {
                "latitude": location.latitude,
                "longitude": location.longitude,
                "timestamp": location.timestamp,
            }
        return None