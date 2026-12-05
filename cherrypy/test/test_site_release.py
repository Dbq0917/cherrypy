"""Behavioral contract for the atomic versioned site release layer.

The group covers the failure modes of the old "upload a directory and
flip a pointer" workflow:

* each publish is one immutable, checksummed commit;
* incomplete trees never reach ``versions/`` or the pointer;
* a pointer switch only affects the next request -- a request already
  pinned to the old version keeps serving that exact tree, including
  both its HTML and stylesheet markers (the deterministic switch race);
* rollback restores a previous healthy release;
* a torn/corrupt pointer or journal falls back to the last healthy
  release and self-heals instead of blanking the site;
* old versions are retained while leases are active and garbage
  collection waits for draining requests;
* the shipped CLI serves the full lifecycle over real HTTP.

HTTP tests drive the real CherryPy WSGI stack through cheroot on an
ephemeral port in a background thread -- the same server stack the
repository's own httptest helpers use.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from cheroot.wsgi import Server as CherootWSGIServer

import cherrypy

from site_release import ReleaseManager, seed_demo_store
from site_release.errors import (
    IncompleteRelease,
    IntegrityError,
    ReleaseError,
    ReleaseNotFound,
    UnsafePathError,
)
from site_release.web import APP_CONFIG, ReleaseSite

if TYPE_CHECKING:
    from collections.abc import Iterator

    from site_release.store import Pin

REPO_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class HttpResponse:
    """Minimal HTTP response captured from the real test server."""

    status: int
    headers: dict[str, str]
    body: bytes

    def text(self) -> str:
        """Decode the response body as UTF-8."""
        return self.body.decode('utf-8')


@dataclass
class HttpHandle:
    """Handle to a CherryPy application served on an ephemeral port."""

    manager: ReleaseManager
    app: ReleaseSite
    port: int

    def request(
        self,
        method: str,
        path: str,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 10.0,
    ) -> HttpResponse:
        """Issue one HTTP request against the test server."""
        connection = http.client.HTTPConnection(
            '127.0.0.1', self.port, timeout=timeout
        )
        try:
            connection.request(method, path, body=body, headers=headers or {})
            response = connection.getresponse()
            payload = response.read()
            return HttpResponse(
                status=response.status,
                headers={
                    key.lower(): value for key, value in response.getheaders()
                },
                body=payload,
            )
        finally:
            connection.close()

    def get(self, path: str) -> HttpResponse:
        """Issue a GET request."""
        return self.request('GET', path)

    def post_json(self, path: str, payload: object) -> HttpResponse:
        """Issue a POST request with a JSON body."""
        return self.request(
            'POST',
            path,
            body=json.dumps(payload).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
        )


def write_site(source: Path, version: str) -> Path:
    """Create a small readable site tree carrying ``version`` markers."""
    assets = source / 'assets'
    assets.mkdir(parents=True, exist_ok=True)
    (source / 'index.html').write_text(
        '<!doctype html>\n'
        f'<html lang="zh-CN"><head><title>site {version}</title>\n'
        '<link rel="stylesheet" href="assets/style.css"></head>\n'
        f'<body data-release="{version}">\n'
        f'<p class="page">PAGE-{version}</p>\n'
        f'<p class="token">TOKEN-{version}</p>\n'
        '</body></html>\n',
        encoding='utf-8',
    )
    (assets / 'style.css').write_text(
        f'/* bundle for {version} */\nbody {{ --marker: "CSS-{version}"; }}\n',
        encoding='utf-8',
    )
    return source


def make_writable(path: Path) -> None:
    """Restore write bits so read-only release trees clean up under tmp."""
    for current in (path, *path.rglob('*')):
        try:
            current.chmod(current.stat().st_mode | 0o200)
        except OSError:
            pass


def wait_for_port(port: int, timeout: float = 5.0) -> None:
    """Poll until something accepts TCP connections on ``port``."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(('127.0.0.1', port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.05)
    raise AssertionError(f'test server on port {port} did not become ready')


