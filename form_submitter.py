"""
Playwright contact-form submitter.

Fills a previously discovered public contact form with the sender identity from
`.env` and the personalized value proposition from the qualifier.

Behaviour:
- Adaptive jitter before submit: 5–8s on ordinary sites, 8–12s on WAF/Cloudflare.
- Fills only visible input/textarea controls; skips hidden and honeypot fields.
- Types at 30–70ms per character. Never solves CAPTCHAs.
- Submit cascade: scroll → requestSubmit → MouseEvent click → Enter.
- Confirms via a non-analytics POST/AJAX 2xx response, not only a "thank you" string.
- Does not bypass logins or access controls.

Only use this against properties you are authorized to contact.
"""

from __future__ import annotations

import logging
import random
import re
import time
from typing import Any, Optional

from playwright.sync_api import Page, TimeoutError as PlaywrightTimeout
from playwright.sync_api import sync_playwright

import browser
import config
import optout
from collector import captcha_present, classify_field, dismiss_cookie_banner, goto_page, page_has_open_form

logger = logging.getLogger(__name__)

SUCCESS_RE = re.compile(
    r"thank you|thanks for|message (has been )?sent|we('ll| will) (be in touch|contact)|"
    r"successfully submitted|your (inquiry|message|request).*(received|sent)|"
    r"form submitted|we'll get back|"
    r"teşekkür|tesekkur|mesajınız.*(iletil|ulaş)|mesajiniz.*(iletil|ulas)|"
    r"alınmıştır|alinmistir|gönderildi|gonderildi|iletilmiştir|iletilmistir",
    re.I,
)

HONEYPOT_NAME_RE = re.compile(
    r"honeypot|fax|leave[-_ ]?blank|bot[-_ ]?field|website2|url2|"
    r"confirmemail|middle.?name|fax_number|botcheck|leaveempty|hp_|"
    r"company_url|zip2|address2",
    re.I,
)

CONSENT_RE = re.compile(
    r"kvkk|aydınlatma|aydinlatma|gizlilik|privacy|terms of|kullanım şart|"
    r"kullanim sart|okudum|kabul ediyorum|i agree|i have read|açık rıza|acik riza",
    re.I,
)

SUBMIT_NAME_RE = re.compile(
    r"send|submit|contact|enquire|inquire|gönder|gonder|ilet|başvur|basvur|"
    r"teklif|quote|message|get in touch|bize yaz",
    re.I,
)

REVEAL_RE = re.compile(
    r"get in touch|contact us|bize yaz|teklif al|request (a )?quote|"
    r"leave a message|mesaj bırak|mesaj birak|talk to us|iletişime",
    re.I,
)

SKIP_FRAME_RE = re.compile(
    r"recaptcha|hcaptcha|turnstile|youtube|vimeo|doubleclick|"
    r"facebook\.com/plugins|intercom|crisp\.chat|tidio\.|drift\.com|"
    r"tawk\.to|hotjar|googletagmanager",
    re.I,
)

WIDGET_IFRAME_RE = re.compile(
    r"hsforms\.com|formspree\.io|jotform\.|forms\.gle|docs\.google\.com/forms|"
    r"wufoo\.com|cognitoforms\.com|123formbuilder|forms\.office\.com|"
    r"web3forms\.com|getform\.io|usebasin\.com|formcarry\.com",
    re.I,
)

_NET_NOISE = (
    "google-analytics",
    "googletagmanager",
    "gtag/",
    "facebook.com/tr",
    "hotjar",
    "sentry.io",
    "clarity.ms",
    "doubleclick",
    "segment.io",
    "mixpanel",
    "amplitude",
    "newrelic",
    "bugsnag",
    "fullstory",
    "intercom.io",
    "intercomcdn",
    "hs-analytics",
    "hubspot.com/cs/",
    "cloudflareinsights",
    "recaptcha",
    "hcaptcha",
    "turnstile",
    "google.com/ccm",
    "adsystem",
    "shopifysvc.com",
    "/.well-known/shopify/monorail",
    "/api/collect",
    "/cart",
    "/localization",
    "maps.googleapis.com",
    "googleapis.com/$rpc",
)

IS_HONEYPOT_JS = """(e) => {
  if (!e) return true;
  const type = (e.getAttribute('type') || '').toLowerCase();
  if (['hidden', 'submit', 'button', 'image', 'file'].includes(type)) return true;
  const style = window.getComputedStyle(e);
  if (style.display === 'none' || style.visibility === 'hidden') return true;
  if (parseFloat(style.opacity) === 0) return true;
  const rect = e.getBoundingClientRect();
  if (rect.width < 2 || rect.height < 2) return true;
  if (rect.bottom < 0 || rect.right < 0 || rect.left > (window.innerWidth + 80)) return true;
  if (e.getAttribute('aria-hidden') === 'true') return true;
  if (e.tabIndex < 0 && (style.position === 'absolute' || style.position === 'fixed')) {
    if (Math.abs(parseFloat(style.left) || 0) > 2000 || Math.abs(parseFloat(style.top) || 0) > 2000) {
      return true;
    }
  }
  return false;
}"""

REQUEST_SUBMIT_JS = """() => {
  const forms = Array.from(document.querySelectorAll('form'));
  for (const f of forms) {
    const rect = f.getBoundingClientRect();
    if (rect.width < 2 && rect.height < 2) continue;
    if (typeof f.requestSubmit === 'function') { f.requestSubmit(); return true; }
  }
  return false;
}"""

MOUSE_CLICK_JS = """() => {
  const re = /send|submit|contact|enquire|inquire|gönder|gonder|ilet|başvur|basvur|teklif|quote|message/i;
  const pick = [];
  const walk = (root) => {
    root.querySelectorAll('button, input[type="submit"], [role="button"], .hs-button, a.button').forEach((e) => pick.push(e));
    root.querySelectorAll('*').forEach((e) => { if (e.shadowRoot) walk(e.shadowRoot); });
  };
  walk(document);
  const btn = pick.find((e) => {
    const label = ((e.innerText || e.value || e.getAttribute('aria-label') || '') + '').trim();
    const type = (e.getAttribute('type') || '').toLowerCase();
    return type === 'submit' || re.test(label);
  });
  if (!btn) return false;
  btn.scrollIntoView({behavior: 'instant', block: 'center'});
  btn.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true, view: window}));
  return true;
}"""

REQUEST_SUBMIT_FORM_JS = """(f) => {
  if (!f || typeof f.requestSubmit !== 'function') return false;
  f.requestSubmit();
  return true;
}"""

