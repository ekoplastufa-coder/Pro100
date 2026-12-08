"""Download WB export PDFs using existing HTTPS transfers; never mutate WB orders.

Use --receipt - for a short-lived UI handoff on stdin, or --supply-id/--export-id
with WB_EXPORT_AUTH_TOKEN in the executor's secret environment, not a CLI argument.
The configured service is the only network destination. Secrets are never printed.
"""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import urllib.error
import urllib.request

from pypdf import PdfReader

BASE = "https://wb-fbs-labels-production.up.railway.app"
MAX_BYTES = 25 * 1024 * 1024
MAX_RECEIPT = 2 * 1024 * 1024
SUPPLY = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
EXPORT = re.compile(r"^[A-Za-z0-9_-]{1,64}-\d{8}T\d{6}Z-[0-9a-f]{8}$")
TRANSFER = re.compile(r"^/api/transfer/[A-Za-z0-9_-]{8,32}$")
SECRET = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
SHA = re.compile(r"^[0-9a-f]{64}$")
KINDS = {
    "derived_pdf": ("derived/DERIVED_from_api_png_58x40_stickers.pdf", "shipments"),
    "supply_qr_pdf": ("derived/DERIVED_supply_qr_58x40.pdf", "supply_QR"),
    "product_pdf": ("product_labels/UPLOADED_UNVERIFIED_product_labels.pdf", "product_barcodes"),
}


class DeliveryError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def network(method, path, token, data=None):
    headers = {"Authorization": "Bearer " + token, "Accept": "application/json, application/pdf"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(BASE + path, method=method, data=data, headers=headers)
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=45) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as e:
        raise DeliveryError("service_http_" + str(e.code)) from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise DeliveryError("service_unreachable") from None


