"""Nirvana CLI — one entrypoint for all 9 lanes.

    python -m nirvana.runner <module_name> [--no-notify] [--chat-id N]

GitHub Actions and the Oracle systemd units both call this; the module's host
assignment lives in nirvana/nirvana.yaml.
"""
from __future__ import annotations

import argparse
import json
import sys

from nirvana.registry import MODULES, module

RUNNERS = {
    "discovery_agent": "nirvana.discovery_agent",
    "enrichment_agent": "nirvana.enrichment_agent",
    "audit_verifier_agent": "nirvana.audit_verifier_agent",
    "strategy_pivot_agent": "nirvana.strategy_pivot_agent",
    "objection_handler_agent": "nirvana.objection_handler_agent",
    "onboarding_agent": "nirvana.onboarding_agent",
    "delivery_runner": "nirvana.delivery_runner",
    "retention_agent": "nirvana.retention_agent",
    "watchdog_quota_agent": "nirvana.watchdog_quota_agent",
    "linkedin_router": "nirvana.linkedin_router",
    "meta_orchestrator": "nirvana.meta_orchestrator",
    "micro_audit_proof_agent": "nirvana.micro_audit_proof",
    "retainer_report_agent": "nirvana.retainer_report_agent",
    "contract_pack": "nirvana.contract_pack",
    "stealth_former": "nirvana.stealth_former",
    "message_optimizer": "nirvana.message_optimizer",
    "github_orchestrator": "nirvana.github_orchestrator",
    "email_infra_audit": "nirvana.email_infra_audit",
    "tech_stack_detector": "nirvana.tech_stack_detector",
    "service_readiness": "nirvana.service_readiness",
    "multi_service_runner": "nirvana.multi_service_runner",
    "delivery_worker": "nirvana.delivery_worker",
    "free_captcha_solver": "nirvana.free_captcha_solver",
    "free_captcha_worker": "nirvana.free_captcha_worker",
    "forget_guard": "nirvana.forget_guard",
    "proof_card": "nirvana.proof_card",
    "financial_loss_engine": "nirvana.financial_loss_engine",
    "financial_shock_card": "nirvana.financial_shock_card",
    "hash_tokenizer": "nirvana.hash_tokenizer",
    "queue_fuel_guard": "nirvana.queue_fuel_guard",
    "anti_spam_cadence": "nirvana.anti_spam_cadence",
    "interaction_tracker": "nirvana.interaction_tracker",
    "tactic_router": "nirvana.tactic_router",
    "slot_gate": "nirvana.slot_gate",
    "update_architecture": "nirvana.update_architecture",
    "data_sync": "nirvana.data_sync",
    "knowledge_updater": "nirvana.knowledge_updater",
    "supply_guard": "nirvana.supply_guard",
    "keepalive_guard": "nirvana.keepalive_guard",
    "idle_guard": "nirvana.idle_guard",
    "anti_idle_guardian": "nirvana.anti_idle_guardian",
    "local_fuel": "nirvana.local_fuel",
    "job_watchdog": "nirvana.job_watchdog",
    "sentinel": "nirvana.sentinel",
    "quality_audit": "nirvana.quality_audit",
}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nirvana.runner")
    parser.add_argument("module", nargs="?", help="module name from nirvana.yaml")
    parser.add_argument("--list", action="store_true", help="list registered modules")
    parser.add_argument("--no-notify", action="store_true")
    parser.add_argument("--chat-id", type=int, default=None)
    parser.add_argument("--self-test", action="store_true", help="micro_audit_proof: local-fixture dogrulama")
    parser.add_argument("--live-stats", action="store_true", help="stealth_former: canlı log özeti (log + sıcak dönüş)")
    args = parser.parse_args(argv)

    if args.list or not args.module:
        for name, meta in MODULES().items():
            print(f"{meta['letter']}  {name:26s} [{meta['host']:6s}] {meta['schedule']:12s} {meta['entrypoint']}")
        return 0

    if args.module not in RUNNERS:
        parser.error(f"unknown module {args.module!r}")
    module(args.module)  # validates registry entry exists
    import importlib
    runner = importlib.import_module(RUNNERS[args.module])

    # Only the Oracle-side lanes take notify flags; heavy GitHub lanes are pure.
    if args.module == "onboarding_agent":
        kwargs: dict = {"chat_id": args.chat_id}
    elif args.module in {"delivery_runner", "retention_agent"}:
        kwargs = {"notify": not args.no_notify}
    elif args.module == "watchdog_quota_agent":
        kwargs = {"dry_run": args.no_notify}  # watchdog hiçbir koşulda Telegram'a bildirim atmaz
    elif args.module == "idle_guard":
        # idle_guard de Telegram'a bildirim atmaz (10 dakikada bir gürültü olurdu).
        kwargs = {"dry_run": args.no_notify}
    elif args.module == "anti_idle_guardian":
        # anti_idle_guardian da Telegram'a bildirim atmaz (3 dakikada bir gürültü olurdu).
        kwargs = {"dry_run": args.no_notify}
    elif args.module == "local_fuel":
        # --self-test: ağ ve DB yazımı olmadan kuru çalışma (canlı besleme için
        # bayraksız çağrılır: systemd nirvana-fuel.timer).
        kwargs = {"dry_run": bool(getattr(args, "self_test", False))}
    elif args.module == "job_watchdog":
        # --no-notify: saf rapor (restart/bildirim yok) — kurulum doğrulaması.
        # Bayraksız: iş seviyesi onarım açık (systemd nirvana-jobwatch.timer).
        kwargs = {"notify": not args.no_notify, "dry_run": bool(args.no_notify)}
    elif args.module == "sentinel":
        # Master Sentinel: 30 sn üst akıl turu (systemd nirvana-sentinel.timer).
        # --no-notify: saf rapor (onarım/bildirim yok) — kurulum doğrulaması.
        kwargs = {"dry_run": bool(args.no_notify)}
    elif args.module == "quality_audit":
        # Akıllı Kalite ve Denetim Motoru: 13 satır (5 dk tur, systemd timer).
        # --no-notify: saf rapor (onarım/bildirim yok) — kurulum doğrulaması.
        kwargs = {"dry_run": bool(args.no_notify)}
    elif args.module == "keepalive_guard":
        # --self-test ile yerel doğrulama: hiçbir API çağrısı yapmadan karar raporlar.
        kwargs = {"dry_run": bool(getattr(args, "self_test", False) or args.no_notify)}
    elif args.module == "linkedin_router":
        kwargs = {"notify": not args.no_notify}
    elif args.module == "meta_orchestrator":
        kwargs = {"notify": not args.no_notify}
    elif args.module == "micro_audit_proof_agent":
        kwargs = {"run_self_test": getattr(args, "self_test", False)}
    elif args.module == "retainer_report_agent":
        kwargs = {"notify": not args.no_notify}
    elif args.module == "contract_pack":
        kwargs = {}
    elif args.module == "stealth_former":
        if getattr(args, "live_stats", False):
            result = runner.live_stats()
            print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
            return 0
        kwargs = {}
    elif args.module == "message_optimizer":
        kwargs = {}
    elif args.module == "github_orchestrator":
        kwargs = {}
    elif args.module == "email_infra_audit":
        kwargs = {}
    elif args.module == "tech_stack_detector":
        kwargs = {}
    elif args.module == "service_readiness":
        kwargs = {}
    elif args.module == "multi_service_runner":
        kwargs = {}
    elif args.module == "delivery_worker":
        kwargs = {"notify": not args.no_notify}
    elif args.module == "free_captcha_solver":
        kwargs = {}
    elif args.module == "free_captcha_worker":
        kwargs = {}
    elif args.module == "forget_guard":
        kwargs = {}
    elif args.module == "proof_card":
        kwargs = {}
    elif args.module in {"financial_loss_engine", "hash_tokenizer",
                         "queue_fuel_guard", "anti_spam_cadence",
                         "interaction_tracker", "tactic_router", "slot_gate",
                         "update_architecture", "data_sync",
                         "knowledge_updater", "supply_guard"}:
        kwargs = {}
    else:
        kwargs = {}
    result = runner.run_batch(**kwargs)
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
