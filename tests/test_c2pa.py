"""C2PA manifest reading.

Fixtures are built byte-by-byte here rather than checked in as sample media, so
the tests state exactly which byte layout they claim to understand -- and so no
real pipeline output ever lands in the repo.
"""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

import pytest

from asset_provenance.c2pa import (
    C2PA_BMFF_UUID,
    C2PAInfo,
    _cbor_decode,
    detect,
    parse_manifest,
)
from asset_provenance.registry import Registry

# ---------------------------------------------------------------- CBOR helpers


def cbor_len(major: int, length: int) -> bytes:
    if length < 24:
        return bytes([major << 5 | length])
    if length < 256:
        return bytes([major << 5 | 24, length])
    return bytes([major << 5 | 25]) + struct.pack(">H", length)


def cbor_text(value: str) -> bytes:
    raw = value.encode()
    return cbor_len(3, len(raw)) + raw


def cbor_map(pairs: list[tuple[str, bytes]]) -> bytes:
    return cbor_len(5, len(pairs)) + b"".join(cbor_text(k) + v for k, v in pairs)


def cbor_array(items: list[bytes]) -> bytes:
    return cbor_len(4, len(items)) + b"".join(items)


# ---------------------------------------------------------------- JUMBF builders


def box(box_type: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload) + 8) + box_type + payload


def description(label: str, uuid: bytes = b"\x00" * 16) -> bytes:
    # UUID(16) + toggles(1, bit 1 = "a label follows") + null-terminated label.
    return box(b"jumd", uuid + b"\x03" + label.encode() + b"\x00")


def superbox(label: str, children: bytes) -> bytes:
    return box(b"jumb", description(label) + children)


def claim_box(generator: str = "test-generator", version: str = "9.9.9") -> bytes:
    claim = cbor_map(
        [
            (
                "claim_generator_info",
                cbor_array(
                    [cbor_map([("name", cbor_text(generator)), ("version", cbor_text(version))])]
                ),
            )
        ]
    )
    return superbox("c2pa.claim.v2", box(b"cbor", claim))


def creative_work(name: str = "Test Producer") -> bytes:
    payload = (
        b'{"@context":"https://schema.org","@type":"CreativeWork",'
        b'"creator":[{"@type":"Person","name":"' + name.encode() + b'"}]}'
    )
    return superbox("stds.schema-org.CreativeWork", box(b"json", payload))


def manifest_store(
    *,
    generator: str = "test-generator",
    producer: str | None = "Test Producer",
    signature: bool = True,
    assertions: tuple[str, ...] = ("c2pa.actions.v2", "c2pa.hash.data"),
) -> bytes:
    assertion_boxes = b"".join(superbox(label, box(b"cbor", cbor_map([]))) for label in assertions)
    if producer is not None:
        assertion_boxes += creative_work(producer)
    body = claim_box(generator) + superbox("c2pa.assertions", assertion_boxes)
    if signature:
        body += superbox("c2pa.signature", box(b"uuid", b"\x00" * 32))
    manifest = superbox("urn:uuid:00000000-0000-0000-0000-000000000001", body)
    return superbox("c2pa", manifest)


# ---------------------------------------------------------------- containers


def write_png(path: Path, manifest: bytes | None) -> Path:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\xff\xff\xff")
    parts = [b"\x89PNG\r\n\x1a\n", chunk(b"IHDR", ihdr)]
    if manifest is not None:
        parts.append(chunk(b"caBX", manifest))
    parts += [chunk(b"IDAT", idat), chunk(b"IEND", b"")]
    path.write_bytes(b"".join(parts))
    return path


