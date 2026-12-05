"""One cache for list snapshots and every tab's pagination position.

The pagination model splits two concerns that the old page-number routing
mixed together:

* a :class:`Snapshot` is an immutable, read-only freeze of one filtered
  product list at one catalog generation.  Every page of a traversal
  reads the same snapshot, so operator add/remove actions cannot cause
  duplicate or missing rows; the reported total is the snapshot total
  and never changes between pages;
* a :class:`PageSession` is one browser tab's paging position.  The
  client only holds an opaque signed :data:`page_token`; the offset lives
  exclusively in this cache.  Each tab gets its own session, so two tabs
  opening the same filter page independently.

Snapshots and session positions are appended as checksummed batch
records to JSONL journals under ``<data_dir>/journal``.  Replaying the
journals on construction restores the cache after a process restart,
and the HMAC signing secret is persisted next to the journals so issued
credentials keep verifying.  A torn or corrupt tail line is skipped and
reported in :attr:`PaginationCache.recovery_warnings` instead of taking
down the whole cache.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import threading
import time
import uuid
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from filelock import FileLock


JOURNAL_VERSION = 1
SNAPSHOT_JOURNAL = 'snapshots.jsonl'
SESSION_JOURNAL = 'sessions.jsonl'
SECRET_FILE = 'secret.key'
LOCK_FILE = 'cache.lock'


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class PaginationError(Exception):
    """Base class for credential/snapshot failures.

    Every such failure tells the client to restart the list flow
    (re-open the first page) instead of silently switching datasets.
    """

    code = 'pagination_error'
    status = 400
    restart = True


class CredentialInvalid(PaginationError):
    """The token is malformed, forged or signed by another cache."""

    code = 'credential_invalid'
    status = 401


class CredentialExpired(PaginationError):
    """The credential or its snapshot has outlived its TTL."""

    code = 'credential_expired'
    status = 410


class CredentialMismatch(PaginationError):
    """The token's generation/fingerprint no longer matches the cache."""

    code = 'credential_mismatch'
    status = 409


class FilterFingerprintMismatch(PaginationError):
    """A page request carries filter parameters bound to another list."""

    code = 'filter_fingerprint_mismatch'
    status = 409


# ---------------------------------------------------------------------------
# Filter fingerprints
# ---------------------------------------------------------------------------


def canonical_filter(
    status: str = 'onsale',
    category: str = 'all',
    keyword: str = '',
) -> dict[str, str]:
    """Normalize the filter parameters that identify a list."""
    status_norm = (status or 'onsale').strip().lower()
    if status_norm not in ('onsale', 'offshelf', 'all'):
        status_norm = 'onsale'
    category_norm = (category or 'all').strip().lower() or 'all'
    keyword_norm = (keyword or '').strip().lower()
    return {
        'status': status_norm,
        'category': category_norm,
        'keyword': keyword_norm,
    }


def filter_fingerprint(flt: dict[str, str]) -> str:
    """Stable, short, one-way fingerprint of a canonical filter."""
    body = json.dumps(
        flt,
        sort_keys=True,
        separators=(',', ':'),
        ensure_ascii=False,
    ).encode('utf-8')
    return 'fp_' + hashlib.sha256(body).hexdigest()[:20]


# ---------------------------------------------------------------------------
# Persisted records
# ---------------------------------------------------------------------------


