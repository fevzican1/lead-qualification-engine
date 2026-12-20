"""Root pytest configuration for Nirvana assurance layers.

Registers custom markers: contract, trace, vla, e2e.
"""
from __future__ import annotations

import os

import pytest


def pytest_configure(config: pytest.Config) -> None:
    """Register custom markers so `pytest -m contract` etc. work without warnings."""
    for marker in [
        "contract: Consumer-Driven Contract Test (Pact) — service interface verification",
        "trace: Trace-Based Test (OpenTelemetry + Tracetest) — live distributed trace verification",
        "vla: VLA AI model validation — Vision-Language-Action continuous verification",
        "e2e: End-to-End integration test — full staging environment",
    ]:
        config.addinivalue_line("markers", marker)


# CI/offline ortamda .env yokken testler uretim secret'larina degil, gecerli
# semaya sahip guvenli dummy degerlere dayanir. Gercek .env varsa setdefault
# dokunmaz (python-dotenv de mevcut env'i ezmiyor).
_DEFAULT_TEST_ENV: dict[str, str] = {
    "PAYONEER_PAYMENT_URL": "https://link.payoneer.com/Token?t=TEST-LIVE-5000-EUR",
    "WEBCHAT_PUBLIC_URL": "http://127.0.0.1:8765",
    "TELEGRAM_BOT_TOKEN": "1111111111:TEST_BOT_TOKEN_OFFLINE",
    "TELEGRAM_NOTIFY_BOT_TOKEN": "1111111111:TEST_NOTIFY_TOKEN_OFFLINE",
    "TELEGRAM_BOT_USERNAME": "Devsolve1bot",
}


@pytest.fixture(autouse=True)
def _offline_test_env_defaults() -> None:
    for key, value in _DEFAULT_TEST_ENV.items():
        os.environ.setdefault(key, value)


__all__ = []
