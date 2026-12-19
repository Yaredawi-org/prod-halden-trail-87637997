#!/usr/bin/env python3
"""
IT Ops Policy Engine - stdio JSON-RPC server
Handles hardware purchase approvals, equipment loans, and overdue checks.
"""
import sys
import json
import os
import re
import hashlib
import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def log_debug(msg: str) -> None:
    sys.stderr.write(f"[DEBUG] {msg}\n")
    sys.stderr.flush()


def log_error(msg: str) -> None:
    sys.stderr.write(f"[ERROR] {msg}\n")
    sys.stderr.flush()


def parse_date(date_str: str) -> Optional[datetime.date]:
    """Parse YYYY-MM-DD or ISO timestamp to date."""
    if not date_str:
        return None
    try:
        # Try date-only first
        return datetime.date.fromisoformat(date_str[:10])
    except ValueError:
        try:
            # Try full ISO timestamp
            dt = datetime.datetime.fromisoformat(date_str.replace('Z', '+00:00'))
            return dt.date()
        except ValueError as e:
            log_error(f"Failed to parse date '{date_str}': {e}")
            return None


def parse_virtual_now(virtual_now: str) -> datetime.date:
    """Extract date from virtual_now string."""
    d = parse_date(virtual_now)
    if d is None:
        log_error(f"Invalid virtual_now '{virtual_now}', using epoch")
        return datetime.date(1970, 1, 1)
    return d


def extract_amount(text: str) -> Optional[float]:
    """Extract first $ amount from text."""
    if not text:
        return None
    match = re.search(r'\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)', text)
    if match:
        try:
            return round(float(match.group(1).replace(',', '')), 2)
        except ValueError:
            return None
    return None


def get_amount(payload: Dict[str, Any], subject: str, body: str) -> Optional[float]:
    """Get amount from structured fields first, then text."""
    for key in ('amount', 'amount_usd', 'price', 'cost', 'total'):
        val = payload.get(key)
        if val is not None:
            try:
                return round(float(val), 2)
            except (ValueError, TypeError):
                pass
    combined = f"{subject} {body}"
    return extract_amount(combined)


def make_idempotency_key(tool_name: str, *parts: str) -> str:
    """Create deterministic idempotency key including tool name."""
    content = tool_name + '|' + '|'.join(str(p) for p in parts)
    return hashlib.sha256(content.encode()).hexdigest()[:32]


def load_mold() -> Dict[str, Any]:
    """Load mold.json from script directory."""
    script_dir = Path(__file__).parent
    mold_path = script_dir / 'mold.json'
    with mold_path.open('r', encoding='utf-8') as f:
        return json.load(f)


