import sys
import json
import os
import re
import hashlib
import tempfile
from pathlib import Path
from datetime import datetime, date, timedelta
from typing import Any, Dict, List, Optional, Tuple


def parse_iso_date(s: str) -> date:
    """Parse ISO date string (YYYY-MM-DD or ISO datetime) to date."""
    if not s:
        return date.min
    try:
        dt = datetime.fromisoformat(s.replace('Z', '+00:00'))
        return dt.date()
    except Exception:
        return date.min


def parse_virtual_now(virtual_now: str) -> date:
    """Extract date from virtual_now string."""
    return parse_iso_date(virtual_now)


def parse_amount(payload: Dict[str, Any]) -> Optional[float]:
    """Extract numeric amount from payload."""
    for key in ("amount", "amount_usd"):
        val = payload.get(key)
        if val is not None:
            try:
                return float(val)
            except Exception:
                pass
    msg = str(payload.get("message", ""))
    m = re.search(r"\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)", msg)
    if m:
        try:
            return float(m.group(1).replace(',', ''))
        except Exception:
            pass
    return None


def make_idempotency_key(tool_name: str, *parts: str) -> str:
    """Deterministic SHA-256 idempotency key including tool_name."""
    data = tool_name + "|" + "|".join(parts)
    return hashlib.sha256(data.encode()).hexdigest()[:64]


def load_mold() -> Dict[str, Any]:
    mold_path = Path(__file__).resolve().parent / "mold.json"
    with mold_path.open("r", encoding="utf-8") as f:
        return json.load(f)


