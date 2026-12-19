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
    """Parse YYYY-MM-DD or ISO timestamp to date. Returns None on failure."""
    if not s:
        return None
    s = s.strip()
    try:
        if 'T' in s:
            dt = datetime.datetime.fromisoformat(s.replace('Z', '+00:00'))
            return dt.date()
        return datetime.date.fromisoformat(s)
    except Exception as ex:
        eprint(f"[date parse error] {s}: {ex}")
        return None

def extract_amount(text: str):
    """Extract first $amount from text, return float or None."""
    if not text:
        return None
    m = re.search(r'\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)', text)
    if m:
        try:
            return float(m.group(1).replace(',', ''))
        except ValueError:
            return None
    return None

def make_idempotency_key(tool_name: str, *parts) -> str:
    """Deterministic SHA-256 key including tool_name."""
    data = '|'.join([tool_name] + [str(p) for p in parts])
    return hashlib.sha256(data.encode()).hexdigest()[:32]

def load_mold():
    script_dir = Path(__file__).parent
    mold_path = script_dir / 'mold.json'
    with mold_path.open('r', encoding='utf-8') as f:
        return json.load(f)

def load_state(state_path: str | None):
    if state_path and os.path.exists(state_path):
        try:
            with open(state_path, 'r', encoding='utf-8') as f:
                data = json.load(f)
                return {
                    'processed_events': set(data.get('processed_events', [])),
                    'pending_approvals': data.get('pending_approvals', {}),
                    'completed_actions': set(data.get('completed_actions', [])),
                    'monotonic_counter': data.get('monotonic_counter', 0),
                }
        except Exception as ex:
            eprint(f"[state load error] {ex}")
    return {
        'processed_events': set(),
        'pending_approvals': {},
        'completed_actions': set(),
        'monotonic_counter': 0,
    }

def save_state(state_path: str | None, state: dict):
    if not state_path:
        return
    tmp = state_path + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump({
                'processed_events': list(state['processed_events']),
                'pending_approvals': state['pending_approvals'],
                'completed_actions': list(state['completed_actions']),
                'monotonic_counter': state['monotonic_counter'],
            }, f)
        os.replace(tmp, state_path)
    except Exception as ex:
        eprint(f"[state save error] {ex}")
        try:
            os.remove(tmp)
        except OSError:
            pass

def world_call(tool_name: str, arguments: dict, idempotency_key: str | None):
    req = {
        'id': f'wc-{make_idempotency_key(tool_name, json.dumps(arguments, sort_keys=True))}',
        'method': 'world.call',
        'params': {
            'tool_name': tool_name,
            'arguments': arguments,
            'idempotency_key': idempotency_key,
        },
    }
    sys.stdout.write(json.dumps(req) + '\n')
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return {'error': 'EOF from world'}
    try:
        resp = json.loads(line)
    except json.JSONDecodeError:
        return {'error': 'Invalid JSON from world'}
    if 'error' in resp:
        return {'error': resp['error']}
    return resp.get('result', {})

