"""Atomic, versioned release layer for CherryPy static sites.

The package replaces the traditional "upload a directory and flip a
pointer" deployment with immutable, checksummed releases managed by
:class:`site_release.store.ReleaseManager`.

Each publish is one commit: a complete, validated tree is moved into
``versions/<version>`` and the live pointer is switched atomically.
Requests pin the version they start on through
:meth:`ReleaseManager.pin`, so an in-flight request never observes a
half-new tree.  Old releases stay on disk until every active lease is
released and an explicit garbage collection removes them.
"""

from __future__ import annotations

from site_release.demo import seed_demo_store
from site_release.errors import (
    IntegrityError,
    ManifestError,
    NoAvailableRelease,
    PointerError,
    ReleaseError,
    IncompleteRelease,
    ReleaseNotFound,
)
from site_release.manifest import ReleaseManifest, FileEntry
from site_release.store import Pin, Release, ReleaseManager

__version__ = '1.0.0'

__all__ = [
    'FileEntry',
    'IncompleteRelease',
    'IntegrityError',
    'ManifestError',
    'NoAvailableRelease',
    'Pin',
    'PointerError',
    'Release',
    'ReleaseError',
    'ReleaseManager',
    'ReleaseManifest',
    'ReleaseNotFound',
    'seed_demo_store',
]
