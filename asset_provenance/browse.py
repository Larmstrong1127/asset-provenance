"""``apr browse`` -- a local asset browser for artists, not TDs.

Everything else in this project is a CLI, which is a tool for the person who
maintains the pipeline. This is a tool for the person who *uses* it: a grid of
thumbnails you can filter, a detail panel, and a clickable lineage graph.

Deliberately boring infrastructure. It is stdlib
:class:`~http.server.ThreadingHTTPServer` serving one self-contained HTML page
plus a small JSON API, because the package's zero-runtime-dependency property
is worth more than a web framework's conveniences. There is no build step, no
CDN, and no JavaScript package manager.

Security posture, stated because "it's only local" is how local tools grow
holes:

* the socket binds to ``127.0.0.1`` only, never ``0.0.0.0``;
* there is **no authentication** -- anyone with an account on this machine can
  reach it while it runs, which is acceptable for a single-user desktop tool
  and is documented as a limitation rather than hidden;
* ``/media`` and ``/thumb`` resolve a **hash to a path via the registry**. A
  path is never taken from the URL, so there is no traversal surface: bytes are
  servable only if their SHA-256 is already a row in the database, and the
  resolved path is re-checked against that row before a byte is read.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import threading
import webbrowser
from collections.abc import Mapping
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from asset_provenance.errors import ProvenanceError
from asset_provenance.models import Asset
from asset_provenance.registry import Registry
from asset_provenance.webui import INDEX_HTML

HOST = "127.0.0.1"
DEFAULT_PORT = 8765
PAGE_SIZE = 120
MAX_PAGE_SIZE = 500
THUMB_HEIGHT = 320

CONTENT_TYPES: Mapping[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
}

_HASH_RE = re.compile(r"^[0-9a-f]{6,64}$")


class NotFoundError(Exception):
    """Requested asset or byte stream is not available."""


# ---------------------------------------------------------------- serialisation


def asset_json(asset: Asset) -> dict[str, Any]:
    """One asset as the API sees it.

    Nulls are passed through as ``null`` rather than being dropped or filled in
    with a plausible-looking default: the UI draws an explicit UNKNOWN badge for
    them, which is the registry's honesty-over-guessing principle made visible.
    """
    return {
        "hash": asset.hash,
        "short": asset.short,
        "name": Path(asset.path).name,
        "path": asset.path,
        "size_bytes": asset.size_bytes,
        "media_type": asset.media_type,
        "registered_at": asset.registered_at,
        "metadata_source": asset.metadata_source,
        "backend": asset.backend,
        "model": asset.model,
        "prompt": asset.prompt,
        "negative_prompt": asset.negative_prompt,
        "seed": asset.seed,
        "sampler": asset.sampler,
        "steps": asset.steps,
        "cfg": asset.cfg,
        "checkpoint": asset.checkpoint,
        "duration_s": asset.duration_s,
        "created_at": asset.created_at,
        "extra": asset.extra,
        "c2pa": {
            "present": asset.c2pa_present,
            "claim_generator": asset.c2pa_claim_generator,
            "producer": asset.c2pa_producer,
            "assertions": asset.c2pa_assertions,
            "signature_present": asset.c2pa_signature_present,
            "signature_validated": asset.c2pa_signature_validated,
            "error": asset.c2pa_error,
        },
    }


def _one(params: Mapping[str, list[str]], key: str) -> str | None:
    values = params.get(key)
    if not values:
        return None
    value = values[0].strip()
    return value or None


def _int(params: Mapping[str, list[str]], key: str) -> int | None:
    raw = _one(params, key)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{key} must be an integer, got {raw!r}") from exc


def _bool(params: Mapping[str, list[str]], key: str) -> bool | None:
    raw = _one(params, key)
    if raw is None:
        return None
    return raw.lower() in {"1", "true", "yes", "on"}


# ---------------------------------------------------------------- API handlers


def api_assets(registry: Registry, params: Mapping[str, list[str]]) -> dict[str, Any]:
    """``GET /api/assets`` -- the filtered grid.

    The filter surface is deliberately the same one ``apr query`` exposes, plus
    a free-text box, so the UI cannot drift away from the CLI's semantics.
    """
    limit = min(_int(params, "limit") or PAGE_SIZE, MAX_PAGE_SIZE)
    offset = _int(params, "offset") or 0
    assets = registry.query(
        model=_one(params, "model"),
        backend=_one(params, "backend"),
        seed=_int(params, "seed"),
        prompt_contains=_one(params, "prompt_contains"),
        media_type=_one(params, "media_type"),
        since=_one(params, "since"),
        until=_one(params, "until"),
        has_c2pa=_bool(params, "has_c2pa"),
        text=_one(params, "q"),
        limit=limit + 1,
        offset=offset,
    )
    has_more = len(assets) > limit
    return {
        "assets": [asset_json(a) for a in assets[:limit]],
        "offset": offset,
        "limit": limit,
        "has_more": has_more,
    }


def api_facets(registry: Registry) -> dict[str, Any]:
    """``GET /api/facets`` -- values to populate the filter dropdowns."""
    return {
        "counts": registry.counts(),
        "media_type": registry.counts_by("media_type"),
        "model": registry.counts_by("model"),
        "backend": registry.counts_by("backend"),
        "metadata_source": registry.counts_by("metadata_source"),
        "c2pa_claim_generator": registry.counts_by("c2pa_claim_generator"),
    }


def api_asset(registry: Registry, ref: str) -> dict[str, Any]:
    """``GET /api/asset/{hash}`` -- one asset plus its immediate edges."""
    asset = _require(registry, ref)
    payload = asset_json(asset)
    payload["parents"] = [
        {"hash": e.parent_hash, "transform": e.transform} for e in registry.parents(asset.hash)
    ]
    payload["children"] = [
        {"hash": e.child_hash, "transform": e.transform} for e in registry.children(asset.hash)
    ]
    return payload


def api_lineage(registry: Registry, ref: str) -> dict[str, Any]:
    """``GET /api/lineage/{hash}`` -- the whole connected component, laid out.

    Depth is computed here rather than in the browser: it is the longest path
    from any root, which is what puts every node strictly to the right of
    everything it was derived from. Doing it server-side keeps the SVG drawing
    code in the page trivial and keeps the layout under test.
    """
    asset = _require(registry, ref)
    focus = asset.hash
    hashes = {focus, *registry.ancestors(focus), *registry.descendants(focus)}
    edges = registry.lineage_edges(focus)

    parents: dict[str, list[str]] = {h: [] for h in hashes}
    for edge in edges:
        parents[edge.child_hash].append(edge.parent_hash)

    depth: dict[str, int] = {}

    def resolve_depth(node: str, stack: frozenset[str] = frozenset()) -> int:
        if node in depth:
            return depth[node]
        if node in stack:  # unreachable: the registry refuses cycles at write time
            return 0
        value = max((resolve_depth(p, stack | {node}) + 1 for p in parents[node]), default=0)
        depth[node] = value
        return value

    nodes = []
    for node_hash in sorted(hashes):
        node = registry.get(node_hash)
        nodes.append(
            {
                "hash": node_hash,
                "short": node_hash[:12],
                "name": Path(node.path).name if node else "(unregistered)",
                "media_type": node.media_type if node else "other",
                "model": node.model if node else None,
                "depth": resolve_depth(node_hash),
                "is_focus": node_hash == focus,
            }
        )
    return {
        "focus": focus,
        "nodes": sorted(nodes, key=lambda n: (n["depth"], n["name"], n["hash"])),
        "edges": [
            {"parent": e.parent_hash, "child": e.child_hash, "transform": e.transform}
            for e in edges
        ],
    }


def _require(registry: Registry, ref: str) -> Asset:
    ref = ref.strip().lower()
    if not _HASH_RE.match(ref):
        raise NotFoundError(f"not a hash: {ref!r}")
    try:
        return registry.require(ref)
    except ProvenanceError as exc:
        raise NotFoundError(str(exc)) from exc


# ---------------------------------------------------------------- bytes


def resolve_media(registry: Registry, ref: str) -> tuple[Path, str]:
    """Map a hash to the file on disk it names, or refuse.

    This is the only place the server turns a request into a filesystem path,
    and it does so exclusively through the registry. A path that is not recorded
    against a registered hash is unreachable through this server, so ``..`` and
    absolute paths in the URL are not a category of input that exists.
    """
    asset = _require(registry, ref)
    path = Path(asset.path)
    if not path.is_file():
        raise NotFoundError(f"file recorded for {asset.short} is no longer on disk")
    return path, CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")


def ffmpeg_path() -> str | None:
    """ffmpeg on PATH, or None. Video posters are a nice-to-have, not a
    requirement -- absence yields a typed placeholder tile, never an error."""
    return shutil.which("ffmpeg")


def poster_frame(video: Path, out: Path, height: int = THUMB_HEIGHT) -> Path | None:
    """Extract one frame from a video with ffmpeg. None when it is unavailable."""
    tool = ffmpeg_path()
    if tool is None:
        return None
    out.parent.mkdir(parents=True, exist_ok=True)
    command = [
        tool, "-v", "error", "-y",
        "-ss", "0", "-i", str(video), "-frames:v", "1",
        "-vf", f"scale=-2:{height}", str(out),
    ]  # fmt: skip
    try:
        completed = subprocess.run(command, capture_output=True, timeout=30, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    return out if completed.returncode == 0 and out.is_file() and out.stat().st_size else None


class ThumbnailCache:
    """Poster frames for videos, cached by content hash.

    Keyed by hash, so a cached frame can never be stale: different bytes are a
    different asset.
    """

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._lock = threading.Lock()

    def get(self, asset_hash: str, source: Path) -> Path | None:
        target = self.directory / f"{asset_hash}.jpg"
        if target.is_file():
            return target
        with self._lock:
            if target.is_file():
                return target
            return poster_frame(source, target)


# ---------------------------------------------------------------- server


class BrowseServer(ThreadingHTTPServer):
    """Owns the registry connection and the thumbnail cache."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], db_path: Path, cache_dir: Path) -> None:
        super().__init__(address, BrowseHandler)
        self.db_path = db_path
        self.cache = ThumbnailCache(cache_dir)
        self._local = threading.local()

    def registry(self) -> Registry:
        """A per-thread registry connection.

        sqlite3 connections are not shareable across threads and this is a
        threading server, so each handler thread opens its own. Reads only.
        """
        existing: Registry | None = getattr(self._local, "registry", None)
        if existing is None:
            existing = Registry.open(self.db_path)
            self._local.registry = existing
        return existing


