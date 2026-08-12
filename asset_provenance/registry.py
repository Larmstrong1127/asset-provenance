"""The provenance registry: register assets, record derivations, query lineage."""

from __future__ import annotations

import json
import sqlite3
from collections import deque
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType

from asset_provenance.errors import (
    AmbiguousHashError,
    CycleError,
    DuplicateDerivationError,
    UnknownAssetError,
)
from asset_provenance.hashing import classify_media, hash_file
from asset_provenance.models import Asset, Derivation, GenerationMeta, RegisterResult
from asset_provenance.schema import SCHEMA_SQL, SCHEMA_VERSION

MIN_PREFIX_LEN = 6


def _utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Registry:
    """SQLite-backed provenance store.

    Usable as a context manager::

        with Registry.open(Path("provenance.db")) as reg:
            reg.register(Path("frame.png"))
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    # ---------------------------------------------------------------- lifecycle

    @classmethod
    def open(cls, db_path: Path | str) -> Registry:
        """Open (creating if needed) a registry database."""
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        conn.executescript(SCHEMA_SQL)
        conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        conn.commit()
        return cls(conn)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Registry:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    # ---------------------------------------------------------------- registering

    def register(
        self,
        path: Path,
        meta: GenerationMeta | None = None,
        metadata_source: str = "cli",
    ) -> RegisterResult:
        """Register a media file by content hash.

        Idempotent: registering identical bytes a second time makes no change and
        returns a result with ``created=False``. Identity is the bytes, so the
        same image copied to a new path is recognised as the asset already known.
        """
        resolved = path.expanduser().resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"not a file: {resolved}")

        digest = hash_file(resolved)
        existing = self.get(digest)
        if existing is not None:
            return RegisterResult(hash=digest, created=False, asset=existing)

        meta = meta or GenerationMeta()
        self._conn.execute(
            """
            INSERT INTO assets (
                hash, path, size_bytes, media_type,
                backend, model, prompt, negative_prompt, seed, sampler,
                steps, cfg, checkpoint, duration_s, created_at,
                registered_at, metadata_source, extra
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                digest,
                str(resolved),
                resolved.stat().st_size,
                classify_media(resolved),
                meta.backend,
                meta.model,
                meta.prompt,
                meta.negative_prompt,
                meta.seed,
                meta.sampler,
                meta.steps,
                meta.cfg,
                meta.checkpoint,
                meta.duration_s,
                meta.created_at,
                _utcnow(),
                metadata_source,
                json.dumps(meta.extra, ensure_ascii=False, sort_keys=True),
            ),
        )
        self._conn.commit()
        asset = self.get(digest)
        assert asset is not None
        return RegisterResult(hash=digest, created=True, asset=asset)

    # ---------------------------------------------------------------- lookup

    def get(self, asset_hash: str) -> Asset | None:
        """Fetch one asset by full hash. Returns None if absent."""
        row = self._conn.execute(
            "SELECT * FROM assets WHERE hash = ?", (asset_hash,)
        ).fetchone()
        return Asset.from_row(row) if row is not None else None

    def resolve(self, ref: str) -> str:
        """Resolve a full hash or an unambiguous hash prefix to a full hash."""
        ref = ref.strip().lower()
        if self.get(ref) is not None:
            return ref
        if len(ref) < MIN_PREFIX_LEN:
            raise UnknownAssetError(
                f"hash prefix {ref!r} is shorter than the {MIN_PREFIX_LEN}-character minimum"
            )
        rows = self._conn.execute(
            "SELECT hash FROM assets WHERE hash LIKE ? || '%' LIMIT 2", (ref,)
        ).fetchall()
        if not rows:
            raise UnknownAssetError(f"no registered asset matches {ref!r}")
        if len(rows) > 1:
            raise AmbiguousHashError(f"hash prefix {ref!r} matches multiple assets")
        return str(rows[0]["hash"])

    def require(self, ref: str) -> Asset:
        """Resolve a reference and return the asset, raising if it is unknown."""
        asset = self.get(self.resolve(ref))
        if asset is None:  # pragma: no cover - resolve() guarantees existence
            raise UnknownAssetError(ref)
        return asset

    # ---------------------------------------------------------------- lineage

    def derive(self, parent_ref: str, child_ref: str, transform: str) -> Derivation:
        """Record that ``child`` was produced from ``parent`` via ``transform``.

        Refuses self-edges and any edge that would close a cycle, so the store
        stays a DAG and ancestor/descendant walks always terminate.
        """
        transform = transform.strip()
        if not transform:
            raise ValueError("transform must be a non-empty label")

        parent = self.resolve(parent_ref)
        child = self.resolve(child_ref)

        if parent == child:
            raise CycleError("an asset cannot be derived from itself")
        # If parent is already reachable downstream of child, adding
        # child -> parent's-side edge would close a loop.
        if parent in self.descendants(child):
            raise CycleError(
                f"{parent[:12]} is already a descendant of {child[:12]}; "
                "this edge would create a cycle"
            )

        recorded_at = _utcnow()
        try:
            self._conn.execute(
                """
                INSERT INTO derivations (parent_hash, child_hash, transform, recorded_at)
                VALUES (?, ?, ?, ?)
                """,
                (parent, child, transform, recorded_at),
            )
        except sqlite3.IntegrityError as exc:
            raise DuplicateDerivationError(
                f"derivation {parent[:12]} -> {child[:12]} ({transform}) already recorded"
            ) from exc
        self._conn.commit()
        return Derivation(
            parent_hash=parent, child_hash=child, transform=transform, recorded_at=recorded_at
        )

    def parents(self, asset_hash: str) -> list[Derivation]:
        """Immediate inbound edges of an asset."""
        rows = self._conn.execute(
            "SELECT * FROM derivations WHERE child_hash = ? ORDER BY parent_hash", (asset_hash,)
        ).fetchall()
        return [Derivation.from_row(r) for r in rows]

    def children(self, asset_hash: str) -> list[Derivation]:
        """Immediate outbound edges of an asset."""
        rows = self._conn.execute(
            "SELECT * FROM derivations WHERE parent_hash = ? ORDER BY child_hash", (asset_hash,)
        ).fetchall()
        return [Derivation.from_row(r) for r in rows]

    def ancestors(self, asset_hash: str) -> list[str]:
        """All hashes upstream of an asset (what it came from), breadth-first."""
        return self._walk(asset_hash, upstream=True)

    def descendants(self, asset_hash: str) -> list[str]:
        """All hashes downstream of an asset (what came from it), breadth-first."""
        return self._walk(asset_hash, upstream=False)

    def _walk(self, start: str, *, upstream: bool) -> list[str]:
        column = "child_hash" if upstream else "parent_hash"
        target = "parent_hash" if upstream else "child_hash"
        seen: set[str] = set()
        order: list[str] = []
        queue: deque[str] = deque([start])
        while queue:
            current = queue.popleft()
            rows = self._conn.execute(
                f"SELECT {target} AS next_hash FROM derivations WHERE {column} = ?",
                (current,),
            ).fetchall()
            for row in rows:
                nxt = str(row["next_hash"])
                if nxt not in seen:
                    seen.add(nxt)
                    order.append(nxt)
                    queue.append(nxt)
        return order

    def lineage_edges(self, asset_hash: str) -> list[Derivation]:
        """Every edge touching the connected lineage component of an asset."""
        nodes = {asset_hash, *self.ancestors(asset_hash), *self.descendants(asset_hash)}
        edges: dict[tuple[str, str, str], Derivation] = {}
        for node in nodes:
            for edge in (*self.parents(node), *self.children(node)):
                if edge.parent_hash in nodes and edge.child_hash in nodes:
                    edges[(edge.parent_hash, edge.child_hash, edge.transform)] = edge
        return sorted(edges.values(), key=lambda e: (e.parent_hash, e.child_hash, e.transform))

    # ---------------------------------------------------------------- query

    def query(
        self,
        *,
        model: str | None = None,
        backend: str | None = None,
        seed: int | None = None,
        prompt_contains: str | None = None,
        media_type: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int | None = None,
    ) -> list[Asset]:
        """Filter assets. All supplied criteria are ANDed together.

        ``since``/``until`` compare against ``created_at`` when the ingesting
        pipeline supplied one, falling back to ``registered_at`` otherwise, so a
        date range never silently drops assets whose generator recorded no time.
        """
        clauses: list[str] = []
        params: list[object] = []

        if model is not None:
            clauses.append("model = ?")
            params.append(model)
        if backend is not None:
            clauses.append("backend = ?")
            params.append(backend)
        if seed is not None:
            clauses.append("seed = ?")
            params.append(seed)
        if media_type is not None:
            clauses.append("media_type = ?")
            params.append(media_type)
        if prompt_contains is not None:
            clauses.append("prompt IS NOT NULL AND lower(prompt) LIKE '%' || lower(?) || '%'")
            params.append(prompt_contains)
        if since is not None:
            clauses.append("COALESCE(created_at, registered_at) >= ?")
            params.append(since)
        if until is not None:
            clauses.append("COALESCE(created_at, registered_at) <= ?")
            params.append(until)

        sql = "SELECT * FROM assets"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY COALESCE(created_at, registered_at) DESC, hash"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)

        rows = self._conn.execute(sql, params).fetchall()
        return [Asset.from_row(r) for r in rows]

    def all_assets(self) -> Iterator[Asset]:
        """Stream every registered asset in stable hash order."""
        for row in self._conn.execute("SELECT * FROM assets ORDER BY hash"):
            yield Asset.from_row(row)

    def all_derivations(self) -> list[Derivation]:
        """Every recorded edge, in stable order."""
        rows = self._conn.execute(
            "SELECT * FROM derivations ORDER BY parent_hash, child_hash, transform"
        ).fetchall()
        return [Derivation.from_row(r) for r in rows]

    def counts(self) -> dict[str, int]:
        """Row counts for assets and derivations."""
        assets = int(self._conn.execute("SELECT COUNT(*) AS c FROM assets").fetchone()["c"])
        derivs = int(self._conn.execute("SELECT COUNT(*) AS c FROM derivations").fetchone()["c"])
        return {"assets": assets, "derivations": derivs}

    def counts_by(self, column: str) -> list[tuple[str, int]]:
        """Grouped counts for one of a small allowlist of columns."""
        allowed: Sequence[str] = ("model", "backend", "media_type", "metadata_source")
        if column not in allowed:
            raise ValueError(f"column must be one of {allowed}")
        rows = self._conn.execute(
            f"SELECT COALESCE({column}, '(none)') AS k, COUNT(*) AS c "
            f"FROM assets GROUP BY k ORDER BY c DESC"
        ).fetchall()
        return [(str(r["k"]), int(r["c"])) for r in rows]
