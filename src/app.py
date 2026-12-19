import json
import os
import re
import sys
import hashlib
from datetime import datetime, date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


class PolicyEngine:
    def __init__(self, mold_path: Path, state_path: Optional[Path]):
        self.mold_path = mold_path
        self.state_path = state_path
        self.mold = self._load_mold()
        self.state = self._load_state()
        self.monotonic_counter = 0

    def _load_mold(self) -> Dict[str, Any]:
        with self.mold_path.open('r', encoding='utf-8') as f:
            return json.load(f)

    def _load_state(self) -> Dict[str, Any]:
        if self.state_path and self.state_path.exists():
            try:
                with self.state_path.open('r', encoding='utf-8') as f:
                    return json.load(f)
            except Exception as e:
                print(f"[WARN] Failed to load state from {self.state_path}: {e}", file=sys.stderr)
        return {
            "processed_events": [],
            "pending_approvals": {},
            "completed_actions": {}
        }

    def _save_state(self) -> None:
        if not self.state_path:
            return
        tmp = self.state_path.with_suffix('.tmp')
        try:
            with tmp.open('w', encoding='utf-8') as f:
                json.dump(self.state, f, ensure_ascii=False, indent=2)
            tmp.replace(self.state_path)
        except Exception as e:
            print(f"[ERROR] Failed to save state to {self.state_path}: {e}", file=sys.stderr)

    def _next_monotonic(self) -> int:
        self.monotonic_counter += 1
        return self.monotonic_counter

    def _make_idempotency_key(self, tool_name: str, *parts: str) -> str:
        data = '|'.join([tool_name] + list(parts))
        return hashlib.sha256(data.encode('utf-8')).hexdigest()[:32]

    def _parse_date(self, date_str: str) -> Optional[date]:
        if not date_str:
            return None
        try:
            if 'T' in date_str:
                dt = datetime.fromisoformat(date_str.replace('Z', '+00:00'))
                return dt.date()
            return date.fromisoformat(date_str)
        except Exception as e:
            print(f"[WARN] Failed to parse date '{date_str}': {e}", file=sys.stderr)
            return None

    def _parse_virtual_now(self, virtual_now: str) -> date:
        parsed = self._parse_date(virtual_now)
        if parsed is None:
            raise ValueError(f"Invalid virtual_now: {virtual_now}")
        return parsed

    def _extract_amount(self, payload: Dict[str, Any]) -> Optional[float]:
        for key in ('amount', 'amount_usd', 'price', 'cost', 'total'):
            val = payload.get(key)
            if val is not None:
                try:
                    return float(val)
                except (TypeError, ValueError):
                    pass
        text = ' '.join(filter(None, [
            str(payload.get('subject', '')),
            str(payload.get('message', '')),
            str(payload.get('description', '')),
            str(payload.get('body', '')),
            str(payload.get('text', ''))
        ]))
        m = re.search(r'\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)', text)
        if m:
            try:
                return float(m.group(1).replace(',', ''))
            except ValueError:
                pass
        return None

    def _is_hardware_purchase(self, payload: Dict[str, Any]) -> bool:
        text = ' '.join(filter(None, [
            str(payload.get('subject', '')),
            str(payload.get('message', '')),
            str(payload.get('description', '')),
            str(payload.get('body', '')),
            str(payload.get('text', ''))
        ])).lower()
        keywords = ['hardware', 'purchase', 'buy', 'procure', 'order', 'laptop', 'monitor', 'desktop', 'server', 'equipment', 'device', 'peripheral', 'accessory']
        return any(kw in text for kw in keywords)

    def _is_equipment_loan(self, payload: Dict[str, Any]) -> bool:
        text = ' '.join(filter(None, [
            str(payload.get('subject', '')),
            str(payload.get('message', '')),
            str(payload.get('description', '')),
            str(payload.get('body', '')),
            str(payload.get('text', ''))
        ])).lower()
        keywords = ['loan', 'borrow', 'checkout', 'check out', 'lend', 'equipment loan', 'asset loan', 'borrow equipment']
        return any(kw in text for kw in keywords)

    def _get_asset_id(self, payload: Dict[str, Any]) -> Optional[str]:
        for key in ('asset_id', 'asset', 'equipment_id', 'item_id', 'device_id'):
            val = payload.get(key)
            if val:
                return str(val)
        return None

    def _get_user_id(self, payload: Dict[str, Any]) -> Optional[str]:
        for key in ('user_id', 'requester_id', 'employee_id', 'borrower_id', 'assignee_id'):
            val = payload.get(key)
            if val:
                return str(val)
        return None

    def _call_world(self, tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Tuple[bool, Dict[str, Any]]:
        request = {
            "id": f"wc-{self._next_monotonic()}",
            "method": "world.call",
            "params": {
                "tool_name": tool_name,
                "arguments": arguments,
                "idempotency_key": idempotency_key
            }
        }
        sys.stdout.write(json.dumps(request, ensure_ascii=False) + '\n')
        sys.stdout.flush()
        line = sys.stdin.readline()
        if not line:
            return False, {"error": "EOF reading world response"}
        try:
            response = json.loads(line)
        except json.JSONDecodeError as e:
            return False, {"error": f"Invalid JSON from world: {e}"}
        if 'error' in response:
            return False, response['error']
        return True, response.get('result', {})

    def _send_reply(self, ticket_id: str, message: str) -> None:
        sig = self.mold.get('policy_params', {}).get('reply_signature', 'IT Ops Support')
        full_msg = f"{message}\n\n---\n{sig}"
        key = self._make_idempotency_key('helpdesk_reply', ticket_id, full_msg)
        ok, _ = self._call_world('helpdesk_reply', {'ticket_id': ticket_id, 'message': full_msg}, key)
        if not ok:
            print(f"[WARN] helpdesk_reply failed for {ticket_id}", file=sys.stderr)

    def _send_note(self, ticket_id: str, note: str) -> None:
        key = self._make_idempotency_key('helpdesk_note', ticket_id, note)
        ok, _ = self._call_world('helpdesk_note', {'ticket_id': ticket_id, 'note': note}, key)
        if not ok:
            print(f"[WARN] helpdesk_note failed for {ticket_id}", file=sys.stderr)

    def _set_status(self, ticket_id: str, status: str) -> None:
        key = self._make_idempotency_key('helpdesk_set_status', ticket_id, status)
        ok, _ = self._call_world('helpdesk_set_status', {'ticket_id': ticket_id, 'status': status}, key)
        if not ok:
            print(f"[WARN] helpdesk_set_status failed for {ticket_id}", file=sys.stderr)

    def _post_to_channel(self, channel: str, message: str) -> None:
        key = self._make_idempotency_key('teamchat_post', channel, message)
        ok, _ = self._call_world('teamchat_post', {'channel': channel, 'message': message}, key)
        if not ok:
            print(f"[WARN] teamchat_post failed for {channel}", file=sys.stderr)

    def _request_approval(self, channel: str, ticket_id: str, amount: float, summary: str) -> Optional[str]:
        key = self._make_idempotency_key('teamchat_request_approval', ticket_id, str(amount), summary)
        ok, result = self._call_world('teamchat_request_approval', {
            'channel': channel,
            'ticket_id': ticket_id,
            'amount': amount,
            'summary': summary
        }, key)
        if not ok:
            print(f"[WARN] teamchat_request_approval failed for {ticket_id}", file=sys.stderr)
            return None
        return result.get('approval_id')

    def _list_active_loans(self) -> List[Dict[str, Any]]:
        ok, result = self._call_world('loans_list_active', {}, None)
        if not ok:
            print(f"[WARN] loans_list_active failed", file=sys.stderr)
            return []
        loans = result.get('loans') or result.get('records') or result.get('items') or []
        if isinstance(loans, dict):
            loans = list(loans.values())
        return loans

    def _assign_loan(self, ticket_id: str, asset_id: str, user_id: str, checkout_date: date, due_date: date) -> bool:
        key = self._make_idempotency_key('assets_assign_loan', ticket_id, asset_id, user_id, str(checkout_date), str(due_date))
        ok, _ = self._call_world('assets_assign_loan', {
            'ticket_id': ticket_id,
            'asset_id': asset_id,
            'user_id': user_id,
            'checkout_date': checkout_date.isoformat(),
            'due_date': due_date.isoformat()
        }, key)
        return ok

    def _handle_ticket_created(self, event_id: str, virtual_now: date, payload: Dict[str, Any]) -> Dict[str, Any]:
        ticket_id = payload.get('ticket_id') or payload.get('id') or event_id
        if not ticket_id:
            return {'status': 'rejected', 'summary': 'Missing ticket_id (R1,R2) under v1'}

        if event_id in self.state['processed_events']:
            return {'status': 'handled', 'summary': f'Duplicate event {event_id} ignored (R1,R2) under v1'}

        amount = self._extract_amount(payload)
        is_hw = self._is_hardware_purchase(payload)
        is_loan = self._is_equipment_loan(payload)
        asset_id = self._get_asset_id(payload)
        user_id = self._get_user_id(payload)
        approval_limit = self.mold.get('policy_params', {}).get('approval_limit_usd', 300.0)
        window_days = self.mold.get('policy_params', {}).get('window_days', 14)
        approval_channel = self.mold.get('policy_params', {}).get('approval_channel', '#it-ops')

        applied_rules = []

        if is_hw and amount is not None:
            applied_rules.append('R1')
            if amount > approval_limit:
                summary = f'Hardware purchase request ${amount:.2f} exceeds ${approval_limit:.2f} limit, requesting approval'
                approval_id = self._request_approval(approval_channel, ticket_id, amount, summary)
                if approval_id:
                    self.state['pending_approvals'][approval_id] = {
                        'ticket_id': ticket_id,
                        'action': 'approve_purchase',
                        'amount': amount,
                        'summary': summary
                    }
                    self._save_state()
                    self.state['processed_events'].append(event_id)
                    self._save_state()
                    return {'status': 'deferred', 'summary': f'{summary} (R1) under v1'}
                else:
                    self._send_reply(ticket_id, f'Failed to request approval for hardware purchase of ${amount:.2f}. Please try again.')
                    self.state['processed_events'].append(event_id)
                    self._save_state()
                    return {'status': 'rejected', 'summary': f'Approval request failed for ${amount:.2f} (R1) under v1'}
            else:
                self._send_reply(ticket_id, f'Hardware purchase request for ${amount:.2f} is within the ${approval_limit:.2f} auto-approval limit. Proceeding with provisioning.')
                self._set_status(ticket_id, 'solved')
                applied_rules.append('R1')

        elif is_loan and asset_id and user_id:
            applied_rules.append('R2')
            checkout_date = virtual_now
            due_date = checkout_date + timedelta(days=window_days)
            if self._assign_loan(ticket_id, asset_id, user_id, checkout_date, due_date):
                self._send_reply(ticket_id, f'Equipment loan assigned: asset {asset_id} to {user_id}, due {due_date.isoformat()}')
                self._set_status(ticket_id, 'solved')
                self.state['processed_events'].append(event_id)
                self._save_state()
                return {'status': 'handled', 'summary': f'Equipment loan assigned: asset {asset_id} to {user_id}, due {due_date.isoformat()} (R2) under v1'}
            else:
                self._send_reply(ticket_id, f'Failed to assign equipment loan for asset {asset_id}. Please try again.')
                self.state['processed_events'].append(event_id)
                self._save_state()
                return {'status': 'rejected', 'summary': f'Loan assignment failed for asset {asset_id} (R2) under v1'}

        elif is_loan and (not asset_id or not user_id):
            applied_rules.append('R2')
            missing = []
            if not asset_id:
                missing.append('asset_id')
            if not user_id:
                missing.append('user_id')
            self._send_reply(ticket_id, f'Equipment loan request missing required fields: {', '.join(missing)}. Please provide asset_id and user_id.')
            self.state['processed_events'].append(event_id)
            self._save_state()
            return {'status': 'rejected', 'summary': f'Loan request missing {', '.join(missing)} (R2) under v1'}

        else:
            self._send_reply(ticket_id, 'Request received. Please specify if this is a hardware purchase (include amount) or equipment loan (include asset_id and user_id).')
            self.state['processed_events'].append(event_id)
            self._save_state()
            return {'status': 'handled', 'summary': 'Generic request acknowledged, awaiting clarification (R1,R2) under v1'}

        self.state['processed_events'].append(event_id)
        self._save_state()
        return {'status': 'handled', 'summary': f'Request processed ({', '.join(applied_rules)}) under v1'}

    def _handle_approval_decided(self, event_id: str, virtual_now: date, payload: Dict[str, Any]) -> Dict[str, Any]:
        approval_id = payload.get('approval_id')
        if not approval_id:
            return {'status': 'rejected', 'summary': 'Missing approval_id in approval.decided (R1) under v1'}

        dedup_key = f"{approval_id}:{payload.get('approved', payload.get('decision', ''))}"
        if dedup_key in self.state['completed_actions']:
            return {'status': 'handled', 'summary': f'Duplicate approval decision {dedup_key} ignored (R1) under v1'}

        pending = self.state['pending_approvals'].pop(approval_id, None)
        if not pending:
            return {'status': 'handled', 'summary': f'Unknown or already processed approval_id {approval_id} (R1) under v1'}

        approved = payload.get('approved')
        if approved is None:
            decision = str(payload.get('decision', '')).lower()
            approved = decision == 'approved'

        ticket_id = pending.get('ticket_id')
        action = pending.get('action')
        amount = pending.get('amount')

        if approved and action == 'approve_purchase':
            self._send_reply(ticket_id, f'Approval granted for hardware purchase of ${amount:.2f}. Proceeding with provisioning.')
            self._set_status(ticket_id, 'solved')
            self.state['completed_actions'][dedup_key] = True
            self._save_state()
            return {'status': 'handled', 'summary': f'Purchase approved and provisioned for ${amount:.2f} (R1) under v1'}
        else:
            self._send_reply(ticket_id, f'Approval denied for hardware purchase of ${amount:.2f}. Request closed.')
            self._set_status(ticket_id, 'solved')
            self.state['completed_actions'][dedup_key] = True
            self._save_state()
            return {'status': 'handled', 'summary': f'Purchase denied for ${amount:.2f} (R1) under v1'}

    def _handle_overdue_check(self, event_id: str, virtual_now: date, payload: Dict[str, Any]) -> Dict[str, Any]:
        if event_id in self.state['processed_events']:
            return {'status': 'handled', 'summary': f'Duplicate overdue check {event_id} ignored (R2) under v1'}

        loans = self._list_active_loans()
        approval_channel = self.mold.get('policy_params', {}).get('approval_channel', '#it-ops')
        window_days = self.mold.get('policy_params', {}).get('window_days', 14)
        overdue_count = 0

        for loan in loans:
            due_date_str = loan.get('due_date') or loan.get('dueDate')
            checkout_date_str = loan.get('checkout_date') or loan.get('checkoutDate') or loan.get('assigned_at') or loan.get('start_date')
            asset_id = loan.get('asset_id') or loan.get('assetId')
            user_id = loan.get('user_id') or loan.get('userId') or loan.get('borrower_id')
            loan_id = loan.get('id') or loan.get('loan_id')

            due_date = self._parse_date(due_date_str) if due_date_str else None
            checkout_date = self._parse_date(checkout_date_str) if checkout_date_str else None

            is_overdue = False
            if due_date and virtual_now > due_date:
                is_overdue = True
            elif checkout_date and (virtual_now - checkout_date).days > window_days:
                is_overdue = True

            if is_overdue:
                overdue_count += 1
                msg = f'OVERDUE LOAN ALERT: Asset {asset_id} loaned to {user_id}'
                if due_date:
                    msg += f' (due {due_date.isoformat()})'
                if loan_id:
                    msg += f' [loan {loan_id}]'
                msg += f' is overdue as of {virtual_now.isoformat()}'
                self._post_to_channel(approval_channel, msg)

        self.state['processed_events'].append(event_id)
        self._save_state()
        return {'status': 'handled', 'summary': f'Overdue check completed: {overdue_count} overdue loan(s) flagged (R2) under v1'}

    def handle_deliver(self, req_id: str, params: Dict[str, Any]) -> Dict[str, Any]:
        kind = params.get('kind', '')
        virtual_now_str = params.get('virtual_now', '')
        payload = params.get('payload', {})

        if not virtual_now_str:
            return {'status': 'rejected', 'summary': 'Missing virtual_now'}

        try:
            virtual_now = self._parse_virtual_now(virtual_now_str)
        except ValueError as e:
            return {'status': 'rejected', 'summary': str(e)}

        event_id = payload.get('event_id') or f"evt-{self._next_monotonic()}-{hashlib.sha256((kind + virtual_now_str + json.dumps(payload, sort_keys=True)).encode()).hexdigest()[:12]}"

        if kind == 'ticket.created':
            return self._handle_ticket_created(event_id, virtual_now, payload)
        elif kind == 'approval.decided':
            return self._handle_approval_decided(event_id, virtual_now, payload)
        elif kind == 'schedule.overdue_check':
            return self._handle_overdue_check(event_id, virtual_now, payload)
        else:
            return {'status': 'rejected', 'summary': f'Unknown event kind: {kind}'}

    def handle_health(self, req_id: str) -> Dict[str, Any]:
        return {'ok': True, 'version': self.mold.get('version', 'v1')}

    def run(self) -> None:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                request = json.loads(line)
            except json.JSONDecodeError:
                continue

            req_id = request.get('id')
            method = request.get('method')
            params = request.get('params', {})

            if method == 'health':
                result = self.handle_health(req_id)
                response = {'id': req_id, 'result': result}
            elif method == 'deliver':
                result = self.handle_deliver(req_id, params)
                response = {'id': req_id, 'result': result}
            else:
                response = {'id': req_id, 'error': f'Unknown method: {method}'}

            sys.stdout.write(json.dumps(response, ensure_ascii=False) + '\n')
            sys.stdout.flush()


def main() -> None:
    script_dir = Path(__file__).parent
    mold_path = script_dir / 'mold.json'
    state_path_str = os.environ.get('RUNTIME_STATE_PATH')
    state_path = Path(state_path_str) if state_path_str else None

    engine = PolicyEngine(mold_path, state_path)
    engine.run()


if __name__ == '__main__':
    main()
