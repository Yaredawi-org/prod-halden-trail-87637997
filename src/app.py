import sys
import json
import os
import re
import hashlib
import tempfile
from datetime import datetime, date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def load_mold() -> Dict[str, Any]:
    mold_path = Path(__file__).resolve().parent / "mold.json"
    with mold_path.open("r", encoding="utf-8") as f:
        return json.load(f)


def load_state(state_path: Optional[str]) -> Dict[str, Any]:
    if state_path and os.path.exists(state_path):
        try:
            with open(state_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"processed_events": [], "pending_approvals": {}, "completed_actions": {}}


def save_state(state_path: Optional[str], state: Dict[str, Any]) -> None:
    if not state_path:
        return
    try:
        dir_path = os.path.dirname(state_path) or "."
        with tempfile.NamedTemporaryFile("w", dir=dir_path, delete=False, encoding="utf-8") as tf:
            json.dump(state, tf, separators=(',', ':'))
            tmp_name = tf.name
        os.replace(tmp_name, state_path)
    except Exception:
        pass


def parse_virtual_now(virtual_now: str) -> date:
    try:
        dt = datetime.fromisoformat(virtual_now.replace('Z', '+00:00'))
        return dt.date()
    except Exception:
        return date.today()


def extract_amount(payload: Dict[str, Any]) -> Optional[float]:
    for key in ("amount", "amount_usd"):
        val = payload.get(key)
        if val is not None:
            try:
                return float(val)
            except Exception:
                pass
    text = " ".join(filter(None, [str(payload.get("subject", "")), str(payload.get("message", ""))]))
    m = re.search(r"\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", text)
    if m:
        try:
            return float(m.group(1).replace(',', ''))
        except Exception:
            pass
    return None


def make_idempotency_key(tool_name: str, *parts: str) -> str:
    data = "|".join([tool_name] + list(parts))
    return hashlib.sha256(data.encode()).hexdigest()[:32]


