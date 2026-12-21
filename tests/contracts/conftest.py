"""Pact v4 fixtures for consumer-driven contract testing.

pact-python v4 API: interactions MUST be defined before ``pact.serve()`` starts
the mock provider; the pact JSON is written with ``pact.write_file(dir)`` after
the interaction ran. ``pact_factory`` hands tests a fresh V4 Pact and writes the
generated contract files to ./pacts/ at teardown.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from pact import Pact

try:
    from pact import match
except ImportError:
    from pact.lib import match  # type: ignore[attr-defined]

PACT_DIR = Path(__file__).resolve().parent.parent.parent / "pacts"
PACT_DIR.mkdir(parents=True, exist_ok=True)


@pytest.fixture
def pact_factory():
    created: list[Pact] = []

    def _make(consumer: str, provider: str) -> Pact:
        pact = Pact(consumer, provider).with_specification("V4")
        created.append(pact)
        return pact

    yield _make
    for pact in created:
        try:
            pact.write_file(str(PACT_DIR))
        except Exception:  # interaction tanimlanmadiysa dosya yazilmaz
            pass


@pytest.fixture
def pact_dir() -> Path:
    return PACT_DIR


__all__ = ["pact_factory", "pact_dir", "Pact", "match", "PACT_DIR"]