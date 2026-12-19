import sys
import json
import os
import re
import hashlib
import datetime
from pathlib import Path

def eprint(*args, **kwargs):
    print(*args, file=sys.stderr, **kwargs)

def parse_date(s: str):
    if not s:
        return None
    s = s.strip()
    try:
        if 'T' in s:
            dt = datetime.datetime.fromisoformat(s.replace('Z', '+00:00'))
            return dt.date()
        return datetime.date.fromisoformat(s)
    except Exception as ex:
        eprint(f"[date-parse-error] {s}: {ex}")
        return None

def extract_amount(text: str):
    if not text:
        return None
    m = re.search(r'\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)', text)
    if m:
        try:
            return round(float(m.group(1).replace(',', '')), 2)
        except Exception:
            return None
    return None

def make_idempotency_key(tool_name: str, *parts) -> str:
    h = hashlib.sha256()
    h.update(tool_name.encode())
    for p in parts:
        h.update(str(p).encode())
    return h.hexdigest()[:32]

def load_mold():
    base = Path(__file__).parent
    with open(base / 'mold.json', 'r', encoding='utf-8') as f:
        return json.load(f)

def load_state(path: str | None):
    if path and os.path.exists(path):
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
                return {
                    'processed_events': set(data.get('processed_events', [])),
                    'pending_approvals': data.get('pending_approvals', {}),
                    'completed_actions': set(data.get('completed_actions', [])),
                }
        except Exception as ex:
            eprint(f"[state-load-error] {ex}")
    return {'processed_events': set(), 'pending_approvals': {}, 'completed_actions': set()}

def save_state(path: str | None, state):
    if not path:
        return
    tmp = path + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump({
                'processed_events': list(state['processed_events']),
                'pending_approvals': state['pending_approvals'],
                'completed_actions': list(state['completed_actions']),
            }, f)
        os.replace(tmp, path)
    except Exception as ex:
        eprint(f"[state-save-error] {ex}")
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass

def call_world(method: str, params: dict, req_id: str | None = None):
    cid = req_id or make_idempotency_key('world.call', method, json.dumps(params, sort_keys=True))
    msg = {'id': cid, 'method': 'world.call', 'params': params}
    sys.stdout.write(json.dumps(msg) + '\n')
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return {'error': 'EOF from world'}
    try:
        resp = json.loads(line)
    except Exception as ex:
        return {'error': f'bad world response: {ex}'}
    if 'error' in resp:
        return {'error': resp['error']}
    return resp.get('result', {})