def free_port() -> int:
    """Allocate a free ephemeral TCP port and release it immediately."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def store_dir(tmp_path: Path) -> Iterator[Path]:
    """Provide a fresh store directory and make trees removable."""
    path = tmp_path / 'store'
    yield path
    make_writable(tmp_path)


@pytest.fixture
def manager(store_dir: Path) -> ReleaseManager:
    """Construct a release manager over the fresh store."""
    return ReleaseManager(store_dir)


@pytest.fixture
def seeded_manager(manager: ReleaseManager) -> ReleaseManager:
    """Return a manager seeded with the demo v0001/v0002 releases."""
    seed_demo_store(manager)
    return manager


@pytest.fixture
def http_server(manager: ReleaseManager) -> Iterator[HttpHandle]:
    """Serve the release site over real CherryPy+cheroot on an ephemeral port."""
    app = ReleaseSite(manager)
    cherrypy.tree.mount(app, '', config=APP_CONFIG)
    server = CherootWSGIServer(('127.0.0.1', 0), cherrypy.tree, numthreads=8)
    server.prepare()
    port = int(server.socket.getsockname()[1])
    serve_thread = threading.Thread(
        target=server.serve, name='site-release-cheroot', daemon=True
    )
    serve_thread.start()
    wait_for_port(port)
    handle = HttpHandle(manager=manager, app=app, port=port)
    try:
        yield handle
    finally:
        server.stop()
        serve_thread.join(timeout=5)
        cherrypy.tree.apps.pop('', None)


@pytest.fixture
def seeded_http(http_server: HttpHandle) -> HttpHandle:
    """Return an HTTP handle whose store already holds demo releases."""
    seed_demo_store(http_server.manager)
    return http_server


# ---------------------------------------------------------------------------
# Store / commit semantics
# ---------------------------------------------------------------------------


def test_publish_commits_immutable_version_with_manifest(
    manager: ReleaseManager, tmp_path: Path
) -> None:
    """A publish creates a read-only version tree with a checksum manifest."""
    source = write_site(tmp_path / 'src', 'v0001')
    release = manager.publish_directory(source)

    assert release.version == 'v0001'
    assert release.seq == 1
    version_dir = manager.versions_dir / 'v0001'
    manifest_path = version_dir / 'release.json'
    assert manifest_path.is_file()

    manifest = release.manifest
    assert {entry.path for entry in manifest.files} == {
        'index.html',
        'assets/style.css',
    }
    index_entry = manifest.entry_for('index.html')
    assert index_entry is not None
    from site_release.manifest import sha256_file

    assert sha256_file(version_dir / 'index.html') == index_entry.sha256
    assert index_entry.size == (version_dir / 'index.html').stat().st_size

    assert not (version_dir / 'index.html').stat().st_mode & 0o222
    assert not (version_dir / 'assets').stat().st_mode & 0o222
    assert not version_dir.stat().st_mode & 0o222

    state = manager.state_snapshot()
    assert state['current'] == 'v0001'
    assert state['seq'] == 1
    assert manager.pointer_path.readlink() == Path('versions') / 'v0001'
    events = manager.events_path.read_text(encoding='utf-8')
    assert '"type": "published"' in events
    assert '"type": "switch"' in events


def test_each_publish_is_a_new_commit_and_advances_pointer(
    manager: ReleaseManager, tmp_path: Path
) -> None:
    """Two publishes yield v0001/v0002 with previous tracking."""
    manager.publish_directory(write_site(tmp_path / 'one', 'v0001'))
    manager.publish_directory(write_site(tmp_path / 'two', 'v0002'))

    assert manager.version_ids() == ['v0001', 'v0002']
    state = manager.state_snapshot()
    assert state['current'] == 'v0002'
    assert state['previous'] == 'v0001'
    assert manager.resolve_current().version == 'v0002'


def test_incomplete_tree_is_rejected_and_never_goes_live(
    manager: ReleaseManager, tmp_path: Path
) -> None:
    """A tree missing required files fails validation without switching."""
    manager.publish_directory(write_site(tmp_path / 'good', 'v0001'))

    incomplete = tmp_path / 'incomplete'
    incomplete.mkdir()
    (incomplete / 'stray.txt').write_text('no index here', encoding='utf-8')
    with pytest.raises(IncompleteRelease, match='index.html'):
        manager.publish_directory(incomplete)

    empty = tmp_path / 'empty'
    empty.mkdir()
    with pytest.raises(IncompleteRelease, match='missing required files'):
        manager.publish_directory(empty)

    assert manager.version_ids() == ['v0001']
    assert manager.state_snapshot()['current'] == 'v0001'
    assert list(manager.staging_dir.iterdir()) == []


@pytest.mark.parametrize(
    ('version', 'match'),
    [
        ('v0001', 'already exists'),
        ('../escape', 'invalid version'),
        ('bad/id', 'invalid version'),
    ],
)
def test_publish_rejects_colliding_or_unsafe_version(
    manager: ReleaseManager, tmp_path: Path, version: str, match: str
) -> None:
    """Version ids must be unique single path components."""
    first = write_site(tmp_path / 'first', 'v0001')
    manager.publish_directory(first, version='v0001')
    second = write_site(tmp_path / 'second', 'v0002')
    with pytest.raises(ReleaseError, match=match):
        manager.publish_directory(second, version=version)


def test_pin_keeps_whole_bundle_on_old_version_after_switch(
    manager: ReleaseManager, tmp_path: Path
) -> None:
    """A request pin reads both HTML and CSS from the pre-switch release."""
    manager.publish_directory(write_site(tmp_path / 'v1', 'v0001'))
    pin = manager.acquire()
    assert pin.release.version == 'v0001'

    manager.publish_directory(write_site(tmp_path / 'v2', 'v0002'))

    html = pin.read_text('index.html')
    css = pin.read_text('assets/style.css')
    assert 'PAGE-v0001' in html
    assert 'TOKEN-v0001' in html
    assert 'CSS-v0001' in css
    assert 'v0002' not in html
    assert 'v0002' not in css
    pin.close()

    assert manager.resolve_current().version == 'v0002'


def test_pin_rejects_paths_escaping_release_root(
    seeded_manager: ReleaseManager,
) -> None:
    """Traversal attempts through a pin never leave the version tree."""
    with seeded_manager.pin() as pin:
        with pytest.raises(UnsafePathError, match='escapes'):
            pin.read_bytes('../../../../etc/passwd')
        with pytest.raises(UnsafePathError, match='escapes'):
            pin.resolve('../release.json')


def test_lease_marker_lifecycle(seeded_manager: ReleaseManager) -> None:
    """Acquiring a pin creates one marker and releasing removes it."""
    assert seeded_manager.lease_markers('v0002') == []
    pin = seeded_manager.acquire('v0002')
    try:
        assert len(seeded_manager.lease_markers('v0002')) == 1
        assert seeded_manager.active_count('v0002') == 1
    finally:
        pin.close()
    assert seeded_manager.lease_markers('v0002') == []
    assert seeded_manager.active_count('v0002') == 0


# ---------------------------------------------------------------------------
# Rollback and pointer corruption
# ---------------------------------------------------------------------------


def test_rollback_restores_previous_and_named_release(
    seeded_manager: ReleaseManager,
) -> None:
    """Rollback moves the pointer to the previous or an explicit version."""
    rolled = seeded_manager.rollback()
    assert rolled.version == 'v0001'
    assert seeded_manager.resolve_current().version == 'v0001'
    assert 'rolled-back' in seeded_manager.events_path.read_text(
        encoding='utf-8'
    )

    back = seeded_manager.rollback('v0002')
    assert back.version == 'v0002'
    assert seeded_manager.resolve_current().version == 'v0002'


def test_rollback_to_unknown_target_raises(
    seeded_manager: ReleaseManager,
) -> None:
    """Rolling back to a missing version is an error, not a silent switch."""
    with pytest.raises(ReleaseNotFound, match='v9999'):
        seeded_manager.rollback('v9999')


@pytest.mark.parametrize(
    'corruption', ['garbage-file', 'empty-file', 'dangling-link']
)
def test_corrupt_pointer_falls_back_and_self_heals(
    seeded_manager: ReleaseManager, corruption: str
) -> None:
    """A torn or dangling pointer resolves to the journal's current version."""
    seeded_manager.rollback('v0001')
    pointer = seeded_manager.pointer_path
    pointer.unlink()
    if corruption == 'dangling-link':
        os.symlink(Path('versions') / 'v9999', pointer)
    elif corruption == 'empty-file':
        pointer.write_text('', encoding='utf-8')
    else:
        pointer.write_text('GARBAGE-POINTER\n', encoding='utf-8')

    restarted = ReleaseManager(seeded_manager.root)
    release = restarted.resolve_current()
    assert release.version == 'v0001'
    assert restarted.pointer_path.is_symlink()
    assert restarted.pointer_path.readlink() == Path('versions') / 'v0001'
    assert 'pointer-repair' in restarted.events_path.read_text(
        encoding='utf-8'
    )


