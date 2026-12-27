"""Read order facts through tools and render the answer from their results.

The optional model selects tools. The same queries work without a provider."""

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.logging import get_logger
from app.models.order import Order, OrderStatus
from app.models.rider_location import RiderLocation
from app.services.eta_service import ETAService

logger = get_logger(__name__)

_TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "get_order_status",
            "description": "Get live order status from Postgres",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_rider_location",
            "description": "Get latest GPS coordinates for assigned rider",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_order_eta",
            "description": "Calculate ETA seconds from latest rider location",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "classify_delay_reason",
            "description": "Classify delay reason code for ops",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]


class AISupportService:
    """Answers order support questions and classifies delay reasons for ops."""

    def __init__(self, db: AsyncSession):
        self.db = db
        self.eta_service = ETAService(db)

    async def answer_question(
        self, question: str, order_id: str | None, current_user
    ) -> dict[str, Any]:
        q = question.lower()
        if not order_id:
            return {
                "answer": "Please provide an order ID so I can look up live order data.",
                "sources": [],
                "confidence": 0.9,
                "delay_reason": None,
                "tools_used": [],
            }

        order = await self._get_order_with_auth(order_id, current_user)
        if not order:
            return {
                "answer": "Order not found or you don't have permission to view it.",
                "sources": [],
                "confidence": 0.9,
                "delay_reason": None,
                "tools_used": [],
            }

        settings = get_settings()
        if settings.AI_PROVIDER.lower() == "openai" and settings.AI_API_KEY:
            llm_result = await self._answer_with_openai(question, order, settings)
            if llm_result is not None:
                return llm_result

        tools_used: list[str] = []
        status_info = await self.tool_get_order_status(order)
        tools_used.append("get_order_status")

        if any(k in q for k in ("late", "delay", "slow", "taking long")):
            eta_seconds = await self.tool_get_order_eta(order)
            tools_used.append("get_order_eta")
            delay = self.tool_classify_delay_reason(order, eta_seconds)
            tools_used.append("classify_delay_reason")
            return {
                "answer": delay["explanation"],
                "sources": ["order_status", "eta_calculation", "delay_classifier"],
                "confidence": 0.9,
                "delay_reason": delay["code"],
                "tools_used": tools_used,
            }

        if any(k in q for k in ("eta", "when", "arrive", "how long")):
            eta_seconds = await self.tool_get_order_eta(order)
            tools_used.append("get_order_eta")
            delay = self.tool_classify_delay_reason(order, eta_seconds)
            tools_used.append("classify_delay_reason")
            if eta_seconds is None:
                return {
                    "answer": f"{status_info['message']} No current ETA is available.",
                    "sources": ["order_status"],
                    "confidence": 0.85,
                    "delay_reason": delay["code"],
                    "tools_used": tools_used,
                }
            mins = eta_seconds // 60
            eta_text = (
                f"{mins} minute{'s' if mins != 1 else ''}" if mins > 0 else f"{eta_seconds} seconds"
            )
            return {
                "answer": f"Estimated delivery time: {eta_text}. ({status_info['message']})",
                "sources": ["order_status", "eta_calculation"],
                "confidence": 0.9,
                "delay_reason": delay["code"],
                "tools_used": tools_used,
            }

        # Default / "where is my order?"
        answer = status_info["message"]
        sources = ["order_status"]
        if order.rider_id and order.status == OrderStatus.PICKED_UP:
            loc = await self.tool_get_rider_location(order.rider_id)
            tools_used.append("get_rider_location")
            if loc:
                answer += f" Last reported rider position: latitude {loc['latitude']}, longitude {loc['longitude']}."
                sources.append("rider_location")

        return {
            "answer": answer,
            "sources": sources,
            "confidence": 0.95,
            "delay_reason": self.tool_classify_delay_reason(order, None)["code"],
            "tools_used": tools_used,
        }

    async def tool_get_order_status(self, order: Order) -> dict[str, str]:
        if order.status == OrderStatus.READY and order.rider_id:
            return {
                "status": order.status.value,
                "message": "Your order is ready. A rider is assigned and pickup is pending.",
            }
        status_map = {
            OrderStatus.PLACED: "Your order has been placed and is waiting for payment confirmation.",
            OrderStatus.ACCEPTED: "Payment is confirmed. The order is accepted and has not been marked ready yet.",
            OrderStatus.READY: "Your order is ready for pickup. A rider is being assigned.",
            OrderStatus.PICKED_UP: "A rider has picked up your order and is on the way.",
            OrderStatus.DELIVERED: "Your order has been delivered.",
            OrderStatus.CANCELLED: "Your order was cancelled.",
        }
        return {
            "status": order.status.value,
            "message": status_map.get(order.status, f"Order status: {order.status.value}"),
        }

    async def tool_get_rider_location(self, rider_id: str) -> dict[str, Any] | None:
        loc = (
            await self.db.execute(
                select(RiderLocation)
                .where(RiderLocation.rider_id == rider_id)
                .order_by(RiderLocation.timestamp.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if not loc:
            return None
        return {
            "latitude": str(loc.latitude),
            "longitude": str(loc.longitude),
            "timestamp": loc.timestamp.isoformat(),
        }

    async def tool_get_order_eta(self, order: Order) -> int | None:
        return await self.eta_service.calculate_eta(order)

    @staticmethod
    def tool_classify_delay_reason(order: Order, eta_seconds: int | None) -> dict[str, str]:
        """Classify delay reason deterministically for ops analytics."""
        if order.status in (OrderStatus.DELIVERED, OrderStatus.CANCELLED):
            return {"code": "none", "explanation": f"The order is {order.status.value.lower()}."}
        if order.status == OrderStatus.PLACED:
            return {"code": "payment_pending", "explanation": "Payment has not yet been confirmed."}
        if order.status == OrderStatus.ACCEPTED:
            return {
                "code": "restaurant_prep",
                "explanation": "The restaurant has not marked your order ready yet. No specific delay has been reported.",
            }
        if order.status == OrderStatus.READY and order.rider_id:
            return {
                "code": "awaiting_pickup",
                "explanation": "A rider is assigned. Pickup is pending. No specific delay has been confirmed.",
            }
        if order.status == OrderStatus.READY:
            return {
                "code": "no_rider_available",
                "explanation": "Your order is ready and waiting for a nearby available rider to accept.",
            }
        if order.status == OrderStatus.PICKED_UP:
            if eta_seconds is not None and eta_seconds > 1800:
                return {
                    "code": "long_eta",
                    "explanation": "Your order is picked up, but ETA exceeds 30 minutes and the cause is unknown.",
                }
            return {
                "code": "in_transit",
                "explanation": "Your order is on the way and the cause of any delay is unknown.",
            }
        return {"code": "unknown", "explanation": f"Current order status: {order.status.value}."}

    async def _answer_with_openai(
        self, question: str, order: Order, settings
    ) -> dict[str, Any] | None:
        """Run OpenAI tool-calling loop strictly over read-only DB tools; return None on fallback."""
        try:
            from openai import AsyncOpenAI

            client = AsyncOpenAI(api_key=settings.AI_API_KEY)
            messages: list[dict[str, Any]] = [
                {
                    "role": "system",
                    "content": "Answer customer order questions strictly from tool outputs. Never invent statuses, ETAs, or locations.",
                },
                {"role": "user", "content": question},
            ]
            tools_used: list[str] = []
            delay_code: str | None = None
            eta_cache: int | None = None

            first = await client.chat.completions.create(
                model=settings.AI_MODEL, messages=messages, tools=_TOOL_SCHEMAS, tool_choice="auto"
            )
            assistant_msg = first.choices[0].message
            if not assistant_msg.tool_calls:
                return None

            requested = {tc.function.name for tc in assistant_msg.tool_calls}
            location = None
            if (
                "get_rider_location" in requested
                and order.rider_id
                and order.status == OrderStatus.PICKED_UP
            ):
                location = await self.tool_get_rider_location(order.rider_id)
                tools_used.append("get_rider_location")
            if "get_order_eta" in requested:
                eta_cache = await self.tool_get_order_eta(order)
                tools_used.append("get_order_eta")
            # A model may choose tools, but only verified tool data becomes customer text.
            status = await self.tool_get_order_status(order)
            if "get_order_status" not in tools_used:
                tools_used.append("get_order_status")
            content = status["message"]
            if "classify_delay_reason" in requested or any(
                k in question.lower() for k in ("late", "delay", "slow", "taking long")
            ):
                if "get_order_eta" not in tools_used:
                    eta_cache = await self.tool_get_order_eta(order)
                    tools_used.append("get_order_eta")
                delay = self.tool_classify_delay_reason(order, eta_cache)
                delay_code = delay["code"]
                content = delay["explanation"]
                if "classify_delay_reason" not in tools_used:
                    tools_used.append("classify_delay_reason")
            if location:
                content += f" Last rider location: {location['latitude']}, {location['longitude']}."
            if eta_cache is not None:
                content += f" Estimated delivery in {eta_cache} seconds."
            return {
                "answer": content,
                "sources": ["openai_tools", *tools_used],
                "confidence": 0.92,
                "delay_reason": delay_code
                or self.tool_classify_delay_reason(order, eta_cache)["code"],
                "tools_used": tools_used,
            }
        except Exception as exc:
            logger.warning(
                "OpenAI tool-calling failed; falling back to deterministic tools", error=str(exc)
            )
            return None

    async def _get_order_with_auth(self, order_id: str, current_user) -> Order | None:
        query = select(Order).where(Order.id == order_id)
        if current_user.role.value == "customer":
            query = query.where(Order.customer_id == current_user.id)
        elif current_user.role.value == "restaurant":
            query = query.where(Order.restaurant_id == current_user.id)
        elif current_user.role.value == "rider":
            query = query.where(Order.rider_id == current_user.id)
        return (await self.db.execute(query)).scalar_one_or_none()
