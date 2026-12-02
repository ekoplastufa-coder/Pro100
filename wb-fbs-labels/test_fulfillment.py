import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone

from app import Config, build_server
from fulfillment import Fulfillment, PREFIX
from exporter import ExportError
from test_app import Base, AUTH, WBTOK
from wb_client import WBClient, WBError, WRITE_OPS


class StatefulWB:
    """In-memory fake of the documented WB endpoints. Failure injection via attributes."""
    def __init__(self, new_orders=(11, 12, 13), warehouse=1175026):
        self.new = {i: {"id": i, "warehouseId": warehouse, "cargoType": 1, "crossBorderType": 0, "isB2b": False,
                        "createdAt": "2026-12-02T00:00:00Z", "article": "A%d" % i,
                        "address": {"fullAddress": "SECRET STREET"}, "comment": "SECRET"} for i in new_orders}
        self.supplies, self.members, self.calls, self.seq = {}, {}, [], 0
        self.create_mode = "ok"      # ok | timeout_applied | timeout_lost | 400
        self.add_fail_on_chunk = None  # chunk index that fails with a 5xx after applying nothing
        self.deliver_mode = "ok"     # ok | timeout_applied | timeout_lost
        self.add_chunks = 0

    def __call__(self, method, url, headers, body, timeout):
        path = url.split("wildberries.ru")[1]
        self.calls.append((method, path))
        j = json.dumps
        if method == "GET" and path == "/api/v3/orders/new":
            return 200, {}, j({"orders": list(self.new.values())}).encode()
        if method == "GET" and path == "/api/v3/warehouses":
            return 200, {}, j([{"id": 1175026, "name": "Mywarehouse1175026 Ufa2"}]).encode()
        if method == "GET" and path.startswith("/api/v3/supplies?"):
            return 200, {}, j({"next": 0, "supplies": list(self.supplies.values())}).encode()
        if method == "GET" and path.endswith("/order-ids"):
            sid = path.split("/")[-2]
            return 200, {}, j({"orderIds": sorted(self.members.get(sid, []))}).encode()
        if method == "POST" and path == "/api/v3/supplies":
            name = json.loads(body)["name"]
            if self.create_mode == "400":
                return 400, {}, b"{}"
            if self.create_mode == "timeout_lost":
                return 0, {}, b""
            self.seq += 1
            sid = "WB-GI-%d" % (100 + self.seq)
            self.supplies[sid] = {"id": sid, "name": name, "done": False, "createdAt": "x"}
            self.members[sid] = set()
            if self.create_mode == "timeout_applied":
                return 0, {}, b""
            return 201, {}, j({"id": sid}).encode()
        if method == "PATCH" and path.endswith("/orders"):
            sid = path.split("/")[-2]
            ids = json.loads(body)["orders"]
            self.add_chunks += 1
            if self.add_fail_on_chunk == self.add_chunks - 1:
                return 503, {}, b""
            self.members[sid] |= set(ids)
            for i in ids:
                self.new.pop(i, None)
            return 204, {}, b""
        if method == "PATCH" and path.endswith("/deliver"):
            sid = path.split("/")[-2]
            if self.deliver_mode == "timeout_lost":
                return 0, {}, b""
            self.supplies[sid]["done"] = True
            if self.deliver_mode == "timeout_applied":
                return 0, {}, b""
            return 204, {}, b""
        return 404, {}, b""

    def writes(self):
        return [c for c in self.calls if c[0] in ("POST", "PATCH")]


def make(wb, write=True, now=None):
    d = tempfile.TemporaryDirectory()
    return d, Fulfillment(WBClient(WBTOK, wb, sleep=lambda s: None, allow_writes=write), d.name, write, now)