@dataclass
class Snapshot:
    """Immutable frozen rows for one filter at one catalog generation."""

    snapshot_id: str
    generation: int
    catalog_generation: int
    fingerprint: str
    filter: dict[str, str]
    total: int
    items: list[dict[str, Any]]
    created_at: float
    expires_at: float
    batch_id: str = ''

    def to_record(self) -> dict[str, Any]:
        return {
            'snapshot_id': self.snapshot_id,
            'generation': self.generation,
            'catalog_generation': self.catalog_generation,
            'fingerprint': self.fingerprint,
            'filter': self.filter,
            'total': self.total,
            'items': self.items,
            'created_at': self.created_at,
            'expires_at': self.expires_at,
            'batch_id': self.batch_id,
        }

    @classmethod
    def from_record(cls, record: dict[str, Any]) -> Snapshot:
        return cls(
            snapshot_id=str(record['snapshot_id']),
            generation=int(record['generation']),
            catalog_generation=int(record['catalog_generation']),
            fingerprint=str(record['fingerprint']),
            filter=dict(record.get('filter') or {}),
            total=int(record['total']),
            items=list(record.get('items') or []),
            created_at=float(record['created_at']),
            expires_at=float(record['expires_at']),
            batch_id=str(record.get('batch_id', '')),
        )


@dataclass
class PageSession:
    """Per-tab pagination position stored in the one cache."""

    session_id: str
    snapshot_id: str
    generation: int
    fingerprint: str
    filter: dict[str, str]
    page_size: int
    offset: int = 0
    rev: int = 1
    created_at: float = 0.0
    expires_at: float = 0.0

    def to_record(self) -> dict[str, Any]:
        return {
            'session_id': self.session_id,
            'snapshot_id': self.snapshot_id,
            'generation': self.generation,
            'fingerprint': self.fingerprint,
            'filter': self.filter,
            'page_size': self.page_size,
            'offset': self.offset,
            'rev': self.rev,
            'created_at': self.created_at,
            'expires_at': self.expires_at,
        }

    @classmethod
    def from_record(cls, record: dict[str, Any]) -> PageSession:
        return cls(
            session_id=str(record['session_id']),
            snapshot_id=str(record['snapshot_id']),
            generation=int(record['generation']),
            fingerprint=str(record['fingerprint']),
            filter=dict(record.get('filter') or {}),
            page_size=int(record['page_size']),
            offset=int(record.get('offset', 0)),
            rev=int(record.get('rev', 1)),
            created_at=float(record.get('created_at', 0.0)),
            expires_at=float(record.get('expires_at', 0.0)),
        )


@dataclass
class ListOpening:
    """Outcome of opening a list: snapshot, tab session, token, page 1."""

    snapshot: Snapshot
    session: PageSession
    token: str
    items: list[dict[str, Any]]
    has_more: bool


@dataclass
class PageResult:
    """One fetched page together with the session's updated position."""

    snapshot: Snapshot
    session: PageSession
    token: str
    page: int
    items: list[dict[str, Any]]
    has_more: bool


# ---------------------------------------------------------------------------
# Signed page credentials
# ---------------------------------------------------------------------------


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')


def _b64decode(text: str) -> bytes:
    padding = '=' * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


class TokenCodec:
    """HMAC-signed opaque-ish page tokens.

    The token payload binds the credential to a session, a snapshot
    generation and a filter fingerprint.  The secret lives in the cache
    directory so tokens survive a process restart.
    """

    def __init__(self, secret: bytes) -> None:
        """Create a codec around a 32-byte HMAC signing secret."""
        if len(secret) < 16:
            raise ValueError('signing secret is too short')
        self._secret = secret

    @classmethod
    def load_or_create(cls, path: Path) -> TokenCodec:
        if path.exists():
            secret = path.read_bytes()
            if len(secret) >= 16:
                return cls(secret)
        secret = secrets_token_bytes(32)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        fd = os.open(str(path), flags, 0o600)
        try:
            with os.fdopen(fd, 'wb') as handle:
                handle.write(secret)
                handle.flush()
                os.fsync(handle.fileno())
        except Exception:
            try:
                path.unlink()
            except OSError:
                pass
            raise
        return cls(secret)

    def issue(self, payload: dict[str, Any]) -> str:
        body = _b64encode(
            json.dumps(
                payload,
                sort_keys=True,
                separators=(',', ':'),
                ensure_ascii=False,
            ).encode('utf-8'),
        )
        signature = hmac.new(
            self._secret,
            body.encode('ascii'),
            hashlib.sha256,
        ).digest()
        return f'{body}.{_b64encode(signature)}'

    def verify(self, token: str) -> dict[str, Any]:
        try:
            return self._decode_token(token)
        except Exception as exc:  # malformed, tampered or foreign token
            raise CredentialInvalid(
                'page credential is invalid or tampered'
            ) from exc

    def _decode_token(self, token: str) -> dict[str, Any]:
        body, signature_text = token.split('.', 1)
        expected = hmac.new(
            self._secret,
            body.encode('ascii'),
            hashlib.sha256,
        ).digest()
        provided = _b64decode(signature_text)
        if not hmac.compare_digest(expected, provided):
            raise ValueError('bad signature')
        payload = json.loads(_b64decode(body).decode('utf-8'))
        if not isinstance(payload, dict):
            raise ValueError('bad payload')
        return payload


