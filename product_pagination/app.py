"""CherryPy HTTP layer for snapshot-consistent product pagination.

Routes::

    GET  /                       small browser page with two filter tabs
    GET  /healthz                readiness probe
    GET  /api/products           open a list (first page) + issue a token
    GET  /api/next               fetch the token's next page
    GET  /api/admin/catalog      live catalog counts / generation
    POST /api/admin/add_product  operator: list a new product
    POST /api/admin/offline_product  operator: take a product offline

The JSON contract is intentionally small and stable so an external
verifier can drive the five guarantees with plain HTTP:

* every page response carries the snapshot ``total`` (constant for the
  whole traversal), ``generation`` and ``filter_fingerprint``;
* paging requires the opaque ``page_token`` returned by ``/api/products``;
  client-supplied ``page`` / ``offset`` values are never used;
* credential failures answer with the matching HTTP status and
  ``{"restart": true, ...}`` so the client re-opens the list.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import cherrypy

from .catalog import ProductCatalog
from .store import (
    PaginationCache,
    PaginationError,
    canonical_filter,
)


DEFAULT_PAGE_SIZE = 20
MAX_PAGE_SIZE = 100
DEFAULT_TTL_SECONDS = 3_600.0
DEFAULT_SEED_COUNT = 32_000

#: Default on-disk cache location when the caller does not choose one.
#: Override with ``PRODUCT_PAGINATION_DATA_DIR``.  The repository-local
#: default is git-ignored so runtime batches never enter the diff.
DEFAULT_DATA_DIR = Path(
    os.environ.get(
        'PRODUCT_PAGINATION_DATA_DIR',
        str(Path.cwd() / '.product_pagination_cache'),
    ),
)


def _json_body() -> dict[str, Any]:
    """Read a JSON object request body (empty body -> empty dict)."""
    raw = b''
    body = getattr(cherrypy.request, 'body', None)
    if body is not None and hasattr(body, 'read'):
        try:
            raw = body.read() or b''
        except Exception:
            raw = b''
    if not raw:
        return {}
    try:
        data = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _ApiBadRequest(f'request body is not valid JSON: {exc}') from exc
    if not isinstance(data, dict):
        raise _ApiBadRequest('request body must be a JSON object')
    return data


class _ApiBadRequest(Exception):
    status = 400
    code = 'bad_request'


def _write_json(payload: dict[str, Any], status: int = 200) -> bytes:
    cherrypy.response.status = status
    cherrypy.response.headers['Content-Type'] = (
        'application/json; charset=utf-8'
    )
    return json.dumps(payload, ensure_ascii=False).encode('utf-8')


def _error_payload(exc: Exception) -> tuple[dict[str, Any], int]:
    if isinstance(exc, PaginationError):
        return (
            {
                'ok': False,
                'error': exc.code,
                'message': str(exc),
                'restart': exc.restart,
            },
            exc.status,
        )
    if isinstance(exc, _ApiBadRequest):
        return (
            {
                'ok': False,
                'error': exc.code,
                'message': str(exc),
                'restart': False,
            },
            exc.status,
        )
    if isinstance(exc, (KeyError, ValueError)):
        return (
            {
                'ok': False,
                'error': 'invalid_request',
                'message': str(exc),
                'restart': False,
            },
            400,
        )
    raise exc


def _clamp_page_size(value: Any, default: int) -> int:
    if value in (None, ''):
        return default
    try:
        size = int(value)
    except (TypeError, ValueError) as exc:
        raise _ApiBadRequest('page_size must be an integer') from exc
    if size < 1 or size > MAX_PAGE_SIZE:
        raise _ApiBadRequest(
            f'page_size must be between 1 and {MAX_PAGE_SIZE}'
        )
    return size


def _page_payload(
    *,
    snapshot: Any,
    session: Any,
    token: str,
    page: int,
    items: list[dict[str, Any]],
    has_more: bool,
    opened: bool = False,
) -> dict[str, Any]:
    return {
        'ok': True,
        'opened': opened,
        'snapshot_id': snapshot.snapshot_id,
        'generation': snapshot.generation,
        'catalog_generation': snapshot.catalog_generation,
        'filter_fingerprint': snapshot.fingerprint,
        'filter': snapshot.filter,
        'page': page,
        'page_size': session.page_size,
        'total': snapshot.total,
        'count_returned': len(items),
        'items': items,
        'has_more': has_more,
        'page_token': token,
        'expires_at': session.expires_at,
        'restart': False,
    }


class AdminController:
    """Operator endpoints used to mutate the live catalog during checks."""

    def __init__(self, catalog: ProductCatalog) -> None:
        """Bind the live catalog that the admin endpoints mutate."""
        self._catalog = catalog

    @cherrypy.expose
    def catalog(self, **_kwargs: Any) -> bytes:
        return _write_json({'ok': True, **self._catalog.stats()})

    @cherrypy.expose
    def add_product(self, **kwargs: Any) -> bytes:
        data = _json_body()
        merged = {**kwargs, **data}
        product = self._catalog.add_product(
            name=str(merged.get('name', '')),
            category=str(merged.get('category', 'misc')),
            price_cents=merged.get('price_cents', 0),
            status=str(merged.get('status', 'onsale')),
            product_id=(str(merged['id']) if merged.get('id') else None),
        )
        return _write_json(
            {
                'ok': True,
                'product': product.to_dict(),
                'catalog_generation': self._catalog.generation,
            },
            status=201,
        )

    @cherrypy.expose
    def offline_product(self, **kwargs: Any) -> bytes:
        data = _json_body()
        merged = {**kwargs, **data}
        product_id = str(merged.get('id') or merged.get('product_id') or '')
        if not product_id:
            raise _ApiBadRequest("'id' is required")
        product = self._catalog.offline_product(product_id)
        return _write_json(
            {
                'ok': True,
                'product': product.to_dict(),
                'catalog_generation': self._catalog.generation,
            },
        )


class ApiController:
    """JSON API for opening lists and walking per-tab credentials."""

    def __init__(
        self,
        catalog: ProductCatalog,
        cache: PaginationCache,
        default_page_size: int = DEFAULT_PAGE_SIZE,
    ) -> None:
        """Wire the live catalog, the shared cache and the page size."""
        self._catalog = catalog
        self._cache = cache
        self._default_page_size = default_page_size
        self.admin = AdminController(catalog)

    @cherrypy.expose
    def products(
        self,
        status: str = 'onsale',
        category: str = 'all',
        keyword: str = '',
        page_size: Any = None,
        **_extra: Any,
    ) -> bytes:
        """Open a fresh list: freeze the filter snapshot and issue a token.

        Any client-supplied ``page`` / ``offset`` parameters are ignored;
        the first page is always page one of the new snapshot.
        """
        try:
            return self._open_products(status, category, keyword, page_size)
        except Exception as exc:
            return _error_response(exc)

    def _open_products(
        self,
        status: str,
        category: str,
        keyword: str,
        page_size: Any,
    ) -> bytes:
        """Freeze the current filter and return the first page payload."""
        flt = canonical_filter(status, category, keyword)
        size = _clamp_page_size(page_size, self._default_page_size)
        rows = self._catalog.freeze_filter(**flt)
        opening = self._cache.open_list(
            flt=flt,
            items=rows,
            catalog_generation=self._catalog.generation,
            page_size=size,
        )
        return _write_json(
            _page_payload(
                snapshot=opening.snapshot,
                session=opening.session,
                token=opening.token,
                page=1,
                items=opening.items,
                has_more=opening.has_more,
                opened=True,
            ),
        )

    @cherrypy.expose
    def next(
        self,
        page_token: str | None = None,
        status: str | None = None,
        category: str | None = None,
        keyword: str | None = None,
        **_extra: Any,
    ) -> bytes:
        """Fetch the next page for an issued credential."""
        try:
            return self._next_page(page_token, status, category, keyword)
        except Exception as exc:
            return _error_response(exc)

    def _next_page(
        self,
        page_token: str | None,
        status: str | None,
        category: str | None,
        keyword: str | None,
    ) -> bytes:
        """Advance the credential's cached position and return the page."""
        if not page_token:
            raise _ApiBadRequest('page_token is required')
        request_filter = None
        if any(value is not None for value in (status, category, keyword)):
            request_filter = canonical_filter(
                status or 'onsale',
                category or 'all',
                keyword or '',
            )
        result = self._cache.get_page(
            page_token,
            request_filter=request_filter,
        )
        return _write_json(
            _page_payload(
                snapshot=result.snapshot,
                session=result.session,
                token=result.token,
                page=result.page,
                items=result.items,
                has_more=result.has_more,
            ),
        )