class ClientWriteTests(unittest.TestCase):
    def test_write_allow_list_is_exactly_three_and_default_off(self):
        self.assertEqual(sorted((m, ) for m, _ in WRITE_OPS), [("PATCH",), ("PATCH",), ("POST",)])
        wb = StatefulWB()
        c = WBClient(WBTOK, wb, sleep=lambda s: None)  # writes off by default
        for fn in (lambda: c.create_supply("x"), lambda: c.add_orders("WB-GI-1", [1]), lambda: c.deliver("WB-GI-1")):
            with self.assertRaises(WBError) as e:
                fn()
            self.assertEqual(e.exception.code, "operation_not_allowed")
        self.assertEqual(wb.calls, [])

    def test_forbidden_operations_never_pass_even_with_writes_on(self):
        wb = StatefulWB()
        c = WBClient(WBTOK, wb, sleep=lambda s: None, allow_writes=True)
        for m, p in [("DELETE", "/api/v3/supplies/WB-GI-1"), ("PATCH", "/api/v3/orders/5/cancel"),
                     ("PUT", "/api/v3/stocks/1"), ("POST", "/api/v2/stocks/1"), ("POST", "/api/v2/list/goods/prices"),
                     ("PATCH", "/api/v3/supplies/WB-GI-1/orders/5"), ("GET", "/api/v3/supplies/../x"),
                     ("PATCH", "/api/v3/supplies/a/b/deliver")]:
            with self.assertRaises(WBError) as e:
                c._request(m, p)
            self.assertEqual(e.exception.code, "operation_not_allowed", (m, p))
        self.assertEqual(wb.calls, [])

    def test_write_not_retried_on_5xx_or_timeout(self):
        wb = StatefulWB()
        wb.create_mode = "timeout_lost"
        c = WBClient(WBTOK, wb, sleep=lambda s: None, allow_writes=True)
        with self.assertRaises(WBError) as e:
            c.create_supply("n")
        self.assertEqual(e.exception.code, "wb_write_outcome_unknown")
        self.assertEqual(len(wb.writes()), 1)

    def test_new_orders_drop_pii(self):
        c = WBClient(WBTOK, StatefulWB(), sleep=lambda s: None)
        out = json.dumps(c.get_new_orders())
        self.assertNotIn("SECRET", out)
        self.assertNotIn("address", out)


