"""The provenance registry: register assets, record derivations, query lineage."""

from __future__ import annotations

import json
import sqlite3
from collections import deque
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import TracebackType

from asset_provenance.c2pa import C2PAInfo
from asset_provenance.c2pa import detect as detect_c2pa
from asset_provenance.errors import (
    AmbiguousHashError,
    CycleError,
    DuplicateDerivationError,
    UnknownAssetError,
)
from asset_provenance.hashing import classify_media, hash_file
from asset_provenance.models import Asset, Derivation, GenerationMeta, RegisterResult
from asset_provenance.schema import SCHEMA_SQL, migrate

MIN_PREFIX_LEN = 6


def _utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _c2pa_params(info: C2PAInfo | None) -> tuple[object, ...]:
    """C2PA column values for one asset, in schema order.

    ``None`` for the whole tuple when the file was not scanned, which is how a
    never-scanned asset stays distinguishable from one scanned and found bare.
    ``signature_validated`` is always None -- see :mod:`asset_provenance.c2pa`.
    """
    if info is None:
        return (None,) * 7
    return (
        int(info.present),
        info.claim_generator,
        info.producer,
        info.assertions_json(),
        int(info.signature_present),
        None,
        info.error,
    )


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
        migrate(conn)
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
        scan_c2pa: bool = True,
    ) -> RegisterResult:
        """Register a media file by content hash.

        Idempotent: registering identical bytes a second time makes no change and
        returns a result with ``created=False``. Identity is the bytes, so the
        same image copied to a new path is recognised as the asset already known.

        Unless ``scan_c2pa`` is False, the file's own bytes are also read for an
        embedded C2PA manifest, so what the *file* says about its origin is
        recorded alongside what the *pipeline* said.
        """
        resolved = path.expanduser().resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"not a file: {resolved}")

        digest = hash_file(resolved)
        existing = self.get(digest)
        if existing is not None:
            return RegisterResult(hash=digest, created=False, asset=existing)

        meta = meta or GenerationMeta()
        credentials = detect_c2pa(resolved) if scan_c2pa else None
        self._conn.execute(
            """
            INSERT INTO assets (
                hash, path, size_bytes, media_type,
                backend, model, prompt, negative_prompt, seed, sampler,
                steps, cfg, checkpoint, duration_s, created_at,
                registered_at, metadata_source, extra,
                c2pa_present, c2pa_claim_generator, c2pa_producer, c2pa_assertions,
                c2pa_signature_present, c2pa_signature_validated, c2pa_error
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                      ?, ?, ?, ?, ?, ?, ?)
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
                *_c2pa_params(credentials),
            ),
        )
        self._conn.commit()
        asset = self.get(digest)
        assert asset is not None
        return RegisterResult(hash=digest, created=True, asset=asset)

    def rescan_c2pa(self, *, only_unscanned: bool = False) -> dict[str, int]:
        """Re-read embedded Content Credentials for assets already registered.

        This is the migration path for a registry ingested before C2PA reading
        existed: the recorded paths are re-opened and re-read. Files that have
        moved or been deleted are counted as ``missing`` and left untouched
        rather than being recorded as manifest-free, because "the file is gone"
        and "the file has no manifest" are different facts.
        """
        sql = "SELECT hash, path FROM assets"
        if only_unscanned:
            sql += " WHERE c2pa_present IS NULL"
        rows = self._conn.execute(sql).fetchall()

        tally = {"scanned": 0, "with_manifest": 0, "errors": 0, "missing": 0}
        for row in rows:
            path = Path(str(row["path"]))
            if not path.is_file():
                tally["missing"] += 1
                continue
            info = detect_c2pa(path)
            tally["scanned"] += 1
            tally["with_manifest"] += int(info.present)
            tally["errors"] += int(info.error is not None)
            self._conn.execute(
                """
                UPDATE assets SET
                    c2pa_present = ?, c2pa_claim_generator = ?, c2pa_producer = ?,
                    c2pa_assertions = ?, c2pa_signature_present = ?,
                    c2pa_signature_validated = ?, c2pa_error = ?
                WHERE hash = ?
                """,
                (*_c2pa_params(info), row["hash"]),
            )
        self._conn.commit()
        return tally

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

    # ---------------------------------------------------------------- versions

    def set_version(self, set_name: str, version_name: str, asset_ref: str) -> None:
        """Record ``asset`` as version ``version_name`` of the set ``set_name``.

        Re-pointing an existing (set, version) slot at a different asset is an
        update, not an error: a re-render replaces the take it re-rendered.
        """
        set_name = set_name.strip()
        version_name = version_name.strip()
        if not set_name or not version_name:
            raise ValueError("set and version names must be non-empty labels")
        asset_hash = self.resolve(asset_ref)
        self._conn.execute(
            """
            INSERT INTO version_sets (set_name, version_name, asset_hash, recorded_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(set_name, version_name) DO UPDATE
                SET asset_hash = excluded.asset_hash, recorded_at = excluded.recorded_at
            """,
            (set_name, version_name, asset_hash, _utcnow()),
        )
        self._conn.commit()

    def version_sets(self) -> dict[str, dict[str, str]]:
        """All version sets, as ``{set_name: {version_name: asset_hash}}``."""
        out: dict[str, dict[str, str]] = {}
        rows = self._conn.execute(
            "SELECT set_name, version_name, asset_hash FROM version_sets "
            "ORDER BY set_name, version_name"
        ).fetchall()
        for set_name, version_name, asset_hash in rows:
            out.setdefault(str(set_name), {})[str(version_name)] = str(asset_hash)
        return out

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
        has_c2pa: bool | None = None,
        text: str | None = None,
        limit: int | None = None,
        offset: int | None = None,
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
        if has_c2pa is not None:
            # Never-scanned assets (NULL) are excluded from both sides on
            # purpose: absence of a scan is not evidence of absence.
            clauses.append("c2pa_present = ?")
            params.append(int(has_c2pa))
        if text is not None and text.strip():
            # The browser's one search box: the fields an artist would type into
            # it, ORed. Filename is included because that is what artists know.
            needle = text.strip()
            columns = ("prompt", "model", "backend", "checkpoint", "path", "hash", "sampler")
            ored = " OR ".join(
                f"({c} IS NOT NULL AND lower({c}) LIKE '%' || lower(?) || '%')" for c in columns
            )
            clauses.append(f"({ored})")
            params.extend([needle] * len(columns))

        sql = "SELECT * FROM assets"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY COALESCE(created_at, registered_at) DESC, hash"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        if offset is not None:
            if limit is None:  # SQLite requires a LIMIT before an OFFSET.
                sql += " LIMIT -1"
            sql += " OFFSET ?"
            params.append(offset)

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
        allowed: Sequence[str] = (
            "model",
            "backend",
            "media_type",
            "metadata_source",
            "c2pa_claim_generator",
        )
        if column not in allowed:
            raise ValueError(f"column must be one of {allowed}")
        rows = self._conn.execute(
            f"SELECT COALESCE({column}, '(none)') AS k, COUNT(*) AS c "
            f"FROM assets GROUP BY k ORDER BY c DESC"
        ).fetchall()
        return [(str(r["k"]), int(r["c"])) for r in rows]
