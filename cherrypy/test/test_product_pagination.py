"""Behavioral contract for the snapshot-consistent product pagination.

These tests drive the public cache API and a real CherryPy/cheroot HTTP
server.  They encode the five acceptance guarantees from the task:

1. mid-paging catalog mutations never duplicate or skip rows;
2. the total is the snapshot total and never changes between pages;
3. two tabs of the same filter have independent positions and share one
   consistent snapshot/total, while different filters stay isolated;
4. a process restart (new cache + new server over the same data dir)
   resumes at the exact next page with the same credential;
5. tampered / cross-filter credentials and hand-edited page parameters
   are rejected and force a restart instead of leaking another list.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

import pytest
from cheroot.wsgi import Server as CherootServer

import cherrypy

from product_pagination import (
    CredentialExpired,
    CredentialInvalid,
    CredentialMismatch,
    FilterFingerprintMismatch,
    PaginationCache,
    Product,
    ProductCatalog,
    canonical_filter,
)
from product_pagination.app import create_app


PAGE_SIZE = 20


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_catalog(
    count: int, *, off_shelf_ids: set[str] | None = None
) -> ProductCatalog:
    off_shelf_ids = off_shelf_ids or set()
    products = [
        Product(
            id=f'P{seq:06d}',
            name=f'商品 {seq:06d}',
            category=('digital' if seq % 2 else 'home'),
            price_cents=1000 + seq * 10,
            status=(
                'offshelf' if f'P{seq:06d}' in off_shelf_ids else 'onsale'
            ),
            seq=seq,
        )
        for seq in range(1, count + 1)
    ]
    return ProductCatalog(products)


def collect_all_pages(
    cache: PaginationCache, token: str
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for _ in range(10_000):
        result = cache.get_page(token)
        items.extend(result.items)
        if not result.has_more:
            return items
    raise AssertionError('paging did not terminate')


class HttpServer:
    """Minimal isolated CherryPy-over-cheroot server on an ephemeral port."""

    def __init__(self, root: Any) -> None:
        application = cherrypy.Application(root)
        port = _free_port()
        self.server = CherootServer(('127.0.0.1', port), application)
        self.thread = threading.Thread(target=self.server.start, daemon=True)
        self.thread.start()
        self.base_url = f'http://127.0.0.1:{port}'
        deadline = time.time() + 10
        last_error = ''
        while time.time() < deadline:
            try:
                status, _ = http_get(f'{self.base_url}/healthz')
                if status == 200:
                    return
                last_error = f'healthz returned {status}'
            except OSError as exc:
                last_error = repr(exc)
            time.sleep(0.05)
        self.stop()
        raise RuntimeError(f'test server did not become ready: {last_error}')

    def stop(self) -> None:
        try:
            self.server.stop()
        except Exception:
            pass
        self.thread.join(timeout=5)


def _free_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return int(sock.getsockname()[1])


def http_get(url: str) -> tuple[int, dict[str, Any] | None]:
    request = urllib.request.Request(
        url,
        headers={'Accept': 'application/json'},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            body = response.read().decode('utf-8')
            return response.status, json.loads(body) if body else None
    except urllib.error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, {'raw': body}


def http_post(url: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode('utf-8')
    request = urllib.request.Request(
        url,
        data=data,
        headers={
            'Content-Type': 'application/json',
            'Accept': 'application/json',
        },
        method='POST',
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read().decode('utf-8'))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode('utf-8'))


def open_first_page(
    base_url: str,
    *,
    status: str = 'onsale',
    category: str = 'all',
    keyword: str = '',
    page_size: int = PAGE_SIZE,
) -> tuple[int, dict[str, Any]]:
    query = (
        f'/api/products?status={status}&category={category}'
        f'&keyword={urllib.parse.quote(keyword)}&page_size={page_size}'
    )
    return http_get(base_url + query)


# ---------------------------------------------------------------------------
# Cache-level guarantees
# ---------------------------------------------------------------------------


def test_snapshot_traversal_is_complete_and_unique_under_mutation(tmp_path):
    catalog = make_catalog(25)
    cache = PaginationCache(tmp_path / 'cache', page_size=PAGE_SIZE)
    flt = canonical_filter('onsale')
    frozen = catalog.freeze_filter(**flt)
    assert len(frozen) == 25

    opening = cache.open_list(
        flt=flt,
        items=frozen,
        catalog_generation=catalog.generation,
        page_size=PAGE_SIZE,
    )
    first_page_ids = [item['id'] for item in opening.items]
    assert first_page_ids == [f'P{seq:06d}' for seq in range(25, 5, -1)]
    # Opening serves page 1 and records the advanced position, so the next
    # cache call returns page 2.
    assert opening.session.offset == PAGE_SIZE

    # Operators act after the first page was read: two new arrivals land
    # at the front of the newest-first order and one first-page item is
    # taken offline.  Naive offset paging would now drift.
    catalog.add_product('刚上架的新品 A', product_id='P900001')
    catalog.add_product('刚上架的新品 B', product_id='P900002')
    catalog.offline_product('P000025')
    assert catalog.generation == 4

    remaining = collect_all_pages(cache, opening.token)
    all_ids = first_page_ids + [item['id'] for item in remaining]

    assert len(all_ids) == 25
    assert len(set(all_ids)) == 25  # no duplicated row (e.g. row 21 twice)
    assert set(all_ids) == {
        product['id'] for product in frozen
    }  # nothing lost

    # The frozen snapshot still reports the old total and old rows.
    final_result = _drain_to_end(cache, opening.token)
    assert final_result.snapshot.total == 25
    assert final_result.snapshot.catalog_generation == 1

    # The session is already at the end; another call yields no new rows.
    extra = cache.get_page(opening.token)
    assert extra.items == [] and extra.has_more is False


def _drain_to_end(cache: PaginationCache, token: str):
    result = cache.get_page(token)
    while result.has_more:
        result = cache.get_page(token)
    return result


def test_total_is_constant_across_every_page(tmp_path):
    catalog = make_catalog(45)
    cache = PaginationCache(tmp_path / 'cache', page_size=PAGE_SIZE)
    flt = canonical_filter()
    frozen = catalog.freeze_filter(**flt)
    opening = cache.open_list(
        flt=flt,
        items=frozen,
        catalog_generation=catalog.generation,
        page_size=PAGE_SIZE,
    )
    totals = [opening.snapshot.total]
    result = cache.get_page(opening.token)
    totals.append(result.snapshot.total)
    while result.has_more:
        result = cache.get_page(opening.token)
        totals.append(result.snapshot.total)
    assert totals == [45] * len(totals)
    assert result.page == 3


def test_two_tabs_same_filter_share_snapshot_but_not_position(tmp_path):
    catalog = make_catalog(45)
    cache = PaginationCache(tmp_path / 'cache', page_size=PAGE_SIZE)
    flt = canonical_filter('onsale')
    frozen = catalog.freeze_filter(**flt)

    tab_a = cache.open_list(
        flt=flt,
        items=frozen,
        catalog_generation=catalog.generation,
        page_size=PAGE_SIZE,
    )
    tab_b = cache.open_list(
        flt=flt,
        items=frozen,
        catalog_generation=catalog.generation,
        page_size=PAGE_SIZE,
    )

    # Same filter + same catalog generation -> one shared snapshot/total.
    assert tab_a.snapshot.snapshot_id == tab_b.snapshot.snapshot_id
    assert tab_a.snapshot.total == tab_b.snapshot.total == 45
    # But each tab owns its own session and position.
    assert tab_a.session.session_id != tab_b.session.session_id
    assert tab_a.token != tab_b.token

    page_a2 = cache.get_page(tab_a.token)
    assert page_a2.page == 2
    page_b2 = cache.get_page(tab_b.token)
    assert page_b2.page == 2

    page_a3 = cache.get_page(tab_a.token)
    assert page_a3.page == 3
    assert [item['id'] for item in page_a3.items] == [
        f'P{seq:06d}' for seq in range(5, 0, -1)
    ]
    # Tab B is still on page 2's position state: its next call returns
    # page 3 as well (independent offset, identical frozen data).
    page_b3 = cache.get_page(tab_b.token)
    assert page_b3.page == 3
    assert [item['id'] for item in page_b3.items] == [
        item['id'] for item in page_a3.items
    ]


def test_different_filters_have_separate_snapshots(tmp_path):
    catalog = make_catalog(30, off_shelf_ids={'P000001', 'P000002'})
    cache = PaginationCache(tmp_path / 'cache', page_size=PAGE_SIZE)
    onsale = canonical_filter('onsale')
    offshelf = canonical_filter('offshelf')

    opening_on = cache.open_list(
        flt=onsale,
        items=catalog.freeze_filter(**onsale),
        catalog_generation=catalog.generation,
        page_size=PAGE_SIZE,
    )
    opening_off = cache.open_list(
        flt=offshelf,
        items=catalog.freeze_filter(**offshelf),
        catalog_generation=catalog.generation,
        page_size=PAGE_SIZE,
    )
    assert opening_on.snapshot.fingerprint != opening_off.snapshot.fingerprint
    assert opening_on.snapshot.total == 28
    assert opening_off.snapshot.total == 2


def test_restart_restores_position_and_keeps_token_valid(tmp_path):
    data_dir = tmp_path / 'cache'
    catalog = make_catalog(45)
    flt = canonical_filter()
    frozen = catalog.freeze_filter(**flt)

    cache1 = PaginationCache(data_dir, page_size=PAGE_SIZE)
    opening = cache1.open_list(
        flt=flt,
        items=frozen,
        catalog_generation=catalog.generation,
        page_size=PAGE_SIZE,
    )
    cache1.get_page(opening.token)  # page 2, offset -> 40
    token = opening.token
    snapshot_id = opening.snapshot.snapshot_id
    del cache1

    # Simulate a process restart: fresh cache over the same batch dir.
    cache2 = PaginationCache(data_dir, page_size=PAGE_SIZE)
    assert cache2.stats()['snapshots'] == 1
    assert cache2.stats()['sessions'] == 1
    restored = cache2._sessions[opening.session.session_id]
    assert restored.offset == 40
    assert snapshot_id in cache2._snapshots

    page3 = cache2.get_page(token)  # same signed token still verifies
    assert page3.page == 3
    assert [item['id'] for item in page3.items] == [
        f'P{seq:06d}' for seq in range(5, 0, -1)
    ]
    assert page3.has_more is False


def test_tampered_token_and_cross_filter_request_are_rejected(tmp_path):
    catalog = make_catalog(45)
    cache = PaginationCache(tmp_path / 'cache', page_size=PAGE_SIZE)
    flt_a = canonical_filter('onsale')
    flt_b = canonical_filter('offshelf')
    opening_a = cache.open_list(
        flt=flt_a,
        items=catalog.freeze_filter(**flt_a),
        catalog_generation=catalog.generation,
        page_size=PAGE_SIZE,
    )
    opening_b = cache.open_list(
        flt=flt_b,
        items=catalog.freeze_filter(**flt_b),
        catalog_generation=catalog.generation,
        page_size=PAGE_SIZE,
    )

    with pytest.raises(CredentialInvalid):
        cache.get_page('pt-not-a-real-token')

    body, signature = opening_a.token.split('.', 1)
    tampered = f'{body[:-2]}AA.{signature}'
    with pytest.raises(CredentialInvalid):
        cache.get_page(tampered)

    # Credential A presented together with filter B's fingerprint context.
    with pytest.raises(FilterFingerprintMismatch):
        cache.get_page(opening_a.token, request_filter=flt_b)

    # Credential B cannot ride A's filter either.
    with pytest.raises(FilterFingerprintMismatch):
        cache.get_page(opening_b.token, request_filter=flt_a)

    # A mismatched attempt must not advance the session position.
    page = cache.get_page(opening_a.token)
    assert page.page == 2

    # A token whose bound generation record was swapped is a mismatch.
    payload = json.loads(
        __import__('base64').urlsafe_b64decode(
            body + '=' * (-len(body) % 4),
        )
    )
    payload['fp'] = opening_b.snapshot.fingerprint
    forged_body = (
        __import__('base64')
        .urlsafe_b64encode(
            json.dumps(
                payload, sort_keys=True, separators=(',', ':')
            ).encode(),
        )
        .rstrip(b'=')
        .decode()
    )
    with pytest.raises(CredentialInvalid):  # re-signed? no -> bad signature
        cache.get_page(f'{forged_body}.{signature}')

    # A correctly signed token whose binding fields point at another
    # generation/fingerprint is a credential mismatch, not a silent swap.
    rebound = cache.codec.issue(
        {
            'v': 1,
            'sid': opening_a.session.session_id,
            'snap': opening_a.snapshot.snapshot_id,
            'gen': opening_a.snapshot.generation + 999,
            'fp': opening_b.snapshot.fingerprint,
            'exp': int(time.time()) + 3_600,
        }
    )
    with pytest.raises(CredentialMismatch):
        cache.get_page(rebound)


def test_expired_credential_forces_restart(tmp_path):
    cache = PaginationCache(
        tmp_path / 'cache', ttl_seconds=0.01, page_size=PAGE_SIZE
    )
    opening = cache.open_list(
        flt=canonical_filter(),
        items=[{'id': 'X1'}],
        catalog_generation=1,
        page_size=PAGE_SIZE,
    )
    time.sleep(0.05)
    with pytest.raises(CredentialExpired):
        cache.get_page(opening.token)


def test_corrupt_journal_tail_is_skipped_but_valid_state_survives(tmp_path):
    data_dir = tmp_path / 'cache'
    cache = PaginationCache(data_dir, page_size=PAGE_SIZE)
    opening = cache.open_list(
        flt=canonical_filter(),
        items=[{'id': f'P{i:03d}'} for i in range(45)],
        catalog_generation=1,
        page_size=PAGE_SIZE,
    )
    cache.get_page(opening.token)  # advances session journal

    session_journal = data_dir / 'journal' / 'sessions.jsonl'
    with session_journal.open('a', encoding='utf-8') as handle:
        handle.write(
            '{"v":1,"kind":"session-batch","records": [{"session_id":'
        )

    recovered = PaginationCache(data_dir, page_size=PAGE_SIZE)
    assert recovered.recovery_warnings, 'torn tail should be reported'
    page = recovered.get_page(opening.token)
    assert page.page == 3
    assert [item['id'] for item in page.items] == [
        f'P{i:03d}' for i in range(40, 45)
    ]


# ---------------------------------------------------------------------------
# HTTP end-to-end guarantees
# ---------------------------------------------------------------------------


def test_http_full_scenario_mutation_tabs_tamper_restart(tmp_path):
    data_dir = tmp_path / 'http-cache'
    catalog = make_catalog(45)
    root = create_app(
        catalog=catalog,
        cache=PaginationCache(data_dir, page_size=PAGE_SIZE),
        page_size=PAGE_SIZE,
    )
    server = HttpServer(root)
    base = server.base_url
    try:
        status, health = http_get(f'{base}/healthz')
        assert status == 200 and health['ok'] is True

        status, page1 = open_first_page(base)
        assert status == 200 and page1['ok'] is True
        assert page1['total'] == 45
        assert page1['page'] == 1
        assert [item['id'] for item in page1['items']] == [
            f'P{seq:06d}' for seq in range(45, 25, -1)
        ]
        token = page1['page_token']
        snapshot_total = page1['total']

        # A second browser tab opens the same filter: same snapshot total,
        # independent credential/position.
        status, tab2 = open_first_page(base)
        assert status == 200
        assert tab2['snapshot_id'] == page1['snapshot_id']
        assert tab2['total'] == snapshot_total
        assert tab2['page_token'] != token

        # Operations add two products and take one of page 1 offline.
        status, added_a = http_post(
            f'{base}/api/admin/add_product',
            {
                'name': '运营新上架 A',
                'id': 'P900001',
                'category': 'digital',
            },
        )
        assert status == 201 and added_a['product']['id'] == 'P900001'
        status, added_b = http_post(
            f'{base}/api/admin/add_product',
            {
                'name': '运营新上架 B',
                'id': 'P900002',
                'category': 'home',
            },
        )
        assert status == 201
        status, offline = http_post(
            f'{base}/api/admin/offline_product',
            {
                'id': 'P000045',
            },
        )
        assert status == 200 and offline['product']['status'] == 'offshelf'
        status, live = http_get(f'{base}/api/admin/catalog')
        assert status == 200
        assert live['generation'] == 4
        assert live['onsale'] == 46  # 45 - 1 offline + 2 added

        # Continue the original tab through the mutation: exactly the
        # frozen remaining rows, no duplicate #21, no missing row.
        seen_ids = [item['id'] for item in page1['items']]
        page_number = 1
        current_token = token
        while True:
            status, page = http_get(
                f'{base}/api/next?page_token={urllib.parse.quote(current_token)}',
            )
            assert status == 200, page
            assert page['total'] == snapshot_total  # total never moves
            page_number += 1
            seen_ids.extend(item['id'] for item in page['items'])
            if not page['has_more']:
                break
        assert page_number == 3
        assert len(seen_ids) == 45
        assert len(set(seen_ids)) == 45
        assert 'P000021' in seen_ids  # the row that used to repeat
        assert 'P000001' in seen_ids  # the row the old drift lost

        # A fresh open after the mutation sees the new catalog generation.
        status, fresh = open_first_page(base)
        assert status == 200
        assert fresh['total'] == 46
        assert fresh['catalog_generation'] == 4
        assert fresh['snapshot_id'] != page1['snapshot_id']

        # Hand-edited address-bar style parameters cannot drive paging.
        status, missing = http_get(f'{base}/api/next?page=2&offset=20')
        assert status == 400 and missing['error'] == 'bad_request'

        # Tampered token -> 401 with restart flag.
        status, tampered = http_get(
            f'{base}/api/next?page_token={urllib.parse.quote(token + "x")}',
        )
        assert status == 401
        assert tampered['restart'] is True

        # Reusing the old token together with another filter's params is
        # rejected as a fingerprint mismatch.
        status, cross = http_get(
            f'{base}/api/next?page_token={urllib.parse.quote(tab2["page_token"])}'
            '&status=offshelf',
        )
        assert status == 409
        assert cross['error'] == 'filter_fingerprint_mismatch'
        assert cross['restart'] is True

        # The tab-2 credential itself still pages normally on its own filter.
        status, tab2_next = http_get(
            f'{base}/api/next?page_token={urllib.parse.quote(tab2["page_token"])}',
        )
        assert status == 200 and tab2_next['page'] == 2
        assert tab2_next['total'] == 45
    finally:
        server.stop()

    # -- Restart the whole server against the same persisted cache ------
    restarted_catalog = make_catalog(45)  # same deterministic seed
    restarted_root = create_app(
        catalog=restarted_catalog,
        cache=PaginationCache(data_dir, page_size=PAGE_SIZE),
        page_size=PAGE_SIZE,
    )
    server2 = HttpServer(restarted_root)
    try:
        # tab2 opened page one (offset 20) and then fetched page two
        # (offset 40) before the restart; the persisted position resumes
        # at page three with the same signed token.
        status, resumed = http_get(
            f'{server2.base_url}/api/next'
            f'?page_token={urllib.parse.quote(tab2["page_token"])}',
        )
        assert status == 200, resumed
        assert resumed['page'] == 3
        assert resumed['total'] == 45
        assert [item['id'] for item in resumed['items']] == [
            f'P{seq:06d}' for seq in range(5, 0, -1)
        ]
        assert resumed['has_more'] is False
    finally:
        server2.stop()


def test_html_page_and_unknown_route(tmp_path):
    root = create_app(
        catalog=make_catalog(5),
        cache=PaginationCache(tmp_path / 'cache', page_size=PAGE_SIZE),
    )
    server = HttpServer(root)
    try:
        with urllib.request.urlopen(
            f'{server.base_url}/', timeout=10
        ) as response:
            html = response.read().decode('utf-8')
            assert response.status == 200
            assert '商品列表' in html
            assert '加载更多' in html
        status, _ = http_get(f'{server.base_url}/no-such-route')
        assert status in (404, 400)
    finally:
        server.stop()


def test_cli_module_starts_and_serves(tmp_path):
    import subprocess
    import sys
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]

    data_dir = tmp_path / 'cli-cache'
    log_path = tmp_path / 'cli-demo.log'
    log_handle = log_path.open('w', encoding='utf-8')
    process = subprocess.Popen(
        [
            sys.executable,
            '-m',
            'product_pagination',
            '--host',
            '127.0.0.1',
            '--port',
            str(port),
            '--data-dir',
            str(data_dir),
            '--seed-count',
            '25',
            '--page-size',
            '20',
        ],
        cwd=str(__import__('pathlib').Path(__file__).resolve().parents[2]),
        stdout=log_handle,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.time() + 30
        ready = False
        while time.time() < deadline:
            try:
                status, health = http_get(f'http://127.0.0.1:{port}/healthz')
                if status == 200 and health and health.get('ok'):
                    ready = True
                    break
            except OSError:
                if process.poll() is not None:
                    log_handle.flush()
                    pytest.fail(
                        'CLI exited early:\n'
                        + log_path.read_text(
                            encoding='utf-8', errors='replace'
                        ),
                    )
            time.sleep(0.2)
        assert ready, 'CLI demo did not become ready'
        status, page = open_first_page(
            f'http://127.0.0.1:{port}',
            status='all',
        )
        assert status == 200 and page['total'] == 25
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        log_handle.close()
