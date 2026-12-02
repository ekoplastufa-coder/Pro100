"""Short-lived, one-use, authenticated hand-off of a stored file to one intended recipient.

Flow: an operator holding EXPORT_AUTH_TOKEN creates a transfer; the response carries a non-secret
transfer id (goes in the URL) and a random one-use secret (sent only as a Bearer header, never in a URL).
The file can be fetched once, before expiry, by whoever presents that secret. State is in memory only:
a restart invalidates every pending transfer.
"""
import hashlib
import hmac
import secrets
import threading
import time

DEFAULT_TTL = 300
MAX_TTL = 900
MAX_PENDING = 20
MAX_BAD_SECRETS = 3


class TransferError(Exception):
    def __init__(self, code, http):
        super().__init__(code)
        self.code, self.http = code, http


class TransferStore:
    def __init__(self, clock=time.time):
        self._clock = clock
        self._lock = threading.Lock()
        self._items = {}

    def _purge(self):
        now = self._clock()
        for tid in [t for t, v in self._items.items() if v["expires"] <= now]:
            del self._items[tid]

    def create(self, loader, name, ctype, sha, size, ttl=DEFAULT_TTL):
        """loader() returns the bytes at redeem time; sha is re-checked then."""
        ttl = max(30, min(int(ttl), MAX_TTL))
        with self._lock:
            self._purge()
            if len(self._items) >= MAX_PENDING:
                raise TransferError("too_many_pending_transfers", 429)
            tid, secret = secrets.token_urlsafe(12), secrets.token_urlsafe(32)
            expires = self._clock() + ttl
            self._items[tid] = {"digest": hashlib.sha256(secret.encode()).digest(), "loader": loader,
                                "name": name, "ctype": ctype, "sha": sha, "size": size,
                                "expires": expires, "bad": 0}
            return {"transfer_id": tid, "secret": secret, "expires_in_seconds": ttl,
                    "path": f"/api/transfer/{tid}", "sha256": sha, "bytes": size, "filename": name,
                    "single_use": True}

    def redeem(self, tid, secret):
        with self._lock:
            self._purge()
            item = self._items.get(tid)
            if item is None:
                raise TransferError("transfer_not_found", 404)
            ok = hmac.compare_digest(hashlib.sha256((secret or "").encode()).digest(), item["digest"])
            if not ok:
                item["bad"] += 1
                if item["bad"] >= MAX_BAD_SECRETS:
                    del self._items[tid]
                raise TransferError("unauthorized", 401)
            del self._items[tid]  # one use, consumed before any bytes are produced
        data = item["loader"]()
        if hashlib.sha256(data).hexdigest() != item["sha"]:
            raise TransferError("stored_file_changed", 500)
        return item, data
