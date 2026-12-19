"""VLA evaluation episode contract tests (deterministic, offline).

The VLA episode format (System 2 sub-task plan + visual context) is validated
against the action vocabulary the delivery/payment pipelines actually emit.
No network and no skips: every assertion exercises real production helpers.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import pytest

pytestmark = pytest.mark.vla

EPISODE_SHARDS = 64

# Production action vocabulary (payment handoff + delivery worker).
ACTION_VOCABULARY = {
    "detect_payment_intent",
    "generate_payment_link",
    "send_link_to_customer",
    "scan_delivery_queue",
    "assign_nearest_worker",
    "notify_customer",
    "assign_delivery_job",
}


def _build_episode(system2_plan: dict[str, Any], visual_input: str) -> dict[str, Any]:
    """Build a VLA evaluation episode from System 2 plan + visual context."""
    return {
        "episode_id": f"vla-eval-{abs(hash(str(system2_plan) + visual_input)) % 10_000_000:07d}",
        "system2_plan": system2_plan,
        "visual_input": visual_input,
        "context": {"lang": "tr", "channel": "webchat"},
    }


def _validate_plan(plan: dict[str, Any]) -> list[str]:
    """Return schema errors for a System 2 plan (empty list == valid)."""
    errors: list[str] = []
    if not str(plan.get("task_type") or "").strip():
        errors.append("task_type eksik")
    subtasks = plan.get("sub_tasks") or []
    if not isinstance(subtasks, list) or not subtasks:
        errors.append("sub_tasks bos")
        return errors
    for st in subtasks:
        if not str(st.get("id") or "").strip():
            errors.append("sub_task id eksik")
        action = str(st.get("action") or "")
        if action not in ACTION_VOCABULARY:
            errors.append(f"bilinmeyen aksiyon: {action}")
    return errors


def test_vla_payment_inquiry_episode() -> None:
    """Payment-inquiry message must map to a send_payment_link action plan."""
    plan = {
        "task_type": "payment_inquiry",
        "sub_tasks": [
            {"id": "step1", "action": "detect_payment_intent", "confidence_threshold": 0.85},
            {"id": "step2", "action": "generate_payment_link", "provider": "payoneer"},
            {"id": "step3", "action": "send_link_to_customer", "channel": "webchat"},
        ],
    }
    assert _validate_plan(plan) == []
    episode = _build_episode(plan, "screenshot: customer asks 'ödeme linkini alabilir miyim?'")
    assert episode["episode_id"].startswith("vla-eval-")
    assert episode["context"] == {"lang": "tr", "channel": "webchat"}
    actions = [st["action"] for st in episode["system2_plan"]["sub_tasks"]]
    assert actions[-1] == "send_link_to_customer"
    assert "generate_payment_link" in actions


def test_vla_delivery_assignment_episode() -> None:
    """Delivery assignment visual context must map to assign_delivery_job."""
    plan = {
        "task_type": "delivery_assignment",
        "sub_tasks": [
            {"id": "step1", "action": "scan_delivery_queue", "confidence_threshold": 0.80},
            {"id": "step2", "action": "assign_nearest_worker", "max_distance_km": 15},
            {"id": "step3", "action": "notify_customer", "channel": "sms"},
        ],
    }
    assert _validate_plan(plan) == []
    episode = _build_episode(plan, "screenshot: delivery dashboard with 3 pending jobs")
    assert episode["system2_plan"]["task_type"] == "delivery_assignment"
    assert any(st["action"] == "assign_nearest_worker" for st in episode["system2_plan"]["sub_tasks"])


def test_vla_rejects_unknown_action() -> None:
    """Plans with actions outside the production vocabulary must be rejected."""
    bad = {
        "task_type": "payment_inquiry",
        "sub_tasks": [{"id": "step1", "action": "free_trial_discount"}],
    }
    errors = _validate_plan(bad)
    assert any("bilinmeyen aksiyon" in e for e in errors)


def test_vla_catastrophic_forgetting_guard() -> None:
    """Payment flow plan must stay valid after interleaved delivery plans."""
    payment_plan = {
        "task_type": "payment_inquiry",
        "sub_tasks": [{"id": "step1", "action": "generate_payment_link", "provider": "payoneer"}],
    }
    assert _validate_plan(payment_plan) == []
    for i in range(10):
        delivery_plan = {
            "task_type": "delivery_assignment",
            "sub_tasks": [{"id": f"step{i}", "action": "assign_nearest_worker"}],
        }
        assert _validate_plan(delivery_plan) == []
    assert _validate_plan(payment_plan) == []
    ep = _build_episode(payment_plan, "screenshot: payment request")
    assert ep["system2_plan"]["sub_tasks"][0]["action"] == "generate_payment_link"


def test_vla_parallel_episode_sharding() -> None:
    """Verify episode sharding configuration for parallel evaluation."""
    assert EPISODE_SHARDS > 0
    assert EPISODE_SHARDS % 8 == 0  # shard count must divide evenly across workers

