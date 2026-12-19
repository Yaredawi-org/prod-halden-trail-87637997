#!/usr/bin/env python3
"""
IT Ops Policy Engine - Hardware Purchase Approval & Equipment Loans

Implements ProductMold spec prod-halden-trail-87637997 v1
Protocol: stdio_jsonrpc_v1
"""
import json
import os
import re
import sys
import hashlib
import tempfile
from datetime import datetime, date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union


class PolicyEngine:
    def __init__(self, mold_path: Path, state_path: Optional[Path] = None):
        self.mold_path = mold_path
        self.state_path = state_path
        self.mold = self._load_mold()
        self.state = self._load_state()
        self.monotonic_counter = 0

    def _load_mold(self) -> Dict[str, Any]:
        with open(self.mold_path, 'r', encoding='utf-8') as f:
            return json.load(f)

    def _load_state(self) -> Dict[str, Any]:
        if self.state_path and self.state_path.exists():
            try:
                with open(self.state_path, 'r', encoding='utf-8') as f:
                    return json.load(f)
            except (json.JSONDecodeError, OSError) as e:
                print(f"[WARN] Failed to load state from {self.state_path}: {e}", file=sys.stderr)
        return {
            "processed_events": [],
            "pending_approvals": {},
            "completed_actions": {}
        }

    def _save_state(self) -> None:
        if not self.state_path:
            return
        try:
            with tempfile.NamedTemporaryFile(
                mode='w',
                dir=self.state_path.parent,
                delete=False,
                suffix='.tmp',
                encoding='utf-8'
            ) as tmp:
                json.dump(self.state, tmp, separators=(',', ':'))
                tmp_path = Path(tmp.name)
            tmp_path.replace(self.state_path)
        except OSError as e:
            print(f"[ERROR] Failed to save state to {self.state_path}: {e}", file=sys.stderr)

    def _next_monotonic(self) -> int:
        self.monotonic_counter += 1
        return self.monotonic_counter

    def _make_idempotency_key(self, tool_name: str, *parts: str) -> str:
        """Create deterministic SHA-256 idempotency key including tool_name."""
        data = '|'.join([tool_name] + list(parts))
        return hashlib.sha256(data.encode('utf-8')).hexdigest()[:32]

    def _parse_date(self, date_str: str) -> Optional[date]:
        """Parse YYYY-MM-DD or ISO-8601 timestamp to date."""
        if not date_str:
            return None
        try:
            # Try date-only first
            return datetime.strptime(date_str[:10], '%Y-%m-%d').date()
        except ValueError:
            try:
                # Try full ISO timestamp
                return datetime.fromisoformat(date_str.replace('Z', '+00:00')).date()
            except ValueError as e:
                print(f"[ERROR] Failed to parse date '{date_str}': {e}", file=sys.stderr)
                return None

    def _normalize_virtual_now(self, virtual_now: str) -> date:
        """Extract date from virtual_now string."""
        parsed = self._parse_date(virtual_now)
        if parsed is None:
            # Fallback to epoch if parse fails
            return date(1970, 1, 1)
        return parsed

    def _extract_amount(self, payload: Dict[str, Any]) -> Optional[float]:
        """Extract amount from structured fields or text."""
        # Structured fields first
        for field in ('amount', 'amount_usd', 'price', 'cost', 'total'):
            if field in payload and payload[field] is not None:
                try:
                    return float(payload[field])
                except (ValueError, TypeError):
                    pass
        # Fallback to text extraction
        text_parts = []
        for field in ('subject', 'message', 'description', 'body', 'text'):
            val = payload.get(field)
            if val:
                text_parts.append(str(val))
        combined = ' '.join(text_parts)
        match = re.search(r'\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)', combined)
        if match:
            try:
                return float(match.group(1).replace(',', ''))
            except ValueError:
                pass
        return None

    def _get_text_content(self, payload: Dict[str, Any]) -> str:
        """Combine subject and body aliases for text analysis."""
        parts = []
        for field in ('subject', 'message', 'description', 'body', 'text'):
            val = payload.get(field)
            if val:
                parts.append(str(val))
        return ' '.join(parts).lower()

    def _is_hardware_purchase_request(self, payload: Dict[str, Any]) -> bool:
        """Check if payload is a hardware purchase request (structured-first)."""
        text = self._get_text_content(payload)
        # Structured indicators
        if payload.get('type') == 'hardware_purchase' or payload.get('category') == 'hardware':
            return True
        # Text indicators (broad, not narrow whitelist)
        purchase_keywords = ('purchase', 'buy', 'order', 'procure', 'acquire', 'request')
        hardware_keywords = ('hardware', 'laptop', 'monitor', 'dock', 'keyboard', 'mouse',
                             'headset', 'webcam', 'phone', 'tablet', 'server', 'drive',
                             'ram', 'memory', 'ssd', 'gpu', 'cpu', 'equipment', 'device')
        has_purchase = any(kw in text for kw in purchase_keywords)
        has_hardware = any(kw in text for kw in hardware_keywords)
        return has_purchase and has_hardware

    def _is_equipment_loan_request(self, payload: Dict[str, Any]) -> bool:
        """Check if payload is an equipment loan request (structured-first)."""
        text = self._get_text_content(payload)
        # Structured indicators
        if payload.get('type') == 'equipment_loan' or payload.get('category') == 'loan':
            return True
        # Text indicators
        loan_keywords = ('loan', 'borrow', 'checkout', 'check out', 'lend')
        equipment_keywords = ('equipment', 'laptop', 'monitor', 'dock', 'projector',
                              'camera', 'headset', 'device', 'asset', 'hardware')
        has_loan = any(kw in text for kw in loan_keywords)
        has_equip = any(kw in text for kw in equipment_keywords)
        return has_loan and has_equip

    def _call_world(self, tool_name: str, arguments: Dict[str, Any],
                    idempotency_key: Optional[str]) -> Tuple[bool, Dict[str, Any]]:
        """Call a world tool via JSON-RPC. Returns (success, response)."""
        cid = f"wc-{self._next_monotonic()}"
        request = {
            "id": cid,
            "method": "world.call",
            "params": {
                "tool_name": tool_name,
                "arguments": arguments,
                "idempotency_key": idempotency_key
            }
        }
        print(json.dumps(request, separators=(',', ':')), flush=True)
        
        # Read response
        line = sys.stdin.readline()
        if not line:
            return False, {"error": "EOF reading world response"}
        try:
            response = json.loads(line.strip())
        except json.JSONDecodeError as e:
            return False, {"error": f"Invalid JSON from world: {e}"}
        
        if 'error' in response:
            return False, response['error']
        return True, response.get('result', {})

    def _handle_ticket_created(self, virtual_now: str, payload: Dict[str, Any],
                                event_id: str) -> Dict[str, Any]:
        """Handle ticket.created events."""
        ticket_id = payload.get('ticket_id') or payload.get('id')
        if not ticket_id:
            return {"status": "rejected", "summary": "Missing ticket_id in payload"}
        
        vnow_date = self._normalize_virtual_now(virtual_now)
        policy = self.mold.get('policy_params', {})
        approval_limit = policy.get('approval_limit_usd', 300.0)
        approval_channel = policy.get('approval_channel', '#it-ops')
        window_days = policy.get('window_days', 14)
        signature = policy.get('reply_signature', 'IT Ops Support')
        
        # STRUCTURED-FIRST: Equipment loan request (non-threshold, distinct tool)
        if self._is_equipment_loan_request(payload):
            asset_id = payload.get('asset_id')
            user_id = payload.get('user_id') or payload.get('requester_id')
            
            if not asset_id or not user_id:
                # Ask for missing info
                msg = (f"To process your equipment loan, I need the asset ID and your user ID. "
                       f"Please provide these details.\n\n— {signature}")
                ok, _ = self._call_world('helpdesk_reply',
                    {'ticket_id': ticket_id, 'message': msg},
                    self._make_idempotency_key('helpdesk_reply', ticket_id, 'ask_loan_info', event_id))
                if not ok:
                    return {"status": "rejected", "summary": "Failed to ask for loan info"}
                return {"status": "handled", "summary": f"Asked for missing loan info (R2) under {self.mold.get('version', 'v1')}"}
            
            checkout_date = vnow_date.isoformat()
            due_date = (vnow_date + timedelta(days=window_days)).isoformat()
            
            ok, result = self._call_world('assets_assign_loan',
                {'ticket_id': ticket_id, 'asset_id': asset_id, 'user_id': user_id,
                 'checkout_date': checkout_date, 'due_date': due_date},
                self._make_idempotency_key('assets_assign_loan', ticket_id, asset_id, user_id, checkout_date))
            
            if not ok:
                return {"status": "rejected", "summary": f"Failed to assign loan: {result}"}
            
            msg = (f"Equipment loan assigned: asset {asset_id} to user {user_id}. "
                   f"Due date: {due_date} ({window_days} days).\n\n— {signature}")
            ok, _ = self._call_world('helpdesk_reply',
                {'ticket_id': ticket_id, 'message': msg},
                self._make_idempotency_key('helpdesk_reply', ticket_id, 'loan_assigned', event_id))
            if not ok:
                return {"status": "rejected", "summary": "Loan assigned but failed to reply"}
            
            return {"status": "handled", "summary": f"Equipment loan assigned for {window_days} days (R2) under {self.mold.get('version', 'v1')}"}
        
        # STRUCTURED-FIRST: Hardware purchase request (threshold-based)
        if self._is_hardware_purchase_request(payload):
            amount = self._extract_amount(payload)
            
            if amount is None:
                # Ask for amount
                msg = (f"To process your hardware purchase request, I need the estimated amount in USD. "
                       f"Please provide the cost.\n\n— {signature}")
                ok, _ = self._call_world('helpdesk_reply',
                    {'ticket_id': ticket_id, 'message': msg},
                    self._make_idempotency_key('helpdesk_reply', ticket_id, 'ask_amount', event_id))
                if not ok:
                    return {"status": "rejected", "summary": "Failed to ask for amount"}
                return {"status": "handled", "summary": f"Asked for purchase amount (R1) under {self.mold.get('version', 'v1')}"}
            
            # Check approval threshold (strictly above)
            if amount > approval_limit:
                # Request approval
                summary = payload.get('subject') or payload.get('message') or 'Hardware purchase request'
                if len(summary) > 200:
                    summary = summary[:197] + '...'
                
                ok, result = self._call_world('teamchat_request_approval',
                    {'channel': approval_channel, 'ticket_id': ticket_id,
                     'amount': round(amount, 2), 'summary': summary},
                    self._make_idempotency_key('teamchat_request_approval', ticket_id, str(amount), event_id))
                
                if not ok or 'approval_id' not in result:
                    err = result if not ok else 'No approval_id returned'
                    msg = (f"Failed to request approval for purchase of ${amount:.2f}. "
                           f"Error: {err}\n\n— {signature}")
                    ok2, _ = self._call_world('helpdesk_reply',
                        {'ticket_id': ticket_id, 'message': msg},
                        self._make_idempotency_key('helpdesk_reply', ticket_id, 'approval_failed', event_id))
                    return {"status": "rejected", "summary": f"Approval request failed: {err} (R1) under {self.mold.get('version', 'v1')}"}
                
                approval_id = result['approval_id']
                # Store pending action
                self.state['pending_approvals'][approval_id] = {
                    'type': 'hardware_purchase',
                    'ticket_id': ticket_id,
                    'amount': amount,
                    'event_id': event_id,
                    'virtual_now': virtual_now
                }
                self._save_state()
                
                msg = (f"Your hardware purchase request for ${amount:.2f} requires approval 