"""CherryPy application serving immutable releases with per-request pins.

Every request acquires a :class:`~site_release.store.Pin` for the release
selected at request start.  All file bytes for that response are read from
the pinned tree, and the lease is released only after the response body has
been fully streamed.  Management endpoints expose state, rollback, and
publish for operators and verification tooling.
"""

from __future__ import annotations

import json
import mimetypes
import typing as _t
from typing import TYPE_CHECKING

import cherrypy

from site_release.errors import (
    IntegrityError,
    NoAvailableRelease,
    ReleaseError,
    UnsafePathError,
)
from site_release.manifest import FileEntry, normalize_relpath

if TYPE_CHECKING:
    from pathlib import Path

    from site_release.store import Pin, ReleaseManager

_CHUNK_SIZE = 64 * 1024


def _json_bytes(payload: object) -> bytes:
    """Encode a JSON payload as UTF-8 bytes."""
    return json.dumps(payload, ensure_ascii=False).encode('utf-8')


def _read_json_body() -> dict[str, object]:
    """Read a JSON object from the request body without content-type magic."""
    try:
        length = int(cherrypy.request.headers.get('Content-Length', '0') or 0)
    except (TypeError, ValueError):
        length = 0
    stream = getattr(cherrypy.request.body, 'fp', None)
    if stream is None:
        stream = cherrypy.request.rfile
    raw = stream.read(length) if length > 0 else b''
    if isinstance(raw, str):
        raw = raw.encode('utf-8')
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise cherrypy.HTTPError(
            400, 'request body must be a JSON object'
        ) from exc
    if not isinstance(data, dict):
        raise cherrypy.HTTPError(400, 'request body must be a JSON object')
    return data


class ApiController:
    """JSON management endpoints mounted at ``/api``."""

    def __init__(self, manager: ReleaseManager) -> None:
        """Bind the controller to the release store."""
        self.manager = manager

    @cherrypy.expose
    def state(self) -> bytes:
        """Return the current release journal and lease counts."""
        cherrypy.response.headers['Content-Type'] = (
            'application/json; charset=utf-8'
        )
        return _json_bytes(self.manager.status())

    @cherrypy.expose
    def rollback(self) -> bytes:
        """Roll the pointer back to the previous (or named) release."""
        if cherrypy.request.method != 'POST':
            raise cherrypy.HTTPError(405, 'use POST')
        data = _read_json_body()
        target = data.get('target') or data.get('version')
        target_text = str(target) if target else None
        try:
            release = self.manager.rollback(target_text)
        except ReleaseError as exc:
            raise cherrypy.HTTPError(409, str(exc)) from exc
        cherrypy.response.headers['Content-Type'] = (
            'application/json; charset=utf-8'
        )
        return _json_bytes(
            {
                'ok': True,
                'rolled_back_to': release.version,
                'state': self.manager.state_snapshot(),
            }
        )

    @cherrypy.expose
    def publish(self) -> bytes:
        """Publish a server-side source directory as a new release."""
        if cherrypy.request.method != 'POST':
            raise cherrypy.HTTPError(405, 'use POST')
        data = _read_json_body()
        source = data.get('source')
        if not source or not isinstance(source, str):
            raise cherrypy.HTTPError(400, "missing 'source' directory path")
        version = data.get('version')
        metadata = data.get('metadata')
        required = data.get('required')
        try:
            release = self.manager.publish_directory(
                source,
                version=str(version) if version else None,
                required=tuple(str(item) for item in required)
                if isinstance(required, list)
                else ('index.html',),
                metadata={str(k): str(v) for k, v in metadata.items()}
                if isinstance(metadata, dict)
                else None,
            )
        except ReleaseError as exc:
            raise cherrypy.HTTPError(422, str(exc)) from exc
        cherrypy.response.headers['Content-Type'] = (
            'application/json; charset=utf-8'
        )
        return _json_bytes(
            {
                'ok': True,
                'version': release.version,
                'seq': release.seq,
                'files': len(release.manifest.files),
                'state': self.manager.state_snapshot(),
            }
        )


