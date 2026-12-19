import sys
import json
import os
import re
import hashlib
import tempfile
from datetime import datetime, date, timezone
from pathlib import Path


def load_mold():
    mold_path = Path(__file__).resolve().parent / "mold.json"
    with mold_path.open("r", encoding="utf-8") as f:
        return json.load(f)


def load_state():
    path = os.getenv("RUNTIME_STATE_PATH")
    if path:
        p = Path(path)
        if p.exists():
            try:
                with p.open("r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
    return {"processed_events": [], "pending_approvals": {}, "completed_actions": {}}


def save_state(state):
    path = os.getenv("RUNTIME_STATE_PATH")
    if not path:
        return
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(state, f, separators=(',', ':'))
    tmp.replace(p)


def parse_iso_date(s: str):
    if not s:
        return None
    s = s.strip()
    if s.endswith('Z'):
        s = s[:-1] + '+00:00'
    try:
        return datetime.fromisoformat(s)
    except Exception:
        return None


def to_date(dt):
    if isinstance(dt, datetime):
        return dt.date()
    if isinstance(dt, date):
        return dt
    return None


def parse_amount(payload):
    for key in ("amount", "amount_usd"):
        val = payload.get(key)
        if val is not None:
            try:
                return round(float(val), 2)
            except Exception:
                pass
    text = " ".join(filter(None, [
        payload.get("subject", ""),
        payload.get("message", ""),
        payload.get("description", ""),
        payload.get("body", ""),
        payload.get("text", "")
    ]))
    m = re.search(r"\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", text)
    if m:
        try:
            return round(float(m.group(1).replace(',', '')), 2)
        except Exception:
            pass
    return None


def make_idempotency_key(tool_name: str, *parts) -> str:
    base = "|".join([tool_name] + [str(p) for p in parts])
    return hashlib.sha256(base.encode()).hexdigest()[:64]


def world_call(tool_name: str, arguments: dict, idempotency_key: str | None):
    cid = make_idempotency_key("call", tool_name, idempotency_key or "")
    msg = {
        "id": cid,
        "method": "world.call",
        "params": {
            "tool_name": tool_name,
            "arguments": arguments,
            "idempotency_key": idempotency_key
        }
    }
    sys.stdout.write(json.dumps(msg, separators=(',', ':')) + "\n")
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return {"error": "EOF"}
    try:
        resp = json.loads(line)
    except Exception:
        return {"error": "invalid json"}
    if "error" in resp:
        return {"error": resp["error"]}
    return resp.get("result", {})


def handle_ticket_created(payload, virtual_now, mold, state):
    policy = mold.get("policy_params", {})
    approval_limit = float(policy.get("approval_limit_usd", 300.0))
    channel = policy.get("approval_channel", "#it-ops")
    signature = policy.get("reply_signature", "IT Ops Support")
    window_days = int(policy.get("window_days", 14))
    
    ticket_id = payload.get("ticket_id")
    if not ticket_id:
        return {"status": "rejected", "summary": "Missing ticket_id"}
    
    amount = parse_amount(payload)
    
    if amount is not None and amount > approval_limit:
        summary_text = f"Hardware purchase request ${amount:.2f} exceeds ${approval_limit:.2f} limit"
        result = world_call("teamchat_request_approval", {
            "channel": channel,
            "ticket_id": ticket_id,
            "amount": amount,
            "summary": summary_text
        }, make_idempotency_key("teamchat_request_approval", ticket_id, amount))
        
        if "error" in result or "approval_id" not in result:
            world_call("helpdesk_reply", {
                "ticket_id": ticket_id,
                "message": f"Approval request failed: {result.get('error', 'no approval_id')}. {signature}"
            }, make_idempotency_key("helpdesk_reply", ticket_id, "approval_failed"))
            return {"status": "rejected", "summary": f"Approval request failed (R1) under {mold['version']}"}
        
        approval_id = result["approval_id"]
        state["pending_approvals"][approval_id] = {
            "type": "hardware_purchase",
            "ticket_id": ticket_id,
            "amount": amount,
            "virtual_now": virtual_now
        }
        
        world_call("helpdesk_reply", {
            "ticket_id": ticket_id,
            "message": f"Your hardware purchase request (${amount:.2f}) requires approval. Awaiting decision. {signature}"
        }, make_idempotency_key("helpdesk_reply", ticket_id, "awaiting_approval"))
        
        return {"status": "deferred", "summary": f"Approval requested for ${amount:.2f} (R1) under {mold['version']}"}
    
    elif amount is not None and amount <= approval_limit:
        world_call("helpdesk_reply", {
            "ticket_id": ticket_id,
            "message": f"Your hardware purchase request (${amount:.2f}) is within the auto-approval limit (${approval_limit:.2f}). Proceeding with provisioning. {signature}"
        }, make_idempotency_key("helpdesk_reply", ticket_id, "auto_approved"))
        return {"status": "handled", "summary": f"Auto-approved ${amount:.2f} (R1) under {mold['version']}"}
    
    else:
        world_call("helpdesk_reply", {
            "ticket_id": ticket_id,
            "message": f"Please provide the purchase amount for your hardware request. {signature}"
        }, make_idempotency_key("helpdesk_reply", ticket_id, "ask_amount"))
        return {"status": "deferred", "summary": f"Amount requested (R1) under {mold['version']}"}


def handle_approval_decided(payload, virtual_now, mold, state):
    approval_id = payload.get("approval_id") or payload.get("event_id")
    if not approval_id:
        return {"status": "rejected", "summary": "Missing approval_id"}
    
    pending = state["pending_approvals"].pop(approval_id, None)
    if not pending:
        return {"status": "handled", "summary": f"Unknown or already processed approval {approval_id} (R1) under {mold['version']}"}
    
    approved = payload.get("approved")
    if approved is None:
        decision = str(payload.get("decision", "")).lower()
        approved = decision == "approved"
    
    ticket_id = pending.get("ticket_id")
    signature = mold.get("policy_params", {}).get("reply_signature", "IT Ops Support")
    
    if approved:
        amount = pending.get("amount")
        world_call("helpdesk_reply", {
            "ticket_id": ticket_id,
            "message": f"Your hardware purchase request (${amount:.2f}) has been approved. Proceeding with provisioning. {signature}"
        }, make_idempotency_key("helpdesk_reply", ticket_id, "approved"))
        return {"status": "handled", "summary": f"Purchase approved ${amount:.2f} (R1) under {mold['version']}"}
    else:
        world_call("helpdesk_reply", {
            "ticket_id": ticket_id,
            "message": f"Your hardware purchase request has been declined. {signature}"
        }, make_idempotency_key("helpdesk_reply", ticket_id, "declined"))
        return {"status": "handled", "summary": f"Purchase declined (R1) under {mold['version']}"}


def handle_schedule_overdue_check(payload, virtual_now, mold, state):
    policy = mold.get("policy_params", {})
    channel = policy.get("approval_channel", "#it-ops")
    window_days = int(policy.get("window_days", 14))
    
    vnow_dt = parse_iso_date(virtual_now)
    if not vnow_dt:
        return {"status": "rejected", "summary": "Invalid virtual_now"}
    vnow_date = to_date(vnow_dt)
    
    result = world_call("loans_list_active", {}, None)
    
    if "error" in result:
        return {"status": "rejected", "summary": f"Failed to list loans: {result['error']} (R2) under {mold['version']}"}
    
    loans = result.get("loans") or result.get("records") or result.get("items") or []
    overdue_count = 0
    
    for loan in loans:
        due_str = loan.get("due_date") or loan.get("dueDate")
        checkout_str = loan.get("checkout_date") or loan.get("assigned_at") or loan.get("start_date")
        
        overdue = False
        if due_str:
            due_dt = parse_iso_date(due_str)
            if due_dt and to_date(due_dt) < vnow_date:
                overdue = True
        elif checkout_str:
            checkout_dt = parse_iso_date(checkout_str)
            if checkout_dt:
                checkout_date = to_date(checkout_dt)
                if (vnow_date - checkout_date).days > window_days:
                    overdue = True
        
        if overdue:
            overdue_count += 1
            asset_id = loan.get("asset_id", "unknown")
            user_id = loan.get("user_id", "unknown")
            world_call("teamchat_post", {
                "channel": channel,
                "message": f"OVERDUE: Asset {asset_id} loaned to {user_id} is past due (window: {window_days} days)"
            }, make_idempotency_key("teamchat_post", "overdue", asset_id, user_id, vnow_date.isoformat()))
    
    return {"status": "handled", "summary": f"Overdue check completed: {overdue_count} overdue loans flagged (R2) under {mold['version']}"}


def main():
    mold = load_mold()
    state = load_state()
    
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        
        req_id = msg.get("id")
        method = msg.get("method")
        params = msg.get("params") or {}
        
        if method == "health":
            resp = {
                "id": req_id,
                "result": {"ok": True, "version": mold["version"]}
            }
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        
        if method != "deliver":
            resp = {"id": req_id, "error": "unknown method"}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        
        kind = params.get("kind", "")
        virtual_now = params.get("virtual_now", "")
        payload = params.get("payload") or {}
        
        event_id = payload.get("event_id")
        if not event_id:
            event_id = make_idempotency_key("event", kind, virtual_now, json.dumps(payload, sort_keys=True))
        
        if event_id in state["processed_events"]:
            resp = {
                "id": req_id,
                "result": {"status": "handled", "summary": f"Duplicate event {event_id} (R3) under {mold['version']}"}
            }
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        
        try:
            if kind == "ticket.created":
                result = handle_ticket_created(payload, virtual_now, mold, state)
            elif kind == "approval.decided":
                result = handle_approval_decided(payload, virtual_now, mold, state)
            elif kind == "schedule.overdue_check":
                result = handle_schedule_overdue_check(payload, virtual_now, mold, state)
            else:
                result = {"status": "rejected", "summary": f"Unknown kind {kind}"}
            
            state["processed_events"].append(event_id)
            if len(state["processed_events"]) > 10000:
                state["processed_events"] = state["processed_events"][-5000:]
            save_state(state)
            
            resp = {"id": req_id, "result": result}
        except Exception as e:
            resp = {"id": req_id, "result": {"status": "rejected", "summary": f"Error: {e} under {mold['version']}"}}
        
        sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
