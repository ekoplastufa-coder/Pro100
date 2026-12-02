"""Export orchestration, storage layout, manifest, product-PDF import and ZIP packaging."""
import base64
import binascii
import hashlib
import io
import json
import os
import re
import secrets
import tempfile
import threading
import zipfile
from datetime import datetime, timezone

import pngutil
from wb_client import MAX_ORDERS_PER_STICKER_CALL, WBError

SUPPLY_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
EXPORT_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}-\d{8}T\d{6}Z-[0-9a-f]{8}$")
MAX_ORDERS = int(os.environ.get("MAX_ORDERS_PER_EXPORT", "1000"))
MAX_PDF_PAGES = 2000
PDF_TOL_MM = 0.6
DERIVED_PDF_NAME = "derived/DERIVED_from_api_png_58x40_stickers.pdf"
QR_PDF_NAME = "derived/DERIVED_supply_qr_58x40.pdf"
PRODUCT_PDF_NAME = "product_labels/UPLOADED_UNVERIFIED_product_labels.pdf"
NO_NATIVE = "missing_native_product_labels"


class ExportError(Exception):
    def __init__(self, code, http=400, detail=None):
        super().__init__(code)
        self.code, self.http, self.detail = code, http, detail


def sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _atomic_write(path, data: bytes):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def validate_label_pdf(data: bytes) -> dict:
    """Validate an operator-supplied PDF. Proves page geometry only, never provenance or mapping."""
    from pypdf import PdfReader
    if not data.startswith(b"%PDF-"):
        raise ExportError("not_a_pdf", 415)
    lowered = data.lower()
    for bad in (b"/javascript", b"/js", b"/launch", b"/openaction", b"/embeddedfile", b"/richmedia"):
        if bad in lowered:
            raise ExportError("pdf_contains_active_content", 422)
    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted:
            raise ExportError("pdf_encrypted", 422)
        count = len(reader.pages)
        if count == 0:
            raise ExportError("pdf_has_no_pages", 422)
        if count > MAX_PDF_PAGES:
            raise ExportError("pdf_too_many_pages", 422)
        bad = []
        for i, page in enumerate(reader.pages):
            unit = float(page.get("/UserUnit", 1) or 1)
            w = float(page.mediabox.width) * unit * 25.4 / 72
            h = float(page.mediabox.height) * unit * 25.4 / 72
            if (int(page.get("/Rotate", 0) or 0) // 90) % 2:
                w, h = h, w
            if abs(w - pngutil.PAGE_W_MM) > PDF_TOL_MM or abs(h - pngutil.PAGE_H_MM) > PDF_TOL_MM:
                bad.append({"page": i + 1, "width_mm": round(w, 2), "height_mm": round(h, 2)})
                if len(bad) >= 5:
                    break
    except ExportError:
        raise
    except Exception:
        raise ExportError("pdf_unreadable", 422)
    if bad:
        raise ExportError("pdf_wrong_page_size", 422, {"expected_mm": [58, 40], "examples": bad})
    return {"page_count": count}


class Exporter:
    def __init__(self, data_dir, wb_client, max_upload=20 * 1024 * 1024, now=None):
        self.root = os.path.realpath(os.path.join(data_dir, "exports"))
        os.makedirs(self.root, exist_ok=True)
        self.wb = wb_client
        self.max_upload = max_upload
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()

    # ---- paths -------------------------------------------------------
    def _dir(self, export_id):
        if not EXPORT_RE.match(export_id or ""):
            raise ExportError("invalid_export_id", 404)
        d = os.path.realpath(os.path.join(self.root, export_id))
        if os.path.dirname(d) != self.root or not os.path.isdir(d):
            raise ExportError("export_not_found", 404)
        return d

    def manifest(self, export_id):
        try:
            with open(os.path.join(self._dir(export_id), "manifest.json"), "rb") as f:
                return json.loads(f.read())
        except FileNotFoundError:
            raise ExportError("export_not_found", 404)

    def list_exports(self):
        out = []
        for name in sorted(os.listdir(self.root), reverse=True):
            if EXPORT_RE.match(name):
                try:
                    m = self.manifest(name)
                except ExportError:
                    continue
                out.append({"export_id": name, "supply_id": m["supply_id"], "created_at": m["created_at"],
                            "status": m["status"]})
        return out

    # ---- export ------------------------------------------------------
    def run_export(self, supply_id, make_pdf=False):
        if not isinstance(supply_id, str) or not SUPPLY_RE.match(supply_id):
            raise ExportError("invalid_supply_id", 400)
        try:
            return self._run(supply_id, bool(make_pdf))
        except WBError as e:
            raise ExportError(e.code, 502 if e.code != "supply_not_found" else 404, {"wb_status": e.status})

    def _run(self, supply_id, make_pdf):
        order_ids = self.wb.get_order_ids(supply_id)
        if len(set(order_ids)) != len(order_ids):
            raise ExportError("duplicate_order_ids_from_wb", 502)
        if not order_ids:
            raise ExportError("supply_has_no_orders", 422)
        if len(order_ids) > MAX_ORDERS:
            raise ExportError("too_many_orders", 422, {"limit": MAX_ORDERS})

        ts = self._now().strftime("%Y%m%dT%H%M%SZ")
        export_id = f"{supply_id}-{ts}-{secrets.token_hex(4)}"
        d = os.path.join(self.root, export_id)
        files = {}  # relative path -> bytes (kept only to hash/write; stickers are small)
        stickers, unexpected, bad_png, size_flags = {}, 0, [], []
        for i in range(0, len(order_ids), MAX_ORDERS_PER_STICKER_CALL):
            chunk = order_ids[i:i + MAX_ORDERS_PER_STICKER_CALL]
            for item in self.wb.post_stickers(chunk):
                oid = item.get("orderId") if isinstance(item, dict) else None
                if oid not in chunk or oid in stickers:
                    unexpected += 1  # a sticker we did not ask for (or a duplicate): never stored
                    continue
                try:
                    raw = base64.b64decode(item.get("file") or "", validate=True)
                    info = pngutil.parse_png(raw)
                except (binascii.Error, pngutil.PngError, TypeError):
                    bad_png.append(oid)
                    continue
                if not pngutil.aspect_matches(info["width"], info["height"]):
                    size_flags.append(oid)
                stickers[oid] = (raw, info)
        missing = [o for o in order_ids if o not in stickers]
        for oid, (raw, _) in stickers.items():
            files[f"stickers/{oid}.png"] = raw

        st = "ok" if not missing else ("partial" if stickers else "missing")
        sticker_entries = {
            "status": st, "requested_type": "png", "requested_size_mm": [58, 40],
            "expected": len(order_ids), "received": len(stickers),
            "missing_order_ids": missing, "invalid_png_order_ids": bad_png,
            "unexpected_items_discarded": unexpected,
            "order_ids_with_unexpected_aspect_ratio": size_flags,
        }

        qr = {"status": "error"}
        try:
            data, http = self.wb.get_supply_barcode(supply_id)
            if data is None:
                qr = {"status": "unavailable_before_dispatch", "wb_status": http,
                      "note": "WB serves the supply QR only after the supply is dispatched. Re-run then."}
            else:
                raw = base64.b64decode(data.get("file") or "", validate=True)
                pngutil.parse_png(raw)
                files["supply_qr.png"] = raw
                qr = {"status": "ok"}
        except WBError as e:
            qr = {"status": "error", "code": e.code, "wb_status": e.status}
        except (binascii.Error, pngutil.PngError, TypeError):
            qr = {"status": "error", "code": "invalid_png"}

        derived = {"status": "not_requested"}
        if make_pdf:
            if missing or bad_png:
                derived = {"status": "skipped", "reason": "stickers_incomplete"}
            else:
                try:
                    pdf = pngutil.build_pdf_58x40([stickers[o][0] for o in order_ids])
                    files[DERIVED_PDF_NAME] = pdf
                    derived = {"status": "ok", "page_size_mm": [58, 40], "pages": len(order_ids),
                               "provenance": "derived_by_this_service_from_wb_api_png_no_resampling",
                               "is_original_wb_file": False}
                except pngutil.PngError as e:
                    derived = {"status": "skipped", "reason": str(e)}

        if make_pdf and "supply_qr.png" in files:
            try:
                files[QR_PDF_NAME] = pngutil.build_pdf_58x40([files["supply_qr.png"]])
                derived["supply_qr_pdf"] = {"status": "ok", "pages": 1, "is_original_wb_file": False}
            except pngutil.PngError as e:
                derived["supply_qr_pdf"] = {"status": "skipped", "reason": str(e)}

        m = {
            "export_id": export_id, "supply_id": supply_id,
            "created_at": self._now().isoformat(timespec="seconds"),
            "read_only": True, "order_ids": order_ids,
            "components": {
                "stickers": sticker_entries, "supply_qr": qr, "derived_pdf": derived,
                "product_labels": {"status": NO_NATIVE, "mapping_verified": False,
                                   "note": ("No documented public WB API call for native per-product barcode labels "
                                            "is used. Upload an original WB PDF obtained separately.")},
            },
            "files": {k: {"sha256": sha256(v), "bytes": len(v)} for k, v in files.items()},
        }
        self._finish(m)
        os.makedirs(d)
        for rel, data in files.items():
            _atomic_write(os.path.join(d, rel), data)
        _atomic_write(os.path.join(d, "manifest.json"), json.dumps(m, indent=2).encode())
        return m

    @staticmethod
    def _finish(m):
        c = m["components"]
        done = c["stickers"]["status"] == "ok" and c["product_labels"]["status"] != NO_NATIVE
        m["status"] = "ready_for_review" if done else "incomplete"
        m["notes"] = ["Never reported as complete: product-label-to-order mapping is not machine-verified."]

    # ---- product PDF import -----------------------------------------------
    def import_product_pdf(self, export_id, data: bytes):
        if len(data) > self.max_upload:
            raise ExportError("upload_too_large", 413)
        info = validate_label_pdf(data)
        with self._lock:
            d = self._dir(export_id)
            m = self.manifest(export_id)
            _atomic_write(os.path.join(d, PRODUCT_PDF_NAME), data)
            expected = len(m["order_ids"])
            m["files"][PRODUCT_PDF_NAME] = {"sha256": sha256(data), "bytes": len(data)}
            m["components"]["product_labels"] = {
                "status": "uploaded_unverified_mapping", "mapping_verified": False,
                "provenance": "operator_supplied_claimed_original_wb_not_verified",
                "page_count": info["page_count"], "page_size_mm": [58, 40],
                "order_count": expected, "page_count_equals_order_count": info["page_count"] == expected,
                "note": ("Page size was checked. Page count does not prove which label belongs to which order; "
                         "a person must verify the barcode-to-order mapping before use."),
            }
            self._finish(m)
            _atomic_write(os.path.join(d, "manifest.json"), json.dumps(m, indent=2).encode())
            return m

    # ---- single-file access (for transfers) -----------------------------------
    TRANSFER_FILES = {"derived_pdf": DERIVED_PDF_NAME, "supply_qr_pdf": QR_PDF_NAME,
                      "supply_qr_png": "supply_qr.png", "product_pdf": PRODUCT_PDF_NAME}

    def describe_for_transfer(self, export_id, which):
        """Returns (filename, content_type, sha256, size, loader) for a transferable artifact."""
        m = self.manifest(export_id)
        d = self._dir(export_id)
        if which == "zip":
            buf, size = self.build_zip(export_id)
            data = buf.read()
            buf.close()
            return (f"{export_id}.zip", "application/zip", sha256(data), len(data),
                    lambda: self._zip_bytes(export_id))
        rel = self.TRANSFER_FILES.get(which)
        if rel is None or rel not in m["files"]:
            raise ExportError("file_not_available", 404)
        path = os.path.realpath(os.path.join(d, rel))
        if not path.startswith(d + os.sep):
            raise ExportError("file_not_available", 404)

        def load():
            with open(path, "rb") as f:
                return f.read()
        ctype = "application/pdf" if rel.endswith(".pdf") else "image/png"
        return os.path.basename(rel), ctype, m["files"][rel]["sha256"], m["files"][rel]["bytes"], load

    def _zip_bytes(self, export_id):
        buf, _ = self.build_zip(export_id)
        data = buf.read()
        buf.close()
        return data

    # ---- ZIP ---------------------------------------------------------------
    def build_zip(self, export_id):
        d = self._dir(export_id)
        m = self.manifest(export_id)
        buf = tempfile.SpooledTemporaryFile(max_size=32 * 1024 * 1024)
        sums = []
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
            for rel in sorted(m["files"]):
                path = os.path.realpath(os.path.join(d, rel))
                if not path.startswith(d + os.sep):
                    continue
                with open(path, "rb") as f:
                    b = f.read()
                if sha256(b) != m["files"][rel]["sha256"]:
                    raise ExportError("stored_file_corrupt", 500)
                z.writestr(rel, b)
                sums.append(f"{m['files'][rel]['sha256']}  {rel}")
            z.writestr("manifest.json", json.dumps(m, indent=2))
            z.writestr("SHA256SUMS.txt", "\n".join(sums) + "\n")
        size = buf.tell()
        buf.seek(0)
        return buf, size