def test_corrupt_journal_is_recovered_from_healthy_pointer(
    seeded_manager: ReleaseManager,
) -> None:
    """An unreadable state.json does not blank the site while pointer is good."""
    seeded_manager.state_path.write_text('{broken json', encoding='utf-8')
    restarted = ReleaseManager(seeded_manager.root)

    release = restarted.resolve_current()
    assert release.version == 'v0002'
    assert restarted.state_snapshot()['current'] == 'v0002'


def test_tampered_release_file_fails_checksum(
    seeded_manager: ReleaseManager,
) -> None:
    """Direct edits to a committed file are detected by the manifest."""
    css = seeded_manager.versions_dir / 'v0002' / 'assets' / 'style.css'
    original = css.read_bytes()
    css.chmod(0o644)
    tampered = original[:1] + bytes([original[1] ^ 0xFF]) + original[2:]
    assert len(tampered) == len(original)
    css.write_bytes(tampered)
    with seeded_manager.pin('v0002') as pin:
        with pytest.raises(IntegrityError, match='checksum mismatch'):
            pin.read_text('assets/style.css')


def test_audit_trail_records_lifecycle(
    manager: ReleaseManager, tmp_path: Path
) -> None:
    """Every publish, switch, and rollback leaves a JSONL audit event."""
    manager.publish_directory(write_site(tmp_path / 'one', 'v0001'))
    manager.publish_directory(write_site(tmp_path / 'two', 'v0002'))
    manager.rollback('v0001')

    types = [
        json.loads(line)['type']
        for line in manager.events_path.read_text(
            encoding='utf-8'
        ).splitlines()
        if line.strip()
    ]
    assert types.count('published') == 2
    assert types.count('switch') >= 3
    assert 'rolled-back' in types