def handle_ticket_created(payload: dict, virtual_now: str, mold: dict, state: dict):
    policy = mold.get('policy_params', {})
    approval_limit = float(policy.get('approval_limit_usd', 300.0))
    channel = policy.get('approval_channel', '#it-ops')
    signature = policy.get('reply_signature', 'IT Ops Support')
    window_days = int(policy.get('window_days', 14))
    
    ticket_id = payload.get('ticket_id') or payload.get('id')
    subject = payload.get('subject') or ''
    body = payload.get('message') or payload.get('description') or payload.get('body') or payload.get('text') or ''
    combined = f"{subject} {body}".strip()
    
    amount = None
    for key in ('amount', 'amount_usd', 'price', 'cost'):
        if key in payload and payload[key] is not None:
            try:
                amount = round(float(payload[key]), 2)
                break
            except Exception:
                pass
    if amount is None:
        amount = extract_amount(combined)
    
    is_purchase = any(kw in combined.lower() for kw in ('purchase', 'buy', 'order', 'procure', 'hardware', 'equipment', 'laptop', 'monitor', 'dock', 'mouse', 'keyboard', 'headset', 'webcam', 'phone', 'tablet', 'server', 'storage', 'network', 'accessory', 'peripheral'))
    is_loan = any(kw in combined.lower() for kw in ('loan', 'borrow', 'checkout', 'lend', 'temporary', 'short-term', 'short term'))
    
    if is_loan and not is_purchase:
        asset_id = payload.get('asset_id') or payload.get('equipment_id') or payload.get('item_id')
        user_id = payload.get('user_id') or payload.get('requester_id') or payload.get('employee_id')
        if not asset_id or not user_id:
            if ticket_id:
                call_world('helpdesk_reply', {
                    'ticket_id': ticket_id,
                    'message': f'To process an equipment loan, please provide the asset ID and your user/employee ID.\n\n— {signature}'
                }, make_idempotency_key('helpdesk_reply', ticket_id, 'loan-missing-fields'))
            return {'status': 'handled', 'summary': f'Loan request missing asset_id or user_id (R2) under {mold.get("version", "v1")}'}
        
        checkout_date = parse_date(virtual_now)
        if not checkout_date:
            if ticket_id:
                call_world('helpdesk_reply', {
                    'ticket_id': ticket_id,
                    'message': f'Unable to parse virtual_now date for loan checkout.\n\n— {signature}'
                }, make_idempotency_key('helpdesk_reply', ticket_id, 'loan-date-error'))
            return {'status': 'handled', 'summary': f'Loan date parse error (R2) under {mold.get("version", "v1")}'}
        due_date = checkout_date + datetime.timedelta(days=window_days)
        
        result = call_world('assets_assign_loan', {
            'asset_id': asset_id,
            'user_id': user_id,
            'checkout_date': checkout_date.isoformat(),
            'due_date': due_date.isoformat(),
        }, make_idempotency_key('assets_assign_loan', asset_id, user_id, checkout_date.isoformat()))
        
        if 'error' in result:
            if ticket_id:
                call_world('helpdesk_reply', {
                    'ticket_id': ticket_id,
                    'message': f'Failed to assign loan: {result["error"]}\n\n— {signature}'
                }, make_idempotency_key('helpdesk_reply', ticket_id, 'loan-assign-failed'))
            return {'status': 'rejected', 'summary': f'Loan assignment failed (R2) under {mold.get("version", "v1")}'}
        
        if ticket_id:
            call_world('helpdesk_reply', {
                'ticket_id': ticket_id,
                'message': f'Equipment loan assigned. Asset {asset_id} checked out to {user_id}. Due back by {due_date.isoformat()}.\n\n— {signature}'
            }, make_idempotency_key('helpdesk_reply', ticket_id, 'loan-assigned'))
            call_world('helpdesk_set_status', {
                'ticket_id': ticket_id,
                'status': 'solved'
            }, make_idempotency_key('helpdesk_set_status', ticket_id, 'solved'))
        return {'status': 'handled', 'summary': f'Equipment loan assigned for asset {asset_id} to {user_id} due {due_date.isoformat()} (R2) under {mold.get("version", "v1")}'}
    
    if is_purchase:
        if amount is None:
            if ticket_id:
                call_world('helpdesk_reply', {
                    'ticket_id': ticket_id,
                    'message': f'Please specify the purchase amount (e.g., $350) so I can determine if approval is needed.\n\n— {signature}'
                }, make_idempotency_key('helpdesk_reply', ticket_id, 'purchase-missing-amount'))
            return {'status': 'handled', 'summary': f'Purchase request missing amount (R1) under {mold.get("version", "v1")}'}
        
        if amount > approval_limit:
            summary = f'Hardware purchase request: {subject or "(no subject)"}. Amount: ${amount:.2f} (exceeds ${approval_limit:.2f} limit).'
            result = call_world('teamchat_request_approval', {
                'channel': channel,
                'ticket_id': ticket_id or '',
                'amount': amount,
                'summary': summary
            }, make_idempotency_key('teamchat_request_approval', ticket_id, amount))
            
            if 'error' in result or 'approval_id' not in result:
                if ticket_id:
                    call_world('helpdesk_reply', {
                        'ticket_id': ticket_id,
                        'message': f'Approval request failed: {result.get("error", "no approval_id returned")}\n\n— {signature}'
                    }, make_idempotency_key('helpdesk_reply', ticket_id, 'approval-failed'))
                return {'status': 'rejected', 'summary': f'Approval request failed (R1) under {mold.get("version", "v1")}'}
            
            approval_id = result['approval_id']
            state['pending_approvals'][approval_id] = {
                'type': 'purchase',
                'ticket_id': ticket_id,
                'amount': amount,
                'subject': subject,
                'body': body,
            }
            
            if ticket_id:
                call_world('helpdesk_note', {
                    'ticket_id': ticket_id,
                    'note': f'Approval requested (ID: {approval_id}) for ${amount:.2f} purchase. Awaiting decision in {channel}.'
                }, make_idempotency_key('helpdesk_note', ticket_id, approval_id))
                call_world('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'waiting_on_customer'
                }, make_idempotency_key('helpdesk_set_status', ticket_id, 'waiting_on_customer'))
            
            return {'status': 'deferred', 'summary': f'Purchase ${amount:.2f} exceeds ${approval_limit:.2f} limit; approval {approval_id} requested in {channel} (R1) under {mold.get("version", "v1")}'}
        else:
            if ticket_id:
                call_world('helpdesk_reply', {
                    'ticket_id': ticket_id,
                    'message': f'Purchase request for ${amount:.2f} is within the ${approval_limit:.2f} auto-approval limit. Proceeding with provisioning.\n\n— {signature}'
                }, make_idempotency_key('helpdesk_reply', ticket_id, 'purchase-auto-approved'))
                call_world('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'solved'
                }, make_idempotency_key('helpdesk_set_status', ticket_id, 'solved-auto'))
            return {'status': 'handled', 'summary': f'Purchase ${amount:.2f} within ${approval_limit:.2f} limit; auto-approved (R1) under {mold.get("version", "v1")}'}
    
    if ticket_id:
        call_world('helpdesk_reply', {
            'ticket_id': ticket_id,
            'message': f'Thanks for contacting IT Ops. Could you clarify if this is a hardware purchase request or an equipment loan?\n\n— {signature}'
        }, make_idempotency_key('helpdesk_reply', ticket_id, 'clarify'))
    return {'status': 'handled', 'summary': f'Ticket received; clarification requested (R1/R2) under {mold.get("version", "v1")}'}

