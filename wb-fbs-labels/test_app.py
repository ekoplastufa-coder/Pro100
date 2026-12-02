import base64
import hashlib
import http.client
import io
import json
import os
import struct
import tempfile
import threading
import unittest
import zipfile
import zlib

from pypdf import PdfReader, PdfWriter

import pngutil
from app import Config, build_server
from exporter import Exporter, ExportError
from transfer import TransferStore, TransferError
from wb_client import WBClient, WBError

AUTH = "export-token-0123456789"
WBTOK = "wb-secret-token-XYZ"


def png(w=58, h=40, color=(10, 20, 30), extra=b""):
    def chunk(t, b):
        return struct.pack(">I", len(b)) + t + b + struct.pack(">I", zlib.crc32(t + b) & 0xFFFFFFFF)
    raw = b"".join(b"\x00" + bytes(color) * w for _ in range(h)) + extra
    return (pngutil.PNG_SIG + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def pdf_bytes(pages, w_mm=58, h_mm=40):
    wr = PdfWriter()
    for _ in range(pages):
        wr.add_blank_page(w_mm * 72 / 25.4, h_mm * 72 / 25.4)
    b = io.BytesIO()
    wr.write(b)
    return b.getvalue()


class FakeTransport:
    def __init__(self, orders, supply_status=200, sticker_override=None, barcode=(409, b"{}")):
        self.orders, self.calls = orders, []
        self.supply_status, self.override, self.barcode = supply_status, sticker_override, barcode
        self.pngs = {o: png(color=(o % 250, 1, 2)) for o in orders}

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append((method, url, headers, body))
        assert url.startswith("https://marketplace-api.wildberries.ru/")
        if url.endswith("/order-ids"):
            return self.supply_status, {}, json.dumps({"orderIds": self.orders}).encode()
        if "/orders/stickers?" in url:
            ids = json.loads(body)["orders"]
            if self.override:
                return self.override(ids)
            items = [{"orderId": i, "file": base64.b64encode(self.pngs[i]).decode()} for i in ids]
            return 200, {}, json.dumps({"stickers": items}).encode()
        if "/barcode?" in url:
            return self.barcode[0], {}, self.barcode[1]
        return 404, {}, b""


class Base(unittest.TestCase):
    cfg_env = {}

    def start(self, transport, auth=AUTH, wb=WBTOK, **env):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = Config({"EXPORT_AUTH_TOKEN": auth, "WB_API_TOKEN": wb, "DATA_DIR": self.tmp.name,
                      "PORT": "0", **env})
        self.transport = transport
        self.srv = build_server(cfg, WBClient(wb, transport, sleep=lambda s: None), host="127.0.0.1")
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.srv.shutdown(), self.srv.server_close()))

    def req(self, method, path, body=None, auth=AUTH, ctype="application/json", headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = dict(headers or {})
        if auth is not None:
            h["Authorization"] = "Bearer " + auth
        if body is not None:
            if not isinstance(body, bytes):
                body = json.dumps(body).encode()
            h["Content-Type"] = ctype
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, data

    def export(self, supply="WB-GI-1", **kw):
        s, d = self.req("POST", "/api/exports", {"supply_id": supply, **kw})
        return s, json.loads(d)


class PngPdfTests(unittest.TestCase):
    def test_parse_ok_and_bad_crc(self):
        self.assertEqual(pngutil.parse_png(png(58, 40))["width"], 58)
        bad = bytearray(png())
        bad[-20] ^= 0xFF
        with self.assertRaises(pngutil.PngError):
            pngutil.parse_png(bytes(bad))
        with self.assertRaises(pngutil.PngError):
            pngutil.parse_png(b"GIF89a")

    def test_derived_pdf_58x40_pages_and_lossless_embed(self):
        imgs = [png(580, 400, (i, 0, 0)) for i in range(3)]
        pdf = pngutil.build_pdf_58x40(imgs)
        r = PdfReader(io.BytesIO(pdf))
        self.assertEqual(len(r.pages), 3)
        for p in r.pages:
            self.assertAlmostEqual(float(p.mediabox.width) * 25.4 / 72, 58, places=2)
            self.assertAlmostEqual(float(p.mediabox.height) * 25.4 / 72, 40, places=2)
        # the embedded image decodes to the identical pixels (no resampling)
        xo = r.pages[1]["/Resources"]["/XObject"]["/Im0"].get_object()
        self.assertEqual((xo["/Width"], xo["/Height"]), (580, 400))
        pix = xo.get_data()
        self.assertEqual(len(pix), 580 * 400 * 3)
        self.assertEqual(pix[:3], bytes((1, 0, 0)))
        self.assertIn(pngutil.parse_png(imgs[0])["idat"], pdf)

    def test_distorting_aspect_refused(self):
        with self.assertRaises(pngutil.PngError) as c:
            pngutil.build_pdf_58x40([png(100, 100)])
        self.assertEqual(str(c.exception), "aspect_mismatch")


class ClientTests(unittest.TestCase):
    def test_requests_are_exact_and_read_only(self):
        t = FakeTransport([1, 2], barcode=(200, json.dumps({"barcode": "x", "file": base64.b64encode(png()).decode()}).encode()))
        c = WBClient(WBTOK, t, sleep=lambda s: None)
        c.get_order_ids("WB-GI-1")
        c.post_stickers([1, 2])
        c.get_supply_barcode("WB-GI-1")
        m = [(x[0], x[1].split("wildberries.ru")[1]) for x in t.calls]
        self.assertEqual(m, [("GET", "/api/marketplace/v3/supplies/WB-GI-1/order-ids"),
                             ("POST", "/api/v3/orders/stickers?type=png&width=58&height=40"),
                             ("GET", "/api/v3/supplies/WB-GI-1/barcode?type=png")])
        self.assertEqual(json.loads(t.calls[1][3]), {"orders": [1, 2]})
        self.assertTrue(all(x[2]["Authorization"] == WBTOK for x in t.calls))

    def test_no_other_operation_allowed(self):
        c = WBClient(WBTOK, FakeTransport([]), sleep=lambda s: None)
        for m, p in [("DELETE", "/api/v3/supplies/X"), ("PATCH", "/api/v3/supplies/X/deliver"),
                     ("GET", "/api/v3/orders"), ("POST", "/api/v3/supplies")]:
            with self.assertRaises(WBError):
                c._request(m, p)

    def test_chunk_over_100_refused(self):
        with self.assertRaises(WBError):
            WBClient(WBTOK, FakeTransport([])).post_stickers(list(range(101)))

    def test_rate_limit_retry_is_bounded(self):
        calls, sleeps = [], []

        def tr(*a):
            calls.append(1)
            return 429, {"Retry-After": "999"}, b""
        c = WBClient(WBTOK, tr, sleep=sleeps.append)
        with self.assertRaises(WBError) as e:
            c.get_order_ids("S")
        self.assertEqual(e.exception.code, "wb_rate_limited")
        self.assertEqual(len(calls), 4)
        self.assertTrue(all(s <= 10 for s in sleeps))

    def test_retry_then_success_and_no_retry_on_401(self):
        seq = iter([(503, {}, b""), (200, {}, b'{"orderIds":[5]}')])
        self.assertEqual(WBClient(WBTOK, lambda *a: next(seq), sleep=lambda s: None).get_order_ids("S"), [5])
        n = []
        with self.assertRaises(WBError) as e:
            WBClient(WBTOK, lambda *a: (n.append(1), (401, {}, b"secret body"))[1]).get_order_ids("S")
        self.assertEqual((e.exception.code, len(n)), ("wb_unauthorized", 1))


class ServerTests(Base):
    def test_health_public_everything_else_protected(self):
        self.start(FakeTransport([1]))
        self.assertEqual(self.req("GET", "/health", auth=None)[0], 200)
        for m, p in [("GET", "/api/exports"), ("POST", "/api/exports"),
                     ("GET", "/api/exports/x-20260101T000000Z-aaaaaaaa/download.zip"),
                     ("POST", "/api/exports/x-20260101T000000Z-aaaaaaaa/product-labels")]:
            self.assertEqual(self.req(m, p, b"{}", auth=None)[0], 401, p)
            self.assertEqual(self.req(m, p, b"{}", auth="wrong-token-wrong-token")[0], 401, p)
        self.assertEqual(self.transport.calls, [])  # unauthenticated requests never reach WB

    def test_no_default_auth_when_unconfigured(self):
        self.start(FakeTransport([1]), auth="")
        self.assertEqual(self.req("GET", "/api/exports", auth="")[0], 503)
        self.assertEqual(self.req("GET", "/api/exports", auth=None)[0], 503)
        self.start(FakeTransport([1]), auth="short")
        self.assertEqual(self.req("GET", "/api/exports", auth="short")[0], 503)

    def test_wb_token_missing(self):
        self.start(FakeTransport([1]), wb="")
        s, d = self.export()
        self.assertEqual((s, d["error"]), (503, "wb_token_not_configured"))

    def test_export_exact_bytes_hashes_zip_and_incomplete_status(self):
        orders = list(range(1000, 1250))  # 250 -> 3 sticker calls
        t = FakeTransport(orders)
        self.start(t)
        s, m = self.export()
        self.assertEqual(s, 201)
        sticker_calls = [c for c in t.calls if "/stickers?" in c[1]]
        self.assertEqual([len(json.loads(c[3])["orders"]) for c in sticker_calls], [100, 100, 50])
        self.assertEqual(m["components"]["stickers"]["status"], "ok")
        self.assertEqual(m["components"]["supply_qr"]["status"], "unavailable_before_dispatch")
        self.assertEqual(m["components"]["product_labels"]["status"], "missing_native_product_labels")
        self.assertEqual(m["status"], "incomplete")
        key = "stickers/1007.png"
        self.assertEqual(m["files"][key]["sha256"], hashlib.sha256(t.pngs[1007]).hexdigest())
        self.assertNotIn("supply_qr.png", m["files"])
        with open(os.path.join(self.tmp.name, "exports", m["export_id"], key), "rb") as f:
            self.assertEqual(f.read(), t.pngs[1007])
        st, z = self.req("GET", f"/api/exports/{m['export_id']}/download.zip")
        self.assertEqual(st, 200)
        zf = zipfile.ZipFile(io.BytesIO(z))
        self.assertEqual(zf.read(key), t.pngs[1007])
        self.assertEqual(len([n for n in zf.namelist() if n.startswith("stickers/")]), 250)
        self.assertIn("SHA256SUMS.txt", zf.namelist())
        self.assertFalse(any(n.endswith(".pdf") for n in zf.namelist()))
        self.assertNotIn(WBTOK.encode(), z)

    def test_supply_qr_after_dispatch(self):
        qr = png(300, 300)
        t = FakeTransport([1], barcode=(200, json.dumps({"barcode": "WB-GI-1", "file": base64.b64encode(qr).decode()}).encode()))
        self.start(t)
        s, m = self.export()
        self.assertEqual(m["components"]["supply_qr"]["status"], "ok")
        _, z = self.req("GET", f"/api/exports/{m['export_id']}/download.zip")
        self.assertEqual(zipfile.ZipFile(io.BytesIO(z)).read("supply_qr.png"), qr)

    def test_missing_unexpected_and_invalid_stickers(self):
        def override(ids):
            items = [{"orderId": ids[0], "file": base64.b64encode(png()).decode()},
                     {"orderId": 999999, "file": base64.b64encode(png()).decode()},   # not requested
                     {"orderId": ids[1], "file": base64.b64encode(b"not a png").decode()}]
            return 200, {}, json.dumps({"stickers": items}).encode()
        self.start(FakeTransport([1, 2, 3], sticker_override=override))
        s, m = self.export()
        c = m["components"]["stickers"]
        self.assertEqual((c["status"], c["received"], c["expected"]), ("partial", 1, 3))
        self.assertEqual(c["missing_order_ids"], [2, 3])
        self.assertEqual(c["invalid_png_order_ids"], [2])
        self.assertEqual(c["unexpected_items_discarded"], 1)
        self.assertNotIn("stickers/999999.png", m["files"])
        self.assertEqual(m["status"], "incomplete")

    def test_derived_pdf_named_and_skipped_when_incomplete_or_distorting(self):
        self.start(FakeTransport([1, 2]))
        t = self.transport
        t.pngs = {1: png(580, 400), 2: png(580, 400, (9, 9, 9))}
        s, m = self.export(make_pdf=True)
        self.assertEqual(m["components"]["derived_pdf"]["status"], "ok")
        self.assertFalse(m["components"]["derived_pdf"]["is_original_wb_file"])
        name = [k for k in m["files"] if k.endswith(".pdf")][0]
        self.assertIn("DERIVED", name)
        _, z = self.req("GET", f"/api/exports/{m['export_id']}/download.zip")
        r = PdfReader(io.BytesIO(zipfile.ZipFile(io.BytesIO(z)).read(name)))
        self.assertEqual(len(r.pages), 2)
        t.pngs = {1: png(100, 100), 2: png(100, 100)}
        s, m = self.export(make_pdf=True)
        self.assertEqual(m["components"]["derived_pdf"], {"status": "skipped", "reason": "aspect_mismatch"})
        self.assertEqual(m["components"]["stickers"]["order_ids_with_unexpected_aspect_ratio"], [1, 2])
        self.assertFalse(any(k.endswith(".pdf") for k in m["files"]))

    def test_wb_errors_are_mapped_without_leaking(self):
        self.start(FakeTransport([1], supply_status=401))
        s, d = self.export()
        self.assertEqual((s, d["error"]), (502, "wb_unauthorized"))
        self.assertNotIn(WBTOK, json.dumps(d))
        self.start(FakeTransport([1], supply_status=404))
        self.assertEqual(self.export()[0], 404)
        self.start(FakeTransport([]))
        s, d = self.export()
        self.assertEqual((s, d["error"]), (422, "supply_has_no_orders"))
        self.start(FakeTransport([1], sticker_override=lambda ids: (500, {}, b"boom")))
        s, d = self.export()
        self.assertEqual(s, 502)

    def test_input_validation_no_ssrf_no_traversal(self):
        t = FakeTransport([1])
        self.start(t)
        for bad in ["../x", "a/b", "https://evil.example/x", "a b", "", "x" * 65, "WB?x=1", None, 5]:
            s, d = self.export(supply=bad)
            self.assertEqual((s, d["error"]), (400, "invalid_supply_id"), bad)
        self.assertEqual(t.calls, [])
        for p in ["/api/exports/../../etc/passwd", "/api/exports/..%2f..%2fetc",
                  "/api/exports/x-20260101T000000Z-aaaaaaaa", "/api/exports/%2e%2e/download.zip"]:
            self.assertIn(self.req("GET", p)[0], (404,), p)
        self.assertEqual(self.req("POST", "/api/exports/..%2f/product-labels", pdf_bytes(1), ctype="application/pdf")[0], 404)
        self.assertEqual(self.req("PUT", "/api/exports")[0], 405)

    def _export_id(self, orders=(1, 2, 3)):
        self.start(FakeTransport(list(orders)))
        return self.export()[1]["export_id"]

    def test_product_pdf_import_validation(self):
        eid = self._export_id()
        up = lambda b: self.req("POST", f"/api/exports/{eid}/product-labels", b, ctype="application/pdf")
        self.assertEqual(up(b"hello")[0], 415)
        self.assertEqual(up(pdf_bytes(2, 210, 297))[0], 422)       # A4 refused
        self.assertEqual(up(pdf_bytes(1, 40, 58))[0], 422)         # wrong orientation
        self.assertEqual(up(pdf_bytes(1, 58, 40) + b"/JavaScript")[0], 422)
        self.assertEqual(up(b"%PDF-1.4 garbage")[0], 422)
        s, d = up(pdf_bytes(1, 210, 297)); self.assertEqual(json.loads(d)["error"], "pdf_wrong_page_size")
        self.assertEqual(self.req("GET", f"/api/exports/{eid}")[0], 200)
        m = json.loads(self.req("GET", f"/api/exports/{eid}")[1])
        self.assertEqual(m["components"]["product_labels"]["status"], "missing_native_product_labels")

    def test_product_pdf_import_success_is_unverified(self):
        eid = self._export_id()
        good = pdf_bytes(5)  # 5 pages vs 3 orders: accepted, flagged, not "verified"
        s, d = self.req("POST", f"/api/exports/{eid}/product-labels", good, ctype="application/pdf")
        self.assertEqual(s, 200)
        pl = json.loads(d)["components"]["product_labels"]
        self.assertEqual(pl["status"], "uploaded_unverified_mapping")
        self.assertIs(pl["mapping_verified"], False)
        self.assertIs(pl["page_count_equals_order_count"], False)
        self.assertEqual(pl["page_count"], 5)
        self.assertIn("claimed", pl["provenance"])
        m = json.loads(d)
        self.assertEqual(m["status"], "ready_for_review")
        _, z = self.req("GET", f"/api/exports/{eid}/download.zip")
        zf = zipfile.ZipFile(io.BytesIO(z))
        name = "product_labels/UPLOADED_UNVERIFIED_product_labels.pdf"
        self.assertEqual(zf.read(name), good)
        self.assertEqual(m["files"][name]["sha256"], hashlib.sha256(good).hexdigest())

    def test_upload_size_limit_and_content_length(self):
        eid = self._export_id()
        # server-side limit is honoured before the body is read
        self.start(FakeTransport([1]), MAX_UPLOAD_BYTES="1000")
        eid = self.export()[1]["export_id"]
        s, _ = self.req("POST", f"/api/exports/{eid}/product-labels", pdf_bytes(40), ctype="application/pdf")
        self.assertEqual(s, 413)
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.putrequest("POST", f"/api/exports/{eid}/product-labels")
        c.putheader("Authorization", "Bearer " + AUTH)
        c.putheader("Transfer-Encoding", "chunked")
        c.endheaders()
        self.assertEqual(c.getresponse().status, 411)


class TransferTests(Base):
    def setUp_export(self, qr=True):
        bc = (200, json.dumps({"barcode": "x", "file": base64.b64encode(png(580, 400)).decode()}).encode()) if qr else (409, b"{}")
        t = FakeTransport([1, 2], barcode=bc)
        t.pngs = {1: png(580, 400), 2: png(580, 400, (9, 9, 9))}
        self.start(t)
        s, m = self.export(make_pdf=True)
        return m

    def mk(self, eid, which="derived_pdf", **kw):
        return self.req("POST", f"/api/exports/{eid}/transfer", {"file": which, **kw})

    def test_creating_a_transfer_requires_export_auth(self):
        m = self.setUp_export()
        self.assertEqual(self.mk(m["export_id"])[0], 201)
        self.assertEqual(self.req("POST", f"/api/exports/{m['export_id']}/transfer", {"file": "zip"}, auth=None)[0], 401)

    def test_one_use_secret_in_header_exact_bytes_then_gone(self):
        m = self.setUp_export()
        name = "derived/DERIVED_from_api_png_58x40_stickers.pdf"
        s, d = self.mk(m["export_id"])
        t = json.loads(d)
        self.assertEqual((s, t["single_use"]), (201, True))
        self.assertNotIn(t["secret"], t["path"])
        self.assertEqual(t["sha256"], m["files"][name]["sha256"])
        # the export token is NOT what redeems it; a wrong or missing secret is refused
        self.assertEqual(self.req("GET", t["path"], auth=AUTH)[0], 401)
        self.assertEqual(self.req("GET", t["path"], auth=None)[0], 401)
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", t["path"], headers={"Authorization": "Bearer " + t["secret"]})
        r = c.getresponse()
        data = r.read()
        self.assertEqual(r.status, 200)
        self.assertEqual(r.getheader("X-Content-SHA256"), t["sha256"])
        self.assertEqual(hashlib.sha256(data).hexdigest(), t["sha256"])
        self.assertEqual(len(PdfReader(io.BytesIO(data)).pages), 2)
        self.assertEqual(self.req("GET", t["path"], auth=t["secret"])[0], 404)   # consumed

    def test_wrong_secret_three_times_burns_transfer(self):
        m = self.setUp_export()
        t = json.loads(self.mk(m["export_id"])[1])
        for _ in range(3):
            self.assertEqual(self.req("GET", t["path"], auth="nope")[0], 401)
        self.assertEqual(self.req("GET", t["path"], auth=t["secret"])[0], 404)

    def test_zip_qr_pdf_and_missing_file(self):
        m = self.setUp_export()
        t = json.loads(self.mk(m["export_id"], "zip")[1])
        s, z = self.req("GET", t["path"], auth=t["secret"])
        self.assertEqual(s, 200)
        self.assertIn("derived/DERIVED_supply_qr_58x40.pdf", zipfile.ZipFile(io.BytesIO(z)).namelist())
        t = json.loads(self.mk(m["export_id"], "supply_qr_pdf")[1])
        s, q = self.req("GET", t["path"], auth=t["secret"])
        self.assertEqual(len(PdfReader(io.BytesIO(q)).pages), 1)
        self.assertEqual(self.mk(m["export_id"], "product_pdf")[0], 404)          # nothing uploaded
        self.assertEqual(self.mk(m["export_id"], "../../etc/passwd")[0], 404)
        self.assertEqual(self.req("POST", f"/api/exports/{m['export_id']}/transfer", b"junk")[0], 400)

    def test_no_qr_pdf_without_qr(self):
        m = self.setUp_export(qr=False)
        self.assertEqual(self.mk(m["export_id"], "supply_qr_pdf")[0], 404)

    def test_transfer_expiry_and_limits(self):
        now = [1000.0]
        st = TransferStore(clock=lambda: now[0])
        t = st.create(lambda: b"abc", "a.pdf", "application/pdf", hashlib.sha256(b"abc").hexdigest(), 3, ttl=60)
        now[0] += 61
        with self.assertRaises(TransferError) as e:
            st.redeem(t["transfer_id"], t["secret"])
        self.assertEqual(e.exception.http, 404)
        self.assertEqual(st.create(lambda: b"", "a", "x", "0", 0, ttl=99999)["expires_in_seconds"], 900)
        for _ in range(19):
            st.create(lambda: b"", "a", "x", "0", 0)
        with self.assertRaises(TransferError):
            st.create(lambda: b"", "a", "x", "0", 0)

    def test_file_tampered_after_export_is_not_served(self):
        m = self.setUp_export()
        t = json.loads(self.mk(m["export_id"])[1])
        p = os.path.join(self.tmp.name, "exports", m["export_id"], "derived", "DERIVED_from_api_png_58x40_stickers.pdf")
        with open(p, "ab") as f:
            f.write(b"x")
        self.assertEqual(self.req("GET", t["path"], auth=t["secret"])[0], 500)


class ExporterUnit(unittest.TestCase):
    def test_export_id_regex_blocks_traversal(self):
        with tempfile.TemporaryDirectory() as d:
            e = Exporter(d, None)
            for bad in ["../x", "a/../../b", "", None, "x-20260101T000000Z-zzzzzzzz"]:
                with self.assertRaises(ExportError):
                    e.manifest(bad)


if __name__ == "__main__":
    unittest.main()