SUBMIT_BUTTON_ON_FORM_JS = """(f) => {
  if (!f || !f.querySelectorAll) return false;
  const sels = ['button[type=submit]', 'input[type=submit]', 'button:not([type])',
                '.hs-button', '.hs-submit', '[role=button]', 'button'];
  const re = /send|submit|contact|enquire|inquire|gönder|gonder|ilet|başvur|basvur|teklif|quote|message/i;
  for (const s of sels) {
    for (const b of f.querySelectorAll(s)) {
      const style = window.getComputedStyle(b);
      if (style.display === 'none' || style.visibility === 'hidden') continue;
      const rect = b.getBoundingClientRect();
      if (rect.width < 2 || rect.height < 2) continue;
      const type = (b.getAttribute('type') || '').toLowerCase();
      const tag = b.tagName.toLowerCase();
      const label = ((b.innerText || b.value || b.getAttribute('aria-label') || '') + '').trim();
      if (s === 'button' && tag === 'button' && type !== 'submit' && !re.test(label)) continue;
      b.scrollIntoView({behavior: 'instant', block: 'center'});
      b.click();
      return true;
    }
  }
  return false;
}"""

RADIO_RECOVER_JS = """() => {
  const r = document.querySelector('input[type=radio]:invalid, input[type=checkbox]:invalid');
  if (!r) return false;
  r.click();
  return true;
}"""

SELECT_RECOVER_JS = """() => Array.from(document.querySelectorAll('select')).find(
  (s) => s.validity && !s.validity.valid && !(s.value || '').trim()
) || null"""

TEXT_RECOVER_JS = """() => {
  const bad = Array.from(document.querySelectorAll('input, textarea')).find((e) => {
    if (e.hasAttribute('data-nv-seen')) return false;
    const tag = e.tagName.toLowerCase();
    const type = (e.getAttribute('type') || 'text').toLowerCase();
    if (tag !== 'textarea' && !['text', 'email', 'tel', 'url', 'search', 'number', ''].includes(type)) return false;
    if (!e.willValidate || e.disabled) return false;
    const style = window.getComputedStyle(e);
    if (style.display === 'none' || style.visibility === 'hidden') return false;
    const rect = e.getBoundingClientRect();
    if (rect.width < 2 || rect.height < 2) return false;
    if (!(e.validity && !e.validity.valid)) return false;
    if ((e.value || '').trim()) return false;
    e.setAttribute('data-nv-seen', '1');
    return true;
  });
  return bad || null;
}"""

NEUTRAL_OPTION_RE = re.compile(
    r"please (select|choose)|^select\b|^choose\b|^\s*[-–—]|not (specified|sure)|"
    r"prefer not|no preference|other|belirtmek istemiyorum|seçiniz|seciniz|"
    r"lütfen seç|diğer|diger|hiçbiri|hicbiri|^yok$|^none$|unspecified",
    re.I,
)


class FormNetWatcher:
    """Watch for a real form POST/AJAX — ignore analytics beacons.

    GET-form submit'leri ve thank-you yonlendirmeleri HICBIR POST uretmez;
    bu yuzden submit sonrasi "yeni URL'e ana-dokuman GET'i" de dogrulama
    sayilir. ``arm_navigation`` ile acilir, belirsiz tiklamalarda
    (``disable_navigation``) kapatilir ki sayfa ici link yanlis pozitif olmasin.
    """

    def __init__(self, page: Page) -> None:
        self.hit = False
        self.status: int | None = None
        self.url = ""
        self.via = ""
        self._page = page
        self._armed_url = ""
        self._expect_nav = False
        self._target: Any = None
        target: Any = None
        try:  # context seviyesi: yeni sekmede acilan POST da yakalanir
            target = page.context
        except Exception:  # noqa: BLE001
            target = None
        try:
            if target is not None:
                target.on("response", self._on_response)
            else:
                page.on("response", self._on_response)
        except Exception:  # noqa: BLE001
            target = page
            page.on("response", self._on_response)
        self._target = target if target is not None else page

    def arm_navigation(self) -> None:
        """Bu andan sonra YENI URL'e GET dokuman navigasyonu dogrulamadir."""
        self._expect_nav = True
        try:
            self._armed_url = (self._page.url or "").lower()
        except Exception:  # noqa: BLE001
            self._armed_url = ""

    def disable_navigation(self) -> None:
        """Belirsiz tiklama (or. sayfa ici 'a.button') icin nav saymayi kapat."""
        self._expect_nav = False

    def _on_response(self, response: Any) -> None:
        if self.hit:
            return
        try:
            request = response.request
            method = (request.method or "").upper()
            url = (request.url or "").lower()
            resource_type = str(getattr(request, "resource_type", "") or "").lower()
            code = int(response.status or 0)
            if method in {"POST", "PUT", "PATCH"}:
                if resource_type in {
                    "beacon",
                    "image",
                    "script",
                }:
                    return
                if resource_type and resource_type not in {"document", "fetch", "xhr"}:
                    return
                if any(tok in url for tok in _NET_NOISE):
                    return
                if 200 <= code < 300:
                    self.hit = True
                    self.status = code
                    self.url = request.url or ""
                    self.via = "post"
                    logger.info("Form network confirm %s %s", code, self.url[:120])
                return
            if (
                self._expect_nav
                and method == "GET"
                and resource_type == "document"
                and 200 <= code < 400
                and url
                and url != self._armed_url
                and not any(tok in url for tok in _NET_NOISE)
            ):
                self.hit = True
                self.status = code
                self.url = request.url or ""
                self.via = "nav"
                logger.info("Form navigation confirm %s %s", code, self.url[:120])
        except Exception:  # noqa: BLE001
            return

    def wait(self, seconds: float) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if self.hit:
                return True
            try:
                self._page.wait_for_timeout(150)
            except Exception:  # noqa: BLE001
                break
        return self.hit

    def close(self) -> None:
        try:
            self._target.remove_listener("response", self._on_response)
        except Exception:  # noqa: BLE001
            pass


def submit_lead(
    lead: dict[str, Any],
    *,
    page: Optional[Page] = None,
    headless: Optional[bool] = None,
    during_delay: Optional[Any] = None,
) -> dict[str, Any]:
    """Submit one lead. Manages its own browser if `page` is not provided."""
    if page is not None:
        return _submit_with_page(page, lead, during_delay=during_delay)

    headless = config.HEADLESS if headless is None else headless
    with sync_playwright() as playwright:
        chromium = browser.launch_browser(playwright, headless=headless)
        context = browser.submit_context(chromium)
        owned = browser.new_page(context)
        try:
            return _submit_with_page(owned, lead, during_delay=during_delay)
        finally:
            context.close()
            chromium.close()
            # KURAL 2 — KULLAN-AT: deneme bitti (başarılı/başarısız) → artıkları
            # da pkill ile imha et; bir sonraki deneme taze Chromium ile başlar.
            # Aktif Playwright surucusunu oldurme (kendi with sync_playwright
            # blogumuzun kapanisi bozulur) — yalnizca tarayici surecleri.
            browser.purge_chromium(include_driver=False)