def handle_approval_decided(payload: dict, virtual_now: str, mold: dict, state: dict):
    policy = mold.get('policy_params', {})
    signature = policy.get('reply_signature', 'IT Ops Support')
    
    approval_id = payload.get('approval_id')
    approved = payload.get('approved')
    if approved is None:
        decision = payload.get('decision', '').lower()
        approved = decision == 'approved'
    
    event_id = payload.get('event_id') or f"approval-{approval_id}-{approved}"
    if event_id in state['processed_events']:
        return {'status': 'handled', 'summary': f'Duplicate approval decision {event_id} ignored under {mold.get("version", "v1")}'}
    
    pending = state['pending_approvals'].pop(approval_id, None)
    if not pending:
        return {'status': 'handled', 'summary': f'No pending approval found for {approval_id} under {mold.get("version", "v1")}'}
    
    ticket_id = pending.get('ticket_id')
    amount = pending.get('amount')
    
    if approved:
        if ticket_id:
            call_world('helpdesk_reply', {
                'ticket_id': ticket_id,
                'message': f'Your hardware purchase request for ${amount:.2f} has been approved. Proceeding with provisioning.\n\n— {signature}'
            }, make_idempotency_key('helpdesk_reply', ticket_id, 'purchase-approved'))
            call_world('helpdesk_set_status', {
                'ticket_id': ticket_id,
                'status': 'solved'
            }, make_idempotency_key('helpdesk_set_status', ticket_id, 'solved-approved'))
        state['completed_actions'].add(f"purchase-approved-{approval_id}")
        return {'status': 'handled', 'summary': f'Purchase ${amount:.2f} approved via {approval_id}; provisioning authorized (R1) under {mold.get("version", "v1")}'}
    else:
        if ticket_id:
            call_world('helpdesk_reply', {
                'ticket_id': ticket_id,
                'message': f'Your hardware purchase request for ${amount:.2f} was not approved. Please contact IT Ops if you have questions.\n\n— {signature}'
            }, make_idempotency_key('helpdesk_reply', ticket_id, 'purchase-rejected'))
            call_world('helpdesk_set_status', {
                'ticket_id': ticket_id,
                'status': 'solved'
            }, make_idempotency_key('helpdesk_set_status', ticket_id, 'solved-rejected'))
        return {'status': 'handled', 'summary': f'Purchase ${amount:.2f} rejected via {approval_id} (R1) under {mold.get("version", "v1")}'}

