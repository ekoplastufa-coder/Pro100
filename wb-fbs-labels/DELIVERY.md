# Separate PDF delivery

This extends the existing read-only exporter. It does not enable fulfillment or change
the WB endpoint allow-list, the service authentication, or either stored token.

## Two independent credentials

- WB_API_TOKEN is used by the server to call WB. Never put it in the Access key field.
- EXPORT_AUTH_TOKEN is the key for this application. The UI names that key explicitly.
- A local downloader uses the same application key from the secret environment variable
  WB_EXPORT_AUTH_TOKEN. Do not put it in a command argument or paste it into chat.

## Direct executor download

With WB_EXPORT_AUTH_TOKEN already configured through the executor's protected secret setup:

    python download_export.py --supply-id WB-GI-1234567 --out ./labels

Or reuse an existing export (no new WB export request):

    python download_export.py --export-id WB-GI-1234567-20261208T000000Z-12345678 --out ./labels

The downloader requests the existing one-use transfer API and saves separate PDFs.
It refuses redirects, unexpected transfer paths, missing stickers, corrupt downloads,
non-58x40 pages, wrong page counts, and conflicting existing output files.
The SHA-256, size, export identity and order IDs are checked before returning the result.
No command creates, dispatches, cancels, or changes an order.

## UI handoff when the executor must not receive the application key

1. Enter EXPORT_AUTH_TOKEN in the password field on the deployed application, not in chat.
2. Export the existing supply with PDF generation enabled, or select an existing export.
3. Choose "Prepare PDF handoff to chat". The UI displays a versioned JSON handoff.
4. The authorized assistant reads that explicit handoff and passes it privately on stdin:

       python download_export.py --receipt - --out ./labels

This receipt is temporary sensitive access to exactly the selected files. It contains
neither the WB API token nor the application key. Do not publish it or commit it.
The browser clears its displayed receipt after its short TTL, on key input, and after
a product PDF import. Server-side expiration and one-use rules remain enforced.
Download metadata returned by the CLI contains no receipt or credentials.
Only API delivery is used by the CLI; browser PDF/blob access is not needed.

## Provenance and missing components

- Shipment and supply-QR PDFs are wrappers of WB API PNGs, not the original native-print PDFs.
- No local product barcode renderer was added.
- An original product PDF must still be obtained separately and imported. Its mapping remains unverified.
- Before dispatch, a missing supply QR remains a missing component; the tool does not dispatch to obtain it.
- UI download controls only report a browser download being started, never successful chat attachment.
- The downloader returns downloaded_for_review, never complete. Actual labels must be checked and attached.

For N one-unit orders, expect N shipment pages, N native product pages (when imported),
and 1 supply QR page after dispatch. Importing a mixed 2N-page document as product-only
is rejected by the downloader's page-count check.

## Checks

    python -m unittest -v

Synthetic local HTTP integration tests cover individual PDF downloads, credential-free
receipt redemption, expiration/one-use behavior, intact images, geometry, hashes,
missing QR, product mapping warnings, duplicate orders, malicious paths and file conflicts.
Real WB token validity and real chat attachment require a separate live check with authorized access.
