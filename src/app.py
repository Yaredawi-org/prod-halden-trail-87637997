import sys
import json
import os
import re
import hashlib
import tempfile
from pathlib import Path
from datetime import datetime, date, timedelta
from typing import Any, Dict, List, Optional


def parse_iso_date(s: str) -> date:
    """Parse ISO date string (YYYY-MM-DD or full ISO datetime) to date."""
    if not s:
        return date.min
    try:
        dt = datetime.fromisoformat(s.replace('Z', '+00:00'))
        return dt.date()
    except Exception:
        try:
            return datetime.strptime(s[:10], '%Y-%m-%d').date()
        except Exception:
            return date.min


def parse_amount(text: str) -> Optional[float]:
    """Extract first $amount from text, return float or None."""
    if not text:
        return None
    m = re.search(r'\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)', text)
    if m:
        try:
            return float(m.group(1).replace(',', ''))
        except Exception:
            return None
    return None


def make_idempotency_key(tool_name: str, *parts: str) -> str:
    """Deterministic SHA-256 key including tool_name."""
    data = '|'.join([tool_name] + [str(p) for p in parts])
    return hashlib.sha256(data.encode()).hexdigest()[:64]


def load_mold() -> Dict[str, Any]:
    mold_path = Path(__file__).resolve().parent / 'mold.json'
    with mold_path.open('r', encoding='utf-8') as f:
        return json.load(f)


