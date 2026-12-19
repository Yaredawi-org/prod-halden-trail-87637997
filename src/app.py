import sys
import json
import os
import re
import hashlib
import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def eprint(*args, **kwargs):
    print(*args, file=sys.stderr, **kwargs)


def load_mold() -> Dict[str, Any]:
    script_dir = Path(__file__).parent
    mold_path = script_dir / "mold.json"
    with mold_path.open("r", encoding="utf-8") as f:
        return json.load(f)


def parse_date(date_str: str) -> Optional[datetime.date]:
    """Parse YYYY-MM-DD or ISO timestamp to date."""
    if not date_str:
        return None
    try:
        return datetime.date.fromisoformat(date_str[:10])
    except Exception as e:
        eprint(f"[WARN] Failed to parse date '{date_str}': {e}")
        return None


def extract_amount(text: str) -> Optional[float]:
    """Extract first $ amount from text."""
    if not text:
        return None
    m = re.search(r"\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", text)
    if m:
        try:
            return round(float(m.group(1).replace(",", "")), 2)
        except ValueError:
            return None
    return None


def get_amount(payload: Dict[str, Any], subject: str, body: str) -> Optional[float]:
    """Get amount from structured fields first, then text."""
    for key in ("amount", "amount_usd", "price", "cost"):
        val = payload.get(key)
        if val is not None:
            try:
                return round(float(val), 2)
            except (ValueError, TypeError):
                pass
    combined = f"{subject} {body}"
    return extract_amount(combined)


def make_idempotency_key(tool_name: str, *parts: str) -> str:
    """Deterministic SHA-256 key including tool_name."""
    data = "|".join([tool_name] + list(parts))
    return hashlib.sha256(data.encode()).hexdigest()[:32]