def handle_ticket_created(params, mold, state):
    payload = params.get('payload', {}) or {}
    virtual_now = params.get('virtual_now', '')
    vdate = parse_date(virtual_now)
    if vdate is None:
        return {'status': 'rejected', 'summary': f'Invalid virtual_now: {virtual_now}'}
    
    ticket_id = payload.get('ticket_id') or payload.get('id')
    if not ticket_id:
        return {'status': 'rejected', 'summary': 'Missing ticket_id'}
    
    subject = payload.get('subject', '') or ''
    body = payload.get('message') or payload.get('description') or payload.get('body') or payload.get('text') or ''
    combined = f'{subject} {body}'.strip()
    
    amount = None
    for key in ('amount', 'amount_usd'):
        val = payload.get(key)
        if val is not None:
            try:
                amount = float(val)
                break
            except (ValueError, TypeError):
                pass
    if amount is None:
        amount = extract_amount(combined)
    
    policy = mold.get('policy_params', {})
    approval_limit = float(policy.get('approval_limit_usd', 300.0))
    approval_channel = policy.get('approval_channel', '#it-ops')
    signature = policy.get('reply_signature', 'IT Ops Support')
    window_days = int(policy.get('window_days', 14))
    
    is_purchase = any(kw in combined.lower() for kw in ('purchase', 'buy', 'order', 'procure', 'hardware', 'equipment', 'laptop', 'monitor', 'dock', 'accessory'))
    is_loan = any(kw in combined.lower() for kw in ('loan', 'borrow', 'checkout', 'lend', 'temporary'))
    
    if is_loan and not is_purchase:
        asset_id = payload.get('asset_id')
        user_id = payload.get('user_id') or payload.get('requester_id')
        if not asset_id or not user_id:
            msg = f'Loan request needs asset_id and user_id. (R2) under {mold["version"]}'
            world_call('helpdesk_reply', {'ticket_id': ticket_id, 'message': f'{msg}\n---\n{signature}'}, make_idempotency_key('helpdesk_reply', ticket_id, 'loan_missing_fields'))
            return {'status': 'handled', 'summary': msg}
        due_date = vdate + datetime.timedelta(days=window_days)
        result = world_call('assets_assign_loan', {
            'ticket_id': ticket_id,
            'asset_id': asset_id,
            'user_id': user_id,
            'checkout_date': vdate.isoformat(),
            'due_date': due_date.isoformat(),
        }, make_idempotency_key('assets_assign_loan', ticket_id, asset_id, user_id, vdate.isoformat()))
        if 'error' in result:
            return {'status': 'rejected', 'summary': f'Loan assignment failed: {result["error"]} (R2) under {mold["version"]}'}
        msg = f'Equipment loan assigned: asset {asset_id} to {user_id}, due {due_date.isoformat()}. (R2) under {mold["version"]}'
        world_call('helpdesk_reply', {'ticket_id': ticket_id, 'message': f'{msg}\n---\n{signature}'}, make_idempotency_key('helpdesk_reply', ticket_id, 'loan_assigned'))
        return {'status': 'handled', 'summary': msg}
    
    if is_purchase:
        if amount is None:
            msg = f'Purchase request missing amount. Please specify a dollar amount. (R1) under {mold["version"]}'
            world_call('helpdesk_reply', {'ticket_id': ticket_id, 'message': f'{msg}\n---\n{signature}'}, make_idempotency_key('helpdesk_reply', ticket_id, 'purchase_missing_amount'))
            return {'status': 'handled', 'summary': msg}
        if amount > approval_limit:
            summary = f'Hardware purchase request: ${amount:.2f} (above ${approval_limit:.2f} limit)'
            result = world_call('teamchat_request_approval', {
                'channel': approval_channel,
                'ticket_id': ticket_id,
                'amount': amount,
                'summary': summary,
            }, make_idempotency_key('teamchat_request_approval', ticket_id, str(amount)))
            if 'error' in result or 'approval_id' not in result:
                err = result.get('error', 'No approval_id returned')
                msg = f'Approval request failed: {err}. (R1) under {mold["version"]}'
                world_call('helpdesk_reply', {'ticket_id': ticket_id, 'message': f'{msg}\n---\n{signature}'}, make_idempotency_key('helpdesk_reply', ticket_id, 'approval_failed'))
                return {'status': 'rejected', 'summary': msg}
            approval_id = result['approval_id']
            state['pending_approvals'][approval_id] = {
                'ticket_id': ticket_id,
                'amount': amount,
                'action': 'approve_purchase',
                'summary': summary,
            }
            msg = f'Approval requested in {approval_channel} for ${amount:.2f} purchase (approval_id: {approval_id}). (R1) under {mold["version"]}'
            world_call('helpdesk_reply', {'ticket_id': ticket_id, 'message': f'{msg}\n---\n{signature}'}, make_idempotency_key('helpdesk_reply', ticket_id, 'approval_requested'))
            return {'status': 'deferred', 'summary': msg}
        else:
            msg = f'Purchase request ${amount:.2f} is within auto-approval limit (${approval_limit:.2f}). Proceeding. (R1) under {mold["version"]}'
            world_call('helpdesk_reply', {'ticket_id': ticket_id, 'message': f'{msg}\n---\n{signature}'}, make_idempotency_key('helpdesk_reply', ticket_id, 'purchase_auto_approved'))
            return {'status': 'handled', 'summary': msg}
    
    msg = f'Ticket received. No matching purchase or loan workflow. (R1,R2) under {mold["version"]}'
    world_call('helpdesk_reply', {'ticket_id': ticket_id, 'message': f'{msg}\n---\n{signature}'}, make_idempotency_key('helpdesk_reply', ticket_id, 'no_match'))
    return {'status': 'handled', 'summary': msg}

