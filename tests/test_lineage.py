"""Derivation DAG: traversal, cycle refusal, diamonds."""

from __future__ import annotations

import pytest

from asset_provenance.errors import CycleError, DuplicateDerivationError, UnknownAssetError
from asset_provenance.registry import Registry


def _chain(reg: Registry, media, n: int) -> list[str]:
    return [reg.register(media(f"n{i}.png")).hash for i in range(n)]


def test_derive_records_an_edge(reg: Registry, media) -> None:
    a, b = _chain(reg, media, 2)
    edge = reg.derive(a, b, "upscale:RealESRGAN-x2")
    assert edge.parent_hash == a
    assert edge.child_hash == b
    assert edge.transform == "upscale:RealESRGAN-x2"
    assert reg.counts()["derivations"] == 1


def test_derive_accepts_hash_prefixes(reg: Registry, media) -> None:
    a, b = _chain(reg, media, 2)
    reg.derive(a[:12], b[:12], "encode:nvenc-h264")
    assert [e.child_hash for e in reg.children(a)] == [b]


def test_ancestors_and_descendants_walk_transitively(reg: Registry, media) -> None:
    a, b, c, d = _chain(reg, media, 4)
    reg.derive(a, b, "upscale:RealESRGAN-x2")
    reg.derive(b, c, "composite:captions")
    reg.derive(c, d, "encode:nvenc-h264")

    assert set(reg.ancestors(d)) == {a, b, c}
    assert set(reg.descendants(a)) == {b, c, d}
    assert reg.ancestors(a) == []
    assert reg.descendants(d) == []
    # Breadth-first: nearest first.
    assert reg.ancestors(d)[0] == c


def test_diamond_lineage_reports_each_node_once(reg: Registry, media) -> None:
    src, left, right, final = _chain(reg, media, 4)
    reg.derive(src, left, "crop:left")
    reg.derive(src, right, "crop:right")
    reg.derive(left, final, "composite:stack")
    reg.derive(right, final, "composite:stack")

    ancestors = reg.ancestors(final)
    assert sorted(ancestors) == sorted({src, left, right})
    assert len(ancestors) == len(set(ancestors))
    assert len(reg.parents(final)) == 2


def test_multiple_parents_are_preserved(reg: Registry, media) -> None:
    img, audio, video = _chain(reg, media, 3)
    reg.derive(img, video, "mux:video-track")
    reg.derive(audio, video, "mux:audio-track")
    assert {e.transform for e in reg.parents(video)} == {"mux:video-track", "mux:audio-track"}


def test_self_derivation_is_refused(reg: Registry, media) -> None:
    (a,) = _chain(reg, media, 1)
    with pytest.raises(CycleError, match="cannot be derived from itself"):
        reg.derive(a, a, "noop")


def test_direct_cycle_is_refused(reg: Registry, media) -> None:
    a, b = _chain(reg, media, 2)
    reg.derive(a, b, "upscale:x2")
    with pytest.raises(CycleError):
        reg.derive(b, a, "downscale:x2")
    assert reg.counts()["derivations"] == 1


def test_long_cycle_is_refused(reg: Registry, media) -> None:
    a, b, c, d = _chain(reg, media, 4)
    reg.derive(a, b, "t1")
    reg.derive(b, c, "t2")
    reg.derive(c, d, "t3")
    with pytest.raises(CycleError, match="would create a cycle"):
        reg.derive(d, a, "t4")
    assert reg.counts()["derivations"] == 3


def test_refused_cycle_leaves_traversal_terminating(reg: Registry, media) -> None:
    a, b, c = _chain(reg, media, 3)
    reg.derive(a, b, "t1")
    reg.derive(b, c, "t2")
    with pytest.raises(CycleError):
        reg.derive(c, a, "t3")
    # Would hang or blow the stack if the cycle had been admitted.
    assert set(reg.descendants(a)) == {b, c}
    assert set(reg.ancestors(c)) == {a, b}


def test_duplicate_edge_is_refused(reg: Registry, media) -> None:
    a, b = _chain(reg, media, 2)
    reg.derive(a, b, "upscale:x2")
    with pytest.raises(DuplicateDerivationError):
        reg.derive(a, b, "upscale:x2")
    assert reg.counts()["derivations"] == 1


def test_same_pair_with_a_different_transform_is_allowed(reg: Registry, media) -> None:
    a, b = _chain(reg, media, 2)
    reg.derive(a, b, "upscale:x2")
    reg.derive(a, b, "encode:nvenc-h264")
    assert reg.counts()["derivations"] == 2


def test_derive_rejects_unknown_asset(reg: Registry, media) -> None:
    (a,) = _chain(reg, media, 1)
    with pytest.raises(UnknownAssetError):
        reg.derive(a, "f" * 64, "t")


def test_derive_rejects_empty_transform(reg: Registry, media) -> None:
    a, b = _chain(reg, media, 2)
    with pytest.raises(ValueError, match="non-empty"):
        reg.derive(a, b, "   ")


def test_lineage_edges_covers_the_whole_component(reg: Registry, media) -> None:
    a, b, c, unrelated = _chain(reg, media, 4)
    reg.derive(a, b, "t1")
    reg.derive(b, c, "t2")
    edges = reg.lineage_edges(b)
    assert {(e.parent_hash, e.child_hash) for e in edges} == {(a, b), (b, c)}
    assert unrelated not in {e.parent_hash for e in edges}