def world_call(tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Call a world tool via stdio JSON-RPC. Returns (result, error)."""
    cid = f"wc-{make_idempotency_key(tool_name, json.dumps(arguments, sort_keys=True))}"
    req = {
        "id": cid,
        "method": "world.call",
        "params": {
            "tool_name": tool_name,
            "arguments": arguments,
            "idempotency_key": idempotency_key
        }
    }
    sys.stdout.write(json.dumps(req) + "\n")
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return None, "EOF reading world response"
    try:
        resp = json.loads(line)
    except json.JSONDecodeError as e:
        return None, f"Invalid JSON from world: {e}"
    if "error" in resp:
        return None, resp["error"]
    return resp.get("result"), None


def send_reply(ticket_id: str, message: str, signature: str) -> bool:
    """Send helpdesk reply with signature."""
    full_msg = f"{message}\n\n---\n{signature}"
    key = make_idempotency_key("helpdesk_reply", ticket_id, full_msg)
    result, err = world_call("helpdesk_reply", {"ticket_id": ticket_id, "message": full_msg}, key)
    if err:
        eprint(f"[ERROR] helpdesk_reply failed: {err}")
        return False
    return True


def send_note(ticket_id: str, note: str) -> bool:
    key = make_idempotency_key("helpdesk_note", ticket_id, note)
    result, err = world_call("helpdesk_note", {"ticket_id": ticket_id, "note": note}, key)
    if err:
        eprint(f"[ERROR] helpdesk_note failed: {err}")
        return False
    return True


def set_status(ticket_id: str, status: str) -> bool:
    key = make_idempotency_key("helpdesk_set_status", ticket_id, status)
    result, err = world_call("helpdesk_set_status", {"ticket_id": ticket_id, "status": status}, key)
    if err:
        eprint(f"[ERROR] helpdesk_set_status failed: {err}")
        return False
    return True


def assign_loan(ticket_id: str, asset_id: str, user_id: str, checkout_date: str, due_date: str) -> bool:
    key = make_idempotency_key("assets_assign_loan", ticket_id, asset_id, user_id, checkout_date, due_date)
    result, err = world_call("assets_assign_loan", {
        "ticket_id": ticket_id,
        "asset_id": asset_id,
        "user_id": user_id,
        "checkout_date": checkout_date,
        "due_date": due_date
    }, key)
    if err:
        eprint(f"[ERROR] assets_assign_loan failed: {err}")
        return False
    return True


def list_loans() -> Tuple[List[Dict[str, Any]], Optional[str]]:
    result, err = world_call("loans_list_active", {}, None)
    if err:
        return [], err
    if not result:
        return [], None
    loans = result.get("loans") or result.get("records") or result.get("items") or []
    if isinstance(loans, dict):
        loans = list(loans.values())
    return loans, None


def request_approval(channel: str, ticket_id: str, amount: float, summary: str) -> Tuple[Optional[str], Optional[str]]:
    key = make_idempotency_key("teamchat_request_approval", channel, ticket_id, str(amount), summary)
    result, err = world_call("teamchat_request_approval", {
        "channel": channel,
        "ticket_id": ticket_id,
        "amount": amount,
        "summary": summary
    }, key)
    if err:
        return None, err
    if not result or "approval_id" not in result:
        return None, "No approval_id in response"
    return result["approval_id"], None


def post_alert(channel: str, message: str) -> bool:
    key = make_idempotency_key("teamchat_post", channel, message)
    result, err = world_call("teamchat_post", {"channel": channel, "message": message}, key)
    if err:
        eprint(f"[ERROR] teamchat_post failed: {err}")
        return False
    return True


def load_state(state_path: Optional[str]) -> Dict[str, Any]:
    if not state_path:
        return {"processed_events": set(), "pending_approvals": {}, "completed_actions": {}}
    path = Path(state_path)
    if path.exists():
        try:
            with path.open("r", encoding="utf-8") as f:
                data = json.load(f)
            data["processed_events"] = set(data.get("processed_events", []))
            return data
        except Exception as e:
            eprint(f"[WARN] Failed to load state: {e}")
    return {"processed_events": set(), "pending_approvals": {}, "completed_actions": {}}


def save_state(state: Dict[str, Any], state_path: Optional[str]):
    if not state_path:
        return
    path = Path(state_path)
    tmp = path.with_suffix(".tmp")
    try:
        data = {
            "processed_events": list(state.get("processed_events", [])),
            "pending_approvals": state.get("pending_approvals", {}),
            "completed_actions": state.get("completed_actions", {})
        }
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(data, f)
        tmp.rename(path)
    except Exception as e:
        eprint(f"[ERROR] Failed to save state: {e}")


def handle_ticket_created(payload: Dict[str, Any], virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any]) -> Tuple[str, str]:
    """Handle ticket.created - hardware purchase or equipment loan."""
    policy = mold.get("policy_params", {})
    approval_limit = float(policy.get("approval_limit_usd", 300.0))
    window_days = int(policy.get("window_days", 14))
    approval_channel = policy.get("approval_channel", "#it-ops")
    signature = policy.get("reply_signature", "IT Ops Support")
    
    ticket_id = payload.get("ticket_id") or payload.get("id") or ""
    subject = payload.get("subject") or payload.get("title") or ""
    body = payload.get("message") or payload.get("description") or payload.get("body") or payload.get("text") or ""
    requester_id = payload.get("requester_id") or payload.get("user_id") or payload.get("author_id") or ""
    
    # Structured-first: check for equipment loan request (has asset_id, user_id, no amount)
    asset_id = payload.get("asset_id")
    user_id = payload.get("user_id") or requester_id
    amount = get_amount(payload, subject, body)
    
    # Equipment loan: has asset_id and user_id, no amount threshold
    if asset_id and user_id and amount is None:
        checkout_date = virtual_now[:10]
        due_dt = parse_date(virtual_now)
        if due_dt:
            due_dt = due_dt + datetime.timedelta(days=window_days)
            due_date = due_dt.isoformat()
        else:
            due_date = ""
        
        if not due_date:
            return "rejected", f"Invalid virtual_now date for loan (R2) under {mold.get('version', 'v1')}"
        
        ok = assign_loan(ticket_id, asset_id, user_id, checkout_date, due_date)
        if ok:
            send_reply(ticket_id, f"Equipment loan assigned: asset {asset_id} checked out to {user_id}. Due back by {due_date}.", signature)
            set_status(ticket_id, "solved")
            return "handled", f"Equipment loan assigned for {window_days} days (R2) under {mold.get('version', 'v1')}"
        else:
            return "rejected", f"Loan assignment failed (R2) under {mold.get('version', 'v1')}"
    
    # Hardware purchase: has amount
    if amount is not None:
        if amount > approval_limit:
            # Requires approval
            summary = f"Hardware purchase request: ${amount:.2f} (limit: ${approval_limit:.2f})"
            approval_id, err = request_approval(approval_channel, ticket_id, amount, summary)
            if err or not approval_id:
                send_reply(ticket_id, f"Approval request failed: {err or 'unknown error'}. Please contact IT Ops.", signature)
                set_status(ticket_id, "waiting_on_customer")
                return "rejected", f"Approval request failed (R1) under {mold.get('version', 'v1')}"
            
            # Store pending action
            state["pending_approvals"][approval_id] = {
                "type": "purchase",
                "ticket_id": ticket_id,
                "amount": amount,
                "summary": summary,
                "virtual_now": virtual_now
            }
            send_reply(ticket_id, f"Your hardware purchase request (${amount:.2f}) requires approval. A request has been sent to {approval_channel}.", signature)
            set_status(ticket_id, "waiting_on_customer")
            return "deferred", f"Purchase ${amount:.2f} > ${approval_limit:.2f} limit; approval requested (R1) under {mold.get('version', 'v1')}"
        else:
            # Auto-approved
            send_reply(ticket_id, f"Hardware purchase request (${amount:.2f}) is within the ${approval_limit:.2f} limit and has been auto-approved.", signature)
            set_status(ticket_id, "solved")
            return "handled", f"Purchase ${amount:.2f} within ${approval_limit:.2f} limit; auto-approved (R1) under {mold.get('version', 'v1')}"
    
    # No clear intent
    send_reply(ticket_id, "Could not determine request type. Please specify if this is a hardware purchase (include amount) or equipment loan (include asset_id).", signature)
    return "rejected", f"Unrecognized request type (R1/R2) under {mold.get('version', 'v1')}"


def handle_approval_decided(payload: Dict[str, Any], virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any]) -> Tuple[str, str]:
    """Handle approval.decided - execute or reject pending action."""
    policy = mold.get("policy_params", {})
    signature = policy.get("reply_signature", "IT Ops Support")
    
    approval_id = payload.get("approval_id") or ""
    approved = payload.get("approved")
    if approved is None:
        decision = payload.get("decision", "")
        approved = decision.lower() == "approved" if decision else False
    
    event_id = payload.get("event_id") or f"approval-{approval_id}-{approved}"
    
    if event_id in state["processed_events"]:
        return "handled", f"Duplicate approval event {event_id} ignored under {mold.get('version', 'v1')}"
    
    pending = state["pending_approvals"].pop(approval_id, None)
    if not pending:
        return "handled", f"No pending approval found for {approval_id} under {mold.get('version', 'v1')}"
    
    ticket_id = pending.get("ticket_id", "")
    
    if approved:
        action_type = pending.get("type")
        if action_type == "purchase":
            amount = pending.get("amount", 0)
            send_reply(ticket_id, f"Your hardware purchase request (${amount:.2f}) has been approved.", signature)
            set_status(ticket_id, "solved")
            state["completed_actions"][approval_id] = {"type": "purchase", "amount": amount, "ticket_id": ticket_id}
            state["processed_events"].add(event_id)
            return "handled", f"Purchase ${amount:.2f} approved and completed (R1) under {mold.get('version', 'v1')}"
        else:
            send_reply(ticket_id, f"Approval granted but action type unknown.", signature)
            state["processed_events"].add(event_id)
            return "handled", f"Unknown approved action type (R1) under {mold.get('version', 'v1')}"
    else:
        send_reply(ticket_id, "Your request has been declined.", signature)
        set_status(ticket_id, "solved")
        state["processed_events"].add(event_id)
        return "handled", f"Request declined (R1) under {mold.get('version', 'v1')}"


def handle_overdue_check(payload: Dict[str, Any], virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any]) -> Tuple[str, str]:
    """Handle schedule.overdue_check - flag overdue loans."""
    policy = mold.get("policy_params", {})
    window_days = int(policy.get("window_days", 14))
    approval_channel = policy.get("approval_channel", "#it-ops")
    
    vdate = parse_date(virtual_now)
    if not vdate:
        return "rejected", f"Invalid virtual_now for overdue check (R2) under {mold.get('version', 'v1')}"
    
    loans, err = list_loans()
    if err:
        return "rejected", f"Failed to list loans: {err} (R2) under {mold.get('version', 'v1')}"
    
    overdue_count = 0
    for loan in loans:
        due_date_str = loan.get("due_date") or loan.get("dueDate") or ""
        checkout_date_str = loan.get("checkout_date") or loan.get("checkoutDate") or loan.get("assigned_at") or loan.get("start_date") or ""
        
        due_date = parse_date(due_date_str)
        checkout_date = parse_date(checkout_date_str)
        
        is_overdue = False
        if due_date and vdate > due_date:
            is_overdue = True
        elif checkout_date and (vdate - checkout_date).days > window_days:
            is_overdue = True
        
        if is_overdue:
            asset_id = loan.get("asset_id") or loan.get("assetId") or "unknown"
            user_id = loan.get("user_id") or loan.get("userId") or "unknown"
            loan_id = loan.get("id") or loan.get("loan_id") or "unknown"
            msg = f"OVERDUE LOAN: Loan {loan_id} - Asset {asset_id} checked out to {user_id} is overdue (due: {due_date_str or 'N/A'}, checkout: {checkout_date_str or 'N/A'})."
            post_alert(approval_channel, msg)
            overdue_count += 1
    
    return "handled", f"Overdue check completed: {overdue_count} overdue loan(s) flagged in {approval_channel} (R2) under {mold.get('version', 'v1')}"


def main():
    mold = load_mold()
    version = mold.get("version", "v1")
    
    state_path = os.environ.get("RUNTIME_STATE_PATH")
    state = load_state(state_path)
    
    # Ensure sets are sets
    if isinstance(state.get("processed_events"), list):
        state["processed_events"] = set(state["processed_events"])
    
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as e:
            eprint(f"[ERROR] Invalid JSON request: {e}")
            continue
        
        req_id = req.get("id")
        method = req.get("method")
        params = req.get("params", {})
        
        if method == "health":
            resp = {
                "id": req_id,
                "result": {"ok": True, "version": version}
            }
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
            continue
        
        if method != "deliver":
            resp = {
                "id": req_id,
                "error": f"Unknown method: {method}"
            }
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
            continue
        
        kind = params.get("kind", "")
        virtual_now = params.get("virtual_now", "")
        payload = params.get("payload", {})
        
        # Deduplication
        event_id = payload.get("event_id") or f"{kind}-{virtual_now}-{hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:12]}"
        
        if event_id in state["processed_events"]:
            resp = {
                "id": req_id,
                "result": {
                    "status": "handled",
                    "summary": f"Duplicate event {event_id} ignored under {version}"
                }
            }
            sys.stdout.write(json.dumps(resp) + "\n")
            sys.stdout.flush()
            continue
        
        try:
            if kind == "ticket.created":
                status, summary = handle_ticket_created(payload, virtual_now, mold, state)
            elif kind == "approval.decided":
                status, summary = handle_approval_decided(payload, virtual_now, mold, state)
            elif kind == "schedule.overdue_check":
                status, summary = handle_overdue_check(payload, virtual_now, mold, state)
            else:
                status, summary = "rejected", f"Unknown event kind: {kind} under {version}"
        except Exception as e:
            eprint(f"[ERROR] Handler exception: {e}")
            status, summary = "rejected", f"Handler error: {e} under {version}"
        
        # Mark processed only on handled/deferred
        if status in ("handled", "deferred"):
            state["processed_events"].add(event_id)
        
        save_state(state, state_path)
        
        resp = {
            "id": req_id,
            "result": {
                "status": status,
                "summary": summary
            }
        }
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
