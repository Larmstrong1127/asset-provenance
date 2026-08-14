"""``apr demo`` -- a throwaway registry a reviewer can click through in a minute.

Everything here is generated on the fly: twelve small gradient PNGs written with
:mod:`zlib` and :mod:`struct`, wired into a plausible four-stage lineage
(generate -> upscale -> encode -> composite) with deliberately *incomplete*
metadata, because a demo that shows a perfectly-populated registry would
misrepresent what this tool is for.

**No pipeline output is bundled.** Not one byte of the dataset comes from any
real project, and none of the prompts describe anything real. That is a hard
rule: a provenance tool that leaked the prompts it was given to index would be
self-refuting.
"""

from __future__ import annotations

import contextlib
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path

from asset_provenance.errors import DuplicateDerivationError
from asset_provenance.models import GenerationMeta
from asset_provenance.registry import Registry

TILE = 256

# Neutral, invented, and boring on purpose: abstract test cards, no people,
# no places, no style references to anything or anyone.
PALETTE: tuple[tuple[str, tuple[int, int, int], tuple[int, int, int]], ...] = (
    ("dusk_gradient", (32, 38, 64), (204, 120, 92)),
    ("teal_wash", (10, 60, 64), (168, 220, 208)),
    ("ember_field", (60, 16, 24), (240, 168, 72)),
    ("slate_ramp", (28, 30, 34), (150, 156, 168)),
    ("moss_band", (18, 44, 28), (176, 208, 128)),
    ("violet_fade", (44, 22, 68), (196, 152, 236)),
)

PROMPTS: tuple[str, ...] = (
    "abstract gradient test card, soft vertical falloff",
    "flat colour ramp for pipeline calibration",
    "two-tone background plate, no subject",
    "neutral gradient swatch for lineage demonstration",
    "smooth colour transition, synthetic test pattern",
    "placeholder plate, solid to solid blend",
)


@dataclass(frozen=True, slots=True)
class DemoResult:
    """What :func:`build` produced, so the CLI can report real numbers."""

    db_path: Path
    media_dir: Path
    assets: int
    derivations: int


def write_png(path: Path, top: tuple[int, int, int], bottom: tuple[int, int, int]) -> Path:
    """Write a vertical two-colour gradient PNG using only the stdlib.

    Hand-rolled rather than pulled from Pillow so the demo keeps the package's
    zero-runtime-dependency property: `pip install -e .` is the whole setup.
    """
    rows = bytearray()
    for y in range(TILE):
        blend = y / (TILE - 1)
        pixel = bytes(round(t + (b - t) * blend) for t, b in zip(top, bottom, strict=True))
        rows += b"\x00" + pixel * TILE  # filter type 0, then the scanline

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    header = struct.pack(">IIBBBBB", TILE, TILE, 8, 2, 0, 0, 0)  # 8-bit truecolour
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(bytes(rows), 9))
        + chunk(b"IEND", b"")
    )
    return path


def build(root: Path) -> DemoResult:
    """Create the demo registry and its media under ``root``.

    The shape is the one a real generative pipeline has: several source frames,
    an upscale of each, an encode of the upscales, and one composite pulling
    several strands together -- so the lineage graph has depth, a fan-in, and a
    node with more than one parent.
    """
    media = root / "media"
    db_path = root / "demo.db"

    def link(parent: str, child: str, transform: str) -> None:
        """Record an edge, tolerating a rebuild over an existing demo directory."""
        with contextlib.suppress(DuplicateDerivationError):
            registry.derive(parent, child, transform)

    registry = Registry.open(db_path)
    try:
        finals: list[str] = []
        for index, (name, top, bottom) in enumerate(PALETTE):
            source = registry.register(
                write_png(media / f"{index:02d}_{name}_plate.png", top, bottom),
                GenerationMeta(
                    backend="demo-diffusion",
                    model="demo/gradient-v1" if index % 3 else None,  # some are UNKNOWN
                    prompt=PROMPTS[index],
                    seed=100_000 + index * 7,
                    sampler="euler" if index % 2 else None,
                    steps=28 if index % 3 else None,
                    cfg=4.5 if index % 3 else None,
                    duration_s=round(3.2 + index * 0.4, 1),
                    created_at=f"2026-03-{index + 1:02d}T09:15:00+00:00",
                    extra={"stage": "generate"},
                ),
                metadata_source="demo:generate",
            ).asset

            upscaled = registry.register(
                write_png(
                    media / f"{index:02d}_{name}_upscaled.png",
                    tuple(min(255, c + 12) for c in top),  # type: ignore[arg-type]
                    tuple(min(255, c + 12) for c in bottom),  # type: ignore[arg-type]
                ),
                GenerationMeta(
                    backend="demo-upscaler",
                    model="demo/upscale-x2",
                    created_at=f"2026-03-{index + 1:02d}T09:22:00+00:00",
                    extra={"stage": "upscale"},
                ),
                metadata_source="demo:upscale",
            ).asset
            link(source.hash, upscaled.hash, "upscale:demo-x2")

            encoded = registry.register(
                write_png(
                    media / f"{index:02d}_{name}_encoded.png",
                    bottom,
                    top,
                ),
                GenerationMeta(
                    backend="demo-encoder",
                    created_at=f"2026-03-{index + 1:02d}T09:31:00+00:00",
                    extra={"stage": "encode"},
                ),
                metadata_source="demo:encode",
            ).asset
            link(upscaled.hash, encoded.hash, "encode:demo-h264")
            finals.append(encoded.hash)

        composite = registry.register(
            write_png(media / "99_composite.png", (16, 18, 24), (232, 232, 240)),
            GenerationMeta(
                backend="demo-compositor",
                created_at="2026-03-07T11:00:00+00:00",
                extra={"stage": "composite"},
            ),
            metadata_source="demo:composite",
        ).asset
        for parent in finals[:3]:
            link(parent, composite.hash, "composite:demo-layer")

        # A second take of the composite, grouped with the first as a version
        # set so `apr export-usd` has a variantSet to emit.
        composite_v2 = registry.register(
            write_png(media / "99_composite_v2.png", (24, 16, 20), (240, 232, 236)),
            GenerationMeta(
                backend="demo-compositor",
                created_at="2026-03-07T15:00:00+00:00",
                extra={"stage": "composite"},
            ),
            metadata_source="demo:composite",
        ).asset
        for parent in finals[:3]:
            link(parent, composite_v2.hash, "composite:demo-layer")
        registry.set_version("demo_composite", "v1", composite.hash)
        registry.set_version("demo_composite", "v2", composite_v2.hash)

        counts = registry.counts()
    finally:
        registry.close()

    return DemoResult(
        db_path=db_path, media_dir=media, assets=counts["assets"], derivations=counts["derivations"]
    )