def _error_response(exc: Exception) -> bytes:
    """Translate a domain/request error into the JSON error envelope."""
    payload, http_status = _error_payload(exc)
    return _write_json(payload, status=http_status)


class ProductListRoot:
    """Root CherryPy controller: the HTML page, probe and JSON API."""

    def __init__(
        self,
        catalog: ProductCatalog | None = None,
        cache: PaginationCache | None = None,
        *,
        data_dir: str | Path | None = None,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        page_size: int = DEFAULT_PAGE_SIZE,
        seed_count: int = DEFAULT_SEED_COUNT,
    ) -> None:
        """Build the root controller with a catalog and pagination cache.

        When neither ``catalog`` nor ``cache`` is supplied a deterministic
        demo catalog and the default on-disk cache are created, which is
        what the ``python -m product_pagination`` entry point uses.
        """
        self._catalog = (
            catalog
            if catalog is not None
            else ProductCatalog.demo_seed(
                seed_count,
            )
        )
        if cache is None:
            cache_dir = (
                Path(data_dir) if data_dir is not None else DEFAULT_DATA_DIR
            )
            cache = PaginationCache(
                cache_dir,
                ttl_seconds=ttl_seconds,
                page_size=page_size,
            )
        self._cache = cache
        self.api = ApiController(self._catalog, self._cache, page_size)

    @cherrypy.expose
    def index(self) -> bytes:
        cherrypy.response.headers['Content-Type'] = 'text/html; charset=utf-8'
        return HTML_PAGE.encode('utf-8')

    @cherrypy.expose
    def healthz(self) -> bytes:
        return _write_json({'ok': True, 'service': 'product-pagination'})

    @property
    def catalog(self) -> ProductCatalog:
        return self._catalog

    @property
    def cache(self) -> PaginationCache:
        return self._cache


