"""Read C2PA (Content Credentials) manifests embedded in media files.

Scope, stated up front because provenance claims are exactly the place where
overstating capability is dishonest:

**This detects and reads. It does not verify.** The parser locates the JUMBF
superbox a C2PA manifest lives in, walks its box tree, and decodes the claim's
CBOR payload far enough to report *what the file says about itself*: which
generator wrote the manifest, which assertion labels it carries, whether a
claim-signature box is present, and the producer name when one is asserted.

It performs **no cryptographic validation whatsoever** -- no COSE signature
check, no certificate chain, no trust list, no hard-binding hash comparison.
A manifest that says ``c2pa.created`` is a *claim*, and an unverified claim is
evidence of intent, not of truth. That is why :data:`SIGNATURE_VALIDATED` is
always ``None`` and the registry column that records it is always ``NULL``:
the registry never stores a value that could be misread as "verified".

Containers understood (pure stdlib, no c2patool required):

* **JPEG** -- APP11 marker segments (ISO 19566-5), reassembled in ``Z`` order
  because a manifest routinely spans several 64 KB segments.
* **PNG** -- the ``caBX`` ancillary chunk.
* **ISO-BMFF (MP4/MOV/M4V)** -- the top-level ``uuid`` box carrying the C2PA
  UUID ``d8fec3d6-1b0e-483c-9297-5828877ec481``.

Anything else, or any file whose manifest is malformed, degrades to
``present=False`` with ``error`` set. Detection is a best-effort read of a
third-party byte format on files this project does not control; it must never
be able to crash an ingest run.
"""

from __future__ import annotations

import json
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Never set. Present so the "we did not validate" decision is a named constant
# rather than a bare None someone later mistakes for an oversight.
SIGNATURE_VALIDATED: bool | None = None

C2PA_BMFF_UUID = bytes.fromhex("d8fec3d61b0e483c92975828877ec481")
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
PNG_C2PA_CHUNK = b"caBX"
JPEG_SOI = b"\xff\xd8"
APP11 = 0xEB

# Box type codes from the JUMBF spec (ISO 19566-5) and the C2PA spec.
BOX_SUPER = b"jumb"
BOX_DESCRIPTION = b"jumd"
BOX_CBOR = b"cbor"
BOX_JSON = b"json"

STORE_LABEL = "c2pa"
ASSERTION_STORE_LABEL = "c2pa.assertions"
SIGNATURE_LABEL = "c2pa.signature"
CLAIM_LABELS = frozenset({"c2pa.claim", "c2pa.claim.v2"})

# Guard rails: a hostile or truncated file must not be able to make us allocate
# a gigabyte or recurse forever.
MAX_MANIFEST_BYTES = 64 * 1024 * 1024
MAX_BOX_DEPTH = 12
MAX_SCAN_BYTES = 256 * 1024 * 1024
PURPOSE_MAX_LEN = 32


class C2PAParseError(Exception):
    """Raised internally when a manifest is present but unreadable."""


@dataclass(frozen=True, slots=True)
class C2PAInfo:
    """What a file's embedded manifest claims about itself.

    ``signature_validated`` is always ``None``. See the module docstring.
    """

    present: bool = False
    claim_generator: str | None = None
    producer: str | None = None
    assertions: list[str] = field(default_factory=list)
    signature_present: bool = False
    signature_validated: bool | None = SIGNATURE_VALIDATED
    error: str | None = None

    def assertions_json(self) -> str | None:
        """Assertion labels as a JSON array, or None when there are none."""
        return json.dumps(self.assertions) if self.assertions else None


# ---------------------------------------------------------------- CBOR