def submit_leads(
    leads: list[dict[str, Any]],
    *,
    headless: Optional[bool] = None,
) -> list[dict[str, Any]]:
    """Submit many leads — her deneme KULLAN-AT tarayıcıyla (kural 2).

    Eski model tek tarayıcıyı tüm partide tutuyordu (RAM şişip sunucuyu
    kilitleyebiliyordu); artık her lead kendi taze Chromium'uyla çalışır ve
    deneme sonunda tamamen imha edilir. Aradaki gönderim gecikmesi
    ``_submit_with_page`` içinde uygulanır.
    """
    return [submit_lead(lead, headless=headless) for lead in leads]


def _fast_fail(lead: dict[str, Any]) -> bool:
    attempts = int(lead.get("submit_attempts") or 0)
    status = str(lead.get("status") or "")
    return attempts >= 1 or status in {"failed", "skipped_submit_failed"}


def _site_budget(lead: dict[str, Any] | None = None) -> float:
    if lead is not None and _fast_fail(lead):
        return min(30.0, float(getattr(config, "SUBMIT_FAST_FAIL_SECONDS", 15) or 15))
    return max(1.0, min(30.0, float(getattr(config, "SITE_TIMEOUT_SECONDS", 30) or 30)))


_CLICK_TRIGGER_JS = """
() => {
  const RE = /(contact|get in touch|teklif|iletişim|bize ulaşın|bize ulas|send message|book a call|demo|write to us|teklif al|mesaj bırak)/i;
  const els = document.querySelectorAll('button, a, div[role="button"], .btn, .modal-trigger, [aria-haspopup="dialog"], [data-toggle="modal"]');
  const hits = [];
  for (const e of els) {
    const t = (e.innerText || e.getAttribute('aria-label') || e.getAttribute('title') || '').trim();
    if (t && RE.test(t) && e.offsetParent !== null) hits.push(e);
    if (hits.length >= 12) break;
  }
  for (const e of hits) { try { e.click(); } catch (err) {} }
  return hits.length;
}
"""

_WIDGET_FRAME_SEL = (
    "iframe[src*='hsforms'], iframe[src*='typeform'], iframe[src*='jotform'], "
    "iframe[src*='calendly'], iframe[src*='docs.google.com/forms'], "
    "iframe[src*='forms.gle'], iframe[src*='wufoo'], iframe[src*='formspree'], "
    "iframe[src*='marketo'], iframe[src*='cognitoforms'], iframe[src*='web3forms']"
)


def _click_trigger_open(page: Any, wait_ms: int | None = None) -> bool:
    """Adım 2 — modal/pop-up click trigger engine (≤ TRIGGER_WAIT_MS budget)."""
    wait_ms = int(wait_ms or getattr(config, "TRIGGER_WAIT_MS", 1500) or 1500)
    try:
        clicked = int(page.evaluate(_CLICK_TRIGGER_JS) or 0)
    except Exception:  # noqa: BLE001
        return False
    if not clicked:
        return False
    selector = f"form input[type='email'], form textarea, {_WIDGET_FRAME_SEL}"
    try:
        page.wait_for_selector(selector, timeout=wait_ms)
        return True
    except Exception:  # noqa: BLE001
        return False


def _frame_or_shadow_form_present(page: Any) -> bool:
    """Adım 3 — widget iframes + shadow DOM piercing form probe."""
    try:
        if page.locator(_WIDGET_FRAME_SEL).count() > 0:
            return True
    except Exception:  # noqa: BLE001
        pass
    try:
        for frame in page.frames:
            try:
                if frame.locator("form input[type='email'], form textarea").count() > 0:
                    return True
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        pass
    try:
        if page.evaluate(
            "() => { const walk = (r) => {"
            " if (r.querySelector && r.querySelector('form, input[type=email], textarea')) return true;"
            " const roots = r.querySelectorAll ? Array.from(r.querySelectorAll('*')) : [];"
            " for (const e of roots) { if (e.shadowRoot && walk(e.shadowRoot)) return true; }"
            " return false; };"
            " return walk(document); }"
        ):
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _rescue_open_form(
    page: Any,
    result: dict[str, Any],
    lead: dict[str, Any],
    form_url: str,
    cap_ms: int,
) -> str | None:
    """Return the form URL to continue with, or None (skip / handoff set)."""
    # Adım 2 — click modal triggers in the already-open tab (no new RAM).
    if _click_trigger_open(page) and (page_has_open_form(page) or _frame_or_shadow_form_present(page)):
        result.setdefault("rescued", "modal_trigger")
        return form_url
    if _frame_or_shadow_form_present(page):
        result.setdefault("rescued", "frame_or_shadow")
        return form_url
    # Adım 1/4/5 — lightweight httpx scan (never touches the submit quota).
    try:
        import form_extractor

        scan = form_extractor.scan_domain_light(str(lead.get("url") or form_url))
        match = form_extractor.ScanMatch.from_analysis(
            scan, str(lead.get("url") or form_url)
        )
    except Exception:  # noqa: BLE001
        logger.exception("form rescue scan failed for %s", lead.get("url"))
        return None
    if match.mode == "mailto" and getattr(config, "MAILTO_HANDOFF", True):
        result["status"] = "mailto_extracted"
        result["contact_emails"] = match.mailtos
        result.pop("error", None)
        logger.info("mailto_extracted handoff %s -> %s", lead.get("url"), match.mailtos)
        return None
    if match.mode == "ajax" and getattr(config, "AJAX_POST_ENABLED", True) and match.endpoints:
        try:
            import form_extractor

            values = _sender_values(
                str(lead.get("value_proposition") or ""), str(lead.get("form_subject") or "")
            )
            endpoint = match.endpoints[0]
            payload = form_extractor.merge_payload(
                form_extractor.extract_hidden_payload(scan.get("html") or "", endpoint), values
            )
            status_code = form_extractor.post_synthetic(endpoint, payload)
            logger.info("AJAX synthetic POST %s -> %s", endpoint, status_code)
            if 200 <= status_code < 300:
                result["status"] = "submitted_unconfirmed"
                result["submitted_url"] = endpoint
                result["submitted_kind"] = "ajax_endpoint"
                result.pop("error", None)
                return None
        except Exception:  # noqa: BLE001
            logger.exception("ajax rescue failed for %s", lead.get("url"))
    if match.mode in {"direct", "widget", "shadow"} and match.candidate_url:
        cand = match.candidate_url
        if cand.rstrip("/") == form_url.rstrip("/"):
            return None
        try:
            goto_page(page, cand, cap_ms)
        except Exception:  # noqa: BLE001
            return None
        dismiss_cookie_banner(page)
        if _click_trigger_open(page) or page_has_open_form(page) or _frame_or_shadow_form_present(page):
            result["contact_form"] = {"found": True, "page_url": cand, "rescued": "depth2"}
            result["final_url"] = cand
            return cand
    return None


