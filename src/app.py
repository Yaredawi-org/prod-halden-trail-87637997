import sys
import json
import os
import re
import hashlib
import datetime
from pathlib import Path

def parse_iso_date(s: str):
    if not s:
        return None
    s = s.strip()
    if s.endswith('Z'):
        s = s[:-1] + '+00:00'
    try:
        return datetime.datetime.fromisoformat(s)
    except Exception:
        for fmt in ('%Y-%m-%d', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%dT%H:%M:%S.%f'):
            try:
                return datetime.datetime.strptime(s, fmt)
            except Exception:
                pass
    return None

def to_date(dt):
    if dt is None:
        return None
    if isinstance(dt, datetime.datetime):
        return dt.date()
    return dt

def load_mold():
    mold_path = Path(__file__).resolve().parent / "mold.json"
    with mold_path.open('r', encoding='utf-8') as f:
        return json.load(f)

def load_state(state_path: str):
    if not state_path:
        return None
    p = Path(state_path)
    if p.exists():
        try:
            with p.open('r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            return {"processed_events": [], "pending_approvals": {}, "completed_actions": []}
    return {"processed_events": [], "pending_approvals": {}, "completed_actions": []}

def save_state(state_path: str, state: dict):
    if not state_path:
        return
    p = Path(state_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + '.tmp')
    with tmp.open('w', encoding='utf-8') as f:
        json.dump(state, f, separators=(',', ':'))
    tmp.replace(p)

def make_idempotency_key(tool_name: str, *parts) -> str:
    s = tool_name + '|' + '|'.join(str(p) for p in parts)
    return hashlib.sha256(s.encode('utf-8')).hexdigest()[:64]

def extract_amount(payload: dict):
    for key in ('amount', 'amount_usd'):
        v = payload.get(key)
        if v is not None:
            try:
                return float(v)
            except Exception:
                pass
    text = ' '.join(filter(None, [str(payload.get('subject', '')), str(payload.get('message', ''))]))
    m = re.search(r'\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)', text)
    if m:
        try:
            return float(m.group(1).replace(',', ''))
        except Exception:
            pass
    return None

def is_hardware_purchase(payload: dict) -> bool:
    text = ' '.join(filter(None, [str(payload.get('subject', '')).lower(), str(payload.get('message', '')).lower()]))
    keywords = ['hardware', 'purchase', 'buy', 'procure', 'equipment', 'laptop', 'desktop', 'monitor', 'server', 'device', 'computer', 'peripheral', 'accessory']
    return any(k in text for k in keywords)

def is_loan_request(payload: dict) -> bool:
    text = ' '.join(filter(None, [str(payload.get('subject', '')).lower(), str(payload.get('message', '')).lower()]))
    keywords = ['loan', 'borrow', 'checkout', 'lend', 'equipment loan', 'borrow equipment']
    return any(k in text for k in keywords)

def call_world(tool_name: str, arguments: dict, idempotency_key: str | None):
    req = {
        "id": make_idempotency_key('world.call', tool_name, idempotency_key or ''),
        "method": "world.call",
        "params": {
            "tool_name": tool_name,
            "arguments": arguments,
            "idempotency_key": idempotency_key
        }
    }
    sys.stdout.write(json.dumps(req, separators=(',', ':')) + '\n')
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return {"error": "EOF"}
    try:
        resp = json.loads(line)
    except Exception:
        return {"error": "invalid json"}
    if 'error' in resp:
        return {"error": resp['error']}
    return resp.get('result', {})

def handle_ticket_created(req_id: str, virtual_now: str, payload: dict, mold: dict, state: dict, state_path: str):
    policy = mold.get('policy_params', {})
    approval_limit = float(policy.get('approval_limit_usd', 300.0))
    window_days = int(policy.get('window_days', 14))
    approval_channel = policy.get('approval_channel', '#it-ops')
    signature = policy.get('reply_signature', 'IT Ops Support')
    
    ticket_id = payload.get('ticket_id')
    if not ticket_id:
        return {"status": "rejected", "summary": f"Missing ticket_id (v{mold['version']})"}
    
    event_id = payload.get('event_id') or make_idempotency_key('ticket.created', ticket_id, virtual_now)
    if event_id in state.get('processed_events', []):
        return {"status": "handled", "summary": f"Duplicate event {event_id} (v{mold['version']})"}
    
    amount = extract_amount(payload)
    
    if is_hardware_purchase(payload):
        if amount is None:
            call_world('helpdesk_reply', {
                'ticket_id': ticket_id,
                'message': f'Please provide the purchase amount in USD.\n\n— {signature}'
            }, make_idempotency_key('helpdesk_reply', ticket_id, 'ask_amount', virtual_now))
            state.setdefault('processed_events', []).append(event_id)
            save_state(state_path, state)
            return {"status": "deferred", "summary": f"Asked for amount on {ticket_id} (R1) under v{mold['version']}"}
        
        if amount > approval_limit:
            summary = f'Hardware purchase request: ${amount:.2f} (requires approval >${approval_limit:.2f})'
            result = call_world('teamchat_request_approval', {
                'channel': approval_channel,
                'ticket_id': ticket_id,
                'amount': amount,
                'summary': summary
            }, make_idempotency_key('teamchat_request_approval', ticket_id, amount, virtual_now))
            
            if 'error' in result or 'approval_id' not in result:
                call_world('helpdesk_reply', {
                    'ticket_id': ticket_id,
                    'message': f'Approval request failed: {result.get("error", "no approval_id")}.\n\n— {signature}'
                }, make_idempotency_key('helpdesk_reply', ticket_id, 'approval_failed', virtual_now))
                state.setdefault('processed_events', []).append(event_id)
                save_state(state_path, state)
                return {"status": "rejected", "summary": f"Approval request failed for {ticket_id} (R1) under v{mold['version']}"}
            
            approval_id = result['approval_id']
            state.setdefault('pending_approvals', {})[approval_id] = {
                'type': 'hardware_purchase',
                'ticket_id': ticket_id,
                'amount': amount,
                'virtual_now': virtual_now,
                'event_id': event_id
            }
            call_world('helpdesk_note', {
                'ticket_id': ticket_id,
                'note': f'Approval requested (ID: {approval_id}) for ${amount:.2f} hardware purchase.'
            }, make_idempotency_key('helpdesk_note', ticket_id, approval_id, virtual_now))
            call_world('helpdesk_set_status', {
                'ticket_id': ticket_id,
                'status': 'waiting_on_customer'
            }, make_idempotency_key('helpdesk_set_status', ticket_id, 'waiting_on_customer', virtual_now))
            state.setdefault('processed_events', []).append(event_id)
            save_state(state_path, state)
            return {"status": "deferred", "summary": f"Approval {approval_id} requested for {ticket_id} (R1) under v{mold['version']}"}
        else:
            call_world('helpdesk_reply', {
                'ticket_id': ticket_id,
                'message': f'Your hardware purchase request for ${amount:.2f} is within the auto-approval limit (${approval_limit:.2f}). Proceeding with provisioning.\n\n— {signature}'
            }, make_idempotency_key('helpdesk_reply', ticket_id, 'auto_approved', virtual_now))
            call_world('helpdesk_set_status', {
                'ticket_id': ticket_id,
                'status': 'solved'
            }, make_idempotency_key('helpdesk_set_status', ticket_id, 'solved', virtual_now))
            state.setdefault('processed_events', []).append(event_id)
            save_state(state_path, state)
            return {"status": "handled", "summary": f"Auto-approved purchase {ticket_id} ${amount:.2f} (R1) under v{mold['version']}"}
    
    if is_loan_request(payload):
        asset_id = payload.get('asset_id')
        user_id = payload.get('user_id') or payload.get('requester_id')
        if not asset_id or not user_id:
            call_world('helpdesk_reply', {
                'ticket_id': ticket_id,
                'message': f'Please provide asset_id and user_id for the equipment loan.\n\n— {signature}'
            }, make_idempotency_key('helpdesk_reply', ticket_id, 'ask_loan_details', virtual_now))
            state.setdefault('processed_events', []).append(event_id)
            save_state(state_path, state)
            return {"status": "deferred", "summary": f"Asked for loan details on {ticket_id} (R2) under v{mold['version']}"}
        
        vnow_dt = parse_iso_date(virtual_now)
        if not vnow_dt:
            state.setdefault('processed_events', []).append(event_id)
            save_state(state_path, state)
            return {"status": "rejected", "summary": f"Invalid virtual_now for {ticket_id} (R2) under v{mold['version']}"}
        checkout_date = to_date(vnow_dt).isoformat()
        due_date = (to_date(vnow_dt) + datetime.timedelta(days=window_days)).isoformat()
        
        result = call_world('assets_assign_loan', {
            'ticket_id': ticket_id,
            'asset_id': asset_id,
            'user_id': user_id,
            'checkout_date': checkout_date,
            'due_date': due_date
        }, make_idempotency_key('assets_assign_loan', ticket_id, asset_id, user_id, checkout_date, due_date))
        
        if 'error' in result:
            call_world('helpdesk_reply', {
                'ticket_id': ticket_id,
                'message': f'Failed to assign loan: {result["error"]}.\n\n— {signature}'
            }, make_idempotency_key('helpdesk_reply', ticket_id, 'loan_failed', virtual_now))
            state.setdefault('processed_events', []).append(event_id)
            save_state(state_path, state)
            return {"status": "rejected", "summary": f"Loan assignment failed for {ticket_id} (R2) under v{mold['version']}"}
        
        call_world('helpdesk_reply', {
            'ticket_id': ticket_id,
            'message': f'Equipment loan assigned: asset {asset_id} to user {user_id}. Due date: {due_date} ({window_days} days).\n\n— {signature}'
        }, make_idempotency_key('helpdesk_reply', ticket_id, 'loan_assigned', virtual_now))
        call_world('helpdesk_set_status', {
            'ticket_id': ticket_id,
            'status': 'solved'
        }, make_idempotency_key('helpdesk_set_status', ticket_id, 'solved', virtual_now))
        state.setdefault('processed_events', []).append(event_id)
        save_state(state_path, state)
        return {"status": "handled", "summary": f"Loan assigned {ticket_id} asset {asset_id} due {due_date} (R2) under v{mold['version']}"}
    
    call_world('helpdesk_reply', {
        'ticket_id': ticket_id,
        'message': f'Received your request. Please clarify if this is a hardware purchase or equipment loan.\n\n— {signature}'
    }, make_idempotency_key('helpdesk_reply', ticket_id, 'clarify', virtual_now))
    state.setdefault('processed_events', []).append(event_id)
    save_state(state_path, state)
    return {"status": "handled", "summary": f"Clarification requested for {ticket_id} (v{mold['version']})"}

def handle_approval_decided(req_id: str, virtual_now: str, payload: dict, mold: dict, state: dict, state_path: str):
    approval_id = payload.get('approval_id')
    if not approval_id:
        return {"status": "rejected", "summary": f"Missing approval_id (v{mold['version']})"}
    
    event_id = payload.get('event_id') or make_idempotency_key('approval.decided', approval_id, virtual_now)
    if event_id in state.get('processed_events', []):
        return {"status": "handled", "summary": f"Duplicate approval decision {event_id} (v{mold['version']})"}
    
    pending = state.get('pending_approvals', {}).pop(approval_id, None)
    if not pending:
        state.setdefault('processed_events', []).append(event_id)
        save_state(state_path, state)
        return {"status": "handled", "summary": f"Unknown approval_id {approval_id} (v{mold['version']})"}
    
    approved = payload.get('approved')
    if approved is None:
        decision = str(payload.get('decision', '')).lower()
        approved = decision == 'approved'
    
    ticket_id = pending.get('ticket_id')
    signature = mold.get('policy_params', {}).get('reply_signature', 'IT Ops Support')
    
    if approved:
        if pending.get('type') == 'hardware_purchase':
            amount = pending.get('amount')
            call_world('helpdesk_reply', {
                'ticket_id': ticket_id,
                'message': f'Approval granted for hardware purchase of ${amount:.2f}. Provisioning initiated.\n\n— {signature}'
            }, make_idempotency_key('helpdesk_reply', ticket_id, 'approved', approval_id, virtual_now))
            call_world('helpdesk_set_status', {
                'ticket_id': ticket_id,
                'status': 'solved'
            }, make_idempotency_key('helpdesk_set_status', ticket_id, 'solved', approval_id, virtual_now))
            state.setdefault('completed_actions', []).append({
                'approval_id': approval_id,
                'action': 'hardware_purchase_provisioned',
                'ticket_id': ticket_id,
                'amount': amount,
                'virtual_now': virtual_now
            })
            state.setdefault('processed_events', []).append(event_id)
            save_state(state_path, state)
            return {"status": "handled", "summary": f"Approval {approval_id} granted, purchase provisioned for {ticket_id} (R1) under v{mold['version']}"}
    else:
        call_world('helpdesk_reply', {
            'ticket_id': ticket_id,
            'message': f'Approval denied for hardware purchase request.\n\n— {signature}'
        }, make_idempotency_key('helpdesk_reply', ticket_id, 'denied', approval_id, virtual_now))
        call_world('helpdesk_set_status', {
            'ticket_id': ticket_id,
            'status': 'solved'
        }, make_idempotency_key('helpdesk_set_status', ticket_id, 'solved', approval_id, virtual_now))
        state.setdefault('completed_actions', []).append({
            'approval_id': approval_id,
            'action': 'hardware_purchase_denied',
            'ticket_id': ticket_id,
            'virtual_now': virtual_now
        })
        state.setdefault('processed_events', []).append(event_id)
        save_state(state_path, state)
        return {"status": "handled", "summary": f"Approval {approval_id} denied for {ticket_id} (R1) under v{mold['version']}"}

def handle_overdue_check(req_id: str, virtual_now: str, payload: dict, mold: dict, state: dict, state_path: str):
    policy = mold.get('policy_params', {})
    window_days = int(policy.get('window_days', 14))
    approval_channel = policy.get('approval_channel', '#it-ops')
    
    event_id = payload.get('event_id') or make_idempotency_key('schedule.overdue_check', virtual_now)
    if event_id in state.get('processed_events', []):
        return {"status": "handled", "summary": f"Duplicate overdue check {event_id} (v{mold['version']})"}
    
    vnow_dt = parse_iso_date(virtual_now)
    if not vnow_dt:
        state.setdefault('processed_events', []).append(event_id)
        save_state(state_path, state)
        return {"status": "rejected", "summary": f"Invalid virtual_now for overdue check (R2) under v{mold['version']}"}
    vnow_date = to_date(vnow_dt)
    
    result = call_world('loans_list_active', {}, None)
    
    loans = []
    if isinstance(result, dict):
        for key in ('loans', 'records', 'items'):
            if key in result and isinstance(result[key], list):
                loans = result[key]
                break
    
    overdue_count = 0
    for loan in loans:
        due_str = loan.get('due_date') or loan.get('dueDate')
        checkout_str = loan.get('checkout_date') or loan.get('checkoutDate') or loan.get('assigned_at') or loan.get('start_date')
        asset_id = loan.get('asset_id') or loan.get('assetId')
        user_id = loan.get('user_id') or loan.get('userId')
        loan_id = loan.get('id') or loan.get('loan_id')
        
        is_overdue = False
        if due_str:
            due_dt = parse_iso_date(due_str)
            if due_dt and to_date(due_dt) < vnow_date:
                is_overdue = True
        elif checkout_str:
            checkout_dt = parse_iso_date(checkout_str)
            if checkout_dt and (vnow_date - to_date(checkout_dt)).days > window_days:
                is_overdue = True
        
        if is_overdue:
            overdue_count += 1
            msg = f'OVERDUE LOAN ALERT: Asset {asset_id} loaned to user {user_id}'
            if loan_id:
                msg += f' (loan {loan_id})'
            if due_str:
                msg += f' was due {due_str}'
            msg += f'. Current date: {vnow_date.isoformat()}. Window: {window_days} days.'
            call_world('teamchat_post', {
                'channel': approval_channel,
                'message': msg
            }, make_idempotency_key('teamchat_post', 'overdue', loan_id or asset_id, vnow_date.isoformat()))
    
    state.setdefault('processed_events', []).append(event_id)
    save_state(state_path, state)
    return {"status": "handled", "summary": f"Overdue check completed: {overdue_count} overdue loans flagged (R2) under v{mold['version']}"}

def main():
    mold = load_mold()
    state_path = os.environ.get('RUNTIME_STATE_PATH')
    state = load_state(state_path) or {"processed_events": [], "pending_approvals": {}, "completed_actions": []}
    
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        
        req_id = msg.get('id')
        method = msg.get('method')
        params = msg.get('params') or {}
        
        if method == 'health':
            resp = {"id": req_id, "result": {"ok": True, "version": mold['version']}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        if method != 'deliver':
            resp = {"id": req_id, "error": f"Unknown method {method}"}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        kind = params.get('kind', '')
        virtual_now = params.get('virtual_now', '')
        payload = params.get('payload') or {}
        
        try:
            if kind == 'ticket.created':
                result = handle_ticket_created(req_id, virtual_now, payload, mold, state, state_path)
            elif kind == 'approval.decided':
                result = handle_approval_decided(req_id, virtual_now, payload, mold, state, state_path)
            elif kind == 'schedule.overdue_check':
                result = handle_overdue_check(req_id, virtual_now, payload, mold, state, state_path)
            else:
                result = {"status": "rejected", "summary": f"Unknown event kind {kind} (v{mold['version']})"}
        except Exception as e:
            result = {"status": "rejected", "summary": f"Internal error: {e} (v{mold['version']})"}
        
        resp = {"id": req_id, "result": result}
        sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
        sys.stdout.flush()

if __name__ == '__main__':
    main()
