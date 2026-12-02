"""wb-fbs-labels: read-only export of official WB FBS labels. HTTP layer."""
import hashlib
import hmac
import json
import logging
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from exporter import ExportError, Exporter
from fulfillment import Fulfillment
from transfer import TransferError, TransferStore
from ui import INDEX_HTML
from wb_client import WBClient, WBError

log = logging.getLogger("wb-fbs-labels")
MIN_AUTH_LEN = 16
ID = r"([A-Za-z0-9_-]{1,64}-\d{8}T\d{6}Z-[0-9a-f]{8})"
R_ONE = re.compile(rf"^/api/exports/{ID}$")
R_PROD = re.compile(rf"^/api/exports/{ID}/product-labels$")
R_XFER_NEW = re.compile(rf"^/api/exports/{ID}/transfer$")
R_XFER_GET = re.compile(r"^/api/transfer/([A-Za-z0-9_-]{8,32})$")
R_PLAN = re.compile(r"^/api/fulfillment/plans/([0-9a-f]{16})$")
R_ZIP = re.compile(rf"^/api/exports/{ID}/download\.zip$")


class Config:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        self.export_token = env.get("EXPORT_AUTH_TOKEN", "")
        self.wb_token = env.get("WB_API_TOKEN", "")
        self.data_dir = env.get("DATA_DIR", "/data")
        self.max_upload = int(env.get("MAX_UPLOAD_BYTES", str(20 * 1024 * 1024)))
        self.port = int(env.get("PORT", "8080"))
        self.write_enabled = env.get("WB_WRITE_ENABLED", "").lower() == "true"


