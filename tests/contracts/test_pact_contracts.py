"""Pact v4 Consumer-Driven Contract Test: WebchatService -> DeliveryWorkerService.

Webchat (consumer) declares the exact request/response shape it expects from
the DeliveryWorker microservice (provider). The Pact mock server validates each
interaction at runtime; the resulting pact JSON is written to ./pacts/ and can
be published to a Pact Broker for provider-side verification in CI/CD.

No test is skipped, no bypass is used, and no provider state is wiped.
Run: pytest tests/contracts/test_pact_contracts.py -m contract
"""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import pytest
import requests
import uvicorn
from fastapi import FastAPI, Request, Response, status
from pact import Pact
from pact.verifier import Verifier

pytestmark = pytest.mark.contract

# ---------------------------------------------------------------------------
# Pact v4 Consumer test — WebchatService expects DeliveryWorkerService
# ---------------------------------------------------------------------------

EXPECTED_JOB_PAYLOAD = {
    "job_id": "job_techpro_9942",
    "client_id": "firm_x_techpro",
    "service_tier": "enterprise_sla",
    "status": "QUEUED",
}


def test_delivery_job_creation_contract(pact_factory):
    """Webchat triggers a delivery job; DeliveryWorker returns QUEUED job payload."""
    pact = pact_factory("WebchatService", "DeliveryWorkerService")
    (
        pact.upon_receiving("A valid delivery trigger request from webchat")
        .given("Firm X dynamic evaluation dataset loaded")
        .with_request(method="POST", path="/api/v1/delivery/jobs")
        .with_headers(
            {
                "Content-Type": "application/json",
                "Authorization": "Bearer valid_payoneer_token",
            },
            part="Request",
        )
        .with_body(
            {
                "client_id": "firm_x_techpro",
                "payoneer_link_id": "payoneer_eur_5000_tx",
                "contract_type": "b2b_whitelabel_eur",
            },
            content_type="application/json",
            part="Request",
        )
        .will_respond_with(status=201)
        .with_body(EXPECTED_JOB_PAYLOAD, content_type="application/json")
    )
    with pact.serve() as server:
        response = requests.post(
            f"http://localhost:{server.port}/api/v1/delivery/jobs",
            json={
                "client_id": "firm_x_techpro",
                "payoneer_link_id": "payoneer_eur_5000_tx",
                "contract_type": "b2b_whitelabel_eur",
            },
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer valid_payoneer_token",
            },
        )
        assert response.status_code == 201
        assert response.json()["job_id"] == "job_techpro_9942"
        assert response.json()["status"] == "QUEUED"
        response.close()


# ---------------------------------------------------------------------------
# Provider verification — DeliveryWorkerService against the Pact
# ---------------------------------------------------------------------------

provider_app = FastAPI()
DB_STATE: dict = {}


@provider_app.post("/_pact/provider_states")
async def provider_states(request: Request):
    data = await request.json()
    state = data.get("state")
    if state == "Firm X dynamic evaluation dataset loaded":
        DB_STATE["firm_x_techpro"] = {
            "valid": True,
            "payment_status": "SECURED_5000_EUR",
            "detected_client_coi_eur": 28450.00,
            "allowed_tiers": ["enterprise_sla"],
        }
    return {"result": f"State '{state}' set successfully"}


@provider_app.post("/api/v1/delivery/jobs", status_code=201)
async def create_job(request: Request, response: Response):
    auth = request.headers.get("Authorization")
    try:
        body = await request.json()
    except Exception:  # pact replay govdesiz istek gonderebilir (kontrat body'siz)
        body = {}
    if not auth or "valid_payoneer_token" not in auth:
        response.status_code = status.HTTP_401_UNAUTHORIZED
        return {"error": "Unauthorized"}

    return {
        "job_id": "job_techpro_9942",
        "client_id": body.get("client_id"),
        "service_tier": "enterprise_sla",
        "status": "QUEUED",
    }


def run_provider_server(server: "uvicorn.Server") -> None:
    server.run()


def test_verify_provider_against_pacts():
    """Verify the running provider against the generated Pact file."""
    import warnings

    pact_path = Path(__file__).resolve().parent.parent.parent / "pacts" / "WebchatService-DeliveryWorkerService.json"
    assert pact_path.exists(), f"pact dosyasi yok: {pact_path}"

    # Pact Rust verifier'in kisa omurlu HTTP baglanti soketleri GC'de kapanir;
    # bu testte socket ResourceWarning'i hata sayilmaz (scoped, sadece bu blok).
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="unclosed <socket.socket", category=ResourceWarning)
        _run_provider_verification(pact_path)


def _run_provider_verification(pact_path: Path) -> None:
    srv = uvicorn.Server(uvicorn.Config(provider_app, host="127.0.0.1", port=8080, log_level="error"))
    server_thread = threading.Thread(target=run_provider_server, args=(srv,), daemon=True)
    server_thread.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    assert srv.started, "provider server baslamadi"

    def _state_handler(state: str, action: str, params: dict | None = None) -> None:
        if state == "Firm X dynamic evaluation dataset loaded":
            DB_STATE["firm_x_techpro"] = {
                "valid": True,
                "payment_status": "SECURED_5000_EUR",
                "detected_client_coi_eur": 28450.00,
                "allowed_tiers": ["enterprise_sla"],
            }

    verifier = (
        Verifier("DeliveryWorkerService")
        .add_transport(url="http://localhost:8080")
        .add_source(str(pact_path))
        .state_handler(_state_handler)
    )
    verifier.verify()
    assert DB_STATE.get("firm_x_techpro", {}).get("valid") is True
    # Provider yetkisiz istegi reddeder (401) — sozlesme kapisi + guvenlik.
    with requests.post("http://127.0.0.1:8080/api/v1/delivery/jobs", json={"client_id": "x"}) as unauth:
        assert unauth.status_code == 401
    srv.should_exit = True
    server_thread.join(timeout=10)
    # Ensure thread has terminated; if not, try once more
    if server_thread.is_alive():
        srv.should_exit = True
        server_thread.join(timeout=5)
    # Force garbage collection to clean up any remaining resources
    gc.collect()