def write_jpeg(path: Path, manifest: bytes | None, *, segment_size: int = 40) -> Path:
    out = [b"\xff\xd8", b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00" + b"\x00" * 9]
    if manifest is not None:
        # Split across several APP11 segments, repeating LBox+TBox on each, the
        # way a real encoder does when a manifest exceeds one 64 KB segment.
        # Every segment repeats the LBox+TBox header; only the first segment's
        # copy is part of the reassembled box.
        head, rest = manifest[:8], manifest[8:]
        chunks = [rest[i : i + segment_size] for i in range(0, len(rest), segment_size)] or [b""]
        for index, piece in enumerate(chunks, start=1):
            body = b"JP" + b"\x00\x01" + struct.pack(">I", index) + head + piece
            out.append(b"\xff\xeb" + struct.pack(">H", len(body) + 2) + body)
    out.append(b"\xff\xda" + struct.pack(">H", 8) + b"\x00" * 6)
    out.append(b"\xff\xd9")
    path.write_bytes(b"".join(out))
    return path


def write_mp4(path: Path, manifest: bytes | None, *, purpose: bool = True) -> Path:
    parts = [struct.pack(">I", 16) + b"ftyp" + b"isom" + b"\x00" * 4]
    if manifest is not None:
        body = b"\x00\x00\x00\x00"
        if purpose:
            body += b"manifest\x00" + b"\x00" * 8
        payload = C2PA_BMFF_UUID + body + manifest
        parts.append(struct.pack(">I", len(payload) + 8) + b"uuid" + payload)
    parts.append(struct.pack(">I", 12) + b"mdat" + b"\x00" * 4)
    path.write_bytes(b"".join(parts))
    return path


# ---------------------------------------------------------------- tests


def test_cbor_decodes_nested_claim_shapes() -> None:
    encoded = cbor_map([("a", cbor_array([cbor_text("x"), cbor_len(0, 7)]))])
    value, offset = _cbor_decode(encoded)
    assert value == {"a": ["x", 7]}
    assert offset == len(encoded)


def test_parse_manifest_reads_claim_generator_producer_and_assertions() -> None:
    info = parse_manifest(manifest_store())
    assert info.present is True
    assert info.claim_generator == "test-generator 9.9.9"
    assert info.producer == "Test Producer"
    assert info.assertions == ["c2pa.actions.v2", "c2pa.hash.data", "stds.schema-org.CreativeWork"]
    assert info.signature_present is True


def test_signature_is_never_reported_as_validated() -> None:
    info = parse_manifest(manifest_store())
    assert info.signature_validated is None
    assert C2PAInfo().signature_validated is None


def test_missing_signature_box_is_reported_as_absent() -> None:
    info = parse_manifest(manifest_store(signature=False))
    assert info.signature_present is False
    assert info.present is True


@pytest.mark.parametrize("writer,name", [(write_png, "a.png"), (write_jpeg, "a.jpg")])
def test_detect_reads_manifest_from_still_containers(
    tmp_path: Path, writer: object, name: str
) -> None:
    path = writer(tmp_path / name, manifest_store())  # type: ignore[operator]
    info = detect(path)
    assert info.present is True
    assert info.claim_generator == "test-generator 9.9.9"
    assert info.error is None


@pytest.mark.parametrize("purpose", [True, False])
def test_detect_reads_manifest_from_bmff_with_and_without_purpose(
    tmp_path: Path, purpose: bool
) -> None:
    path = write_mp4(tmp_path / "clip.mp4", manifest_store(), purpose=purpose)
    info = detect(path)
    assert info.present is True
    assert info.claim_generator == "test-generator 9.9.9"


@pytest.mark.parametrize(
    "writer,name",
    [(write_png, "bare.png"), (write_jpeg, "bare.jpg"), (write_mp4, "bare.mp4")],
)
def test_files_without_a_manifest_are_reported_absent_not_errored(
    tmp_path: Path, writer: object, name: str
) -> None:
    path = writer(tmp_path / name, None)  # type: ignore[operator]
    info = detect(path)
    assert info.present is False
    assert info.error is None


def test_unknown_container_is_not_an_error(tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    path.write_bytes(b"just some bytes")
    assert detect(path) == C2PAInfo(present=False)


def test_corrupt_manifest_degrades_to_absent_with_an_error(tmp_path: Path) -> None:
    good = manifest_store()
    # Truncate mid-box: the outer length now runs past the end of the buffer.
    path = write_png(tmp_path / "corrupt.png", good[: len(good) // 2])
    info = detect(path)
    assert info.present is False
    assert info.error is not None
    assert info.claim_generator is None


def test_garbage_in_the_manifest_slot_never_raises(tmp_path: Path) -> None:
    path = write_png(tmp_path / "garbage.png", bytes(range(256)) * 4)
    info = detect(path)
    assert info.present is False
    assert info.error is not None


def test_absurd_box_length_is_refused(tmp_path: Path) -> None:
    forged = struct.pack(">I", 0xFFFFFFF0) + b"jumb" + b"\x00" * 8
    path = write_png(tmp_path / "forged.png", forged)
    assert detect(path).error is not None


def test_register_records_c2pa_columns(tmp_path: Path, reg: Registry) -> None:
    path = write_png(tmp_path / "signed.png", manifest_store(generator="pipeline"))
    asset = reg.register(path).asset
    assert asset.c2pa_present is True
    assert asset.c2pa_claim_generator == "pipeline 9.9.9"
    assert asset.c2pa_producer == "Test Producer"
    assert asset.c2pa_assertions == [
        "c2pa.actions.v2",
        "c2pa.hash.data",
        "stds.schema-org.CreativeWork",
    ]
    assert asset.c2pa_signature_present is True
    assert asset.c2pa_signature_validated is None


def test_register_records_absence_distinctly_from_never_scanned(
    tmp_path: Path, reg: Registry
) -> None:
    scanned = reg.register(write_png(tmp_path / "bare.png", None)).asset
    assert scanned.c2pa_present is False

    unscanned = reg.register(write_png(tmp_path / "other.png", manifest_store()), scan_c2pa=False)
    assert unscanned.asset.c2pa_present is None


def test_query_filters_on_manifest_presence(tmp_path: Path, reg: Registry) -> None:
    signed = reg.register(write_png(tmp_path / "signed.png", manifest_store())).asset
    reg.register(write_png(tmp_path / "bare.png", None))
    skipped = write_png(tmp_path / "skipped.png", manifest_store(generator="x"))
    reg.register(skipped, scan_c2pa=False)

    with_manifest = reg.query(has_c2pa=True)
    assert [a.hash for a in with_manifest] == [signed.hash]
    assert len(reg.query(has_c2pa=False)) == 1  # the never-scanned one is in neither set


def test_rescan_backfills_a_registry_ingested_before_c2pa_reading(
    tmp_path: Path, reg: Registry
) -> None:
    path = write_png(tmp_path / "signed.png", manifest_store())
    reg.register(path, scan_c2pa=False)
    assert reg.query()[0].c2pa_present is None

    tally = reg.rescan_c2pa(only_unscanned=True)
    assert tally == {"scanned": 1, "with_manifest": 1, "errors": 0, "missing": 0}
    assert reg.query()[0].c2pa_claim_generator == "test-generator 9.9.9"


def test_rescan_counts_a_vanished_file_as_missing_not_manifest_free(
    tmp_path: Path, reg: Registry
) -> None:
    path = write_png(tmp_path / "gone.png", manifest_store())
    reg.register(path, scan_c2pa=False)
    path.unlink()

    tally = reg.rescan_c2pa()
    assert tally["missing"] == 1
    assert tally["scanned"] == 0
    assert reg.query()[0].c2pa_present is None