def load_state(state_path: Optional[str]) -> Dict[str, Any]:
    """Load runtime state from file or return empty."""
    if state_path and os.path.exists(state_path):
        try:
            with open(state_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            log_error(f"Failed to load state from {state_path}: {e}")
    return {"processed_events": [], "pending_approvals": {}, "completed_actions": {}}


def save_state(state: Dict[str, Any], state_path: Optional[str]) -> None:
    """Save runtime state atomically."""
    if not state_path:
        return
    try:
        tmp_path = state_path + '.tmp'
        with open(tmp_path, 'w', encoding='utf-8') as f:
            json.dump(state, f, separators=(',', ':'))
        os.replace(tmp_path, state_path)
    except OSError as e:
        log_error(f"Failed to save state to {state_path}: {e}")


def world_call(tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Tuple[bool, Dict[str, Any]]:
    """Call a world tool via stdio JSON-RPC. Returns (success, response)."""
    call_id = make_idempotency_key('world.call', tool_name, json.dumps(arguments, sort_keys=True))
    request = {
        "id": call_id,
        "method": "world.call",
        "params": {
            "tool_name": tool_name,
            "arguments": arguments,
            "idempotency_key": idempotency_key
        }
    }
    sys.stdout.write(json.dumps(request, separators=(',', ':')) + '\n')
    sys.stdout.flush()
    
    line = sys.stdin.readline()
    if not line:
        log_error("EOF reading world.call response")
        return False, {"error": "EOF"}
    try:
        response = json.loads(line)
    except json.JSONDecodeError as e:
        log_error(f"Invalid JSON from world.call: {e}")
        return False, {"error": "invalid_json"}
    
    if 'error' in response:
        log_error(f"World call {tool_name} error: {response['error']}")
        return False, response['error']
    return True, response.get('result', {})


def handle_ticket_created(params: Dict[str, Any], mold: Dict[str, Any], state: Dict[str, Any], virtual_now_date: datetime.date) -> Dict[str, Any]:
    """Handle ticket.created event."""
    payload = params.get('payload', {}) or {}
    ticket_id = payload.get('ticket_id') or payload.get('id') or ''
    subject = payload.get('subject') or ''
    body = payload.get('message') or payload.get('description') or payload.get('body') or payload.get('text') or ''
    requester_id = payload.get('requester_id') or payload.get('user_id') or payload.get('author_id') or ''
    
    if not ticket_id:
        return {"status": "rejected", "summary": "Missing ticket_id"}
    
    # Check if already processed
    event_id = payload.get('event_id') or make_idempotency_key('ticket.created', ticket_id, subject[:50])
    if event_id in state['processed_events']:
        return {"status": "handled", "summary": f"Duplicate event {event_id} (R1) under {mold['version']}"}
    
    policy = mold.get('policy_params', {})
    approval_limit = policy.get('approval_limit_usd', 300.0)
    approval_channel = policy.get('approval_channel', '#it-ops')
    signature = policy.get('reply_signature', 'IT Ops Support')
    window_days = policy.get('window_days', 14)
    
    amount = get_amount(payload, subject, body)
    combined_text = f"{subject} {body}".lower()
    
    # STRUCTURED-FIRST: Check for equipment loan request (has asset_id/user_id, no amount)
    asset_id = payload.get('asset_id')
    user_id = payload.get('user_id') or requester_id
    is_loan_request = bool(asset_id and user_id and amount is None)
    
    if is_loan_request:
        # Equipment loan - assign for window_days
        checkout_date = virtual_now_date.isoformat()
        due_date = (virtual_now_date + datetime.timedelta(days=window_days)).isoformat()
        
        idem_key = make_idempotency_key('assets_assign_loan', ticket_id, asset_id, user_id, checkout_date)
        ok, result = world_call('assets_assign_loan', {
            'ticket_id': ticket_id,
            'asset_id': asset_id,
            'user_id': user_id,
            'checkout_date': checkout_date,
            'due_date': due_date
        }, idem_key)
        
        if ok:
            state['processed_events'].append(event_id)
            return {
                "status": "handled",
                "summary": f"Equipment loan assigned: asset {asset_id} to {user_id}, due {due_date} (R2) under {mold['version']}"
            }
        else:
            return {"status": "rejected", "summary": f"Failed to assign loan: {result}"}
    
    # Hardware purchase request - check amount threshold
    if amount is not None and amount > approval_limit:
        # Requires approval
        summary = f"Hardware purchase request: {subject[:100]} (${amount:.2f})"
        idem_key = make_idempotency_key('teamchat_request_approval', ticket_id, str(amount))
        ok, result = world_call('teamchat_request_approval', {
            'channel': approval_channel,
            'ticket_id': ticket_id,
            'amount': amount,
            'summary': summary
        }, idem_key)
        
        if ok and 'approval_id' in result:
            approval_id = result['approval_id']
            state['pending_approvals'][approval_id] = {
                'ticket_id': ticket_id,
                'amount': amount,
                'summary': summary,
                'event_id': event_id
            }
            state['processed_events'].append(event_id)
            return {
                "status": "deferred",
                "summary": f"Approval requested for ${amount:.2f} purchase (approval_id={approval_id}) (R1) under {mold['version']}"
            }
        else:
            return {"status": "rejected", "summary": f"Failed to request approval: {result}"}
    
    # Amount <= limit or no amount - auto-approve / acknowledge
    if amount is not None:
        msg = f"Hardware purchase request for ${amount:.2f} acknowledged (within auto-approval limit). {signature}"
    else:
        msg = f"Request received: {subject[:100]}. {signature}"
    
    idem_key = make_idempotency_key('helpdesk_reply', ticket_id, msg[:50])
    ok, _ = world_call('helpdesk_reply', {'ticket_id': ticket_id, 'message': msg}, idem_key)
    
    if ok:
        state['processed_events'].append(event_id)
        return {
            "status": "handled",
            "summary": f"Request acknowledged (amount=${amount}) (R1) under {mold['version']}"
        }
    return {"status": "rejected", "summary": "Failed to send acknowledgment"}


def handle_approval_decided(params: Dict[str, Any], mold: Dict[str, Any], state: Dict[str, Any], virtual_now_date: datetime.date) -> Dict[str, Any]:
    """Handle approval.decided event."""
    payload = params.get('payload', {}) or {}
    
    # Support multiple field names for approval ID and decision
    approval_id = payload.get('approval_id') or payload.get('id') or ''
    approved = payload.get('approved')
    if approved is None:
        decision = payload.get('decision', '').lower()
        approved = decision == 'approved'
    
    if not approval_id:
        return {"status": "rejected", "summary": "Missing approval_id"}
    
    # Deduplicate by event_id
    event_id = payload.get('event_id') or make_idempotency_key('approval.decided', approval_id, str(approved))
    if event_id in state['processed_events']:
        return {"status": "handled", "summary": f"Duplicate approval decision {event_id} (R1) under {mold['version']}"}
    
    pending = state['pending_approvals'].pop(approval_id, None)
    if not pending:
        return {"status": "handled", "summary": f"Unknown approval_id {approval_id} (R1) under {mold['version']}"}
    
    ticket_id = pending.get('ticket_id', '')
    amount = pending.get('amount', 0)
    signature = mold.get('policy_params', {}).get('reply_signature', 'IT Ops Support')
    
    if approved:
        # Execute the purchase provisioning
        msg = f"Hardware purchase approved for ${amount:.2f}. Provisioning initiated. {signature}"
        idem_key = make_idempotency_key('helpdesk_reply', ticket_id, 'approved')
        ok, _ = world_call('helpdesk_reply', {'ticket_id': ticket_id, 'message': msg}, idem_key)
        
        if ok:
            state['completed_actions'][approval_id] = {'status': 'approved', 'ticket_id': ticket_id}
            state['processed_events'].append(event_id)
            return {
                "status": "handled",
                "summary": f"Purchase approved and provisioned for ${amount:.2f} (R1) under {mold['version']}"
            }
        else:
            return {"status": "rejected", "summary": "Failed to send approval notification"}
    else:
        # Rejected
        msg = f"Hardware purchase request for ${amount:.2f} was not approved. {signature}"
        idem_key = make_idempotency_key('helpdesk_reply', ticket_id, 'rejected')
        ok, _ = world_call('helpdesk_reply', {'ticket_id': ticket_id, 'message': msg}, idem_key)
        
        if ok:
            state['completed_actions'][approval_id] = {'status': 'rejected', 'ticket_id': ticket_id}
            state['processed_events'].append(event_id)
            return {
                "status": "handled",
                "summary": f"Purchase rejected for ${amount:.2f} (R1) under {mold['version']}"
            }
        return {"status": "rejected", "summary": "Failed to send rejection notification"}


def handle_overdue_check(params: Dict[str, Any], mold: Dict[str, Any], state: Dict[str, Any], virtual_now_date: datetime.date) -> Dict[str, Any]:
    """Handle schedule.overdue_check event."""
    policy = mold.get('policy_params', {})
    window_days = policy.get('window_days', 14)
    channel = policy.get('approval_channel', '#it-ops')
    
    # Read-only call - idempotency_key: null
    ok, result = world_call('loans_list_active', {}, None)
    
    if not ok:
        return {"status": "rejected", "summary": f"Failed to list active loans: {result}"}
    
    # Handle multiple response shapes
    loans = []
    if isinstance(result, dict):
        for key in ('loans', 'records', 'items'):
            val = result.get(key)
            if isinstance(val, list):
                loans = val
                break
            elif isinstance(val, dict):
                loans = list(val.values())
                break
    elif isinstance(result, list):
        loans = result
    
    overdue_count = 0
    for loan in loans:
        if not isinstance(loan, dict):
            continue
        
        # Check due_date first
        due_date_str = loan.get('due_date') or loan.get('dueDate')
        due_date = parse_date(due_date_str) if due_date_str else None
        
        # Fallback: checkout_date / assigned_at / start_date + window_days
        if due_date is None:
            for key in ('checkout_date', 'assigned_at', 'start_date', 'checkoutDate', 'assignedAt', 'startDate'):
                checkout_str = loan.get(key)
                if checkout_str:
                    checkout_date = parse_date(checkout_str)
                    if checkout_date:
                        due_date = checkout_date + datetime.timedelta(days=window_days)
                        break
        
        if due_date and virtual_now_date > due_date:
            overdue_count += 1
            asset_id = loan.get('asset_id') or loan.get('assetId') or 'unknown'
            user_id = loan.get('user_id') or loan.get('userId') or 'unknown'
            ticket_id = loan.get('ticket_id') or loan.get('ticketId') or ''
            
            msg = f"OVERDUE: Asset {asset_id} loaned to {user_id} was due {due_date.isoformat()} (>{window_days} days)"
            if ticket_id:
                msg += f" (ticket {ticket_id})"
            
            idem_key = make_idempotency_key('teamchat_post', channel, asset_id, user_id, due_date.isoformat())
            world_call('teamchat_post', {'channel': channel, 'message': msg}, idem_key)
    
    event_id = params.get('event_id') or make_idempotency_key('schedule.overdue_check', virtual_now_date.isoformat())
    if event_id not in state['processed_events']:
        state['processed_events'].append(event_id)
    
    return {
        "status": "handled",
        "summary": f"Overdue check completed: {overdue_count} overdue loan(s) flagged (R2) under {mold['version']}"
    }

def main() -> None:
    mold = load_mold()
    version = mold.get('version', 'v1')
    
    # Load state once (or per-delivery if RUNTIME_STATE_PATH set)
    state_path = os.environ.get('RUNTIME_STATE_PATH')
    state = load_state(state_path)
    
    log_debug(f"IT Ops Policy Engine {version} started, state_path={state_path}")
    
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        
        # Reload state if path configured (for blue-green swaps)
        if state_path:
            state = load_state(state_path)
        
        try:
            request = json.loads(line)
        except json.JSONDecodeError as e:
            log_error(f"Invalid request JSON: {e}")
            continue
        
        req_id = request.get('id')
        method = request.get('method')
        params = request.get('params', {}) or {}
        
        if method == 'health':
            response = {
                "id": req_id,
                "result": {"ok": True, "version": version}
            }
            sys.stdout.write(json.dumps(response, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        if method != 'deliver':
            response = {
                "id": req_id,
                "error": f"Unknown method: {method}"
            }
            sys.stdout.write(json.dumps(response, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        kind = params.get('kind', '')
        virtual_now = params.get('virtual_now', '')
        virtual_now_date = parse_virtual_now(virtual_now)
        
        try:
            if kind == 'ticket.created':
                result = handle_ticket_created(params, mold, state, virtual_now_date)
            elif kind == 'approval.decided':
                result = handle_approval_decided(params, mold, state, virtual_now_date)
            elif kind == 'schedule.overdue_check':
                result = handle_overdue_check(params, mold, state, virtual_now_date)
            else:
                result = {"status": "rejected", "summary": f"Unknown event kind: {kind}"}
        except Exception as e:
            log_error(f"Handler error for {kind}: {e}")
            result = {"status": "rejected", "summary": f"Internal error: {e}"}
        
        # Save state after handling
        save_state(state, state_path)
        
        response = {
            "id": req_id,
            "result": result
        }
        sys.stdout.write(json.dumps(response, separators=(',', ':')) + '\n')
        sys.stdout.flush()

if __name__ == '__main__':
    main()
