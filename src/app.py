import sys
import json
import os
import re
import hashlib
from datetime import datetime, date, timedelta
from pathlib import Path

def load_mold():
    mold_path = Path(__file__).resolve().parent / "mold.json"
    with mold_path.open('r', encoding='utf-8') as f:
        return json.load(f)

def load_state():
    state_path = os.environ.get('RUNTIME_STATE_PATH')
    if state_path:
        try:
            with open(state_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            pass
    return {"processed_events": [], "pending_approvals": {}, "completed_actions": [], "monotonic_counter": 0}

def save_state(state):
    state_path = os.environ.get('RUNTIME_STATE_PATH')
    if state_path:
        tmp = state_path + ".tmp"
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(state, f, separators=(',', ':'))
        os.replace(tmp, state_path)

def parse_virtual_now(virtual_now: str) -> date:
    try:
        dt = datetime.fromisoformat(virtual_now.replace('Z', '+00:00'))
        return dt.date()
    except Exception:
        return date.today()

def extract_amount(text: str):
    if not text:
        return None
    m = re.search(r'\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)', text)
    if m:
        try:
            return round(float(m.group(1).replace(',', '')), 2)
        except ValueError:
            return None
    return None

def get_amount(payload: dict, combined_text: str):
    for key in ('amount', 'amount_usd'):
        val = payload.get(key)
        if val is not None:
            try:
                return round(float(val), 2)
            except (ValueError, TypeError):
                pass
    return extract_amount(combined_text)

def make_idempotency_key(tool_name: str, *parts) -> str:
    s = tool_name + '|' + '|'.join(str(p) for p in parts)
    return hashlib.sha256(s.encode()).hexdigest()[:32]

def world_call(tool_name: str, arguments: dict, idempotency_key: str | None):
    cid = f"wc-{make_idempotency_key(tool_name, json.dumps(arguments, sort_keys=True))}"
    msg = {"id": cid, "method": "world.call", "params": {"tool_name": tool_name, "arguments": arguments, "idempotency_key": idempotency_key}}
    sys.stdout.write(json.dumps(msg, separators=(',', ':')) + '\n')
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return {"error": "no response from world"}
    try:
        resp = json.loads(line)
    except json.JSONDecodeError:
        return {"error": "invalid json from world"}
    if "error" in resp:
        return {"error": resp["error"]}
    return resp.get("result", {})

def handle_ticket_created(payload: dict, virtual_now: str, mold: dict, state: dict):
    ticket_id = payload.get('ticket_id')
    if not ticket_id:
        return {"status": "rejected", "summary": "Missing ticket_id"}
    
    subject = payload.get('subject', '') or ''
    message = payload.get('message') or payload.get('description') or payload.get('body') or payload.get('text') or ''
    combined = subject + ' ' + message
    combined_lower = combined.lower()
    
    policy = mold.get('policy_params', {})
    approval_limit = float(policy.get('approval_limit_usd', 300.0))
    approval_channel = policy.get('approval_channel', '#it-ops')
    signature = policy.get('reply_signature', 'IT Ops Support')
    window_days = int(policy.get('window_days', 14))
    
    amount = get_amount(payload, combined)
    
    is_purchase = any(kw in combined_lower for kw in ('purchase', 'buy', 'order', 'procure', 'request', 'need', 'want'))
    is_hardware = any(kw in combined_lower for kw in ('hardware', 'laptop', 'monitor', 'dock', 'mouse', 'keyboard', 'headset', 'webcam', 'equipment', 'device', 'computer', 'macbook', 'thinkpad', 'surface', 'ipad', 'tablet', 'phone', 'printer', 'scanner'))
    
    if is_purchase and is_hardware:
        if amount is None:
            reply = f"Please provide the estimated cost for this hardware purchase request.\n\n— {signature}"
            world_call('helpdesk_reply', {'ticket_id': ticket_id, 'message': reply}, make_idempotency_key('helpdesk_reply', ticket_id, 'ask_amount'))
            return {"status": "handled", "summary": f"Asked for amount on hardware purchase (R1) under {mold['version']}"}
        
        if amount > approval_limit:
            summary = f"Hardware purchase request: {subject[:80]} (${amount:.2f})"
            result = world_call('teamchat_request_approval', {'channel': approval_channel, 'ticket_id': ticket_id, 'amount': amount, 'summary': summary}, make_idempotency_key('teamchat_request_approval', ticket_id, amount))
            if 'error' in result or 'approval_id' not in result:
                reply = f"Approval request failed: {result.get('error', 'no approval_id')}. Cannot proceed.\n\n— {signature}"
                world_call('helpdesk_reply', {'ticket_id': ticket_id, 'message': reply}, make_idempotency_key('helpdesk_reply', ticket_id, 'approval_failed'))
                return {"status": "rejected", "summary": f"Approval request failed (R1) under {mold['version']}"}
            
            approval_id = result['approval_id']
            state['pending_approvals'][approval_id] = {
                'ticket_id': ticket_id,
                'action': 'provision_hardware',
                'amount': amount,
                'summary': summary
            }
            save_state(state)
            
            reply = f"Your hardware purchase request (${amount:.2f}) requires approval (above ${approval_limit:.2f}). A request has been sent to {approval_channel}. We'll update you once a decision is made.\n\n— {signature}"
            world_call('helpdesk_reply', {'ticket_id': ticket_id, 'message': reply}, make_idempotency_key('helpdesk_reply', ticket_id, 'approval_sent', approval_id))
            return {"status": "deferred", "summary": f"Hardware purchase ${amount:.2f} > ${approval_limit:.2f}, approval requested (R1) under {mold['version']}"}
        else:
            reply = f"Your hardware purchase request (${amount:.2f}) is within the auto-approval limit (${approval_limit:.2f}). Proceeding with provisioning.\n\n— {signature}"
            world_call('helpdesk_reply', {'ticket_id': ticket_id, 'message': reply}, make_idempotency_key('helpdesk_reply', ticket_id, 'auto_approved', amount))
            world_call('helpdesk_set_status', {'ticket_id': ticket_id, 'status': 'solved'}, make_idempotency_key('helpdesk_set_status', ticket_id, 'solved'))
            return {"status": "handled", "summary": f"Hardware purchase ${amount:.2f} <= ${approval_limit:.2f}, auto-approved (R1) under {mold['version']}"}
    
    is_loan = any(kw in combined_lower for kw in ('loan', 'borrow', 'checkout', 'check out', 'lend', 'temporary', 'temp '))
    asset_id = payload.get('asset_id') or payload.get('equipment_id')
    user_id = payload.get('user_id') or payload.get('requester_id')
    
    if is_loan and asset_id and user_id:
        checkout_dt = parse_virtual_now(virtual_now)
        due_dt = checkout_dt + timedelta(days=window_days)
        
        result = world_call('assets_assign_loan', {'ticket_id': ticket_id, 'asset_id': asset_id, 'user_id': user_id, 'checkout_date': checkout_dt.isoformat(), 'due_date': due_dt.isoformat()}, make_idempotency_key('assets_assign_loan', ticket_id, asset_id, user_id, checkout_dt.isoformat()))
        
        if 'error' in result:
            reply = f"Failed to assign loan: {result['error']}\n\n— {signature}"
            world_call('helpdesk_reply', {'ticket_id': ticket_id, 'message': reply}, make_idempotency_key('helpdesk_reply', ticket_id, 'loan_failed'))
            return {"status": "rejected", "summary": f"Loan assignment failed (R2) under {mold['version']}"}
        
        reply = f"Equipment loan assigned: asset {asset_id} to user {user_id}. Checkout: {checkout_dt.isoformat()}, Due: {due_dt.isoformat()} ({window_days} days).\n\n— {signature}"
        world_call('helpdesk_reply', {'ticket_id': ticket_id, 'message': reply}, make_idempotency_key('helpdesk_reply', ticket_id, 'loan_assigned', asset_id))
        world_call('helpdesk_set_status', {'ticket_id': ticket_id, 'status': 'solved'}, make_idempotency_key('helpdesk_set_status', ticket_id, 'solved'))
        return {"status": "handled", "summary": f"Equipment loan assigned for {window_days} days (R2) under {mold['version']}"}
    
    reply = f"Thanks for contacting IT Ops. Could you clarify if this is a hardware purchase request or an equipment loan? For loans, please provide asset_id and user_id.\n\n— {signature}"
    world_call('helpdesk_reply', {'ticket_id': ticket_id, 'message': reply}, make_idempotency_key('helpdesk_reply', ticket_id, 'clarify'))
    return {"status": "handled", "summary": f"Asked for clarification (R1/R2) under {mold['version']}"}

def handle_approval_decided(payload: dict, virtual_now: str, mold: dict, state: dict):
    approval_id = payload.get('approval_id')
    if not approval_id:
        return {"status": "rejected", "summary": "Missing approval_id"}
    
    approved = payload.get('approved')
    if approved is None:
        decision = str(payload.get('decision', '')).lower()
        approved = decision == 'approved'
    
    pending = state['pending_approvals'].pop(approval_id, None)
    if not pending:
        return {"status": "handled", "summary": f"Approval {approval_id} not found or already processed under {mold['version']}"}
    
    save_state(state)
    
    ticket_id = pending.get('ticket_id')
    signature = mold.get('policy_params', {}).get('reply_signature', 'IT Ops Support')
    
    if approved:
        action = pending.get('action')
        if action == 'provision_hardware':
            amount = pending.get('amount')
            reply = f"Your hardware purchase request (${amount:.2f}) has been approved. Proceeding with provisioning.\n\n— {signature}"
            world_call('helpdesk_reply', {'ticket_id': ticket_id, 'message': reply}, make_idempotency_key('helpdesk_reply', ticket_id, 'approved', approval_id))
            world_call('helpdesk_set_status', {'ticket_id': ticket_id, 'status': 'solved'}, make_idempotency_key('helpdesk_set_status', ticket_id, 'solved'))
            return {"status": "handled", "summary": f"Approval {approval_id} approved, hardware provisioned (R1) under {mold['version']}"}
    else:
        reply = f"Your hardware purchase request has been declined.\n\n— {signature}"
        world_call('helpdesk_reply', {'ticket_id': ticket_id, 'message': reply}, make_idempotency_key('helpdesk_reply', ticket_id, 'declined', approval_id))
        world_call('helpdesk_set_status', {'ticket_id': ticket_id, 'status': 'solved'}, make_idempotency_key('helpdesk_set_status', ticket_id, 'solved'))
        return {"status": "handled", "summary": f"Approval {approval_id} declined (R1) under {mold['version']}"}
    
    return {"status": "handled", "summary": f"Approval {approval_id} processed (R1) under {mold['version']}"}

def handle_schedule_overdue_check(payload: dict, virtual_now: str, mold: dict, state: dict):
    vdate = parse_virtual_now(virtual_now)
    policy = mold.get('policy_params', {})
    approval_channel = policy.get('approval_channel', '#it-ops')
    window_days = int(policy.get('window_days', 14))
    
    result = world_call('loans_list_active', {}, None)
    
    loans = []
    if isinstance(result, dict):
        for key in ('loans', 'records', 'items'):
            val = result.get(key)
            if isinstance(val, list):
                loans = val
                break
    
    overdue_count = 0
    for loan in loans:
        if not isinstance(loan, dict):
            continue
        due_str = loan.get('due_date') or loan.get('dueDate')
        checkout_str = loan.get('checkout_date') or loan.get('checkoutDate') or loan.get('assigned_at') or loan.get('start_date')
        asset_id = loan.get('asset_id') or loan.get('assetId')
        user_id = loan.get('user_id') or loan.get('userId')
        loan_id = loan.get('id') or loan.get('loan_id')
        
        is_overdue = False
        if due_str:
            try:
                due_date = date.fromisoformat(due_str[:10])
                if vdate > due_date:
                    is_overdue = True
            except Exception:
                pass
        if not is_overdue and checkout_str:
            try:
                checkout_date = date.fromisoformat(checkout_str[:10])
                if (vdate - checkout_date).days > window_days:
                    is_overdue = True
            except Exception:
                pass
        
        if is_overdue:
            overdue_count += 1
            msg = f"OVERDUE LOAN ALERT: Asset {asset_id} loaned to user {user_id} (loan {loan_id}) is overdue as of {vdate.isoformat()}. Due date was {due_str or 'unknown'}. Please follow up."
            world_call('teamchat_post', {'channel': approval_channel, 'message': msg}, make_idempotency_key('teamchat_post', approval_channel, loan_id or asset_id, vdate.isoformat()))
    
    return {"status": "handled", "summary": f"Overdue check completed: {overdue_count} overdue loan(s) flagged (R2) under {mold['version']}"}

def main():
    mold = load_mold()
    state = load_state()
    
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        
        req_id = msg.get('id')
        method = msg.get('method')
        params = msg.get('params') or {}
        
        if method == 'health':
            resp = {"id": req_id, "result": {"ok": True, "version": mold.get('version', 'v1')}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        if method != 'deliver':
            resp = {"id": req_id, "result": {"status": "rejected", "summary": f"Unknown method {method}"}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        kind = params.get('kind', '')
        virtual_now = params.get('virtual_now', '')
        payload = params.get('payload') or {}
        
        event_id = payload.get('event_id')
        if not event_id:
            event_id = f"evt-{make_idempotency_key(kind, virtual_now, json.dumps(payload, sort_keys=True))}"
        
        if event_id in state['processed_events']:
            resp = {"id": req_id, "result": {"status": "handled", "summary": f"Duplicate event {event_id} ignored under {mold['version']}"}}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        try:
            if kind == 'ticket.created':
                result = handle_ticket_created(payload, virtual_now, mold, state)
            elif kind == 'approval.decided':
                result = handle_approval_decided(payload, virtual_now, mold, state)
            elif kind == 'schedule.overdue_check':
                result = handle_schedule_overdue_check(payload, virtual_now, mold, state)
            else:
                result = {"status": "rejected", "summary": f"Unknown event kind {kind} under {mold['version']}"}
        except Exception as e:
            result = {"status": "rejected", "summary": f"Handler error: {e} under {mold['version']}"}
        
        state['processed_events'].append(event_id)
        if len(state['processed_events']) > 10000:
            state['processed_events'] = state['processed_events'][-5000:]
        save_state(state)
        
        resp = {"id": req_id, "result": result}
        sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
        sys.stdout.flush()

if __name__ == '__main__':
    main()