def handle_schedule_overdue_check(payload: dict, virtual_now: str, mold: dict, state: dict):
    policy = mold.get('policy_params', {})
    channel = policy.get('approval_channel', '#it-ops')
    window_days = int(policy.get('window_days', 14))
    
    vdate = parse_date(virtual_now)
    if not vdate:
        return {'status': 'handled', 'summary': f'Overdue check: virtual_now date parse failed (R2) under {mold.get("version", "v1")}'}
    
    result = call_world('loans_list_active', {}, None)
    
    loans = []
    if isinstance(result, dict):
        for key in ('loans', 'records', 'items'):
            if key in result and isinstance(result[key], list):
                loans = result[key]
                break
        if not loans:
            for v in result.values():
                if isinstance(v, list):
                    loans = v
                    break
    elif isinstance(result, list):
        loans = result
    
    overdue_count = 0
    for loan in loans:
        if not isinstance(loan, dict):
            continue
        due = parse_date(loan.get('due_date') or loan.get('dueDate') or '')
        checkout = parse_date(loan.get('checkout_date') or loan.get('checkoutDate') or loan.get('assigned_at') or loan.get('start_date') or loan.get('startDate') or '')
        asset_id = loan.get('asset_id') or loan.get('assetId') or loan.get('id') or 'unknown'
        user_id = loan.get('user_id') or loan.get('userId') or loan.get('requester_id') or 'unknown'
        
        is_overdue = False
        if due and vdate > due:
            is_overdue = True
        elif checkout and (vdate - checkout).days > window_days:
            is_overdue = True
        
        if is_overdue:
            overdue_count += 1
            call_world('teamchat_post', {
                'channel': channel,
                'message': f'⚠️ OVERDUE LOAN: Asset {asset_id} checked out to {user_id} is overdue. Due date: {due.isoformat() if due else "unknown"}. Checkout: {checkout.isoformat() if checkout else "unknown"}. Current date: {vdate.isoformat()}.'
            }, make_idempotency_key('teamchat_post', 'overdue', asset_id, user_id, vdate.isoformat()))
    
    return {'status': 'handled', 'summary': f'Overdue check completed: {overdue_count} overdue loan(s) flagged in {channel} (R2) under {mold.get("version", "v1")}'}

def main():
    mold = load_mold()
    version = mold.get('version', 'v1')
    
    state_path = os.environ.get('RUNTIME_STATE_PATH')
    state = load_state(state_path)
    
    eprint(f"[startup] {mold.get('product_id', 'unknown')} {version} state_path={state_path or 'memory'}")
    
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception as ex:
            eprint(f"[json-parse-error] {ex}")
            continue
        
        req_id = req.get('id')
        method = req.get('method')
        params = req.get('params', {})
        
        if method == 'health':
            resp = {'id': req_id, 'result': {'ok': True, 'version': version}}
            sys.stdout.write(json.dumps(resp) + '\n')
            sys.stdout.flush()
            continue
        
        if method != 'deliver':
            resp = {'id': req_id, 'error': f'unknown method: {method}'}
            sys.stdout.write(json.dumps(resp) + '\n')
            sys.stdout.flush()
            continue
        
        kind = params.get('kind', '')
        virtual_now = params.get('virtual_now', '')
        payload = params.get('payload', {})
        
        event_id = payload.get('event_id') or f"{kind}-{hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]}"
        
        if event_id in state['processed_events']:
            resp = {'id': req_id, 'result': {'status': 'handled', 'summary': f'Duplicate event {event_id} ignored under {version}'}}
            sys.stdout.write(json.dumps(resp) + '\n')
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
                result = {'status': 'handled', 'summary': f'Unknown event kind {kind} under {version}'}
        except Exception as ex:
            eprint(f"[handler-error] {ex}")
            result = {'status': 'rejected', 'summary': f'Handler error: {ex} under {version}'}
        
        state['processed_events'].add(event_id)
        save_state(state_path, state)
        
        resp = {'id': req_id, 'result': result}
        sys.stdout.write(json.dumps(resp) + '\n')
        sys.stdout.flush()

if __name__ == '__main__':
    main()
