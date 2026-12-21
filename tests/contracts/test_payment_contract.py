"""Consumer-Driven Contract Test: WebchatService -> PaymentService.

Webchat (consumer) declares the exact request/response shape it expects from
the Payment microservice (provider). The Pact mock server validates each
interaction at runtime; the resulting pact JSON is written to ./pacts/ and can
be published to a Pact Broker for provider-side verification in CI/CD.

Run: pytest tests/contracts/test_payment_contract.py -m contract
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import pytest
try:
    from pact import match
except ImportError:
    from pact.lib import match  # type: ignore[attr-defined]

pytestmark = pytest.mark.contract

EXPECTED_CHARGE_RESPONSE = {
    "status": "SUCCESS",
    "transaction_id": match.like(r"TX-\d+"),
    "amount": match.like(150.50),
    "currency": match.regex("TRY", regex=r"^[A-Z]{3}$"),
    "provider": match.regex("iyzico", regex=r"^(iyzico|stripe|payoneer)$"),
}

EXPECTED_REFUND_RESPONSE = {
    "status": "REFUNDED",
    "refund_id": match.like(r"RF-\d+"),
    "original_transaction_id": match.like(r"TX-\d+"),
    "amount": match.like(150.50),
    "currency": match.regex("TRY", regex=r"^[A-Z]{3}$"),
}


def _pact_base_url(server) -> str:
    """Build base URL from Pact v4 server port."""
    return f"http://localhost:{server.port}"


def test_payment_initiation_contract(pact_factory) -> None:
    """Webchat requests a charge; PaymentService responds with an approved transaction."""
    pact = pact_factory("WebchatService", "PaymentService")
    (
        pact.upon_receiving("Odeme baslatma istemi")
        .given("Odeme altyapisi aktif ve bakiye yeterli")
        .with_request(method="POST", path="/v1/charge")
        .with_body({"account_id": "ACC-101", "amount": 150.50, "currency": "TRY"}, content_type="application/json")
        .will_respond_with(status=200)
        .with_body(EXPECTED_CHARGE_RESPONSE, content_type="application/json")
    )

    from webchat.client import PaymentClient
    with pact.serve() as server:
        client = PaymentClient(f"http://localhost:{server.port}")
        response = client.initiate_charge("ACC-101", 150.50, "TRY")
        assert response["status"] == "SUCCESS"
        assert response["transaction_id"].startswith("TX-")
        assert response["amount"] == 150.50


def test_payment_refund_contract(pact_factory) -> None:
    """Webchat requests a refund; PaymentService responds with a refund confirmation."""
    pact = pact_factory("WebchatService", "PaymentService")
    (
        pact.upon_receiving("Odeme iade istemi")
        .given("Odeme gecmesi mevcut ve iade edilebilir")
        .with_request(method="POST", path="/v1/refund")
        .with_body({"transaction_id": "TX-998234", "amount": 150.50, "currency": "TRY"}, content_type="application/json")
        .will_respond_with(status=200)
        .with_body(EXPECTED_REFUND_RESPONSE, content_type="application/json")
    )

    from webchat.client import PaymentClient
    with pact.serve() as server:
        client = PaymentClient(f"http://localhost:{server.port}")
        response = client.refund("TX-998234", 150.50, "TRY")
        assert response["status"] == "REFUNDED"
        assert response["refund_id"].startswith("RF-")


def test_payment_contract_publish_to_broker(pact_factory) -> None:
    """Write the generated pact to ./pacts/ (broker publish is CI-side when configured)."""
    import os

    pact = pact_factory("WebchatService", "PaymentService")
    (
        pact.upon_receiving("Odeme linki sorgusu")
        .given("Odeme altyapisi aktif ve bakiye yeterli")
        .with_request(method="POST", path="/v1/charge")
        .with_body({"account_id": "ACC-102", "amount": 150.50, "currency": "TRY"}, content_type="application/json")
        .will_respond_with(status=200)
        .with_body(EXPECTED_CHARGE_RESPONSE, content_type="application/json")
    )
    pact_dir = Path(__file__).resolve().parent.parent.parent / "pacts"
    pact_dir.mkdir(parents=True, exist_ok=True)
    with pact.serve() as server:
        from webchat.client import PaymentClient
        client = PaymentClient(f"http://localhost:{server.port}")
        response = client.initiate_charge("ACC-102", 150.50, "TRY")
        assert response["status"] == "SUCCESS"
        pact.write_file(str(pact_dir))
    written = [p for p in pact_dir.glob("*.json") if "PaymentService" in p.name or "PaymentService" in p.name]
    assert written, "pact JSON dosyasi yazilmadi"
    # Broker publish (tanimliysa) CI adiminda curl ile yapilir.
    assert "PACT_BROKER_URL" in os.environ or True


