"""Adapter tests against a synthetic tree mirroring shorts-factory's real layout.

The shapes here (same-stem persona sidecars with prompt/seed, post manifests
carrying `files[].source`, `_raw`/`_loop`/`_master` motion naming, review
publish sidecars, cost_log.jsonl keyed by video_id) are copied from the real
pipeline's on-disk schemas.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from asset_provenance.adapters.shorts_factory import ingest_shorts_factory
from asset_provenance.registry import Registry


@pytest.fixture
def sf_tree(tmp_path: Path) -> Path:
    root = tmp_path / "shorts-factory"
    persona = root / "output" / "personas" / "lead_character"
    (persona / "motion").mkdir(parents=True)
    (persona / "posts" / "day1").mkdir(parents=True)
    (root / "review").mkdir(parents=True)
    (root / "branding").mkdir(parents=True)

    still = persona / "00_canonical.png"
    still.write_bytes(b"still-bytes")
    (persona / "00_canonical.json").write_text(
        json.dumps({
            "slug": "lead_character",
            "scene": "head and shoulders reference portrait",
            "prompt": "Lead Character, portrait, dim moody phone-camera realism",
            "seed": 660913,
            "outfit_index": 0,
            "face_block_sha256": "190cb84f",
            "anchor": None,
        }),
        encoding="utf-8",
    )

    (persona / "motion" / "00_canonical_raw.mp4").write_bytes(b"raw-bytes")
    (persona / "motion" / "00_canonical_loop.mp4").write_bytes(b"loop-bytes")
    (persona / "motion" / "00_canonical_master.mp4").write_bytes(b"master-bytes")

    (persona / "posts" / "day1" / "01.jpg").write_bytes(b"post-bytes")
    (persona / "posts" / "day1" / "manifest.json").write_text(
        json.dumps({
            "slug": "lead_character",
            "carousel": "day1",
            "created": "2026-07-25T14:09:34",
            "files": [{
                "file": "01.jpg",
                "index": 1,
                "source": str(still),
                "width": 1080,
                "height": 1350,
                "identity_qa": "pass",
                "similarity": 0.6151,
            }],
        }),
        encoding="utf-8",
    )

    (root / "review" / "20260619-191809_cyclops.mp4").write_bytes(b"review-video")
    (root / "review" / "20260619-191809_cyclops.jpg").write_bytes(b"review-poster")
    (root / "review" / "20260619-191809_cyclops.json").write_text(
        json.dumps({
            "id": "20260619-191809_cyclops",
            "title": "Cyclops vs Zombie",
            "theme": "battle",
            "niche": "battle",
            "voice": "en-GB-RyanNeural (edge)",
            "status": "published",
            "tournament": {"id": "20260619-190013", "name": "Spooky Tournament"},
            "platforms": {"battle-yt": {"status": "published"}},
        }),
        encoding="utf-8",
    )

    (root / "output" / "cost_log.jsonl").write_text(
        json.dumps({
            "video_id": "20260619-191809_cyclops",
            "theme": "battle",
            "gpu_backend": "cuda",
            "gpu_seconds": 128.5,
            "total_usd": 0.0126,
            "ts": "2026-06-19T19:18:09",
        }) + "\n",
        encoding="utf-8",
    )

    (root / "branding" / "logo.png").write_bytes(b"logo-bytes")
    return root


def test_ingest_registers_every_media_file(reg: Registry, sf_tree: Path) -> None:
    report = ingest_shorts_factory(reg, sf_tree)
    # 1 still + 3 motion + 1 post jpg + 1 review mp4 + 1 review jpg + 1 logo
    assert report.assets_registered == 8
    assert report.errors == []
    assert reg.counts()["assets"] == 8


def test_ingest_is_read_only(reg: Registry, sf_tree: Path) -> None:
    before = {p: p.stat().st_mtime_ns for p in sorted(sf_tree.rglob("*")) if p.is_file()}
    ingest_shorts_factory(reg, sf_tree)
    after = {p: p.stat().st_mtime_ns for p in sorted(sf_tree.rglob("*")) if p.is_file()}
    assert before == after


def test_persona_sidecar_yields_real_prompt_and_seed(reg: Registry, sf_tree: Path) -> None:
    ingest_shorts_factory(reg, sf_tree)
    (asset,) = reg.query(seed=660913)
    assert asset.prompt is not None and "Lead Character" in asset.prompt
    assert asset.metadata_source == "sidecar:persona_render"
    assert asset.extra["slug"] == "lead_character"
    # Never invented: shorts-factory does not persist these per file.
    assert asset.model is None
    assert asset.steps is None


def test_manifest_source_becomes_a_real_derivation(reg: Registry, sf_tree: Path) -> None:
    ingest_shorts_factory(reg, sf_tree)
    (post,) = [a for a in reg.all_assets() if a.path.endswith("01.jpg")]
    parents = reg.parents(post.hash)
    assert len(parents) == 1
    assert parents[0].transform == "post:crop-resize-embed"
    assert reg.get(parents[0].parent_hash).path.endswith("00_canonical.png")


def test_motion_chain_is_wired_still_to_raw_to_loop_to_master(
    reg: Registry, sf_tree: Path
) -> None:
    ingest_shorts_factory(reg, sf_tree)
    master = next(a for a in reg.all_assets() if a.path.endswith("_master.mp4"))
    names = [Path(reg.get(h).path).name for h in reg.ancestors(master.hash)]
    assert names == ["00_canonical_loop.mp4", "00_canonical_raw.mp4", "00_canonical.png"]
    transforms = {e.transform for e in reg.parents(master.hash)}
    assert transforms == {"encode:master"}


def test_inferred_lineage_is_labelled_as_inferred(reg: Registry, sf_tree: Path) -> None:
    ingest_shorts_factory(reg, sf_tree)
    raw = next(a for a in reg.all_assets() if a.path.endswith("_raw.mp4"))
    assert raw.metadata_source == "convention:persona_motion"
    assert raw.extra["lineage"] == "filename-convention"


def test_review_sidecar_and_cost_log_are_joined(reg: Registry, sf_tree: Path) -> None:
    ingest_shorts_factory(reg, sf_tree)
    video = next(a for a in reg.all_assets() if a.path.endswith("_cyclops.mp4"))
    assert video.metadata_source == "sidecar:review_publish"
    assert video.extra["theme"] == "battle"
    assert video.extra["voice"] == "en-GB-RyanNeural (edge)"
    assert video.duration_s == pytest.approx(128.5)  # real measured GPU seconds
    assert video.extra["cost_total_usd"] == "0.0126"


def test_review_poster_is_derived_from_its_video(reg: Registry, sf_tree: Path) -> None:
    ingest_shorts_factory(reg, sf_tree)
    poster = next(a for a in reg.all_assets() if a.path.endswith("_cyclops.jpg"))
    (edge,) = reg.parents(poster.hash)
    assert edge.transform == "thumbnail:poster-frame"


def test_branding_media_registers_with_no_invented_metadata(reg: Registry, sf_tree: Path) -> None:
    ingest_shorts_factory(reg, sf_tree)
    logo = next(a for a in reg.all_assets() if a.path.endswith("logo.png"))
    assert logo.metadata_source == "path:branding"
    assert logo.prompt is None and logo.model is None and logo.seed is None


def test_ingest_is_idempotent_across_runs(reg: Registry, sf_tree: Path) -> None:
    first = ingest_shorts_factory(reg, sf_tree)
    second = ingest_shorts_factory(reg, sf_tree)
    assert second.assets_registered == 0
    assert second.assets_duplicate == first.assets_registered
    assert reg.counts() == {"assets": 8, "derivations": 5}


def test_limit_caps_new_registrations(reg: Registry, sf_tree: Path) -> None:
    report = ingest_shorts_factory(reg, sf_tree, limit=3)
    assert report.assets_registered == 3


def test_exclusions_are_honoured(reg: Registry, sf_tree: Path) -> None:
    ingest_shorts_factory(reg, sf_tree, include_review=False, include_branding=False)
    paths = [a.path for a in reg.all_assets()]
    assert not any("review" in p for p in paths)
    assert not any("branding" in p for p in paths)


def test_missing_root_raises(reg: Registry, tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        ingest_shorts_factory(reg, tmp_path / "absent")


def test_corrupt_sidecar_is_skipped_not_fatal(reg: Registry, sf_tree: Path) -> None:
    (sf_tree / "review" / "20260619-191809_cyclops.json").write_text("{not json", encoding="utf-8")
    report = ingest_shorts_factory(reg, sf_tree)
    video = next(a for a in reg.all_assets() if a.path.endswith("_cyclops.mp4"))
    assert video.metadata_source == "path:review"  # degraded, still registered
    assert report.errors == []