class FulfillmentTests(unittest.TestCase):
    def test_preview_lists_warehouses_and_makes_no_writes(self):
        wb = StatefulWB()
        d, f = make(wb)
        self.addCleanup(d.cleanup)
        r = f.preview()
        self.assertEqual(r["status"], "select_warehouse")
        self.assertEqual(r["warehouses"], [{"id": 1175026, "name": "Mywarehouse1175026 Ufa2", "new_orders": 3}])
        p = f.preview(1175026)
        self.assertEqual((p["status"], p["order_count"], p["steps"][0]), ("ready", 3, "create_supply"))
        self.assertEqual(p["confirm_phrase"], "EXECUTE " + p["plan_id"])
        self.assertEqual(wb.writes(), [])
        self.assertNotIn("SECRET", json.dumps(p))

    def test_preview_groups_mixed_attributes(self):
        wb = StatefulWB()
        wb.new[12]["isB2b"] = True
        d, f = make(wb)
        self.addCleanup(d.cleanup)
        r = f.preview(1175026)
        self.assertEqual(r["status"], "select_group")
        self.assertEqual(sorted(len(g["order_ids"]) for g in r["groups"]), [1, 2])
        self.assertEqual(f.preview(1175026, [11, 13])["status"], "ready")

    def test_execute_requires_write_flag_confirm_and_unexpired_plan(self):
        wb = StatefulWB()
        d, f = make(wb, write=False)
        self.addCleanup(d.cleanup)
        pid = f.preview(1175026)["plan_id"]
        with self.assertRaises(ExportError) as e:
            f.execute(pid, "EXECUTE " + pid)
        self.assertEqual((e.exception.code, e.exception.http), ("writes_disabled", 403))
        t = [datetime(2026, 1, 1, tzinfo=timezone.utc)]
        d2, f2 = make(wb, now=lambda: t[0])
        self.addCleanup(d2.cleanup)
        pid = f2.preview(1175026)["plan_id"]
        for bad in (None, "yes", "EXECUTE 0000000000000000", "execute " + pid):
            with self.assertRaises(ExportError) as e:
                f2.execute(pid, bad)
            self.assertEqual(e.exception.code, "confirmation_required")
        self.assertEqual(wb.writes(), [])
        t[0] += timedelta(hours=2)
        with self.assertRaises(ExportError) as e:
            f2.execute(pid, "EXECUTE " + pid)
        self.assertEqual((e.exception.code, e.exception.http), ("plan_expired", 410))
        self.assertEqual(wb.writes(), [])

    def test_execute_assembles_and_is_idempotent_and_never_dispatches(self):
        wb = StatefulWB()
        d, f = make(wb)
        self.addCleanup(d.cleanup)
        pid = f.preview(1175026)["plan_id"]
        r = f.execute(pid, "EXECUTE " + pid)
        self.assertEqual((r["status"], r["in_supply"], r["dispatched"]), ("assembled", 3, False))
        self.assertEqual(len(wb.supplies), 1)
        self.assertFalse(any(c[1].endswith("/deliver") for c in wb.calls))
        before = len(wb.writes())
        r2 = f.execute(pid, "EXECUTE " + pid)  # replay: no second supply, no extra writes
        self.assertEqual(r2["status"], "assembled")
        self.assertEqual(len(wb.supplies), 1)
        self.assertEqual(len(wb.writes()), before)
        self.assertEqual(next(iter(wb.supplies.values()))["name"], PREFIX + pid)
        # preview after assembly sees the existing supply and nothing new
        self.assertEqual(f.preview(1175026)["status"], "nothing_to_do")

    def test_create_timeout_reconciles_by_name_without_duplicate(self):
        wb = StatefulWB()
        wb.create_mode = "timeout_applied"
        d, f = make(wb)
        self.addCleanup(d.cleanup)
        pid = f.preview(1175026)["plan_id"]
        r = f.execute(pid, "EXECUTE " + pid)
        self.assertEqual(r["status"], "assembled")
        self.assertIn("create_timed_out_but_supply_exists", r["log"])
        self.assertEqual(len(wb.supplies), 1)
        self.assertEqual(len([c for c in wb.calls if c == ("POST", "/api/v3/supplies")]), 1)

    def test_create_timeout_lost_reports_unknown_then_rerun_is_safe(self):
        wb = StatefulWB()
        wb.create_mode = "timeout_lost"
        d, f = make(wb)
        self.addCleanup(d.cleanup)
        pid = f.preview(1175026)["plan_id"]
        self.assertEqual(f.execute(pid, "EXECUTE " + pid)["status"], "unknown_create_outcome")
        self.assertEqual(wb.supplies, {})
        wb.create_mode = "ok"
        self.assertEqual(f.execute(pid, "EXECUTE " + pid)["status"], "assembled")
        self.assertEqual(len(wb.supplies), 1)

    def test_partial_add_is_reconciled_and_resumable(self):
        wb = StatefulWB(new_orders=range(1, 151))
        wb.add_fail_on_chunk = 1  # second chunk of 100 fails
        d, f = make(wb)
        self.addCleanup(d.cleanup)
        pid = f.preview(1175026)["plan_id"]
        r = f.execute(pid, "EXECUTE " + pid)
        self.assertEqual((r["status"], r["in_supply"], len(r["missing_order_ids"])), ("partial", 100, 50))
        wb.add_fail_on_chunk = None
        r = f.execute(pid, "EXECUTE " + pid)
        self.assertEqual((r["status"], r["in_supply"]), ("assembled", 150))
        self.assertEqual(len(wb.supplies), 1)

    def test_orders_no_longer_new_blocks_before_adding(self):
        wb = StatefulWB()
        d, f = make(wb)
        self.addCleanup(d.cleanup)
        pid = f.preview(1175026)["plan_id"]
        del wb.new[12]
        r = f.execute(pid, "EXECUTE " + pid)
        self.assertEqual((r["status"], r["reason"], r["order_ids"]), ("blocked", "orders_no_longer_new", [12]))
        self.assertFalse(any(c[1].endswith("/orders") and c[0] == "PATCH" for c in wb.calls))

    def test_foreign_orders_in_plan_supply_block(self):
        wb = StatefulWB()
        d, f = make(wb)
        self.addCleanup(d.cleanup)
        pid = f.preview(1175026)["plan_id"]
        wb.supplies["WB-GI-9"] = {"id": "WB-GI-9", "name": PREFIX + pid, "done": False}
        wb.members["WB-GI-9"] = {999}
        r = f.execute(pid, "EXECUTE " + pid)
        self.assertEqual((r["status"], r["reason"]), ("blocked", "supply_has_orders_outside_plan"))
        self.assertFalse(any(c[0] == "PATCH" for c in wb.calls))

    def _assembled(self, wb):
        d, f = make(wb)
        self.addCleanup(d.cleanup)
        pid = f.preview(1175026)["plan_id"]
        return f, f.execute(pid, "EXECUTE " + pid)["supply_id"]

    def test_dispatch_requires_confirm_count_and_ours(self):
        wb = StatefulWB()
        f, sid = self._assembled(wb)
        for conf, cnt, code in ((None, 3, "confirmation_required"), ("DISPATCH other", 3, "confirmation_required"),
                                ("DISPATCH " + sid, None, "expected_order_count_required"),
                                ("DISPATCH " + sid, 2, "membership_differs_from_plan")):
            with self.assertRaises(ExportError) as e:
                f.dispatch(sid, conf, cnt)
            self.assertEqual(e.exception.code, code)
        self.assertFalse(any(c[1].endswith("/deliver") for c in wb.calls))
        wb.supplies["WB-GI-77"] = {"id": "WB-GI-77", "name": "someone-elses", "done": False}
        with self.assertRaises(ExportError) as e:
            f.dispatch("WB-GI-77", "DISPATCH WB-GI-77", 0)
        self.assertEqual(e.exception.code, "supply_not_created_by_this_service")
        r = f.dispatch(sid, "DISPATCH " + sid, 3)
        self.assertEqual(r["status"], "dispatched")
        with self.assertRaises(ExportError) as e:
            f.dispatch(sid, "DISPATCH " + sid, 3)
        self.assertEqual(e.exception.code, "supply_already_dispatched")

    def test_dispatch_membership_drift_is_refused(self):
        wb = StatefulWB()
        f, sid = self._assembled(wb)
        wb.members[sid].add(555)
        with self.assertRaises(ExportError) as e:
            f.dispatch(sid, "DISPATCH " + sid, 4)
        self.assertEqual(e.exception.code, "membership_differs_from_plan")

    def test_dispatch_ambiguous_timeout_is_reconciled_not_retried(self):
        for mode, want in (("timeout_applied", "dispatched"), ("timeout_lost", "unknown_outcome")):
            wb = StatefulWB()
            f, sid = self._assembled(wb)
            wb.deliver_mode = mode
            r = f.dispatch(sid, "DISPATCH " + sid, 3)
            self.assertEqual(r["status"], want)
            self.assertEqual(len([c for c in wb.calls if c[1].endswith("/deliver")]), 1)


