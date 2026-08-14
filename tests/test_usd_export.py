"""USD round-trip: write a stage, read it back, assert provenance survived."""

from __future__ import annotations

from pathlib import Path

import pytest

from asset_provenance.models import GenerationMeta
from asset_provenance.registry import Registry
from asset_provenance.usd_export import export_stage, prim_path, read_stage

pxr_usd = pytest.importorskip("pxr.Usd")


@pytest.fixture
def populated(reg: Registry, media) -> tuple[Registry, str, str, str]:
    src = reg.register(
        media("plate.png"),
        GenerationMeta(
            backend="flux-dev",
            model="black-forest-labs/FLUX.1-dev",
            prompt='a "neon" alley\nwith rain — 雨',  # quotes, newline, em dash, unicode
            negative_prompt="text, watermark",
            seed=660913,
            sampler="euler",
            steps=28,
            cfg=3.5,
            checkpoint="flux1-dev-nf4",
            duration_s=43.2,
            created_at="2026-08-11T02:00:00+00:00",
            extra={"lora": "character_face_v3"},
        ),
        metadata_source="test",
    ).hash
    up = reg.register(media("plate_2x.png")).hash
    final = reg.register(media("final.mp4")).hash
    reg.derive(src, up, "upscale:RealESRGAN-x2")
    reg.derive(up, final, "encode:nvenc-h264")
    return reg, src, up, final


def test_stage_is_valid_usd_and_opens(populated, tmp_path: Path) -> None:
    reg, *_ = populated
    out = export_stage(reg, tmp_path / "stage.usda")
    assert out.is_file()
    assert out.read_text(encoding="utf-8").startswith("#usda")
    assert pxr_usd.Stage.Open(str(out)) is not None


def test_every_asset_becomes_a_prim(populated, tmp_path: Path) -> None:
    reg, src, up, final = populated
    out = export_stage(reg, tmp_path / "stage.usda")
    stage = pxr_usd.Stage.Open(str(out))
    for h in (src, up, final):
        assert stage.GetPrimAtPath(prim_path(h)).IsValid()


def test_generation_metadata_survives_the_round_trip(populated, tmp_path: Path) -> None:
    reg, src, _, _ = populated
    out = export_stage(reg, tmp_path / "stage.usda")
    records = read_stage(out)

    custom = records[src]["customData"]
    assert custom["model"] == "black-forest-labs/FLUX.1-dev"
    assert custom["seed"] == 660913
    assert custom["backend"] == "flux-dev"
    assert custom["checkpoint"] == "flux1-dev-nf4"
    assert custom["extra"]["lora"] == "character_face_v3"

    attrs = records[src]["attributes"]
    assert attrs["model"] == "black-forest-labs/FLUX.1-dev"
    assert attrs["seed"] == 660913
    assert attrs["steps"] == 28
    assert attrs["cfg"] == pytest.approx(3.5)
    assert attrs["negativePrompt"] == "text, watermark"


def test_awkward_prompt_characters_survive_exactly(populated, tmp_path: Path) -> None:
    reg, src, _, _ = populated
    out = export_stage(reg, tmp_path / "stage.usda")
    original = reg.get(src)
    assert original is not None
    assert read_stage(out)[src]["customData"]["prompt"] == original.prompt


def test_derivation_becomes_a_traversable_usd_relationship(populated, tmp_path: Path) -> None:
    reg, src, up, final = populated
    out = export_stage(reg, tmp_path / "stage.usda")
    records = read_stage(out)

    assert records[up]["derivedFrom"] == [prim_path(src)]
    assert records[final]["derivedFrom"] == [prim_path(up)]
    assert records[src]["derivedFrom"] == []
    assert records[up]["attributes"]["derivedFromTransforms"] == ["upscale:RealESRGAN-x2"]


def test_can_walk_from_final_asset_back_to_its_generator(populated, tmp_path: Path) -> None:
    """The actual point of the export: open the stage, walk back to the source."""
    reg, src, _, final = populated
    out = export_stage(reg, tmp_path / "stage.usda")
    stage = pxr_usd.Stage.Open(str(out))

    prim = stage.GetPrimAtPath(prim_path(final))
    hops = 0
    while True:
        rel = prim.GetRelationship("provenance:derivedFrom")
        targets = rel.GetTargets() if rel else []
        if not targets:
            break
        prim = stage.GetPrimAtPath(targets[0])
        hops += 1
        assert hops < 10, "walk failed to terminate"

    assert hops == 2
    assert prim.GetCustomData()["hash"] == src
    assert prim.GetCustomData()["model"] == "black-forest-labs/FLUX.1-dev"
    assert prim.GetAttribute("provenance:prompt").Get() == reg.get(src).prompt


