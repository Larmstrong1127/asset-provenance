"""End-to-end CLI behaviour: the surface a TD actually touches."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from asset_provenance.cli import main


@pytest.fixture
def db(tmp_path: Path) -> str:
    return str(tmp_path / "prov.db")


def run(db: str, *argv: str) -> int:
    return main(["--db", db, *argv])


def test_init_creates_the_registry(db: str, capsys) -> None:
    assert run(db, "init") == 0
    assert Path(db).is_file()
    assert "registry ready" in capsys.readouterr().out


def test_register_then_show(db: str, media, capsys) -> None:
    path = media("a.png", b"cli-bytes")
    assert run(db, "register", str(path), "--model", "SDXL", "--seed", "7",
               "--prompt", "a fox", "--extra", "lora=foo") == 0
    digest = capsys.readouterr().out.split()[0]

    assert run(db, "show", digest[:12]) == 0
    out = capsys.readouterr().out
    assert "SDXL" in out and "a fox" in out and "lora = foo" in out


def test_register_reports_idempotency(db: str, media, capsys) -> None:
    path = media("a.png", b"same")
    run(db, "register", str(path))
    capsys.readouterr()
    run(db, "register", str(path))
    assert "already registered" in capsys.readouterr().out


def test_show_json_is_machine_readable(db: str, media, capsys) -> None:
    run(db, "register", str(media("a.png")), "--model", "FLUX.1-dev", "--seed", "42")
    digest = capsys.readouterr().out.split()[0]
    run(db, "show", digest, "--json")
    payload = json.loads(capsys.readouterr().out)
    assert payload["model"] == "FLUX.1-dev"
    assert payload["seed"] == 42
    assert payload["parents"] == []


def _register(db: str, capsys, path: Path, *extra: str) -> str:
    run(db, "register", str(path), *extra)
    return capsys.readouterr().out.split()[0]


def test_derive_and_lineage(db: str, media, capsys) -> None:
    a = _register(db, capsys, media("a.png", b"a"))
    b = _register(db, capsys, media("b.png", b"b"))
    c = _register(db, capsys, media("c.mp4", b"c"))

    assert run(db, "derive", a, b, "--transform", "upscale:RealESRGAN-x2") == 0
    assert run(db, "derive", b, c, "--transform", "encode:nvenc-h264") == 0
    capsys.readouterr()

    assert run(db, "lineage", c[:12], "--direction", "up") == 0
    out = capsys.readouterr().out
    assert "upscale:RealESRGAN-x2" in out and "encode:nvenc-h264" in out
    assert "2 ancestor(s)" in out


def test_cycle_is_rejected_with_exit_code_1(db: str, media, capsys) -> None:
    a = _register(db, capsys, media("a.png", b"a"))
    b = _register(db, capsys, media("b.png", b"b"))
    run(db, "derive", a, b, "--transform", "t")
    capsys.readouterr()
    assert run(db, "derive", b, a, "--transform", "back") == 1


def test_unknown_hash_exits_1(db: str, capsys) -> None:
    run(db, "init")
    assert run(db, "show", "f" * 64) == 1


def test_query_filters_from_the_cli(db: str, media, capsys) -> None:
    _register(db, capsys, media("a.png", b"a"), "--model", "SDXL", "--prompt", "a red fox")
    _register(db, capsys, media("b.png", b"b"), "--model", "FLUX.1-dev", "--prompt", "a whale")

    run(db, "query", "--model", "SDXL")
    assert "1 asset(s)" in capsys.readouterr().out
    run(db, "query", "--prompt-contains", "fox", "-v")
    out = capsys.readouterr().out
    assert "1 asset(s)" in out and "a red fox" in out
    run(db, "query")
    assert "2 asset(s)" in capsys.readouterr().out


def test_export_usd_from_the_cli(db: str, media, tmp_path: Path, capsys) -> None:
    pytest.importorskip("pxr.Usd")
    a = _register(db, capsys, media("a.png", b"a"))
    b = _register(db, capsys, media("b.png", b"b"))
    run(db, "derive", a, b, "--transform", "upscale:x2")
    capsys.readouterr()

    out = tmp_path / "stage.usda"
    assert run(db, "export-usd", str(out)) == 0
    assert "2 prims, 1 relationships" in capsys.readouterr().out
    assert out.read_text(encoding="utf-8").startswith("#usda")


def test_stats(db: str, media, capsys) -> None:
    _register(db, capsys, media("a.png", b"a"), "--model", "SDXL")
    run(db, "stats")
    out = capsys.readouterr().out
    assert "assets       1" in out and "SDXL" in out


def test_bad_extra_pair_is_rejected(db: str, media) -> None:
    with pytest.raises(SystemExit):
        run(db, "register", str(media("a.png")), "--extra", "novalue")
