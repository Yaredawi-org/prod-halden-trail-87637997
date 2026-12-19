import sys
import json
import os
import re
import hashlib
import tempfile
from pathlib import Path
from datetime import datetime, date, timezone
from typing import Any, Dict, List, Optional


def parse_iso_date(s: str) -> date:
    """Parse ISO date or datetime string to date (UTC)."""
    if not s:
        return date.today()
    try:
        dt = datetime.fromisoformat(s.replace('Z', '+00:00'))
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc)
        return dt.date()
    except Exception:
        return date.today()


def parse_virtual_now(s: str) -> date:
    return parse_iso_date(s)


def extract_amount(payload: Dict[str, Any]) -> Optional[float]:
    """Extract numeric amount from payload fields or $ pattern in text."""
    for key in ("amount", "amount_usd", "cost", "price"):
        val = payload.get(key)
        if val is not None:
            try:
                return float(val)
            except Exception:
                pass
    text = " ".join(str(payload.get(k, "")) for k in ("subject", "message", "description", "body", "text"))
    m = re.search(r"\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", text)
    if m:
        try:
            return float(m.group(1).replace(',', ''))
        except Exception:
            pass
    return None


def make_idempotency_key(tool_name: str, *parts: str) -> str:
    """Deterministic SHA-256 key including tool_name."""
    data = "|".join([tool_name] + [str(p) for p in parts])
    return hashlib.sha256(data.encode()).hexdigest()[:64]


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
    return {"processed_events": [], "pending_approvals": {}, "completed_actions": []}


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


