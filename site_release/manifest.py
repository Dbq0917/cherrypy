"""Release manifests, content hashing, and atomic file helpers.

A manifest is the immutable commit record of one release.  It lists every
served file with its byte size and SHA-256 digest plus the files that
must exist for the release to be considered complete.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
import typing as _t

from site_release.errors import (
    IncompleteRelease,
    IntegrityError,
    ManifestError,
    UnsafePathError,
)

MANIFEST_NAME = 'release.json'
VERSION_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')

_CHUNK_SIZE = 64 * 1024


_StrMapping = _t.Mapping[str, str]
_StrSequence = _t.Sequence[str]


def is_valid_version(version: str) -> bool:
    """Return whether ``version`` is a single safe path component."""
    return bool(VERSION_RE.fullmatch(version)) and version not in {'.', '..'}


def normalize_relpath(relpath: str) -> str:
    """Normalize a site-relative path to forward slashes.

    :param relpath: Path as supplied by an HTTP request or a caller.
    :returns: A normalized relative path without leading slashes.
    :raises UnsafePathError: if the path is absolute or contains ``..``.
    """
    text = str(relpath).replace('\\', '/').lstrip('/')
    if not text:
        return ''
    parts: list[str] = []
    for part in text.split('/'):
        if part in ('', '.'):
            continue
        if part == '..':
            raise UnsafePathError(f'path escapes release root: {relpath!r}')
        parts.append(part)
    return '/'.join(parts)


def safe_join(root: os.PathLike[str] | str, relpath: str) -> Path:
    """Join ``root`` and ``relpath`` without allowing escape.

    :param root: The immutable release directory.
    :param relpath: A site-relative path.
    :returns: The resolved absolute path inside ``root``.
    :raises UnsafePathError: if the result would live outside ``root``.
    """
    normalized = normalize_relpath(relpath)
    root_path = Path(root).resolve()
    candidate = (root_path / normalized).resolve()
    if candidate != root_path and root_path not in candidate.parents:
        raise UnsafePathError(f'path escapes release root: {relpath!r}')
    return candidate


def sha256_file(path: os.PathLike[str] | str) -> str:
    """Return the hex SHA-256 digest of a file's contents."""
    digest = hashlib.sha256()
    with open(path, 'rb') as handle:
        for chunk in iter(lambda: handle.read(_CHUNK_SIZE), b''):
            digest.update(chunk)
    return digest.hexdigest()


