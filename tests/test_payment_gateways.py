"""Payment gateway demo: a pluggable provider interface + a NowPayments demo
provider, wired end-to-end against a mocked gateway.

Structure (from the gateway research):
- create:  POST /v1/invoice with price_amount/price_currency/order_id and an
           ipn_callback_url -> returns invoice_url + id
- track:   statuses waiting -> confirming -> confirmed -> sending -> finished
           (partially_paid/failed/expired/refunded are terminal branches)
- verify:  IPN webhook is HMAC-SHA512 of the sorted JSON body with the IPN
           secret, compared against the x-nowpayments-sig header; handlers
           must be idempotent (the gateway may send an event twice).

Nothing is enabled by default and no user-facing flow changes: the demo
provider only runs when a row exists in payment_providers with enabled=1.
"""

import os

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("ADMIN_IDS", "1")

import asyncio
import hashlib
import hmac
import json

import httpx
import pytest

import bot


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATABASE_FILE", tmp_path / "gateways.db")
    bot.init_database()
    from fastapi.testclient import TestClient

    with TestClient(bot.app) as c:
        yield c


PROVIDER_CONFIG = {
    "api_key": "demo-api-key",
    "ipn_secret": "demo-ipn-secret",
    "base_url": "https://api.nowpayments.io/v1",
    "price_currency": "usd",
}


@pytest.fixture
def provider(client, monkeypatch):
    """An enabled demo provider row + the mock gateway transport."""
    with client:
        connection = bot.get_db()
        connection.execute(
            "INSERT INTO payment_providers (key, title, enabled, config_json, created_at) VALUES ('nowpayments', 'NowPayments (demo)', 1, ?, ?)",
            (json.dumps(PROVIDER_CONFIG), bot.now_text()),
        )
        connection.commit()
        connection.close()
    recorded = {}

    def handler(request: httpx.Request) -> httpx.Response:
        recorded["url"] = str(request.url)
        recorded["headers"] = dict(request.headers)
        recorded["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "id": "inv-123",
            "invoice_url": "https://nowpayments.io/payment/inv-123",
            "payment_status": "waiting",
        })

    provider = bot.NowPaymentsDemoProvider(PROVIDER_CONFIG, transport=httpx.MockTransport(handler))
    return provider, recorded


def test_demo_provider_creates_an_invoice(provider):
    provider, recorded = provider
    invoice = asyncio.run(provider.create_invoice(amount_toman=1_000_000, order_id="topup-42", callback_url="https://bot.example/ipn"))
    assert invoice["invoice_url"] == "https://nowpayments.io/payment/inv-123"
    assert invoice["provider_key"] == "nowpayments"
    # rate: toman -> usd is a fixed demo rate for now, sent as price_amount
    assert recorded["body"]["price_amount"] == round(1_000_000 / bot.DEMO_TOMAN_PER_USD, 2)
    assert recorded["body"]["order_id"] == "topup-42"
    assert recorded["body"]["ipn_callback_url"] == "https://bot.example/ipn"
    assert recorded["headers"].get("x-api-key") == "demo-api-key"


def test_demo_provider_maps_gateway_statuses(provider):
    provider, _ = provider
    # the fixture's transport answers invoice-style bodies; check_status needs
    # its own gateway that returns payment lookups
    lookup = bot.NowPaymentsDemoProvider(PROVIDER_CONFIG, transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json={"payment_id": r.url.path.rsplit("/", 1)[-1], "payment_status": "finished" if r.url.path.endswith("p1") else "partially_paid"})
    ))
    status = asyncio.run(lookup.check_status("p1"))
    assert status == "finished"
    status = asyncio.run(lookup.check_status("p2"))
    assert status == "partially_paid"


def test_ipn_signature_verification():
    body = {"payment_id": "p1", "payment_status": "finished", "order_id": "42"}
    signed = json.dumps(dict(sorted(body.items())), separators=(",", ":"))
    signature = hmac.new(b"demo-ipn-secret", signed.encode(), hashlib.sha512).hexdigest()
    assert bot.nowpayments_verify_ipn(body, signature, ipn_secret="demo-ipn-secret")
    assert not bot.nowpayments_verify_ipn(body, "bad-signature", ipn_secret="demo-ipn-secret")
    assert not bot.nowpayments_verify_ipn({"payment_id": "p1", "payment_status": "finished"}, signature, ipn_secret="demo-ipn-secret")


def test_disabled_provider_is_invisible(client):
    with client:
        connection = bot.get_db()
        connection.execute(
            "INSERT INTO payment_providers (key, title, enabled, config_json, created_at) VALUES ('nowpayments', 'NowPayments (demo)', 0, '{}', ?)",
            (bot.now_text(),),
        )
        connection.commit()
        connection.close()
    assert bot.enabled_payment_providers() == []


def test_payment_methods_list_contains_the_demo_when_enabled(client):
    with client:
        connection = bot.get_db()
        connection.execute(
            "INSERT INTO payment_providers (key, title, enabled, config_json, created_at) VALUES ('nowpayments', 'NowPayments (demo)', 1, '{}', ?)",
            (bot.now_text(),),
        )
        connection.commit()
        connection.close()
    methods = bot.available_payment_methods(builtin_card=True)
    assert methods == ["nowpayments", "card"]
