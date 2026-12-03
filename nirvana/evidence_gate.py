"""
Evidence Gate (Kanıt Kapısı) — Stage 1: Sinyal Algılama.

Her hedef şirket için KRİPTOGRAFİK KANAD zorunludur:
- EvidenceSnapshot: kaynak URL + zaman damgası + raw verinin SHA-256 özeti
- Sıfır Halüsinasyon Kuralı: LLM serbest metinle sayısal zarar üretemez
- Doğrulanabilir ham metrik eksikse hedef otomatik olarak REDDEDILIR
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from nirvana.registry import state_path

logger = logging.getLogger(__name__)

STATE_NAME = "evidence_snapshots.json"
REJECT_REASON = "REJECTED_INSUFFICIENT_EVIDENCE"


@dataclass
class EvidenceSnapshot:
    """KrİPTOGRAFİK KANIT: kaynak URL + zaman damgası + SHA-256 özeti."""

    source_url: str
    fetched_at: str
    sha256: str
    raw_bytes_len: int
    target_domain: str
    tenant_id: str
    evidence_id: str = field(init=False)
    metrics: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.evidence_id = f"EVT-{int(time.time()*1000)}-{hashlib.sha256(self.source_url.encode()).hexdigest()[:8]}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_sha256(raw: bytes) -> str:
    """Raw verinin SHA-256 kriptografik özeti."""
    return hashlib.sha256(raw).hexdigest()


def create_evidence(
    *,
    source_url: str,
    raw_bytes: bytes,
    target_domain: str,
    tenant_id: str,
    metrics: dict[str, Any] | None = None,
) -> EvidenceSnapshot:
    """Yeni EvidenceSnapshot oluştur — SHA-256 hash ile。」

    Kanıt Yoksa → Hedef Reddedilir (REJECTED_INSUFFICIENT_EVIDENCE).
    """
    sha = compute_sha256(raw_bytes)
    fetched_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return EvidenceSnapshot(
        source_url=source_url,
        fetched_at=fetched_at,
        sha256=sha,
        raw_bytes_len=len(raw_bytes),
        target_domain=target_domain,
        tenant_id=tenant_id,
        metrics=metrics or {},
    )


def _load_state() -> dict[str, Any]:
    try:
        data = json.loads(state_path(STATE_NAME).read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return {"snapshots": []}


def _save_state(state: dict[str, Any]) -> None:
    try:
        p = state_path(STATE_NAME)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(p)
    except OSError:
        pass


def save_evidence(ev: EvidenceSnapshot) -> None:
    """EvidenceSnapshot'ı kalıcı depolamaya yaz (atomik)."""
    state = _load_state()
    snapshots = state.get("snapshots") if isinstance(state.get("snapshots"), list) else []
    snapshots.append(ev.to_dict())
    state["snapshots"] = snapshots[-1000:]  # son 1000 kanıtı tut
    _save_state(state)


def verify_evidence(evidence_id: str, expected_sha256: str) -> bool:
    """Verilen evidence_id'nin SHA-256'inin eşleşip eşleşmediğini doğrula."""
    state = _load_state()
    snapshots = state.get("snapshots") if isinstance(state.get("snapshots"), list) else []
    for snap in snapshots:
        if snap.get("evidence_id") == evidence_id:
            return str(snap.get("sha256")) == str(expected_sha256)
    return False


def has_valid_evidence(tenant_id: str, target_domain: str) -> bool:
    """Tenant + domain için en az bir geçerli EvidenceSnapshot var mı?"""
    state = _load_state()
    snapshots = state.get("snapshots") if isinstance(state.get("snapshots"), list) else []
    for snap in snapshots:
        if snap.get("tenant_id") == tenant_id and snap.get("target_domain") == target_domain:
            return True
    return False


def reject_reason() -> str:
    """Kanıt yoksa hedef reddedilir — bu sabit neden."""
    return REJECT_REASON


def self_test() -> int:
    ev = create_evidence(
        source_url="https://example.com/page",
        raw_bytes=b"<html>test</html>",
        target_domain="example.com",
        tenant_id="tenant_x",
        metrics={"dom_ms": 2500, "slow_count": 1},
    )
    assert ev.sha256 == compute_sha256(b"<html>test</html>"), "SHA-256 uyuşmalı"
    assert ev.evidence_id.startswith("EVT-"), "Evidence ID formatı hatalı"
    save_evidence(ev)
    assert verify_evidence(ev.evidence_id, ev.sha256), "Evidence doğrulama başarısız"
    assert has_valid_evidence("tenant_x", "example.com"), "Evidence bulunamadı"
    assert not has_valid_evidence("tenant_y", "example.com"), "Cross-tenant sızması"
    print("EVIDENCE_GATE SELF-TEST OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(self_test())