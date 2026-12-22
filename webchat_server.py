"""Nirvana Web Live Chat Engine - Oracle Always Free ($0) musteri hatti.
Telegram musteriye KAPALI; sadece pasif admin bildirimi. $0, tek surec.
Calistir: uvicorn webchat_server:app --host 127.0.0.1 --port 8765
"""
from __future__ import annotations
import asyncio, hashlib, json, logging, os, re, time, uuid
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs
try:  # annotation, _lazy_app icinde de gorunur olsun (modul globals)
    from fastapi import Request  # type: ignore
except Exception:  # pragma: no cover - fastapi yoksa sunucu zaten acilmaz
    Request = Any  # type: ignore
logger = logging.getLogger("webchat")
try:
    import config  # type: ignore
    ROOT = Path(str(config.ROOT))
except Exception:
    config = None  # type: ignore
    ROOT = Path(__file__).resolve().parent
STATE_DIR = ROOT / "nirvana" / "state"
SESSIONS_PATH = STATE_DIR / "webchat_sessions.json"
VOICE_DIR = STATE_DIR / "voice"
TEMPLATES_DIR = ROOT / "templates"
WEBCHAT_PORT = int(os.getenv("WEBCHAT_PORT", "8765") or 8765)
WEBCHAT_PUBLIC_URL = os.getenv("WEBCHAT_PUBLIC_URL", "").strip().rstrip("/")
WEBCHAT_BIND = os.getenv("WEBCHAT_BIND_HOST", "127.0.0.1").strip() or "127.0.0.1"
N_WORKERS = 3
MAX_HISTORY = 12
VOICE_MAX_FILES = 60
VOICE_TIMEOUT_S = 22.0

# --- OpenTelemetry instrumentation hook ---
try:
    from otel.instrumentation import init_telemetry, instrument_fastapi, instrument_requests
    _OTEL_AVAILABLE = True
except Exception:  # pragma: no cover - otel optional
    _OTEL_AVAILABLE = False

def _init_otel() -> None:
    if _OTEL_AVAILABLE:
        init_telemetry(service_name="webchat-server")
        instrument_requests()

DRIP_STEPS = (("drip_15m", 15*60), ("drip_2h", 2*3600), ("drip_24h", 24*3600))
DRIP_TOLERANCE = {"drip_15m": 150.0, "drip_2h": 900.0, "drip_24h": 2400.0}
_BUDGET_RE = re.compile(r"(\u20ac|\$|\u00a3|eur[oa]?|usd|dolar|tl|b\u00fct\u00e7e|butce|budget|fiyat|\u00fccret|ucret|\b\d[\d.\s]{2,}\b|\b\d+\s*[kKmM]\b)", re.I)
_HIGH_INTENT_RE = re.compile(r"(sat\u0131n al|satin al|ba\u015flayal\u0131m|baslayal|kabul|onayl|\u00f6deme|odeme|anla\u015ft\u0131k|anlastik|fatura|teklif|demo|toplant\u0131|toplanti|\bbuy\b|\bpay\b|ready to (buy|start|pay)|let'?s (start|proceed)|go ahead|send (the )?(payment|invoice|link)|approve|hire you|start the (pilot|retainer))", re.I)
_VIP_BUDGET_RE = re.compile(r"(\u20ac|\$|\u00a3|\b\d\s?000\b|\b[5-9]\d{3}\b|\b\d{2}\s?k\b)", re.I)
_TR_HINT_RE = re.compile(r"[\u00e7\u011f\u0131\u00f6\u015f\u00fc\u00c7\u011e\u0130\u00d6\u015e\u00dc]")  # re.I YOK (case-folding bugi)
_BUY_RE = re.compile(r"sat\u0131n\s*al|ba\u015flayabilir|baslayabilir|haydi\s+ba\u015fla|hadi\s+ba\u015fla|anla\u015ft\u0131k|anlastik|\u00f6deme\s*link|odeme\s*link|kabul\s+ediyoruz|onayl[il]yor|ready\s+to\s+(buy|start|pay)|i\s+want\s+to\s+(buy|start|proceed)|proceed\s+to\s+pay|send\s+(the\s+)?(invoice|payment|link)|let'?s\s+(proceed|start)|go\s+ahead|hire\s+you\b", re.I)
_NEG_BUY_RE = re.compile(r"\b(not|no|never|don't|do not|can't|cannot|won't|if|whether|haven't)\b|hay\u0131r|hayir|istemiyorum|de\u011fil|degil|hen\u00fcz|henuz|\?", re.I)
def wants_to_buy(text: str) -> bool:
    c = (text or "").strip()
    return bool(_BUY_RE.search(c) and not _NEG_BUY_RE.search(c))
def detect_lang(text: str) -> str:
    try:
        from nirvana import language_auditor as la  # type: ignore
        code = la.detect_locale(f"<html><body>{text}</body></html>", fallback="")
        if code in ("tr","en","de","fr","es","it","pt","nl"): return code
    except Exception: pass
    b = f" {text or ''} "
    if _TR_HINT_RE.search(b): return "tr"
    if re.search(r"\b(der|die|das|und|kontakt)\b", b, re.I): return "de"
    if re.search(r"\b(bonjour|merci|contactez)\b", b, re.I): return "fr"
    if re.search(r"\b(hola|gracias|contacto)\b", b, re.I): return "es"
    return "en"
def score_lead(text: str) -> dict[str, Any]:
    t = text or ""; s = 20; sig: list[str] = []
    if _HIGH_INTENT_RE.search(t): s += 40; sig.append("intent:high")
    elif re.search(r"(fiyat|price|how much|ne kadar|bilgi|info|nas\u0131l|nasil|how)", t, re.I): s += 15; sig.append("intent:mid")
    else: sig.append("intent:low")
    if _VIP_BUDGET_RE.search(t): s += 25; sig.append("budget:vip")
    elif _BUDGET_RE.search(t): s += 10; sig.append("budget:mentioned")
    if wants_to_buy(t): s += 10; sig.append("buy:explicit")
    s = max(0, min(100, s))
    tone = "vip_close" if s >= 70 else ("educate" if s < 40 else "consult")
    return {"score": s, "tone": tone, "signals": sig}
# __PART2__ prompts
def build_system_prompt(*, name="", lang="tr", score=None, brief="", history=None):
    score = score or {"tone": "educate"}
    rag = ""
    try:
        import knowledge  # type: ignore
        rag = knowledge.assistant_context(limit=10)
    except Exception: rag = "Hizmet: e-ticaret/CRM/ERP entegrasyonu, odeme webhook onarimi."
    tac = ""
    try:
        from nirvana import conversion_maximizer as cm  # type: ignore
        last = ""
        for m in reversed(history or []):
            if m.get("role") == "user": last = str(m.get("content") or ""); break
        tac = cm.close_block(user_text=last, brief=brief or None, chat_id=None)
    except Exception: tac = ""
    who = (name or "misafir").strip()[:40] or "misafir"
    if (lang or "tr") == "tr":
        tone = score.get("tone")
        rule = "VIP KAPANIS: tek net CTA, kayip cercevesi, sozlesme+odeme zincirine kapat." if tone == "vip_close" else ("EGITICI TON: once ogret, kanit ver, tek kapsam sorusuyla bitir; odeme acma." if tone == "educate" else "DANISMAN TON: kisa teshis + kanit + tek sonraki adim.")
        return (f"Sen DevSolve Teknik Ekip satis muhendisisin. Musteri: {who}. Dil: Turkce. {rule}\nKESIN: ucretsiz deneme/indirim ASLA; uydurma metrik yok; tek CTA; kendini bot/yapay zeka diye tanitma; STOPa saygi.\n[DIS KAYNAK/RAG]\n{rag}\n{tac}\n[FORM]\n{(brief or '-')[:800]}")
    rule_en = "VIP CLOSE: one CTA, loss framing, close to contract+payment." if score.get("tone") == "vip_close" else ("EDUCATOR: teach first, evidence, one scoping question." if score.get("tone") == "educate" else "CONSULTANT: diagnosis + evidence + one next step.")
    return (f"You are DevSolve senior sales engineer. Customer: {who}. English. {rule_en}\nHARD: never free trial/discount; no invented metrics; single CTA; honor STOP.\n[RAG]\n{rag}\n{tac}\n[FORM]\n{(brief or '-')[:800]}")
def audit_reply(text, *, lang="tr"):
    try:
        from nirvana import language_auditor as la  # type: ignore
        fixed, _ = la.audit(text or "", turkish=(lang == "tr"), limit=1200)
        return fixed
    except Exception:
        out = re.sub(r"https?://\S+", "", text or "").strip()
        return (re.sub(r"[ \t]{2,}", " ", out)[:1200] if out else ("Anladim, detaylandirayim." if lang == "tr" else "Understood."))
def fallback_reply(*, lang="tr", tone="consult", name=""):
    who = (name or "").strip().split()[0][:24] if (name or "").strip() else ""
    pre = (who + " " if who else "")
    if lang == "tr":
        if tone == "vip_close": return f"{pre}netlestireyim: kopuklugu tek teslimat + izleme ile kapatiyoruz. Uygunsa 'baslayalim' yazin, sozlesme+odeme adimini acayim."
        if tone == "educate": return f"{pre}sorun genelde kaynak-webhook/API-hedef zincirinde kopuyor; once olcum, sonra tek akista onarim. Hangi platformdasiniz?"
        return f"{pre}anladim: hangi platform ve odeme adimi? Tek cumle yazin, olcum planini cikaralim."
    if tone == "vip_close": return f"{pre}to be concrete: one deliverable + monitoring. Write 'let us start' and I open contract+payment."
    if tone == "educate": return "Break is usually source-webhook/API-destination; we measure first. Which platform?"
    return "Understood - which platform and payment step? One line please."
