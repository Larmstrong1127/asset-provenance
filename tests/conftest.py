from __future__ import annotations

from pathlib import Path

import pytest

from asset_provenance.registry import Registry


@pytest.fixture
def reg(tmp_path: Path) -> Registry:
    with Registry.open(tmp_path / "test.db") as registry:
        yield registry


@pytest.fixture
def media(tmp_path: Path):
    """Factory making real files on disk with deterministic distinct bytes."""
    counter = {"n": 0}

    def make(name: str, content: bytes | None = None) -> Path:
        counter["n"] += 1
        path = tmp_path / "media" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if content is not None else f"bytes-{counter['n']}".encode())
        return path

    return make
