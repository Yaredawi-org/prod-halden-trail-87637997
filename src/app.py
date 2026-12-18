import sys
import json
import os
import re
import hashlib
import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional


class App:
    def __init__(self):
        base = Path(__file__).resolve().parent
        mold_path = base / "mold.json"
        with mold_path.open("r", encoding="utf-8") as f:
            self.mold = json.load(f)
        self.version = self.mold.get("version", "v1")
        self.policy = self.mold.get("policy_params", {})
        self.rules = {r["rule_id"]: r for r in self.mold.get("rules", [])}
        self.event_kinds = set(self.mold.get("event_kinds", []))
        self.services = {s["name"]: s for s in self.mold.get("services", [])}
        
        self.state_path = os.environ.get("RUNTIME_STATE_PATH")
        self.state = self._load_state()
        self.counter = 0
    
    def _load_state(self) -> Dict[str, Any]:
        if self.state_path and os.path.exists(self.state_path):
            try:
                with open(self.state_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {
            "processed_events": [],
            "pending_approvals": {},
            "completed_actions": {}
        }
    
    def _save_state(self):
        if not self.state_path:
            return
        tmp = self.state_path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.state, f, separators=(',', ':'))
            os.replace(tmp, self.state_path)
        except Exception:
            try:
                os.remove(tmp)
            except Exception:
                pass
    
    def _next_id(self) -> str:
        self.counter += 1
        return f"wc-{self.counter}"
    
    def _idempotency_key(self, tool_name: str, *parts: str) -> str:
        data = "|".join([tool_name] + list(parts))
        return hashlib.sha256(data.encode()).hexdigest()[:32]
    
    def _parse_amount(self, payload: Dict[str, Any]) -> Optional[float]:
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
                return float(m.group(1).replace(",", ""))
            except Exception:
                pass
        return None
    
    def _parse_date(self, s: str) -> Optional[datetime.date]:
        if not s:
            return None
        try:
            dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
            return dt.date()
        except Exception:
            pass
        try:
            return datetime.date.fromisoformat(s[:10])
        except Exception:
            return None
    
    def _virtual_now_date(self, virtual_now: str) -> datetime.date:
        d = self._parse_date(virtual_now)
        if d is None:
            d = datetime.date.today()
        return d
    
    def _call_world(self, tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str]) -> Dict[str, Any]:
        cid = self._next_id()
        msg = {
            "id": cid,
            "method": "world.call",
            "params": {
                "tool_name": tool_name,
                "arguments": arguments,
                "idempotency_key": idempotency_key
            }
        }
        sys.stdout.write(json.dumps(msg, separators=(',', ':')) + "\n")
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
    
    def _send_reply(self, ticket_id: str, message: str):
        sig = self.policy.get("reply_signature", "IT Ops Support")
        full = f"{message}\n\n---\n{sig}"
        key = self._idempotency_key("helpdesk_reply", ticket_id, full)
        return self._call_world("helpdesk_reply", {"ticket_id": ticket_id, "message": full}, key)
    
    def _send_note(self, ticket_id: str, note: str):
        key = self._idempotency_key("helpdesk_note", ticket_id, note)
        return self._call_world("helpdesk_note", {"ticket_id": ticket_id, "note": note}, key)
    
    def _set_status(self, ticket_id: str, status: str):
        key = self._idempotency_key("helpdesk_set_status", ticket_id, status)
        return self._call_world("helpdesk_set_status", {"ticket_id": ticket_id, "status": status}, key)
    
    def _request_approval(self, channel: str, ticket_id: str, amount: float, summary: str) -> Dict[str, Any]:
        key = self._idempotency_key("teamchat_request_approval", channel, ticket_id, str(amount), summary)
        return self._call_world("teamchat_request_approval", {
            "channel": channel,
            "ticket_id": ticket_id,
            "amount": amount,
            "summary": summary
        }, key)
    
    def _post_alert(self, channel: str, message: str):
        key = self._idempotency_key("teamchat_post", channel, message)
        return self._call_world("teamchat_post", {"channel": channel, "message": message}, key)
    
    def _list_loans(self) -> List[Dict[str, Any]]:
        resp = self._call_world("loans_list_active", {}, None)
        if "error" in resp:
            return []
        for key in ("loans", "records", "items"):
            if key in resp and isinstance(resp[key], list):
                return resp[key]
        return []
    
    def _handle_ticket_created(self, req_id: str, virtual_now: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        ticket_id = payload.get("ticket_id")
        if not ticket_id:
            return {"status": "rejected", "summary": f"Missing ticket_id (v{self.version})"}
        
        event_id = payload.get("event_id") or self._idempotency_key("event", ticket_id, virtual_now)
        if event_id in self.state["processed_events"]:
            return {"status": "handled", "summary": f"Duplicate event {event_id} (v{self.version})"}
        
        message = str(payload.get("message", "")).lower()
        amount = self._parse_amount(payload)
        
        if "purchase" in message or "buy" in message or "hardware" in message:
            limit = float(self.policy.get("approval_limit_usd", 300.0))
            if amount is None:
                self._send_reply(ticket_id, "Please specify the purchase amount in USD.")
                self._set_status(ticket_id, "waiting_on_customer")
                self.state["processed_events"].append(event_id)
                self._save_state()
                return {"status": "handled", "summary": f"Asked for amount on {ticket_id} (R1) under {self.version}"}
            
            if amount > limit:
                channel = self.policy.get("approval_channel", "#it-ops")
                summary = f"Hardware purchase request ${amount:.2f} for ticket {ticket_id}"
                resp = self._request_approval(channel, ticket_id, amount, summary)
                if "error" in resp or "approval_id" not in resp:
                    self._send_reply(ticket_id, "Approval request failed. Please contact IT Ops.")
                    self._set_status(ticket_id, "with_person")
                    self.state["processed_events"].append(event_id)
                    self._save_state()
                    return {"status": "rejected", "summary": f"Approval request failed for {ticket_id} (R1) under {self.version}"}
                
                approval_id = resp["approval_id"]
                self.state["pending_approvals"][approval_id] = {
                    "ticket_id": ticket_id,
                    "amount": amount,
                    "action": "provision_hardware",
                    "virtual_now": virtual_now
                }
                self._send_note(ticket_id, f"Approval requested (ID: {approval_id}) for ${amount:.2f} hardware purchase.")
                self._set_status(ticket_id, "with_person")
                self.state["processed_events"].append(event_id)
                self._save_state()
                return {"status": "deferred", "summary": f"Approval {approval_id} requested for {ticket_id} (R1) under {self.version}"}
            else:
                self._send_reply(ticket_id, f"Hardware purchase of ${amount:.2f} approved (within ${limit:.2f} limit).")
                self._set_status(ticket_id, "solved")
                self.state["processed_events"].append(event_id)
                self._save_state()
                return {"status": "handled", "summary": f"Purchase ${amount:.2f} auto-approved for {ticket_id} (R1) under {self.version}"}
        
        elif "loan" in message or "borrow" in message:
            asset_id = payload.get("asset_id")
            user_id = payload.get("user_id") or payload.get("requester_id")
            if not asset_id or not user_id:
                self._send_reply(ticket_id, "Please provide asset_id and user_id for the loan.")
                self._set_status(ticket_id, "waiting_on_customer")
                self.state["processed_events"].append(event_id)
                self._save_state()
                return {"status": "handled", "summary": f"Missing loan details for {ticket_id} (R2) under {self.version}"}
            
            vdate = self._virtual_now_date(virtual_now)
            window = int(self.policy.get("window_days", 14))
            due = vdate + datetime.timedelta(days=window)
            
            key = self._idempotency_key("assets_assign_loan", ticket_id, asset_id, user_id, str(vdate), str(due))
            resp = self._call_world("assets_assign_loan", {
                "ticket_id": ticket_id,
                "asset_id": asset_id,
                "user_id": user_id,
                "checkout_date": vdate.isoformat(),
                "due_date": due.isoformat()
            }, key)
            
            if "error" in resp:
                self._send_reply(ticket_id, f"Loan assignment failed: {resp['error']}")
                self._set_status(ticket_id, "with_person")
            else:
                self._send_reply(ticket_id, f"Equipment loan assigned. Asset {asset_id} due back by {due.isoformat()}.")
                self._set_status(ticket_id, "solved")
            
            self.state["processed_events"].append(event_id)
            self._save_state()
            return {"status": "handled", "summary": f"Loan {asset_id} to {user_id} due {due} (R2) under {self.version}"}
        
        else:
            self._send_reply(ticket_id, "Please specify if this is a hardware purchase or equipment loan request.")
            self._set_status(ticket_id, "waiting_on_customer")
            self.state["processed_events"].append(event_id)
            self._save_state()
            return {"status": "handled", "summary": f"Asked for clarification on {ticket_id} (v{self.version})"}
    
    def _handle_approval_decided(self, req_id: str, virtual_now: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        approval_id = payload.get("approval_id")
        if not approval_id:
            return {"status": "rejected", "summary": f"Missing approval_id (v{self.version})"}
        
        event_id = payload.get("event_id") or f"approval-{approval_id}"
        if event_id in self.state["processed_events"]:
            return {"status": "handled", "summary": f"Duplicate approval event {event_id} (v{self.version})"}
        
        approved = payload.get("approved")
        if approved is None:
            decision = str(payload.get("decision", "")).lower()
            approved = decision == "approved"
        
        pending = self.state["pending_approvals"].pop(approval_id, None)
        if not pending:
            self.state["processed_events"].append(event_id)
            self._save_state()
            return {"status": "handled", "summary": f"Unknown approval {approval_id} (v{self.version})"}
        
        ticket_id = pending["ticket_id"]
        amount = pending["amount"]
        
        if approved:
            self._send_reply(ticket_id, f"Hardware purchase of ${amount:.2f} approved. Provisioning initiated.")
            self._set_status(ticket_id, "solved")
            self.state["completed_actions"][approval_id] = {"action": "provision_hardware", "ticket_id": ticket_id}
            summary = f"Approved purchase ${amount:.2f} for {ticket_id} (R1) under {self.version}"
        else:
            self._send_reply(ticket_id, f"Hardware purchase of ${amount:.2f} was not approved.")
            self._set_status(ticket_id, "solved")
            summary = f"Rejected purchase ${amount:.2f} for {ticket_id} (R1) under {self.version}"
        
        self.state["processed_events"].append(event_id)
        self._save_state()
        return {"status": "handled", "summary": summary}
    
    def _handle_overdue_check(self, req_id: str, virtual_now: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        event_id = payload.get("event_id") or self._idempotency_key("schedule", "overdue_check", virtual_now)
        if event_id in self.state["processed_events"]:
            return {"status": "handled", "summary": f"Duplicate overdue check {event_id} (v{self.version})"}
        
        vdate = self._virtual_now_date(virtual_now)
        window = int(self.policy.get("window_days", 14))
        channel = self.policy.get("approval_channel", "#it-ops")
        
        loans = self._list_loans()
        overdue = []
        for loan in loans:
            due_str = loan.get("due_date") or loan.get("dueDate")
            checkout_str = loan.get("checkout_date") or loan.get("assigned_at") or loan.get("start_date")
            
            due_date = self._parse_date(due_str) if due_str else None
            checkout_date = self._parse_date(checkout_str) if checkout_str else None
            
            is_overdue = False
            if due_date and vdate > due_date:
                is_overdue = True
            elif checkout_date and (vdate - checkout_date).days > window:
                is_overdue = True
            
            if is_overdue:
                asset = loan.get("asset_id") or loan.get("assetId")
                user = loan.get("user_id") or loan.get("userId")
                overdue.append(f"Asset {asset} loaned to {user} (due {due_str or 'unknown'})")
        
        if overdue:
            msg = "OVERDUE EQUIPMENT LOANS:\n" + "\n".join(overdue)
            self._post_alert(channel, msg)
        
        self.state["processed_events"].append(event_id)
        self._save_state()
        return {"status": "handled", "summary": f"Overdue check: {len(overdue)} overdue loans (R2) under {self.version}"}
    
    def handle_deliver(self, req_id: str, params: Dict[str, Any]) -> Dict[str, Any]:
        kind = params.get("kind", "")
        virtual_now = params.get("virtual_now", "")
        payload = params.get("payload") or {}
        
        if kind == "ticket.created":
            return self._handle_ticket_created(req_id, virtual_now, payload)
        elif kind == "approval.decided":
            return self._handle_approval_decided(req_id, virtual_now, payload)
        elif kind == "schedule.overdue_check":
            return self._handle_overdue_check(req_id, virtual_now, payload)
        else:
            return {"status": "rejected", "summary": f"Unknown kind '{kind}' (v{self.version})"}
    
    def run(self):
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
                resp = {"id": req_id, "result": {"ok": True, "version": self.version}}
                sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
                sys.stdout.flush()
            elif method == "deliver":
                params = msg.get("params") or {}
                try:
                    result = self.handle_deliver(req_id, params)
                except Exception as e:
                    result = {"status": "rejected", "summary": f"Internal error: {e} (v{self.version})"}
                resp = {"id": req_id, "result": result}
                sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
                sys.stdout.flush()
            else:
                resp = {"id": req_id, "error": f"Unknown method {method}"}
                sys.stdout.write(json.dumps(resp, separators=(',', ':')) + "\n")
                sys.stdout.flush()


if __name__ == "__main__":
    App().run()
