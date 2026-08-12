"""Ingest adapter for the `shorts-factory` generative pipeline.

This adapter is strictly read-only with respect to the pipeline directory.

It exists to make a point that matters more than the code: a real generative
pipeline does *not* hand you clean provenance. shorts-factory records a great
deal, but it records it in four disjoint places with four different schemas, and
some of what a studio would want (which checkpoint produced this frame, at what
step count) is never written to disk at all -- it lives only in the config that
was loaded at render time. So the adapter recovers what is genuinely there and
records, per asset, *where the metadata came from* via ``metadata_source``. An
asset whose model is unknown says so rather than guessing.

Four recoverable sources, in descending order of confidence:

1. ``output/personas/<slug>/NN_*.json`` -- a same-stem sidecar written by the
   render tool. Real ``prompt`` and ``seed``. The strongest generation record.
2. ``output/personas/<slug>/posts/<name>/manifest.json`` -- carries
   ``files[].source``, an absolute path to the still each post frame came from.
   This is the only *explicitly recorded* lineage in the pipeline.
3. ``review/<id>.json`` -- publish metadata for finished videos (theme, voice,
   title, platform status). No model, seed, or sampler.
4. Filename convention -- ``motion/<base>_raw|_loop|_master.mp4`` derives from
   the still ``<base>.png``, and ``review/<id>.jpg`` is the poster frame of
   ``review/<id>.mp4``. These are inferred from naming, not recorded, and every
   edge from this source is tagged ``inferred=filename-convention``.

``output/cost_log.jsonl`` joins to review assets on ``video_id`` and supplies
real measured GPU wall-clock seconds and cost.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from asset_provenance.errors import DuplicateDerivationError, ProvenanceError
from asset_provenance.models import GenerationMeta
from asset_provenance.registry import Registry

MEDIA_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".mp4", ".mov", ".webm"})
MOTION_STAGE_ORDER = ("_raw", "_loop", "_master")


@dataclass
class IngestReport:
    """Counters describing what an ingest run actually did."""

    files_scanned: int = 0
    assets_registered: int = 0
    assets_duplicate: int = 0
    derivations_recorded: int = 0
    derivations_skipped: int = 0
    bytes_hashed: int = 0
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "files_scanned": self.files_scanned,
            "assets_registered": self.assets_registered,
            "assets_duplicate": self.assets_duplicate,
            "derivations_recorded": self.derivations_recorded,
            "derivations_skipped": self.derivations_skipped,
            "bytes_hashed": self.bytes_hashed,
            "errors": len(self.errors),
        }


def _load_json(path: Path) -> dict[str, Any] | None:
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _load_cost_index(sf_root: Path) -> dict[str, dict[str, Any]]:
    """Map ``video_id`` -> latest cost record from ``output/cost_log.jsonl``."""
    index: dict[str, dict[str, Any]] = {}
    log = sf_root / "output" / "cost_log.jsonl"
    if not log.is_file():
        return index
    with log.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict) and isinstance(record.get("video_id"), str):
                index[record["video_id"]] = record
    return index


def _stringify(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


class _Ingestor:
    def __init__(
        self,
        registry: Registry,
        sf_root: Path,
        limit: int | None,
        progress: Callable[[str], None] | None,
    ) -> None:
        self.reg = registry
        self.root = sf_root
        self.limit = limit
        self.progress = progress
        self.report = IngestReport()
        self.costs = _load_cost_index(sf_root)
        # path (resolved, lowercased) -> hash, so lineage can be wired without rehashing
        self.by_path: dict[str, str] = {}

    # ------------------------------------------------------------------ helpers

    def _log(self, message: str) -> None:
        if self.progress is not None:
            self.progress(message)

    def _budget_exhausted(self) -> bool:
        return self.limit is not None and self.report.assets_registered >= self.limit

    def add(self, path: Path, meta: GenerationMeta, source: str) -> str | None:
        """Register one file, returning its hash (or None on failure/over budget)."""
        key = str(path).lower()
        if key in self.by_path:
            return self.by_path[key]
        if self._budget_exhausted():
            return None
        if not path.is_file():
            return None

        self.report.files_scanned += 1
        try:
            result = self.reg.register(path, meta, metadata_source=source)
        except (OSError, ProvenanceError) as exc:
            self.report.errors.append(f"{path}: {exc}")
            return None

        if result.created:
            self.report.assets_registered += 1
            self.report.bytes_hashed += result.asset.size_bytes
        else:
            self.report.assets_duplicate += 1
        self.by_path[key] = result.hash
        return result.hash

    def link(self, parent: str | None, child: str | None, transform: str) -> None:
        if parent is None or child is None or parent == child:
            self.report.derivations_skipped += 1
            return
        try:
            self.reg.derive(parent, child, transform)
        except DuplicateDerivationError:
            self.report.derivations_skipped += 1
        except ProvenanceError as exc:
            self.report.derivations_skipped += 1
            self.report.errors.append(f"derive {parent[:8]}->{child[:8]}: {exc}")
        else:
            self.report.derivations_recorded += 1

    # ------------------------------------------------------------------ phases

    def personas(self) -> None:
        """Stills with a same-stem sidecar: the real prompt/seed records."""
        base = self.root / "output" / "personas"
        if not base.is_dir():
            return
        self._log("phase: persona stills (same-stem sidecars)")
        for image in sorted(base.rglob("*.png")):
            if self._budget_exhausted():
                return
            sidecar = image.with_suffix(".json")
            if not sidecar.is_file():
                continue
            data = _load_json(sidecar)
            if data is None:
                continue

            extra = {
                k: _stringify(v)
                for k, v in data.items()
                if k not in {"prompt", "seed", "packaging"} and v is not None
            }
            extra["sidecar"] = str(sidecar)
            seed = data.get("seed")
            meta = GenerationMeta(
                prompt=data.get("prompt") if isinstance(data.get("prompt"), str) else None,
                seed=seed if isinstance(seed, int) else None,
                # Deliberately not guessed: shorts-factory never writes the
                # model/steps/guidance used for a given still to disk.
                model=None,
                backend=None,
                created_at=self._mtime(image),
                extra=extra,
            )
            self.add(image, meta, "sidecar:persona_render")

    def carousels(self) -> None:
        """Post manifests: the pipeline's only explicitly recorded lineage."""
        base = self.root / "output" / "personas"
        if not base.is_dir():
            return
        self._log("phase: post carousels (manifest.json declared lineage)")
        for manifest_path in sorted(base.rglob("posts/*/manifest.json")):
            if self._budget_exhausted():
                return
            data = _load_json(manifest_path)
            if data is None:
                continue
            files = data.get("files")
            if not isinstance(files, list):
                continue

            for entry in files:
                if not isinstance(entry, dict):
                    continue
                name = entry.get("file")
                if not isinstance(name, str):
                    continue
                out_file = manifest_path.parent / name
                extra = {
                    "carousel": _stringify(data.get("carousel")),
                    "slug": _stringify(data.get("slug")),
                    "manifest": str(manifest_path),
                }
                for key in ("width", "height", "identity_qa", "similarity", "index"):
                    if entry.get(key) is not None:
                        extra[key] = _stringify(entry[key])

                child = self.add(
                    out_file,
                    GenerationMeta(created_at=_iso_or_none(data.get("created")), extra=extra),
                    "manifest:persona_still_post",
                )
                source = entry.get("source")
                if not isinstance(source, str):
                    continue
                parent = self.by_path.get(source.lower())
                if parent is None:
                    parent = self.add(
                        Path(source),
                        GenerationMeta(extra={"discovered_via": "post manifest source"}),
                        "path:post_manifest_source",
                    )
                self.link(parent, child, "post:crop-resize-embed")

    def motion(self) -> None:
        """motion/<base>_raw|_loop|_master.mp4 chains back to the still <base>.png."""
        base = self.root / "output" / "personas"
        if not base.is_dir():
            return
        self._log("phase: motion clips (filename-convention lineage)")
        # Walk in pipeline-stage order (raw -> loop -> master), not alphabetical
        # order, so each clip is registered with its own full metadata rather
        # than being pulled in early as somebody else's parent.
        def stage_rank(path: Path) -> tuple[str, int]:
            for index, suffix in enumerate(MOTION_STAGE_ORDER):
                if path.stem.endswith(suffix):
                    return (str(path.parent / path.stem[: -len(suffix)]), index)
            return (str(path.parent / path.stem), -1)

        for clip in sorted(base.rglob("motion/*.mp4"), key=stage_rank):
            if self._budget_exhausted():
                return
            stem = clip.stem
            stage = next((s for s in MOTION_STAGE_ORDER if stem.endswith(s)), None)
            if stage is None:
                self.add(
                    clip,
                    GenerationMeta(created_at=self._mtime(clip)),
                    "path:persona_motion",
                )
                continue
            root_stem = stem[: -len(stage)]

            child = self.add(
                clip,
                GenerationMeta(
                    created_at=self._mtime(clip),
                    extra={"motion_stage": stage.lstrip("_"), "lineage": "filename-convention"},
                ),
                "convention:persona_motion",
            )
            parent = self._motion_parent(clip.parent, root_stem, stage)
            transform = {
                "_raw": "motion:image-to-video",
                "_loop": "motion:loop",
                "_master": "encode:master",
            }[stage]
            self.link(parent, child, transform)

    def _motion_parent(self, motion_dir: Path, root_stem: str, stage: str) -> str | None:
        """Nearest earlier stage that exists, falling back to the source still."""
        index = MOTION_STAGE_ORDER.index(stage)
        for earlier in reversed(MOTION_STAGE_ORDER[:index]):
            candidate = motion_dir / f"{root_stem}{earlier}.mp4"
            if candidate.is_file():
                known = self.by_path.get(str(candidate).lower())
                if known is not None:
                    return known
                return self.add(
                    candidate,
                    GenerationMeta(
                        created_at=self._mtime(candidate),
                        extra={
                            "motion_stage": earlier.lstrip("_"),
                            "lineage": "filename-convention",
                        },
                    ),
                    "convention:persona_motion",
                )
        # Stills live one level up from motion/.
        for suffix in (".png", ".jpg"):
            still = motion_dir.parent / f"{root_stem}{suffix}"
            if still.is_file():
                known = self.by_path.get(str(still).lower())
                if known is not None:
                    return known
                return self.add(
                    still,
                    GenerationMeta(extra={"discovered_via": "motion filename convention"}),
                    "path:persona_still",
                )
        return None

    def review(self) -> None:
        """Finished videos: publish metadata plus measured GPU cost."""
        base = self.root / "review"
        if not base.is_dir():
            return
        self._log("phase: review videos (publish sidecars + cost log)")
        for video in sorted(base.glob("*.mp4")):
            if self._budget_exhausted():
                return
            sidecar = video.with_suffix(".json")
            data = _load_json(sidecar) if sidecar.is_file() else None

            extra: dict[str, str] = {}
            created: str | None = self._mtime(video)
            duration: float | None = None

            if data is not None:
                for key in (
                    "id", "title", "theme", "niche", "voice", "status",
                    "art_style", "variant", "topic", "duration", "score", "grade",
                ):
                    if data.get(key) is not None:
                        extra[key] = _stringify(data[key])
                if isinstance(data.get("tournament"), dict):
                    extra["tournament"] = _stringify(data["tournament"])
                if isinstance(data.get("platforms"), dict):
                    extra["platforms"] = ",".join(sorted(data["platforms"]))
                extra["sidecar"] = str(sidecar)

                video_id = data.get("id")
                if isinstance(video_id, str) and video_id in self.costs:
                    cost = self.costs[video_id]
                    gpu_seconds = cost.get("gpu_seconds")
                    if isinstance(gpu_seconds, int | float) and gpu_seconds > 0:
                        duration = float(gpu_seconds)
                    for key in ("total_usd", "gpu_backend", "gpu_seconds", "ts"):
                        if cost.get(key) is not None:
                            extra[f"cost_{key}"] = _stringify(cost[key])

            source = "sidecar:review_publish" if data is not None else "path:review"
            parent = self.add(
                video,
                GenerationMeta(created_at=created, duration_s=duration, extra=extra),
                source,
            )

            poster = video.with_suffix(".jpg")
            if poster.is_file():
                child = self.add(
                    poster,
                    GenerationMeta(
                        created_at=self._mtime(poster),
                        extra={"lineage": "filename-convention", "role": "review-poster"},
                    ),
                    "convention:review_poster",
                )
                self.link(parent, child, "thumbnail:poster-frame")

    def loose_media(self, subdirs: Iterable[str]) -> None:
        """Media with no metadata at all -- registered honestly as unknown-origin."""
        for name in subdirs:
            directory = self.root / name
            if not directory.is_dir():
                continue
            self._log(f"phase: {name} (no metadata on disk)")
            for path in sorted(directory.rglob("*")):
                if self._budget_exhausted():
                    return
                if path.is_file() and path.suffix.lower() in MEDIA_SUFFIXES:
                    self.add(
                        path,
                        GenerationMeta(created_at=self._mtime(path)),
                        f"path:{name}",
                    )

    @staticmethod
    def _mtime(path: Path) -> str | None:
        from datetime import UTC, datetime

        try:
            return datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat(timespec="seconds")
        except OSError:
            return None


def _iso_or_none(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def ingest_shorts_factory(
    registry: Registry,
    sf_root: Path,
    *,
    limit: int | None = None,
    include_review: bool = True,
    include_branding: bool = True,
    progress: Callable[[str], None] | None = None,
) -> IngestReport:
    """Walk a shorts-factory checkout and register its generated media.

    ``sf_root`` is only ever read. ``limit`` caps newly registered assets, which
    is what makes a quick smoke run possible against a 17 GB tree.
    """
    sf_root = sf_root.expanduser().resolve()
    if not sf_root.is_dir():
        raise FileNotFoundError(f"shorts-factory root not found: {sf_root}")

    ing = _Ingestor(registry, sf_root, limit, progress)
    ing.personas()
    ing.carousels()
    ing.motion()
    if include_review:
        ing.review()
    if include_branding:
        ing.loose_media(["branding"])
    return ing.report