# ---------------------------------------------------------------------------
# Garbage collection and lease draining
# ---------------------------------------------------------------------------


def test_gc_keeps_current_previous_and_active_leases(
    manager: ReleaseManager, tmp_path: Path
) -> None:
    """GC protects rollback targets and versions with open leases."""
    for version in ('v0001', 'v0002', 'v0003'):
        manager.publish_directory(
            write_site(tmp_path / f'src-{version}', version), version=version
        )

    active_pin = manager.acquire('v0001')
    assert manager.gc(retain=2) == []
    assert (manager.versions_dir / 'v0001').is_dir()

    active_pin.close()
    removed = manager.gc(retain=2)
    assert removed == ['v0001']
    assert not (manager.versions_dir / 'v0001').exists()
    assert (manager.versions_dir / 'v0002').is_dir()
    assert (manager.versions_dir / 'v0003').is_dir()


def test_gc_never_removes_the_rollback_target(
    manager: ReleaseManager, tmp_path: Path
) -> None:
    """After a rollback both current and previous must survive GC."""
    manager.publish_directory(write_site(tmp_path / 'v1', 'v0001'))
    manager.publish_directory(write_site(tmp_path / 'v2', 'v0002'))
    manager.rollback('v0001')

    assert manager.gc(retain=1) == []
    assert (manager.versions_dir / 'v0001').is_dir()
    assert (manager.versions_dir / 'v0002').is_dir()


def test_gc_waits_for_active_handle_to_finish(
    manager: ReleaseManager, tmp_path: Path
) -> None:
    """Drain-aware GC blocks while a pinned request is still running."""
    for version in ('v0001', 'v0002', 'v0003'):
        manager.publish_directory(
            write_site(tmp_path / f'src-{version}', version), version=version
        )
    pin = manager.acquire('v0001')
    outcome: dict[str, list[str]] = {}

    def run_gc() -> None:
        outcome['removed'] = manager.gc(retain=2, wait=True, timeout=5)

    gc_thread = threading.Thread(target=run_gc, name='sr-gc')
    gc_thread.start()
    time.sleep(0.3)
    assert (manager.versions_dir / 'v0001').is_dir()

    pin.close()
    gc_thread.join(timeout=10)
    assert not gc_thread.is_alive()
    assert outcome['removed'] == ['v0001']
    assert not (manager.versions_dir / 'v0001').exists()


# ---------------------------------------------------------------------------
# Real HTTP behavior and the deterministic switch reproduction
# ---------------------------------------------------------------------------


def test_http_serves_current_release_with_version_headers(
    seeded_http: HttpHandle,
) -> None:
    """The live server serves the current immutable bundle over HTTP."""
    index = seeded_http.get('/')
    assert index.status == 200
    assert index.headers['x-release-version'] == 'v0002'
    assert 'STYLE-TOKEN-v0002' in index.text()
    assert '站点发布' in index.text()

    css = seeded_http.get('/assets/style.css')
    assert css.status == 200
    assert css.headers['x-release-version'] == 'v0002'
    assert css.headers['content-type'].startswith('text/css')
    assert css.headers['content-length'] == str(len(css.body))
    assert 'for v0002' in css.text()


