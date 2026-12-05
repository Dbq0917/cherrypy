"""Tests for the in-memory site search index."""

from __future__ import annotations

import os
import pathlib
import shutil
import tempfile
import threading
import time
import typing as _t

if _t.TYPE_CHECKING:
    import collections.abc as _c

import pytest

import cherrypy
from cherrypy.lib import search as searchlib
from cherrypy.test import helper


@pytest.fixture
def site_dir(
    tmp_path_factory: pytest.TempPathFactory,
) -> pathlib.Path:
    """Provide a directory populated with a small set of pages."""
    site_root = tmp_path_factory.mktemp('site')
    (site_root / 'alpha.html').write_text('Hello CherryPy World')
    sub_dir = site_root / 'sub'
    sub_dir.mkdir()
    (sub_dir / 'beta.txt').write_text('cherrypy makes warm pie')
    (site_root / 'broken.html').write_bytes(
        b'\xff\xfe broken encoding \x80\x81',
    )
    (site_root / 'notes.md').write_text('ignored file type')
    return site_root


@pytest.fixture
def index(site_dir: pathlib.Path) -> _c.Iterator[searchlib.SearchIndex]:
    """Provide a fully built index for the sample site."""
    built = searchlib.SearchIndex(site_dir)
    built.start()
    built.join(5)
    return built


def test_search_is_case_insensitive_and_requires_every_term(
    index: searchlib.SearchIndex,
) -> None:
    """Check case folding and AND semantics of multi-term queries."""
    assert index.search('CHERRYPY WORLD') == ('alpha.html',)
    assert index.search('cherrypy world') == ('alpha.html',)
    assert index.search('cherrypy absentword') == ()


def test_empty_query_matches_nothing(index: searchlib.SearchIndex) -> None:
    """Check that blank queries never return pages."""
    assert index.search('') == ()
    assert index.search('   ') == ()


def test_bad_page_is_skipped_but_others_remain_searchable(
    index: searchlib.SearchIndex,
) -> None:
    """Check that one undecodable page does not break the whole index."""
    assert index.search('pie') == (os.path.join('sub', 'beta.txt'),)
    assert index.search('broken') == ()
    assert index.search('ignored') == ()
    assert 'notes.md' not in index.indexed_pages()


def test_added_page_is_indexed_on_next_refresh(
    site_dir: pathlib.Path,
    index: searchlib.SearchIndex,
) -> None:
    """Check that newly published pages become searchable."""
    (site_dir / 'fresh.html').write_text('brand new article')
    assert index.search('article') == ()

    index.refresh()

    assert index.search('article') == ('fresh.html',)


def test_modified_page_is_reindexed_on_next_refresh(
    site_dir: pathlib.Path,
    index: searchlib.SearchIndex,
) -> None:
    """Check that edited pages match their new words, not the old ones."""
    time.sleep(0.01)
    (site_dir / 'alpha.html').write_text('completely different words')

    index.refresh()

    assert index.search('hello') == ()
    assert index.search('different') == ('alpha.html',)


def test_deleted_page_disappears_on_next_refresh(
    site_dir: pathlib.Path,
    index: searchlib.SearchIndex,
) -> None:
    """Check that removed pages stop showing up in results."""
    os.remove(site_dir / 'sub' / 'beta.txt')

    index.refresh()

    assert index.search('pie') == ()


def test_concurrent_workers_share_one_index(
    site_dir: pathlib.Path,
) -> None:
    """Check that worker threads obtain and query the same instance."""
    first = searchlib.get_index(site_dir)
    first.join(5)
    second = searchlib.get_index(
        os.path.join(os.fspath(site_dir), '.'),
    )
    assert second is first

    results: list[tuple[str, ...]] = []

    def worker() -> None:
        results.append(second.search('cherrypy'))

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert (
        results
        == [
            ('alpha.html', os.path.join('sub', 'beta.txt')),
        ]
        * 4
    )


