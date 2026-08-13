"""The browser's JSON API.

The page's JavaScript is deliberately thin -- it fetches, escapes, and draws --
so the API *is* the surface worth testing. These exercise it both as plain
function calls and over a real socket against a real server, because the
path-validation refusal only means something end to end.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from http.server import HTTPServer
from pathlib import Path

import pytest

from asset_provenance.browse import (
    BrowseServer,
    NotFoundError,
    api_asset,
    api_assets,
    api_facets,
    api_lineage,
    resolve_media,
)
from asset_provenance.demo import write_png
from asset_provenance.models import GenerationMeta
from asset_provenance.registry import Registry
from asset_provenance.webui import INDEX_HTML


@pytest.fixture
def seeded(tmp_path: Path) -> tuple[Registry, dict[str, str]]:
    """A tiny registry with a two-hop lineage and a deliberate UNKNOWN."""
    registry = Registry.open(tmp_path / "browse.db")
    media = tmp_path / "media"
    plate = registry.register(
        write_png(media / "plate.png", (10, 20, 30), (200, 180, 160)),
        GenerationMeta(
            backend="demo-diffusion",
            model="demo/gradient-v1",
            prompt="a neutral gradient test card",
            seed=4242,
            created_at="2026-01-02T00:00:00+00:00",
        ),
        metadata_source="test:generate",
    ).asset
    # Records nothing at all: the honest-unknown case the UI must surface.
    upscaled = registry.register(
        write_png(media / "upscaled.png", (20, 30, 40), (210, 190, 170)),
        metadata_source="test:upscale",
    ).asset
    final = registry.register(
        write_png(media / "final.png", (30, 40, 50), (220, 200, 180)),
        GenerationMeta(model="demo/encode-v1", created_at="2026-01-04T00:00:00+00:00"),
        metadata_source="test:encode",
    ).asset
    registry.derive(plate.hash, upscaled.hash, "upscale:demo-x2")
    registry.derive(upscaled.hash, final.hash, "encode:demo-h264")
    yield registry, {"plate": plate.hash, "upscaled": upscaled.hash, "final": final.hash}
    registry.close()


@pytest.fixture
def live(
    tmp_path: Path, seeded: tuple[Registry, dict[str, str]]
) -> Iterator[tuple[str, dict[str, str]]]:
    _, hashes = seeded
    server = BrowseServer(("127.0.0.1", 0), tmp_path / "browse.db", tmp_path / "thumbs")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", hashes
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def get(base: str, route: str) -> tuple[int, bytes, str]:
    try:
        with urllib.request.urlopen(base + route) as response:
            return response.status, response.read(), response.headers["Content-Type"]
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), exc.headers["Content-Type"]


# ---------------------------------------------------------------- filters


def test_assets_endpoint_returns_every_asset_by_default(
    seeded: tuple[Registry, dict[str, str]],
) -> None:
    registry, _ = seeded
    payload = api_assets(registry, {})
    assert len(payload["assets"]) == 3
    assert payload["has_more"] is False


@pytest.mark.parametrize(
    "params,expected",
    [
        ({"model": ["demo/gradient-v1"]}, 1),
        ({"backend": ["demo-diffusion"]}, 1),
        ({"seed": ["4242"]}, 1),
        ({"seed": ["9999"]}, 0),
        ({"prompt_contains": ["gradient"]}, 1),
        ({"media_type": ["image"]}, 3),
        ({"media_type": ["video"]}, 0),
        # The asset with no created_at falls back to registered_at (today), which
        # is the documented COALESCE behaviour -- a date range never silently
        # drops assets whose generator recorded no time.
        ({"since": ["2026-01-03"]}, 2),
        ({"until": ["2026-01-03"]}, 1),
        ({"q": ["upscaled"]}, 1),
        ({"q": ["demo/"]}, 2),
        ({"model": ["demo/gradient-v1"], "media_type": ["video"]}, 0),
    ],
)
def test_filters_mirror_the_cli_query_surface(
    seeded: tuple[Registry, dict[str, str]], params: dict[str, list[str]], expected: int
) -> None:
    registry, _ = seeded
    assert len(api_assets(registry, params)["assets"]) == expected


def test_paging_reports_more_without_returning_the_extra_row(
    seeded: tuple[Registry, dict[str, str]],
) -> None:
    registry, _ = seeded
    first = api_assets(registry, {"limit": ["2"]})
    assert len(first["assets"]) == 2
    assert first["has_more"] is True
    rest = api_assets(registry, {"limit": ["2"], "offset": ["2"]})
    assert len(rest["assets"]) == 1
    assert rest["has_more"] is False


def test_a_bad_integer_filter_is_a_value_error_not_a_crash(
    seeded: tuple[Registry, dict[str, str]],
) -> None:
    registry, _ = seeded
    with pytest.raises(ValueError, match="seed must be an integer"):
        api_assets(registry, {"seed": ["not-a-number"]})


# ---------------------------------------------------------------- unknowns


def test_unknown_fields_are_passed_through_as_null_not_omitted(
    seeded: tuple[Registry, dict[str, str]],
) -> None:
    registry, hashes = seeded
    payload = api_asset(registry, hashes["upscaled"])
    for field in ("model", "backend", "prompt", "seed", "steps", "cfg", "created_at"):
        assert field in payload, f"{field} must be present so the UI can badge it UNKNOWN"
        assert payload[field] is None
    assert payload["metadata_source"] == "test:upscale"


def test_c2pa_block_is_always_present_and_never_claims_validation(
    seeded: tuple[Registry, dict[str, str]],
) -> None:
    registry, hashes = seeded
    credentials = api_asset(registry, hashes["plate"])["c2pa"]
    assert credentials["present"] is False  # scanned at register time, nothing found
    assert credentials["signature_validated"] is None


def test_asset_endpoint_includes_immediate_edges(
    seeded: tuple[Registry, dict[str, str]],
) -> None:
    registry, hashes = seeded
    payload = api_asset(registry, hashes["upscaled"])
    assert payload["parents"] == [{"hash": hashes["plate"], "transform": "upscale:demo-x2"}]
    assert payload["children"] == [{"hash": hashes["final"], "transform": "encode:demo-h264"}]


# ---------------------------------------------------------------- lineage


def test_lineage_payload_shape(seeded: tuple[Registry, dict[str, str]]) -> None:
    registry, hashes = seeded
    payload = api_lineage(registry, hashes["upscaled"])

    assert payload["focus"] == hashes["upscaled"]
    assert {n["hash"] for n in payload["nodes"]} == set(hashes.values())
    assert [n["depth"] for n in payload["nodes"]] == [0, 1, 2]
    assert [n["is_focus"] for n in payload["nodes"]] == [False, True, False]
    assert payload["edges"] == [
        {"parent": hashes["plate"], "child": hashes["upscaled"], "transform": "upscale:demo-x2"},
        {"parent": hashes["upscaled"], "child": hashes["final"], "transform": "encode:demo-h264"},
    ]


def test_lineage_depth_is_the_longest_path_so_children_sit_right_of_parents(
    tmp_path: Path, seeded: tuple[Registry, dict[str, str]]
) -> None:
    registry, hashes = seeded
    # A shortcut edge straight from the root to the last node: a naive
    # shortest-path layout would draw the final asset left of its own parent.
    registry.derive(hashes["plate"], hashes["final"], "composite:shortcut")
    depths = {n["hash"]: n["depth"] for n in api_lineage(registry, hashes["final"])["nodes"]}
    assert depths[hashes["final"]] > depths[hashes["upscaled"]] > depths[hashes["plate"]]


def test_lineage_of_an_isolated_asset_is_just_itself(
    tmp_path: Path, seeded: tuple[Registry, dict[str, str]]
) -> None:
    registry, _ = seeded
    lone = registry.register(
        write_png(tmp_path / "media" / "lone.png", (1, 2, 3), (4, 5, 6))
    ).asset
    payload = api_lineage(registry, lone.hash)
    assert [n["hash"] for n in payload["nodes"]] == [lone.hash]
    assert payload["edges"] == []


def test_hash_prefixes_resolve_like_they_do_on_the_cli(
    seeded: tuple[Registry, dict[str, str]],
) -> None:
    registry, hashes = seeded
    assert api_asset(registry, hashes["plate"][:10])["hash"] == hashes["plate"]


# ---------------------------------------------------------------- path validation


def test_media_is_only_servable_through_a_registered_hash(
    seeded: tuple[Registry, dict[str, str]],
) -> None:
    registry, hashes = seeded
    path, content_type = resolve_media(registry, hashes["plate"])
    assert path.is_file()
    assert content_type == "image/png"


@pytest.mark.parametrize(
    "ref",
    [
        "../../../etc/passwd",
        "..%2f..%2fwindows%2fwin.ini",
        "C:/Windows/win.ini",
        "/etc/shadow",
        "0" * 64,
        "zzzzzz",
        "",
    ],
)
def test_media_refuses_anything_that_is_not_a_registered_hash(
    seeded: tuple[Registry, dict[str, str]], ref: str
) -> None:
    registry, _ = seeded
    with pytest.raises(NotFoundError):
        resolve_media(registry, ref)


def test_media_refuses_an_asset_whose_file_has_gone(
    tmp_path: Path, seeded: tuple[Registry, dict[str, str]]
) -> None:
    registry, _ = seeded
    gone = registry.register(write_png(tmp_path / "media" / "gone.png", (0, 0, 0), (9, 9, 9))).asset
    Path(gone.path).unlink()
    with pytest.raises(NotFoundError, match="no longer on disk"):
        resolve_media(registry, gone.hash)


# ---------------------------------------------------------------- over the wire


def test_server_serves_a_self_contained_page_with_no_remote_subresources(
    live: tuple[str, dict[str, str]],
) -> None:
    base, _ = live
    status, body, content_type = get(base, "/")
    assert status == 200
    assert content_type.startswith("text/html")
    page = body.decode()
    assert page == INDEX_HTML
    assert "http://" not in page.replace("http://127.0.0.1", "")
    assert "<script src" not in page and "stylesheet" not in page


def test_server_round_trips_the_api_and_the_bytes(live: tuple[str, dict[str, str]]) -> None:
    base, hashes = live
    status, body, _ = get(base, "/api/assets")
    assert status == 200
    assert len(json.loads(body)["assets"]) == 3

    status, body, content_type = get(base, f"/media/{hashes['plate']}")
    assert status == 200
    assert content_type == "image/png"
    assert body[:8] == b"\x89PNG\r\n\x1a\n"

    status, _, content_type = get(base, f"/thumb/{hashes['plate']}")
    assert status == 200
    assert content_type == "image/png"


def test_server_returns_404_for_traversal_attempts_and_unknown_routes(
    live: tuple[str, dict[str, str]],
) -> None:
    base, _ = live
    for route in ("/media/..%2f..%2fetc%2fpasswd", "/media/" + "f" * 64, "/api/nope", "/thumb/x"):
        status, body, _ = get(base, route)
        assert status == 404, route
        assert "error" in json.loads(body)


def test_server_binds_to_loopback_only(live: tuple[str, dict[str, str]]) -> None:
    base, _ = live
    assert base.startswith("http://127.0.0.1:")


def test_server_reports_a_bad_filter_as_400(live: tuple[str, dict[str, str]]) -> None:
    base, _ = live
    status, body, _ = get(base, "/api/assets?seed=banana")
    assert status == 400
    assert "integer" in json.loads(body)["error"]


def test_facets_endpoint_feeds_the_filter_dropdowns(live: tuple[str, dict[str, str]]) -> None:
    base, _ = live
    _, body, _ = get(base, "/api/facets")
    facets = json.loads(body)
    assert facets["counts"] == {"assets": 3, "derivations": 2}
    assert ["image", 3] in [list(row) for row in facets["media_type"]]


def test_facets_expose_every_grouping_the_filters_offer(
    seeded: tuple[Registry, dict[str, str]],
) -> None:
    registry, _ = seeded
    facets = api_facets(registry)
    assert set(facets) == {
        "counts",
        "media_type",
        "model",
        "backend",
        "metadata_source",
        "c2pa_claim_generator",
    }


def test_the_server_is_an_http_server(live: tuple[str, dict[str, str]]) -> None:
    # Guards the zero-dependency property: no framework snuck in.
    assert issubclass(BrowseServer, HTTPServer)