def test_http_healthz_and_state_endpoints(seeded_http: HttpHandle) -> None:
    """Health and state JSON expose the resolved release set."""
    health = seeded_http.get('/healthz')
    assert health.status == 200
    payload = json.loads(health.text())
    assert payload['ok'] is True
    assert payload['current'] == 'v0002'
    assert payload['versions'] == ['v0001', 'v0002']

    state = seeded_http.get('/api/state')
    assert state.status == 200
    assert json.loads(state.text())['current'] == 'v0002'


def test_http_rollback_endpoint_switches_next_request(
    seeded_http: HttpHandle,
) -> None:
    """POST /api/rollback changes the version served to following requests."""
    response = seeded_http.post_json('/api/rollback', {})
    assert response.status == 200
    assert json.loads(response.text())['rolled_back_to'] == 'v0001'

    index = seeded_http.get('/')
    assert index.headers['x-release-version'] == 'v0001'
    assert 'STYLE-TOKEN-v0001' in index.text()

    again = seeded_http.post_json('/api/rollback', {'target': 'v0002'})
    assert again.status == 200
    assert json.loads(again.text())['rolled_back_to'] == 'v0002'
    assert seeded_http.get('/').headers['x-release-version'] == 'v0002'


def test_http_missing_path_is_404_without_failover(
    seeded_http: HttpHandle, manager: ReleaseManager
) -> None:
    """Unknown URLs return 404 and do not quarantine the current release."""
    response = seeded_http.get('/no-such-page.html')
    assert response.status == 404
    assert manager.state_snapshot()['current'] == 'v0002'
    assert manager.unhealthy == set()


def test_http_switch_race_inflight_request_stays_on_old_version(
    http_server: HttpHandle, manager: ReleaseManager, tmp_path: Path
) -> None:
    """Reproduce the switch moment: a blocked request must finish on v1.

    The gate holds the request inside the handler *after* its pin lease is
    taken; the test publishes v2 while the request is blocked, then
    releases it.  The captured response must be entirely v1 while the
    next request already observes v2.  Against the old mutable-directory
    deployment the same timing lets the response read a half-new tree.
    """
    manager.publish_directory(write_site(tmp_path / 'v1-src', 'v0001'))

    entered = threading.Event()
    proceed = threading.Event()

    def gate(pin: Pin) -> None:
        if pin.release.version != 'v0001':
            return
        entered.set()
        assert proceed.wait(5)

    http_server.app.gate = gate
    box: dict[str, HttpResponse] = {}

    def slow_request() -> None:
        box['response'] = http_server.get('/')

    worker = threading.Thread(target=slow_request, name='sr-inflight')
    worker.start()
    assert entered.wait(5)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not manager.lease_markers('v0001'):
        time.sleep(0.02)
    assert manager.active_count('v0001') == 1

    manager.publish_directory(write_site(tmp_path / 'v2-src', 'v0002'))
    assert manager.state_snapshot()['current'] == 'v0002'

    proceed.set()
    worker.join(timeout=10)
    assert not worker.is_alive()
    http_server.app.gate = None

    raced = box['response']
    assert raced.status == 200
    assert raced.headers['x-release-version'] == 'v0001'
    raced_text = raced.text()
    assert 'PAGE-v0001' in raced_text
    assert 'TOKEN-v0001' in raced_text
    assert 'v0002' not in raced_text

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and manager.active_count('v0001'):
        time.sleep(0.02)
    assert manager.active_count('v0001') == 0
    assert manager.lease_markers('v0001') == []

    following = http_server.get('/')
    assert following.status == 200
    assert following.headers['x-release-version'] == 'v0002'
    assert 'PAGE-v0002' in following.text()


