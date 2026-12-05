"""Snapshot-consistent product list pagination built on CherryPy.

Public core API (does not import CherryPy):

* :class:`ProductCatalog` -- mutable live catalog with a generation;
* :class:`PaginationCache` -- the single disk-backed cache holding
  immutable filter snapshots and per-tab pagination positions;
* :func:`canonical_filter` / :func:`filter_fingerprint` -- filter identity.

The CherryPy HTTP application lives in :mod:`product_pagination.app` and
the runnable demo in :mod:`product_pagination.demo`
(``python -m product_pagination``).
"""

from __future__ import annotations

from .catalog import Product, ProductCatalog
from .store import (
    CredentialExpired,
    CredentialInvalid,
    CredentialMismatch,
    FilterFingerprintMismatch,
    PageResult,
    PageSession,
    PaginationCache,
    PaginationError,
    Snapshot,
    canonical_filter,
    filter_fingerprint,
)

__version__ = '1.0.0'

__all__ = [
    'CredentialExpired',
    'CredentialInvalid',
    'CredentialMismatch',
    'FilterFingerprintMismatch',
    'PageResult',
    'PageSession',
    'PaginationCache',
    'PaginationError',
    'Product',
    'ProductCatalog',
    'Snapshot',
    'canonical_filter',
    'filter_fingerprint',
]