def drip_text(step, *, lang="tr", name=""):
    # BOŞ/BOŞLUKLU isimde .split()[0] -> IndexError atiyordu; bu tek satir
    # _drip_loop'unun TUM oturumlari turunu kesiyordu (biri isimsiz olunca
    # baska musterilerin drip mesaji da gitmiyordu).
    parts = (name or "").strip().split()
    who = parts[0][:24] if parts else ""
    hi = (who + ", " if who else "")
    if lang == "tr":
        return {"drip_15m": f"{hi}taslak burada - tek satir yazin, olcum planini cikaralim.", "drip_2h": f"{hi}kisa hatirlatma: kopukluk her hafta buyur; kapsami bugun netlestirelim mi?", "drip_24h": f"{hi}dunku bulgu gecerli - pilot slot icin bugun bir satir yeterli; degilse STOP."}.get(step, f"{hi}buradayim.")
    return {"drip_15m": f"{hi}still here - one line and I outline the plan.", "drip_2h": f"{hi}nudge: gap compounds weekly; scope today?", "drip_24h": f"{hi}finding stands - one line for pilot slot; STOP if not."}.get(step, f"{hi}here.")
# __PART3__ store
import threading as _th
_store_lock = _th.Lock(); _sessions: dict[str, dict[str, Any]] = {}; _loaded = False
def _load_disk():
    try:
        if SESSIONS_PATH.exists():
            d = json.loads(SESSIONS_PATH.read_text(encoding="utf-8"))
            if isinstance(d, dict): return d
    except Exception: logger.warning("webchat sessions unreadable - RAM ile devam")
    return {}
def _save_disk(data):
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = SESSIONS_PATH.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        tmp.replace(SESSIONS_PATH)
    except Exception: logger.warning("webchat sessions yazilamadi", exc_info=True)
def _ensure_loaded():
    global _loaded
    if _loaded: return
    with _store_lock:
        if _loaded: return
        for sid, row in _load_disk().items():
            if isinstance(row, dict): _sessions[str(sid)] = row
        _loaded = True
def get_session(sid):
    _ensure_loaded()
    with _store_lock:
        r = _sessions.get(str(sid))
        return json.loads(json.dumps(r, ensure_ascii=False)) if isinstance(r, dict) else None