class BrowseHandler(BaseHTTPRequestHandler):
    server_version = "asset-provenance"
    protocol_version = "HTTP/1.1"

    @property
    def app(self) -> BrowseServer:
        assert isinstance(self.server, BrowseServer)
        return self.server

    def log_message(self, format: str, *args: Any) -> None:
        """Silence per-request logging; the CLI prints one line and gets out of
        the way."""

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        route = parsed.path.rstrip("/") or "/"
        params = parse_qs(parsed.query)
        registry = self.app.registry()

        try:
            if route == "/":
                self._send(HTTPStatus.OK, INDEX_HTML.encode(), "text/html; charset=utf-8")
            elif route == "/api/assets":
                self._json(api_assets(registry, params))
            elif route == "/api/facets":
                self._json(api_facets(registry))
            elif route.startswith("/api/asset/"):
                self._json(api_asset(registry, route.removeprefix("/api/asset/")))
            elif route.startswith("/api/lineage/"):
                self._json(api_lineage(registry, route.removeprefix("/api/lineage/")))
            elif route.startswith("/media/"):
                self._file(*resolve_media(registry, route.removeprefix("/media/")))
            elif route.startswith("/thumb/"):
                self._thumb(registry, route.removeprefix("/thumb/"))
            else:
                self._json({"error": "no such endpoint"}, HTTPStatus.NOT_FOUND)
        except NotFoundError as exc:
            self._json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
        except (ValueError, ProvenanceError) as exc:
            self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    # ---------------------------------------------------------------- replies

    def _send(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        # No remote subresources are ever loaded; say so rather than relying on
        # the page happening not to reference any.
        self.send_header("Content-Security-Policy", "default-src 'self' 'unsafe-inline' data:")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload: dict[str, Any], status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode()
        self._send(status, body, "application/json; charset=utf-8")

    def _file(self, path: Path, content_type: str) -> None:
        self._send(HTTPStatus.OK, path.read_bytes(), content_type)

    def _thumb(self, registry: Registry, ref: str) -> None:
        path, content_type = resolve_media(registry, ref)
        if content_type.startswith("image/"):
            self._file(path, content_type)
            return
        asset = _require(registry, ref)
        poster = self.app.cache.get(asset.hash, path)
        if poster is None:
            # No ffmpeg, or a clip it could not decode. The page draws a typed
            # placeholder tile for a 404 here; it is not an error state.
            raise NotFoundError("no poster frame available")
        self._file(poster, "image/jpeg")


def serve(
    db_path: Path,
    cache_dir: Path,
    port: int = DEFAULT_PORT,
    open_browser: bool = True,
) -> None:
    """Run the browser until interrupted."""
    server = BrowseServer((HOST, port), db_path, cache_dir)
    url = f"http://{HOST}:{server.server_address[1]}/"
    print(f"asset browser on {url}  (registry: {db_path})")
    print("no authentication; bound to localhost only. Ctrl-C to stop.")
    if ffmpeg_path() is None:
        print("ffmpeg not on PATH -- videos will show placeholder tiles instead of posters.")
    if open_browser:
        threading.Timer(0.4, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        server.server_close()
