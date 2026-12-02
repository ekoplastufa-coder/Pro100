"""Read-only client for the official public Wildberries Marketplace API.

Only the three calls below are ever made. The base URL is a constant; no URL, host or
path fragment comes from user input except the (validated) supply id and order ids.
"""
import json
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
    def __init__(self, token, transport=_urllib_transport, sleep=time.sleep):
        self._token = token
        self._transport = transport
        self._sleep = sleep

    def _request(self, method, path, body=None):
        # Allow-list: nothing outside these exact read-only operations can be sent.
        allowed = (
            method == "GET" and path.startswith("/api/marketplace/v3/supplies/") and path.endswith("/order-ids"),
            method == "POST" and path.startswith("/api/v3/orders/stickers?"),
            method == "GET" and path.startswith("/api/v3/supplies/") and "/barcode?" in path,
        )
        if not any(allowed):
            raise WBError("operation_not_allowed")
        headers = {"Authorization": self._token, "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        status, hdrs, raw = 0, {}, b""
        for attempt in range(MAX_ATTEMPTS):
            status, hdrs, raw = self._transport(method, WB_BASE + path, headers, data, TIMEOUT)
            if status == 429 or status == 0 or status >= 500:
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