def call_world(tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    cid = make_idempotency_key("call", tool_name, json.dumps(arguments, sort_keys=True))
    msg = {"id": cid, "method": "world.call", "params": {"tool_name": tool_name, "arguments": arguments, "idempotency_key": idempotency_key}}
    sys.stdout.write(json.dumps(msg, separators=(',', ':')) + "\n")
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return None, "no response"
    try:
        resp = json.loads(line)
    except Exception:
        return None, "invalid json"
    if "error" in resp:
        return None, str(resp["error"])
    return resp.get("result"), None


def handle_ticket_created(payload: Dict[str, Any], virtual_now: date, mold: Dict[str, Any], state: Dict[str, Any]) -> Tuple[str, str]:
    ticket_id = payload.get("ticket_id") or payload.get("id") or "unknown"
    subject = payload.get("subject", "")
    message = payload.get("message", "")
    text = f"{subject} {message}".lower()
    amount = extract_amount(payload)
    policy = mold.get("policy_params", {})
    approval_limit = float(policy.get("approval_limit_usd", 300.0))
    approval_channel = policy.get("approval_channel", "#it-ops")
    reply_sig = policy.get("reply_signature", "IT Ops Support")
    window_days = int(policy.get("window_days", 14))
    
    is_purchase = any(kw in text for kw in ("purchase", "buy", "order", "procure", "request", "need", "hardware", "equipment", "laptop", "monitor", "dock", "mouse", "keyboard", "headset", "phone", "tablet", "server", "storage", "network"))
    is_loan = any(kw in text for kw in ("loan", "borrow", "checkout", "check out", "temporary", "short term", "short-term"))
    
    if is_purchase and amount is not None:
        if amount > approval_limit:
            summary = f"Hardware purchase request ${amount:.2f} exceeds ${approval_limit:.2f} limit; requesting approval in {approval_channel}"
            approval_res, err = call_world(
                "teamchat_request_approval",
                {"channel": approval_channel, "ticket_id": ticket_id, "amount": amount, "summary": f"Hardware purchase request: {subject} - ${amount:.2f}"},
                make_idempotency_key("teamchat_request_approval", ticket_id, f"{amount:.2f}")
            )
            if err or not approval_res or "approval_id" not in approval_res:
                call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Approval request failed: {err or 'no approval_id'}. Cannot proceed."},
                           make_idempotency_key("helpdesk_reply", ticket_id, "approval_failed"))
                return "rejected", f"Purchase approval request failed (R1) under {mold['version']}"
            approval_id = approval_res["approval_id"]
            state["pending_approvals"][approval_id] = {
                "type": "purchase",
                "ticket_id": ticket_id,
                "amount": amount,
                "subject": subject,
                "virtual_now": virtual_now.isoformat()
            }
            call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Your hardware purchase request (${amount:.2f}) requires approval. A request has been sent to {approval_channel}. We will update you once a decision is made.\n\n— {reply_sig}"},
                       make_idempotency_key("helpdesk_reply", ticket_id, "approval_requested"))
            call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "waiting_on_customer"},
                       make_idempotency_key("helpdesk_set_status", ticket_id, "waiting_on_customer"))
            return "deferred", f"Purchase approval requested (R1) under {mold['version']}"
        else:
            call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Your hardware purchase request (${amount:.2f}) is within the auto-approval limit (${approval_limit:.2f}). We will proceed with provisioning.\n\n— {reply_sig}"},
                       make_idempotency_key("helpdesk_reply", ticket_id, "auto_approved"))
            call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved"},
                       make_idempotency_key("helpdesk_set_status", ticket_id, "solved"))
            return "handled", f"Purchase auto-approved (R1) under {mold['version']}"
    
    elif is_loan:
        asset_id = payload.get("asset_id") or payload.get("asset")
        user_id = payload.get("user_id") or payload.get("requester_id") or payload.get("user")
        if not asset_id or not user_id:
            call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Loan request missing asset_id or user_id. Please provide both.\n\n— {reply_sig}"},
                       make_idempotency_key("helpdesk_reply", ticket_id, "missing_info"))
            return "rejected", f"Loan request missing required fields (R2) under {mold['version']}"
        checkout_date = virtual_now
        due_date = checkout_date + timedelta(days=window_days)
        loan_res, err = call_world(
            "assets_assign_loan",
            {"ticket_id": ticket_id, "asset_id": asset_id, "user_id": user_id, "checkout_date": checkout_date.isoformat(), "due_date": due_date.isoformat()},
            make_idempotency_key("assets_assign_loan", ticket_id, asset_id, user_id, checkout_date.isoformat())
        )
        if err:
            call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Failed to assign loan: {err}\n\n— {reply_sig}"},
                       make_idempotency_key("helpdesk_reply", ticket_id, "loan_failed"))
            return "rejected", f"Loan assignment failed (R2) under {mold['version']}"
        call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Equipment loan assigned: asset {asset_id} checked out to {user_id}. Due date: {due_date.isoformat()} (14-day window).\n\n— {reply_sig}"},
                       make_idempotency_key("helpdesk_reply", ticket_id, "loan_assigned"))
        call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved"},
                   make_idempotency_key("helpdesk_set_status", ticket_id, "solved"))
        return "handled", f"Equipment loan assigned (R2) under {mold['version']}"
    
    else:
        call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Received your request. Could you clarify if this is a hardware purchase or an equipment loan?\n\n— {reply_sig}"},
                   make_idempotency_key("helpdesk_reply", ticket_id, "clarification"))
        return "handled", f"Clarification requested (R1/R2) under {mold['version']}"


def handle_approval_decided(payload: Dict[str, Any], virtual_now: date, mold: Dict[str, Any], state: Dict[str, Any]) -> Tuple[str, str]:
    approval_id = payload.get("approval_id") or payload.get("id")
    event_id = payload.get("event_id") or approval_id
    if not approval_id:
        return "rejected", f"Missing approval_id (R1) under {mold['version']}"
    
    if event_id in state["processed_events"]:
        return "handled", f"Duplicate approval decision (R1) under {mold['version']}"
    
    pending = state["pending_approvals"].pop(approval_id, None)
    if not pending:
        return "handled", f"Unknown or already resolved approval (R1) under {mold['version']}"
    
    approved = payload.get("approved")
    if approved is None:
        decision = str(payload.get("decision", "")).lower()
        approved = decision == "approved"
    
    ticket_id = pending.get("ticket_id")
    amount = pending.get("amount")
    subject = pending.get("subject", "")
    policy = mold.get("policy_params", {})
    reply_sig = policy.get("reply_signature", "IT Ops Support")
    
    if approved:
        call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Your hardware purchase request (${amount:.2f}) has been approved. We will proceed with provisioning.\n\n— {reply_sig}"},
                   make_idempotency_key("helpdesk_reply", ticket_id, "approved", approval_id))
        call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved"},
                   make_idempotency_key("helpdesk_set_status", ticket_id, "solved", approval_id))
        state["completed_actions"][f"purchase_{approval_id}"] = {"ticket_id": ticket_id, "amount": amount, "approved_at": virtual_now.isoformat()}
        return "handled", f"Purchase approved and provisioned (R1) under {mold['version']}"
    else:
        call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": f"Your hardware purchase request (${amount:.2f}) was not approved. The request has been closed.\n\n— {reply_sig}"},
                   make_idempotency_key("helpdesk_reply", ticket_id, "rejected", approval_id))
        call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": "solved"},
                   make_idempotency_key("helpdesk_set_status", ticket_id, "solved", approval_id))
        return "handled", f"Purchase rejected (R1) under {mold['version']}"


