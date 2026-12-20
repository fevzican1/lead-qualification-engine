import json, pathlib, sys
root = pathlib.Path("/opt/devsolve")
oe = json.loads((root / "nirvana/state/owner_email.json").read_text(encoding="utf-8"))
print("OE keys:", list(oe))
print("used_jti:", len(oe.get("used_jti") or {}))
print("actions tail:")
for a in (oe.get("actions") or [])[-3:]:
    print("  ", json.dumps(a, ensure_ascii=False)[:600])
print("pending:", list((oe.get("pending") or {}).keys()))
ps = json.loads((root / "nirvana/state/b2b_pipeline_state.json").read_text(encoding="utf-8"))
tenants = ps.get("tenants") or {}
print("pipeline tenants:", list(tenants.keys())[-5:])
for tid, t in list(tenants.items())[-3:]:
    print("  tenant:", tid, "payment_confirmed=", t.get("payment_confirmed"),
          "delivery_approved=", t.get("delivery_approved"),
          "patron_pending=", t.get("patron_approval_pending"))
ts = json.loads((root / "nirvana/state/tenant_stages.json").read_text(encoding="utf-8"))
for tid, rec in list(ts.items())[-3:]:
    print("  stage:", tid, "stage=", rec.get("current_stage"),
          "payment_verified=", rec.get("payment_verified"),
          "patron_approved_at=", rec.get("patron_approved_at"))