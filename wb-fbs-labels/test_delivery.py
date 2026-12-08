"""Integration tests use a local server with synthetic WB responses, never live orders."""
import base64
import copy
import hashlib
import http.client
import json
from pathlib import Path
import tempfile
import unittest

from download_export import DeliveryError, Downloader, KINDS, check_pdf
from test_app import AUTH, WBTOK, Base, FakeTransport, pdf_bytes, png


class DeliveryTests(Base):
    def bridge(self, method, path, token, data=None):
        self.http_calls.append((method, path))
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            h = {"Authorization": "Bearer " + token}
            if data is not None:
                h["Content-Type"] = "application/json"
            c.request(method, path, body=data, headers=h)
            r = c.getresponse()
            body = r.read()
            if r.status >= 400:
                raise DeliveryError("service_http_" + str(r.status))
            return r.status, {k.lower(): v for k, v in r.getheaders()}, body
        finally:
            c.close()

    def setup_export(self, qr=True):
        bc = (200, json.dumps({"barcode": "WB-GI-1",
              "file": base64.b64encode(png(580, 400)).decode()}).encode()) if qr else (409, b"{}")
        transport = FakeTransport([1, 2], barcode=bc)
        transport.pngs = {i: png(580, 400, (i, 0, 0)) for i in [1, 2]}
        self.start(transport)
        self.http_calls = []
        self.client = Downloader(AUTH, self.bridge)
        return self.client.prepare(supply_id="WB-GI-1")

    def test_real_http_transfer_to_separate_local_pdfs(self):
        receipt = self.setup_export()
        with tempfile.TemporaryDirectory() as out:
            result = self.client.receive(receipt, out)
            self.assertEqual([f["pages"] for f in result["files"]], [2, 1])
            self.assertEqual({Path(f["path"]).suffix for f in result["files"]}, {".pdf"})
            self.assertEqual(result["warnings"], ["native_product_pdf_missing"])
            for f in result["files"]:
                b = Path(f["path"]).read_bytes()
                self.assertEqual(hashlib.sha256(b).hexdigest(), f["sha256"])
                self.assertEqual(check_pdf(b, f["pages"]), f["pages"])
            rendered = json.dumps(result)
            for secret in [AUTH, WBTOK] + [t["secret"] for t in receipt["transfers"]]:
                self.assertNotIn(secret, rendered)
            self.assertNotEqual(result["status"], "complete")
        self.assertEqual(len([x for x in self.http_calls if x[1].startswith("/api/transfer/")]), 2)

    def test_receipt_mode_needs_only_one_use_secret_not_service_key(self):
        receipt = self.setup_export()
        receiver = Downloader(request=self.bridge)
        with tempfile.TemporaryDirectory() as out:
            self.assertEqual(len(receiver.receive(receipt, out)["files"]), 2)

    def test_reusing_verified_local_files_does_not_consume_transfers_again(self):
        receipt = self.setup_export()
        with tempfile.TemporaryDirectory() as out:
            one = self.client.receive(receipt, out)
            self.http_calls.clear()
            two = self.client.receive(receipt, out)
            self.assertEqual(one, two)
            self.assertEqual(self.http_calls, [])

    def test_handoff_is_one_use_for_a_new_destination(self):
        receipt = self.setup_export()
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            self.client.receive(receipt, first)
            with self.assertRaisesRegex(DeliveryError, "service_http_404"):
                self.client.receive(receipt, second)

    def test_missing_qr_remains_missing_without_making_one_up(self):
        receipt = self.setup_export(qr=False)
        with tempfile.TemporaryDirectory() as out:
            result = self.client.receive(receipt, out)
            self.assertEqual(len(result["files"]), 1)
            self.assertIn("supply_qr_missing_check_dispatch_status", result["warnings"])

    def test_product_pdf_is_separate_and_mapping_stays_unverified(self):
        original = self.setup_export()
        eid = original["export"]["export_id"]
        status, _ = self.req("POST", "/api/exports/" + eid + "/product-labels",
                             pdf_bytes(2), ctype="application/pdf")
        self.assertEqual(status, 200)
        receipt = self.client.prepare(export_id=eid)
        with tempfile.TemporaryDirectory() as out:
            result = self.client.receive(receipt, out)
            self.assertEqual(len(result["files"]), 3)
            self.assertIn("product_label_to_order_mapping_requires_review", result["warnings"])
            product = next(f for f in result["files"] if f["kind"] == "product_pdf")
            self.assertEqual(Path(product["path"]).read_bytes(), pdf_bytes(2))

    def test_partial_sticker_set_fails_before_creating_a_transfer(self):
        receipt = self.setup_export()
        receipt["export"]["components"]["stickers"]["status"] = "partial"
        self.http_calls.clear()
        with tempfile.TemporaryDirectory() as out, self.assertRaisesRegex(DeliveryError, "stickers_incomplete"):
            self.client.receive(receipt, out)
        self.assertEqual(self.http_calls, [])

    def test_untrusted_transfer_path_and_duplicate_orders_rejected_without_network(self):
        original = self.setup_export()
        for mutate in [
            lambda r: r["transfers"][0].update(path="https://other.example/file"),
            lambda r: r["export"].update(order_ids=[1, 1]),
            lambda r: r["transfers"].append(copy.deepcopy(r["transfers"][0])),
        ]:
            r = copy.deepcopy(original)
            mutate(r)
            self.http_calls.clear()
            with tempfile.TemporaryDirectory() as out, self.assertRaises(DeliveryError):
                self.client.receive(r, out)
            self.assertEqual(self.http_calls, [])

    def test_corrupt_download_is_not_saved(self):
        receipt = self.setup_export()
        def corrupt(method, path, token, data=None):
            status, headers, body = self.bridge(method, path, token, data)
            return status, headers, body + b"changed"
        with tempfile.TemporaryDirectory() as out:
            with self.assertRaisesRegex(DeliveryError, "download_hash_or_length_mismatch"):
                Downloader(request=corrupt).receive(receipt, out)
            self.assertEqual(list(Path(out).iterdir()), [])

    def test_correct_hash_does_not_excuse_wrong_page_size(self):
        receipt = self.setup_export()
        bad = pdf_bytes(2, 210, 297)
        t = receipt["transfers"][0]
        t.update(sha256=hashlib.sha256(bad).hexdigest(), bytes=len(bad))
        receipt["export"]["files"][KINDS["derived_pdf"][0]] = {"sha256": t["sha256"], "bytes": len(bad)}
        def wrong_size(method, path, token, data=None):
            return 200, {"content-type": "application/pdf", "x-content-sha256": t["sha256"]}, bad
        with tempfile.TemporaryDirectory() as out:
            with self.assertRaisesRegex(DeliveryError, "pdf_wrong_page_size"):
                Downloader(request=wrong_size).receive(receipt, out)
            self.assertEqual(list(Path(out).iterdir()), [])

    def test_existing_different_file_and_broken_symlink_are_not_overwritten(self):
        receipt = self.setup_export()
        with tempfile.TemporaryDirectory() as out:
            dest = Path(out) / "WB-GI-1_shipments_58x40.pdf"
            dest.write_bytes(b"existing")
            self.http_calls.clear()
            with self.assertRaisesRegex(DeliveryError, "destination_conflict"):
                self.client.receive(receipt, out)
            self.assertEqual(dest.read_bytes(), b"existing")
            dest.unlink()
            dest.symlink_to(Path(out) / "missing")
            with self.assertRaisesRegex(DeliveryError, "destination_conflict"):
                self.client.receive(receipt, out)
            self.assertTrue(dest.is_symlink())
            self.assertEqual(self.http_calls, [])

    def test_missing_service_key_cannot_be_replaced_by_wb_token_implicitly(self):
        self.http_calls = []
        with self.assertRaisesRegex(DeliveryError, "service_key_required"):
            Downloader(request=lambda *a: self.fail("must not call network")).prepare(supply_id="WB-GI-1")


if __name__ == "__main__":
    unittest.main()
