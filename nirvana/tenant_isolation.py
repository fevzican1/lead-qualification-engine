"""Multi-tenant veri izolasyonu — ContextVar ve şema bazlı kilitli erişim.

Rapor gereksinimi:
  * Eşzamanlı işlemlerde veri sızıntısı önlenir: thread-safe / async-safe
    Python ``ContextVar`` ile kiracı kimliği (tenant ID) çalışma bağlamına
    mühürlenir.
  * Veritabanı katmanında, aktif kiracı kimliği olmadan sorgu çalıştırılamaz;
    izolasyon bağlamı olmadan erişim ``RuntimeError`` ile reddedilir.
  * X ve Y firmalarının verileri fiziksel olarak ayrılır; kârışıklaşma
    sistemi seviyesinde engellenir.
"""

from __future__ import annotations

import contextvars
import asyncio
import threading
from typing import Optional

# Çalışma-anında kiracı kimliğini taşıyan ContextVar (async + thread güvenli).
_tenant_id_ctx: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "tenant_id", default=None
)
_tenant_id_thread = threading.local()
_tenant_id_by_thread: dict[int, str] = {}
_tenant_id_thread_lock = threading.Lock()


def set_tenant_id(tenant_id: str) -> None:
    """İstek / arka plan görevi başladığında kiracı kimliğini bağlamına mühürler."""
    tid = str(tenant_id).strip()
    _tenant_id_ctx.set(tid)
    _tenant_id_thread.tenant_id = tid
    with _tenant_id_thread_lock:
        _tenant_id_by_thread[threading.get_ident()] = tid


def get_tenant_id() -> Optional[str]:
    """Geçerli bağlamdaki kiracı kimliğini döner; yoksa None."""
    try:
        if asyncio.current_task() is not None:
            return _tenant_id_ctx.get()
    except RuntimeError:
        pass
    threaded = getattr(_tenant_id_thread, "tenant_id", None)
    if threaded is not None:
        return str(threaded)
    with _tenant_id_thread_lock:
        threaded = _tenant_id_by_thread.get(threading.get_ident())
    if threaded is not None:
        return str(threaded)
    return _tenant_id_ctx.get()


def clear_tenant_id() -> None:
    """Kiracı bağlamını temizler (iş bitişinde çağrılır)."""
    _tenant_id_ctx.set(None)
    _tenant_id_thread.tenant_id = None
    with _tenant_id_thread_lock:
        _tenant_id_by_thread.pop(threading.get_ident(), None)


def require_tenant_id() -> str:
    """Aktif kiracı kimliğini döner; yoksa çalışma zamanı hatası fırlatır.

    Veritabanı erişimi, mesaj kuyruğu publishing vb. bu fonksiyonla kezene
    alınır — izolasyon bağlamı yoksa işlem durdurulur.
    """
    tid = get_tenant_id()
    if not tid:
        raise RuntimeError(
            "Multi-tenant izolasyon bağlamı yok: aktif tenant_id tanımlı değil. "
            "Veritabanına / kuyruğa erişim izolasyon bağlamı olmadan yasaktır."
        )
    return tid


def tenant_schema(tenant_id: Optional[str] = None) -> str:
    """Kiracıya özel veritabanı şema adını döner (fiziksel ayrım).

    Şema ismi ``tenant_<tenant_id>`` biçiminde olup X ve Y firmaları için
    ayrı şemalar üretilir.
    """
    tid = tenant_id or require_tenant_id()
    safe = "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in tid)
    return f"tenant_{safe.lower()}"


class TenantContext:
    """Kiracı bağlamını yöneten context manager.

    Kullanım:

        with TenantContext("firma_x"):
            # bu blokta tüm DB/kuyruk işlemleri firma_x şemasına ait
            ...
    """

    def __init__(self, tenant_id: str) -> None:
        self.tenant_id = str(tenant_id).strip()
        self._token: Optional[contextvars.Token[Optional[str]]] = None
        self._previous_thread_tenant: Optional[str] = None

    def __enter__(self) -> "TenantContext":
        self._previous_thread_tenant = getattr(_tenant_id_thread, "tenant_id", None)
        self._token = _tenant_id_ctx.set(self.tenant_id)
        _tenant_id_thread.tenant_id = self.tenant_id
        with _tenant_id_thread_lock:
            _tenant_id_by_thread[threading.get_ident()] = self.tenant_id
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._token is not None:
            _tenant_id_ctx.reset(self._token)
            self._token = None
        _tenant_id_thread.tenant_id = self._previous_thread_tenant
        with _tenant_id_thread_lock:
            ident = threading.get_ident()
            if self._previous_thread_tenant is not None:
                _tenant_id_by_thread[ident] = self._previous_thread_tenant
            else:
                _tenant_id_by_thread.pop(ident, None)


__all__ = [
    "set_tenant_id",
    "get_tenant_id",
    "clear_tenant_id",
    "require_tenant_id",
    "tenant_schema",
    "TenantContext",
]