def test_http_concurrent_requests_always_match_their_pinned_files(
    seeded_http: HttpHandle, manager: ReleaseManager, tmp_path: Path
) -> None:
    """Under concurrency every response equals its pinned immutable file."""
    for version in ('v0003', 'v0004'):
        manager.publish_directory(
            write_site(tmp_path / f'src-{version}', version), version=version
        )

    paths = ('/', '/assets/style.css')
    errors: list[str] = []
    lock = threading.Lock()

    def worker(index: int) -> None:
        for path in paths:
            response = seeded_http.get(path)
            with lock:
                if response.status != 200:
                    errors.append(
                        f'worker {index} {path}: status {response.status}'
                    )
                    continue
                version = response.headers['x-release-version']
                rel = 'index.html' if path == '/' else 'assets/style.css'
                expected = (manager.versions_dir / version / rel).read_bytes()
                if response.body != expected:
                    errors.append(
                        f'worker {index} {path}: body does not match {version}'
                    )

    threads = [
        threading.Thread(target=worker, args=(index,)) for index in range(12)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == []


def test_http_corrupt_current_asset_fails_over_to_previous(
    seeded_http: HttpHandle, manager: ReleaseManager
) -> None:
    """A checksum-broken current asset is served from the previous release."""
    corrupt_css = manager.versions_dir / 'v0002' / 'assets' / 'style.css'
    corrupt_css.chmod(0o644)
    corrupt_css.write_bytes(b'/* torn write */\n')
    previous_css = (
        manager.versions_dir / 'v0001' / 'assets' / 'style.css'
    ).read_bytes()

    response = seeded_http.get('/assets/style.css')
    assert response.status == 200
    assert response.headers['x-release-version'] == 'v0001'
    assert response.body == previous_css

    index = seeded_http.get('/')
    assert index.headers['x-release-version'] == 'v0001'
    assert manager.state_snapshot()['current'] == 'v0001'
    assert 'corruption' in manager.events_path.read_text(encoding='utf-8')


# ---------------------------------------------------------------------------
# Shipped CLI / real process e2e
# ---------------------------------------------------------------------------


def wait_for_health(port: int, log_path: Path, timeout: float = 25.0) -> None:
    """Poll the CLI server health endpoint, dumping its log on failure."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            response = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
            response.request('GET', '/healthz')
            result = response.getresponse()
            result.read()
            response.close()
            if result.status == 200:
                return
        except (OSError, http.client.HTTPException):
            time.sleep(0.25)
    tail = log_path.read_text(encoding='utf-8', errors='replace')[-4000:]
    raise AssertionError(f'CLI server did not become healthy:\n{tail}')


def test_cli_serve_seed_state_rollback_and_publish(tmp_path: Path) -> None:
    """The ``python -m site_release`` CLI runs the full lifecycle over HTTP."""
    store = tmp_path / 'cli-store'
    port = free_port()
    log_path = tmp_path / 'cli-server.log'
    log_handle = log_path.open('wb')
    env = {
        **os.environ,
        'PYTHONPATH': str(REPO_ROOT),
        'PYTHONUNBUFFERED': '1',
    }
    process = subprocess.Popen(
        [
            sys.executable,
            '-m',
            'site_release',
            'serve',
            '--store',
            str(store),
            '--host',
            '127.0.0.1',
            '--port',
            str(port),
            '--seed-demo',
        ],
        cwd=REPO_ROOT,
        env=env,
        stdout=log_handle,
        stderr=subprocess.STDOUT,
    )
    try:
        wait_for_health(port, log_path)

        connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        connection.request('GET', '/')
        response = connection.getresponse()
        body = response.read()
        version_header = response.getheader('X-Release-Version')
        connection.close()
        assert response.status == 200
        assert version_header == 'v0002'
        assert b'STYLE-TOKEN-v0002' in body

        state_run = subprocess.run(
            [
                sys.executable,
                '-m',
                'site_release',
                'state',
                '--store',
                str(store),
            ],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert state_run.returncode == 0, state_run.stderr
        assert '"current": "v0002"' in state_run.stdout

        rollback_run = subprocess.run(
            [
                sys.executable,
                '-m',
                'site_release',
                'rollback',
                '--store',
                str(store),
            ],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert rollback_run.returncode == 0, rollback_run.stderr
        assert '"current": "v0001"' in rollback_run.stdout

        connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        connection.request('GET', '/')
        response = connection.getresponse()
        body = response.read()
        assert response.getheader('X-Release-Version') == 'v0001'
        assert b'STYLE-TOKEN-v0001' in body
        connection.close()

        new_site = write_site(tmp_path / 'new-site', 'v0003')
        publish_run = subprocess.run(
            [
                sys.executable,
                '-m',
                'site_release',
                'publish',
                str(new_site),
                '--store',
                str(store),
                '--version',
                'v0003',
            ],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert publish_run.returncode == 0, publish_run.stderr
        assert '"version": "v0003"' in publish_run.stdout

        connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        connection.request('GET', '/')
        response = connection.getresponse()
        body = response.read()
        assert response.status == 200
        assert response.getheader('X-Release-Version') == 'v0003'
        assert b'PAGE-v0003' in body
        connection.close()
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)
        log_handle.close()
        make_writable(tmp_path)