def handle_approval_decided(params, mold, state):
    payload = params.get('payload', {}) or {}
    approval_id = payload.get('approval_id')
    if not approval_id:
        return {'status': 'rejected', 'summary': 'Missing approval_id'}
    
    approved = False
    if 'approved' in payload:
        approved = bool(payload['approved'])
    elif 'decision' in payload:
        approved = str(payload['decision']).strip().lower() == 'approved'
    
    pending = state['pending_approvals'].pop(approval_id, None)
    if not pending:
        return {'status': 'handled', 'summary': f'Unknown or already processed approval_id: {approval_id}'}
    
    ticket_id = pending.get('ticket_id')
    amount = pending.get('amount')
    action = pending.get('action')
    signature = mold.get('policy_params', {}).get('reply_signature', 'IT Ops Support')
    
    if not approved:
        msg = f'Purchase request for ${amount:.2f} was declined. (R1) under {mold["version"]}'
        if ticket_id:
            world_call('helpdesk_reply', {'ticket_id': ticket_id, 'message': f'{msg}\n---\n{signature}'}, make_idempotency_key('helpdesk_reply', ticket_id, 'purchase_declined'))
        return {'status': 'handled', 'summary': msg}
    
    if action == 'approve_purchase' and ticket_id:
        msg = f'Purchase approved for ${amount:.2f}. Provisioning can proceed. (R1) under {mold["version"]}'
        world_call('helpdesk_reply', {'ticket_id': ticket_id, 'message': f'{msg}\n---\n{signature}'}, make_idempotency_key('helpdesk_reply', ticket_id, 'purchase_approved'))
        return {'status': 'handled', 'summary': msg}
    
    return {'status': 'handled', 'summary': f'Approval {approval_id} processed (no action needed). (R1) under {mold["version"]}'}