def _cbor_decode(data: bytes, offset: int = 0, depth: int = 0) -> tuple[Any, int]:
    """Decode one CBOR item, returning ``(value, next_offset)``.

    A deliberately small subset of RFC 8949: enough for a C2PA claim, which is
    maps, arrays, text/byte strings, integers, and the occasional tag. Unknown
    simple values decode to ``None`` rather than raising, because a claim we can
    only partly read is still worth reporting.
    """
    if depth > MAX_BOX_DEPTH or offset >= len(data):
        raise C2PAParseError("CBOR ended unexpectedly")
    initial = data[offset]
    major, minor = initial >> 5, initial & 0x1F
    offset += 1

    value = minor
    if minor == 24:
        value, offset = data[offset], offset + 1
    elif minor == 25:
        value, offset = struct.unpack_from(">H", data, offset)[0], offset + 2
    elif minor == 26:
        value, offset = struct.unpack_from(">I", data, offset)[0], offset + 4
    elif minor == 27:
        value, offset = struct.unpack_from(">Q", data, offset)[0], offset + 8
    elif minor == 31:
        value = -1  # indefinite length
    elif minor > 27:
        raise C2PAParseError(f"reserved CBOR additional information {minor}")

    if major == 0:
        return value, offset
    if major == 1:
        return -1 - value, offset
    if major in (2, 3):
        if value < 0:
            raise C2PAParseError("indefinite-length strings are not supported")
        chunk = data[offset : offset + value]
        if len(chunk) != value:
            raise C2PAParseError("CBOR string ran past the end of the buffer")
        offset += value
        return (chunk if major == 2 else chunk.decode("utf-8", "replace")), offset
    if major == 4:
        items: list[Any] = []
        while True:
            if value < 0:
                if data[offset] == 0xFF:
                    return items, offset + 1
            elif len(items) >= value:
                return items, offset
            item, offset = _cbor_decode(data, offset, depth + 1)
            items.append(item)
    if major == 5:
        mapping: dict[Any, Any] = {}
        while True:
            if value < 0:
                if data[offset] == 0xFF:
                    return mapping, offset + 1
            elif len(mapping) >= value:
                return mapping, offset
            key, offset = _cbor_decode(data, offset, depth + 1)
            val, offset = _cbor_decode(data, offset, depth + 1)
            mapping[key if isinstance(key, (str, int)) else str(key)] = val
    if major == 6:
        return _cbor_decode(data, offset, depth + 1)
    if major == 7:
        return {20: False, 21: True, 22: None, 23: None}.get(minor), offset
    raise C2PAParseError(f"unhandled CBOR major type {major}")


# ---------------------------------------------------------------- JUMBF


@dataclass(frozen=True, slots=True)
class _Box:
    type: bytes
    label: str | None
    payload: bytes
    children: tuple[_Box, ...]


def _parse_description(payload: bytes) -> str | None:
    """Pull the label out of a ``jumd`` description box, if it carries one."""
    if len(payload) < 17:
        return None
    toggles = payload[16]
    if not toggles & 0x02:
        return None
    end = payload.find(b"\x00", 17)
    if end < 0:
        return None
    return payload[17:end].decode("utf-8", "replace")


def _parse_boxes(data: bytes, depth: int = 0) -> tuple[_Box, ...]:
    """Parse a run of JUMBF boxes, recursing into superboxes."""
    if depth > MAX_BOX_DEPTH:
        return ()
    boxes: list[_Box] = []
    offset = 0
    while offset + 8 <= len(data):
        (length,) = struct.unpack_from(">I", data, offset)
        box_type = data[offset + 4 : offset + 8]
        header = 8
        if length == 1:
            if offset + 16 > len(data):
                break
            (length,) = struct.unpack_from(">Q", data, offset + 8)
            header = 16
        elif length == 0:
            length = len(data) - offset
        if length < header or offset + length > len(data):
            raise C2PAParseError(f"box {box_type!r} declares an impossible length")
        payload = data[offset + header : offset + length]

        label: str | None = None
        children: tuple[_Box, ...] = ()
        if box_type == BOX_SUPER:
            children = _parse_boxes(payload, depth + 1)
            for child in children:
                if child.type == BOX_DESCRIPTION:
                    label = child.label
                    break
        elif box_type == BOX_DESCRIPTION:
            label = _parse_description(payload)

        boxes.append(_Box(type=box_type, label=label, payload=payload, children=children))
        offset += length
    return tuple(boxes)