def _submit_with_page(
    page: Page,
    lead: dict[str, Any],
    *,
    during_delay: Optional[Any] = None,
) -> dict[str, Any]:
    result = dict(lead)
    form_meta = lead.get("contact_form") or {}
    form_url = form_meta.get("page_url") or lead.get("final_url") or lead.get("url")

    if optout.is_url_opted_out(str(lead.get("url") or form_url or "")):
        logger.info("Skipping submit for %s (unsubscribed)", lead.get("url"))
        result["status"] = "skipped_unsubscribed"
        return result

    if lead.get("captcha_detected") or form_meta.get("found") is not True:
        if lead.get("captcha_detected"):
            logger.info("Skipping submit for %s (captcha_detected)", lead.get("url"))
            result["status"] = "skipped_captcha"
            # ÇİFT MOTOR: ana hat kilitlemez/atlamaz — hedef captcha_queue'ya
            # anında yazılır; free_captcha_worker (max 2) arka planda tüketir.
            result["route_to"] = _enqueue_background_captcha(
                lead, reason="submitter_captcha_detected"
            )
            return result
        # Upstream said "no form" — one cheap httpx scan before any skip
        # verdict (quota-isolated: mailto / ajax / depth-2 candidate URL).
        try:
            import form_extractor

            _rescued = form_extractor.rescue_scan_verdict(lead)
        except Exception:  # noqa: BLE001
            _rescued = None
        if _rescued is not None and str(_rescued.get("status")) in {
            "mailto_extracted",
            "submitted_unconfirmed",
        }:
            result.update(_rescued)
            return result
        _cf = (_rescued or {}).get("contact_form") or {}
        if _cf.get("found"):
            result.update(_rescued or {})
            lead = result
            form_meta = _cf
            form_url = _cf.get("page_url") or form_url
            logger.info("Rescued contact URL for %s -> %s", lead.get("url"), form_url)
        else:
            logger.info("Skipping submit for %s (no_contact_form)", lead.get("url"))
            result["status"] = "skipped_no_contact_form"
            return result

    if lead.get("audience") == "enterprise":
        import enterprise_forms
        return enterprise_forms.submit(page, lead)

    # FORMLINK GUARD (musteri hatti): musteriye giden link olmadan form gonderme.
    # Artik birincil kanal WEB SOHBET (WEBCHAT_PUBLIC_URL); t.me yalnizca gecis
    # donemi yedegi. Ikisi de yoksa fail-closed skip edilir — tiklanamayan
    # mesaj kuyruk yakiti yakar, donus sifir olur.
    # MUSTERI HATTI KAPISI: musteriye giden link artik WEB sohbet (Oracle VM).
    # t.me yalnizca gecis donemi yedegi; ikisi de yoksa form GONDERILMEZ (fail-closed).
    try:
        live_link = config.require_live_customer_link(lead.get("telegram_start") or "")
    except RuntimeError:
        result["status"] = "skipped_no_telegram_link"
        result["error"] = (
            "Canli musteri linki eksik: WEBCHAT_PUBLIC_URL (web sohbet) ayarlayin; "
            "gecis donemi icin TELEGRAM_BOT_USERNAME yeterli."
        )
        logger.warning("Skipping submit for %s (no_customer_link)", lead.get("url"))
        return result
    if not (live_link.startswith("http://") or live_link.startswith("https://")):
        result["status"] = "skipped_no_telegram_link"
        result["error"] = "Canli musteri linki uretilemedi — bos mesajla firma yakma."
        logger.warning("Skipping submit for %s (no_customer_link)", lead.get("url"))
        return result

    message = with_demo_line((lead.get("value_proposition") or "").strip())
    if not message:
        result["status"] = "skipped_no_pitch"
        result["error"] = "No value proposition to send"
        return result
    if "STOP" not in message and "Unsubscribe" not in message:
        message = f"{message} {optout.form_courtesy_line(turkish=False)}"
    subject = (lead.get("form_subject") or "").strip()

    busy_start = time.monotonic()
    paused = 0.0
    # KURAL 3 — 30 sn HARD WALL: gönderim denemesinin duvar-saati tavanı.
    # Site 30 sn'de yanıt vermez/kilitlenirse SİSTEM BEKLEMEZ: iptal, karantina
    # ve sıradaki taze lead (pipeline'daki _arm_hard_kill bunu kesinleştirir).
    hard_s = max(0.1, float(getattr(config, "SUBMIT_HARD_TIMEOUT_SECONDS", 30.0) or 30.0))
    budget = min(_site_budget(lead), hard_s)
    fast = _fast_fail(lead)

    def wall_left() -> float:
        return hard_s - (time.monotonic() - busy_start)

    def wall_guard() -> None:
        """Duvar-saati dolduysa anında iptal — asla soğumaya/beklemeye geçme."""
        if wall_left() <= 0:
            raise TimeoutError(f"hard_timeout: {int(round(hard_s))}s wall clock")

    def busy_used() -> float:
        return time.monotonic() - busy_start - paused

    def pause(fn: Any) -> None:
        nonlocal paused
        t0 = time.monotonic()
        try:
            fn()
        finally:
            paused += time.monotonic() - t0

    watcher: FormNetWatcher | None = None
    last_field: list[Any] = []
    try:
        if fast:
            logger.info("Fast-fail %.0fs window for %s", budget, lead.get("url"))
        # FAIL-FAST: Max 10 saniye timeout (takilan/yanit vermeyen sitelerde vakit kaybetme)
        # KURAL 3: navigation bütçesi kalan duvar-saatiyle de sınırlıdır.
        cap_ms = max(1_000, min(int(budget * 1000), 10_000,
                                int(max(1.0, wall_left()) * 1000)))
        try:
            page.set_default_timeout(cap_ms)
            page.set_default_navigation_timeout(cap_ms)
        except Exception:  # noqa: BLE001
            pass
        goto_page(page, form_url, cap_ms)
        wall_guard()
        dismiss_cookie_banner(page)
        # Enterprise pages (heavy JS application forms) need a wider fingerprint
        # window so a dynamic form is not misread as "no form on page".
        ent_ms = int(lead.get("_enterprise_fingerprint_ms") or 0)
        if not page_has_open_form(
            page, timeout_ms=ent_ms if ent_ms else None
        ):
            # Adım 1/2/3/4/5 — rescue before the skip verdict (Oracle $0 guard):
            # modal triggers → iframe/shadow scan → httpx depth-2 → ajax/mailto.
            rescued_url = _rescue_open_form(page, result, lead, form_url, cap_ms)
            if rescued_url:
                form_url = rescued_url
            elif result.get("status") == "mailto_extracted":
                return result
            else:
                result["status"] = "skipped_no_open_form"
                result["error"] = "DOM fingerprint: no form/email in 2s"
                logger.info("Fingerprint miss on submit %s — next site", lead.get("url"))
                return result
        _wait_widgets(page)
        if captcha_present(page):
            result["status"] = "skipped_captcha"
            result["captcha_detected"] = True
            logger.warning("CAPTCHA on %s — routing to background queue", form_url)
            # ÇİFT MOTOR: sayfa kapatılmaz/lead atılmaz — arka plan kuyruğuna.
            result["route_to"] = _enqueue_background_captcha(
                {**lead, "url": form_url}, reason="submitter_page_captcha"
            )
            return result
        if busy_used() > budget:
            raise TimeoutError("site budget before fill")
        wall_guard()

        filled = _fill_form(page, message, subject=subject, last_field=last_field)
        if filled < 2 and not fast:
            _reveal_widgets(page)
            dismiss_cookie_banner(page)
            filled = max(filled, _fill_form(page, message, subject=subject, last_field=last_field))
        if filled < 2:
            filled = max(filled, _fill_formless(page, message, subject=subject, last_field=last_field))
        _tick_consent(page)
        if getattr(config, "FORM_SMART_FILL", True):
            filled += _tick_required_radios(page) or 0
        if filled == 0 and getattr(config, "FORM_FILL_RELOAD", True) and wall_left() > 12.0:
            # SELECTOR YENILEME: tek reload + taze DOM ile ikinci eslesme turu
            # (43 'could not map any visible form fields' vakasinin kurtarma yolu).
            try:
                logger.info("Fill rescue reload for %s", lead.get("url"))
                goto_page(page, form_url, cap_ms)
                _wait_widgets(page)
                _reveal_widgets(page)
                dismiss_cookie_banner(page)
                filled = _fill_form(page, message, subject=subject, last_field=last_field)
                if filled < 2:
                    filled = max(
                        filled,
                        _fill_formless(page, message, subject=subject, last_field=last_field),
                    )
                _tick_consent(page)
                if getattr(config, "FORM_SMART_FILL", True):
                    filled += _tick_required_radios(page) or 0
            except Exception:  # noqa: BLE001
                logger.debug("Fill rescue reload failed", exc_info=True)
        if filled == 0:
            result["status"] = "skipped_submit_failed"
            result["error"] = "Could not map any visible form fields"
            return result

        needed = 0.0 if fast else delay_seconds_for(lead)
        # KURAL 3: jitter bekleme de 30 sn duvar-saatine sayılır — site asla
        # duvar-saatinin ötesinde bekletilmez.
        needed = min(float(needed), max(0.0, wall_left() - 1.0))
        jitter_started = time.monotonic()
        if during_delay and needed > 8:
            def _safe_prefetch() -> None:
                try:
                    during_delay()
                except Exception:
                    logger.exception("during_delay callback failed")

            pause(_safe_prefetch)
        remaining = needed - (time.monotonic() - jitter_started)
        if remaining > 0:
            logger.info("Waiting %.1fs more before submit", remaining)
            pause(lambda: time.sleep(remaining))

        wall_guard()
        if busy_used() > budget:
            raise TimeoutError("site budget before click")

        watcher = FormNetWatcher(page)
        # GET-form/thanks yonlendirmesi: POST gorunmese de nav dogrulamasi sayilir.
        watcher.arm_navigation()
        clicked = _submit_cascade(page, watcher, last_field)
        success_dom = _looks_successful(page)
        net = bool(watcher.hit)
        if not net:
            # KURAL 3: onay bekleyişi de kalan duvar-saatini aşamaz.
            watcher.wait(max(0.5, min(2.5, wall_left())))
            net = bool(watcher.hit)
            success_dom = success_dom or _looks_successful(page)
        if not net and not success_dom and wall_left() > 6.0 and getattr(
            config, "FORM_INVALID_RECOVERY", True
        ):
            # Tik gerceklesmediyse/validation acti: gecersiz zorunlu alanlari
            # tamamla ve cascade'i TEK kez tekrarla (bounded).
            try:
                fixed = _fix_invalid_required(page, last_field=last_field)
            except Exception:  # noqa: BLE001
                fixed = 0
            if fixed:
                _tick_consent(page)
                if getattr(config, "FORM_SMART_FILL", True):
                    _tick_required_radios(page)
                logger.info("Invalid-field recovery (%s fix) — cascade tekrari", fixed)
                _submit_cascade(page, watcher, last_field)
                watcher.wait(max(0.5, min(2.2, wall_left())))
                net = bool(watcher.hit)
                success_dom = success_dom or _looks_successful(page)
        if not net and not success_dom:
            # Tek ek bekleme turu: yavas POST / gec gelen tesekkur metni icin.
            extra = min(6.0, max(0.0, wall_left() - 1.5))
            if extra >= 1.0:
                watcher.wait(extra)
                net = bool(watcher.hit)
                success_dom = success_dom or _looks_successful(page)

        result["submit_fields_filled"] = filled
        result["submitted_url"] = form_url
        result["error"] = None
        if net:
            result["status"] = "submitted_confirmed"
            logger.info(
                "Form post finished for %s status=%s net=%s dom=%s",
                lead.get("url"),
                result["status"],
                net,
                success_dom,
            )
            return result
        if success_dom:
            result["status"] = "skipped_submit_failed"
            result["error"] = "DOM success without network confirmation"
            logger.info("DOM success without network confirmation for %s", lead.get("url"))
            return result
        if not clicked:
            result["status"] = "skipped_submit_failed"
            result["error"] = "No visible submit control found"
            return result
        # Click happened but no POST and no thank-you — do not burn the hourly cap.
        result["status"] = "skipped_submit_failed"
        result["error"] = "Submit click did not produce a form POST or thank-you"
        logger.info("Unconfirmed click for %s — not counting as submitted", lead.get("url"))
        return result
    except PlaywrightTimeout as exc:
        logger.warning("Timeout submitting %s: %s", lead.get("url"), exc)
        result["status"] = "skipped_submit_failed"
        result["error"] = f"timeout: {exc}"
        if wall_left() <= 0:
            result["hard_timeout"] = True
        return result
    except TimeoutError as exc:
        logger.warning("Site budget submitting %s: %s", lead.get("url"), exc)
        result["status"] = "skipped_submit_failed"
        result["error"] = f"timeout: {exc}"
        if "hard_timeout" in str(exc) or wall_left() <= 0:
            result["hard_timeout"] = True
        return result
    except Exception as exc:  # noqa: BLE001
        logger.exception("Submit failed for %s", lead.get("url"))
        result["status"] = "skipped_submit_failed"
        result["error"] = str(exc)
        if wall_left() <= 0:
            result["hard_timeout"] = True
        return result
    finally:
        if watcher is not None:
            watcher.close()
        # KALAN DUVAR-SAATİ: sayfa sıfırlama bile 30 sn'yi aşamaz.
        _release_page(page, timeout_ms=int(min(5_000, max(500, wall_left() * 1000))))


