"""Embedding and text-generation clients.

Embeddings run locally with an ONNX model by default, or remotely via Google Gemini
or any OpenAI-compatible API (OpenAI, Groq, Azure OpenAI, Ollama, vLLM, LM Studio ...).
The rest of the app only uses the Embedder and Generator protocols, so adding a
provider means adding one class here.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import Protocol

import httpx
import numpy as np

from app.config import Settings

log = logging.getLogger(__name__)

RETRY_STATUS = {429, 500, 502, 503, 504}
MAX_OUTPUT_TOKENS = 4096  # includes the reasoning tokens of reasoning models; answers are about 120 words


class ProviderError(RuntimeError):
    """The provider could not produce a result (all retries and fallback models failed)."""


class Embedder(Protocol):
    name: str

    def embed_documents(self, texts: list[str]) -> np.ndarray: ...

    def embed_query(self, text: str) -> np.ndarray: ...


class Generator(Protocol):
    def generate(self, system: str, prompt: str) -> tuple[str, str]:
        """Returns (text, model name that answered)."""
        ...


def normalize(vectors: np.ndarray) -> np.ndarray:
    vectors = np.asarray(vectors, dtype=np.float32)
    norms = np.linalg.norm(vectors, axis=-1, keepdims=True)
    norms[norms == 0] = 1.0
    return vectors / norms


def _retry_after(response: httpx.Response) -> float | None:
    """Seconds the server asks us to wait (Retry-After header or Google's RetryInfo detail)."""
    header = response.headers.get("retry-after", "")
    if header.isdigit():
        return float(header)
    try:
        error = response.json().get("error", {})
    except (ValueError, AttributeError):
        return None
    details = error.get("details", []) if isinstance(error, dict) else []
    for detail in details:
        delay = str(detail.get("retryDelay", "")) if isinstance(detail, dict) else ""
        if delay.endswith("s"):
            try:
                return float(delay[:-1])
            except ValueError:
                return None
    return None


def _post(client: httpx.Client, url: str, payload: dict, headers: dict, attempts: int = 3, batch: bool = False) -> dict:
    """POST with retries on network errors, rate limits and server errors.

    Interactive requests wait only briefly and do not repeat a request that timed out, so a visitor is not
    kept waiting and a slow provider does not hold a worker thread for minutes. Batch jobs such as indexing
    wait longer to sit out a per-minute quota.
    """
    max_wait, timeout = (90.0, 60.0) if batch else (8.0, 20.0)
    delay = 1.0
    for attempt in range(1, attempts + 1):
        wait = delay
        try:
            response = client.post(url, json=payload, headers=headers, timeout=timeout)
        except httpx.RequestError as exc:
            if attempt == attempts or (isinstance(exc, httpx.TimeoutException) and not batch):
                raise ProviderError(f"network error: {exc.__class__.__name__}") from exc
        else:
            if response.status_code < 400:
                try:
                    data = response.json()
                except ValueError as exc:
                    raise ProviderError("response is not JSON") from exc
                if not isinstance(data, dict):
                    raise ProviderError("unexpected response")
                return data
            if response.status_code not in RETRY_STATUS or attempt == attempts:
                raise ProviderError(f"HTTP {response.status_code}")
            wait = max(delay, _retry_after(response) or 0.0)
            if wait > max_wait:
                raise ProviderError(f"HTTP {response.status_code}, retry in {wait:.0f}s")
        time.sleep(wait)
        delay *= 2
    raise ProviderError("no response")


class LocalEmbedder:
    """In-process ONNX embedder for intfloat/multilingual-e5-small (384 dimensions)."""

    name = "local/multilingual-e5-small/384"
    DIM = 384
    BATCH = 4
    MAX_TOKENS = 512
    BOS_ID = 0
    PAD_ID = 1
    EOS_ID = 2
    UNK_ID = 3

    def __init__(self, model_dir: Path, session=None, tokenizer=None) -> None:
        self.model_dir = Path(model_dir)
        self._lock = threading.Lock()
        sp_path = self.model_dir / "sentencepiece.bpe.model"
        model_path = self.model_dir / "model.onnx"
        data_path = self.model_dir / "model.onnx.data"
        missing = (tokenizer is None and not sp_path.is_file()) or (
            session is None and (not model_path.is_file() or not data_path.is_file())
        )
        if missing:
            raise ProviderError(f"Local embedding model not found in {self.model_dir}; run python tools/fetch_model.py")
        if tokenizer is None:
            try:
                import sentencepiece as spm
            except ImportError as exc:
                raise ProviderError("sentencepiece is not installed") from exc
            tokenizer = spm.SentencePieceProcessor()
            try:
                loaded = tokenizer.load(str(sp_path))
            except RuntimeError as exc:
                raise ProviderError(f"Could not load tokenizer from {sp_path}: {exc}") from exc
            if not loaded:
                raise ProviderError(f"Could not load tokenizer from {sp_path}")
        if session is None:
            # Official onnxruntime builds send telemetry by default unless disabled before import.
            os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")
            try:
                import onnxruntime as ort
            except ImportError as exc:
                raise ProviderError("onnxruntime is not installed") from exc
            options = ort.SessionOptions()
            options.intra_op_num_threads = 1
            options.enable_cpu_mem_arena = False
            options.enable_mem_pattern = False
            options.add_session_config_entry("session.disable_prepacking", "1")
            try:
                session = ort.InferenceSession(
                    str(model_path), sess_options=options, providers=["CPUExecutionProvider"]
                )
            except Exception as exc:
                raise ProviderError(
                    f"Could not load the model in {self.model_dir}; run python tools/fetch_model.py"
                ) from exc
        self._tokenizer = tokenizer
        self._session = session
        self._input_names = {item.name for item in session.get_inputs()}

    def _encode_one(self, text: str) -> list[int]:
        normalized = " ".join(text.split())
        pieces = self._tokenizer.encode(normalized)
        # Map SentencePiece IDs to XLM-RoBERTa IDs: 0 (unk) -> 3, everything else shifted by +1.
        mapped = [self.UNK_ID if i == 0 else i + 1 for i in pieces[: self.MAX_TOKENS - 2]]
        return [self.BOS_ID, *mapped, self.EOS_ID]

    def _embed(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.empty((0, self.DIM), dtype=np.float32)
        sequences = [self._encode_one(text) for text in texts]
        width = max(len(seq) for seq in sequences)
        input_ids = np.full((len(sequences), width), self.PAD_ID, dtype=np.int64)
        attention_mask = np.zeros((len(sequences), width), dtype=np.int64)
        for row, seq in enumerate(sequences):
            input_ids[row, : len(seq)] = seq
            attention_mask[row, : len(seq)] = 1
        feeds: dict[str, np.ndarray] = {"input_ids": input_ids, "attention_mask": attention_mask}
        if "token_type_ids" in self._input_names:
            feeds["token_type_ids"] = np.zeros_like(input_ids)
        # InferenceSession.run is thread-safe, but serializing calls caps concurrent activation RAM on 512 MB hosts.
        with self._lock:
            hidden = np.asarray(self._session.run(None, feeds)[0], dtype=np.float32)
        mask = attention_mask[..., None].astype(np.float32)
        pooled = (hidden * mask).sum(axis=1) / np.maximum(mask.sum(axis=1), 1.0)
        return normalize(pooled)

    def embed_documents(self, texts: list[str]) -> np.ndarray:
        if not texts:
            return np.empty((0, self.DIM), dtype=np.float32)
        parts = [
            self._embed(["passage: " + text for text in texts[start : start + self.BATCH]])
            for start in range(0, len(texts), self.BATCH)
        ]
        return np.vstack(parts)

    def embed_query(self, text: str) -> np.ndarray:
        return self._embed(["query: " + text])[0]


class GeminiEmbedder:
    URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:batchEmbedContents"
    BATCH = 100

    def __init__(self, api_key: str, model: str, dim: int, client: httpx.Client | None = None) -> None:
        self.api_key = api_key
        self.model = model
        self.dim = dim
        self.name = f"gemini/{model}/{dim}"
        self.client = client or httpx.Client(timeout=60)

    def _embed(self, texts: list[str], task: str) -> np.ndarray:
        batch_job = len(texts) > 1
        vectors: list[list[float]] = []
        for start in range(0, len(texts), self.BATCH):
            batch = texts[start : start + self.BATCH]
            payload = {
                "requests": [
                    {
                        "model": f"models/{self.model}",
                        "content": {"parts": [{"text": text}]},
                        "taskType": task,
                        "outputDimensionality": self.dim,
                    }
                    for text in batch
                ]
            }
            data = _post(
                self.client,
                self.URL.format(model=self.model),
                payload,
                {"x-goog-api-key": self.api_key},
                attempts=6 if batch_job else 3,
                batch=batch_job,
            )
            try:
                vectors.extend(item["values"] for item in data["embeddings"])
            except (KeyError, TypeError) as exc:
                raise ProviderError("unexpected embedding response") from exc
        # Normalized here, so a dot product is the cosine similarity whatever the output size.
        return normalize(np.array(vectors))

    def embed_documents(self, texts: list[str]) -> np.ndarray:
        return self._embed(texts, "RETRIEVAL_DOCUMENT")

    def embed_query(self, text: str) -> np.ndarray:
        return self._embed([text], "RETRIEVAL_QUERY")[0]


class GeminiGenerator:
    """Gemini Interactions API. Tries the next model when one is overloaded."""

    URL = "https://generativelanguage.googleapis.com/v1beta/interactions"

    def __init__(self, api_key: str, models: tuple[str, ...], client: httpx.Client | None = None) -> None:
        self.api_key = api_key
        self.models = models
        self.client = client or httpx.Client(timeout=60)

    @staticmethod
    def _text(data: dict) -> str:
        parts = [
            content.get("text", "")
            for step in data.get("steps", [])
            if step.get("type") == "model_output"
            for content in step.get("content", [])
            if content.get("type") == "text"
        ]
        return "".join(parts).strip()

    def generate(self, system: str, prompt: str) -> tuple[str, str]:
        problems = []
        for model in self.models:
            payload = {
                "model": model,
                "system_instruction": system,
                "input": prompt,
                "store": False,
                "generation_config": {"max_output_tokens": 2048, "temperature": 0.1},
            }
            try:
                data = _post(self.client, self.URL, payload, {"x-goog-api-key": self.api_key}, attempts=2)
            except ProviderError as exc:
                problems.append(f"{model}: {exc}")
                continue
            try:
                text = self._text(data)
            except (TypeError, AttributeError):
                problems.append(f"{model}: unexpected response")
                continue
            if text:
                return text, model
            problems.append(f"{model}: empty answer ({data.get('status')})")
        log.warning("generation failed: %s", "; ".join(problems))
        raise ProviderError("; ".join(problems))


class OpenAICompatibleEmbedder:
    def __init__(self, base_url: str, api_key: str, model: str, client: httpx.Client | None = None) -> None:
        self.base_url = base_url
        self.api_key = api_key
        self.model = model
        self.name = f"openai/{model}"
        self.client = client or httpx.Client(timeout=60)

    def _embed(self, texts: list[str]) -> np.ndarray:
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        data = _post(self.client, f"{self.base_url}/embeddings", {"model": self.model, "input": texts}, headers)
        try:
            rows = sorted(data["data"], key=lambda item: item["index"])
            vectors = [row["embedding"] for row in rows]
        except (KeyError, TypeError) as exc:
            raise ProviderError("unexpected embedding response") from exc
        return normalize(np.array(vectors))

    def embed_documents(self, texts: list[str]) -> np.ndarray:
        return np.vstack([self._embed(texts[i : i + 100]) for i in range(0, len(texts), 100)])

    def embed_query(self, text: str) -> np.ndarray:
        return self._embed([text])[0]


class OpenAICompatibleGenerator:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        client: httpx.Client | None = None,
        reasoning_effort: str = "",
    ) -> None:
        self.base_url = base_url
        self.api_key = api_key
        self.model = model
        self.client = client or httpx.Client(timeout=60)
        # Only for reasoning models that accept it (for example gpt-oss on Groq: low, medium, high).
        self.reasoning_effort = reasoning_effort

    def generate(self, system: str, prompt: str) -> tuple[str, str]:
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        payload: dict = {
            "model": self.model,
            "temperature": 0.1,
            "max_completion_tokens": MAX_OUTPUT_TOKENS,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        }
        if self.reasoning_effort:
            payload["reasoning_effort"] = self.reasoning_effort
        data = _post(self.client, f"{self.base_url}/chat/completions", payload, headers)
        try:
            text = (data["choices"][0]["message"].get("content") or "").strip()
        except (KeyError, IndexError, TypeError, AttributeError) as exc:
            raise ProviderError("unexpected answer response") from exc
        if not text:
            raise ProviderError("empty answer")
        return text, self.model


class FallbackGenerator:
    """Asks each generator in turn and returns the first answer."""

    def __init__(self, generators: list[Generator]) -> None:
        if not generators:
            raise ProviderError("no answer provider configured")
        self.generators = generators

    def generate(self, system: str, prompt: str) -> tuple[str, str]:
        problems = []
        for generator in self.generators:
            try:
                return generator.generate(system, prompt)
            except ProviderError as exc:
                problems.append(str(exc))
                log.warning("answer provider failed, trying the next one: %s", exc)
        raise ProviderError("; ".join(problems))


def _require(value: str, name: str) -> str:
    if not value:
        raise ProviderError(f"{name} is not set")
    return value


def build_embedder(settings: Settings) -> Embedder:
    if settings.embedding_provider == "local":
        return LocalEmbedder(settings.model_dir)
    if settings.embedding_provider == "gemini":
        key = _require(settings.gemini_api_key, "GEMINI_API_KEY")
        return GeminiEmbedder(key, settings.gemini_embedding_model, settings.embedding_dim)
    if settings.embedding_provider == "openai":
        model = _require(settings.openai_embedding_model, "OPENAI_EMBEDDING_MODEL")
        return OpenAICompatibleEmbedder(settings.openai_base_url, settings.openai_api_key, model)
    raise ProviderError(f"Unknown EMBEDDING_PROVIDER: {settings.embedding_provider}")


def build_generator(settings: Settings) -> Generator:
    generators: list[Generator] = []
    for name in settings.generators:
        if name == "gemini":
            key = _require(settings.gemini_api_key, "GEMINI_API_KEY")
            generators.append(GeminiGenerator(key, settings.gemini_models))
        elif name == "openai":
            model = _require(settings.openai_model, "OPENAI_MODEL")
            generators.append(
                OpenAICompatibleGenerator(
                    settings.openai_base_url,
                    settings.openai_api_key,
                    model,
                    reasoning_effort=settings.openai_reasoning_effort,
                )
            )
        else:
            raise ProviderError(f"Unknown answer provider in GENERATORS: {name}")
    return generators[0] if len(generators) == 1 else FallbackGenerator(generators)


def build_providers(settings: Settings) -> tuple[Embedder, Generator]:
    return build_embedder(settings), build_generator(settings)
