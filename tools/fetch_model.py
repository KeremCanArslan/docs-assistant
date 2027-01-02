"""Downloads and converts the local embedding model for offline inference.

    python tools/fetch_model.py

Fetches the pinned intfloat/multilingual-e5-small ONNX model and SentencePiece
tokenizer from Hugging Face, verifies their sizes and SHA-256 digests, and saves
the ONNX weights as an external data file so onnxruntime can memory-map them.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import ssl
import sys
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_MODEL_DIR = ROOT / "models" / "multilingual-e5-small"

REPO = "intfloat/multilingual-e5-small"
REVISION = "614241f622f53c4eeff9890bdc4f31cfecc418b3"
BASE_URL = f"https://huggingface.co/{REPO}/resolve/{REVISION}"

MODEL_REMOTE = "onnx/model.onnx"
MODEL_SIZE = 470_268_510
MODEL_SHA256 = "ca456c06b3a9505ddfd9131408916dd79290368331e7d76bb621f1cba6bc8665"

TOKENIZER_REMOTE = "onnx/sentencepiece.bpe.model"
TOKENIZER_SIZE = 5_069_051
TOKENIZER_SHA256 = "cfc8146abe2a0488e9e2a0c56de7952f7c11ab059eca145a0a727afce0db2865"

EXTERNAL_DATA_NAME = "model.onnx.data"
MANIFEST_NAME = "manifest.json"
CHUNK_BYTES = 1024 * 1024
DOWNLOAD_TIMEOUT = 60


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://"):
            raise ValueError(f"Refusing non-HTTPS redirect: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _default_opener() -> urllib.request.OpenerDirector:
    context = ssl.create_default_context()
    return urllib.request.build_opener(
        urllib.request.HTTPSHandler(context=context),
        _HttpsOnlyRedirectHandler(),
    )


def sha256_file(path: Path) -> tuple[int, str]:
    hasher = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK_BYTES):
            size += len(chunk)
            hasher.update(chunk)
    return size, hasher.hexdigest()


def download_verified(
    url: str,
    dest: Path,
    expected_size: int,
    expected_sha256: str,
    opener: urllib.request.OpenerDirector | None = None,
) -> Path:
    """Downloads url to dest, verifying byte length and SHA-256; deletes partial or bad files on error."""
    if not url.startswith("https://"):
        raise ValueError(f"Only HTTPS URLs are allowed: {url}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    client = opener or _default_opener()
    hasher = hashlib.sha256()
    written = 0
    try:
        request = urllib.request.Request(url, headers={"User-Agent": "docs-assistant-fetch-model/1.0"})
        with client.open(request, timeout=DOWNLOAD_TIMEOUT) as response, part.open("wb") as out:
            final_url = getattr(response, "url", url)
            if isinstance(final_url, str) and not final_url.startswith("https://"):
                raise ValueError(f"Refusing non-HTTPS response URL: {final_url}")
            while chunk := response.read(CHUNK_BYTES):
                written += len(chunk)
                if written > expected_size:
                    raise ValueError(f"{dest.name}: size exceeds expected {expected_size} bytes")
                hasher.update(chunk)
                out.write(chunk)
        if written != expected_size:
            raise ValueError(f"{dest.name}: expected {expected_size} bytes, got {written}")
        digest = hasher.hexdigest()
        if digest != expected_sha256:
            raise ValueError(f"{dest.name}: SHA-256 mismatch (expected {expected_sha256}, got {digest})")
        os.chmod(part, 0o644)
        os.replace(part, dest)
        return dest
    except Exception:
        part.unlink(missing_ok=True)
        dest.unlink(missing_ok=True)
        raise


def is_ready(model_dir: Path) -> bool:
    """Returns True only when all expected converted files exist and match the recorded manifest."""
    manifest_path = model_dir / MANIFEST_NAME
    if not manifest_path.is_file():
        return False
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if manifest.get("repo") != REPO or manifest.get("revision") != REVISION:
        return False
    files = manifest.get("files")
    required = ("model.onnx", EXTERNAL_DATA_NAME, "sentencepiece.bpe.model")
    if not isinstance(files, dict) or any(name not in files for name in required):
        return False
    for name in required:
        entry = files[name]
        path = model_dir / name
        if not path.is_file() or not isinstance(entry, dict):
            return False
        size, digest = sha256_file(path)
        if size != entry.get("size") or digest != entry.get("sha256"):
            return False
    sp_entry = files["sentencepiece.bpe.model"]
    return sp_entry["size"] == TOKENIZER_SIZE and sp_entry["sha256"] == TOKENIZER_SHA256


def convert_to_external_data(raw_model: Path, output_dir: Path) -> tuple[Path, Path]:
    """Re-saves an ONNX model with weights in an external file so onnxruntime can memory-map them."""
    import onnx

    model = onnx.load(str(raw_model))
    out_model = output_dir / "model.onnx"
    out_data = output_dir / EXTERNAL_DATA_NAME
    onnx.save_model(
        model,
        str(out_model),
        save_as_external_data=True,
        all_tensors_to_one_file=True,
        location=EXTERNAL_DATA_NAME,
        size_threshold=1024,
    )
    os.chmod(out_model, 0o644)
    os.chmod(out_data, 0o644)
    return out_model, out_data


def cleanup_stale_staging(model_dir: Path) -> None:
    """Removes leftover .fetch-* staging directories directly under model_dir without following symlinks."""
    if not model_dir.is_dir():
        return
    with os.scandir(model_dir) as entries:
        for entry in entries:
            if not entry.name.startswith(".fetch-"):
                continue
            if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                continue
            shutil.rmtree(entry.path)


def fetch_model(model_dir: Path, opener: urllib.request.OpenerDirector | None = None) -> Path:
    """Downloads, verifies and converts the model into model_dir unless already complete."""
    cleanup_stale_staging(model_dir)
    if is_ready(model_dir):
        print(f"Model already ready in {model_dir}")
        return model_dir

    model_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(model_dir, 0o755)
    # Remove any previous manifest so an interrupted run is never treated as ready.
    (model_dir / MANIFEST_NAME).unlink(missing_ok=True)

    staging = Path(tempfile.mkdtemp(prefix=".fetch-", dir=model_dir))
    try:
        sp_staged = download_verified(
            f"{BASE_URL}/{TOKENIZER_REMOTE}",
            staging / "sentencepiece.bpe.model",
            TOKENIZER_SIZE,
            TOKENIZER_SHA256,
            opener=opener,
        )
        raw_model = download_verified(
            f"{BASE_URL}/{MODEL_REMOTE}",
            staging / "raw-model.onnx",
            MODEL_SIZE,
            MODEL_SHA256,
            opener=opener,
        )
        out_model, out_data = convert_to_external_data(raw_model, staging)
        raw_model.unlink(missing_ok=True)

        os.replace(sp_staged, model_dir / "sentencepiece.bpe.model")
        os.replace(out_data, model_dir / EXTERNAL_DATA_NAME)
        os.replace(out_model, model_dir / "model.onnx")

        files = {}
        for name in ("model.onnx", EXTERNAL_DATA_NAME, "sentencepiece.bpe.model"):
            size, digest = sha256_file(model_dir / name)
            files[name] = {"size": size, "sha256": digest}
        manifest = {"repo": REPO, "revision": REVISION, "files": files}
        manifest_tmp = staging / MANIFEST_NAME
        manifest_tmp.write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")
        os.chmod(manifest_tmp, 0o644)
        os.replace(manifest_tmp, model_dir / MANIFEST_NAME)
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    print(f"Model ready in {model_dir}")
    return model_dir


def main() -> int:
    parser = argparse.ArgumentParser(description="Download and convert the local embedding model.")
    default_dir = Path(os.environ.get("MODEL_DIR") or DEFAULT_MODEL_DIR)
    parser.add_argument("--dir", type=Path, default=default_dir, help="Destination directory for the model files.")
    args = parser.parse_args()
    try:
        fetch_model(args.dir)
    except Exception as exc:
        print(f"Failed to fetch model: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