def make_handler(cfg: Config, exporter: Exporter, transfers: TransferStore = None, fulfil: Fulfillment = None):
    transfers = transfers or TransferStore()
    token_digest = hashlib.sha256(cfg.export_token.encode()).digest()

    class Handler(BaseHTTPRequestHandler):
        server_version = "wb-fbs-labels"
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # no request lines: they can carry ids
            pass

        # -- helpers
        def _send(self, status, body=b"", ctype="application/json", extra=None):
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status, obj, extra=None):
            self._send(status, json.dumps(obj).encode(), extra=extra)

        def _err(self, code, status, detail=None):
            self._json(status, {"error": code, **({"detail": detail} if detail else {})})

        def _authorized(self):
            if len(cfg.export_token) < MIN_AUTH_LEN:
                self._err("auth_not_configured", 503)
                return False
            h = self.headers.get("Authorization", "")
            given = h[7:] if h.startswith("Bearer ") else ""
            ok = hmac.compare_digest(hashlib.sha256(given.encode()).digest(), token_digest)
            if not ok:
                self._json(401, {"error": "unauthorized"}, {"WWW-Authenticate": "Bearer"})
            return ok

        def _body(self, limit):
            if self.headers.get("Transfer-Encoding"):
                self._err("chunked_not_supported", 411)
                return None
            try:
                n = int(self.headers.get("Content-Length", ""))
            except ValueError:
                self._err("content_length_required", 411)
                return None
            if n < 0 or n > limit:
                self.close_connection = True
                self._err("body_too_large", 413)
                return None
            return self.rfile.read(n)

        def _guard(self, fn):
            try:
                fn()
            except ExportError as e:
                self._err(e.code, e.http, e.detail)
            except WBError as e:
                self._err(e.code, 502)
            except TransferError as e:
                self._err(e.code, e.http)
            except Exception:
                log.exception("unhandled error")  # no payloads logged
                self._err("internal_error", 500)

        # -- routes
        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if path == "/health":
                return self._json(200, {"status": "ok", "service": "wb-fbs-labels",
                                        "wb_token_configured": bool(cfg.wb_token), "wb_writes_enabled": cfg.write_enabled,
                                        "auth_configured": len(cfg.export_token) >= MIN_AUTH_LEN})
            if path == "/":
                return self._send(200, INDEX_HTML.encode(), "text/html; charset=utf-8",
                                  {"Content-Security-Policy": "default-src 'none'; script-src 'unsafe-inline'; "
                                   "style-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data:"})
            m = R_XFER_GET.match(path)
            if m:  # authenticated by the one-use transfer secret, not by EXPORT_AUTH_TOKEN
                h = self.headers.get("Authorization", "")
                return self._guard(lambda: self._redeem(m.group(1), h[7:] if h.startswith("Bearer ") else ""))
            if not self._authorized():
                return
            self._guard(lambda: self._get_protected(path))

        def _redeem(self, tid, secret):
            item, data = transfers.redeem(tid, secret)
            self._send(200, data, item["ctype"], {
                "Content-Disposition": f'attachment; filename="{item["name"]}"', "X-Content-SHA256": item["sha"]})

        def _get_protected(self, path):
            if path == "/api/exports":
                return self._json(200, {"exports": exporter.list_exports()})
            m = R_PLAN.match(path)
            if m and fulfil:
                return self._json(200, fulfil.get(m.group(1)))
            m = R_ONE.match(path)
            if m:
                return self._json(200, exporter.manifest(m.group(1)))
            m = R_ZIP.match(path)
            if m:
                buf, size = exporter.build_zip(m.group(1))
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(size))
                self.send_header("Content-Disposition", f'attachment; filename="{m.group(1)}.zip"')
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                while True:
                    chunk = buf.read(1 << 20)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                buf.close()
                return
            self._err("not_found", 404)

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            if not self._authorized():
                return
            if path == "/api/exports":
                body = self._body(4096)
                if body is None:
                    return
                try:
                    req = json.loads(body or b"{}")
                    assert isinstance(req, dict)
                except (ValueError, AssertionError):
                    return self._err("invalid_json", 400)
                if not cfg.wb_token:
                    return self._err("wb_token_not_configured", 503)
                return self._guard(lambda: self._json(
                    201, exporter.run_export(req.get("supply_id"), req.get("make_pdf") is True)))
            if path in ("/api/fulfillment/preview", "/api/fulfillment/execute", "/api/fulfillment/dispatch") and fulfil:
                body = self._body(8192)
                if body is None:
                    return
                try:
                    req = json.loads(body or b"{}")
                    assert isinstance(req, dict)
                except (ValueError, AssertionError):
                    return self._err("invalid_json", 400)
                if not cfg.wb_token:
                    return self._err("wb_token_not_configured", 503)
                op = {"/api/fulfillment/preview": lambda: fulfil.preview(req.get("warehouse_id"), req.get("order_ids")),
                      "/api/fulfillment/execute": lambda: fulfil.execute(req.get("plan_id"), req.get("confirm")),
                      "/api/fulfillment/dispatch": lambda: fulfil.dispatch(req.get("supply_id"), req.get("confirm"),
                                                                           req.get("expected_order_count"))}[path]
                return self._guard(lambda: self._json(200, op()))
            m = R_XFER_NEW.match(path)
            if m:
                body = self._body(4096)
                if body is None:
                    return
                try:
                    req = json.loads(body or b"{}")
                    which, ttl = req["file"], int(req.get("ttl_seconds", 300))
                except (ValueError, KeyError, TypeError, AttributeError):
                    return self._err("invalid_request", 400)

                def make():
                    name, ctype, sha, size, loader = exporter.describe_for_transfer(m.group(1), which)
                    self._json(201, transfers.create(loader, name, ctype, sha, size, ttl))
                return self._guard(make)
            m = R_PROD.match(path)
            if m:
                body = self._body(cfg.max_upload)
                if body is None:
                    return
                return self._guard(lambda: self._json(200, exporter.import_product_pdf(m.group(1), body)))
            self._err("not_found", 404)

        def _method_not_allowed(self):
            self._err("method_not_allowed", 405)

        do_PUT = do_DELETE = do_PATCH = _method_not_allowed

    return Handler


def build_server(cfg: Config, wb_client=None, host="0.0.0.0"):
    wb = wb_client or WBClient(cfg.wb_token, allow_writes=cfg.write_enabled)
    exporter = Exporter(cfg.data_dir, wb, max_upload=cfg.max_upload)
    fulfil = Fulfillment(wb, cfg.data_dir, write_enabled=cfg.write_enabled)
    return ThreadingHTTPServer((host, cfg.port), make_handler(cfg, exporter, fulfil=fulfil))


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    cfg = Config()
    if len(cfg.export_token) < MIN_AUTH_LEN:
        log.warning("EXPORT_AUTH_TOKEN missing or shorter than %d chars: protected endpoints return 503", MIN_AUTH_LEN)
    if not cfg.wb_token:
        log.warning("WB_API_TOKEN not set: exports return 503")
    build_server(cfg).serve_forever()


if __name__ == "__main__":
    main()
