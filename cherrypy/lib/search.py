"""In-memory full-text search index for a directory of pages.

The index scans a directory of text pages once, in the background, and
keeps the result in process memory. Worker threads share a single
index instance, so they all observe the same search results.
:meth:`SearchIndex.refresh` reconciles the index with the directory
state: newly added pages are indexed, modified pages are re-read and
deleted pages disappear, without ever scanning the files while a
query is served.

Pages that cannot be decoded are skipped individually -- one bad
page never prevents the rest of the site from being searched.

Matching is case-insensitive and uses AND semantics: a page matches
a query only when every whitespace-separated query term occurs in it.
"""

from __future__ import annotations

import os
import threading
import typing as _t

if _t.TYPE_CHECKING:
    import collections.abc as _c


_DEFAULT_SUFFIXES: _t.Final[_c.Sequence[str]] = (
    '.html',
    '.htm',
    '.txt',
)
_WORD_CHARS = frozenset('abcdefghijklmnopqrstuvwxyz0123456789')


class _FileSignature(_t.NamedTuple):
    """Modification time and size identifying a page's content."""

    mtime: int
    size: int


def _tokenize(text: str) -> _c.Sequence[str]:
    """Split text into lowercase alphanumeric word tokens."""
    return tuple(
        ''.join(char for char in token if char in _WORD_CHARS)
        for token in text.lower().split()
    )


class SearchIndex:
    """Thread-safe in-memory index of the text pages in a directory.

    The first full scan runs in a background thread started by
    :meth:`start`, so requests are never blocked while the whole site
    is read. Queries issued before the scan finishes search whatever
    has been indexed so far.
    """

    def __init__(
        self,
        root: _t.Union[str, os.PathLike[str]],
        suffixes: _c.Sequence[str] = _DEFAULT_SUFFIXES,
    ) -> None:
        """Initialize the index.

        :param root: Directory whose pages are indexed, searched
            recursively.
        :param suffixes: File suffixes that identify indexable pages.
        """
        self.root = os.fspath(root)
        self.suffixes = tuple(suffixes)
        self._lock = threading.Lock()
        self._entries: dict[str, _IndexEntry] = {}
        self._scan_thread: _t.Optional[threading.Thread] = None
        self.scan_count = 0

    def start(self) -> None:
        """Start the initial full scan in a background thread."""
        with self._lock:
            if self._scan_thread is not None:
                return
            thread = threading.Thread(
                target=self.refresh,
                name='SearchIndex scan',
                daemon=True,
            )
            self._scan_thread = thread
            thread.start()

    def join(self, timeout: _t.Optional[float] = None) -> None:
        """Wait for the initial background scan to finish.

        :param timeout: Maximum seconds to wait, or ``None`` to wait
            indefinitely.
        """
        with self._lock:
            thread = self._scan_thread
        if thread is not None:
            thread.join(timeout)

    def is_scanning(self) -> bool:
        """Return whether the initial background scan is still running."""
        with self._lock:
            thread = self._scan_thread
        return thread is not None and thread.is_alive()

    def indexed_pages(self) -> tuple[str, ...]:
        """Return the currently indexed site-relative page paths."""
        with self._lock:
            return tuple(sorted(self._entries))

    def refresh(self) -> None:
        """Reconcile the index with the current directory state.

        Added pages are indexed, modified pages are re-read, deleted
        pages are removed and pages that fail to decode are skipped.
        """
        current = self._scan_paths()
        with self._lock:
            previous = self._entries
        updated = dict(previous)
        for path in previous.keys() - current.keys():
            del updated[path]
        for path, signature in current.items():
            entry = previous.get(path)
            if entry is None or entry.signature != signature:
                page = type(self)._read_page(os.path.join(self.root, path))
                if page is None:
                    updated.pop(path, None)
                else:
                    updated[path] = _IndexEntry(
                        signature=signature,
                        tokens=page,
                    )
        with self._lock:
            self._entries = updated
            self.scan_count += 1

    def search(self, query: str) -> tuple[str, ...]:
        """Return the paths of pages matching every query term.

        :param query: Whitespace-separated search terms. Matching is
            case-insensitive and requires every term to occur on the
            page (AND semantics).
        :returns: Site-relative page paths, sorted alphabetically.
        """
        terms = _tokenize(query)
        if not terms:
            return ()
        with self._lock:
            entries = self._entries
        return tuple(
            sorted(
                path
                for path, entry in entries.items()
                if all(term in entry.tokens for term in terms)
            )
        )

    def _scan_paths(self) -> dict[str, _FileSignature]:
        signatures: dict[str, _FileSignature] = {}
        for directory, _dirs, files in os.walk(self.root):
            for name in files:
                if not any(
                    name.lower().endswith(suffix) for suffix in self.suffixes
                ):
                    continue
                full_path = os.path.join(directory, name)
                try:
                    stat_result = os.stat(full_path)
                except OSError:
                    continue
                site_path = os.path.relpath(full_path, self.root)
                signatures[site_path] = _FileSignature(
                    mtime=int(stat_result.st_mtime),
                    size=stat_result.st_size,
                )
        return signatures

    @staticmethod
    def _read_page(path: str) -> _t.Optional[frozenset[str]]:
        try:
            with open(path, encoding='utf-8') as page_file:
                content = page_file.read()
        except (OSError, UnicodeDecodeError):
            return None
        return frozenset(_tokenize(content))


class _IndexEntry:
    """Tokens of one indexed page together with its file signature."""

    __slots__ = ('signature', 'tokens')

    def __init__(
        self,
        signature: _FileSignature,
        tokens: frozenset[str],
    ) -> None:
        """Initialize an index entry.

        :param signature: Modification time and size the entry was
            built from.
        :param tokens: Lowercase word tokens contained in the page.
        """
        self.signature = signature
        self.tokens = tokens


class _IndexRegistry:
    """Process-wide registry of shared, already-started indexes."""

    def __init__(self) -> None:
        """Initialize an empty registry and its guard lock."""
        self._lock = threading.Lock()
        self._indexes: dict[str, SearchIndex] = {}

    def get_index(
        self,
        root: _t.Union[str, os.PathLike[str]],
        suffixes: _c.Sequence[str] = _DEFAULT_SUFFIXES,
    ) -> SearchIndex:
        """Return the shared index for a directory.

        All callers asking for the same (normalized) directory get
        the same :class:`SearchIndex` instance, which is what makes
        results identical across worker threads. The index is created
        and its background scan started on first use.

        :param root: Directory whose pages are indexed.
        :param suffixes: File suffixes that identify indexable pages;
            only used when the index is first created.
        :returns: The shared, already started index for ``root``.
        """
        normalized = os.path.normpath(os.fspath(root))
        with self._lock:
            index = self._indexes.get(normalized)
            if index is None:
                index = SearchIndex(normalized, suffixes=suffixes)
                index.start()
                self._indexes[normalized] = index
            return index


_registry = _IndexRegistry()


def get_index(
    root: _t.Union[str, os.PathLike[str]],
    suffixes: _c.Sequence[str] = _DEFAULT_SUFFIXES,
) -> SearchIndex:
    """Return the process-wide shared index for a directory.

    See :meth:`_IndexRegistry.get_index` for the sharing and lifecycle
    semantics.

    :param root: Directory whose pages are indexed.
    :param suffixes: File suffixes that identify indexable pages;
        only used when the index is first created.
    :returns: The shared, already started index for ``root``.
    """
    return _registry.get_index(root, suffixes=suffixes)