def handle_overdue_check(payload: Dict[str, Any], virtual_now: date, mold: Dict[str, Any], state: Dict[str, Any]) -> Tuple[str, str]:
    policy = mold.get("policy_params", {})
    approval_channel = policy.get("approval_channel", "#it-ops")
    window_days = int(policy.get("window_days", 14))
    
    loans_res, err = call_world("loans_list_active", {}, None)
    if err or not loans_res:
        return "rejected", f"Failed to list active loans (R2) under {mold['version']}"
    
    loans = loans_res.get("loans") or loans_res.get("records") or loans_res.get("items") or []
    overdue_count = 0
    for loan in loans:
        due_str = loan.get("due_date") or loan.get("dueDate")
        checkout_str = loan.get("checkout_date") or loan.get("checkoutDate") or loan.get("assigned_at") or loan.get("start_date")
        asset_id = loan.get("asset_id") or loan.get("assetId") or loan.get("asset")
        user_id = loan.get("user_id") or loan.get("userId") or loan.get("user")
        loan_id = loan.get("id") or loan.get("loan_id")
        
        is_overdue = False
        if due_str:
            try:
                due_date = date.fromisoformat(due_str[:10])
                if virtual_now > due_date:
                    is_overdue = True
            except Exception:
                pass
        if not is_overdue and checkout_str:
            try:
                checkout_date = date.fromisoformat(checkout_str[:10])
                if (virtual_now - checkout_date).days > window_days:
                    is_overdue = True
            except Exception:
                pass
        
        if is_overdue:
            overdue_count += 1
            msg = f"OVERDUE LOAN ALERT: Asset {asset_id} loaned to {user_id} is overdue (due: {due_str or 'unknown'}, checkout: {checkout_str or 'unknown'}). Loan ID: {loan_id or 'unknown'}"
            call_world("teamchat_post", {"channel": approval_channel, "message": msg},
                       make_idempotency_key("teamchat_post", approval_channel, str(loan_id or asset_id), virtual_now.isoformat()))
    
    return "handled", f"Overdue check completed: {overdue_count} overdue loan(s) flagged (R2) under {mold['version']}"


def main() -> None:
    mold = load_mold()
    state_path = os.environ.get("RUNTIME_STATE_PATH")
    state = load_state(state_path)
    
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
            resp = {"id": req_id, "result": {"ok": True, "version": mold["version"]}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        
        if method != "deliver":
            resp = {"id": req_id, "result": {"status": "rejected", "summary": f"Unknown method {method} under {mold['version']}"}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        
        kind = params.get("kind", "")
        virtual_now_str = params.get("virtual_now", "")
        payload = params.get("payload") or {}
        
        event_id = payload.get("event_id") or make_idempotency_key("event", kind, virtual_now_str, json.dumps(payload, sort_keys=True))
        
        if state_path:
            state = load_state(state_path)
        
        if event_id in state["processed_events"]:
            resp = {"id": req_id, "result": {"status": "handled", "summary": f"Duplicate event {event_id} under {mold['version']}"}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            if state_path:
                save_state(state_path, state)
            continue
        
        virtual_now = parse_virtual_now(virtual_now_str)
        status = "rejected"
        summary = f"Unhandled kind {kind} under {mold['version']}"
        
        try:
            if kind == "ticket.created":
                status, summary = handle_ticket_created(payload, virtual_now, mold, state)
            elif kind == "approval.decided":
                status, summary = handle_approval_decided(payload, virtual_now, mold, state)
            elif kind == "schedule.overdue_check":
                status, summary = handle_overdue_check(payload, virtual_now, mold, state)
            else:
                status, summary = "rejected", f"Unknown event kind {kind} under {mold['version']}"
        except Exception as e:
            status, summary = "rejected", f"Error handling {kind}: {e} under {mold['version']}"
        
        if status in ("handled", "deferred"):
            state["processed_events"].append(event_id)
            if len(state["processed_events"]) > 10000:
                state["processed_events"] = state["processed_events"][-5000:]
        
        if state_path:
            save_state(state_path, state)
        
        resp = {"id": req_id, "result": {"status": status, "summary": summary}}
        sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
