"""Otonom B2B olay dagitici: hata-izole async event bus.

.
"""
from __future__ import annotations
import asyncio+6
import logging
import os
from typing import Any, Awaitable, Callable
logger = logging.getLogger(__name__)
def _max_concurrency() -> int:
    try:
        val = int((os.getenv("EVENT_DISPATCH_MAX_CONCURRENCY", "0") or "0").strip())
    except (TypeError, ValueError):
        return 0
    return max(0, val)
Handler = Callable[[dict[str, Any]], Awaitable[Any] | Any]