def check_pdf(data, expected_pages):
    if not data.startswith(b"%PDF-"):
        raise DeliveryError("not_a_pdf")
    try:
        doc = PdfReader(io.BytesIO(data))
        if doc.is_encrypted or len(doc.pages) != expected_pages:
            raise DeliveryError("pdf_page_count_or_encryption")
        for p in doc.pages:
            unit = float(p.get("/UserUnit", 1) or 1)
            rotate = int(p.get("/Rotate", 0) or 0)
            if rotate % 90:
                raise DeliveryError("pdf_rotation")
            for box in (p.mediabox, p.cropbox):
                w, h = float(box.width) * unit * 25.4 / 72, float(box.height) * unit * 25.4 / 72
                if (rotate // 90) % 2:
                    w, h = h, w
                if abs(w - 58) > .1 or abs(h - 40) > .1:
                    raise DeliveryError("pdf_wrong_page_size")
        return len(doc.pages)
    except DeliveryError:
        raise
    except Exception:
        raise DeliveryError("pdf_unreadable") from None


def manifest_info(m):
    try:
        sid, eid, ids, files = m["supply_id"], m["export_id"], m["order_ids"], m["files"]
        if not isinstance(sid, str) or not SUPPLY.fullmatch(sid):
            raise ValueError
        if not isinstance(eid, str) or not EXPORT.fullmatch(eid) or not eid.startswith(sid + "-"):
            raise ValueError
        if (not isinstance(ids, list) or not 1 <= len(ids) <= 1000
                or not all(isinstance(i, int) and not isinstance(i, bool) and i > 0 for i in ids)
                or len(set(ids)) != len(ids) or not isinstance(files, dict)):
            raise ValueError
        stickers = m["components"]["stickers"]
        if stickers["status"] != "ok":
            raise DeliveryError("stickers_incomplete")
        if stickers["expected"] != len(ids) or stickers["received"] != len(ids):
            raise DeliveryError("sticker_count_mismatch")
        available = {}
        for kind, (relative, _) in KINDS.items():
            if relative in files:
                f = files[relative]
                if (not isinstance(f["sha256"], str) or not SHA.fullmatch(f["sha256"])
                        or type(f["bytes"]) is not int or not 0 < f["bytes"] <= MAX_BYTES):
                    raise ValueError
                available[kind] = f
        if "derived_pdf" not in available:
            raise DeliveryError("shipment_pdf_missing")
        return sid, eid, ids, available
    except DeliveryError:
        raise
    except (KeyError, TypeError, ValueError, AttributeError):
        raise DeliveryError("invalid_export_manifest") from None


class Downloader:
    def __init__(self, token="", request=network):
        self.token, self.request = token, request

    def api(self, method, path, obj=None):
        if len(self.token) < 16:
            raise DeliveryError("service_key_required_use_WB_EXPORT_AUTH_TOKEN_not_WB_API_TOKEN")
        raw = json.dumps(obj).encode() if obj is not None else None
        status, headers, data = self.request(method, path, self.token, raw)
        if status not in (200, 201) or len(data) > MAX_BYTES:
            raise DeliveryError("service_response_invalid")
        try:
            return json.loads(data)
        except (ValueError, TypeError):
            raise DeliveryError("service_json_invalid") from None

    def prepare(self, supply_id=None, export_id=None):
        if supply_id is not None:
            if not isinstance(supply_id, str) or not SUPPLY.fullmatch(supply_id):
                raise DeliveryError("invalid_supply_id")
            m = self.api("POST", "/api/exports", {"supply_id": supply_id, "make_pdf": True})
        else:
            if not isinstance(export_id, str) or not EXPORT.fullmatch(export_id):
                raise DeliveryError("invalid_export_id")
            m = self.api("GET", "/api/exports/" + export_id)
        sid, eid, _, available = manifest_info(m)
        if (supply_id is not None and sid != supply_id) or (export_id is not None and eid != export_id):
            raise DeliveryError("export_identity_mismatch")
        transfers = []
        for kind in available:
            t = self.api("POST", "/api/exports/" + eid + "/transfer", {"file": kind, "ttl_seconds": 300})
            transfers.append({"kind": kind, **t})
        return {"version": 1, "export": m, "transfers": transfers}

    def receive(self, receipt, output_dir):
        try:
            if receipt["version"] != 1:
                raise ValueError
            sid, eid, ids, available = manifest_info(receipt["export"])
            transfers = receipt["transfers"]
            if not isinstance(transfers, list) or len(transfers) != len(available):
                raise ValueError
            by_kind, paths = {}, set()
            for t in transfers:
                kind, path, secret = t["kind"], t["path"], t["secret"]
                if (kind not in available or kind in by_kind or not isinstance(path, str)
                        or not TRANSFER.fullmatch(path) or path in paths
                        or not isinstance(secret, str) or not SECRET.fullmatch(secret)
                        or t["sha256"] != available[kind]["sha256"]
                        or type(t["bytes"]) is not int or t["bytes"] != available[kind]["bytes"]):
                    raise ValueError
                paths.add(path)
                by_kind[kind] = t
            if set(by_kind) != set(available):
                raise ValueError
        except DeliveryError:
            raise
        except (KeyError, TypeError, ValueError, AttributeError):
            raise DeliveryError("invalid_handoff_receipt") from None

        output_dir = Path(output_dir)
        output_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        result = {"status": "downloaded_for_review", "supply_id": sid, "export_id": eid,
                  "order_ids": ids, "files": [], "warnings": []}
        if "supply_qr_pdf" not in available:
            result["warnings"].append("supply_qr_missing_check_dispatch_status")
        if "product_pdf" not in available:
            result["warnings"].append("native_product_pdf_missing")
        else:
            result["warnings"].append("product_label_to_order_mapping_requires_review")

        for kind, t in by_kind.items():
            dest = output_dir / (sid + "_" + KINDS[kind][1] + "_58x40.pdf")
            expected_pages = 1 if kind == "supply_qr_pdf" else len(ids)
            if dest.exists() or dest.is_symlink():
                if dest.is_symlink() or not dest.is_file() or dest.stat().st_size > MAX_BYTES:
                    raise DeliveryError("destination_conflict")
                data = dest.read_bytes()
                if len(data) != t["bytes"] or hashlib.sha256(data).hexdigest() != t["sha256"]:
                    raise DeliveryError("destination_conflict")
            else:
                status, headers, data = self.request("GET", t["path"], t["secret"])
                if status != 200 or headers.get("content-type", "").split(";")[0] != "application/pdf":
                    raise DeliveryError("pdf_download_failed")
                if len(data) != t["bytes"] or hashlib.sha256(data).hexdigest() != t["sha256"]:
                    raise DeliveryError("download_hash_or_length_mismatch")
                if headers.get("x-content-sha256") != t["sha256"]:
                    raise DeliveryError("download_header_hash_mismatch")
            pages = check_pdf(data, expected_pages)
            if not dest.exists():
                fd, tmp = tempfile.mkstemp(prefix=".wb-pdf-", dir=output_dir)
                try:
                    with os.fdopen(fd, "wb") as f:
                        f.write(data)
                        f.flush()
                        os.fsync(f.fileno())
                    os.link(tmp, dest)  # refuses to overwrite a concurrent destination
                except FileExistsError:
                    raise DeliveryError("destination_conflict") from None
                finally:
                    os.unlink(tmp)
            result["files"].append({"kind": kind, "path": str(dest.resolve()), "pages": pages,
                                    "page_size_mm": [58, 40], "sha256": t["sha256"], "bytes": len(data),
                                    "provenance": ("operator_uploaded_unverified" if kind == "product_pdf"
                                                   else "pdf_wrapper_of_original_wb_api_png")})
        return result


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--supply-id")
    source.add_argument("--export-id")
    source.add_argument("--receipt", help="JSON handoff file, or - to read from stdin")
    p.add_argument("--out", required=True, help="directory for validated PDFs")
    args = p.parse_args(argv)
    try:
        client = Downloader(os.environ.get("WB_EXPORT_AUTH_TOKEN", ""))
        if args.receipt:
            if args.receipt == "-":
                raw = sys.stdin.buffer.read(MAX_RECEIPT + 1)
            else:
                with open(args.receipt, "rb") as f:
                    raw = f.read(MAX_RECEIPT + 1)
            if len(raw) > MAX_RECEIPT:
                raise DeliveryError("receipt_too_large")
            try:
                receipt = json.loads(raw)
            except ValueError:
                raise DeliveryError("invalid_handoff_receipt") from None
        else:
            receipt = client.prepare(args.supply_id, args.export_id)
        print(json.dumps(client.receive(receipt, args.out), ensure_ascii=False))
        return 0
    except (DeliveryError, OSError) as e:
        code = str(e) if isinstance(e, DeliveryError) else "local_file_error"
        print(json.dumps({"status": "failed", "error": code}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