def _release_page(page: Page, *, timeout_ms: int = 5_000) -> None:
    try:
        page.goto("about:blank", wait_until="domcontentloaded", timeout=timeout_ms)
    except Exception:  # noqa: BLE001
        pass


def _wait_widgets(page: Page) -> None:
    try:
        page.wait_for_selector(
            "iframe[src*='hsforms'], iframe[src*='formspree'], iframe[src*='jotform'], "
            "form input, form textarea, textarea, input[type='email']",
            timeout=4_000,
        )
    except Exception:  # noqa: BLE001
        pass
    try:
        page.wait_for_timeout(400)
    except Exception:  # noqa: BLE001
        pass


def _reveal_widgets(page: Page) -> None:
    """Open an in-page contact widget/tab — never follow a new navigation."""
    for scope in _scopes(page):
        try:
            loc = scope.get_by_role("button", name=REVEAL_RE)
            if loc.count() and loc.first.is_visible():
                loc.first.click(timeout=1_800)
                page.wait_for_timeout(700)
                logger.info("Opened in-page contact widget")
                return
        except Exception:  # noqa: BLE001
            continue
        try:
            loc = scope.get_by_role("tab", name=REVEAL_RE)
            if loc.count() and loc.first.is_visible():
                loc.first.click(timeout=1_800)
                page.wait_for_timeout(700)
                return
        except Exception:  # noqa: BLE001
            continue
        try:
            links = scope.get_by_role("link", name=REVEAL_RE)
            n = min(links.count(), 4)
            for i in range(n):
                href = (links.nth(i).get_attribute("href") or "").strip().lower()
                if href.startswith("#") or href.startswith("javascript:"):
                    links.nth(i).click(timeout=1_800)
                    page.wait_for_timeout(700)
                    return
        except Exception:  # noqa: BLE001
            continue


