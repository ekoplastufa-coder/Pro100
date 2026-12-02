"""Read-only client for the official public Wildberries Marketplace API.

Only the three calls below are ever made. The base URL is a constant; no URL, host or
path fragment comes from user input except the (validated) supply id and order ids.
"""
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

WB_BASE = "https://marketplace-api.wildberries.ru"
STICKER_TYPE, STICKER_W, STICKER_H = "png", 58, 40
MAX_ORDERS_PER_STICKER_CALL = 100
MAX_ATTEMPTS = 4
MAX_RETRY_WAIT = 10.0
TIMEOUT = 30
MAX_RESPONSE_BYTES = 25 * 1024 * 1024


_S = r"[A-Za-z0-9_-]{1,64}"
READ_OPS = (
    ("GET", re.compile(rf"^/api/marketplace/v3/supplies/{_S}/order-ids$")),
    ("POST", re.compile(r"^/api/v3/orders/stickers\?type=png&width=58&height=40$")),
    ("GET", re.compile(rf"^/api/v3/supplies/{_S}/barcode\?type=png$")),
    ("GET", re.compile(r"^/api/v3/orders/new$")),
    ("GET", re.compile(r"^/api/v3/warehouses$")),
    ("GET", re.compile(r"^/api/v3/supplies\?limit=\d{1,4}&next=\d{1,12}$")),
    ("GET", re.compile(rf"^/api/v3/supplies/{_S}$")),
)
# Only these three writes exist; cancel, delete, stocks, prices, trbx, order status are deliberately absent.
WRITE_OPS = (
    ("POST", re.compile(r"^/api/v3/supplies$")),
    ("PATCH", re.compile(rf"^/api/marketplace/v3/supplies/{_S}/orders$")),
    ("PATCH", re.compile(rf"^/api/v3/supplies/{_S}/deliver$")),
)


class WBError(Exception):
    """WB call failed. Carries only a status code and a short code, never response bodies."""

    def __init__(self, code, status=None):
        super().__init__(code)
        self.code, self.status = code, status


def _urllib_transport(method, url, headers, body, timeout):
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), e.read(MAX_RESPONSE_BYTES + 1)
    except (urllib.error.URLError, TimeoutError, OSError):
        return 0, {}, b""


