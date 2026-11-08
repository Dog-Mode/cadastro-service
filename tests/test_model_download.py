"""Pinned model downloads reject invalid revisions and mismatched objects."""
import hashlib
import importlib.util
import io
import json
from pathlib import Path

import pytest


@pytest.fixture
def downloader():
    path = Path(__file__).parent.parent / "scripts" / "download_pdm_model.py"
    spec = importlib.util.spec_from_file_location("download_pdm_model", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_model_download_verifies_pinned_objects(downloader, monkeypatch, tmp_path):
    weights = b"trusted-model-fixture"
    entries = [{"type": "file", "path": "pytorch_model.bin", "size": len(weights),
                "lfs": {"oid": hashlib.sha256(weights).hexdigest()}}]
    monkeypatch.setattr(downloader, "urlopen", lambda url, timeout: io.BytesIO(
        json.dumps(entries).encode() if "/api/" in url else weights))
    downloader.download("team/model", "a" * 40, tmp_path, "https://models.example.invalid")
    assert (tmp_path / "pytorch_model.bin").read_bytes() == weights
    assert json.loads((tmp_path / "snapshot-provenance.json").read_text())["revision"] == "a" * 40
    entries[0]["lfs"]["oid"] = "0" * 64
    with pytest.raises(ValueError, match="verification"):
        downloader.download("team/model", "a" * 40, tmp_path, "https://models.example.invalid")
    assert not (tmp_path / "pytorch_model.bin").exists()


def test_model_download_requires_https_and_immutable_revision(downloader, tmp_path):
    for repository, revision, hub in [("team/model", "main", "https://models.example.invalid"),
                                       ("team/model/extra", "a" * 40, "https://models.example.invalid"),
                                       ("team/model", "a" * 40, "http://models.example.invalid")]:
        with pytest.raises(ValueError):
            downloader.download(repository, revision, tmp_path, hub)
