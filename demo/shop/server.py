"""The order system of the demo shop, as an MCP server.

It stands for software that already exists in a company. It knows nothing
about language models, trusts no caller to do the right thing twice, and
keeps its own rules: a refund needs a delivered order that was not refunded.
"""

import hmac
import json
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

_SCHEMA = """
CREATE TABLE IF NOT EXISTS customer_orders (
    order_id TEXT NOT NULL, customer_id TEXT NOT NULL, items TEXT NOT NULL,
    total TEXT NOT NULL, currency TEXT NOT NULL, status TEXT NOT NULL,
    ordered_on TEXT NOT NULL, delivered_on TEXT,
    PRIMARY KEY (customer_id, order_id));
CREATE TABLE IF NOT EXISTS done (
    idempotency_key TEXT PRIMARY KEY, tool TEXT NOT NULL, result TEXT NOT NULL);
"""

# order, customer, items, total, status, ordered and delivered days ago
_ORDERS = [
    ("VT-1001", "anna", "Voltra X200 headphones", "129.00", "delivered", 16, 12),
    ("VT-1002", "anna", "Voltra B40 blender", "59.90", "shipped", 3, None),
    ("VT-1003", "anna", "55-inch TV Lumo", "499.00", "delivered", 50, 45),
    ("VT-2001", "ivan", "Kettle Lumo K1", "39.90", "delivered", 9, 5),
]

# Everybody who tries the demo gets a copy of Anna's orders, so that one guest's
# refund is not the end of the demo for the next.
GUEST = "guest-"


class Shop:
    def __init__(self, path: Path | str, today: Callable[[], date] = date.today) -> None:
        self._path = str(path)
        self._today = today
        with self._transaction() as db:
            for statement in _SCHEMA.split(";"):
                db.execute(statement)
            for customer in {customer for _, customer, *_ in _ORDERS}:
                self._add_orders(db, customer, customer)

    def _add_orders(self, db: sqlite3.Connection, customer_id: str, like: str) -> None:
        for order, customer, items, total, status, ordered, delivered in _ORDERS:
            if customer != like:
                continue
            db.execute(
                "INSERT OR IGNORE INTO customer_orders VALUES (?, ?, ?, ?, 'EUR', ?, ?, ?)",
                [
                    order,
                    customer_id,
                    items,
                    total,
                    status,
                    self._ago(ordered),
                    None if delivered is None else self._ago(delivered),
                ],
            )

    def _ago(self, days: int) -> str:
        return (self._today() - timedelta(days=days)).isoformat()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self._path, isolation_level=None, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.execute("COMMIT")
        finally:
            db.close()  # rolls back whatever was not committed

    def orders(self, customer_id: str) -> list[dict[str, Any]]:
        with self._transaction() as db:
            if customer_id.startswith(GUEST):
                self._add_orders(db, customer_id, "anna")
            rows = db.execute(
                "SELECT * FROM customer_orders WHERE customer_id = ? ORDER BY order_id",
                [customer_id],
            ).fetchall()
        return [self._view(r) for r in rows]

    def order(self, customer_id: str, order_id: str) -> dict[str, Any]:
        with self._transaction() as db:
            return self._view(self._find(db, customer_id, order_id))

    def refund(self, customer_id: str, order_id: str, reason: str, key: str) -> dict[str, Any]:
        with self._transaction() as db:
            if saved := self._saved(db, key, "refund_order"):
                return saved
            order = self._find(db, customer_id, order_id)
            if order["status"] != "delivered":
                raise ToolError(f"Order {order['order_id']} is {order['status']}, not delivered.")
            db.execute(
                "UPDATE customer_orders SET status = 'refunded'"
                " WHERE order_id = ? AND customer_id = ?",
                [order["order_id"], customer_id],
            )
            result = {
                "refund_id": f"R-{key[:8]}",
                "order_id": order["order_id"],
                "amount": order["total"],
                "currency": order["currency"],
            }
            self._save(db, key, "refund_order", result)
            return result

    def ticket(self, customer_id: str, subject: str, details: str, key: str) -> dict[str, Any]:
        with self._transaction() as db:
            if saved := self._saved(db, key, "create_ticket"):
                return saved
            count = db.execute("SELECT count(*) FROM done WHERE tool = 'create_ticket'").fetchone()
            result = {"ticket_id": f"T-{501 + count[0]}", "subject": subject}
            self._save(db, key, "create_ticket", result)
            return result

    def _view(self, row: sqlite3.Row) -> dict[str, Any]:
        order = {k: row[k] for k in row.keys() if k != "customer_id"}  # noqa: SIM118
        if row["delivered_on"]:
            delivered = date.fromisoformat(row["delivered_on"])
            order["days_since_delivery"] = (self._today() - delivered).days
        return order

    @staticmethod
    def _find(db: sqlite3.Connection, customer_id: str, order_id: str) -> sqlite3.Row:
        row: sqlite3.Row | None = db.execute(
            "SELECT * FROM customer_orders WHERE order_id = ? AND customer_id = ?",
            [order_id.strip().upper(), customer_id],
        ).fetchone()
        if row is None:  # the same words for a foreign order: do not confirm it exists
            raise ToolError("This customer has no such order.")
        return row

    @staticmethod
    def _saved(db: sqlite3.Connection, key: str, tool: str) -> dict[str, Any] | None:
        row = db.execute(
            "SELECT result FROM done WHERE idempotency_key = ? AND tool = ?", [key, tool]
        ).fetchone()
        return json.loads(row["result"]) if row else None

    @staticmethod
    def _save(db: sqlite3.Connection, key: str, tool: str, result: dict[str, Any]) -> None:
        db.execute("INSERT INTO done VALUES (?, ?, ?)", [key, tool, json.dumps(result)])


