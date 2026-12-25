import os
from contextvars import ContextVar
from typing import Any
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from db import TwiggyDB

current_token: ContextVar[str] = ContextVar("current_token", default="")


def _require_user(db: TwiggyDB) -> dict[str, Any]:
    token = current_token.get()
    user = db.get_user_by_token(token) if token else None
    if not user:
        raise ValueError("Unauthorized: missing or invalid Bearer token")
    return user


def _build_transport_security() -> TransportSecuritySettings:
    if os.getenv("MCP_DISABLE_DNS_REBINDING", "1") == "1":
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)

    allowed_hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
    extra_hosts = os.getenv("MCP_ALLOWED_HOSTS", "twiggy-genie-5.onrender.com")
    for host in extra_hosts.split(","):
        cleaned = host.strip()
        if cleaned and cleaned not in allowed_hosts:
            allowed_hosts.append(cleaned)

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
    )


def build_mcp_server(db: TwiggyDB) -> FastMCP:
    ts = _build_transport_security()
    mcp = FastMCP(
        "Twiggy MCP",
        stateless_http=True,
        transport_security=ts,
    )
    if hasattr(mcp, "settings") and hasattr(mcp.settings, "transport_security"):
        mcp.settings.transport_security = ts

    @mcp.tool()
    def search_restaurants(
        city: str | None = None,
        cuisine: str | None = None,
        max_eta_mins: int | None = None,
        min_rating: float | None = None,
        open_only: bool = True,
    ) -> list[dict[str, Any]]:
        user = _require_user(db)
        return db.search_restaurants(user, city, cuisine, max_eta_mins, min_rating, open_only)

    @mcp.tool()
    def get_menu(
        restaurant_id: str,
        max_price: float | None = None,
        spice_level: str | None = None,
    ) -> list[dict[str, Any]]:
        user = _require_user(db)
        return db.get_menu(user, restaurant_id, max_price, spice_level)

    @mcp.tool()
    def add_to_cart(dish_id: str, quantity: int = 1) -> dict[str, Any]:
        user = _require_user(db)
        return db.add_to_cart(user, dish_id, quantity)

    @mcp.tool()
    def view_cart() -> dict[str, Any]:
        user = _require_user(db)
        return db.view_cart(user["id"])

    @mcp.tool()
    def preview_order() -> dict[str, Any]:
        user = _require_user(db)
        return db.preview_order(user)

    @mcp.tool()
    def place_order(confirmation_id: str, high_value_confirmed: bool = False) -> dict[str, Any]:
        user = _require_user(db)
        return db.place_order(user["id"], confirmation_id, high_value_confirmed)

    @mcp.tool()
    def track_order(order_id: str) -> dict[str, Any]:
        user = _require_user(db)
        order = db.track_order(user["id"], order_id)
        return order or {"error": "Order not found"}

    @mcp.tool()
    def cancel_order(order_id: str) -> dict[str, Any]:
        user = _require_user(db)
        return db.cancel_order(user["id"], order_id)

    return mcp
