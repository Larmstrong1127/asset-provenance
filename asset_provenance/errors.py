"""Exception types raised by the registry."""

from __future__ import annotations


class ProvenanceError(Exception):
    """Base class for all registry errors."""


class UnknownAssetError(ProvenanceError):
    """Raised when a hash (or hash prefix) does not resolve to a registered asset."""


class AmbiguousHashError(ProvenanceError):
    """Raised when a hash prefix matches more than one registered asset."""


class CycleError(ProvenanceError):
    """Raised when a derivation edge would introduce a cycle in the lineage DAG."""


class DuplicateDerivationError(ProvenanceError):
    """Raised when the exact same (parent, child, transform) edge already exists."""
