import hashlib
import io
import json
from pathlib import Path

import pytest

from tools import fetch_model


class FakeResponse(io.BytesIO):
    def __init__(self, data: bytes, url: str = "https://huggingface.co/file") -> None:
        super().__init__(data)
        self.url = url

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class FakeOpener:
    def __init__(self, data: bytes, url: str = "https://huggingface.co/file") -> None:
        self.data = data
        self.url = url

    def open(self, request, timeout=None):
        return FakeResponse(self.data, url=self.url)


def test_download_verified_deletes_file_on_sha256_mismatch(tmp_path: Path):
    dest = tmp_path / "model.onnx"
    payload = b"corrupted model bytes"
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        fetch_model.download_verified(
            "https://huggingface.co/example",
            dest,
            expected_size=len(payload),
            expected_sha256="0" * 64,
            opener=FakeOpener(payload),
        )
    assert not dest.exists()
    assert not dest.with_name(dest.name + ".part").exists()


def test_download_verified_deletes_file_on_size_mismatch(tmp_path: Path):
    dest = tmp_path / "model.onnx"
    payload = b"too short"
    expected_sha = hashlib.sha256(payload).hexdigest()
    with pytest.raises(ValueError, match="expected 100 bytes"):
        fetch_model.download_verified(
            "https://huggingface.co/example",
            dest,
            expected_size=100,
            expected_sha256=expected_sha,
            opener=FakeOpener(payload),
        )
    assert not dest.exists()
    assert not dest.with_name(dest.name + ".part").exists()

    with pytest.raises(ValueError, match="exceeds expected 4 bytes"):
        fetch_model.download_verified(
            "https://huggingface.co/example",
            dest,
            expected_size=4,
            expected_sha256=expected_sha,
            opener=FakeOpener(payload),
        )
    assert not dest.exists()
    assert not dest.with_name(dest.name + ".part").exists()


def test_download_verified_rejects_non_https_urls(tmp_path: Path):
    dest = tmp_path / "file.bin"
    with pytest.raises(ValueError, match="Only HTTPS"):
        fetch_model.download_verified("http://example.com/file.bin", dest, 1, "0" * 64)
    with pytest.raises(ValueError, match="non-HTTPS"):
        fetch_model.download_verified(
            "https://example.com/file.bin",
            dest,
            expected_size=2,
            expected_sha256=hashlib.sha256(b"ok").hexdigest(),
            opener=FakeOpener(b"ok", url="http://insecure.example/file.bin"),
        )
    assert not dest.exists()


def test_is_ready_rejects_partial_download_and_accepts_complete_manifest(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(fetch_model, "TOKENIZER_SIZE", 3)
    monkeypatch.setattr(fetch_model, "TOKENIZER_SHA256", hashlib.sha256(b"tok").hexdigest())

    (tmp_path / "model.onnx").write_bytes(b"graph")
    (tmp_path / fetch_model.EXTERNAL_DATA_NAME).write_bytes(b"weights")
    (tmp_path / "sentencepiece.bpe.model").write_bytes(b"tok")

    # Without the final manifest, a partial download is not considered ready.
    assert not fetch_model.is_ready(tmp_path)

    files = {}
    for name in ("model.onnx", fetch_model.EXTERNAL_DATA_NAME, "sentencepiece.bpe.model"):
        size, digest = fetch_model.sha256_file(tmp_path / name)
        files[name] = {"size": size, "sha256": digest}
    manifest = {"repo": fetch_model.REPO, "revision": fetch_model.REVISION, "files": files}
    (tmp_path / fetch_model.MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    assert fetch_model.is_ready(tmp_path)

    # Truncating the weights file invalidates readiness.
    (tmp_path / fetch_model.EXTERNAL_DATA_NAME).write_bytes(b"bad")
    assert not fetch_model.is_ready(tmp_path)


def test_fetch_model_cleans_stale_staging_dirs_without_following_symlinks(tmp_path: Path):
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    stale = model_dir / ".fetch-aborted"
    stale.mkdir()
    (stale / "partial.onnx").write_bytes(b"partial")

    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "keep.txt"
    sentinel.write_text("do not delete", encoding="utf-8")
    symlink = model_dir / ".fetch-link"
    symlink.symlink_to(outside, target_is_directory=True)

    regular_file = model_dir / ".fetch-note"
    regular_file.write_text("file", encoding="utf-8")

    nested = model_dir / "nested" / ".fetch-inner"
    nested.mkdir(parents=True)
    unrelated = model_dir / "other"
    unrelated.mkdir()

    seen_before_download: dict[str, bool] = {}

    class InspectingOpener:
        def open(self, request, timeout=None):
            seen_before_download["stale_exists"] = stale.exists()
            raise RuntimeError("stop after cleanup check")

    with pytest.raises(RuntimeError, match="stop after cleanup check"):
        fetch_model.fetch_model(model_dir, opener=InspectingOpener())

    assert seen_before_download == {"stale_exists": False}
    assert not stale.exists()
    assert symlink.is_symlink()
    assert sentinel.read_text(encoding="utf-8") == "do not delete"
    assert regular_file.is_file()
    assert nested.is_dir()
    assert unrelated.is_dir()