def _find(boxes: tuple[_Box, ...], label: str) -> _Box | None:
    for box in boxes:
        if box.label == label:
            return box
    return None


def _first_content(box: _Box, box_type: bytes) -> bytes | None:
    for child in box.children:
        if child.type == box_type:
            return child.payload
    return None


def _claim_generator(claim: dict[str, Any]) -> str | None:
    """Generator string from either the v1 or the v2 claim shape."""
    info = claim.get("claim_generator_info")
    if isinstance(info, list) and info:
        first = info[0]
        if isinstance(first, dict):
            name = first.get("name")
            version = first.get("version")
            if isinstance(name, str):
                return f"{name} {version}" if isinstance(version, str) else name
    if isinstance(info, dict):
        name = info.get("name")
        if isinstance(name, str):
            return name
    generator = claim.get("claim_generator")
    return generator if isinstance(generator, str) else None


def _producer(manifest: _Box) -> str | None:
    """Producer/creator name, when the manifest asserts one.

    C2PA lets a producer be declared several ways; the two seen in the wild here
    are ``stds.schema-org.CreativeWork`` (a JSON-LD ``creator``) and the
    ``c2pa.metadata``-style ``dc:creator``. Absence is normal, not an error.
    """
    store = _find(manifest.children, ASSERTION_STORE_LABEL)
    if store is None:
        return None
    for assertion in store.children:
        raw = _first_content(assertion, BOX_JSON) or _first_content(assertion, BOX_CBOR)
        if raw is None:
            continue
        try:
            if _first_content(assertion, BOX_JSON) is not None:
                data: Any = json.loads(raw.decode("utf-8", "replace"))
            else:
                data, _ = _cbor_decode(raw)
        except (C2PAParseError, ValueError, IndexError, struct.error):
            continue
        if not isinstance(data, dict):
            continue
        creator = data.get("creator") or data.get("dc:creator")
        if isinstance(creator, list) and creator:
            creator = creator[0]
        if isinstance(creator, dict):
            creator = creator.get("name")
        if isinstance(creator, str) and creator.strip():
            return creator.strip()
    return None


def parse_manifest(raw: bytes) -> C2PAInfo:
    """Interpret raw JUMBF bytes as a C2PA manifest store."""
    boxes = _parse_boxes(raw)
    store = _find(boxes, STORE_LABEL)
    if store is None:
        store = next((b for b in boxes if b.type == BOX_SUPER), None)
    if store is None:
        raise C2PAParseError("no JUMBF superbox in the extracted payload")

    manifests = [b for b in store.children if b.type == BOX_SUPER]
    if not manifests:
        raise C2PAParseError("C2PA store contains no manifest box")
    # The last manifest in the store is the active one for our purposes: a
    # re-signed file appends. We do not resolve the `active_manifest` pointer
    # because that lives in the update-manifest chain we do not validate.
    manifest = manifests[-1]

    claim_generator: str | None = None
    for child in manifest.children:
        if child.label in CLAIM_LABELS:
            payload = _first_content(child, BOX_CBOR)
            if payload is not None:
                claim, _ = _cbor_decode(payload)
                if isinstance(claim, dict):
                    claim_generator = _claim_generator(claim)
            break

    store_box = _find(manifest.children, ASSERTION_STORE_LABEL)
    assertions = (
        sorted({c.label for c in store_box.children if c.type == BOX_SUPER and c.label})
        if store_box is not None
        else []
    )

    return C2PAInfo(
        present=True,
        claim_generator=claim_generator,
        producer=_producer(manifest),
        assertions=assertions,
        signature_present=_find(manifest.children, SIGNATURE_LABEL) is not None,
        signature_validated=SIGNATURE_VALIDATED,
    )


# ---------------------------------------------------------------- containers