def test_multi_parent_relationships_are_all_exported(reg: Registry, media, tmp_path: Path) -> None:
    img = reg.register(media("v.png")).hash
    aud = reg.register(media("a.wav")).hash
    mux = reg.register(media("out.mp4")).hash
    reg.derive(img, mux, "mux:video-track")
    reg.derive(aud, mux, "mux:audio-track")

    records = read_stage(export_stage(reg, tmp_path / "stage.usda"))
    assert set(records[mux]["derivedFrom"]) == {prim_path(img), prim_path(aud)}
    assert records[mux]["customData"]["derivedFrom"] == {
        img: "mux:video-track",
        aud: "mux:audio-track",
    }


def test_asset_info_carries_identifier_and_hash_version(populated, tmp_path: Path) -> None:
    reg, src, _, _ = populated
    out = export_stage(reg, tmp_path / "stage.usda")
    stage = pxr_usd.Stage.Open(str(out))
    info = stage.GetPrimAtPath(prim_path(src)).GetAssetInfo()
    assert info["version"] == src
    assert info["identifier"] == reg.get(src).path


def test_empty_registry_exports_a_valid_empty_stage(reg: Registry, tmp_path: Path) -> None:
    out = export_stage(reg, tmp_path / "empty.usda")
    assert pxr_usd.Stage.Open(str(out)) is not None
    assert read_stage(out) == {}


def test_export_overwrites_an_existing_stage(populated, tmp_path: Path) -> None:
    reg, *_ = populated
    target = tmp_path / "stage.usda"
    export_stage(reg, target)
    first = len(read_stage(target))
    export_stage(reg, target)
    assert len(read_stage(target)) == first


def test_custom_root_prim_is_honoured(populated, tmp_path: Path) -> None:
    reg, src, _, _ = populated
    out = export_stage(reg, tmp_path / "stage.usda", root="/Show/Assets")
    records = read_stage(out, root="/Show/Assets")
    assert src in records
    assert records[src]["customData"]["hash"] == src


class TestVersionVariantSets:
    def test_round_trip(self, populated, tmp_path: Path) -> None:
        reg, _src, up, final = populated
        reg.set_version("alley_shot", "v1", up)
        reg.set_version("alley_shot", "v2", final)
        out = export_stage(reg, tmp_path / "stage.usda")

        from asset_provenance.usd_export import read_version_sets

        sets = read_version_sets(out)
        assert sets == {"alley_shot": {"v1": up, "v2": final}}

    def test_variant_relationship_targets_asset_prim(self, populated, tmp_path: Path) -> None:
        reg, _src, up, _final = populated
        reg.set_version("alley_shot", "v1", up)
        out = export_stage(reg, tmp_path / "stage.usda")

        stage = pxr_usd.Stage.Open(str(out))
        prim = stage.GetPrimAtPath("/Provenance/versions/alley_shot")
        assert prim
        vset = prim.GetVariantSets().GetVariantSet("version")
        assert vset.GetVariantNames() == ["v1"]
        rel = prim.GetRelationship("provenance:asset")
        assert [str(t) for t in rel.GetTargets()] == [prim_path(up)]

    def test_default_selection_is_last_sorted_version(self, populated, tmp_path: Path) -> None:
        reg, _src, up, final = populated
        reg.set_version("alley_shot", "v2", final)
        reg.set_version("alley_shot", "v1", up)
        out = export_stage(reg, tmp_path / "stage.usda")

        stage = pxr_usd.Stage.Open(str(out))
        prim = stage.GetPrimAtPath("/Provenance/versions/alley_shot")
        vset = prim.GetVariantSets().GetVariantSet("version")
        assert vset.GetVariantSelection() == "v2"

    def test_no_versions_means_no_versions_prim(self, populated, tmp_path: Path) -> None:
        reg, *_ = populated
        out = export_stage(reg, tmp_path / "stage.usda")
        stage = pxr_usd.Stage.Open(str(out))
        assert not stage.GetPrimAtPath("/Provenance/versions")

    def test_no_versions_export_is_deterministic(self, populated, tmp_path: Path) -> None:
        reg, *_ = populated
        a = export_stage(reg, tmp_path / "a.usda").read_bytes()
        b = export_stage(reg, tmp_path / "b.usda").read_bytes()
        assert a == b

    def test_read_stage_ignores_version_prims(self, populated, tmp_path: Path) -> None:
        reg, src, up, final = populated
        reg.set_version("alley_shot", "v1", up)
        out = export_stage(reg, tmp_path / "stage.usda")
        assert set(read_stage(out)) == {src, up, final}