def create_server(shop: Shop) -> MCPServer:
    server = MCPServer("voltra-shop", log_level="WARNING")

    @server.tool()
    def list_orders(customer_id: str) -> dict[str, Any]:
        """All orders of the customer: number, items, total, status, delivery date."""
        return {"orders": shop.orders(customer_id)}

    @server.tool()
    def get_order(customer_id: str, order_id: str) -> dict[str, Any]:
        """One order of the customer by its number, for example VT-1234."""
        return shop.order(customer_id, order_id)

    @server.tool()
    def create_ticket(
        customer_id: str, subject: str, details: str, idempotency_key: str
    ) -> dict[str, Any]:
        """Open a ticket for a human colleague. Use it when the customer reports a problem that
        needs a person, such as a repair or a missing parcel, or asks for a human."""
        return shop.ticket(customer_id, subject, details, idempotency_key)

    @server.tool()
    def refund_order(
        customer_id: str, order_id: str, reason: str, idempotency_key: str
    ) -> dict[str, Any]:
        """Request the refund of a delivered order. Use it only when the customer asks for their
        money back for a particular order, not when they ask how refunds work."""
        return shop.refund(customer_id, order_id, reason, idempotency_key)

    return server


class BearerToken:
    def __init__(self, app: ASGIApp, token: str) -> None:
        self._app = app
        self._expected = f"Bearer {token}".encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            given = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(given, self._expected):
                await JSONResponse({"detail": "Invalid token."}, 401)(scope, receive, send)
                return
        await self._app(scope, receive, send)


def main() -> None:
    server = create_server(Shop(os.environ.get("SHOP_DB", "shop.db")))
    # The token protects the server; the Host check is for servers without one.
    app = server.streamable_http_app(
        stateless_http=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    uvicorn.run(
        BearerToken(app, os.environ["SHOP_TOKEN"]),
        host=os.environ.get("SHOP_HOST", "127.0.0.1"),
        port=8100,
        log_level="warning",
    )


if __name__ == "__main__":
    main()