def secrets_token_bytes(length: int) -> bytes:
    return os.urandom(length)


def _envelope_checksum(envelope: dict[str, Any]) -> str:
    raw = json.dumps(
        envelope,
        sort_keys=True,
        separators=(',', ':'),
        ensure_ascii=False,
    ).encode('utf-8')
    return f'crc{zlib.crc32(raw) & 0xFFFFFFFF:08x}'


# ---------------------------------------------------------------------------
# The one cache
# ---------------------------------------------------------------------------


class PaginationCache:
    """Owns snapshots, sessions, credentials and their disk journal."""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        ttl_seconds: float = 3_600.0,
        page_size: int = 20,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """Open or create ``data_dir`` and replay its batch journals."""
        self.data_dir = Path(data_dir)
        self.journal_dir = self.data_dir / 'journal'
        self.journal_dir.mkdir(parents=True, exist_ok=True)
        self.ttl_seconds = float(ttl_seconds)
        self.default_page_size = int(page_size)
        self._clock = clock
        self._lock = threading.RLock()
        self._file_lock = FileLock(str(self.data_dir / LOCK_FILE), timeout=30)
        self.codec = TokenCodec.load_or_create(self.data_dir / SECRET_FILE)
        self._snapshots: dict[str, Snapshot] = {}
        self._snapshot_key_index: dict[tuple[str, int], str] = {}
        self._sessions: dict[str, PageSession] = {}
        self._snapshot_seq = 0
        self._batch_seq = 0
        self.recovery_warnings: list[str] = []
        self._replay_journals()

    # -- persistence -------------------------------------------------------

    def _journal_path(self, filename: str) -> Path:
        return self.journal_dir / filename

    def _append_batch(
        self,
        filename: str,
        kind: str,
        records: list[dict[str, Any]],
    ) -> str:
        with self._lock:
            self._batch_seq += 1
            batch_id = f'b_{uuid.uuid4().hex[:16]}'
            envelope: dict[str, Any] = {
                'v': JOURNAL_VERSION,
                'kind': kind,
                'batch_id': batch_id,
                'seq': self._batch_seq,
                'ts': self._clock(),
                'records': records,
            }
            envelope['crc'] = _envelope_checksum(envelope)
            line = json.dumps(
                envelope,
                ensure_ascii=False,
                separators=(',', ':'),
            )
            path = self._journal_path(filename)
            with self._file_lock:
                with path.open('a', encoding='utf-8') as handle:
                    handle.write(line + '\n')
                    handle.flush()
                    os.fsync(handle.fileno())
            return batch_id

    def _replay_journals(self) -> None:
        self._replay_snapshot_journal()
        self._replay_session_journal()

    def _replay_snapshot_journal(self) -> None:
        self._replay_journal_file(
            SNAPSHOT_JOURNAL,
            'snapshot-batch',
            self._apply_snapshot_batch,
        )

    def _replay_session_journal(self) -> None:
        self._replay_journal_file(
            SESSION_JOURNAL,
            'session-batch',
            self._apply_session_batch,
        )

    def _replay_journal_file(
        self,
        filename: str,
        expected_kind: str,
        apply_batch: Callable[[dict[str, Any]], None],
    ) -> None:
        path = self._journal_path(filename)
        if not path.exists():
            return
        with path.open('r', encoding='utf-8', errors='replace') as handle:
            for line_number, line in enumerate(handle, start=1):
                line = line.strip()
                if not line:
                    continue
                try:
                    envelope = json.loads(line)
                    self._validate_envelope(envelope, expected_kind)
                    apply_batch(envelope)
                except Exception as exc:  # keep replaying later good batches
                    self.recovery_warnings.append(
                        f'{filename}:{line_number}: {exc}',
                    )

    def _apply_snapshot_batch(self, envelope: dict[str, Any]) -> None:
        for raw_record in envelope.get('records', []):
            snapshot = Snapshot.from_record(raw_record)
            self._snapshots[snapshot.snapshot_id] = snapshot
            key = (snapshot.fingerprint, snapshot.catalog_generation)
            self._snapshot_key_index.setdefault(key, snapshot.snapshot_id)
            self._snapshot_seq = max(self._snapshot_seq, snapshot.generation)
            self._batch_seq = max(self._batch_seq, int(envelope.get('seq', 0)))

    def _apply_session_batch(self, envelope: dict[str, Any]) -> None:
        for raw_record in envelope.get('records', []):
            session = PageSession.from_record(raw_record)
            # Later batches carry the newest position state.
            self._sessions[session.session_id] = session
            self._batch_seq = max(self._batch_seq, int(envelope.get('seq', 0)))

    @staticmethod
    def _validate_envelope(
        envelope: Any,
        expected_kind: str,
    ) -> None:
        if not isinstance(envelope, dict):
            raise ValueError('journal line is not an object')
        if envelope.get('v') != JOURNAL_VERSION:
            raise ValueError('unsupported journal version')
        if envelope.get('kind') != expected_kind:
            raise ValueError(f'unexpected batch kind {envelope.get("kind")!r}')
        checksum = envelope.get('crc')
        body = {key: value for key, value in envelope.items() if key != 'crc'}
        if checksum != _envelope_checksum(body):
            raise ValueError('batch checksum mismatch')
        if not isinstance(envelope.get('records'), list):
            raise ValueError('batch records are not a list')

    # -- list opening ------------------------------------------------------

    def open_list(
        self,
        *,
        flt: dict[str, str],
        items: list[dict[str, Any]],
        catalog_generation: int,
        page_size: int | None = None,
        now: float | None = None,
    ) -> ListOpening:
        """Freeze (or reuse) the snapshot for ``flt`` and open a tab session.

        The snapshot is shared by every credential opened for the same
        filter fingerprint and the same catalog generation; the session
        and its offset are unique per call (per browser tab).
        """
        current = self._clock() if now is None else now
        size = int(page_size or self.default_page_size)
        if size < 1:
            raise ValueError('page_size must be >= 1')
        fingerprint = filter_fingerprint(flt)
        with self._lock:
            snapshot = self._find_reusable_snapshot(
                fingerprint,
                catalog_generation,
                current,
            )
            if snapshot is None:
                self._snapshot_seq += 1
                snapshot = Snapshot(
                    snapshot_id=f'snap_{uuid.uuid4().hex[:16]}',
                    generation=self._snapshot_seq,
                    catalog_generation=int(catalog_generation),
                    fingerprint=fingerprint,
                    filter=dict(flt),
                    total=len(items),
                    items=list(items),
                    created_at=current,
                    expires_at=current + self.ttl_seconds,
                )
                snapshot.batch_id = self._append_batch(
                    SNAPSHOT_JOURNAL,
                    'snapshot-batch',
                    [snapshot.to_record()],
                )
                self._snapshots[snapshot.snapshot_id] = snapshot
                self._snapshot_key_index[
                    (fingerprint, snapshot.catalog_generation)
                ] = snapshot.snapshot_id

            session = PageSession(
                session_id=f'sess_{uuid.uuid4().hex[:16]}',
                snapshot_id=snapshot.snapshot_id,
                generation=snapshot.generation,
                fingerprint=fingerprint,
                filter=dict(flt),
                page_size=size,
                # The opening response already serves page one, so the
                # cached position starts just after it; the first
                # ``get_page`` call therefore returns page two.
                offset=min(size, snapshot.total),
                rev=1,
                created_at=current,
                expires_at=current + self.ttl_seconds,
            )
            self._sessions[session.session_id] = session
            self._append_batch(
                SESSION_JOURNAL,
                'session-batch',
                [session.to_record()],
            )
            token = self.codec.issue(
                {
                    'v': JOURNAL_VERSION,
                    'sid': session.session_id,
                    'snap': snapshot.snapshot_id,
                    'gen': snapshot.generation,
                    'fp': snapshot.fingerprint,
                    'exp': int(session.expires_at),
                }
            )
            first_items = snapshot.items[:size]
            return ListOpening(
                snapshot=snapshot,
                session=session,
                token=token,
                items=first_items,
                has_more=len(first_items) < snapshot.total,
            )

    def _find_reusable_snapshot(
        self,
        fingerprint: str,
        catalog_generation: int,
        now: float,
    ) -> Snapshot | None:
        snapshot_id = self._snapshot_key_index.get(
            (fingerprint, int(catalog_generation)),
        )
        if snapshot_id is None:
            return None
        snapshot = self._snapshots.get(snapshot_id)
        if snapshot is None or snapshot.expires_at <= now:
            return None
        return snapshot

    # -- paging ------------------------------------------------------------

    def get_page(
        self,
        token: str,
        *,
        request_filter: dict[str, str] | None = None,
        now: float | None = None,
    ) -> PageResult:
        """Return the session's next page and advance its cached position."""
        current = self._clock() if now is None else now
        payload = self.codec.verify(token)
        if payload.get('v') != JOURNAL_VERSION:
            raise CredentialInvalid('unsupported credential version')
        expires = payload.get('exp')
        if not isinstance(expires, (int, float)) or expires <= current:
            raise CredentialExpired('page credential has expired')

        session_id = str(payload.get('sid', ''))
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None:
                raise CredentialInvalid('pagination session is unknown')
            if session.expires_at <= current:
                raise CredentialExpired('pagination session has expired')
            snapshot = self._snapshots.get(session.snapshot_id)
            if snapshot is None:
                raise CredentialInvalid('snapshot for credential is missing')

            if (
                payload.get('snap') != snapshot.snapshot_id
                or payload.get('gen') != snapshot.generation
                or payload.get('fp') != snapshot.fingerprint
                or payload.get('fp') != session.fingerprint
                or snapshot.fingerprint != session.fingerprint
            ):
                raise CredentialMismatch(
                    'credential generation or filter fingerprint does not match '
                    'the cached snapshot',
                )

            if request_filter is not None:
                request_fingerprint = filter_fingerprint(request_filter)
                if request_fingerprint != session.fingerprint:
                    raise FilterFingerprintMismatch(
                        'request filter does not match the credential filter; '
                        're-open the list',
                    )

            start = session.offset
            size = session.page_size
            page_items = snapshot.items[start : start + size]
            page_number = start // size + 1
            session.offset = min(start + len(page_items), snapshot.total)
            session.rev += 1
            self._append_batch(
                SESSION_JOURNAL,
                'session-batch',
                [session.to_record()],
            )
            return PageResult(
                snapshot=snapshot,
                session=session,
                token=token,
                page=page_number,
                items=page_items,
                has_more=session.offset < snapshot.total,
            )

    # -- diagnostics -------------------------------------------------------

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                'snapshots': len(self._snapshots),
                'sessions': len(self._sessions),
                'journal_batches': self._batch_seq,
                'recovery_warnings': len(self.recovery_warnings),
            }