class ReleaseSite:
    """CherryPy root serving the current pinned release.

    :param manager: The release store backing the site.
    :param gate: Optional test seam called with the pinned :class:`Pin`
        after a request acquires its lease and before bytes are read.
    """

    def __init__(
        self,
        manager: ReleaseManager,
        *,
        gate: _t.Callable[[Pin], None] | None = None,
    ) -> None:
        """Create the root controller bound to ``manager``."""
        self.manager = manager
        self.gate = gate
        self.api = ApiController(manager)
        mimetypes.init()
        mimetypes.add_type('text/css; charset=utf-8', '.css')
        mimetypes.add_type('application/javascript; charset=utf-8', '.js')

    @cherrypy.expose
    def healthz(self) -> bytes:
        """Lightweight liveness probe with the resolved release."""
        status = self.manager.status()
        cherrypy.response.headers['Content-Type'] = (
            'application/json; charset=utf-8'
        )
        return _json_bytes(status)

    @cherrypy.expose
    def index(self) -> _t.Iterator[bytes] | bytes:
        """Serve the release root document."""
        return self._respond_file('index.html')

    @cherrypy.expose
    def default(self, *path_parts: str) -> _t.Iterator[bytes] | bytes:
        """Serve any static path from the pinned release tree."""
        relpath = '/'.join(path_parts)
        return self._respond_file(relpath)

    def _respond_file(self, relpath: str) -> _t.Iterator[bytes]:
        try:
            normalized = normalize_relpath(relpath)
        except UnsafePathError as exc:
            raise cherrypy.HTTPError(400, 'unsafe path') from exc

        pin = self.manager.acquire()
        try:
            if self.gate is not None:
                self.gate(pin)
            path, entry = pin.resolve(normalized)
            if entry is None:
                if not path.is_file():
                    pin.close()
                    raise cherrypy.HTTPError(404, f'not found: {relpath}')
                return self._stream(pin, path, None)
            try:
                pin.verify(path, entry)
            except IntegrityError as exc:
                bad_version = pin.release.version
                pin.close()
                return self._serve_failover(normalized, bad_version, str(exc))
            except FileNotFoundError as exc:
                bad_version = pin.release.version
                pin.close()
                return self._serve_failover(normalized, bad_version, str(exc))
            return self._stream(pin, path, entry)
        except cherrypy.HTTPError:
            pin.close()
            raise
        except Exception:
            pin.close()
            raise

    def _serve_failover(
        self,
        relpath: str,
        bad_version: str,
        reason: str,
    ) -> _t.Iterator[bytes]:
        try:
            replacement = self.manager.failover(bad_version, reason=reason)
        except NoAvailableRelease as exc:
            raise cherrypy.HTTPError(
                503, 'no healthy release available'
            ) from exc
        pin = self.manager.acquire(replacement)
        path, entry = pin.resolve(relpath)
        try:
            pin.verify(path, entry)
        except (IntegrityError, OSError) as exc:
            pin.close()
            raise cherrypy.HTTPError(
                500, 'release content is unavailable'
            ) from exc
        return self._stream(pin, path, entry)

    def _stream(
        self,
        pin: Pin,
        path: Path,
        entry: FileEntry | None,
    ) -> _t.Iterator[bytes]:
        size = entry.size if entry is not None else path.stat().st_size
        content_type = (
            mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
        )
        if content_type.startswith('text/') or content_type in {
            'application/javascript',
            'application/json',
        }:
            if 'charset=' not in content_type:
                content_type = f'{content_type}; charset=utf-8'
        headers = cherrypy.response.headers
        headers['Content-Type'] = content_type
        headers['Content-Length'] = str(size)
        headers['X-Release-Version'] = pin.release.version

        def chunks() -> _t.Iterator[bytes]:
            try:
                with open(path, 'rb') as handle:
                    while True:
                        chunk = handle.read(_CHUNK_SIZE)
                        if not chunk:
                            break
                        yield chunk
            finally:
                pin.close()

        return chunks()


def build_site(
    manager: ReleaseManager,
    *,
    gate: _t.Callable[[Pin], None] | None = None,
) -> ReleaseSite:
    """Construct a :class:`ReleaseSite` bound to ``manager``."""
    return ReleaseSite(manager, gate=gate)


APP_CONFIG: dict[str, dict[str, object]] = {
    '/': {
        'tools.encode.on': False,
        'tools.gzip.on': False,
        'log.screen': False,
    },
}
