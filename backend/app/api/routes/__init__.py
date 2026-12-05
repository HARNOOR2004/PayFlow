"""HTTP route modules for merchants and customers."""

from app.api.routes.customers import router as customers_router
from app.api.routes.merchants import router as merchants_router
from app.api.routes.payments import router as payments_router

__all__ = ["customers_router", "merchants_router", "payments_router"]