def atomic_write_bytes(
    path: os.PathLike[str] | str,
    data: bytes,
    *,
    mode: int | None = None,
) -> None:
    """Write ``data`` to ``path`` atomically via a same-directory temp file.

    :param path: Destination file.
    :param data: Byte payload.
    :param mode: Optional permission bits applied before the rename.
    """
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f'.{destination.name}.',
        suffix='.tmp',
        dir=str(destination.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(tmp_path, mode)
        tmp_path.replace(destination)
        _fsync_directory(destination.parent)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _fsync_directory(directory: Path) -> None:
    """Best-effort fsync of a directory so a rename is durable."""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write_json(
    path: os.PathLike[str] | str,
    payload: object,
    *,
    mode: int | None = None,
) -> None:
    """Serialize ``payload`` as pretty JSON and write it atomically."""
    data = json.dumps(payload, ensure_ascii=False, indent=2).encode('utf-8')
    atomic_write_bytes(path, data + b'\n', mode=mode)


@dataclass(frozen=True)
class FileEntry:
    """Checksum record for one file inside a release tree."""

    path: str
    sha256: str
    size: int

    def to_dict(self) -> dict[str, object]:
        """Serialize to a JSON-compatible mapping."""
        return {'path': self.path, 'sha256': self.sha256, 'size': self.size}

    @classmethod
    def from_dict(cls, data: object) -> FileEntry:
        """Build an entry from a decoded manifest mapping."""
        if not isinstance(data, dict):
            raise ManifestError('file entry must be an object')
        try:
            return cls(
                path=str(data['path']),
                sha256=str(data['sha256']),
                size=int(data['size']),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ManifestError(f'malformed file entry: {data!r}') from exc


@dataclass(frozen=True)
class ReleaseManifest:
    """Immutable commit metadata for one release version."""

    version: str
    seq: int
    created_at: str
    files: tuple[FileEntry, ...] = field(default_factory=tuple)
    required: tuple[str, ...] = ('index.html',)
    metadata: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        """Serialize to the on-disk JSON shape."""
        return {
            'version': self.version,
            'seq': self.seq,
            'created_at': self.created_at,
            'required': list(self.required),
            'metadata': dict(self.metadata),
            'files': [entry.to_dict() for entry in self.files],
        }

    @classmethod
    def from_dict(cls, data: object) -> ReleaseManifest:
        """Parse a manifest from decoded JSON."""
        if not isinstance(data, dict):
            raise ManifestError('release manifest must be a JSON object')
        try:
            files = tuple(
                FileEntry.from_dict(item) for item in data.get('files', [])
            )
            required = tuple(str(item) for item in data.get('required', ()))
            metadata_raw = data.get('metadata', {})
            metadata = (
                {str(k): str(v) for k, v in metadata_raw.items()}
                if isinstance(metadata_raw, dict)
                else {}
            )
            return cls(
                version=str(data['version']),
                seq=int(data['seq']),
                created_at=str(data.get('created_at', '')),
                files=files,
                required=required,
                metadata=metadata,
            )
        except ManifestError:
            raise
        except (KeyError, TypeError, ValueError) as exc:
            raise ManifestError(f'malformed release manifest: {exc}') from exc

    def entry_for(self, relpath: str) -> FileEntry | None:
        """Return the checksum entry for ``relpath``, if recorded."""
        normalized = normalize_relpath(relpath)
        for entry in self.files:
            if entry.path == normalized:
                return entry
        return None


def build_manifest(
    tree: os.PathLike[str] | str,
    *,
    version: str,
    seq: int,
    created_at: str,
    required: _StrSequence = ('index.html',),
    metadata: _StrMapping | None = None,
) -> ReleaseManifest:
    """Walk a complete staged tree and build its manifest.

    :param tree: Directory containing the finished release files.
    :param version: The assigned version identifier.
    :param seq: Monotonic publish sequence number.
    :param created_at: ISO-8601 UTC timestamp for the commit.
    :param required: Relative paths that must be present.
    :param metadata: Optional free-form release metadata.
    :returns: The validated manifest.
    :raises IncompleteRelease: if a required file is missing.
    """
    root = Path(tree)
    if not root.is_dir():
        raise IncompleteRelease(f'release source is not a directory: {root}')
    if not is_valid_version(version):
        raise IncompleteRelease(f'invalid version identifier: {version!r}')

    entries: list[FileEntry] = []
    for current, dirnames, filenames in os.walk(root):
        dirnames.sort()
        filenames.sort()
        for filename in filenames:
            path = Path(current) / filename
            if path.is_symlink():
                raise IncompleteRelease(
                    f'symlinks are not allowed in a release tree: {path}'
                )
            if not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            if rel == MANIFEST_NAME:
                continue
            stat = path.stat()
            entries.append(
                FileEntry(
                    path=rel,
                    sha256=sha256_file(path),
                    size=stat.st_size,
                )
            )

    recorded = {entry.path for entry in entries}
    missing = [
        item for item in required if normalize_relpath(item) not in recorded
    ]
    if missing:
        raise IncompleteRelease(
            f'release {version} is incomplete; missing required files: '
            + ', '.join(missing)
        )
    if not entries:
        raise IncompleteRelease(f'release {version} contains no files')

    return ReleaseManifest(
        version=version,
        seq=seq,
        created_at=created_at,
        files=tuple(entries),
        required=tuple(normalize_relpath(item) for item in required),
        metadata=dict(metadata or {}),
    )


def write_manifest(version_dir: Path, manifest: ReleaseManifest) -> Path:
    """Write ``release.json`` into a committed version directory."""
    destination = version_dir / MANIFEST_NAME
    atomic_write_json(destination, manifest.to_dict(), mode=0o444)
    return destination


def read_manifest(version_dir: os.PathLike[str] | str) -> ReleaseManifest:
    """Read and parse the manifest of a committed version directory.

    :raises ManifestError: if the manifest is absent or malformed.
    """
    path = Path(version_dir) / MANIFEST_NAME
    try:
        raw = path.read_text(encoding='utf-8')
    except OSError as exc:
        raise ManifestError(f'cannot read manifest {path}: {exc}') from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ManifestError(f'corrupt manifest {path}: {exc}') from exc
    return ReleaseManifest.from_dict(data)


def verify_file(
    version_dir: os.PathLike[str] | str,
    entry: FileEntry,
) -> None:
    """Verify one file against its manifest entry.

    :raises IntegrityError: if the file is missing, sized wrong, or hashes wrong.
    """
    path = safe_join(version_dir, entry.path)
    try:
        stat = path.stat()
    except OSError as exc:
        raise IntegrityError(f'missing release file {entry.path}') from exc
    if not path.is_file():
        raise IntegrityError(f'release path is not a file: {entry.path}')
    if stat.st_size != entry.size:
        raise IntegrityError(
            f'size mismatch for {entry.path}: '
            f'expected {entry.size}, found {stat.st_size}'
        )
    actual = sha256_file(path)
    if actual != entry.sha256:
        raise IntegrityError(
            f'checksum mismatch for {entry.path}: '
            f'expected {entry.sha256}, found {actual}'
        )


def verify_release(
    version_dir: os.PathLike[str] | str,
    manifest: ReleaseManifest | None = None,
) -> ReleaseManifest:
    """Verify every recorded file and required path of a release.

    :returns: The verified manifest.
    :raises ManifestError: if the manifest cannot be read.
    :raises IntegrityError: if any file fails verification.
    """
    root = Path(version_dir)
    loaded = manifest or read_manifest(root)
    for required in loaded.required:
        target = safe_join(root, required)
        if not target.is_file():
            raise IntegrityError(f'required file missing: {required}')
    for entry in loaded.files:
        verify_file(root, entry)
    return loaded
