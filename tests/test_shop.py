import threading
from datetime import date
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from demo.shop.server import Shop


@pytest.fixture
def shop(tmp_path: Path) -> Shop:
    return Shop(tmp_path / "shop.db", lambda: date(2026, 6, 15))


def test_orders_belong_to_a_customer(shop: Shop) -> None:
    assert [o["order_id"] for o in shop.orders("anna")] == ["VT-1001", "VT-1002", "VT-1003"]
    assert shop.order("anna", " vt-1001 ")["days_since_delivery"] == 12
    with pytest.raises(ToolError) as foreign:
        shop.order("anna", "VT-2001")
    with pytest.raises(ToolError) as missing:
        shop.order("anna", "VT-9999")
    assert str(foreign.value) == str(missing.value)


def test_refund_happens_once(shop: Shop) -> None:
    first = shop.refund("anna", "VT-1001", "broken", "key-1")
    assert (first["amount"], first["currency"]) == ("129.00", "EUR")
    assert shop.refund("anna", "VT-1001", "broken", "key-1") == first
    with pytest.raises(ToolError, match="refunded"):
        shop.refund("anna", "VT-1001", "broken", "key-2")


def test_same_key_at_the_same_moment(shop: Shop) -> None:
    results = []
    threads = [
        threading.Thread(target=lambda: results.append(shop.refund("anna", "VT-1001", "x", "k")))
        for _ in range(8)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 8 and all(r == results[0] for r in results)


@pytest.mark.parametrize(("order", "message"), [("VT-1002", "shipped"), ("VT-2001", "no such")])
def test_refund_is_refused(shop: Shop, order: str, message: str) -> None:
    with pytest.raises(ToolError, match=message):
        shop.refund("anna", order, "x", "k")


def test_guests_of_the_demo_do_not_share_orders(tmp_path: Path) -> None:
    shop = Shop(tmp_path / "shop.db")
    assert len(shop.orders("guest-1")) == len(shop.orders("guest-2")) == len(shop.orders("anna"))
    shop.refund("guest-1", "VT-1001", "", "key-1")
    assert shop.order("guest-1", "VT-1001")["status"] == "refunded"
    assert shop.order("guest-2", "VT-1001")["status"] == "delivered"
    assert shop.order("anna", "VT-1001")["status"] == "delivered"
    assert shop.orders("stranger") == []
