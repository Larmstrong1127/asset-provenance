"""The bundled demo dataset.

Two things are being asserted here. One is that ``apr demo`` produces something
a reviewer can actually click through. The other matters more: that the demo
contains nothing real. A provenance tool that leaked the prompts it indexes
would refute its own premise, so the leak check is a test, not a code review
habit.
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

from asset_provenance.browse import api_lineage
from asset_provenance.demo import PALETTE, PROMPTS, build, write_png
from asset_provenance.registry import Registry


def test_write_png_produces_a_decodable_image(tmp_path: Path) -> None:
    path = write_png(tmp_path / "g.png", (0, 0, 0), (255, 255, 255))
    data = path.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"

    width, height, depth, colour = struct.unpack(">IIBB", data[16:26])
    assert (width, height, depth, colour) == (256, 256, 8, 2)

    # Walk the chunks the way a decoder would, checking every CRC.
    offset, kinds = 8, []
    while offset < len(data):
        (length,) = struct.unpack_from(">I", data, offset)
        kind = data[offset + 4 : offset + 8]
        payload = data[offset + 8 : offset + 8 + length]
        (crc,) = struct.unpack_from(">I", data, offset + 8 + length)
        assert crc == zlib.crc32(kind + payload), kind
        kinds.append(kind)
        offset += 12 + length
    assert kinds == [b"IHDR", b"IDAT", b"IEND"]


def test_gradient_is_actually_a_gradient(tmp_path: Path) -> None:
    path = write_png(tmp_path / "g.png", (0, 0, 0), (255, 255, 255))
    data = path.read_bytes()
    start = data.index(b"IDAT") + 4
    end = data.index(b"IEND") - 8
    raw = zlib.decompress(data[start:end])
    assert raw[1] == 0 and raw[-1] == 255  # first scanline black, last white


def test_build_produces_a_browsable_registry_with_lineage(tmp_path: Path) -> None:
    result = build(tmp_path)
    assert result.db_path.is_file()
    assert result.assets == len(PALETTE) * 3 + 2
    assert result.derivations == len(PALETTE) * 2 + 6

    with Registry.open(result.db_path) as registry:
        composite = next(a for a in registry.all_assets() if a.metadata_source == "demo:composite")
        graph = api_lineage(registry, composite.hash)
        # generate -> upscale -> encode -> composite is four ranks deep.
        assert max(n["depth"] for n in graph["nodes"]) == 3
        assert len(registry.parents(composite.hash)) == 3


def test_demo_deliberately_leaves_some_fields_unknown(tmp_path: Path) -> None:
    result = build(tmp_path)
    with Registry.open(result.db_path) as registry:
        assets = list(registry.all_assets())
    assert any(a.model is None for a in assets), "the UNKNOWN badge needs something to show"
    assert any(a.model is not None for a in assets)


def test_build_is_idempotent_on_the_same_directory(tmp_path: Path) -> None:
    first = build(tmp_path)
    second = build(tmp_path)
    assert (first.assets, first.derivations) == (second.assets, second.derivations)


def test_no_demo_content_references_anything_real() -> None:
    """The demo dataset is invented. This asserts it stays that way."""
    corpus = " ".join(PROMPTS + tuple(name for name, _, _ in PALETTE)).lower()
    for banned in ("persona", "portrait", "selfie", "instagram", "tiktok", "shorts-factory"):
        assert banned not in corpus
    assert "d:\\" not in corpus and "c:\\" not in corpus
