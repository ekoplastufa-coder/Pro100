# wb-fbs-labels

Isolated service for exporting Wildberries FBS (seller-fulfilled) supply/order labels.

**Status: read-only export of WB-generated stickers implemented; product-barcode labels are NOT available via API (see below). Never reports an export as complete.**

## What it does

1. `POST /api/exports {"supply_id": "...", "make_pdf": false}` (protected) calls the official WB Marketplace API, read-only:
   - `GET /api/marketplace/v3/supplies/{id}/order-ids`
   - `POST /api/v3/orders/stickers?type=png&width=58&height=40` (chunks of at most 100 orders)
   - `GET /api/v3/supplies/{id}/barcode?type=png` (supply QR; WB only serves it after dispatch, otherwise recorded as `unavailable_before_dispatch`)
2. Exact decoded PNG bytes are stored unmodified under `DATA_DIR/exports/<export_id>/`, with SHA-256 hashes in `manifest.json`.
3. `GET /api/exports/<id>/download.zip` returns stickers, supply QR (if any), manifest and `SHA256SUMS.txt`.
4. Optional `make_pdf: true` adds `derived/DERIVED_from_api_png_58x40_stickers.pdf`: one 58x40 mm page per WB PNG, PNG data embedded untouched. It is derived, not an original WB file. It is refused (not stretched) if a PNG is not 58:40 (0.5 percent tolerance).

## Private one-use transfer

`POST /api/exports/<id>/transfer {"file": "derived_pdf"|"supply_qr_pdf"|"supply_qr_png"|"product_pdf"|"zip", "ttl_seconds": 300}`
(protected by `EXPORT_AUTH_TOKEN`) returns a transfer id, a one-use random secret, sha256 and size.
The recipient fetches `GET /api/transfer/<id>` with `Authorization: Bearer <secret>` (never in the URL), once, within the TTL
(default 300 s, max 900 s). Three wrong secrets burn it. The stored file is re-hashed before it is served. State is in memory only.
`make_pdf: true` also writes `derived/DERIVED_supply_qr_58x40.pdf` when the supply QR exists.

## Product-barcode labels (limitation)

No documented public WB API call for native per-product barcode labels is used. Status is
`missing_native_product_labels` until an operator uploads an original WB PDF obtained separately
(`POST /api/exports/<id>/product-labels`, raw `application/pdf` body). The upload is checked for size limit,
PDF structure, no encryption or active content, and every page being 58x40 mm. It is then recorded as
`uploaded_unverified_mapping`: provenance is the operator's claim, and page count or size does not prove which label
belongs to which order. `mapping_verified` is always `false`; overall status is at best `ready_for_review`.

The WB documentation site (dev.wildberries.ru) blocks automated fetching, so the absence of a product-label endpoint
was not re-checked from docs by this implementation. Verify manually before relying on it.

## Configuration (environment only)

| Variable | Purpose |
|---|---|
| `WB_API_TOKEN` | WB API token (read-only scope is enough). Never sent to clients. |
| `EXPORT_AUTH_TOKEN` | Bearer token required for every endpoint except `/health` and the static `/` page. At least 16 chars; if unset every protected endpoint returns 503. No default. |
| `DATA_DIR` | Durable storage (default `/data`; mount a Railway volume there). |
| `MAX_UPLOAD_BYTES` | Upload limit (default 20 MiB). `MAX_ORDERS_PER_EXPORT` default 1000. |

WB calls use a fixed host and a fixed allow-list of three read-only operations. Rate limits and 5xx are retried at most
4 attempts with capped waits. Logs contain no tokens, ids or payloads. No schedules, no outbound messages.

## Run / test

    pip install -r requirements.txt
    python app.py              # PORT defaults to 8080
    python -m unittest -v

## Railway

Separate service, rootDirectory `/wb-fbs-labels`, built from `Dockerfile`, healthcheck `/health`, volume at `/data`.
Independent of the website (`index.html`) and Ozon services.

## Staged fulfillment (write-gated, off by default)

Official endpoints only (docs: dev.wildberries.kg/docs/openapi/orders-fbs): `GET /api/v3/orders/new`, `GET /api/v3/warehouses`,
`GET /api/v3/supplies`, `POST /api/v3/supplies`, `PATCH /api/marketplace/v3/supplies/{id}/orders`, `PATCH /api/v3/supplies/{id}/deliver`.
No stock, price, cancel or delete calls exist in the client allow-list (`wb_client.WRITE_OPS`).

| Route (all need `EXPORT_AUTH_TOKEN`) | Effect |
|---|---|
| `POST /api/fulfillment/preview {warehouse_id?, order_ids?}` | read-only: warehouses with new-order counts, groups, or a plan with blockers and `confirm_phrase` |
| `POST /api/fulfillment/execute {plan_id, confirm}` | needs `WB_WRITE_ENABLED=true`; creates/reuses supply `wbfbs-<plan_id>`, adds orders in chunks of 100, re-reads membership; never dispatches |
| `POST /api/fulfillment/dispatch {supply_id, confirm, expected_order_count}` | irreversible; only our own supplies whose membership equals the plan |
| `GET /api/fulfillment/plans/{id}` | plan and last result |

Idempotency: the supply name is the key; it is looked up before create. A write with unknown outcome (timeout, 5xx) is never retried;
state is re-read from WB and reported (`partial`, `unknown_create_outcome`, `unknown_outcome`). Preview drops address/comment (PII).
Set `WB_WRITE_ENABLED=true` only after review. Token write permission is unproven: the token carries marketplace scope with the read-only bit unset, but no write call has been made.

Native product labels: the official Orders FBS spec has no product-barcode label endpoint (`fbsLabelIdentifiers` are Chestny Znak marking codes). Use the operator PDF import.

Read-only check on 2026-12-02: warehouse 1175026 is named "Мой склад" by the API (not "Ufa2"); 2 new orders (cargoType 1, crossBorderType 0), 8 supplies, 0 open, 0 created by this service.