def _extract_jpeg(data: bytes) -> bytes | None:
    """Reassemble a manifest from APP11 segments, in packet-sequence order."""
    fragments: dict[int, bytes] = {}
    offset = 2
    while offset + 4 <= len(data):
        if data[offset] != 0xFF:
            break
        marker = data[offset + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            offset += 2
            continue
        if marker == 0xDA or marker == 0xD9:
            break
        (seg_len,) = struct.unpack_from(">H", data, offset + 2)
        if seg_len < 2:
            break
        body = data[offset + 4 : offset + 2 + seg_len]
        if marker == APP11 and body[:2] == b"JP" and len(body) > 8:
            (sequence,) = struct.unpack_from(">I", body, 4)
            # Every segment repeats LBox+TBox; only the first one's copy is part
            # of the reassembled box.
            fragments[sequence] = body[8:] if not fragments else body[16:]
        offset += 2 + seg_len
    if not fragments:
        return None
    return b"".join(fragments[k] for k in sorted(fragments))


def _extract_png(data: bytes) -> bytes | None:
    offset = len(PNG_MAGIC)
    while offset + 8 <= len(data):
        (length,) = struct.unpack_from(">I", data, offset)
        chunk_type = data[offset + 4 : offset + 8]
        if length > MAX_MANIFEST_BYTES:
            return None
        if chunk_type == PNG_C2PA_CHUNK:
            return data[offset + 8 : offset + 8 + length]
        if chunk_type == b"IEND":
            return None
        offset += 12 + length
    return None


def _extract_bmff(data: bytes) -> bytes | None:
    offset = 0
    while offset + 8 <= len(data):
        (size,) = struct.unpack_from(">I", data, offset)
        box_type = data[offset + 4 : offset + 8]
        header = 8
        if size == 1:
            if offset + 16 > len(data):
                return None
            (size,) = struct.unpack_from(">Q", data, offset + 8)
            header = 16
        elif size == 0:
            size = len(data) - offset
        if size < header:
            return None
        if box_type == b"uuid" and data[offset + header : offset + header + 16] == C2PA_BMFF_UUID:
            body = data[offset + header + 16 : offset + size]
            # C2PA's BMFF box prefixes the JUMBF with a FullBox version/flags
            # pair, then a null-terminated `purpose` string, and -- when that
            # purpose is "manifest" -- an 8-byte offset field. Detected rather
            # than assumed from the flags, because c2pa-rs writes the purpose
            # string with flags == 0.
            if len(body) < 4:
                return None
            cursor = 4
            end = body.find(b"\x00", cursor, cursor + PURPOSE_MAX_LEN)
            purpose = body[cursor:end] if end > 0 else b""
            if purpose and purpose.isascii() and purpose.isalpha():
                cursor = end + 1
                if purpose == b"manifest":
                    cursor += 8
            return body[cursor:]
        offset += size
    return None


def _read_capped(path: Path) -> bytes:
    with path.open("rb") as handle:
        return handle.read(MAX_SCAN_BYTES)


def detect(path: Path) -> C2PAInfo:
    """Detect and read an embedded C2PA manifest. Never raises.

    Returns ``C2PAInfo(present=False)`` for the overwhelmingly common case of a
    file with no manifest, and ``present=False`` with ``error`` set when a
    manifest is there but cannot be read -- which is a different fact and is
    recorded as one.
    """
    try:
        data = _read_capped(path)
    except OSError as exc:
        return C2PAInfo(error=f"unreadable: {exc}")

    try:
        suffix = path.suffix.lower()
        raw: bytes | None
        if data[:2] == JPEG_SOI:
            raw = _extract_jpeg(data)
        elif data[:8] == PNG_MAGIC:
            raw = _extract_png(data)
        elif suffix in {".mp4", ".mov", ".m4v", ".m4a", ".heic", ".avif"} or data[4:8] == b"ftyp":
            raw = _extract_bmff(data)
        else:
            raw = None
        if raw is None or not raw:
            return C2PAInfo(present=False)
        if len(raw) > MAX_MANIFEST_BYTES:
            return C2PAInfo(error="manifest larger than the 64 MB read cap")
        return parse_manifest(raw)
    except (C2PAParseError, ValueError, IndexError, struct.error, UnicodeError) as exc:
        return C2PAInfo(present=False, error=f"{type(exc).__name__}: {exc}")
