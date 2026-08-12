"""Value types crossing the registry boundary."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class GenerationMeta:
    """What a generator recorded about how an asset was produced.

    Every field is optional. Real pipelines record wildly different subsets, and
    a registry that demands a full record simply does not get used.
    """

    backend: str | None = None
    model: str | None = None
    prompt: str | None = None
    negative_prompt: str | None = None
    seed: int | None = None
    sampler: str | None = None
    steps: int | None = None
    cfg: float | None = None
    checkpoint: str | None = None
    duration_s: float | None = None
    created_at: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Asset:
    """A registered asset, keyed by the SHA-256 of its bytes."""

    hash: str
    path: str
    size_bytes: int
    media_type: str
    registered_at: str
    metadata_source: str
    backend: str | None = None
    model: str | None = None
    prompt: str | None = None
    negative_prompt: str | None = None
    seed: int | None = None
    sampler: str | None = None
    steps: int | None = None
    cfg: float | None = None
    checkpoint: str | None = None
    duration_s: float | None = None
    created_at: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def short(self) -> str:
        """First 12 hex characters of the hash, for human-facing output."""
        return self.hash[:12]

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Asset:
        parsed: dict[str, Any] = json.loads(row["extra"])
        return cls(
            hash=row["hash"],
            path=row["path"],
            size_bytes=row["size_bytes"],
            media_type=row["media_type"],
            registered_at=row["registered_at"],
            metadata_source=row["metadata_source"],
            backend=row["backend"],
            model=row["model"],
            prompt=row["prompt"],
            negative_prompt=row["negative_prompt"],
            seed=row["seed"],
            sampler=row["sampler"],
            steps=row["steps"],
            cfg=row["cfg"],
            checkpoint=row["checkpoint"],
            duration_s=row["duration_s"],
            created_at=row["created_at"],
            extra=parsed,
        )


@dataclass(frozen=True, slots=True)
class Derivation:
    """A directed edge: `child_hash` was produced from `parent_hash`."""

    parent_hash: str
    child_hash: str
    transform: str
    recorded_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Derivation:
        return cls(
            parent_hash=row["parent_hash"],
            child_hash=row["child_hash"],
            transform=row["transform"],
            recorded_at=row["recorded_at"],
        )


@dataclass(frozen=True, slots=True)
class RegisterResult:
    """Outcome of a register call.

    `created` is False when these exact bytes were already registered, which is
    how callers detect the idempotent no-op.
    """

    hash: str
    created: bool
    asset: Asset