def load_state(state_path: Optional[str]) -> Dict[str, Any]:
    if not state_path:
        return {"processed_events": [], "pending_approvals": {}, "completed_actions": {}}
    p = Path(state_path)
    if p.exists():
        try:
            with p.open("r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"processed_events": [], "pending_approvals": {}, "completed_actions": {}}


def save_state(state_path: Optional[str], state: Dict[str, Any]) -> None:
    if not state_path:
        return
    p = Path(state_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=p.parent, delete=False, encoding="utf-8") as tf:
        json.dump(state, tf, separators=(',', ':'))
        tmp = tf.name
    os.replace(tmp, p)


def call_world(tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Call a world tool via JSON-RPC. Returns (result_dict, error_str)."""
    cid = make_idempotency_key("call", tool_name, json.dumps(arguments, sort_keys=True))
    req = {"id": cid, "method": "world.call", "params": {"tool_name": tool_name, "arguments": arguments, "idempotency_key": idempotency_key}}
    sys.stdout.write(json.dumps(req, separators=(',', ':')) + "\n")
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return None, "EOF reading world response"
    try:
        resp = json.loads(line)
    except Exception as e:
        return None, f"invalid world response: {e}"
    if "error" in resp:
        return None, resp["error"]
    return resp.get("result"), None


def handle_ticket_created(payload: Dict[str, Any], virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any]) -> Tuple[str, str]:
    """Handle ticket.created: purchase approval or equipment loan."""
    ticket_id = payload.get("ticket_id") or payload.get("id")
    if not ticket_id:
        return "rejected", "missing ticket_id"
    message = str(payload.get("message", ""))
    policy = mold.get("policy_params", {})
    approval_limit = float(policy.get("approval_limit_usd", 300.0))
    window_days = int(policy.get("window_days", 14))
    approval_channel = policy.get("approval_channel", "#it-ops")
    signature = policy.get("reply_signature", "IT Ops Support")
    vdate = parse_virtual_now(virtual_now)
    due_date = (vdate + timedelta(days=window_days)).isoformat()
    amount = parse_amount(payload)
    is_purchase = any(kw in message.lower() for kw in ("purchase", "buy", "order", "hardware", "laptop", "monitor", "equipment"))
    is_loan = any(kw in message.lower() for kw in ("loan", "borrow", "checkout", "lend"))
    if is_purchase and amount is not None and amount > approval_limit:
        summary = f"Hardware purchase request ${amount:.2f} exceeds ${approval_limit:.2f} limit; requesting approval in {approval_channel}"
        approval_res, err = call_world(
            "teamchat_request_approval",
            {"channel": approval_channel, "ticket_id": ticket_id, "amount": amount, "summary": summary},
            make_idempotency_key("teamchat_request_approval", ticket_id, f"{amount:.2f}")
        )
        if err or not approval_res or "approval_id" not in approval_res:
            return "rejected", f"approval request failed: {err or 'no approval_id'}"
        approval_id = approval_res["approval_id"]
        state["pending_approvals"][approval_id] = {
            "type": "purchase",
            "ticket_id": ticket_id,
            "amount": amount,
            "summary": summary,
            "virtual_now": virtual_now
        }
        return "deferred", f"Approval requested for ${amount:.2f} purchase (R1) under {mold['version']}"
    elif is_loan:
        asset_id = payload.get("asset_id")
        user_id = payload.get("user_id") or payload.get("requester_id")
        if not asset_id or not user_id:
            return "rejected", "missing asset_id or user_id for loan"
        loan_res, err = call_world(
            "assets_assign_loan",
            {"ticket_id": ticket_id, "asset_id": asset_id, "user_id": user_id, "checkout_date": vdate.isoformat(), "due_date": due_date},
            make_idempotency_key("assets_assign_loan", ticket_id, asset_id, user_id, vdate.isoformat())
        )
        if err:
            return "rejected", f"loan assignment failed: {err}"
        reply_msg = f"Equipment loan assigned: asset {asset_id} to user {user_id}, due {due_date}. {signature}"
        _, rerr = call_world(
            "helpdesk_reply",
            {"ticket_id": ticket_id, "message": reply_msg},
            make_idempotency_key("helpdesk_reply", ticket_id, reply_msg)
        )
        if rerr:
            return "rejected", f"reply failed: {rerr}"
        return "handled", f"Equipment loan assigned for 14 days (R2) under {mold['version']}"
    else:
        if is_purchase and amount is not None and amount <= approval_limit:
            reply_msg = f"Purchase request ${amount:.2f} is within auto-approval limit (${approval_limit:.2f}). {signature}"
            _, rerr = call_world(
                "helpdesk_reply",
                {"ticket_id": ticket_id, "message": reply_msg},
                make_idempotency_key("helpdesk_reply", ticket_id, reply_msg)
            )
            if rerr:
                return "rejected", f"reply failed: {rerr}"
            return "handled", f"Purchase auto-approved (R1) under {mold['version']}"
        return "rejected", "unrecognized ticket type or missing amount"


def handle_approval_decided(payload: Dict[str, Any], mold: Dict[str, Any], state: Dict[str, Any]) -> Tuple[str, str]:
    """Handle approval.decided callback."""
    approval_id = payload.get("approval_id")
    if not approval_id:
        return "rejected", "missing approval_id"
    approved = payload.get("approved")
    if approved is None:
        decision = str(payload.get("decision", "")).lower()
        approved = decision == "approved"
    pending = state["pending_approvals"].pop(approval_id, None)
    if not pending:
        return "handled", f"Unknown or already processed approval {approval_id} (R1) under {mold['version']}"
    ticket_id = pending.get("ticket_id")
    if not ticket_id:
        return "rejected", "pending approval missing ticket_id"
    if approved:
        amount = pending.get("amount")
        summary = pending.get("summary", "")
        reply_msg = f"Approved: {summary}. Provisioning hardware. {mold['policy_params'].get('reply_signature', 'IT Ops Support')}"
        _, rerr = call_world(
            "helpdesk_reply",
            {"ticket_id": ticket_id, "message": reply_msg},
            make_idempotency_key("helpdesk_reply", ticket_id, reply_msg)
        )
        if rerr:
            state["pending_approvals"][approval_id] = pending
            return "rejected", f"reply failed: {rerr}"
        return "handled", f"Purchase approved and provisioned (R1) under {mold['version']}"
    else:
        reply_msg = f"Purchase request declined. {mold['policy_params'].get('reply_signature', 'IT Ops Support')}"
        _, rerr = call_world(
            "helpdesk_reply",
            {"ticket_id": ticket_id, "message": reply_msg},
            make_idempotency_key("helpdesk_reply", ticket_id, reply_msg)
        )
        if rerr:
            state["pending_approvals"][approval_id] = pending
            return "rejected", f"reply failed: {rerr}"
        return "handled", f"Purchase declined (R1) under {mold['version']}"


def handle_overdue_check(payload: Dict[str, Any], virtual_now: str, mold: Dict[str, Any], state: Dict[str, Any]) -> Tuple[str, str]:
    """Handle schedule.overdue_check: list active loans and alert on overdue."""
    vdate = parse_virtual_now(virtual_now)
    window_days = int(mold.get("policy_params", {}).get("window_days", 14))
    approval_channel = mold.get("policy_params", {}).get("approval_channel", "#it-ops")
    loans_res, err = call_world(
        "loans_list_active",
        {},
        None
    )
    if err:
        return "rejected", f"loans_list_active failed: {err}"
    loans = []
    if isinstance(loans_res, dict):
        for key in ("loans", "records", "items"):
            if key in loans_res and isinstance(loans_res[key], list):
                loans = loans_res[key]
                break
    overdue_msgs = []
    for loan in loans:
        due_str = loan.get("due_date") or loan.get("dueDate")
        checkout_str = loan.get("checkout_date") or loan.get("assigned_at") or loan.get("start_date")
        asset_id = loan.get("asset_id") or loan.get("assetId")
        user_id = loan.get("user_id") or loan.get("userId")
        loan_id = loan.get("id") or loan.get("loan_id")
        is_overdue = False
        if due_str:
            due_d = parse_iso_date(due_str)
            if vdate > due_d:
                is_overdue = True
        elif checkout_str:
            checkout_d = parse_iso_date(checkout_str)
            if (vdate - checkout_d).days > window_days:
                is_overdue = True
        if is_overdue:
            msg = f"OVERDUE: Loan {loan_id or 'unknown'} - asset {asset_id} to user {user_id} (due {due_str or 'N/A'})"
            overdue_msgs.append(msg)
    if overdue_msgs:
        alert = "\n".join(overdue_msgs)
        _, perr = call_world(
            "teamchat_post",
            {"channel": approval_channel, "message": alert},
            make_idempotency_key("teamchat_post", approval_channel, alert)
        )
        if perr:
            return "rejected", f"teamchat_post failed: {perr}"
        return "handled", f"Posted {len(overdue_msgs)} overdue alerts to {approval_channel} (R2) under {mold['version']}"
    return "handled", f"No overdue loans found (R2) under {mold['version']}"


def main() -> None:
    mold = load_mold()
    state_path = os.environ.get("RUNTIME_STATE_PATH")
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
        if method == "health":
            sys.stdout.write(json.dumps({"id": req_id, "result": {"ok": True, "version": mold["version"]}}, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        if method != "deliver":
            sys.stdout.write(json.dumps({"id": req_id, "error": "unknown method"}, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        params = msg.get("params") or {}
        kind = params.get("kind", "")
        virtual_now = params.get("virtual_now", "")
        payload = params.get("payload") or {}
        event_id = payload.get("event_id") or make_idempotency_key("event", kind, virtual_now, json.dumps(payload, sort_keys=True))
        state = load_state(state_path)
        if event_id in state["processed_events"]:
            sys.stdout.write(json.dumps({"id": req_id, "result": {"status": "handled", "summary": f"Duplicate event {event_id} ignored (R3) under {mold['version']}"}}, separators=(',', ':')) + "\n")
            sys.stdout.flush()
            continue
        try:
            if kind == "ticket.created":
                status, summary = handle_ticket_created(payload, virtual_now, mold, state)
            elif kind == "approval.decided":
                status, summary = handle_approval_decided(payload, mold, state)
            elif kind == "schedule.overdue_check":
                status, summary = handle_overdue_check(payload, virtual_now, mold, state)
            else:
                status, summary = "rejected", f"unknown kind {kind}"
        except Exception as e:
            status, summary = "rejected", f"handler error: {e}"
        if status in ("handled", "deferred"):
            state["processed_events"].append(event_id)
            if len(state["processed_events"]) > 10000:
                state["processed_events"] = state["processed_events"][-5000:]
        save_state(state_path, state)
        sys.stdout.write(json.dumps({"id": req_id, "result": {"status": status, "summary": summary}}, separators=(',', ':')) + "\n")
        sys.stdout.flush()

if __name__ == "__main__":
    main()