def world_call(tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Dict[str, Any]:
    req = {
        "id": f"wc-{make_idempotency_key(tool_name, json.dumps(arguments, sort_keys=True))}",
        "method": "world.call",
        "params": {
            "tool_name": tool_name,
            "arguments": arguments,
            "idempotency_key": idempotency_key
        }
    }
    sys.stdout.write(json.dumps(req, separators=(',', ':')) + "\n")
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return {"error": "no response from world"}
    try:
        resp = json.loads(line)
    except Exception:
        return {"error": "invalid json from world"}
    if "error" in resp:
        return {"error": resp["error"]}
    return resp.get("result", {})


def handle_ticket_created(payload: Dict[str, Any], virtual_now: date, mold: Dict[str, Any], state: Dict[str, Any]) -> Dict[str, Any]:
    ticket_id = payload.get("ticket_id") or payload.get("id") or "unknown"
    subject = payload.get("subject", "")
    message = payload.get("message", "")
    text = f"{subject} {message}".lower()
    amount = extract_amount(payload)
    approval_limit = float(mold.get("policy_params", {}).get("approval_limit_usd", 300.0))
    channel = mold.get("policy_params", {}).get("approval_channel", "#it-ops")
    signature = mold.get("policy_params", {}).get("reply_signature", "IT Ops Support")
    window_days = int(mold.get("policy_params", {}).get("window_days", 14))
    applied_rules = []

    # Hardware purchase request detection (broad, not keyword-whitelist)
    purchase_kw = ["purchase", "buy", "order", "procure", "acquire", "request", "need", "want"]
    hardware_kw = ["hardware", "laptop", "monitor", "dock", "keyboard", "mouse", "headset", "webcam", "desktop", "workstation", "server", "storage", "network", "cable", "adapter", "charger", "battery", "ram", "ssd", "hdd", "gpu", "cpu", "motherboard", "psu", "case", "fan", "cooler", "ups", "rack", "switch", "router", "firewall", "access point", "ap", "phone", "tablet", "printer", "scanner", "projector", "display", "screen", "peripheral", "accessory", "component", "part", "equipment", "device", "machine", "computer", "macbook", "thinkpad", "surface", "ipad", "iphone", "android"]
    is_purchase = any(kw in text for kw in purchase_kw)
    is_hardware = any(kw in text for kw in hardware_kw)

    if is_purchase and is_hardware and amount is not None:
        if amount > approval_limit:
            # Requires approval
            summary = f"Hardware purchase request ${amount:.2f} for ticket {ticket_id} exceeds ${approval_limit:.2f} limit"
            ikey = make_idempotency_key("teamchat_request_approval", ticket_id, f"{amount:.2f}")
            result = world_call("teamchat_request_approval", {
                "channel": channel,
                "ticket_id": ticket_id,
                "amount": amount,
                "summary": summary
            }, ikey)
            if "error" in result or "approval_id" not in result:
                # Fail-closed: reject
                err_msg = result.get("error", "approval request failed")
                world_call("helpdesk_reply", {
                    "ticket_id": ticket_id,
                    "message": f"Purchase request requires approval but approval could not be requested: {err_msg}. \n---\n{signature}"
                }, make_idempotency_key("helpdesk_reply", ticket_id, "approval_failed"))
                applied_rules.append("R1")
                return {"status": "rejected", "summary": f"Rejected purchase >${approval_limit:.2f} (R1) under {mold['version']}: {err_msg}"}
            approval_id = result["approval_id"]
            state["pending_approvals"][approval_id] = {
                "type": "purchase",
                "ticket_id": ticket_id,
                "amount": amount,
                "summary": summary,
                "virtual_now": virtual_now.isoformat()
            }
            world_call("helpdesk_reply", {
                "ticket_id": ticket_id,
                "message": f"Your hardware purchase request (${amount:.2f}) requires approval in {channel}. Awaiting decision. \n---\n{signature}"
            }, make_idempotency_key("helpdesk_reply", ticket_id, "approval_requested"))
            world_call("helpdesk_set_status", {
                "ticket_id": ticket_id,
                "status": "waiting_on_customer"
            }, make_idempotency_key("helpdesk_set_status", ticket_id, "waiting_on_customer"))
            applied_rules.append("R1")
            return {"status": "deferred", "summary": f"Deferred purchase >${approval_limit:.2f} pending approval {approval_id} (R1) under {mold['version']}"}
        else:
            # At or below limit: auto-approve
            world_call("helpdesk_reply", {
                "ticket_id": ticket_id,
                "message": f"Your hardware purchase request (${amount:.2f}) is within the auto-approval limit (${approval_limit:.2f}). Proceeding with provisioning. \n---\n{signature}"
            }, make_idempotency_key("helpdesk_reply", ticket_id, "auto_approved"))
            world_call("helpdesk_set_status", {
                "ticket_id": ticket_id,
                "status": "solved"
            }, make_idempotency_key("helpdesk_set_status", ticket_id, "solved"))
            applied_rules.append("R1")
            return {"status": "handled", "summary": f"Auto-approved purchase <=${approval_limit:.2f} (R1) under {mold['version']}"}

    # Equipment loan request detection
    loan_kw = ["loan", "borrow", "checkout", "check out", "lend", "temporary", "short-term", "short term", "equipment loan"]
    is_loan = any(kw in text for kw in loan_kw)
    if is_loan:
        user_id = payload.get("user_id") or payload.get("requester_id") or payload.get("email") or "unknown"
        asset_id = payload.get("asset_id") or payload.get("equipment_id") or "unknown"
        checkout_date = virtual_now
        due_date = date.fromordinal(checkout_date.toordinal() + window_days)
        ikey = make_idempotency_key("assets_assign_loan", ticket_id, asset_id, user_id, checkout_date.isoformat())
        result = world_call("assets_assign_loan", {
            "ticket_id": ticket_id,
            "asset_id": asset_id,
            "user_id": user_id,
            "checkout_date": checkout_date.isoformat(),
            "due_date": due_date.isoformat()
        }, ikey)
        if "error" in result:
            world_call("helpdesk_reply", {
                "ticket_id": ticket_id,
                "message": f"Could not assign equipment loan: {result['error']}. \n---\n{signature}"
            }, make_idempotency_key("helpdesk_reply", ticket_id, "loan_failed"))
            applied_rules.append("R2")
            return {"status": "rejected", "summary": f"Loan assignment failed (R2) under {mold['version']}: {result['error']}"}
        world_call("helpdesk_reply", {
            "ticket_id": ticket_id,
            "message": f"Equipment loan assigned: asset {asset_id} checked out until {due_date.isoformat()} ({window_days} days). \n---\n{signature}"
        }, make_idempotency_key("helpdesk_reply", ticket_id, "loan_assigned"))
        world_call("helpdesk_set_status", {
            "ticket_id": ticket_id,
            "status": "solved"
        }, make_idempotency_key("helpdesk_set_status", ticket_id, "solved"))
        applied_rules.append("R2")
        return {"status": "handled", "summary": f"Assigned {window_days}-day equipment loan (R2) under {mold['version']}"}

    # Default: acknowledge
    world_call("helpdesk_reply", {
        "ticket_id": ticket_id,
        "message": f"Received your request. We'll review and follow up. \n---\n{signature}"
    }, make_idempotency_key("helpdesk_reply", ticket_id, "acknowledged"))
    return {"status": "handled", "summary": f"Acknowledged ticket (no specific rule) under {mold['version']}"}


def handle_approval_decided(payload: Dict[str, Any], virtual_now: date, mold: Dict[str, Any], state: Dict[str, Any]) -> Dict[str, Any]:
    approval_id = payload.get("approval_id") or payload.get("id")
    if not approval_id:
        return {"status": "rejected", "summary": f"Missing approval_id (R1) under {mold['version']}"}
    pending = state["pending_approvals"].pop(approval_id, None)
    if not pending:
        return {"status": "handled", "summary": f"Unknown or already processed approval {approval_id} (R1) under {mold['version']}"}
    # Dedupe by event_id
    event_id = payload.get("event_id") or f"approval-{approval_id}"
    if event_id in state["processed_events"]:
        return {"status": "handled", "summary": f"Duplicate approval decision {event_id} (R1) under {mold['version']}"}
    approved = payload.get("approved")
    if approved is None:
        decision = str(payload.get("decision", "")).lower()
        approved = (decision == "approved")
    ticket_id = pending.get("ticket_id")
    amount = pending.get("amount")
    signature = mold.get("policy_params", {}).get("reply_signature", "IT Ops Support")
    if approved:
        world_call("helpdesk_reply", {
            "ticket_id": ticket_id,
            "message": f"Your hardware purchase request (${amount:.2f}) has been approved. Proceeding with provisioning. \n---\n{signature}"
        }, make_idempotency_key("helpdesk_reply", ticket_id, "approved"))
        world_call("helpdesk_set_status", {
            "ticket_id": ticket_id,
            "status": "solved"
        }, make_idempotency_key("helpdesk_set_status", ticket_id, "solved"))
        state["processed_events"].append(event_id)
        return {"status": "handled", "summary": f"Executed approved purchase (R1) under {mold['version']}"}
    else:
        world_call("helpdesk_reply", {
            "ticket_id": ticket_id,
            "message": f"Your hardware purchase request (${amount:.2f}) was not approved. Request closed. \n---\n{signature}"
        }, make_idempotency_key("helpdesk_reply", ticket_id, "rejected"))
        world_call("helpdesk_set_status", {
            "ticket_id": ticket_id,
            "status": "solved"
        }, make_idempotency_key("helpdesk_set_status", ticket_id, "solved"))
        state["processed_events"].append(event_id)
        return {"status": "handled", "summary": f"Closed rejected purchase (R1) under {mold['version']}"}


def handle_overdue_check(payload: Dict[str, Any], virtual_now: date, mold: Dict[str, Any], state: Dict[str, Any]) -> Dict[str, Any]:
    window_days = int(mold.get("policy_params", {}).get("window_days", 14))
    channel = mold.get("policy_params", {}).get("approval_channel", "#it-ops")
    # Read-only call
    result = world_call("loans_list_active", {}, None)
    loans = []
    if isinstance(result, dict):
        for key in ("loans", "records", "items", "data"):
            val = result.get(key)
            if isinstance(val, list):
                loans = val
                break
    overdue_count = 0
    for loan in loans:
        if not isinstance(loan, dict):
            continue
        due_str = loan.get("due_date") or loan.get("dueDate") or loan.get("return_date") or loan.get("returnDate")
        checkout_str = loan.get("checkout_date") or loan.get("checkoutDate") or loan.get("assigned_at") or loan.get("start_date") or loan.get("startDate")
        asset_id = loan.get("asset_id") or loan.get("assetId") or loan.get("id") or "unknown"
        user_id = loan.get("user_id") or loan.get("userId") or loan.get("requester") or "unknown"
        loan_id = loan.get("loan_id") or loan.get("id") or asset_id
        overdue = False
        if due_str:
            try:
                due_date = parse_iso_date(due_str)
                if virtual_now > due_date:
                    overdue = True
            except Exception:
                pass
        if not overdue and checkout_str:
            try:
                checkout_date = parse_iso_date(checkout_str)
                days_out = (virtual_now - checkout_date).days
                if days_out > window_days:
                    overdue = True
            except Exception:
                pass
        if overdue:
            overdue_count += 1
            msg = f"OVERDUE LOAN: asset {asset_id} (loan {loan_id}) checked out to {user_id} is past due (window {window_days} days)."
            world_call("teamchat_post", {
                "channel": channel,
                "message": msg
            }, make_idempotency_key("teamchat_post", channel, loan_id, virtual_now.isoformat()))
    return {"status": "handled", "summary": f"Overdue check scanned {len(loans)} loans, flagged {overdue_count} overdue (R2) under {mold['version']}"}


def main() -> None:
    mold = load_mold()
    state_path = os.environ.get("RUNTIME_STATE_PATH")
    state = load_state(state_path)
    # Ensure keys exist
    state.setdefault("processed_events", [])
    state.setdefault("pending_approvals", {})
    state.setdefault("completed_actions", [])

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
            resp = {"id": req_id, "result": {"ok": True, "version": mold.get("version", "v1")}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        if method != "deliver":
            resp = {"id": req_id, "result": {"status": "rejected", "summary": f"Unknown method {method} under {mold.get('version','v1')}"}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        kind = params.get("kind", "")
        virtual_now_str = params.get("virtual_now", "")
        payload = params.get("payload") or {}
        virtual_now = parse_virtual_now(virtual_now_str)
        event_id = payload.get("event_id") or f"evt-{make_idempotency_key(kind, virtual_now_str, json.dumps(payload, sort_keys=True))}"
        if event_id in state["processed_events"]:
            resp = {"id": req_id, "result": {"status": "handled", "summary": f"Duplicate event {event_id} under {mold.get('version','v1')}"}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        try:
            if kind == "ticket.created":
                result = handle_ticket_created(payload, virtual_now, mold, state)
            elif kind == "approval.decided":
                result = handle_approval_decided(payload, virtual_now, mold, state)
            elif kind == "schedule.overdue_check":
                result = handle_overdue_check(payload, virtual_now, mold, state)
            else:
                result = {"status": "rejected", "summary": f"Unsupported event kind {kind} under {mold.get('version','v1')}"}
            if result.get("status") in ("handled", "deferred"):
                state["processed_events"].append(event_id)
            save_state(state_path, state)
            resp = {"id": req_id, "result": result}
        except Exception as e:
            resp = {"id": req_id, "result": {"status": "rejected", "summary": f"Internal error: {e} under {mold.get('version','v1')}"}}
        sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
        sys.stdout.flush()

if __name__ == "__main__":
    main()