class FulfillmentHttpTests(Base):
    def start_wb(self, write):
        self.wb = StatefulWB()
        self.start(self.wb, **({"WB_WRITE_ENABLED": "true"} if write else {}))
        # Base.start builds a read-only client; rebuild the server with the right flag
        self.srv.shutdown(); self.srv.server_close()
        cfg = Config({"EXPORT_AUTH_TOKEN": AUTH, "WB_API_TOKEN": WBTOK, "DATA_DIR": self.tmp.name, "PORT": "0",
                      **({"WB_WRITE_ENABLED": "true"} if write else {})})
        self.srv = build_server(cfg, WBClient(WBTOK, self.wb, sleep=lambda s: None, allow_writes=cfg.write_enabled),
                                host="127.0.0.1")
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.srv.shutdown(), self.srv.server_close()))

    def test_routes_require_auth(self):
        self.start_wb(True)
        for m, p in (("POST", "/api/fulfillment/preview"), ("POST", "/api/fulfillment/execute"),
                     ("POST", "/api/fulfillment/dispatch"), ("GET", "/api/fulfillment/plans/" + "a" * 16)):
            for a in (None, "wrong-token-000000000000"):
                s, _ = self.req(m, p, {} if m == "POST" else None, auth=a)
                self.assertIn(s, (401, 403), (m, p, a))
        self.assertEqual(self.wb.calls, [])

    def test_http_flow_and_health_flag(self):
        self.start_wb(True)
        s, d = self.req("GET", "/health", auth=None)
        self.assertTrue(json.loads(d)["wb_writes_enabled"])
        s, d = self.req("POST", "/api/fulfillment/preview", {"warehouse_id": 1175026})
        p = json.loads(d)
        self.assertEqual((s, p["status"]), (200, "ready"))
        s, d = self.req("POST", "/api/fulfillment/execute", {"plan_id": p["plan_id"]})
        self.assertEqual((s, json.loads(d)["error"]), (400, "confirmation_required"))
        s, d = self.req("POST", "/api/fulfillment/execute", {"plan_id": p["plan_id"], "confirm": p["confirm_phrase"]})
        r = json.loads(d)
        self.assertEqual((s, r["status"]), (200, "assembled"))
        s, d = self.req("GET", "/api/fulfillment/plans/" + p["plan_id"])
        self.assertEqual(json.loads(d)["result"]["status"], "assembled")

    def test_writes_disabled_by_default_over_http(self):
        self.start_wb(False)
        s, d = self.req("POST", "/api/fulfillment/preview", {"warehouse_id": 1175026})
        p = json.loads(d)
        self.assertFalse(p["can_execute"])
        s, d = self.req("POST", "/api/fulfillment/execute", {"plan_id": p["plan_id"], "confirm": p["confirm_phrase"]})
        self.assertEqual(s, 403)
        self.assertEqual(self.wb.writes(), [])


if __name__ == "__main__":
    unittest.main()