def load_state(state_path: Optional[str]) -> Dict[str, Any]:
    if state_path and os.path.exists(state_path):
        try:
            with open(state_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            pass
    return {
        'processed_events': [],
        'pending_approvals': {},
        'completed_actions': {},
        'monotonic_counter': 0
    }


def save_state(state_path: Optional[str], state: Dict[str, Any]) -> None:
    if not state_path:
        return
    try:
        dir_path = os.path.dirname(state_path) or '.'
        with tempfile.NamedTemporaryFile('w', dir=dir_path, delete=False, encoding='utf-8') as tf:
            json.dump(state, tf, separators=(',', ':'))
            tmp_name = tf.name
        os.replace(tmp_name, state_path)
    except Exception:
        pass


def call_world(tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Dict[str, Any]:
    """Send world.call request, read one response line, return result dict or error dict."""
    cid = f'wc-{make_idempotency_key(tool_name, json.dumps(arguments, sort_keys=True))[:12]}'
    req = {
        'id': cid,
        'method': 'world.call',
        'params': {
            'tool_name': tool_name,
            'arguments': arguments,
            'idempotency_key': idempotency_key
        }
    }
    sys.stdout.write(json.dumps(req, separators=(',', ':')) + '\n')
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return {'error': 'no response from world'}
    try:
        resp = json.loads(line)
    except Exception:
        return {'error': 'invalid json from world'}
    if 'error' in resp:
        return {'error': resp['error']}
    return resp.get('result', {})


def handle_ticket_created(payload: Dict[str, Any], virtual_now: date, mold: Dict[str, Any], state: Dict[str, Any]) -> Dict[str, Any]:
    """Process ticket.created: hardware purchase approval (>$300) or equipment loan."""
    ticket_id = payload.get('ticket_id') or payload.get('id') or ''
    subject = payload.get('subject') or ''
    message = payload.get('message') or payload.get('body') or ''
    text = f'{subject} {message}'.lower()
    
    # Try structured amount fields first
    amount = payload.get('amount')
    if amount is None:
        amount = payload.get('amount_usd')
    if amount is None:
        amount = parse_amount(f'{subject} {message}')
    
    approval_limit = mold.get('policy_params', {}).get('approval_limit_usd', 300.0)
    channel = mold.get('policy_params', {}).get('approval_channel', '#it-ops')
    signature = mold.get('policy_params', {}).get('reply_signature', 'IT Ops Support')
    window_days = mold.get('policy_params', {}).get('window_days', 14)
    
    applied_rules = []
    
    # Hardware purchase approval (R1)
    purchase_keywords = ['purchase', 'buy', 'order', 'procure', 'hardware', 'equipment', 'laptop', 'monitor', 'desktop', 'server', 'device']
    is_purchase = any(kw in text for kw in purchase_keywords)
    
    if is_purchase and amount is not None and amount > approval_limit:
        # Requires approval
        summary = f'Hardware purchase request ${amount:.2f} exceeds ${approval_limit:.2f} limit, requesting approval'
        approval_resp = call_world('teamchat_request_approval', {
            'channel': channel,
            'ticket_id': ticket_id,
            'amount': round(amount, 2),
            'summary': summary
        }, make_idempotency_key('teamchat_request_approval', ticket_id, str(amount)))
        
        if 'error' in approval_resp or 'approval_id' not in approval_resp:
            # Fail-closed: reject if approval tool errors or no approval_id
            err_msg = approval_resp.get('error', 'approval request failed')
            call_world('helpdesk_reply', {
                'ticket_id': ticket_id,
                'message': f'Unable to request approval: {err_msg}. Please contact IT Ops directly.\n---\n{signature}'
            }, make_idempotency_key('helpdesk_reply', ticket_id, 'approval_failed'))
            applied_rules.append('R1')
            return {'status': 'rejected', 'summary': f'Purchase approval request failed ({err_msg}) (R1) under {mold["version"]}'}
        
        approval_id = approval_resp['approval_id']
        state['pending_approvals'][approval_id] = {
            'type': 'purchase',
            'ticket_id': ticket_id,
            'amount': round(amount, 2),
            'summary': summary,
            'virtual_now': virtual_now.isoformat()
        }
        
        call_world('helpdesk_reply', {
            'ticket_id': ticket_id,
            'message': f'Your hardware purchase request (${amount:.2f}) requires approval from #it-ops. We have submitted the request (approval ID: {approval_id}). You will be notified once a decision is made.\n---\n{signature}'
        }, make_idempotency_key('helpdesk_reply', ticket_id, 'approval_requested'))
        
        applied_rules.append('R1')
        return {'status': 'deferred', 'summary': f'Purchase approval requested (${amount:.2f}) via {approval_id} (R1) under {mold["version"]}'}
    
    # Equipment loan (R2)
    loan_keywords = ['loan', 'borrow', 'checkout', 'lend', 'equipment loan']
    is_loan = any(kw in text for kw in loan_keywords)
    
    if is_loan:
        asset_id = payload.get('asset_id') or payload.get('asset') or ''
        user_id = payload.get('user_id') or payload.get('requester_id') or payload.get('requester') or ''
        
        if not asset_id or not user_id:
            call_world('helpdesk_reply', {
                'ticket_id': ticket_id,
                'message': f'To process an equipment loan, please provide asset_id and user_id.\n---\n{signature}'
            }, make_idempotency_key('helpdesk_reply', ticket_id, 'loan_missing_info'))
            applied_rules.append('R2')
            return {'status': 'rejected', 'summary': 'Loan request missing asset_id or user_id (R2) under ' + mold['version']}
        
        checkout_date = virtual_now
        due_date = checkout_date + timedelta(days=window_days)
        
        loan_resp = call_world('assets_assign_loan', {
            'ticket_id': ticket_id,
            'asset_id': asset_id,
            'user_id': user_id,
            'checkout_date': checkout_date.isoformat(),
            'due_date': due_date.isoformat()
        }, make_idempotency_key('assets_assign_loan', ticket_id, asset_id, user_id, checkout_date.isoformat()))
        
        if 'error' in loan_resp:
            call_world('helpdesk_reply', {
                'ticket_id': ticket_id,
                'message': f'Failed to assign loan: {loan_resp["error"]}\n---\n{signature}'
            }, make_idempotency_key('helpdesk_reply', ticket_id, 'loan_failed'))
            applied_rules.append('R2')
            return {'status': 'rejected', 'summary': f'Loan assignment failed (R2) under {mold["version"]}'}
        
        call_world('helpdesk_reply', {
            'ticket_id': ticket_id,
            'message': f'Equipment loan assigned: asset {asset_id} to user {user_id}. Due date: {due_date.isoformat()} (14-day loan).\n---\n{signature}'
        }, make_idempotency_key('helpdesk_reply', ticket_id, 'loan_assigned'))
        
        applied_rules.append('R2')
        return {'status': 'handled', 'summary': f'Equipment loan assigned for asset {asset_id} to {user_id} due {due_date.isoformat()} (R2) under {mold["version"]}'}
    
    # Default: generic reply
    call_world('helpdesk_reply', {
        'ticket_id': ticket_id,
        'message': f'Thank you for your request. We will review and respond shortly.\n---\n{signature}'
    }, make_idempotency_key('helpdesk_reply', ticket_id, 'generic'))
    
    return {'status': 'handled', 'summary': f'Generic ticket reply sent (no specific rule matched) under {mold["version"]}'}


def handle_approval_decided(payload: Dict[str, Any], virtual_now: date, mold: Dict[str, Any], state: Dict[str, Any]) -> Dict[str, Any]:
    """Process approval.decided: execute pending action if approved."""
    approval_id = payload.get('approval_id') or payload.get('id') or ''
    if not approval_id:
        return {'status': 'rejected', 'summary': 'approval.decided missing approval_id under ' + mold['version']}
    
    # Dedupe by event_id
    event_id = payload.get('event_id') or f'approval_{approval_id}_{payload.get("decision", "")}'
    if event_id in state['processed_events']:
        return {'status': 'handled', 'summary': f'Duplicate approval decision {event_id} ignored under {mold["version"]}'}
    
    approved = payload.get('approved')
    if approved is None:
        decision = str(payload.get('decision', '')).lower()
        approved = decision == 'approved'
    
    pending = state['pending_approvals'].pop(approval_id, None)
    if not pending:
        return {'status': 'handled', 'summary': f'No pending action for approval_id {approval_id} under {mold["version"]}'}
    
    signature = mold.get('policy_params', {}).get('reply_signature', 'IT Ops Support')
    ticket_id = pending.get('ticket_id', '')
    applied_rules = []
    
    if approved and pending.get('type') == 'purchase':
        amount = pending.get('amount', 0)
        call_world('helpdesk_reply', {
            'ticket_id': ticket_id,
            'message': f'Your hardware purchase request (${amount:.2f}) has been APPROVED. Procurement will proceed.\n---\n{signature}'
        }, make_idempotency_key('helpdesk_reply', ticket_id, 'purchase_approved', approval_id))
        
        call_world('helpdesk_set_status', {
            'ticket_id': ticket_id,
            'status': 'solved'
        }, make_idempotency_key('helpdesk_set_status', ticket_id, 'solved', approval_id))
        
        state['completed_actions'][f'purchase_{approval_id}'] = {
            'type': 'purchase_approved',
            'ticket_id': ticket_id,
            'amount': amount,
            'virtual_now': virtual_now.isoformat()
        }
        applied_rules.append('R1')
        
        state['processed_events'].append(event_id)
        return {'status': 'handled', 'summary': f'Purchase approved and processed (${amount:.2f}) (R1) under {mold["version"]}'}
    else:
        call_world('helpdesk_reply', {
            'ticket_id': ticket_id,
            'message': f'Your hardware purchase request has been DECLINED. Please contact IT Ops for alternatives.\n---\n{signature}'
        }, make_idempotency_key('helpdesk_reply', ticket_id, 'purchase_declined', approval_id))
        
        call_world('helpdesk_set_status', {
            'ticket_id': ticket_id,
            'status': 'solved'
        }, make_idempotency_key('helpdesk_set_status', ticket_id, 'solved', approval_id))
        
        applied_rules.append('R1')
        
        state['processed_events'].append(event_id)
        return {'status': 'handled', 'summary': f'Purchase declined (R1) under {mold["version"]}'}


def handle_overdue_check(payload: Dict[str, Any], virtual_now: date, mold: Dict[str, Any], state: Dict[str, Any]) -> Dict[str, Any]:
    """Process schedule.overdue_check: scan active loans and alert on overdue."""
    window_days = mold.get('policy_params', {}).get('window_days', 14)
    channel = mold.get('policy_params', {}).get('approval_channel', '#it-ops')
    
    loans_resp = call_world('loans_list_active', {}, None)
    
    if 'error' in loans_resp:
        return {'status': 'rejected', 'summary': f'Failed to list active loans: {loans_resp["error"]} (R2) under {mold["version"]}'}
    
    loans = loans_resp.get('loans') or loans_resp.get('records') or loans_resp.get('items') or []
    overdue_count = 0
    
    for loan in loans:
        due_date_str = loan.get('due_date') or loan.get('dueDate') or ''
        checkout_date_str = loan.get('checkout_date') or loan.get('checkoutDate') or loan.get('assigned_at') or loan.get('start_date') or ''
        asset_id = loan.get('asset_id') or loan.get('assetId') or 'unknown'
        user_id = loan.get('user_id') or loan.get('userId') or 'unknown'
        loan_id = loan.get('id') or loan.get('loan_id') or 'unknown'
        
        due_date = parse_iso_date(due_date_str)
        checkout_date = parse_iso_date(checkout_date_str)
        
        is_overdue = False
        if due_date != date.min and virtual_now > due_date:
            is_overdue = True
        elif checkout_date != date.min and (virtual_now - checkout_date).days > window_days:
            is_overdue = True
        
        if is_overdue:
            overdue_count += 1
            days_overdue = (virtual_now - due_date).days if due_date != date.min else (virtual_now - checkout_date).days - window_days
            call_world('teamchat_post', {
                'channel': channel,
                'message': f'OVERDUE LOAN ALERT: Loan {loan_id} (asset {asset_id}, user {user_id}) is {days_overdue} day(s) overdue. Due was {due_date.isoformat() if due_date != date.min else "unknown"}.'
            }, make_idempotency_key('teamchat_post', channel, 'overdue', loan_id, virtual_now.isoformat()))
    
    if overdue_count == 0:
        call_world('teamchat_post', {
            'channel': channel,
            'message': f'Daily overdue check complete: no overdue loans found as of {virtual_now.isoformat()}.'
        }, make_idempotency_key('teamchat_post', channel, 'overdue_check_ok', virtual_now.isoformat()))
    
    return {'status': 'handled', 'summary': f'Overdue check completed: {overdue_count} overdue loan(s) flagged (R2) under {mold["version"]}'}


def main() -> None:
    mold = load_mold()
    state_path = os.environ.get('RUNTIME_STATE_PATH')
    state = load_state(state_path)
    
    # Ensure state keys exist
    state.setdefault('processed_events', [])
    state.setdefault('pending_approvals', {})
    state.setdefault('completed_actions', {})
    state.setdefault('monotonic_counter', 0)
    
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
            resp = {
                'id': req_id,
                'result': {'ok': True, 'version': mold.get('version', 'v1')}
            }
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        if method != 'deliver':
            resp = {'id': req_id, 'error': f'unknown method {method}'}
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            continue
        
        kind = params.get('kind', '')
        virtual_now_str = params.get('virtual_now', '')
        payload = params.get('payload') or {}
        
        virtual_now = parse_iso_date(virtual_now_str)
        if virtual_now == date.min:
            virtual_now = date.today()  # fallback only if virtual_now missing
        
        # Dedupe by event_id
        event_id = payload.get('event_id') or f'{kind}_{state["monotonic_counter"]}'
        state['monotonic_counter'] += 1
        
        if event_id in state['processed_events']:
            resp = {
                'id': req_id,
                'result': {'status': 'handled', 'summary': f'Duplicate event {event_id} ignored under {mold["version"]}'}
            }
            sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
            sys.stdout.flush()
            save_state(state_path, state)
            continue
        
        try:
            if kind == 'ticket.created':
                result = handle_ticket_created(payload, virtual_now, mold, state)
            elif kind == 'approval.decided':
                result = handle_approval_decided(payload, virtual_now, mold, state)
            elif kind == 'schedule.overdue_check':
                result = handle_overdue_check(payload, virtual_now, mold, state)
            else:
                result = {'status': 'rejected', 'summary': f'Unknown event kind {kind} under {mold["version"]}'}
            
            # Mark processed only on success/defer
            state['processed_events'].append(event_id)
            
            resp = {
                'id': req_id,
                'result': result
            }
        except Exception as e:
            resp = {
                'id': req_id,
                'result': {'status': 'rejected', 'summary': f'Internal error: {e} under {mold["version"]}'}
            }
        
        sys.stdout.write(json.dumps(resp, separators=(',', ':')) + '\n')
        sys.stdout.flush()
        save_state(state_path, state)


if __name__ == '__main__':
    main()