def create_app(
    catalog: ProductCatalog | None = None,
    cache: PaginationCache | None = None,
    *,
    data_dir: str | Path | None = None,
    ttl_seconds: float = DEFAULT_TTL_SECONDS,
    page_size: int = DEFAULT_PAGE_SIZE,
    seed_count: int = DEFAULT_SEED_COUNT,
) -> ProductListRoot:
    """Build the root controller (a WSGI-applicable CherryPy tree)."""
    return ProductListRoot(
        catalog=catalog,
        cache=cache,
        data_dir=data_dir,
        ttl_seconds=ttl_seconds,
        page_size=page_size,
        seed_count=seed_count,
    )


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>商品列表 · 快照分页</title>
<style>
  :root { color-scheme: light; }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: -apple-system, "Segoe UI", "PingFang SC",
         "Microsoft YaHei", sans-serif; background: #f5f6f8; color: #1f2430; }
  header { background: #1f3a5f; color: #fff; padding: 16px 24px; }
  header h1 { margin: 0 0 4px; font-size: 20px; }
  header p { margin: 0; font-size: 13px; opacity: .82; }
  .bar { display: flex; flex-wrap: wrap; gap: 10px; align-items: center;
         padding: 14px 24px; background: #fff; border-bottom: 1px solid #e3e6ec; }
  .tabs { display: flex; gap: 4px; background: #eef1f6; border-radius: 8px; padding: 4px; }
  .tab { border: 0; background: transparent; padding: 8px 18px; border-radius: 6px;
         font-size: 14px; cursor: pointer; color: #55607a; }
  .tab.active { background: #fff; color: #1f3a5f; font-weight: 600;
                box-shadow: 0 1px 3px rgba(20,40,80,.18); }
  select, input[type=search] { padding: 8px 10px; border: 1px solid #ccd3e0;
         border-radius: 6px; font-size: 14px; background: #fff; }
  button.action { padding: 8px 16px; border: 0; border-radius: 6px;
         background: #2f6fed; color: #fff; font-size: 14px; cursor: pointer; }
  button.action:disabled { background: #9db4e8; cursor: wait; }
  .meta { margin-left: auto; font-size: 13px; color: #55607a; }
  .meta b { color: #1f3a5f; }
  main { padding: 18px 24px 60px; max-width: 1100px; margin: 0 auto; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
          gap: 14px; }
  .card { background: #fff; border: 1px solid #e3e6ec; border-radius: 10px;
          padding: 14px; }
  .card .pid { font-size: 12px; color: #8a93a8; }
  .card .name { font-size: 15px; font-weight: 600; margin: 6px 0 8px;
                min-height: 42px; line-height: 1.4; }
  .card .row { display: flex; justify-content: space-between; align-items: center; }
  .price { color: #d83a34; font-weight: 700; }
  .tag { font-size: 12px; padding: 2px 8px; border-radius: 999px;
         background: #e8f0fe; color: #2f6fed; }
  .tag.offshelf { background: #f1f1f3; color: #8a93a8; }
  .footer { text-align: center; margin-top: 26px; }
  .notice { display: none; margin: 0 24px; padding: 10px 14px; border-radius: 8px;
            font-size: 13px; }
  .notice.error { display: block; background: #fdecea; color: #b3261e;
                  border: 1px solid #f5c6c2; }
  .notice.info { display: block; background: #e8f0fe; color: #1f4fa8;
                 border: 1px solid #c7d9f8; }
  .hidden { display: none !important; }
</style>
</head>
<body>
<header>
  <h1>商品列表</h1>
  <p>翻页读取同一份只读快照：总数不随翻页变化，重启后可续翻，凭据绑定快照代次与筛选指纹。</p>
</header>
<div class="bar">
  <div class="tabs" role="tablist">
    <button class="tab active" data-tab="onsale" role="tab">在售商品</button>
    <button class="tab" data-tab="all" role="tab">全部商品</button>
  </div>
  <select id="category" aria-label="分类">
    <option value="all">全部分类</option>
    <option value="digital">数码</option>
    <option value="home">家居</option>
    <option value="food">食品</option>
    <option value="clothing">服饰</option>
    <option value="books">图书</option>
  </select>
  <input id="keyword" type="search" placeholder="搜索商品名" size="16">
  <button class="action" id="searchBtn">应用筛选</button>
  <span class="meta" id="meta"></span>
</div>
<div class="notice" id="notice"></div>
<main>
  <div class="grid" id="grid"></div>
  <div class="footer">
    <button class="action" id="moreBtn">加载更多</button>
    <p class="meta" id="progress" style="margin-top:10px"></p>
  </div>
</main>
<script>
'use strict';

const TAB_FILTERS = {
  onsale: { status: 'onsale' },
  all: { status: 'all' },
};

const states = {};
let activeTab = 'onsale';
states.onsale = freshState('onsale');
states.all = freshState('all');

function freshState(tab) {
  return {
    tab,
    filter: { ...TAB_FILTERS[tab], category: 'all', keyword: '' },
    token: null,
    snapshotId: null,
    generation: null,
    fingerprint: null,
    total: null,
    page: 0,
    items: [],
    hasMore: true,
    loading: false,
    finished: false,
  };
}

const grid = document.getElementById('grid');
const meta = document.getElementById('meta');
const progress = document.getElementById('progress');
const moreBtn = document.getElementById('moreBtn');
const notice = document.getElementById('notice');
const categorySel = document.getElementById('category');
const keywordInput = document.getElementById('keyword');

function showNotice(text, kind) {
  notice.textContent = text || '';
  notice.className = 'notice' + (text ? ' ' + (kind || 'info') : '');
}

function syncUrl() {
  const s = states[activeTab];
  const params = new URLSearchParams();
  params.set('tab', activeTab);
  params.set('status', s.filter.status);
  if (s.filter.category && s.filter.category !== 'all') params.set('category', s.filter.category);
  if (s.filter.keyword) params.set('keyword', s.filter.keyword);
  // 注意：地址栏永远不写 page / offset，翻页位置只保存在服务端缓存里。
  window.history.replaceState(null, '', '?' + params.toString());
}

function render() {
  const s = states[activeTab];
  grid.innerHTML = '';
  for (const product of s.items) {
    const card = document.createElement('div');
    card.className = 'card';
    const off = product.status === 'offshelf';
    card.innerHTML =
      '<div class="pid">' + product.id + ' · ' + product.category + '</div>' +
      '<div class="name"></div>' +
      '<div class="row"><span class="price">¥' + (product.price_cents / 100).toFixed(2) + '</span>' +
      '<span class="tag' + (off ? ' offshelf' : '') + '">' + (off ? '已下架' : '在售') + '</span></div>';
    card.querySelector('.name').textContent = product.name;
    grid.appendChild(card);
  }
  if (s.total !== null) {
    meta.innerHTML = '快照代次 <b>' + s.generation + '</b> · 筛选指纹 <b>' +
      String(s.fingerprint || '').slice(0, 10) + '</b> · 共 <b>' + s.total + '</b> 件';
  } else {
    meta.textContent = '';
  }
  progress.textContent = s.total === null ? '' :
    '已加载 ' + s.items.length + ' / ' + s.total + ' 条（第 ' + s.page + ' 页）';
  moreBtn.disabled = s.loading || s.finished || !s.hasMore;
  moreBtn.textContent = s.loading ? '加载中…' : (s.finished || !s.hasMore ? '已经到底啦' : '加载更多');
  syncUrl();
}

async function getJson(url) {
  const response = await fetch(url, { headers: { 'Accept': 'application/json' } });
  let payload = null;
  try { payload = await response.json(); } catch (err) { payload = null; }
  return { status: response.status, payload };
}

function applyPage(s, data, replace) {
  s.token = data.page_token;
  s.snapshotId = data.snapshot_id;
  s.generation = data.generation;
  s.fingerprint = data.filter_fingerprint;
  s.total = data.total;
  s.page = data.page;
  s.hasMore = !!data.has_more;
  if (replace) {
    s.items = data.items.slice();
  } else {
    const seen = new Set(s.items.map((p) => p.id));
    for (const item of data.items) {
      if (!seen.has(item.id)) { s.items.push(item); seen.add(item.id); }
    }
  }
  if (!s.hasMore) s.finished = true;
}

async function openTab(tab) {
  const s = states[tab];
  s.loading = true;
  showNotice('');
  render();
  const params = new URLSearchParams({
    status: s.filter.status,
    category: s.filter.category || 'all',
    keyword: s.filter.keyword || '',
    page_size: '20',
  });
  const { status, payload } = await getJson('/api/products?' + params.toString());
  s.loading = false;
  if (status !== 200 || !payload || !payload.ok) {
    showNotice('列表打开失败：' + ((payload && payload.message) || status) + '，请重试。', 'error');
    render();
    return;
  }
  applyPage(s, payload, true);
  render();
}

async function loadMore() {
  const s = states[activeTab];
  if (s.loading || s.finished || !s.token) return;
  s.loading = true;
  showNotice('');
  render();
  const { status, payload } = await getJson('/api/next?page_token=' + encodeURIComponent(s.token));
  s.loading = false;
  if (status === 200 && payload && payload.ok) {
    applyPage(s, payload, false);
    render();
    return;
  }
  if (payload && payload.restart) {
    showNotice('翻页凭据已失效或与筛选不匹配（' + (payload.error || 'mismatch') +
      '），已按当前筛选重新打开列表。', 'info');
    s.token = null;
    await openTab(activeTab);
  } else {
    showNotice('加载失败：' + ((payload && payload.message) || status) + '，可重试。', 'error');
    render();
  }
}

document.querySelectorAll('.tab').forEach((btn) => {
  btn.addEventListener('click', () => {
    const tab = btn.dataset.tab;
    if (tab === activeTab) return;
    activeTab = tab;
    document.querySelectorAll('.tab').forEach((b) => b.classList.toggle('active', b === btn));
    const s = states[tab];
    categorySel.value = s.filter.category || 'all';
    keywordInput.value = s.filter.keyword || '';
    if (!s.token && !s.loading) { openTab(tab); } else { render(); }
  });
});

document.getElementById('searchBtn').addEventListener('click', () => {
  const s = states[activeTab];
  s.filter.category = categorySel.value;
  s.filter.keyword = keywordInput.value.trim();
  s.finished = false;
  openTab(activeTab);
});

keywordInput.addEventListener('keydown', (event) => {
  if (event.key === 'Enter') { document.getElementById('searchBtn').click(); }
});

moreBtn.addEventListener('click', loadMore);

openTab(activeTab);
</script>
</body>
</html>
"""
