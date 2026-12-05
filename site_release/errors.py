"""Exception hierarchy for the release manager."""

from __future__ import annotations


class ReleaseError(Exception):
    """Base class for every failure raised by the release layer."""


class IncompleteRelease(ReleaseError):
    """A staged tree is missing required files or failed validation."""


class ReleaseNotFound(ReleaseError):
    """The requested release version does not exist."""


class ManifestError(ReleaseError):
    """A release manifest is missing, unreadable, or malformed."""


class IntegrityError(ReleaseError):
    """A file does not match the size or checksum recorded in its manifest."""


class PointerError(ReleaseError):
    """The live pointer cannot be resolved to a release."""


class NoAvailableRelease(ReleaseError):
    """No healthy release can be selected for serving or rollback."""


class UnsafePathError(ReleaseError):
    """A requested relative path escapes the release root."""
