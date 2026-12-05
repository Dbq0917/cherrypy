"""Versioned release store: atomic commits, pinned requests, safe GC.

The on-disk layout is intentionally boring and inspectable:

``<store>/state.json``
    Journal of the current/previous/last-good versions and the sequence.
``<store>/current``
    Atomic live pointer: a symlink to ``versions/<version>`` (or a plain
    file holding a version id, for operator-generated pointers).
``<store>/events.jsonl``
    Append-only audit trail of publish, switch, rollback, corruption, GC.
``<store>/release.lock``
    Cross-process advisory lock serializing commits and pointer switches.
``<store>/staging/``
    Half-uploaded trees; nothing here is ever reachable through the pointer.
``<store>/leases/<version>/<lease-id>.lease``
    One marker per in-flight request pinned to a version.
``<store>/versions/<version>/``
    Immutable, read-only release tree plus ``release.json`` manifest.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shutil
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import typing as _t

from site_release.errors import (
    NoAvailableRelease,
    ReleaseError,
    ReleaseNotFound,
)
from site_release.manifest import (
    MANIFEST_NAME,
    ReleaseManifest,
    atomic_write_bytes,
    atomic_write_json,
    build_manifest,
    is_valid_version,
    read_manifest,
    write_manifest,
)

STATE_NAME = 'state.json'
POINTER_NAME = 'current'
EVENTS_NAME = 'events.jsonl'
LOCK_NAME = 'release.lock'
VERSIONS_DIR = 'versions'
STAGING_DIR = 'staging'
LEASES_DIR = 'leases'

_HISTORY_LIMIT = 500


def now_iso() -> str:
    """Return the current UTC time as a second-precision ISO-8601 string."""
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def freeze_tree(root: Path) -> None:
    """Make a committed release tree immutable (dirs 0555, files 0444)."""
    for current, dirnames, filenames in os.walk(root, topdown=False):
        for filename in filenames:
            with contextlib.suppress(OSError):
                (Path(current) / filename).chmod(0o444)
        for dirname in dirnames:
            with contextlib.suppress(OSError):
                (Path(current) / dirname).chmod(0o555)
    with contextlib.suppress(OSError):
        root.chmod(0o555)


def remove_tree(path: Path) -> None:
    """Recursively remove a tree, restoring write bits on frozen trees.

    Unlinking an entry requires write permission on its *parent* directory,
    so every directory is made writable before ``rmtree`` runs.
    """
    if not path.exists() and not path.is_symlink():
        return
    for current, dirnames, filenames in os.walk(path):
        for dirname in dirnames:
            with contextlib.suppress(OSError):
                (Path(current) / dirname).chmod(0o755)
        for filename in filenames:
            with contextlib.suppress(OSError):
                (Path(current) / filename).chmod(0o644)
    with contextlib.suppress(OSError):
        path.chmod(0o755)
    shutil.rmtree(path, ignore_errors=True)


def version_sort_key(version: str) -> int:
    """Extract the numeric suffix of a ``v0001``-style version id."""
    digits = ''.join(ch for ch in version if ch.isdigit())
    return int(digits) if digits else 0


@dataclass(frozen=True)
class Release:
    """An immutable release version and its on-disk root."""

    version: str
    seq: int
    root: Path
    manifest: ReleaseManifest


class Pin:
    """A request-scoped lease on one release version.

    Every file read through a pin is resolved inside the pinned release
    root, so a pointer switch happening during the request cannot change
    the version the request observes.
    """

    __slots__ = ('_closed', '_manager', 'lease_id', 'marker_path', 'release')

    def __init__(self, release: Release, manager: ReleaseManager) -> None:
        """Bind the pin to its release and owning manager."""
        self.release = release
        self._manager = manager
        self.lease_id = ''
        self.marker_path: Path | None = None
        self._closed = False

    def register(self) -> None:
        """Create the durable lease marker and bump the in-process count."""
        self.lease_id = uuid.uuid4().hex
        lease_dir = self._manager.leases_dir / self.release.version
        lease_dir.mkdir(parents=True, exist_ok=True)
        marker = lease_dir / f'{os.getpid()}-{self.lease_id}.lease'
        payload = {
            'lease_id': self.lease_id,
            'version': self.release.version,
            'pid': os.getpid(),
            'started_at': now_iso(),
        }
        atomic_write_bytes(marker, json.dumps(payload).encode('utf-8'))
        self.marker_path = marker
        with self._manager.cond:
            counts = self._manager.active
            counts[self.release.version] = (
                counts.get(self.release.version, 0) + 1
            )

    def resolve(
        self, relpath: str
    ) -> tuple[Path, ReleaseManifest.FileEntry | None]:
        """Resolve a site-relative path inside the pinned root."""
        from site_release.manifest import safe_join

        path = safe_join(self.release.root, relpath)
        entry = self.release.manifest.entry_for(relpath)
        return path, entry

    def verify(
        self, path: Path, entry: ReleaseManifest.FileEntry | None
    ) -> None:
        """Verify a resolved file against the pinned manifest."""
        from site_release.manifest import verify_file
        from site_release.errors import IntegrityError

        if entry is not None:
            verify_file(self.release.root, entry)
        elif not path.is_file():
            raise IntegrityError(f'release file missing: {path.name}')

    def read_bytes(self, relpath: str) -> bytes:
        """Read and integrity-check one file from the pinned release."""
        path, entry = self.resolve(relpath)
        self.verify(path, entry)
        return path.read_bytes()

    def read_text(self, relpath: str, encoding: str = 'utf-8') -> str:
        """Read and decode one file from the pinned release."""
        return self.read_bytes(relpath).decode(encoding)

    def close(self) -> None:
        """Release the lease; idempotent."""
        if self._closed:
            return
        self._closed = True
        if self.marker_path is not None:
            with contextlib.suppress(OSError):
                self.marker_path.unlink()
        with self._manager.cond:
            counts = self._manager.active
            current = counts.get(self.release.version, 0)
            if current > 1:
                counts[self.release.version] = current - 1
            else:
                counts.pop(self.release.version, None)
            self._manager.cond.notify_all()


class ReleaseManager:
    """Manage the versioned store and serve pinned releases."""

    def __init__(self, store: os.PathLike[str] | str) -> None:
        """Open (and create) the store rooted at ``store``."""
        self.root = Path(store)
        self.versions_dir = self.root / VERSIONS_DIR
        self.staging_dir = self.root / STAGING_DIR
        self.leases_dir = self.root / LEASES_DIR
        self.state_path = self.root / STATE_NAME
        self.pointer_path = self.root / POINTER_NAME
        self.events_path = self.root / EVENTS_NAME
        self.lock_path = self.root / LOCK_NAME

        self.root.mkdir(parents=True, exist_ok=True)
        self.versions_dir.mkdir(parents=True, exist_ok=True)
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        self.leases_dir.mkdir(parents=True, exist_ok=True)
        self.lock_path.touch(exist_ok=True)

        self._rlock = threading.RLock()
        self.cond = threading.Condition()
        self.active: dict[str, int] = {}
        self.unhealthy: set[str] = set()

    # -- transaction / journal -----------------------------------------

    @contextmanager
    def _transaction(self) -> _t.Iterator[None]:
        """Serialize mutations in-process and across processes via flock."""
        self._rlock.acquire()
        lock_handle = open(self.lock_path, 'a+')
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
            lock_handle.close()
            self._rlock.release()

    def _read_state(self) -> dict[str, _t.Any]:
        try:
            data = json.loads(self.state_path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _state_is_corrupt(self) -> bool:
        if not self.state_path.exists():
            return False
        try:
            json.loads(self.state_path.read_text(encoding='utf-8'))
        except (OSError, json.JSONDecodeError):
            return True
        return False

    def _append_event(self, event: dict[str, _t.Any]) -> None:
        event = {'at': now_iso(), **event}
        with self.events_path.open('a', encoding='utf-8') as handle:
            handle.write(json.dumps(event, ensure_ascii=False) + '\n')

    # -- pointer / candidate resolution ---------------------------------

    def _pointer_version(self) -> str | None:
        """Read the live pointer, accepting symlink or plain-file forms."""
        try:
            if self.pointer_path.is_symlink():
                target = self.pointer_path.readlink()
                name = Path(target).name
            elif self.pointer_path.is_file():
                text = self.pointer_path.read_text(encoding='utf-8').strip()
                name = Path(text).name if '/' in text else text
            else:
                return None
        except OSError:
            return None
        return name if is_valid_version(name) else None

    def version_ids(self) -> list[str]:
        """Return all committed version ids, oldest sequence first."""
        if not self.versions_dir.is_dir():
            return []
        ids = [
            entry.name
            for entry in self.versions_dir.iterdir()
            if entry.is_dir()
            and is_valid_version(entry.name)
            and (entry / MANIFEST_NAME).is_file()
        ]
        return sorted(ids, key=version_sort_key)

    def _version_ids_desc(self) -> list[str]:
        return sorted(self.version_ids(), key=version_sort_key, reverse=True)

    def _open_release(
        self,
        version: str,
        *,
        raise_on_error: bool = True,
    ) -> Release | None:
        if not is_valid_version(version):
            if raise_on_error:
                raise ReleaseNotFound(f'invalid release version: {version!r}')
            return None
        root = self.versions_dir / version
        try:
            manifest = read_manifest(root)
        except Exception:
            if raise_on_error:
                raise
            return None
        return Release(
            version=manifest.version or version,
            seq=manifest.seq,
            root=root,
            manifest=manifest,
        )

    def candidate_ids(
        self, *, exclude: _t.Container[str] = frozenset()
    ) -> list[str]:
        """Order all versions that could serve traffic after a pointer fault.

        The order is: the pointer target, the journal's current/last-good/
        previous entries, recent history, then the newest directories on
        disk.  Callers filter to versions whose manifests are readable.
        """
        with self._transaction():
            return self._candidate_ids_locked(exclude=exclude)

    def _candidate_ids_locked(
        self,
        state: dict[str, _t.Any] | None = None,
        intended: str | None = None,
        *,
        exclude: _t.Container[str] = frozenset(),
    ) -> list[str]:
        state = state if state is not None else self._read_state()
        ordered: list[str] = []

        def add(value: object) -> None:
            if not isinstance(value, str) or not is_valid_version(value):
                return
            if value in exclude or value in self.unhealthy:
                return
            if value not in ordered:
                ordered.append(value)

        add(intended if intended is not None else self._pointer_version())
        add(state.get('current'))
        add(state.get('last_good'))
        add(state.get('previous'))
        for value in state.get('history', ()):  # type: ignore[union-attr]
            add(value)
        for version in self._version_ids_desc():
            add(version)
        return ordered

    def resolve_current(self) -> Release:
        """Resolve the release that the next request should use.

        If the pointer or journal is torn/corrupt or points at a missing
        release, the manager transparently selects the newest healthy
        candidate and repairs the pointer.
        """
        with self._transaction():
            return self._select_locked()

    def _select_locked(self) -> Release:
        state = self._read_state()
        pointer_version = self._pointer_version()
        state_corrupt = self._state_is_corrupt()
        candidates = self._candidate_ids_locked(
            state=state,
            intended=pointer_version,
        )
        chosen: Release | None = None
        chosen_id: str | None = None
        for version in candidates:
            release = self._open_release(version, raise_on_error=False)
            if release is not None:
                chosen = release
                chosen_id = version
                break
        if chosen is None or chosen_id is None:
            raise NoAvailableRelease(
                f'no healthy release in store {self.root}'
            )
        if state_corrupt or pointer_version != chosen_id:
            self._append_event(
                {
                    'type': 'pointer-repair',
                    'pointer_version': pointer_version,
                    'state_corrupt': state_corrupt,
                    'chosen': chosen_id,
                }
            )
            self._activate_locked(chosen_id, reason='repair', state=state)
            repaired = self._open_release(chosen_id)
            if repaired is not None:
                chosen = repaired
        return chosen

    # -- publishing / switching / rollback -----------------------------

    def publish_directory(
        self,
        source: os.PathLike[str] | str,
        *,
        version: str | None = None,
        required: _t.Sequence[str] = ('index.html',),
        metadata: _t.Mapping[str, str] | None = None,
        switch: bool = True,
    ) -> Release:
        """Validate and commit a directory tree as one immutable release.

        :param source: Directory containing the complete site files.
        :param version: Optional explicit version id (``v0001`` style).
        :param required: Relative files that must be present.
        :param metadata: Arbitrary string metadata stored in the manifest.
        :param switch: When true (default), atomically move the pointer.
        :returns: The committed :class:`Release`.
        :raises IncompleteRelease: if validation fails; nothing is switched.
        :raises ReleaseError: if the version id is invalid or exists.
        """
        source_path = Path(source).expanduser().resolve()
        if not source_path.is_dir():
            raise ReleaseNotFound(
                f'source directory does not exist: {source_path}'
            )

        with self._transaction():
            state = self._read_state()
            seq = int(state.get('seq', 0) or 0) + 1
            version_id = version or f'v{seq:04d}'
            if not is_valid_version(version_id):
                raise ReleaseError(
                    f'invalid version identifier: {version_id!r}'
                )
            version_dir = self.versions_dir / version_id
            if version_dir.exists() or version_dir.is_symlink():
                raise ReleaseError(
                    f'release version already exists: {version_id}'
                )

            stage_dir = (
                self.staging_dir / f'{version_id}-{uuid.uuid4().hex[:12]}'
            )
            try:
                shutil.copytree(source_path, stage_dir, symlinks=False)
                manifest = build_manifest(
                    stage_dir,
                    version=version_id,
                    seq=seq,
                    created_at=now_iso(),
                    required=required,
                    metadata=metadata,
                )
                write_manifest(stage_dir, manifest)
                stage_dir.rename(version_dir)
                freeze_tree(version_dir)
            except BaseException:
                remove_tree(stage_dir)
                raise

            self._append_event(
                {
                    'type': 'published',
                    'version': version_id,
                    'seq': seq,
                    'files': len(manifest.files),
                }
            )
            release = self._open_release(version_id)
            assert release is not None
            if switch:
                self._activate_locked(
                    version_id, reason='publish', state=state
                )
                activated = self._open_release(version_id)
                if activated is not None:
                    release = activated
            return release

    def activate(
        self,
        version: str,
        *,
        reason: str = 'manual',
    ) -> Release:
        """Atomically point the live pointer at an existing release."""
        if not is_valid_version(version):
            raise ReleaseError(f'invalid version identifier: {version!r}')
        with self._transaction():
            release = self._activate_locked(version, reason=reason)
            if release is None:
                raise ReleaseNotFound(f'unknown release version: {version}')
            return release

    def rollback(self, target: str | None = None) -> Release:
        """Switch back to ``target`` or the previous healthy release."""
        with self._transaction():
            state = self._read_state()
            chosen: str | None = None
            if target is not None:
                if (
                    is_valid_version(target)
                    and self._open_release(target, raise_on_error=False)
                    is not None
                    and target not in self.unhealthy
                ):
                    chosen = target
                else:
                    raise ReleaseNotFound(
                        f'rollback target is missing or unhealthy: {target!r}'
                    )
            else:
                candidates = self._candidate_ids_locked(state=state)
                for candidate in candidates:
                    if candidate == state.get('current'):
                        continue
                    if (
                        self._open_release(candidate, raise_on_error=False)
                        is not None
                    ):
                        chosen = candidate
                        break
            if chosen is None:
                raise NoAvailableRelease(
                    'no previous release available to roll back to'
                )
            release = self._activate_locked(
                chosen, reason='rollback', state=state
            )
            if release is None:
                raise ReleaseNotFound(f'rollback failed for version {chosen}')
            return release

    def failover(self, bad_version: str, *, reason: str = 'integrity') -> str:
        """Quarantine a bad release and move the pointer to a healthy one.

        :returns: The version id selected as the replacement.
        :raises NoAvailableRelease: when no healthy candidate remains.
        """
        with self._transaction():
            self.unhealthy.add(bad_version)
            self._append_event(
                {
                    'type': 'corruption',
                    'version': bad_version,
                    'reason': reason,
                }
            )
            candidates = self._candidate_ids_locked(exclude=self.unhealthy)
            for candidate in candidates:
                if (
                    self._open_release(candidate, raise_on_error=False)
                    is not None
                ):
                    self._activate_locked(candidate, reason='repair')
                    return candidate
            raise NoAvailableRelease(
                f'no healthy release remains after {bad_version} was quarantined'
            )

    def _activate_locked(
        self,
        version: str,
        *,
        reason: str,
        state: dict[str, _t.Any] | None = None,
    ) -> Release | None:
        release = self._open_release(version)
        if release is None:
            return None
        current_state = state if state is not None else self._read_state()
        old = current_state.get('current')
        now = now_iso()
        history = [
            item
            for item in current_state.get('history', [])  # type: ignore[union-attr]
            if isinstance(item, str)
        ]
        history.append(version)
        new_state: dict[str, _t.Any] = {
            'current': version,
            'previous': old
            if isinstance(old, str) and old != version
            else current_state.get('previous'),
            'last_good': version,
            'seq': int(current_state.get('seq', 0) or release.seq),
            'history': history[-_HISTORY_LIMIT:],
            'updated_at': now,
        }
        atomic_write_json(self.state_path, new_state)
        self._swap_pointer(version)
        self._append_event(
            {
                'type': 'switch',
                'version': version,
                'from': old,
                'reason': reason,
            }
        )
        if reason == 'rollback':
            self._append_event(
                {'type': 'rolled-back', 'version': version, 'from': old}
            )
        return release

    def _swap_pointer(self, version: str) -> None:
        """Atomically replace the ``current`` symlink with a relative one."""
        tmp_link = (
            self.root / f'.current.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}'
        )
        try:
            os.symlink(Path(VERSIONS_DIR) / version, tmp_link)
            tmp_link.replace(self.pointer_path)
        except BaseException:
            with contextlib.suppress(OSError):
                tmp_link.unlink()
            raise

    # -- request leases --------------------------------------------------

    def acquire(self, version: str | None = None) -> Pin:
        """Acquire a request lease on the current release or a named one."""
        if version is None:
            release = self.resolve_current()
        else:
            with self._transaction():
                release = self._open_release(version)
            if release is None:
                raise ReleaseNotFound(f'unknown release version: {version}')
        pin = Pin(release, self)
        pin.register()
        return pin

    @contextmanager
    def pin(self, version: str | None = None) -> _t.Iterator[Pin]:
        """Context manager yielding a :class:`Pin` for one request."""
        handle = self.acquire(version)
        try:
            yield handle
        finally:
            handle.close()

    def lease_markers(self, version: str | None = None) -> list[Path]:
        """List durable lease marker files, optionally for one version."""
        if version is not None:
            lease_dirs = [self.leases_dir / version]
        else:
            lease_dirs = [
                path for path in self.leases_dir.iterdir() if path.is_dir()
            ]
        markers: list[Path] = []
        for lease_dir in lease_dirs:
            if lease_dir.is_dir():
                markers.extend(
                    sorted(
                        path for path in lease_dir.iterdir() if path.is_file()
                    )
                )
        return markers

    def active_count(self, version: str) -> int:
        """Return the number of in-process leases on ``version``."""
        with self.cond:
            return self.active.get(version, 0)

    # -- garbage collection ----------------------------------------------

    def gc(
        self,
        *,
        retain: int = 2,
        wait: bool = False,
        timeout: float | None = None,
    ) -> list[str]:
        """Remove old releases no longer needed and not in use.

        The current, previous, and last-good versions plus the newest
        ``retain`` versions are always protected.  Versions with active
        leases are kept; with ``wait=True`` the call waits for those
        leases to drain (up to ``timeout`` seconds) before removing them.

        :returns: The version ids removed.
        """
        import time

        deadline = None if timeout is None else time.monotonic() + timeout
        removed: list[str] = []
        with self._transaction():
            state = self._read_state()
            protected = {
                value
                for value in (
                    state.get('current'),
                    state.get('previous'),
                    state.get('last_good'),
                )
                if isinstance(value, str)
            }
            protected.update(self._version_ids_desc()[: max(0, retain)])
            candidates = [
                version
                for version in self.version_ids()
                if version not in protected
            ]
            for version in candidates:
                if wait:
                    with self.cond:
                        while self.active.get(version, 0) > 0 or any(
                            marker.parent.name == version
                            for marker in self.lease_markers(version)
                        ):
                            if deadline is not None:
                                remaining = deadline - time.monotonic()
                                if remaining <= 0:
                                    break
                                self.cond.wait(timeout=remaining)
                            else:
                                self.cond.wait(timeout=1.0)
                busy = self.active.get(version, 0) > 0 or bool(
                    self.lease_markers(version)
                )
                if busy:
                    continue
                remove_tree(self.versions_dir / version)
                remove_tree(self.leases_dir / version)
                self._append_event({'type': 'gc', 'version': version})
                removed.append(version)
        return removed

    # -- observability ---------------------------------------------------

    def state_snapshot(self) -> dict[str, _t.Any]:
        """Return a copy of the persisted journal state."""
        return dict(self._read_state())

    def status(self) -> dict[str, _t.Any]:
        """Return a JSON-serializable snapshot for health/state endpoints."""
        state = self._read_state()
        with self.cond:
            active = {
                version: count
                for version, count in self.active.items()
                if count > 0
            }
        leases = {
            version: len(self.lease_markers(version))
            for version in self.version_ids()
        }
        return {
            'ok': True,
            'store': str(self.root),
            'current': state.get('current'),
            'previous': state.get('previous'),
            'last_good': state.get('last_good'),
            'seq': state.get('seq'),
            'versions': self.version_ids(),
            'active_handles': active,
            'lease_markers': leases,
            'unhealthy': sorted(self.unhealthy),
        }