def _scopes(page: Page):
    widgets: list[Any] = []
    others: list[Any] = []
    for frame in page.frames:
        url = (frame.url or "").lower()
        if not url or SKIP_FRAME_RE.search(url):
            continue
        if frame == page.main_frame:
            continue
        if WIDGET_IFRAME_RE.search(url):
            widgets.append(frame)
        else:
            others.append(frame)
    for frame in widgets:
        yield frame
    yield page

    for frame in others:
        yield frame


def _type_value(page: Page, el: Any, value: str, last_field: list[Any] | None = None) -> bool:
    try:
        el.scroll_into_view_if_needed(timeout=1500)
        el.click(timeout=2000)
        page.wait_for_timeout(random.randint(120, 380))
        el.fill("")
        el.type(value, delay=random.randint(32, 68))
        if last_field is not None:
            last_field.clear()
            last_field.append(el)
        return True
    except Exception:  # noqa: BLE001
        try:
            el.evaluate(
                """(e, v) => {
                    e.focus();
                    e.value = v;
                    e.dispatchEvent(new Event('input', { bubbles: true }));
                    e.dispatchEvent(new Event('change', { bubbles: true }));
                }""",
                value,
            )
            if last_field is not None:
                last_field.clear()
                last_field.append(el)
            return True
        except Exception:  # noqa: BLE001
            return False


def _fill_form(
    page: Page,
    message: str,
    *,
    subject: str = "",
    last_field: list[Any] | None = None,
) -> int:
    filled = 0
    for scope in _scopes(page):
        n = _fill_controls(
            page,
            scope.locator("form input, form textarea, form select"),
            message,
            subject,
            last_field=last_field,
        )
        filled = max(filled, n)
        if filled >= 2:
            return filled
        n = _fill_controls(
            page,
            scope.locator("[role='form'] input, [role='form'] textarea, [role='textbox']"),
            message,
            subject,
            last_field=last_field,
        )
        filled = max(filled, n)
        if filled >= 2:
            return filled
    return filled


def _fill_formless(
    page: Page,
    message: str,
    *,
    subject: str = "",
    last_field: list[Any] | None = None,
) -> int:
    filled = 0
    for scope in _scopes(page):
        n = _fill_controls(
            page,
            scope.locator("input:visible, textarea:visible, [contenteditable='true']"),
            message,
            subject,
            last_field=last_field,
        )
        filled = max(filled, n)
        if filled >= 2:
            return filled
    return filled


def with_demo_line(message: str) -> str:
    """Gonderilen form METNINE canli demo satiri ekle (idempotent).

    Musteri formu doldurur ama demoyu gormezdi (canli ariza 2026-10-14):
    config.customer_demo_link() tanimliysa mesajin SONUNA kendi satirinda,
    tiklanabilir /demo adresi eklenir. Ayni link metinde zaten varsa dokunulmaz.
    """
    text = (message or "").strip()
    link = config.customer_demo_link()
    if not text or not link or link in text:
        return text
    return f"{text}\nCanlı demo sayfası: {link}"


def _sender_values(message: str, subject: str) -> dict[str, str]:
    sender = config.sender_payload()
    full = (sender.get("name") or "").strip()
    parts = full.split(None, 1)
    first = parts[0] if parts else full
    last = parts[1] if len(parts) > 1 else (parts[0] if parts else "")
    return {
        "name": full,
        "first_name": first,
        "last_name": last,
        "email": sender.get("email") or "",
        "company": sender.get("company") or "",
        "phone": sender.get("phone") or "",
        "website": sender.get("website") or "",
        "subject": subject or sender.get("subject") or "",
        "message": with_demo_line(message),
    }


def _fill_controls(
    page: Page,
    controls: Any,
    message: str,
    subject: str,
    *,
    last_field: list[Any] | None = None,
) -> int:
    values = _sender_values(message, subject)

    try:
        count = min(controls.count(), 40)
    except Exception:  # noqa: BLE001
        return 0
    filled = 0
    used_purposes: set[str] = set()

    for i in range(count):
        el = controls.nth(i)
        try:
            if not el.is_visible():
                continue
            try:
                if el.evaluate(IS_HONEYPOT_JS):
                    continue
            except Exception:  # noqa: BLE001
                continue
            el_type = (el.get_attribute("type") or "text").lower()
            if el_type in {"hidden", "submit", "button", "image", "file", "checkbox", "radio"}:
                continue
            name = el.get_attribute("name") or el.get_attribute("id") or ""
            if HONEYPOT_NAME_RE.search(name):
                logger.info("Skipping honeypot field %s", name)
                continue
            autocomplete = el.get_attribute("autocomplete") or ""
            placeholder = el.get_attribute("placeholder") or ""
            contenteditable = (el.get_attribute("contenteditable") or "").lower()
            label = ""
            try:
                label = el.evaluate(
                    """(e) => {
                        if (e.id) {
                          const lab = document.querySelector(`label[for="${CSS.escape(e.id)}"]`);
                          if (lab) return lab.innerText || '';
                        }
                        const parent = e.closest('label');
                        return parent ? (parent.innerText || '') : '';
                    }"""
                ) or ""
            except Exception:  # noqa: BLE001
                label = ""

            tag = ""
            try:
                tag = el.evaluate("e => e.tagName.toLowerCase()")
            except Exception:  # noqa: BLE001
                tag = "input"
            if tag == "select":
                if not getattr(config, "FORM_SMART_FILL", True):
                    continue
                # Zorunlu select bos kalirsa HTML5 validation submit'i sessizce
                # bloke eder ("click did not produce POST"larin bir kismi).
                if not _is_required(el):
                    continue
                if _select_neutral_option(el):
                    filled += 1
                continue
            kind = "textarea" if tag == "textarea" else el_type
            if contenteditable == "true" and tag not in {"input", "textarea"}:
                kind = "textarea"
            purpose = classify_field(
                name,
                kind,
                placeholder,
                f"{label} {autocomplete}",
            )
            if tag not in {"input", "textarea", "select"} and contenteditable == "true":
                purpose = purpose or "message"
            if not purpose or purpose in used_purposes:
                continue
            value = values.get(purpose) or ""
            if not value:
                continue
            if contenteditable == "true" and tag not in {"input", "textarea"}:
                try:
                    el.click(timeout=1500)
                    el.evaluate(
                        """(e, v) => {
                            e.focus();
                            e.innerText = v;
                            e.dispatchEvent(new Event('input', { bubbles: true }));
                        }""",
                        value,
                    )
                    used_purposes.add(purpose)
                    filled += 1
                    if last_field is not None:
                        last_field.clear()
                        last_field.append(el)
                    continue
                except Exception:  # noqa: BLE001
                    continue
            if not _type_value(page, el, value, last_field=last_field):
                continue
            used_purposes.add(purpose)
            filled += 1
        except Exception as exc:  # noqa: BLE001
            logger.debug("Skipping field %s: %s", i, exc)
            continue

    if "message" not in used_purposes:
        for scope in _scopes(page):
            areas = scope.locator("textarea:visible")
            try:
                n = min(areas.count(), 5)
            except Exception:  # noqa: BLE001
                continue
            for i in range(n):
                area = areas.nth(i)
                try:
                    if not area.is_visible() or area.evaluate(IS_HONEYPOT_JS):
                        continue
                    if _type_value(page, area, message, last_field=last_field):
                        filled += 1
                        return filled
                except Exception:  # noqa: BLE001
                    continue
    return filled


