"""Hashing, idempotency, and query filters."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from asset_provenance.errors import AmbiguousHashError, UnknownAssetError
from asset_provenance.hashing import classify_media, hash_bytes, hash_file
from asset_provenance.models import GenerationMeta
from asset_provenance.registry import Registry


def test_hash_matches_hashlib(media) -> None:
    path = media("a.png", b"exactly these bytes")
    assert hash_file(path) == hashlib.sha256(b"exactly these bytes").hexdigest()
    assert hash_bytes(b"exactly these bytes") == hash_file(path)


def test_chunked_hash_handles_multi_chunk_files(media) -> None:
    blob = b"x" * (1024 * 1024 * 2 + 17)  # spans >2 chunks with a ragged tail
    path = media("big.mp4", blob)
    assert hash_file(path) == hashlib.sha256(blob).hexdigest()


@pytest.mark.parametrize(
    ("name", "expected"),
    [("a.png", "image"), ("a.JPG", "image"), ("a.mp4", "video"), ("a.wav", "audio"),
     ("a.txt", "other")],
)
def test_classify_media(name: str, expected: str) -> None:
    assert classify_media(Path(name)) == expected


def test_register_is_idempotent_on_identical_bytes(reg: Registry, media) -> None:
    path = media("frame.png", b"identical")
    first = reg.register(path)
    second = reg.register(path)

    assert first.created is True
    assert second.created is False
    assert first.hash == second.hash
    assert reg.counts()["assets"] == 1


def test_same_bytes_at_a_different_path_is_the_same_asset(reg: Registry, media) -> None:
    original = media("original.png", b"same content")
    copy = media("copied-elsewhere.png", b"same content")

    first = reg.register(original)
    second = reg.register(copy)

    assert second.created is False
    assert second.hash == first.hash
    # The registry keeps the first-seen path; identity is the bytes, not the name.
    assert second.asset.path == first.asset.path


def test_different_bytes_are_different_assets(reg: Registry, media) -> None:
    reg.register(media("a.png", b"one"))
    reg.register(media("b.png", b"two"))
    assert reg.counts()["assets"] == 2


def test_generation_metadata_round_trips(reg: Registry, media) -> None:
    meta = GenerationMeta(
        backend="flux-dev",
        model="black-forest-labs/FLUX.1-dev",
        prompt="a rain-soaked neon alley",
        negative_prompt="text, watermark",
        seed=660913,
        sampler="euler",
        steps=28,
        cfg=3.5,
        checkpoint="flux1-dev-nf4",
        duration_s=43.2,
        created_at="2026-08-11T02:00:00+00:00",
        extra={"lora": "character_face_v3", "quantize": "nf4"},
    )
    result = reg.register(media("shot.png"), meta, metadata_source="test")
    asset = reg.get(result.hash)
    assert asset is not None
    assert asset.model == "black-forest-labs/FLUX.1-dev"
    assert asset.seed == 660913
    assert asset.cfg == pytest.approx(3.5)
    assert asset.extra["lora"] == "character_face_v3"
    assert asset.metadata_source == "test"


def test_register_rejects_missing_file(reg: Registry, tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        reg.register(tmp_path / "nope.png")


def test_resolve_accepts_unambiguous_prefix(reg: Registry, media) -> None:
    result = reg.register(media("a.png"))
    assert reg.resolve(result.hash[:12]) == result.hash


def test_resolve_rejects_short_and_unknown_prefixes(reg: Registry, media) -> None:
    reg.register(media("a.png"))
    with pytest.raises(UnknownAssetError):
        reg.resolve("ab")
    with pytest.raises(UnknownAssetError):
        reg.resolve("ffffffffffff")


def test_resolve_rejects_ambiguous_prefix(reg: Registry, media, monkeypatch) -> None:
    # Force a shared prefix by stubbing the hash function the registry calls.
    hashes = iter(["abcdef1111" + "0" * 54, "abcdef2222" + "0" * 54])
    monkeypatch.setattr("asset_provenance.registry.hash_file", lambda _p: next(hashes))
    reg.register(media("a.png"))
    reg.register(media("b.png"))
    with pytest.raises(AmbiguousHashError):
        reg.resolve("abcdef")


def test_query_filters(reg: Registry, media) -> None:
    reg.register(
        media("a.png"),
        GenerationMeta(model="SDXL", backend="sdxl", seed=1, prompt="a red fox in snow",
                       created_at="2026-01-10T00:00:00+00:00"),
    )
    reg.register(
        media("b.png"),
        GenerationMeta(model="FLUX.1-dev", backend="flux", seed=2, prompt="a blue whale",
                       created_at="2026-06-10T00:00:00+00:00"),
    )
    reg.register(
        media("c.mp4"),
        GenerationMeta(model="Wan2.1", backend="wan", seed=1, prompt="a red fox running",
                       created_at="2026-09-10T00:00:00+00:00"),
    )

    assert len(reg.query(model="SDXL")) == 1
    assert len(reg.query(backend="flux")) == 1
    assert len(reg.query(seed=1)) == 2
    assert len(reg.query(prompt_contains="red fox")) == 2
    assert len(reg.query(prompt_contains="RED FOX")) == 2  # case-insensitive
    assert len(reg.query(media_type="video")) == 1
    assert len(reg.query(since="2026-05-01", until="2026-07-01")) == 1
    assert len(reg.query(model="SDXL", seed=99)) == 0  # criteria are ANDed
    assert len(reg.query(limit=2)) == 2


def test_query_date_range_falls_back_to_registered_at(reg: Registry, media) -> None:
    reg.register(media("undated.png"))  # no created_at
    assert len(reg.query(since="2000-01-01")) == 1


def test_counts_by_rejects_unlisted_column(reg: Registry) -> None:
    with pytest.raises(ValueError, match="column must be one of"):
        reg.counts_by("hash; DROP TABLE assets")


def test_prompt_filter_is_parameterised_not_interpolated(reg: Registry, media) -> None:
    reg.register(media("a.png"), GenerationMeta(prompt="benign"))
    # A classic injection payload must be treated as a literal substring.
    assert reg.query(prompt_contains="' OR 1=1 --") == []
    assert reg.counts()["assets"] == 1


class TestVersionSets:
    def test_set_and_list(self, reg, media) -> None:
        a = reg.register(media("a.png")).hash
        b = reg.register(media("b.png")).hash
        reg.set_version("shot", "v1", a)
        reg.set_version("shot", "v2", b)
        assert reg.version_sets() == {"shot": {"v1": a, "v2": b}}

    def test_repointing_a_slot_updates(self, reg, media) -> None:
        a = reg.register(media("a.png")).hash
        b = reg.register(media("b.png")).hash
        reg.set_version("shot", "v1", a)
        reg.set_version("shot", "v1", b)
        assert reg.version_sets() == {"shot": {"v1": b}}

    def test_blank_names_rejected(self, reg, media) -> None:
        a = reg.register(media("a.png")).hash
        import pytest as _pytest

        with _pytest.raises(ValueError):
            reg.set_version("", "v1", a)
        with _pytest.raises(ValueError):
            reg.set_version("shot", "  ", a)

    def test_unknown_asset_rejected(self, reg) -> None:
        import pytest as _pytest

        from asset_provenance.errors import UnknownAssetError

        with _pytest.raises(UnknownAssetError):
            reg.set_version("shot", "v1", "deadbeef")