class WBClient:
    def __init__(self, token, transport=_urllib_transport, sleep=time.sleep, allow_writes=False):
        self._token = token
        self.allow_writes = allow_writes
        self._transport = transport
        self._sleep = sleep

    def _request(self, method, path, body=None):
        is_read = any(method == m and r.match(path) for m, r in READ_OPS)
        is_write = any(method == m and r.match(path) for m, r in WRITE_OPS)
        if not (is_read or (is_write and self.allow_writes)):
            raise WBError("operation_not_allowed")
        headers = {"Authorization": self._token, "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        status, hdrs, raw = 0, {}, b""
        for attempt in range(MAX_ATTEMPTS):
            status, hdrs, raw = self._transport(method, WB_BASE + path, headers, data, TIMEOUT)
            # A write that may have been applied is never retried blindly (only a 429, which WB did not process).
            retryable = status == 429 or (is_read and (status == 0 or status >= 500))
            if retryable:
                if attempt == MAX_ATTEMPTS - 1:
                    break
                wait = min(MAX_RETRY_WAIT, 2.0 ** attempt)
                if status == 429:
                    try:
                        wait = min(MAX_RETRY_WAIT, max(wait, float(hdrs.get("Retry-After", 0))))
                    except (TypeError, ValueError):
                        pass
                self._sleep(wait)
                continue
            break
        if len(raw) > MAX_RESPONSE_BYTES:
            raise WBError("response_too_large", status)
        return status, raw

    @staticmethod
    def _json(raw, status):
        try:
            return json.loads(raw or b"null")
        except ValueError:
            raise WBError("invalid_json", status)

    @staticmethod
    def _fail(status):
        if status in (401, 403):
            return WBError("wb_unauthorized", status)
        if status == 429:
            return WBError("wb_rate_limited", status)
        if status == 0:
            return WBError("wb_unreachable", status)
        return WBError("wb_http_error", status)

    def get_order_ids(self, supply_id):
        path = f"/api/marketplace/v3/supplies/{urllib.parse.quote(supply_id, safe='')}/order-ids"
        status, raw = self._request("GET", path)
        if status == 404:
            raise WBError("supply_not_found", status)
        if status != 200:
            raise self._fail(status)
        data = self._json(raw, status)
        ids = data.get("orderIds", data.get("order_ids")) if isinstance(data, dict) else data
        if not isinstance(ids, list) or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
            raise WBError("unexpected_order_ids_shape", status)
        return ids

    def post_stickers(self, order_ids):
        if not 0 < len(order_ids) <= MAX_ORDERS_PER_STICKER_CALL:
            raise WBError("bad_chunk_size")
        path = f"/api/v3/orders/stickers?type={STICKER_TYPE}&width={STICKER_W}&height={STICKER_H}"
        status, raw = self._request("POST", path, {"orders": list(order_ids)})
        if status != 200:
            raise self._fail(status)
        data = self._json(raw, status)
        items = data.get("stickers") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise WBError("unexpected_stickers_shape", status)
        return items

    def get_supply_barcode(self, supply_id):
        """Returns the decoded JSON dict, or None when WB says it is not available (yet)."""
        path = f"/api/v3/supplies/{urllib.parse.quote(supply_id, safe='')}/barcode?type={STICKER_TYPE}"
        status, raw = self._request("GET", path)
        if status in (400, 404, 409):
            return None, status
        if status != 200:
            raise self._fail(status)
        data = self._json(raw, status)
        if not isinstance(data, dict):
            raise WBError("unexpected_barcode_shape", status)
        return data, status

    # ---- fulfillment reads --------------------------------------------------
    def get_new_orders(self):
        status, raw = self._request("GET", "/api/v3/orders/new")
        if status != 200:
            raise self._fail(status)
        data = self._json(raw, status)
        items = data.get("orders") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise WBError("unexpected_orders_shape", status)
        out = []
        for o in items:  # keep only non-personal planning fields; address/comment are dropped here
            if isinstance(o, dict) and isinstance(o.get("id"), int):
                out.append({"id": o["id"], "warehouseId": o.get("warehouseId"), "cargoType": o.get("cargoType"),
                            "crossBorderType": o.get("crossBorderType"), "isB2b": o.get("isB2b"),
                            "createdAt": o.get("createdAt"), "article": o.get("article")})
        return out

    def get_warehouses(self):
        status, raw = self._request("GET", "/api/v3/warehouses")
        if status != 200:
            raise self._fail(status)
        data = self._json(raw, status)
        if not isinstance(data, list):
            raise WBError("unexpected_warehouses_shape", status)
        return [{"id": w.get("id"), "name": w.get("name")} for w in data if isinstance(w, dict)]

    def list_supplies(self, max_pages=10):
        out, nxt = [], 0
        for _ in range(max_pages):
            status, raw = self._request("GET", f"/api/v3/supplies?limit=1000&next={int(nxt)}")
            if status != 200:
                raise self._fail(status)
            data = self._json(raw, status)
            items = data.get("supplies") if isinstance(data, dict) else None
            if not isinstance(items, list):
                raise WBError("unexpected_supplies_shape", status)
            out += [{"id": x.get("id"), "name": x.get("name"), "done": bool(x.get("done")),
                     "createdAt": x.get("createdAt")} for x in items if isinstance(x, dict)]
            nxt = data.get("next") or 0
            if not items or not nxt:
                break
        return out

    # ---- fulfillment writes (only when allow_writes) ------------------------------
    def _write(self, method, path, body, ok):
        status, raw = self._request(method, path, body)
        if status in ok:
            return status, raw
        if status == 0 or status >= 500:
            raise WBError("wb_write_outcome_unknown", status)
        if status == 409:
            raise WBError("wb_conflict", status)
        raise self._fail(status)

    def create_supply(self, name):
        _, raw = self._write("POST", "/api/v3/supplies", {"name": name}, (200, 201))
        sid = (self._json(raw, 200) or {}).get("id")
        if not isinstance(sid, str):
            raise WBError("unexpected_create_shape", 200)
        return sid

    def add_orders(self, supply_id, order_ids):
        if not 0 < len(order_ids) <= MAX_ORDERS_PER_STICKER_CALL:
            raise WBError("bad_chunk_size")
        path = f"/api/marketplace/v3/supplies/{urllib.parse.quote(supply_id, safe='')}/orders"
        self._write("PATCH", path, {"orders": list(order_ids)}, (200, 204))

    def deliver(self, supply_id):
        self._write("PATCH", f"/api/v3/supplies/{urllib.parse.quote(supply_id, safe='')}/deliver", None, (200, 204))