def _tick_consent(page: Page) -> None:
    """Check visible KVKK/privacy boxes only — never captcha widgets."""
    for scope in _scopes(page):
        boxes = scope.locator("form input[type='checkbox'], input[type='checkbox']:visible")
        try:
            n = min(boxes.count(), 12)
        except Exception:  # noqa: BLE001
            continue
        for i in range(n):
            el = boxes.nth(i)
            try:
                if not el.is_visible():
                    continue
                name = el.get_attribute("name") or el.get_attribute("id") or ""
                if HONEYPOT_NAME_RE.search(name):
                    continue
                label = ""
                try:
                    label = el.evaluate(
                        """(e) => {
                            const id = e.id;
                            if (id) {
                              const lab = document.querySelector(`label[for="${CSS.escape(id)}"]`);
                              if (lab) return lab.innerText || '';
                            }
                            const parent = e.closest('label');
                            return parent ? (parent.innerText || '') : (e.getAttribute('aria-label') || '');
                        }"""
                    ) or ""
                except Exception:  # noqa: BLE001
                    label = ""
                blob = f"{name} {label}"
                if not CONSENT_RE.search(blob):
                    continue
                if el.is_checked():
                    continue
                el.check(timeout=1500)
                logger.info("Ticked consent checkbox %s", name or label[:40])
            except Exception:  # noqa: BLE001
                continue


def _form_handle(last_field: list[Any]) -> Any | None:
    """Doldurdugumuz kontrolun ait oldugu FORM'un handle'i (dogru hedefleme)."""
    if not last_field:
        return None
    try:
        handle = last_field[0].evaluate_handle(
            "e => (e.form || (e.closest ? e.closest('form') : null))"
        )
    except Exception:  # noqa: BLE001
        return None
    try:
        return handle.as_element() if handle is not None else None
    except Exception:  # noqa: BLE001
        return None


def _is_required(el: Any) -> bool:
    try:
        return bool(
            el.evaluate("e => !!(e.required || e.getAttribute('aria-required') === 'true')")
        )
    except Exception:  # noqa: BLE001
        return False


def _pick_select_option(options: list[dict[str, Any]]) -> int:
    """Zorunlu select icin submit'i bloke etmeyen GERCEK secenek (DOM index).

    Placeholder (value bos) secenek HTML5 'required' kilidini ACMAZ; atlanir.
    Notr etiketli ('Other'/'Diger'/'Prefer not to say') varsa o tercih edilir.
    """
    first = -1
    for opt in options:
        if not isinstance(opt, dict):
            continue
        value = str(opt.get("value") or "")
        label = str(opt.get("label") or "")
        if not value or bool(opt.get("disabled")):
            continue
        if NEUTRAL_OPTION_RE.search(label):
            return int(opt.get("i", -1))
        if first < 0:
            first = int(opt.get("i", -1))
    return first


def _select_neutral_option(el: Any) -> bool:
    """Bos zorunlu select'e notr secenek sec (validation kilidini acar)."""
    try:
        options = el.evaluate(
            """(e) => Array.from(e.options || []).map((o) => ({
                i: o.index,
                value: o.value,
                label: (o.label || o.text || '').trim(),
                disabled: !!o.disabled,
            }))"""
        )
    except Exception:  # noqa: BLE001
        return False
    idx = _pick_select_option(options if isinstance(options, list) else [])
    if idx < 0:
        return False
    try:
        el.select_option(index=int(idx), timeout=1500)
        logger.info("Required select dolduruldu (notr secenek)")
        return True
    except Exception:  # noqa: BLE001
        return False


def _tick_required_radios(page: Page) -> int:
    """Bos zorunlu radio/checkbox gruplarini isaretle (submit'i bloke ediyorlardi)."""
    n = 0
    for scope in _scopes(page):
        for _ in range(4):
            try:
                if not scope.evaluate(RADIO_RECOVER_JS):
                    break
                n += 1
                logger.info("Ticked required radio/checkbox")
            except Exception:  # noqa: BLE001
                break
        if n:
            break
    return n


def _fix_invalid_required(page: Page, *, last_field: list[Any] | None = None) -> int:
    """Tik sonrasi gecersiz-zorunlu alanlari tamamla (validation kilidini acar)."""
    values = _sender_values("", "")
    fixed = 0
    for scope in _scopes(page):
        for _ in range(4):
            try:
                if not scope.evaluate(RADIO_RECOVER_JS):
                    break
                fixed += 1
            except Exception:  # noqa: BLE001
                break
        try:
            handle = scope.evaluate_handle(SELECT_RECOVER_JS)
            el = handle.as_element() if handle is not None else None
            if el is not None and _select_neutral_option(el):
                fixed += 1
        except Exception:  # noqa: BLE001
            pass
        for _ in range(4):
            el = None
            try:
                handle = scope.evaluate_handle(TEXT_RECOVER_JS)
                el = handle.as_element() if handle is not None else None
            except Exception:  # noqa: BLE001
                el = None
            if el is None:
                break
            try:
                kind = (el.get_attribute("type") or "text").lower()
            except Exception:  # noqa: BLE001
                break
            val = values.get({"email": "email", "tel": "phone", "url": "website"}.get(kind, "")) or ""
            if not val or not _type_value(page, el, val, last_field=last_field):
                continue
            fixed += 1
        if fixed:
            break
    return fixed