def test_first_query_does_not_wait_for_full_scan(
    site_dir: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Check queries stay responsive while the background scan runs."""
    original_read_page = searchlib.SearchIndex._read_page
    started = threading.Event()
    release = threading.Event()

    def slow_read_page(path: str) -> frozenset[str] | None:
        if not started.is_set():
            started.set()
        release.wait()
        return original_read_page(path)

    monkeypatch.setattr(
        searchlib.SearchIndex,
        '_read_page',
        staticmethod(slow_read_page),
    )
    delayed = searchlib.SearchIndex(site_dir)
    delayed.start()
    assert started.wait(5)

    # The scan is blocked on purpose, yet a query returns immediately
    # with the still-empty partial index instead of blocking.
    assert delayed.search('cherrypy') == ()
    assert delayed.is_scanning()
    assert delayed.indexed_pages() == ()

    release.set()
    delayed.join(5)
    assert delayed.search('cherrypy') == (
        'alpha.html',
        os.path.join('sub', 'beta.txt'),
    )


def test_start_is_idempotent(index: searchlib.SearchIndex) -> None:
    """Check that starting twice does not launch another scan thread."""
    scans_before = index.scan_count

    index.start()

    assert index.scan_count == scans_before


def test_unreadable_file_is_skipped(
    site_dir: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Check an unreadable page is skipped without failing the scan."""
    real_stat = os.stat

    def deny_stat(path: str, *args: object, **kwargs: object) -> object:
        if os.path.basename(os.fspath(path)) == 'alpha.html':
            raise OSError('denied')
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(searchlib.os, 'stat', deny_stat)
    resilient = searchlib.SearchIndex(site_dir)

    resilient.refresh()

    assert resilient.search('cherrypy') == (os.path.join('sub', 'beta.txt'),)


def test_unreadable_page_content_is_skipped(
    site_dir: pathlib.Path,
) -> None:
    """Check a page whose open fails is dropped from the index."""
    if os.geteuid() == 0:
        pytest.skip('root bypasses file permission checks.')
    alpha = site_dir / 'alpha.html'
    alpha.chmod(0o000)
    resilient = searchlib.SearchIndex(site_dir)

    resilient.refresh()

    assert resilient.search('world') == ()
    assert resilient.search('pie') == (os.path.join('sub', 'beta.txt'),)

    alpha.chmod(0o644)


class SearchSite:
    """Minimal site exposing the shared index over HTTP."""

    def __init__(
        self,
        site_root: str,
        registry: searchlib._IndexRegistry,
    ) -> None:
        """Mount an index-backed search handler for ``site_root``."""
        self._site_root = site_root
        self._registry = registry

    @cherrypy.expose
    def search(self, q: str = '') -> str:
        """Return newline-separated paths matching query ``q``."""
        index = self._registry.get_index(self._site_root)
        return '\n'.join(index.search(q))

    @cherrypy.expose
    def refresh(self) -> str:
        """Force the shared index to reconcile with the directory."""
        self._registry.get_index(self._site_root).refresh()
        return 'refreshed'


class SearchHTTPTest(helper.CPWebCase):
    """Exercise the index through a real HTTP server."""

    site_root: str = ''
    registry: searchlib._IndexRegistry

    @staticmethod
    def setup_server() -> None:
        """Mount the search site against a fresh page directory."""
        registry = searchlib._IndexRegistry()
        SearchHTTPTest.registry = registry
        SearchHTTPTest.site_root = tempfile.mkdtemp(prefix='cherrypy-search-')
        with open(
            os.path.join(SearchHTTPTest.site_root, 'alpha.html'),
            'w',
        ) as page:
            page.write('Hello CherryPy World')
        sub_dir = os.path.join(SearchHTTPTest.site_root, 'sub')
        pathlib.Path(sub_dir).mkdir()
        with open(os.path.join(sub_dir, 'beta.txt'), 'w') as page:
            page.write('cherrypy makes warm pie')
        with open(
            os.path.join(SearchHTTPTest.site_root, 'broken.html'),
            'wb',
        ) as page:
            page.write(b'\xff\xfe broken encoding \x80\x81')
        cherrypy.tree.mount(
            SearchSite(SearchHTTPTest.site_root, registry),
            '/',
        )

    @classmethod
    def teardown_class(cls) -> None:
        """Stop the server and remove the temporary page directory."""
        super().teardown_class()
        shutil.rmtree(cls.site_root, ignore_errors=True)

    def _page_path(self, name: str) -> str:
        """Return the absolute path of page ``name`` in the site."""
        return os.path.join(self.site_root, name)

    def _wait_for_index(self) -> searchlib.SearchIndex:
        """Wait for the initial background scan without blocking queries."""
        index = self.registry.get_index(self.site_root)
        index.join(5)
        assert not index.is_scanning()
        return index

    def setUp(self) -> None:
        """Let the initial background scan finish before each test."""
        self._wait_for_index()

    def test_search_endpoint_matches_all_terms_case_insensitively(
        self,
    ) -> None:
        """Check HTTP queries use shared, case-folded AND matching."""
        self.getPage('/search?q=CHERRYPY%20WORLD')
        self.assertStatus('200 OK')
        self.assertBody('alpha.html')

        self.getPage('/search?q=cherrypy%20missingterm')
        self.assertBody('')

    def test_broken_page_does_not_break_other_pages(self) -> None:
        """Check a bad encoding only removes that page from results."""
        self.getPage('/search?q=pie')
        self.assertStatus('200 OK')
        self.assertBody(os.path.join('sub', 'beta.txt'))

        self.getPage('/search?q=broken')
        self.assertBody('')

    def test_changes_are_visible_after_refresh_endpoint(self) -> None:
        """Check adds, edits and deletes propagate via the next refresh."""
        original_alpha = 'Hello CherryPy World'
        with open(self._page_path('fresh.html'), 'w') as page:
            page.write('brand new article')
        self.getPage('/search?q=article')
        self.assertBody('')

        self.getPage('/refresh')
        self.assertStatus('200 OK')

        self.getPage('/search?q=article')
        self.assertBody('fresh.html')

        time.sleep(0.01)
        with open(self._page_path('alpha.html'), 'w') as page:
            page.write('completely different words')
        self.getPage('/refresh')
        self.getPage('/search?q=hello')
        self.assertBody('')
        self.getPage('/search?q=different')
        self.assertBody('alpha.html')

        os.remove(self._page_path('fresh.html'))
        self.getPage('/refresh')
        self.getPage('/search?q=article')
        self.assertBody('')

        with open(self._page_path('alpha.html'), 'w') as page:
            page.write(original_alpha)
        self.getPage('/refresh')

    def test_repeated_queries_serve_the_same_results(self) -> None:
        """Check repeated hits return identical cached results."""
        for _ in range(3):
            self.getPage('/search?q=cherrypy')
            self.assertBody(
                'alpha.html\n' + os.path.join('sub', 'beta.txt'),
            )
