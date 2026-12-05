# Product list pagination — snapshot + credential cache

A self-contained CherryPy application that fixes the classic
offset-pagination drift on a mutating product catalog.  It is the
reference implementation for the "商品列表路由分页" scenario and ships
with a pytest suite at `cherrypy/test/test_product_pagination.py`.

## The model

The old page-number routing mixed three things that must stay separate:
the current live catalog, the client-controlled page number, and each
tab's position.  This implementation splits them:

- **Snapshot** (`product_pagination/store.py:Snapshot`): opening a list
  freezes the filtered, ordered product rows into an immutable,
  checksummed batch record on disk.  Every page of a traversal reads the
  same snapshot, so operators adding/removing products mid-paging cannot
  duplicate row 21 or skip a row.  The response `total` is the snapshot
  total and stays constant on every page.
- **Credential / session** (`PageSession` + signed `page_token`): each
  list open (each browser tab) gets its own opaque HMAC-signed token.
  The token binds the session to a `snapshot_id`, a monotonic snapshot
  `generation` and a `filter_fingerprint`.  The actual offset lives only
  in the one `PaginationCache`; clients never send `page`/`offset`.
  Tampered, expired or filter-mismatched credentials get
  `401/409/410` with `"restart": true` and the client re-opens the list.
- **One cache on disk**: `PaginationCache` owns
  `<data_dir>/journal/snapshots.jsonl` and `sessions.jsonl` (append-only
  JSON batch records with CRCs), the cross-process lock and the persisted
  HMAC secret (`secret.key`).  Replaying the journals on startup restores
  snapshots and every tab's position, so a process restart resumes the
  exact next page with the same token.  A torn/corrupt journal line is
  skipped and recorded in `recovery_warnings`.
- **Two tabs**: two opens of the same filter against the same catalog
  generation reuse one snapshot (same total) but create two sessions
  with independent offsets.  Different filters have different
  fingerprints and snapshots and never share state.

## HTTP API

All endpoints return JSON (`/` returns the demo HTML page; `/healthz`
is a readiness probe).

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/api/products?status=onsale&category=all&keyword=&page_size=20` | Open a list: create/reuse the filter snapshot, create a tab session, return page 1 and `page_token` |
| `GET` | `/api/next?page_token=...` | Advance that session by one page from the cached position |
| `GET` | `/api/admin/catalog` | Live catalog counts and `generation` |
| `POST` | `/api/admin/add_product` | Operator add (`{"name": "...", "category": "digital", "price_cents": 1999, "status": "onsale", "id": "P900001"}`) |
| `POST` | `/api/admin/offline_product` | Operator take offline (`{"id": "P000001"}`) |

Page responses contain `ok`, `snapshot_id`, `generation`,
`catalog_generation`, `filter_fingerprint`, `filter`, `page`,
`page_size`, `total`, `items`, `has_more`, `page_token`, `expires_at`
and `restart`.  Error responses use the same envelope with
`error` in (`credential_invalid`, `credential_expired`,
`credential_mismatch`, `filter_fingerprint_mismatch`, `bad_request`)
and HTTP status `401/410/409/400`.

Filter parameters sent to `/api/next` are only used for fingerprint
cross-checking; the position is never taken from query parameters.

## Run the demo

From the repository root (CherryPy and its dependencies must be
importable, e.g. `pip install -e .` or a venv with `cheroot` etc.):

```bash
python -m product_pagination --port 8090 --seed-count 25 \
  --data-dir /tmp/product-pagination-demo
```

Then open <http://127.0.0.1:8090/> or drive the JSON API with `curl`.
`PRODUCT_PAGINATION_DATA_DIR`, `PRODUCT_DEMO_COUNT`, `PP_HOST` and
`PP_PORT` configure defaults.  The default data directory is
`./.product_pagination_cache` (git-ignored).

## Use as a library

```python
from product_pagination import ProductCatalog, PaginationCache
from product_pagination.app import create_app
import cherrypy

catalog = ProductCatalog.demo_seed(25)  # small deterministic set
cache = PaginationCache('/tmp/my-pagination')  # persisted batch cache
root = create_app(catalog=catalog, cache=cache, page_size=20)
cherrypy.quickstart(root, '/')
```

For in-process checks without HTTP, call `cache.open_list(...)` and
`cache.get_page(token)` directly; constructing a second
`PaginationCache` over the same directory simulates a process restart.

## Tests

```bash
pytest -q -o addopts='' cherrypy/test/test_product_pagination.py
```

The suite covers frozen-snapshot completeness under mid-paging
mutations, stable totals, per-tab isolation, restart recovery from the
journal, token tampering / filter cross-use / expiry, journal
corruption recovery, and the live HTTP behavior through a real
CherryPy/cheroot server (including a server restart with the same data
directory).