def _find_submit_button(page: Page) -> Any | None:
    selectors = (
        "form button[type='submit']",
        "form input[type='submit']",
        "button[type='submit']",
        "input[type='submit']",
        ".hs-button, .hs-submit, [data-submit], [name='submit']",
    )
    for scope in _scopes(page):
        for sel in selectors:
            loc = scope.locator(sel)
            try:
                n = min(loc.count(), 6)
            except Exception:  # noqa: BLE001
                continue
            for i in range(n):
                btn = loc.nth(i)
                try:
                    if btn.is_visible():
                        return btn
                except Exception:  # noqa: BLE001
                    continue
        try:
            loc = scope.get_by_role("button", name=SUBMIT_NAME_RE)
            if loc.count() and loc.first.is_visible():
                return loc.first
        except Exception:  # noqa: BLE001
            continue
    return None


def _scroll_focus(page: Page, btn: Any) -> None:
    try:
        btn.evaluate("e => e.scrollIntoView({behavior: 'instant', block: 'center'})")
        page.wait_for_timeout(1500)
        btn.focus()
    except Exception:  # noqa: BLE001
        try:
            page.wait_for_timeout(400)
        except Exception:  # noqa: BLE001
            pass


def _submit_cascade(page: Page, watcher: FormNetWatcher, last_field: list[Any]) -> bool:
    """A0 form-kapsamli requestSubmit/button, A requestSubmit, B click, C Enter.

    Her adim oncesi ``arm_navigation`` cagrilir; boylece GET-form submit'i ve
    thank-you yonlendirmesi de dogrulama sayilir. Belirsiz JS tiklama adiminda
    (sayfa ici 'a.button' olabilir) nav sayimi kapatilir — yanlis pozitif yok.
    """
    form_el = _form_handle(last_field)
    btn = _find_submit_button(page)
    if btn is not None:
        _scroll_focus(page, btn)

    # A0 — DOLDURDUGUMUZ formu hedefle: sayfadaki baska bir formu (newsletter,
    # arama kutusu) tetiklemek yerine dogru forma gonder.
    if form_el is not None:
        for act in ("requestSubmit", "button"):
            try:
                watcher.arm_navigation()
                if act == "requestSubmit":
                    ok = form_el.evaluate(REQUEST_SUBMIT_FORM_JS)
                else:
                    ok = form_el.evaluate(SUBMIT_BUTTON_ON_FORM_JS)
                if ok:
                    logger.info("Submit cascade A0 scoped %s", act)
                    if watcher.wait(1.8):
                        return True
            except Exception:  # noqa: BLE001
                continue

    # A — requestSubmit (does not skip React/Vue listeners the way form.submit() does)
    for scope in _scopes(page):
        try:
            watcher.arm_navigation()
            if scope.evaluate(REQUEST_SUBMIT_JS):
                logger.info("Submit cascade A requestSubmit")
                if watcher.wait(1.8):
                    return True
                break
        except Exception:  # noqa: BLE001
            continue

    # B — MouseEvent click (and Playwright click as a sibling, not HTMLFormElement.submit)
    clicked = False
    if btn is not None:
        try:
            watcher.arm_navigation()
            btn.evaluate(
                """(e) => {
                    e.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true, view: window}));
                }"""
            )
            clicked = True
            logger.info("Submit cascade B MouseEvent")
            if watcher.wait(1.8):
                return True
        except Exception:  # noqa: BLE001
            pass
        try:
            watcher.arm_navigation()
            btn.click(timeout=3000, force=True)
            clicked = True
            logger.info("Submit cascade B force click")
            if watcher.wait(1.8):
                return True
        except Exception:  # noqa: BLE001
            pass
    for scope in _scopes(page):
        try:
            # Sayfa ici link olabilir: nav dogrulamasi bu adimda kapali.
            watcher.disable_navigation()
            if scope.evaluate(MOUSE_CLICK_JS):
                clicked = True
                logger.info("Submit cascade B JS button click")
                if watcher.wait(1.8):
                    return True
                break
        except Exception:  # noqa: BLE001
            continue

    # C — Enter on the last filled control
    if last_field:
        try:
            watcher.arm_navigation()
            last_field[0].focus()
            last_field[0].press("Enter")
            clicked = True
            logger.info("Submit cascade C Enter")
            if watcher.wait(1.8):
                return True
        except Exception:  # noqa: BLE001
            try:
                watcher.arm_navigation()
                page.keyboard.press("Enter")
                clicked = True
                if watcher.wait(1.8):
                    return True
            except Exception:  # noqa: BLE001
                pass
    return clicked or watcher.hit


def _looks_successful(page: Page) -> bool:
    try:
        url = (page.url or "").lower()
        if any(tok in url for tok in ("thank", "thanks", "success", "tesekkur", "iletildi")):
            return True
        text = page.evaluate("() => (document.body && document.body.innerText) || ''")
    except Exception:  # noqa: BLE001
        return False
    return bool(SUCCESS_RE.search(str(text or "")))


def _enqueue_background_captcha(lead: dict[str, Any], *, reason: str) -> str:
    """CAPTCHA'lı hedefi ARKA PLAN motoruna devret (ana hat asla beklemez).

    captcha_queue'ya anında yazar; free_captcha_worker (max 2 eşzamanlı, Oracle
    systemd timer) kuyruğu tüketir. Kuyruk hatası asla ana akışı düşürmez.
    """
    try:
        from nirvana.stealth_former import enqueue_captcha_target

        url = str(lead.get("url") or lead.get("final_url") or "")
        payload = {
            k: str(v) for k, v in {
                "value_proposition": lead.get("value_proposition") or "",
                "form_subject": lead.get("form_subject") or "",
                "target_email": lead.get("target_email") or "",
            }.items() if v
        }
        out = enqueue_captcha_target(url, payload, reason=reason)
        return "captcha_queue" if out.get("ok") or out.get("deduped") else ""
    except Exception as exc:  # noqa: BLE001 — kuyruk hatası submitter'ı durdurmaz
        logger.warning("captcha_queue devri başarısız (%s): %s", reason, exc)
        return ""


def delay_seconds_for(lead: dict[str, Any] | None = None) -> float:
    strict = bool(lead and lead.get("waf_strict"))
    if strict:
        low = config.FORM_DELAY_STRICT_MIN_SECONDS
        high = config.FORM_DELAY_STRICT_MAX_SECONDS
        kind = "strict-WAF"
    else:
        low = config.FORM_DELAY_FAST_MIN_SECONDS
        high = config.FORM_DELAY_FAST_MAX_SECONDS
        kind = "fast"
    low, high = min(low, high), max(low, high)
    seconds = random.uniform(low, high)
    logger.info("Submit jitter %.1fs (%s)", seconds, kind)
    return seconds


def _courtesy_delay(lead: dict[str, Any] | None = None) -> None:
    time.sleep(delay_seconds_for(lead))
