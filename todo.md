# Implementation Plan — Oracle Resource Protection + Zero-Starvation Pipeline

## 1. Root robots.txt → UTF-8 `User-agent: * Disallow: /`
- Rewrite robots.txt as plain UTF-8 (currently UTF-16)
- Block all AI/search bots including GPTBot, ClaudeBot, PerplexityBot, CCBot, Google-Extended

## 2. webchat_api.py — add HMAC-guarded `/webchat` and `/webhook/payoneer` endpoints
- `/diagnostic` — exists (HMAC token validated) ✅
- `/demo` — exists (HMAC token validated) ✅
- `/webchat` — add (HMAC token required, else 403)
- `/webhook/payoneer` — add POST (HMAC signature + 5.000 EUR amount validation)

## 3. nirvana/inbound_magnet.py — add backward-compat stubs
- Add `self_serve_diagnostic` (for E2E-12 diagnostic path)
- Add `generate_proof_card` stub (imported by tests)

## 4. tests/test_e2e_scenarios.py — update test suite
- Fix import line 34
- Remove E2E-11 pSEO/GEO/IndexNow test
- Remove old E2E-12
- Add E2E-11: security test (robots.txt block + tokenless scan → 403)
- Add E2E-12: Zero-Starvation + Priority Quota test (300+ candidates → top 100 by loss, rest deferred)
- Update run_all() list

## 5. Run full test suite → 100% PASS
## 6. Push to GitHub