"""Staged FBS fulfillment: preview -> confirmed execute (create/reuse supply, add orders) -> confirmed dispatch.

Safety properties
- Writes need WB_WRITE_ENABLED=true AND a stored, unexpired plan AND the exact confirm phrase.
- Preview never writes. Execute never dispatches. Dispatch is a separate, explicit, irreversible call.
- Idempotency key = supply name `wbfbs-<plan_id>` where plan_id hashes (warehouse, sorted order ids).
  Supplies are always looked up by that name before creating, so a repeat or a timeout never makes a second supply.
- A write whose outcome is unknown is never retried blindly: state is re-read from WB and reported.
- Only supplies this service created (name prefix + stored plan) can be dispatched. No cancel/delete/stock/price calls exist.
"""
import hashlib
import json
import os
import re
import tempfile
import threading
from datetime import datetime, timedelta, timezone

from exporter import ExportError
from wb_client import MAX_ORDERS_PER_STICKER_CALL, WBError

PREFIX = "wbfbs-"
PLAN_RE = re.compile(r"^[0-9a-f]{16}$")
SUPPLY_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_PLAN_ORDERS = 300
PLAN_TTL = timedelta(hours=1)


def _atomic(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


class Fulfillment:
    def __init__(self, wb, data_dir, write_enabled=False, now=None):
        self.wb, self.write_enabled = wb, write_enabled
        self.dir = os.path.join(data_dir, "plans")
        os.makedirs(self.dir, exist_ok=True)
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()

    # ---- storage ----------------------------------------------------------
    def _plan_path(self, plan_id, suffix=".json"):
        if not PLAN_RE.match(plan_id or ""):
            raise ExportError("invalid_plan_id", 400)
        return os.path.join(self.dir, plan_id + suffix)

    def load_plan(self, plan_id):
        try:
            with open(self._plan_path(plan_id)) as f:
                return json.load(f)
        except FileNotFoundError:
            raise ExportError("plan_not_found", 404)

    def get(self, plan_id):
        out = {"plan": self.load_plan(plan_id)}
        try:
            with open(self._plan_path(plan_id, ".result.json")) as f:
                out["result"] = json.load(f)
        except FileNotFoundError:
            pass
        return out

    def _result(self, plan_id, **kw):
        res = {"plan_id": plan_id, "updated_at": self._now().isoformat(timespec="seconds"), **kw}
        _atomic(self._plan_path(plan_id, ".result.json"), res)
        return res

    # ---- helpers --------------------------------------------------------------
    def _supplies_named(self, name):
        return [s for s in self.wb.list_supplies() if s["name"] == name]

    def _gate(self):
        if not self.write_enabled:
            raise ExportError("writes_disabled", 403, {"hint": "set WB_WRITE_ENABLED=true on the service to allow WB writes"})

    # ---- preview (read-only) -------------------------------------------------
    def preview(self, warehouse_id=None, order_ids=None):
        new = self.wb.get_new_orders()
        whs = {w["id"]: w["name"] for w in self.wb.get_warehouses()}
        by_wh = {}
        for o in new:
            by_wh.setdefault(o["warehouseId"], []).append(o)
        if warehouse_id is None:
            return {"status": "select_warehouse", "write_enabled": self.write_enabled,
                    "warehouses": [{"id": w, "name": whs.get(w), "new_orders": len(v)} for w, v in sorted(by_wh.items(), key=str)]}
        if isinstance(warehouse_id, bool) or not isinstance(warehouse_id, int):
            raise ExportError("invalid_warehouse_id", 400)
        pool = {o["id"]: o for o in by_wh.get(warehouse_id, [])}
        if order_ids is not None:
            if (not isinstance(order_ids, list) or not order_ids or len(set(order_ids)) != len(order_ids)
                    or not all(isinstance(i, int) and not isinstance(i, bool) for i in order_ids)):
                raise ExportError("invalid_order_ids", 400)
            ids = sorted(order_ids)
            missing = [i for i in ids if i not in pool]
            existing_ok = []
            if missing:  # may already sit in our own supply from an earlier partial run; checked below
                existing_ok = missing
        else:
            ids = sorted(pool)
            existing_ok = []
        if not ids:
            return {"status": "nothing_to_do", "write_enabled": self.write_enabled, "warehouse_id": warehouse_id,
                    "new_orders": 0}
        if len(ids) > MAX_PLAN_ORDERS:
            raise ExportError("too_many_orders_for_one_plan", 422, {"limit": MAX_PLAN_ORDERS, "count": len(ids)})
        groups = {}
        for i in ids:
            o = pool.get(i)
            if o:
                groups.setdefault((o["cargoType"], o["crossBorderType"], o["isB2b"]), []).append(i)
        if order_ids is None and len(groups) > 1:
            return {"status": "select_group", "write_enabled": self.write_enabled, "warehouse_id": warehouse_id,
                    "note": "A WB supply holds orders with identical cargoType/crossBorderType/isB2b. Choose order_ids from one group.",
                    "groups": [{"cargoType": k[0], "crossBorderType": k[1], "isB2b": k[2], "count": len(v), "order_ids": sorted(v)}
                               for k, v in groups.items()]}
        plan_id = hashlib.sha256(json.dumps([warehouse_id, ids]).encode()).hexdigest()[:16]
        name = PREFIX + plan_id
        blockers, existing, already = [], None, []
        found = self._supplies_named(name)
        if len(found) > 1:
            blockers.append("duplicate_supplies_with_plan_name")
        elif found:
            existing = found[0]
            if existing["done"]:
                blockers.append("supply_already_dispatched")
            members = set(self.wb.get_order_ids(existing["id"]))
            already = sorted(members & set(ids))
            if members - set(ids):
                blockers.append("supply_has_orders_outside_plan")
        gone = [i for i in ids if i not in pool and i not in already]
        if gone:
            blockers.append("orders_not_new_and_not_in_plan_supply")
        if len(groups) > 1:
            blockers.append("mixed_order_attributes")
        to_add = [i for i in ids if i not in already]
        plan = {
            "plan_id": plan_id, "created_at": self._now().isoformat(timespec="seconds"),
            "expires_at": (self._now() + PLAN_TTL).isoformat(timespec="seconds"),
            "warehouse_id": warehouse_id, "warehouse_name": whs.get(warehouse_id),
            "order_ids": ids, "order_count": len(ids), "supply_name": name,
            "existing_supply": existing, "already_in_supply": already, "to_add": to_add,
            "steps": (["create_supply"] if not existing else []) + ([f"add_orders x{-(-len(to_add) // MAX_ORDERS_PER_STICKER_CALL)}"] if to_add else []),
            "will_dispatch": False, "blockers": blockers,
            "status": "blocked" if blockers else "ready",
            "write_enabled": self.write_enabled,
            "can_execute": self.write_enabled and not blockers,
            "confirm_phrase": f"EXECUTE {plan_id}",
            "note": "Preview changed nothing. Execute assembles an open supply only; dispatch is a separate explicit call.",
        }
        if not blockers:
            _atomic(self._plan_path(plan_id), plan)
        return plan

    # ---- execute (writes) ----------------------------------------------------------
    def execute(self, plan_id, confirm):
        self._gate()
        plan = self.load_plan(plan_id)
        if self._now() > datetime.fromisoformat(plan["expires_at"]):
            raise ExportError("plan_expired", 410, {"hint": "run preview again"})
        if confirm != plan["confirm_phrase"]:
            raise ExportError("confirmation_required", 400, {"confirm_phrase": plan["confirm_phrase"]})
        ids, name = plan["order_ids"], plan["supply_name"]
        if not self._lock.acquire(blocking=False):
            raise ExportError("another_execution_in_progress", 409)
        try:
            log = []
            found = self._supplies_named(name)
            if len(found) > 1:
                return self._result(plan_id, status="blocked", reason="duplicate_supplies_with_plan_name", log=log)
            if found:
                sid = found[0]["id"]
                if found[0]["done"]:
                    return self._result(plan_id, status="blocked", reason="supply_already_dispatched", supply_id=sid, log=log)
                log.append("reused_existing_supply")
            else:
                try:
                    sid = self.wb.create_supply(name)
                    log.append("created_supply")
                except WBError as e:
                    if e.code != "wb_write_outcome_unknown":
                        return self._result(plan_id, status="failed", reason=e.code, log=log)
                    found = self._supplies_named(name)  # reconcile: did the timed-out create land?
                    if len(found) != 1:
                        return self._result(plan_id, status="unknown_create_outcome", log=log + ["create_not_found_after_timeout"],
                                            hint="nothing was found; re-run execute with the same plan (idempotent)")
                    sid = found[0]["id"]
                    log.append("create_timed_out_but_supply_exists")
            members = set(self.wb.get_order_ids(sid))
            if members - set(ids):
                return self._result(plan_id, status="blocked", reason="supply_has_orders_outside_plan", supply_id=sid, log=log)
            to_add = [i for i in ids if i not in members]
            if to_add:
                new_now = {o["id"] for o in self.wb.get_new_orders()}
                gone = [i for i in to_add if i not in new_now]
                if gone:
                    return self._result(plan_id, status="blocked", reason="orders_no_longer_new", order_ids=gone, supply_id=sid, log=log)
            for i in range(0, len(to_add), MAX_ORDERS_PER_STICKER_CALL):
                chunk = to_add[i:i + MAX_ORDERS_PER_STICKER_CALL]
                try:
                    self.wb.add_orders(sid, chunk)
                    log.append(f"added {len(chunk)}")
                except WBError as e:
                    log.append(f"add_failed:{e.code}")
                    break  # reconcile below; never continue blindly
            members = set(self.wb.get_order_ids(sid))  # authoritative membership
            missing = [i for i in ids if i not in members]
            if missing:
                return self._result(plan_id, status="partial", supply_id=sid, in_supply=len(members & set(ids)),
                                    missing_order_ids=missing, log=log,
                                    hint="re-run execute with the same plan to add the remainder")
            return self._result(plan_id, status="assembled", supply_id=sid, in_supply=len(ids), dispatched=False, log=log,
                                next="dispatch only on explicit request: POST /api/fulfillment/dispatch")
        finally:
            self._lock.release()

    # ---- dispatch (irreversible, explicit) -------------------------------------
    def dispatch(self, supply_id, confirm, expected_order_count):
        self._gate()
        if not isinstance(supply_id, str) or not SUPPLY_RE.match(supply_id):
            raise ExportError("invalid_supply_id", 400)
        if confirm != f"DISPATCH {supply_id}":
            raise ExportError("confirmation_required", 400, {"confirm_phrase": f"DISPATCH {supply_id}"})
        if isinstance(expected_order_count, bool) or not isinstance(expected_order_count, int):
            raise ExportError("expected_order_count_required", 400)
        sup = next((s for s in self.wb.list_supplies() if s["id"] == supply_id), None)
        if sup is None:
            raise ExportError("supply_not_found", 404)
        if not (sup["name"] or "").startswith(PREFIX) or not PLAN_RE.match(sup["name"][len(PREFIX):]):
            raise ExportError("supply_not_created_by_this_service", 403)
        plan = self.load_plan(sup["name"][len(PREFIX):])
        if sup["done"]:
            raise ExportError("supply_already_dispatched", 409)
        if not self._lock.acquire(blocking=False):
            raise ExportError("another_execution_in_progress", 409)
        try:
            members = set(self.wb.get_order_ids(supply_id))
            if members != set(plan["order_ids"]) or len(members) != expected_order_count:
                raise ExportError("membership_differs_from_plan", 409,
                                  {"in_supply": len(members), "planned": plan["order_count"], "expected": expected_order_count})
            try:
                self.wb.deliver(supply_id)
                outcome = "dispatched"
            except WBError as e:
                if e.code != "wb_write_outcome_unknown":
                    return self._result(plan["plan_id"], status="dispatch_failed", reason=e.code, supply_id=supply_id)
                again = next((s for s in self.wb.list_supplies() if s["id"] == supply_id), None)
                outcome = "dispatched" if again and again["done"] else "unknown_outcome"
            res = self._result(plan["plan_id"], status=outcome, supply_id=supply_id, order_count=len(members),
                               next="POST /api/exports {supply_id} then transfer; the supply QR is available after dispatch"
                               if outcome == "dispatched" else "re-check the supply in WB before retrying; do not repeat blindly")
            return res
        finally:
            self._lock.release()