def handle_overdue_check(params, mold, state):
    virtual_now = params.get('virtual_now', '')
    vdate = parse_date(virtual_now)
    if vdate is None:
        return {'status': 'rejected', 'summary': f'Invalid virtual_now: {virtual_now}'}
    
    policy = mold.get('policy_params', {})
    window_days = int(policy.get('window_days', 14))
    approval_channel = policy.get('approval_channel', '#it-ops')
    
    result = world_call('loans_list_active', {}, None)
    if 'error' in result:
        return {'status': 'rejected', 'summary': f'loans_list_active failed: {result["error"]} (R2) under {mold["version"]}'}
    
    loans = []
    for key in ('loans', 'records', 'items'):
        val = result.get(key)
        if isinstance(val, list):
            loans = val
            break
        if isinstance(val, dict):
            loans = list(val.values())
            break
    
    overdue = []
    for loan in loans:
        if not isinstance(loan, dict):
            continue
        due_date = parse_date(loan.get('due_date') or loan.get('dueDate') or '')
        checkout_date = parse_date(loan.get('checkout_date') or loan.get('checkoutDate') or loan.get('assigned_at') or loan.get('start_date') or '')
        asset_id = loan.get('asset_id') or loan.get('assetId')
        user_id = loan.get('user_id') or loan.get('userId')
        loan_id = loan.get('id') or loan.get('loan_id')
        
        is_overdue = False
        if due_date and vdate > due_date:
            is_overdue = True
        elif checkout_date and (vdate - checkout_date).days > window_days:
            is_overdue = True
        
        if is_overdue:
            overdue.append({'asset_id': asset_id, 'user_id': user_id, 'loan_id': loan_id, 'due_date': due_date.isoformat() if due_date else 'unknown'})
    
    if overdue:
        lines = [f'Overdue equipment loans as of {vdate.isoformat()} (window: {window_days} days):']
        for o in overdue:
            lines.append(f'  - Loan {o["loan_id"]}: asset {o["asset_id"]} checked out to {o["user_id"]}, due {o["due_date"]}')
        msg = '\n'.join(lines)
        world_call('teamchat_post', {'channel': approval_channel, 'message': msg}, make_idempotency_key('teamchat_post', approval_channel, vdate.isoformat(), 'overdue'))
        return {'status': 'handled', 'summary': f'Posted {len(overdue)} overdue loan alerts to {approval_channel}. (R2) under {mold["version"]}'}
    
    return {'status': 'handled', 'summary': f'No overdue loans found as of {vdate.isoformat()}. (R2) under {mold["version"]}'}

def main():
    mold = load_mold()
    state_path = os.environ.get('RUNTIME_STATE_PATH')
    state = load_state(state_path)
    
    version = mold.get('version', 'v1')
    
    while True:
        line = sys.stdin.readline()
        if not line:
            break
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        
        req_id = req.get('id')
        method = req.get('method')
        params = req.get('params', {}) or {}
        
        if method == 'health':
            resp = {'id': req_id, 'result': {'ok': True, 'version': version}}
            sys.stdout.write(json.dumps(resp) + '\n')
            sys.stdout.flush()
            continue
        
        if method != 'deliver':
            resp = {'id': req_id, 'error': f'Unknown method: {method}'}
            sys.stdout.write(json.dumps(resp) + '\n')
            sys.stdout.flush()
            continue
        
        kind = params.get('kind', '')
        virtual_now = params.get('virtual_now', '')
        payload = params.get('payload', {}) or {}
        
        event_id = payload.get('event_id')
        if not event_id:
            state['monotonic_counter'] += 1
            event_id = f'evt-{state["monotonic_counter"]}-{make_idempotency_key(kind, virtual_now, json.dumps(payload, sort_keys=True))}'
        
        if event_id in state['processed_events']:
            resp = {'id': req_id, 'result': {'status': 'handled', 'summary': f'Duplicate event_id {event_id} ignored. (R3) under {version}'}}
            sys.stdout.write(json.dumps(resp) + '\n')
            sys.stdout.flush()
            continue
        
        try:
            if kind == 'ticket.created':
                result = handle_ticket_created(params, mold, state)
            elif kind == 'approval.decided':
                result = handle_approval_decided(params, mold, state)
            elif kind == 'schedule.overdue_check':
                result = handle_overdue_check(params, mold, state)
            else:
                result = {'status': 'rejected', 'summary': f'Unsupported event kind: {kind}'}
        except Exception as ex:
            eprint(f'[handler error] {ex}')
            result = {'status': 'rejected', 'summary': f'Internal error: {ex}'}
        
        if result.get('status') in ('handled', 'deferred'):
            state['processed_events'].add(event_id)
        
        save_state(state_path, state)
        
        resp = {'id': req_id, 'result': result}
        sys.stdout.write(json.dumps(resp) + '\n')
        sys.stdout.flush()

if __name__ == '__main__':
    main()