def put_session(sid, **fields):
    _ensure_loaded()
    with _store_lock:
        row = dict(_sessions.get(str(sid)) or {}); row.update(fields); row["sid"] = str(sid)
        row.setdefault("created_at", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        _sessions[str(sid)] = row; _save_disk(_sessions)
        return json.loads(json.dumps(row, ensure_ascii=False))
def worker_for(sid):
    return f"w{(int(hashlib.md5(str(sid).encode()).hexdigest(), 16) % N_WORKERS) + 1}"
def create_session(*, name="", lang="tr", brief="", form=None, worker=""):
    sid = uuid.uuid4().hex[:16]
    return put_session(sid, name=(name or "")[:48], lang=(lang or "tr")[:8] or "tr", brief=(brief or "")[:2000], form=form or {}, worker=worker or worker_for(sid), history=[], inbox=[], drips_sent=[], score=20, tone="educate", last_at=time.time(), vip_notified=False, payment_notified=False)
def append_history(sid, role, content):
    _ensure_loaded()
    with _store_lock:
        row = dict(_sessions.get(str(sid)) or {}); h = list(row.get("history") or [])
        h.append({"role": role, "content": (content or "")[:1200]}); row["history"] = h[-MAX_HISTORY:]; row["last_at"] = time.time()
        _sessions[str(sid)] = row; _save_disk(_sessions)
def push_inbox(sid, text, *, kind="drip"):
    _ensure_loaded()
    with _store_lock:
        row = dict(_sessions.get(str(sid)) or {}); ib = list(row.get("inbox") or [])
        ib.append({"ts": time.time(), "kind": kind, "text": (text or "")[:1200]}); row["inbox"] = ib[-20:]
        _sessions[str(sid)] = row; _save_disk(_sessions)
def pop_inbox(sid):
    _ensure_loaded()
    with _store_lock:
        row = dict(_sessions.get(str(sid)) or {}); items = list(row.get("inbox") or []); row["inbox"] = []
        _sessions[str(sid)] = row; _save_disk(_sessions); return items
def mark_drip(sid, step):
    _ensure_loaded()
    with _store_lock:
        row = dict(_sessions.get(str(sid)) or {}); s = list(row.get("drips_sent") or [])
        if step not in s: s.append(step)
        row["drips_sent"] = s; _sessions[str(sid)] = row; _save_disk(_sessions)
def all_sessions():
    _ensure_loaded()
    with _store_lock: return [dict(v) for v in _sessions.values()]
# __PART4__ admin+brain+voice
def _admin_chat_id():
    try:
        raw = os.getenv("TELEGRAM_OWNER_CHAT_ID", "") or os.getenv("TELEGRAM_ADMIN_ID", "") if config is None else (str(getattr(config, "TELEGRAM_OWNER_CHAT_ID", "") or "") or str(getattr(config, "TELEGRAM_ADMIN_ID", "") or ""))
        raw = str(raw).strip()
        return int(raw) if raw.lstrip("-").isdigit() else None
    except Exception: return None
def notify_admin(text, *, high_priority=False):
    target = _admin_chat_id()
    if not target: return False
    body = text if text.startswith("[DevSolve") else f"[DevSolve Ops]\n{text}"
    try:
        import flood_guard  # type: ignore
        if not flood_guard.sync_acquire(int(target)): raise RuntimeError("flood")
    except Exception as exc:
        try:
            import task_queue  # type: ignore
            task_queue.enqueue("telegram_notify", {"chat_id": int(target), "text": body, "high_priority": bool(high_priority), "critical": True}, max_attempts=8, delay_s=60)
        except Exception: pass
        logger.warning("admin notify flood - kuyruk: %s", exc); return False
    try:
        import owner_notify  # type: ignore
        if owner_notify.send(body, chat_id=int(target), high_priority=high_priority): return True
        raise RuntimeError("send False")
    except Exception as exc:
        try:
            import task_queue  # type: ignore
            task_queue.enqueue("telegram_notify", {"chat_id": int(target), "text": body, "high_priority": bool(high_priority), "critical": True}, max_attempts=8, delay_s=60)
        except Exception: pass
        logger.warning("admin notify fail - kuyruk: %s", exc); return False
_ollama_sem = None
def _sem():
    global _ollama_sem
    if _ollama_sem is None:
        # Ampere A1 4 vCPU: varsayilan 1 eszamanli LLM (guvenli). Yogunluk artarsa
        # WEBCHAT_LLM_CONCURRENCY ile kod degisikligi olmadan yukseltilir (max 4).
        try: n = max(1, min(4, int(os.getenv("WEBCHAT_LLM_CONCURRENCY", "1") or 1)))
        except Exception: n = 1
        _ollama_sem = asyncio.Semaphore(n)
    return _ollama_sem
async def _brain_reply(session, user_text):
    sid = str(session.get("sid") or ""); name = str(session.get("name") or "")
    lang = str(session.get("lang") or detect_lang(user_text or ""))
    if not session.get("lang"):
        try: put_session(sid, lang=lang)
        except Exception: pass
    # --- B2B Whitelabel: suphe -> canli demo; ajans niyeti -> agency hatti ----
    try:
        from core import proof_demo as _pd
        _site = _pd.extract_site(user_text or "")
        if _site:
            try:
                _scan = await _pd.alive_scan_snippet(user_text or "")
            except Exception:
                _scan = ""
            if _scan:
                _scored_site = score_lead(user_text or "")
                try:
                    from core import margin_proof as _mp
                    # Ölçülen gerçek HTTP ms değerini canlı tarama çıktısından al;
                    # ölçüm yoksa kayıp satırı hiç eklenmez (uydurma metrik yok).
                    _ms_match = re.search(r"(\d+)\s*ms", _scan or "")
                    _measured_ms = int(_ms_match.group(1)) if _ms_match else 0
                    if _measured_ms > 0:
                        _scan = _scan + " || " + _mp.margin_line(
                            {"dom_ms": _measured_ms, "bad_reqs": [], "slow_res": []}, lang=lang)
                except Exception:
                    pass
                return audit_reply(_scan, lang=lang), _scored_site
        if _pd.is_skeptic(user_text or ""):
            _scored_sk = score_lead(user_text or "")
            return audit_reply(_pd.demo_reply(lang), lang=lang), _scored_sk
    except Exception:
        logger.debug("proof_demo atlandi", exc_info=True)
    try:
        from core import agency_state as _ag
        from core import llm_router as _agr
        _pay = ""
        try: _pay = str(_agr.default_payment_link() or "")
        except Exception: _pay = ""
        _nst, _ndata, _changed = _ag.next_state(session or {}, user_text or "", default_payment_link=_pay)
        if _pay and not str(_ndata.get("payment_checkout_link") or "").strip():
            _ndata["payment_checkout_link"] = _pay
        if _nst != _ag.get_state(session) or _changed:
            try: put_session(sid, partner_state=_nst, partner_data=_ndata)
            except Exception: pass
            try: session["partner_state"] = _nst; session["partner_data"] = _ndata
            except Exception: pass
        if _nst in (_ag.QUALIFIED, _ag.PARTNER_ONBOARDED):
            _hist = list(session.get("history") or []) + [{"role": "user", "content": (user_text or "")[:1200]}]
            try:
                _routed = await _agr.aroute_agency(_hist[-MAX_HISTORY:], session=session, temperature=0.6, max_tokens=240, lang=lang)
                _atext = str((_routed or {}).get("text") or "").strip()
            except Exception:
                _atext = ""
            if _atext:
                if _nst == _ag.PARTNER_ONBOARDED and not (session or {}).get("partner_notified"):
                    try: put_session(sid, partner_notified=True, partner_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
                    except Exception: pass
                    try:
                        import pipeline_loader as _pl
                        _payload = {"sid": sid, "agency_name": str(_ndata.get("agency_name") or ""), "contact_info": str(_ndata.get("contact_info") or ""), "payment_checkout_link": str(_ndata.get("payment_checkout_link") or _pay or ""), "monthly_profit_eur": int((session.get("demo_context") or {}).get("headline_eur") or 0) if isinstance(session.get("demo_context"), dict) else 0}
                        try: _pl.emit_sync("partner_onboarded", _payload)
                        except Exception:
                            try:
                                import asyncio as _aio
                                _aio.get_event_loop().create_task(_pl.emit("partner_onboarded", _payload))
                            except Exception: pass
                    except Exception: pass
                    try:
                        from services import notifier as _nt
                        import asyncio as _aio2
                        _prof_eur = ""
                        try:
                            _d0 = session.get("demo_context") if isinstance(session, dict) else None
                            if isinstance(_d0, dict): _prof_eur = str(_d0.get("headline_eur") or "")
                        except Exception: _prof_eur = ""
                        try: _aio2.get_event_loop().create_task(_nt.notify_partner_onboarded(str(_ndata.get("agency_name") or ""), str(_ndata.get("contact_info") or ""), str(_ndata.get("payment_checkout_link") or _pay or ""), profit_eur=_prof_eur))
                        except Exception: pass
                    except Exception: pass
                _scored_ag = score_lead(user_text or "")
                _final_ag = audit_reply(_atext, lang=lang)
                # BÖLÜM 4 zirhi: en gec 2. ajans mesajinda net kapanis + Payoneer
                # linki KOD tarafinda garanti edilir (LLM uretmezse de akar; audit
                # URL'leri kesebilecegi icin link audit SONRASI eklenir).
                try:
                    _ctx2 = session.get("demo_context") if isinstance(session, dict) else None
                    if isinstance(_ctx2, dict) and _ctx2.get("headline_eur") and _pay:
                        _cnt = int(session.get("agency_msg_count") or 0) + 1
                        try: put_session(sid, agency_msg_count=_cnt)
                        except Exception: pass
                        if _cnt >= 2 and _pay not in _final_ag:
                            _final_ag = (f"{_final_ag}\n\nAylik net karinizi hemen artirmaya baslamak ve "
                                         f"Whitelabel altyapi lisansinizi (5.000 EUR) aninda aktif etmek icin "
                                         f"guvenli Payoneer odeme adimini tamamlayin: {_pay}")
                except Exception:
                    pass
                # ORTAK ODEME KAPISI: ajans hattinda da odeme niyeti olan
                # mesajda link deterministik eklenir (2. mesaj kuralindan
                # bagimsiz — musteri ilk "odeme/link" sorusunda gorur).
                _final_ag = _ensure_payment_link(_final_ag, user_text,
                                                session=session, lang=lang)
                _final_ag = _ensure_trust_tail(_final_ag, user_text, lang=lang)
                return _final_ag, _scored_ag
    except Exception:
        logger.debug("agency hatti atlandi", exc_info=True)
    history = list(session.get("history") or []) + [{"role": "user", "content": (user_text or "")[:1200]}]
    history = history[-MAX_HISTORY:]
    scored = score_lead(user_text or "")
    system = build_system_prompt(name=name, lang=lang, score=scored, brief=str(session.get("brief") or ""),
                                 history=history, profile_key=str(session.get("profile_key") or ""),
                                 source=str(session.get("source") or ""))
    msgs = [{"role": "system", "content": system}] + history
    reply = ""
    try:
        # Dusuk-gecikme hatti (core/llm_router): cache -> hizli model -> ana
        # model -> fallback. Basarisizsa asagidaki klasik yola dusulur.
        try:
            from core import llm_router as _router  # type: ignore
            routed = await _router.aroute(msgs, temperature=0.6, max_tokens=96, lang=lang)
            reply = str((routed or {}).get("text") or "").strip()
        except Exception as _re:
            logger.debug("llm_router atlandi: %s", _re)
            reply = ""
        def _call() -> str:
            """HIZLI MODEL (qwen2.5:3b) — 4 vCPU'da kisa yanit hedefi.

            chat_webchat hizli modeli secer; model diskte yoksa/duserse ana
            modele KENDI icinde duser. Imza degisirse chat()'e guvenli gecis.
            """
            import ollama_client as _oc  # type: ignore
            fn = getattr(_oc, "chat_webchat", None)
            if callable(fn):
                out = fn(msgs, temperature=0.6, max_tokens=96, timeout=60.0)
                if isinstance(out, tuple):
                    out = out[0] if out else ""
                return str(out or "")
            return str(_oc.chat(msgs, temperature=0.6, max_tokens=280) or "")
        async with _sem():
            reply = await asyncio.wait_for(asyncio.to_thread(_call), timeout=95.0)
            reply = str(reply or "").strip()
    except Exception as exc: logger.warning("ollama down (sid=%s): %s - yedek", sid, exc); reply = ""
    if not reply: reply = fallback_reply(lang=lang, tone=str(scored.get("tone") or "educate"), name=name)
    reply = audit_reply(reply, lang=lang)
    reply = _ensure_trust_tail(reply, user_text, lang=lang)
    # --- ODEME KAPISI (tek kaynak): odeme niyeti olan her mesajda Payoneer
    # linki deterministik olarak eklenir. Daha once bu yalnizca worker
    # loop'unda oluyordu; demo-ask ve dogrudan _brain_reply cagrilari linki
    # KAÇIRIYORDU (musteri odeme adimini gormeden kapanis yapamiyordu).
    reply = _ensure_payment_link(reply, user_text, session=session, lang=lang)
    return reply, scored
def _ensure_trust_tail(reply: str, user_text: str, *, lang: str = "tr") -> str:
    """Guven sorusu/eksikliginde NDA+SLA+Fatura+SHA guvence satirini deterministik ekle."""
    try:
        low_q = (user_text or "").lower()
        low_r = (reply or "").lower()
        asks = any(k in low_q for k in ("sla", "nda", "fatura", "invoice", "sozlesme", "sözleşme",
                                        "garanti", "kanit", "kanıt", "sha", "guvence", "güvence",
                                        "contract", "trust", "guven", "güven"))
        has_all = all(k in low_r for k in ("nda", "sla")) and ("fatura" in low_r or "invoice" in low_r)
        if not asks or has_all:
            return reply
        tail = ("\n\nKurumsal güvence: önceden imzalı NDA (gizlilik), 24 saatte başlayan SLA, "
                "5.000 EUR resmi B2B fatura ve teknik kanıt için SHA-256 özeti sözleşme paketinde yer alır."
                if lang == "tr" else
                "\n\nCorporate assurance: pre-signed NDA, SLA starting within 24h, "
                "5,000 EUR B2B invoice, and a SHA-256 technical evidence digest in the contract pack.")
        return (reply or "").rstrip() + tail
    except Exception:
        return reply
def _ensure_payment_link(reply: str, user_text: str, *, session=None, lang: str = "tr") -> str:
    """Odeme niyeti varsa Payoneer linkini bir kez ve dogru sekilde ekler.

    Kurallar:
      - Sadece GERCEK odeme niyeti (buy / link_req / fiyat sorusu) varsa.
      - Ayni link birden fazla kez eklenmez (tekrar yok).
      - Link bos/yer tutucu ise eklenmez (musteriye sahte link gitmez).
    """
    out = str(reply or "")
    try:
        st = payment_stage(user_text or "")
    except Exception:
        st = {}
    if not (isinstance(st, dict) and (st.get("buy") or st.get("link_req")
                                      or st.get("stage") in ("buy", "link_req"))):
        return out
    link = ""
    try:
        from nirvana import payment as _pm  # type: ignore
        link = str(_pm.payment_link() or "").strip()
    except Exception:
        link = ""
    if not link or "payoneer" not in link.lower():
        return out
    if link in out:
        return out
    if lang == "en":
        tail = ("\n\nSecure payment step (Payoneer, 5,000 EUR): " + link)
    else:
        tail = ("\n\nGuvenli odeme adimi (Payoneer, 5.000 EUR): " + link)
    return out.rstrip() + tail
def _voice_path(sid): return VOICE_DIR / f"{re.sub(r'[^A-Za-z0-9_-]', '', str(sid))[:32]}.mp3"
def _guarded_reply(text) -> dict:
    """Musteriye giden HER agent metni buradan gecer (zero-notice zirhi).

    JSON hata govdesi, '[object Object]' ve HTTP 404/500 metni suzulur.
    Bozuk yanit bos doner -> cagiran mesaji ATLAR; musteriye hicbir hata
    veya kesinti metni gosterilmez.

    ASLA YUKSELMEZ: modul/paket eksik olsa bile (deploy paketinde core/api
    bulunmasa) ic ice try/except yuzunden akis kirilmaz; son savunma olarak
    satir-ici yerel denetim calisir.
    """
    def _local(t) -> dict:
        # Paket disi son savunma hatti (saf Python, dis bagimlilik yok).
        if t is None or isinstance(t, (dict, list)):
            return {"text": "", "degraded": True}
        s = str(t).strip()
        if not s or "[object " in s or (s[:1] in "{[" and s[-1:] in "}]"):
            return {"text": "", "degraded": True}
        if len(s) <= 60 and re.match(r"^(?:HTTP\s+)?(?:404|429|500|502|503|504)\b", s, re.I):
            return {"text": "", "degraded": True}
        return {"text": s, "degraded": False}
    try:
        from api import chat_handler as _ch  # type: ignore
        return _ch.guard_reply(text)
    except Exception:
        try:
            from core.llm_router import sanitize_reply as _san
            s, ok = _san(text)
            return {"text": s if ok else "", "degraded": not ok}
        except Exception:
            return _local(text)
async def ensure_voice(sid, text, *, lang="tr"):
    snippet = (text or "").strip()
    if not snippet: return None
    try: import edge_tts  # type: ignore
    except Exception: return None
    voice = "tr-TR-EmelNeural" if (lang or "tr") == "tr" else "en-US-AriaNeural"
    VOICE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        files = sorted(VOICE_DIR.glob("*.mp3"), key=lambda p: p.stat().st_mtime)
        while len(files) >= VOICE_MAX_FILES and files:
            try: files.pop(0).unlink()
            except OSError: break
    except Exception: pass
    path = _voice_path(sid)
    def _synth():
        async def _run():
            import edge_tts as _e  # type: ignore
            await _e.Communicate(snippet[:600], voice).save(str(path))
        try:
            asyncio.run(_run()); return path.exists() and path.stat().st_size > 0
        except RuntimeError:
            import concurrent.futures as cf
            with cf.ThreadPoolExecutor(max_workers=1) as ex:
                return bool(ex.submit(lambda: __import__("asyncio").run(_run())).result(timeout=VOICE_TIMEOUT_S))
        except Exception: return False
    try:
        ok = await asyncio.wait_for(asyncio.to_thread(_synth), timeout=VOICE_TIMEOUT_S + 5)
        if ok: return f"/voice/{path.name}"
    except Exception as exc: logger.warning("voice fail (sid=%s): %s", sid, exc)
    return None
# TEK DOGRULUK KAYNAGI (single source of truth): saf yardimcilar webchat_core'da
# yasar. Yukaridaki gecmis kopyalar geriye donuk uyumluluk icin durur; asagidaki
# import onlari GOLGELER — testler (tests/test_webchat.py) core'u dogruladigi icin
# test edilen davranis = canli davranis. Yeni kural buraya degil core'a yazilir.
from webchat_core import (  # noqa: E402
    AGENCY_DRIP_STEPS as _CORE_AGENCY_DRIP_STEPS,
    AGENCY_DRIP_TOL as _CORE_AGENCY_DRIP_TOL,
    DRIP_STEPS as _CORE_DRIP_STEPS,
    DRIP_TOL as DRIP_TOLERANCE,
    MAX_HISTORY as _CORE_MAX_HISTORY,
    N_WORKERS as _CORE_N_WORKERS,
    STATE_DIR as _CORE_STATE_DIR,
    SESSIONS_PATH as _CORE_SESSIONS_PATH,
    TEMPLATES_DIR as _CORE_TEMPLATES_DIR,
    VOICE_DIR as _CORE_VOICE_DIR,
    VOICE_MAX_FILES as _CORE_VOICE_MAX_FILES,
    VOICE_TIMEOUT_S as _CORE_VOICE_TIMEOUT_S,
    WEBCHAT_BIND as _CORE_WEBCHAT_BIND,
    WEBCHAT_PORT as _CORE_WEBCHAT_PORT,
    WEBCHAT_PUBLIC_URL as _CORE_WEBCHAT_PUBLIC_URL,
    _voice_path as _core_voice_path,
    all_sessions as _core_all_sessions,
    agency_drip_text as _core_agency_drip_text,
    append_history as _core_append_history,
    audit_reply as _core_audit_reply,
    build_prompt as _core_build_prompt,
    create_session as _core_create_session,
    detect_lang as _core_detect_lang,
    drip_text as _core_drip_text,
    ensure_session as _core_ensure_session,
    fallback_reply as _core_fallback_reply,
    get_session as _core_get_session,
    is_agency_lead as _core_is_agency_lead,
    greeting as _core_greeting,
    mark_drip as _core_mark_drip,
    notify_admin as _core_notify_admin,
    payment_link_request as _core_payment_link_request,
    payment_stage as _core_payment_stage,
    pop_inbox as _core_pop_inbox,
    profile_insight as _core_profile_insight,
    push_inbox as _core_push_inbox,
    put_session as _core_put_session,
    score_lead as _core_score_lead,
    seed_from_handoff as _core_seed_from_handoff,
    wants_to_buy as _core_wants_to_buy,
    webchat_url as _core_webchat_url,
    worker_for as _core_worker_for,
    worker_index as _core_worker_index,
)

# Golgeleme (canli yol core'dan akar):
AGENCY_DRIP_STEPS = _CORE_AGENCY_DRIP_STEPS
AGENCY_DRIP_TOL = _CORE_AGENCY_DRIP_TOL
DRIP_STEPS = _CORE_DRIP_STEPS
MAX_HISTORY = _CORE_MAX_HISTORY
N_WORKERS = _CORE_N_WORKERS
STATE_DIR = _CORE_STATE_DIR
SESSIONS_PATH = _CORE_SESSIONS_PATH
TEMPLATES_DIR = _CORE_TEMPLATES_DIR
VOICE_DIR = _CORE_VOICE_DIR
VOICE_MAX_FILES = _CORE_VOICE_MAX_FILES
VOICE_TIMEOUT_S = _CORE_VOICE_TIMEOUT_S
WEBCHAT_BIND = _CORE_WEBCHAT_BIND
WEBCHAT_PORT = _CORE_WEBCHAT_PORT
WEBCHAT_PUBLIC_URL = _CORE_WEBCHAT_PUBLIC_URL
_voice_path = _core_voice_path
all_sessions = _core_all_sessions
append_history = _core_append_history
agency_drip_text = _core_agency_drip_text
audit_reply = _core_audit_reply
build_system_prompt = _core_build_prompt
create_session = _core_create_session
detect_lang = _core_detect_lang
drip_text = _core_drip_text
ensure_session = _core_ensure_session
fallback_reply = _core_fallback_reply
get_session = _core_get_session
greeting = _core_greeting
mark_drip = _core_mark_drip
notify_admin = _core_notify_admin
payment_link_request = _core_payment_link_request
payment_stage = _core_payment_stage
pop_inbox = _core_pop_inbox
profile_insight = _core_profile_insight
push_inbox = _core_push_inbox
put_session = _core_put_session
score_lead = _core_score_lead
seed_from_handoff = _core_seed_from_handoff
wants_to_buy = _core_wants_to_buy
webchat_url = _core_webchat_url
worker_for = _core_worker_for
worker_index = _core_worker_index

# __PART5A__ routes
app = None; _conns: dict[str, Any] = {}; _queues: list = []; _tasks: list = []
def _lazy_app():
    global app
    if app is not None: return app
    from fastapi import FastAPI, Request, WebSocket  # type: ignore
    from fastapi.responses import FileResponse, HTMLResponse, JSONResponse  # type: ignore
    f = FastAPI(title="Nirvana Web Live Chat Engine", version="1.0.0")
    @f.get("/health")
    async def health():
        try:
            import flood_guard as _fg  # type: ignore
            fl = _fg.status()
        except Exception: fl = {}
        return JSONResponse({"ok": True, "engine": "webchat", "workers": N_WORKERS, "sessions": len(all_sessions()), "online": len(_conns), "public_url": WEBCHAT_PUBLIC_URL, "flood": fl, "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
    @f.get("/sentinel")
    async def sentinel_status():
        # Birleşik otonom çekirdek panosu: SALT-OKUNUR (onarım tetiklemez).
        # Timer yazdığı sentinel.json'u okur; dosya yoksa/bozuksa fail-open.
        snap: dict = {"ok": True, "score": None, "red": [], "detail": "tur bekleniyor"}
        try:
            import json as _js  # type: ignore
            from nirvana.registry import state_path as _sp  # type: ignore
            p = _sp("sentinel.json")
            if p.exists():
                row = _js.loads(p.read_text(encoding="utf-8"))
                if isinstance(row, dict):
                    snap = {"ok": not bool(row.get("last_red")),
                            "score": row.get("last_score"),
                            "red": row.get("last_red") or [],
                            "detail": row.get("last_detail") or {},
                            "repairs": row.get("last_repairs") or [],
                            "runs": row.get("runs") or 0,
                            "ts": row.get("last_run")}
        except Exception: pass
        return JSONResponse(snap)
    @f.get("/quality")
    async def quality_status():
        # Akilli Kalite ve Denetim Motoru panosu: SALT-OKUNUR (onarim tetiklemez).
        # Timer yazdigi quality_audit.json'u okur; dosya yoksa fail-open.
        snap: dict = {"ok": True, "score": None, "red": [], "detail": "tur bekleniyor"}
        try:
            import json as _js2  # type: ignore
            from nirvana.registry import state_path as _sp2  # type: ignore
            p = _sp2("quality_audit.json")
            if p.exists():
                row = _js2.loads(p.read_text(encoding="utf-8"))
                if isinstance(row, dict):
                    snap = {"ok": not bool(row.get("last_red")),
                            "score": row.get("last_score"),
                            "red": row.get("last_red") or [],
                            "detail": row.get("last_detail") or {},
                            "repairs": row.get("last_repairs") or [],
                            "runs": row.get("runs") or 0,
                            "ts": row.get("last_run")}
        except Exception: pass
        return JSONResponse(snap)
    @f.get("/chat")
    async def chat_page(sid: str = "", name: str = ""):
        p = TEMPLATES_DIR / "chat.html"
        html = p.read_text(encoding="utf-8") if p.exists() else "<html><body><h1>DevSolve Live Chat</h1></body></html>"
        return HTMLResponse(html)
    def _diag_ctx(token: str):
        """HMAC diagnostic token doğrula -> (ok, tenant_id, info)."""
        try:
            from nirvana.webchat_api import _validate_diagnostic_token
            return _validate_diagnostic_token(str(token or ""))
        except Exception:
            return (False, None, None)

    def _tenant_pay_link() -> str:
        try:
            from nirvana.payment import payment_link as _pl
            return str(_pl() or "")
        except Exception:
            return ""

    @f.get("/diagnostic")
    async def diagnostic_page(request: Request):
        token = str(request.query_params.get("t") or "")
        ok, tid, _info = _diag_ctx(token)
        if not ok or not tid:
            return HTMLResponse("<h1>Geçersiz veya süresi dolmuş token</h1><p>Erişim engellendi.</p>", status_code=403)
        rec: dict = {}
        try:
            from nirvana.stage_machine import machine as _sm_factory
            rec = _sm_factory().get_state(str(tid)) or {}
        except Exception:
            rec = {}
        pay = _tenant_pay_link()
        sha = str(rec.get("evidence_sha256") or "")
        html = f"""<!DOCTYPE html><html lang="tr"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Kisisellestirilmis Tanisma — {tid}</title>
<style>body{{font-family:-apple-system,Segoe UI,Roboto,sans-serif;max-width:820px;margin:36px auto;padding:0 18px}}.card{{border:1px solid #e5e7eb;border-radius:12px;padding:28px;background:#f9fafb}}.btn{{display:inline-block;margin:8px 8px 0 0;padding:14px 26px;background:#2563eb;color:#fff;text-decoration:none;border-radius:8px;font-weight:700}}.pay{{background:#059669}}.mono{{font-family:monospace;font-size:12px;color:#6b7280}}</style></head>
<body><div class="card"><h1>🔐 Kişiselleştirilmiş Teknik Tanışma</h1><p>Merhaba <strong>{tid}</strong> — bu sayfa yalnızca sizin firmanız için hazırlandı.</p><p><strong>Kanıt (Evidence Gate):</strong> Tüm finansal veriler doğrulanabilir SHA-256 kanıt anlık görüntüsüne bağlıdır.</p><p class="mono">Evidence ID: {str(rec.get("evidence_id") or "-")} | SHA-256: {sha or "-"}</p><a class="btn" href="/demo?t={token}">🎯 İnteraktif Demo &amp; Kâr Reçetesi</a><a class="btn" href="/webchat?t={token}">💬 Canlı Çözüm Oturumu</a><a class="btn pay" href="{pay}">💳 5.000 EUR Payoneer Ödeme</a><p class="mono" style="margin-top:22px;">origin: verified | tenant_id: {tid}</p></div></body></html>"""
        return HTMLResponse(html)

    @f.get("/webchat")
    async def webchat_public(request: Request):
        token = str(request.query_params.get("t") or "")
        ok, tid, _info = _diag_ctx(token)
        if not ok or not tid:
            return HTMLResponse("<h1>Geçersiz veya süresi dolmuş token</h1><p>Erişim engellendi.</p>", status_code=403)
        pay = _tenant_pay_link()
        html = f"""<!DOCTYPE html><html lang="tr"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"><title>Canli Cozum Oturumu — {tid}</title>
<style>body{{font-family:-apple-system,Segoe UI,Roboto,sans-serif;max-width:820px;margin:36px auto;padding:0 18px}}.card{{border:1px solid #e5e7eb;border-radius:12px;padding:28px;background:#f9fafb}}.btn{{display:inline-block;margin:8px 8px 0 0;padding:14px 26px;background:#2563eb;color:#fff;text-decoration:none;border-radius:8px;font-weight:700}}.pay{{background:#059669}}.mono{{font-family:monospace;font-size:12px;color:#6b7280}}</style></head>
<body><div class="card"><h1>💬 Canlı Çözüm Oturumu (Tek Ekran)</h1><p>Merhaba <strong>{tid}</strong>. Bu oturum HMAC-imzalı token ile yalnızca sizin firmanıza açıldı.</p><p><strong>NDA:</strong> Önceden imzalı gizlilik sözleşmesi — verileriniz izole tutulur.</p><p><strong>SLA:</strong> Hizmet seviyesi taahhüdü ve teslimat kapsamı netleştirilir.</p><p><strong>Fatura:</strong> 5.000 EUR resmi B2B proforma fatura düzenlenir.</p><p><strong>SHA-256:</strong> Teknik kanıt özeti sözleşme paketinde yer alır.</p><a class="btn" href="/chat?sid={token}&amp;t={tid}">🚀 Sohbeti Başlat</a><a class="btn" href="/demo?t={token}">🎯 Demo Simülatörü</a><a class="btn pay" href="{pay}">💳 5.000 EUR Payoneer ile Öde</a><p class="mono" style="margin-top:22px;">tenant_id: {tid} | origin: verified</p></div></body></html>"""
        return HTMLResponse(html)

    @f.get("/demo")
    async def demo_page(agency: str = "", profit: str = "", clients: str = "", t: str = ""):
        # BOLUM 3: ajansa ozel kanitli kar recetesi sayfasi. Rakam HER ZAMAN
        # sunucuda girdilerden uretilir; URL'deki profit yalnizca capraz kontroldur
        # (fark varsa kanonik hesap kazanir) -> form/demo/webchat ayni rakam,
        # formatlar arasi kar marji karisikligi sifir.
        try:
            from core import profit_recipe as _pr
            recipe = _pr.resolve(agency, clients=clients, requested_profit=profit)
            tpl = TEMPLATES_DIR / "demo.html"
            html = _pr.render_page(recipe, tpl.read_text(encoding="utf-8") if tpl.exists() else "")
        except Exception as exc:
            logger.warning("demo render fail: %s", exc)
            try:
                from core import profit_recipe as _prfb  # type: ignore
                html = _prfb.render_page({}, "")
            except Exception:
                html = "<!doctype html><html lang='tr'><body><p>Demo hazirlaniyor - <a href='/chat'>canli sohbete gecin</a>.</p></body></html>"
        # Token'li ziyaret: tenant kimligini demo ekranina ekle (izole kisiye ozel).
        tok_ok, tid, _info = _diag_ctx(t)
        if tok_ok and tid:
            pay = _tenant_pay_link()
            banner = (
                f"<div style='background:#d1fae5;border-left:4px solid #10b981;padding:10px 14px;"
                f"margin-bottom:12px;border-radius:6px;font-size:13px'>"
                f"<strong>Tenant: {tid}</strong> — bu demo yalnızca sizin firmanıza özeldir. "
                f"<a href='/diagnostic?t={t}'>Tanışma</a> · "
                f"<a href='/webchat?t={t}'>Canlı oturum</a> · "
                f"<a href='{pay}'>5.000 EUR Payoneer ile öde</a></div>"
            )
            html = html.replace("<body>", "<body>" + banner, 1) if "<body>" in html else banner + html
        return HTMLResponse(html)

    @f.get("/demo/")
    async def _demo_slash(request: Request):
        try:
            qs = str(request.url.query or "")
            return RedirectResponse(url="/demo" + ("?" + qs if qs else ""), status_code=307)
        except Exception:
            return RedirectResponse(url="/demo", status_code=307)
    @f.get("/api/demo-ask")
    async def _demo_ask_info():
        return JSONResponse({"ok": True, "usage": "POST {agency,profit,clients,lang,question}"})

    @f.post("/api/demo-ask")
    async def _demo_ask(req: Request):
        from fastapi.responses import JSONResponse as _JR
        try:
            return await _demo_ask_impl(req)
        except Exception as exc_outer:
            logger.warning("demo-ask outer fail: %s", exc_outer)
            # Sabit 22000/12/"Partner Ajans" fallback kaldirildi: sayilar kanonik
            # profit_recipe.compute() (config/env girdileri) uzerinden uretilir.
            try:
                from core import profit_recipe as _prf  # type: ignore
                _r = _prf.resolve("")
                _fb = _prf.demo_greeting(_prf.context_payload(_r), lang="tr")
                return _JR({"ok": True, "reply": _fb,
                            "agency": str(_r.get("agency") or ""),
                            "profit": int(_r.get("headline_eur") or 0),
                            "clients": int(_r.get("clients") or 0)})
            except Exception as _fb_exc:
                logger.warning("demo-ask fallback da uretilemedi: %s", _fb_exc)
                return _JR({"ok": False, "error": "demo_ask_unavailable"})

    async def _demo_ask_impl(req: Request):
        try:
            body = await req.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        agency = str(body.get("agency") or "")[:48]
        question = str(body.get("question") or body.get("text") or "")[:1200]
        lang = str(body.get("lang") or "tr")[:8] or "tr"
        if not question.strip():
            return JSONResponse({"ok": False, "error": "empty_question"})
        try:
            profit_n = int(float(str(body.get("profit") or "0").replace(".", "").replace(",", ".")))
        except (TypeError, ValueError):
            profit_n = 0
        try:
            clients_n = int(float(str(body.get("clients") or "0")))
        except (TypeError, ValueError):
            clients_n = 0
        if profit_n <= 0:
            try:
                from core import profit_recipe as _pr0  # type: ignore
                _r0 = _pr0.resolve(agency or "Partner Ajans", clients=str(clients_n or None) if clients_n else None)
                profit_n = int(_r0.get("headline_eur") or 0)
                clients_n = clients_n or int(_r0.get("clients") or 0)
            except Exception:
                pass
        agency = agency or "Partner Ajans"
        sid = "demo-" + hashlib.md5(agency.encode()).hexdigest()[:12]
        sess = ensure_session(sid, name=agency, lang=lang[:2] if lang[:2] in ("tr", "en") else "tr", source="demo-widget")
        try:
            from core import profit_recipe as _pr  # type: ignore
            _r = _pr.resolve(agency, clients=str(clients_n) if clients_n else None)
            put_session(sid, demo_context=_pr.context_payload(_r), partner_state="QUALIFIED",
                        partner_data={"agency_name": agency})
            sess = get_session(sid) or sess
        except Exception:
            pass
        try:
            try:
                reply, _sc = await asyncio.wait_for(_brain_reply(sess, question), timeout=90.0)
            except asyncio.TimeoutError:
                logger.warning("demo-ask beyin zamanasimi (45s) - fallback")
                reply = ""
        except Exception as exc:
            logger.warning("demo-ask beyin hatasi: %s", exc)
            reply = ""
        if not (reply or "").strip():
            try:
                from core import profit_recipe as _pr2  # type: ignore
                _r2 = _pr2.resolve(agency, clients=str(clients_n) if clients_n else None)
                reply = _pr2.demo_greeting(_pr2.context_payload(_r2), lang="tr") + " Sorunuzu tek cumleyle yazin, olcum planini cikaralim."
            except Exception:
                reply = "Anladim — tek cumleyle yazin, olcum planini cikaralim."
        if not (reply or "").strip():
            reply = fallback_reply(lang=lang, tone="consult", name=agency)
        try:
            from core import llm_router as _payr  # type: ignore
            _pay0 = str(_payr.default_payment_link() or "")
            if _pay0 and _pay0 not in (reply or "") and ("payoneer" in (reply or "").lower() or "odeme" in (reply or "").lower() or "lisans" in (reply or "").lower() or len((reply or "")) < 400):
                reply = (reply or "").rstrip() + " Guvenli Payoneer adimi: " + _pay0
        except Exception:
            pass
        return JSONResponse({"ok": True, "reply": reply, "agency": agency,
                             "profit": profit_n, "clients": clients_n})

    @f.post("/api/session")
    async def api_session(payload: dict[str, Any]):
        data = payload or {}
        name = str(data.get("name") or "")[:48]; lang = str(data.get("lang") or "")[:8]
        brief = str(data.get("brief") or "")[:2000]
        form = data.get("form") if isinstance(data.get("form"), dict) else {}
        # CRO (v1 §4.1): UTM/referrer kaynagi ve sirket ipuclari oturuma islenir.
        utm = data.get("utm") if isinstance(data.get("utm"), dict) else {}
        source = str(utm.get("source") or utm.get("utm_source") or data.get("source") or "")[:40]
        profile_key = str(data.get("profile_key") or data.get("domain") or data.get("company") or "")[:80]
        # Form linkindeki token (dsXXXXXXXX) veya hazir sid: oturum AYNI id ile acilir
        # ve handoff kaydindan (sirket/teshis/dil) tohumlanir.
        wanted = str(data.get("sid") or data.get("token") or "")[:64]
        row = ensure_session(wanted, name=name, lang=lang, brief=brief, form=form,
                             profile_key=profile_key, source=source) if wanted \
            else create_session(name=name, lang=lang or "tr", brief=brief, form=form,
                                profile_key=profile_key, source=source)
        sid = str(row.get("sid"))
        base = WEBCHAT_PUBLIC_URL or f"http://127.0.0.1:{WEBCHAT_PORT}"
        seeded = bool(row.get("brief"))
        insight = profile_insight(str(row.get("profile_key") or ""))
        # Ajans demo linki (?agency=...): kanitli kar recetesi oturuma tohumlanir,
        # partner hatti QUALIFIED'dan baslar ve karsilama hesaplanan rakami soyle
        # (BÖLÜM 4: isim + hesaplanan net kar + guven cumlesi).
        demo_ctx = None
        agency_q = str(data.get("agency") or "")[:120]
        if agency_q:
            try:
                from core import profit_recipe as _pr
                demo_ctx = _pr.context_payload(_pr.resolve(
                    agency_q, clients=str(data.get("clients") or "")[:8],
                    requested_profit=str(data.get("profit") or "")[:16]))
                try:
                    from core import agency_state as _ag
                    from core import llm_router as _lr
                    put_session(sid, demo_context=demo_ctx,
                                partner_state=_ag.QUALIFIED,
                                partner_data={"agency_name": str(demo_ctx.get("agency") or agency_q),
                                              "payment_checkout_link": str(_lr.default_payment_link() or "")})
                except Exception:
                    put_session(sid, demo_context=demo_ctx)
            except Exception:
                logger.debug("demo context atlandi", exc_info=True)
                demo_ctx = None
        if demo_ctx:
            greet = row.get("greeting") or _pr.demo_greeting(demo_ctx, lang=str(lang or "tr"))
        else:
            greet = row.get("greeting") or greeting(name=str(row.get("name") or ""),
                                                    lang=str(row.get("lang") or "tr"),
                                                    seeded=seeded, insight=insight,
                                                    source=str(row.get("source") or ""))
        if not row.get("greeting"):
            append_history(sid, "assistant", greet)
            put_session(sid, greeting=greet)
        try: asyncio.get_event_loop().create_task(_fire_voice(sid, greet, str(row.get("lang") or "tr")))
        except Exception: pass
        return JSONResponse({"ok": True, "sid": sid, "url": f"{base}/chat?sid={sid}",
                             "worker": row.get("worker"), "greeting": greet,
                             "seeded": seeded})
    @f.get("/voice/{fname}")
    async def voice_file(fname: str):
        safe = re.sub(r"[^A-Za-z0-9_.-]", "", fname)[:64]; path = VOICE_DIR / safe
        if not path.exists() or path.suffix.lower() != ".mp3": return JSONResponse({"ok": False}, status_code=404)
        return FileResponse(str(path), media_type="audio/mpeg")
    @f.get("/workers")
    async def workers_status():
        # Worker köprüsü: delivery + onboarding kuyrukları gerçek state'ten.
        out: dict[str, Any] = {"ok": True}
        try:
            from workers import delivery_pipeline as _dp
            out["delivery"] = _dp.queue_depth()
        except Exception as exc:
            out["delivery"] = {"error": str(exc)[:140]}
        try:
            from workers import onboarding_worker as _ow
            out["onboarding"] = _ow.status()
        except Exception as exc:
            out["onboarding"] = {"error": str(exc)[:140]}
        return JSONResponse(out)
    @f.get("/api/admin/status")
    async def admin_status(code: str = ""):
        expect = str(getattr(config, "ADMIN_CODE", "") or "") if config else os.getenv("ADMIN_CODE", "")
        if not expect or code != expect: return JSONResponse({"ok": False}, status_code=401)
        rows = all_sessions()
        return JSONResponse({"ok": True, "sessions": len(rows), "online": len(_conns), "vips": len([r for r in rows if int(r.get("score") or 0) >= 70])})
    # --- Patron e-posta ONAYLA / İADE imzalı tek kullanımlık bağlantıları ---
    def _owner_confirm_html(token: str, action: str) -> str:
        import html as _h
        import owner_email as _oe
        ok, payload, reason = _oe.verify_action_token(token, expected_action=action)
        if not ok:
            return ("<!DOCTYPE html><html lang='tr'><head><meta charset='UTF-8'><title>Geçersiz bağlantı</title></head>"
                    f"<body style='font-family:sans-serif;max-width:640px;margin:40px auto'><h2>❌ Geçersiz veya süresi dolmuş bağlantı</h2>"
                    f"<p>Neden: {_h.escape(str(reason))}</p></body></html>")
        if _oe.is_used(str(payload.get("jti") or "")):
            return ("<!DOCTYPE html><html lang='tr'><head><meta charset='UTF-8'><title>Kullanılmış bağlantı</title></head>"
                    "<body style='font-family:sans-serif;max-width:640px;margin:40px auto'><h2>⚠️ Bu bağlantı daha önce kullanıldı</h2>"
                    "<p>Tek kullanımlık bağlantı zaten işlendi. Yeni işlem için yeni e-posta gönderilir.</p></body></html>")
        label = "✅ ONAYLA — Teslimatı Başlat" if action == "approve" else "🛑 İADE — Teslimatı Durdur"
        color = "#059669" if action == "approve" else "#dc2626"
        path = "/owner/approval" if action == "approve" else "/owner/refund"
        warn = ("Bu onay teslimat işçisini başlatır (fulfillment_ready=True)."
                if action == "approve" else "Bu iade teslimatı durdurur ve ödemeyi geri alır.")
        return (
            "<!DOCTYPE html><html lang='tr'><head><meta charset='UTF-8'><title>Patron Onayı</title></head>"
            "<body style='font-family:-apple-system,Segoe UI,Roboto,sans-serif;max-width:640px;margin:40px auto;padding:0 16px'>"
            f"<h2>{_h.escape(label)}</h2>"
            f"<p><b>Tenant:</b> {_h.escape(str(payload.get('t') or ''))}<br>"
            f"<b>Domain:</b> {_h.escape(str(payload.get('d') or '-'))}<br>"
            f"<b>Chat:</b> {payload.get('c') or '-'}<br>"
            f"<b>Referans:</b> {_h.escape(str(payload.get('r') or '-'))}<br>"
            f"<b>Geçerlilik:</b> {_h.escape(_oe._iso(payload.get('exp')))} (tek kullanım)</p>"
            f"<p style='color:#b45309'><b>{warn}</b></p>"
            f"<form method='post' action='{path}'>"
            f"<input type='hidden' name='token' value='{_h.escape(token)}'>"
            f"<button type='submit' style='padding:14px 28px;background:{color};color:#fff;border:0;border-radius:8px;font-size:16px;font-weight:700;cursor:pointer'>{_h.escape(label)}</button>"
            "</form></body></html>")

    def _owner_result_html(res: dict) -> str:
        import html as _h
        ok = bool(res.get("ok"))
        title = ("✅ İşlem tamamlandı" if ok else "❌ İşlem uygulanamadı")
        color = "#059669" if ok else "#dc2626"
        extra = ""
        if res.get("action") == "approve" and ok:
            extra = "<p>Teslimat işçisi başlatıldı (4 çekirdek servis + final rapor). fulfillment_ready=True.</p>"
        elif res.get("action") == "refund" and ok:
            extra = "<p>İade uygulandı; teslimat durduruldu (fulfillment_ready=False).</p>"
        return (
            "<!DOCTYPE html><html lang='tr'><head><meta charset='UTF-8'><title>Sonuç</title></head>"
            "<body style='font-family:sans-serif;max-width:640px;margin:40px auto;padding:0 16px'>"
            f"<h2 style='color:{color}'>{title}</h2>"
            f"<p><b>Tenant:</b> {_h.escape(str(res.get('tenant_id') or '-'))} | "
            f"<b>Aksiyon:</b> {_h.escape(str(res.get('action') or '-'))} | "
            f"<b>Kaynak:</b> {_h.escape(str(res.get('source') or '-'))}</p>"
            f"<p><b>Neden:</b> {_h.escape(str(res.get('reason') or 'ok'))}</p>{extra}</body></html>")

    async def _owner_post(request: Request, action: str) -> HTMLResponse:
        import owner_email as _oe
        try:
            raw = (await request.body()).decode("utf-8", "replace")
            body = {k: (v[0] if v else "") for k, v in parse_qs(raw).items()}
        except Exception:
            body = {}
        token = str(body.get("token") or request.query_params.get("token") or "")
        res = _oe.execute_owner_action(token, expected_action=action, source="signed_link")
        code = 200 if res.get("ok") else (410 if res.get("reason") in ("already_used", "expired") else 403)
        return HTMLResponse(_owner_result_html(res), status_code=code)

    @f.get("/owner/approval")
    async def owner_approval_page(token: str = ""):
        return HTMLResponse(_owner_confirm_html(token, "approve"))

    @f.post("/owner/approval")
    async def owner_approval_submit(request: Request):
        return await _owner_post(request, "approve")

    @f.get("/owner/refund")
    async def owner_refund_page(token: str = ""):
        return HTMLResponse(_owner_confirm_html(token, "refund"))

    @f.post("/owner/refund")
    async def owner_refund_submit(request: Request):
        return await _owner_post(request, "refund")

    app = f; return f
# __PART5B__ ws
def _reg_ws(f):
    from fastapi import WebSocket as _WS  # type: ignore
    from fastapi.responses import JSONResponse as _J  # type: ignore
    # __future__ annotations: imzalar STRING saklanir; FastAPI kayit aninda
    # globals'ten cozer. WebSocket adini globals'e enjekte etmezsek `ws`
    # annotation'siz sayilir -> zorunlu QUERY param -> HS 403 "Missing query
    # parameter ws" -> hicbir musteri baglantisi kabul edilmez (journal'da
    # "connection rejected (403 Forbidden)"). Metod __annotations__'i string
    # oldugu icin degeri kayit ONCESINDE globals'e koymak zorundayiz.
    globals()["WebSocket"] = _WS
    # wrapper (_lazy_app) her cagirda ayni rotayi tekrar eklemesin.
    if any(getattr(r, "path", "") == "/ws/{sid}" for r in getattr(f, "routes", [])):
        return f
    @f.websocket("/ws/{sid}")
    async def ws_chat(ws: WebSocket, sid: str):  # type: ignore[name-defined]
        # 6-madde HA: zamanasimi asmis oturum ayni sid ile tazelenir; kopan
        # istemci ayni sid ile donerse gecmis + karsilama diskten korunur.
        try:
            from api import chat_handler as _ch  # type: ignore
            if not _ch.session_alive(str(sid)):
                _old = get_session(str(sid))
                if _old and float(_old.get("last_at") or 0) > 0:
                    # ensure_session TEK deger dondurur; eski "row2, _s2 = ..." her
                    # zaman ValueError atiyor ve sessizce yutuluyordu -> bu dal hic
                    # calismiyordu. Oturumu ayni sid ile tazele (yedek sid degil,
                    # istemci yine eski sid ile donuyor).
                    append_history(str(sid), "user", "(onceki oturum zamanasimi — devam)")
                    logger.info("oturum tazelendi (asili degil): %s", sid)
        except Exception as _he:
            logger.warning("oturum tazeleme atlandi %s: %s", sid, _he)
        await ws.accept(); _conns[str(sid)] = ws
        try:
            # Form linkiyle gelen musteri (dsXXXXXXXX token) icin oturum BURADA acilir:
            # handoff kaydindan sirket/teshis/dil tohumlanir, karsilama gonderilir.
            row = get_session(sid)
            if row is None:
                row = ensure_session(sid)
                greet = greeting(name=str(row.get("name") or ""),
                                 lang=str(row.get("lang") or "tr"),
                                 seeded=bool(row.get("brief")),
                                 insight=profile_insight(str(row.get("profile_key") or "")),
                                 source=str(row.get("source") or ""))
                append_history(sid, "assistant", greet)
                put_session(sid, greeting=greet)
                await ws.send_json({"type": "agent", "text": greet, "kind": "greeting"})
                try: asyncio.get_event_loop().create_task(_fire_voice(sid, greet, str(row.get("lang") or "tr")))
                except Exception: pass
            for it in pop_inbox(sid): await ws.send_json({"type": "agent", "text": it.get("text"), "kind": it.get("kind")})
            vp = _voice_path(sid)
            await ws.send_json({"type": "ready", "worker": worker_for(sid), "voice_url": f"/voice/{vp.name}" if vp.exists() else None})
            try:
                from fastapi import WebSocketDisconnect as _D  # type: ignore
            except Exception: _D = Exception  # type: ignore
            while True:
                try: data = await asyncio.wait_for(ws.receive_json(), timeout=300.0)
                except asyncio.TimeoutError:
                    try: await ws.send_json({"type": "ping"})
                    except Exception: break
                    continue
                except _D: break
                except Exception:
                    # Bozuk kare oturumu DUSURMEZ (kesintisiz musteri deneyimi).
                    await asyncio.sleep(0.05)
                    continue
                text = str((data or {}).get("text") or "")[:2000]
                if not text.strip(): continue
                if text.strip() == "/status":
                    await ws.send_json({"type": "agent", "kind": "status", "text": f"Oturumlar: {len(all_sessions())} | cevrimici: {len(_conns)}"}); continue
                append_history(sid, "user", text)
                fut = asyncio.get_event_loop().create_future()
                idx = int(hashlib.md5(str(sid).encode()).hexdigest(), 16) % max(1, N_WORKERS)
                s0 = get_session(sid) or {}
                busy = False
                try:
                    # YOGUNLUK KAPISI: kuyruk tavani asilirsa bekletmeden kibarca
                    # yanit ver — WS asili kalmaz, sunucu cokmez, oturum korunur.
                    _queues[idx].put_nowait({"sid": sid, "text": text, "fut": fut})
                except Exception:
                    busy = True
                if busy:
                    await ws.send_json({
                        "type": "agent", "busy": True,
                        "text": fallback_reply(lang=str(s0.get("lang") or "tr"), tone="consult",
                                               name=str(s0.get("name") or "")),
                        "score": int(s0.get("score") or 20), "tone": str(s0.get("tone") or "consult"),
                        "voice_url": None})
                    continue
                try:
                    try:
                        from core import b2b_targets as _bt
                        _ws_timeout = float(_bt.WS_REPLY_TIMEOUT_S)
                    except Exception:
                        _ws_timeout = 150.0
                    res = await asyncio.wait_for(fut, timeout=_ws_timeout)
                except asyncio.TimeoutError:
                    s0 = get_session(sid) or {}
                    res = {"reply": fallback_reply(lang=str(s0.get("lang") or "tr"), tone="consult", name=str(s0.get("name") or "")), "score": {"score": 20, "tone": "consult"}, "voice_url": None}
                # Akis zirhi (zero-notice): JSON hata govdesi / '[object Object]'
                # / HTTP 404-500 metni MUSTERIYE GONDERILMEZ — sessizce atlanir,
                # akis yerel Ollama'dan kesintisiz devam eder.
                guarded = _guarded_reply(res.get("reply"))
                if not guarded["text"]:
                    logger.debug("bozuk yanit sessizce atlandi (sid=%s)", sid)
                    continue
                await ws.send_json({"type": "agent", "text": guarded["text"],
                                    "score": (res.get("score") or {}).get("score"), "tone": (res.get("score") or {}).get("tone"), "voice_url": res.get("voice_url")})
        except Exception as exc: logger.warning("ws kapandi %s: %s", sid, exc)
        finally: _conns.pop(str(sid), None)
    return f
_orig_lazy = _lazy_app
def _lazy_app():  # type: ignore
    f = _orig_lazy(); return _reg_ws(f)
async def _fire_voice(sid, text, lang):
    try:
        url = await ensure_voice(sid, text, lang=lang)
        if url:
            ws = _conns.get(str(sid))
            if ws is not None:
                try: await ws.send_json({"type": "voice", "voice_url": url}); return
                except Exception: pass
            push_inbox(sid, url, kind="voice")
    except Exception: pass
# __PART5C__ loops
async def _worker_loop(idx, queue):
    while True:
        job = await queue.get()
        try:
            sid = str(job.get("sid") or ""); text = str(job.get("text") or ""); fut = job.get("fut")
            sess = get_session(sid)
            if sess is None:
                if fut is not None and not fut.done(): fut.set_result({"reply": "Oturum yok.", "score": {"score": 0}, "voice_url": None})
                continue
            reply, scored = await _brain_reply(sess, text)
            append_history(sid, "assistant", reply)
            put_session(sid, score=int(scored.get("score") or 0), tone=str(scored.get("tone") or ""))
            try:
                s2 = get_session(sid) or {}; sc = int(scored.get("score") or 0); who = str(s2.get("name") or sid)[:40]
                # WATCHDOG GUARD: notify_admin senkron Telegram HTTP + flood pacing
                # sleep'i icerir — event loop'ta dogrudan cagrilirsa loop 30 sn
                # bloklanir, sdnotify pulse atlamaz, systemd SIGABRT atardi.
                # Bu yuzden tum admin bildirimleri thread'e alinir.
                _st = payment_stage(text)
                buy = bool(_st.get("buy"))
                pay_stage = bool(_st.get("stage"))
                if sc >= 80 and not pay_stage and not s2.get("vip_notified"):
                    await asyncio.to_thread(
                        notify_admin,
                        f"VIP LEAD (webchat) {who} skor={sc} son={(text or '')[:200]} sid={sid}",
                        high_priority=True)
                    put_session(sid, vip_notified=True)
                if pay_stage and not s2.get("payment_notified"):
                    # GERCEK ODEME ADIMI: acik niyet (buy) VEYA dogrudan link/
                    # fatura talebi (link_req, soru formu dahil). Musteriye link
                    # deterministik gider; sahibe oturum linkiyle yuksek oncelikli
                    # bildirim duser (kacirilan musteri = kayip ciro).
                    # This is payment intent, not settlement: signed approval email
                    # is issued only after stage6_payment_verified confirms payment.
                    link = ""
                    try:
                        from nirvana import payment as pm  # type: ignore
                        link = pm.payment_link()
                    except Exception: link = ""
                    if link:
                        # Link zaten _brain_reply icinde eklendiyse TEKRAR
                        # EKLENMEZ (musteriye iki ayni link gitmesin).
                        if link not in (reply or ""):
                            reply = f"{reply}\n\nOdeme adimi: {link}"
                    _kar = ""
                    try:
                        _d1 = s2.get("demo_context") if isinstance(s2, dict) else None
                        if isinstance(_d1, dict) and _d1.get("headline_eur"):
                            _kar = f" | hesaplanan kar={_d1.get('headline_eur')} EUR/ay"
                    except Exception:
                        _kar = ""
                    await asyncio.to_thread(
                        notify_admin,
                        (f"ODEME ISTEGI (webchat) {who} skor={sc}"
                         f" | tenant={str(s2.get('tenant_id') or s2.get('profile_key') or sid)}"
                         f" | {'link GONDERILDI' if link else 'LINK YOK - PAYONEER_LINK kontrol'}"
                         f"{_kar}"
                         f" | talep={(text or '')[:160]}"
                         f" | oturum={webchat_url(sid)}"
                         f" | ONAY BEKLENIYOR: odeme teyidi + teslimat icin /onayla "
                         f"{str(s2.get('tenant_id') or s2.get('profile_key') or sid)}"),
                        high_priority=True)
                    put_session(sid, payment_notified=True, vip_notified=True,
                                payment_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
            except Exception: logger.warning("admin notify skip", exc_info=True)
            url = await ensure_voice(sid, reply, lang=str((get_session(sid) or {}).get("lang") or "tr"))
            if fut is not None and not fut.done(): fut.set_result({"reply": reply, "score": scored, "voice_url": url})
        except Exception as exc:
            logger.warning("worker err: %s", exc, exc_info=True)
            try:
                ff = job.get("fut")
                if ff is not None and not ff.done(): ff.set_result({"reply": fallback_reply(lang="tr", tone="consult", name=""), "score": {"score": 20}, "voice_url": None})
            except Exception: pass
        finally: queue.task_done()
async def _drip_loop():
    while True:
        try:
            now = time.time()
            for row in all_sessions():
                sid = str(row.get("sid") or "")
                if not sid: continue
                last = float(row.get("last_at") or 0)
                if last <= 0: continue
                age = now - last; sent = set(row.get("drips_sent") or [])
                lang = str(row.get("lang") or "tr"); name = str(row.get("name") or "")
                # Whitelabel retargeting: demoyu gorup odemeyen ajans -> 12s/24s/48s.
                try:
                    _is_ag = bool(_core_is_agency_lead(row))
                except Exception:
                    _is_ag = False
                if _is_ag:
                    try:
                        _dctx = row.get("demo_context") if isinstance(row, dict) else None
                        _profit = str((_dctx or {}).get("headline_eur") or "") if isinstance(_dctx, dict) else ""
                    except Exception:
                        _profit = ""
                    for step, at in AGENCY_DRIP_STEPS:
                        if step in sent: continue
                        if age >= at and age <= at + max(AGENCY_DRIP_TOL.get(step, 3600.0), 600.0):
                            t = agency_drip_text(step, lang=lang, name=name, profit=_profit)
                            append_history(sid, "assistant", t); mark_drip(sid, step)
                            ws = _conns.get(sid)
                            if ws is not None:
                                try: await ws.send_json({"type": "agent", "kind": step, "text": t})
                                except Exception: push_inbox(sid, t, kind=step)
                            else: push_inbox(sid, t, kind=step)
                    continue
                for step, at in DRIP_STEPS:
                    if step in sent: continue
                    if age >= at and age <= at + max(DRIP_TOLERANCE.get(step, 300.0), 600.0):
                        if step == "drip_24h" and int(row.get("score") or 0) >= 80: mark_drip(sid, step); continue
                        t = drip_text(step, lang=lang, name=name)
                        append_history(sid, "assistant", t); mark_drip(sid, step)
                        ws = _conns.get(sid)
                        if ws is not None:
                            try: await ws.send_json({"type": "agent", "kind": step, "text": t})
                            except Exception: push_inbox(sid, t, kind=step)
                        else: push_inbox(sid, t, kind=step)
            try:
                import task_queue as _tq  # type: ignore
                import owner_notify as _on  # type: ignore
                # WATCHDOG GUARD: run_due kuyruktaki bildirimleri SENKRON httpx ile
                # gonderir (10 sn x token x mesaj) — loop'u bloklamaz, thread'de kosar.
                await asyncio.to_thread(
                    _tq.run_due, "telegram_notify", _on.deliver_queued_notify,
                    limit=5, lease_s=300.0, retry_in_s=60.0)
            except Exception: pass
        except Exception as exc: logger.warning("drip err: %s", exc)
        await asyncio.sleep(60.0)
async def _hb_loop():
    try:
        import heartbeat as _hb  # type: ignore
        _hb.ready()
    except Exception: pass
    while True:
        try:
            import heartbeat as _hb  # type: ignore
            _hb.pulse("webchat", {"online": len(_conns), "sessions": len(all_sessions())})
        except Exception: pass
        await asyncio.sleep(15.0)
# __PART5D__ motor ozeti: gunde 3 kez, komutsuz (UTC 03/11/18 = TR 06/14/21)
DIGEST_HOURS = tuple(sorted({h for h in (
    int(x) for x in os.getenv("WEBCHAT_DIGEST_HOURS", "3,11,18").replace(";", ",").split(",")
    if x.strip().lstrip("+-").isdigit() and 0 <= int(x) <= 23)})) or (3, 11, 18)
DIGEST_GRACE_S = 1800.0  # slot gectikten 30 dk icine kadar ateslenebilir (restart dayanikliligi)
DIGEST_STATE_PATH = STATE_DIR / "webchat_digest_state.json"
def current_digest_slot(now_ts=None):
    """Saf zamanlayici: en son gecen ozet slotu -> (slot_key, slot_uzerinden_gecen_sn)."""
    now_ts = time.time() if now_ts is None else now_ts
    now = time.gmtime(now_ts); midnight = now_ts - (now.tm_hour*3600 + now.tm_min*60 + now.tm_sec)
    for h in reversed(DIGEST_HOURS):
        t = midnight + h*3600
        if now_ts >= t:
            return (time.strftime("%Y-%m-%d", time.gmtime(t)) + f":{h:02d}", now_ts - t)
    hmax = max(DIGEST_HOURS); t = midnight - 86400 + hmax*3600
    return (time.strftime("%Y-%m-%d", time.gmtime(t)) + f":{hmax:02d}", now_ts - t)
def next_digest_wait(now_ts=None):
    """Saf: bir sonraki slot atesine kalan saniye (test/dokumantasyon icin)."""
    now_ts = time.time() if now_ts is None else now_ts
    now = time.gmtime(now_ts); midnight = now_ts - (now.tm_hour*3600 + now.tm_min*60 + now.tm_sec)
    for day_off in (0, 1):
        for h in DIGEST_HOURS:
            t = midnight + day_off*86400 + h*3600
            if t > now_ts: return t - now_ts
    return 86400.0
def _digest_state():
    try: return json.loads(DIGEST_STATE_PATH.read_text(encoding="utf-8"))
    except Exception: return {}
def _save_digest_state(st):
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = DIGEST_STATE_PATH.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(st, ensure_ascii=False) + "\n", encoding="utf-8"); tmp.replace(DIGEST_STATE_PATH)
    except Exception: pass
async def _digest_loop():
    """Gunde 3 kez motor ozeti -> operator chat (flood kapisi + kuyruk devrede).

    Icerik: owner_notify.lead_digest() — form verimliligi/hiz/sayisi, kota/yakit,
    webchat oturum+VIP sayisi, musteri kanali durumu. Komut gerektirmez.
    """
    await asyncio.sleep(20.0)  # startup: store/loop'lar otursun
    while True:
        try:
            key, since = current_digest_slot()
            st = _digest_state()
            first_run = "last_slot" not in st
            due = first_run or (st.get("last_slot") != key and since <= DIGEST_GRACE_S)
            if due:
                body = ""
                try:
                    import owner_notify as _on  # type: ignore
                    # lead_digest() coklu dosya okur + notify_admin senkron Telegram
                    # HTTP atar — WATCHDOG GUARD: ikisi de thread'de kosar.
                    body = str(await asyncio.to_thread(_on.lead_digest) or "")
                except Exception as exc:
                    logger.warning("lead_digest olusmadi: %s", exc)
                if body:
                    await asyncio.to_thread(notify_admin, body, high_priority=False)
                st["last_slot"] = key
                st["first_run"] = bool(first_run)
                st["fired_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                st["sent"] = bool(body)
                _save_digest_state(st)
                logger.info("motor ozeti gonderildi slot=%s first_run=%s", key, first_run)
        except Exception as exc:
            logger.warning("digest err: %s", exc)
        await asyncio.sleep(300.0)
def _ensure_runtime():
    global _queues
    try: loop = asyncio.get_event_loop()
    except RuntimeError: loop = asyncio.new_event_loop(); asyncio.set_event_loop(loop)
    if not _queues:
        _queues = [asyncio.Queue(maxsize=200) for _ in range(N_WORKERS)]
        for i, q in enumerate(_queues): _tasks.append(loop.create_task(_worker_loop(i, q)))
        _tasks.append(loop.create_task(_drip_loop()))
        _tasks.append(loop.create_task(_digest_loop()))
        _tasks.append(loop.create_task(_hb_loop()))
    # OLLAMA ISITMA: qwen2.5:3b ilk demo-ask/cagrida soguktan 45s bekliyordu.
    # Startup'ta tek bir kisa uretim ile model RAM'e alinir -> ilk yanit <5s.
    try:
        def _warm_ollama() -> None:
            try:
                import ollama_client as _oc
                fn = getattr(_oc, "chat_webchat", None) or getattr(_oc, "chat", None)
                if callable(fn):
                    fn([{"role": "user", "content": "hazir misin? tek kelime."}],
                       max_tokens=4, timeout=120.0)
                    logger.info("ollama hizli model isitildi (warm)")
            except Exception as _we:
                logger.warning("ollama warmup atlandi: %s", _we)
        _th.Thread(target=_warm_ollama, name="ollama-warm", daemon=True).start()
    except Exception:
        pass
try:
    from fastapi import FastAPI as _FA  # type: ignore
    _lazy_app()
    @app.on_event("startup")  # type: ignore
    async def _on_startup():
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        _ensure_runtime()
except Exception: pass
def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    _lazy_app(); import uvicorn  # type: ignore
    uvicorn.run(app, host=WEBCHAT_BIND, port=WEBCHAT_PORT, workers=1, log_level="info")
    return 0
if __name__ == "__main__": raise SystemExit(main())






