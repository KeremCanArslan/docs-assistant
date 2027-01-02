import importlib.abc
import importlib.machinery
import json
import os
import re
import sys
import threading
from types import ModuleType, SimpleNamespace

import httpx
import numpy as np
import pytest
from conftest import ScriptedGenerator

from app.config import Settings
from app.providers import (
    FallbackGenerator,
    GeminiEmbedder,
    GeminiGenerator,
    LocalEmbedder,
    OpenAICompatibleGenerator,
    ProviderError,
    build_embedder,
    build_generator,
)


def client_with(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def gemini_text(text: str) -> dict:
    return {"status": "completed", "steps": [{"type": "model_output", "content": [{"type": "text", "text": text}]}]}


def test_gemini_moves_to_the_next_model_when_one_is_overloaded(monkeypatch):
    monkeypatch.setattr("app.providers.time.sleep", lambda _: None)
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        model = json.loads(request.content)["model"]
        seen.append(model)
        if model == "busy-model":
            return httpx.Response(503, json={"error": {"message": "high demand"}})
        return httpx.Response(200, json=gemini_text("Answer [1]."))

    generator = GeminiGenerator("key", ("busy-model", "free-model"), client_with(handler))
    assert generator.generate("system", "prompt") == ("Answer [1].", "free-model")
    assert seen == ["busy-model", "busy-model", "free-model"]


def test_long_retry_delay_fails_fast_instead_of_blocking_the_visitor():
    def handler(request: httpx.Request) -> httpx.Response:
        details = [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "62243s"}]
        return httpx.Response(429, json={"error": {"details": details}})

    generator = GeminiGenerator("key", ("only-model",), client_with(handler))
    with pytest.raises(ProviderError, match="retry in 62243s"):
        generator.generate("system", "prompt")


def test_gemini_embeddings_are_normalized_and_use_the_task_type():
    payloads = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        payloads.append(body)
        return httpx.Response(200, json={"embeddings": [{"values": [3.0, 4.0]} for _ in body["requests"]]})

    embedder = GeminiEmbedder("key", "embed-model", 2, client_with(handler))
    vectors = embedder.embed_documents(["a", "b"])
    np.testing.assert_allclose(vectors, [[0.6, 0.8], [0.6, 0.8]])
    assert payloads[0]["requests"][0]["taskType"] == "RETRIEVAL_DOCUMENT"
    embedder.embed_query("q")
    assert payloads[1]["requests"][0]["taskType"] == "RETRIEVAL_QUERY"


def test_openai_compatible_generator_sends_chat_messages():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": " Hi [1]. "}}]})

    generator = OpenAICompatibleGenerator("https://api.example/v1", "secret", "model-x", client_with(handler))
    assert generator.generate("rules", "question") == ("Hi [1].", "model-x")
    assert captured["url"] == "https://api.example/v1/chat/completions"
    assert captured["auth"] == "Bearer secret"
    assert [m["role"] for m in captured["body"]["messages"]] == ["system", "user"]
    assert "reasoning_effort" not in captured["body"]


def test_openai_compatible_generator_sends_reasoning_effort_when_set():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "Hi [1]."}}]})

    generator = OpenAICompatibleGenerator(
        "https://api.example/v1", "secret", "model-x", client_with(handler), reasoning_effort="low"
    )
    generator.generate("rules", "question")
    assert captured["body"]["reasoning_effort"] == "low"


def test_fallback_generator_uses_the_next_provider():
    first = ScriptedGenerator(ProviderError("HTTP 429"))
    second = ScriptedGenerator("From the second provider [1].")
    assert FallbackGenerator([first, second]).generate("s", "p") == ("From the second provider [1].", "scripted-model")


def test_fallback_generator_reports_all_failures():
    failing = [ScriptedGenerator(ProviderError("A down")), ScriptedGenerator(ProviderError("B down"))]
    generator = FallbackGenerator(failing)
    with pytest.raises(ProviderError, match="A down; B down"):
        generator.generate("s", "p")


def test_generator_chain_is_built_from_settings():
    settings = Settings(generators=("openai", "gemini"), openai_model="m", gemini_api_key="k")
    generator = build_generator(settings)
    assert isinstance(generator, FallbackGenerator)
    assert [type(g).__name__ for g in generator.generators] == ["OpenAICompatibleGenerator", "GeminiGenerator"]


def test_missing_key_is_a_clear_error():
    with pytest.raises(ProviderError, match="GEMINI_API_KEY"):
        build_generator(Settings(generators=("gemini",)))


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="<html>gateway page</html>"),
        httpx.Response(200, json={"choices": []}),
        httpx.Response(200, json=["not", "an", "object"]),
    ],
)
def test_malformed_answer_is_a_provider_error_so_the_fallback_runs(response):
    generator = OpenAICompatibleGenerator("https://api.example/v1", "k", "m", client_with(lambda request: response))
    fallback = FallbackGenerator([generator, ScriptedGenerator("Backup [1].")])
    assert fallback.generate("s", "p") == ("Backup [1].", "scripted-model")


def test_error_body_with_a_plain_string_is_handled(monkeypatch):
    monkeypatch.setattr("app.providers.time.sleep", lambda _: None)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": "rate limited"})

    generator = OpenAICompatibleGenerator("https://api.example/v1", "k", "m", client_with(handler))
    with pytest.raises(ProviderError, match="HTTP 429"):
        generator.generate("s", "p")


def test_malformed_embedding_response_is_a_provider_error():
    embedder = GeminiEmbedder("k", "e", 2, client_with(lambda request: httpx.Response(200, json={"oops": 1})))
    with pytest.raises(ProviderError):
        embedder.embed_query("q")


class FakeTokenizer:
    """Deterministic SentencePiece stand-in: maps words to IDs, with '<unk>' as 0."""

    def __init__(self) -> None:
        self.seen: list[str] = []

    def encode(self, text: str) -> list[int]:
        self.seen.append(text)
        return [0 if word == "<unk>" else (sum(ord(ch) for ch in word) % 50) + 1 for word in text.split()]


class FakeSession:
    """Records input feeds and returns distinct vectors per token, with garbage on PAD (1) tokens."""

    def __init__(self, with_token_type_ids: bool = True) -> None:
        self.with_token_type_ids = with_token_type_ids
        self.calls: list[dict[str, np.ndarray]] = []

    def get_inputs(self):
        names = ["input_ids", "attention_mask"]
        if self.with_token_type_ids:
            names.append("token_type_ids")
        return [SimpleNamespace(name=name) for name in names]

    def run(self, output_names, feeds):
        self.calls.append({k: v.copy() for k, v in feeds.items()})
        ids = feeds["input_ids"]
        batch, width = ids.shape
        hidden = np.zeros((batch, width, 2), dtype=np.float32)
        for r in range(batch):
            for c in range(width):
                token_id = int(ids[r, c])
                if token_id == LocalEmbedder.PAD_ID:
                    hidden[r, c] = [1000.0, -1000.0]  # must be ignored by attention_mask pooling
                else:
                    hidden[r, c] = [float(token_id), 1.0]
        return [hidden]


def test_local_embedder_prefixes_batches_pads_pools_and_normalizes(tmp_path):
    tokenizer = FakeTokenizer()
    session = FakeSession(with_token_type_ids=True)
    embedder = LocalEmbedder(tmp_path, session=session, tokenizer=tokenizer)
    assert embedder.name == "local/multilingual-e5-small/384"

    docs = ["short", "one   two\n<unk>", "a", "b", "c"]
    vectors = embedder.embed_documents(docs)

    assert vectors.shape == (5, 2)
    assert len(session.calls) == 2  # batched in groups of 4: 4 + 1
    assert session.calls[0]["input_ids"].shape[0] == 4
    assert session.calls[1]["input_ids"].shape[0] == 1
    assert tokenizer.seen == ["passage: short", "passage: one two <unk>", "passage: a", "passage: b", "passage: c"]

    first_batch = session.calls[0]
    assert first_batch["input_ids"].dtype == np.int64
    assert first_batch["attention_mask"].dtype == np.int64
    assert np.array_equal(first_batch["token_type_ids"], np.zeros_like(first_batch["input_ids"]))
    # Row 0 (4 tokens) is shorter than row 1 (6 tokens), so it is padded with 1 and mask 0.
    assert list(first_batch["input_ids"][0, 4:]) == [1, 1]
    assert list(first_batch["attention_mask"][0, 4:]) == [0, 0]
    # '<unk>' (sp id 0) maps to XLM-R unk id 3.
    assert first_batch["input_ids"][1, 4] == 3

    # Verify masked mean pooling + L2 normalization on row 0 (garbage on PAD tokens must not leak in).
    row0_tokens = first_batch["input_ids"][0, :4].astype(np.float32)
    expected = np.array([row0_tokens.mean(), 1.0], dtype=np.float32)
    expected /= np.linalg.norm(expected)
    np.testing.assert_allclose(vectors[0], expected, rtol=1e-5)
    np.testing.assert_allclose(np.linalg.norm(vectors, axis=1), np.ones(5), rtol=1e-5)

    query_vec = embedder.embed_query("hi")
    assert tokenizer.seen[-1] == "query: hi"
    assert query_vec.shape == (2,)
    np.testing.assert_allclose(np.linalg.norm(query_vec), 1.0, rtol=1e-5)

    empty = embedder.embed_documents([])
    assert empty.shape == (0, LocalEmbedder.DIM)
    assert len(session.calls) == 3  # no extra session call for empty input


def test_local_embedder_truncates_at_512_keeping_eos_and_omits_optional_token_type_ids(tmp_path):
    tokenizer = FakeTokenizer()
    session = FakeSession(with_token_type_ids=False)
    embedder = LocalEmbedder(tmp_path, session=session, tokenizer=tokenizer)

    embedder.embed_query(" ".join(["word"] * 600))
    feeds = session.calls[0]
    assert "token_type_ids" not in feeds
    assert feeds["input_ids"].shape == (1, 512)
    assert feeds["input_ids"][0, 0] == 0
    assert feeds["input_ids"][0, -1] == 2
    assert int(feeds["attention_mask"].sum()) == 512


def test_local_embedder_raises_clear_error_when_model_files_are_missing(tmp_path):
    with pytest.raises(ProviderError, match=r"tools/fetch_model\.py"):
        LocalEmbedder(tmp_path)

    (tmp_path / "sentencepiece.bpe.model").write_bytes(b"fake")
    (tmp_path / "model.onnx").write_bytes(b"fake")
    # Missing model.onnx.data must also fail clearly before loading onnxruntime.
    with pytest.raises(ProviderError, match=r"tools/fetch_model\.py"):
        LocalEmbedder(tmp_path)


def test_build_embedder_selects_local_provider(tmp_path, monkeypatch):
    captured = {}

    class StubLocal:
        name = LocalEmbedder.name

        def __init__(self, model_dir):
            captured["model_dir"] = model_dir

    monkeypatch.setattr("app.providers.LocalEmbedder", StubLocal)
    embedder = build_embedder(Settings(embedding_provider="local", model_dir=tmp_path))
    assert isinstance(embedder, StubLocal)
    assert captured["model_dir"] == tmp_path


def test_remote_embedders_work_without_onnxruntime_or_sentencepiece(monkeypatch):
    monkeypatch.setitem(sys.modules, "onnxruntime", None)
    monkeypatch.setitem(sys.modules, "sentencepiece", None)
    assert build_embedder(Settings(embedding_provider="gemini", gemini_api_key="k")).name.startswith("gemini/")
    assert build_embedder(Settings(embedding_provider="openai", openai_embedding_model="m")).name == "openai/m"


def test_local_embedder_maps_sentencepiece_ids_to_xlmr_ids(tmp_path):
    class FixedTokenizer:
        def encode(self, text: str) -> list[int]:
            return [0, 40, 1293]

    session = FakeSession()
    embedder = LocalEmbedder(tmp_path, session=session, tokenizer=FixedTokenizer())
    embedder.embed_query("anything")
    assert session.calls[0]["input_ids"].tolist() == [[0, 3, 41, 1294, 2]]


def test_local_embedder_sets_session_options_and_disables_telemetry_before_import(tmp_path, monkeypatch):
    (tmp_path / "model.onnx").write_bytes(b"fake")
    (tmp_path / "model.onnx.data").write_bytes(b"fake")

    captured: dict = {}

    class FakeSessionOptions:
        def __init__(self) -> None:
            self.intra_op_num_threads = None
            self.enable_cpu_mem_arena = None
            self.enable_mem_pattern = None
            self.config_entries: dict[str, str] = {}

        def add_session_config_entry(self, key: str, value: str) -> None:
            self.config_entries[key] = value

    class RecordingSession:
        def __init__(self, path: str, sess_options=None, providers=None) -> None:
            captured["model_path"] = path
            captured["options"] = sess_options
            captured["providers"] = providers

        def get_inputs(self):
            return [SimpleNamespace(name="input_ids"), SimpleNamespace(name="attention_mask")]

    class FakeOrtLoader(importlib.abc.Loader):
        def create_module(self, spec):
            return ModuleType(spec.name)

        def exec_module(self, module) -> None:
            captured["telemetry_at_import"] = os.environ.get("ORT_DISABLE_TELEMETRY")
            module.SessionOptions = FakeSessionOptions
            module.InferenceSession = RecordingSession

    class FakeOrtFinder(importlib.abc.MetaPathFinder):
        def find_spec(self, fullname, path, target=None):
            if fullname == "onnxruntime":
                return importlib.machinery.ModuleSpec(fullname, FakeOrtLoader())
            return None

    monkeypatch.setenv("ORT_DISABLE_TELEMETRY", "")
    del os.environ["ORT_DISABLE_TELEMETRY"]
    monkeypatch.setitem(sys.modules, "onnxruntime", None)
    del sys.modules["onnxruntime"]
    monkeypatch.setattr(sys, "meta_path", [FakeOrtFinder(), *sys.meta_path])

    LocalEmbedder(tmp_path, tokenizer=FakeTokenizer())

    assert captured["telemetry_at_import"] == "1"
    assert os.environ.get("ORT_DISABLE_TELEMETRY") == "1"
    assert captured["model_path"] == str(tmp_path / "model.onnx")
    assert captured["providers"] == ["CPUExecutionProvider"]
    options = captured["options"]
    assert options.intra_op_num_threads == 1
    assert options.enable_cpu_mem_arena is False
    assert options.enable_mem_pattern is False
    assert options.config_entries == {"session.disable_prepacking": "1"}


def test_local_embedder_serializes_concurrent_session_runs(tmp_path):
    workers = 3
    first_in_run = threading.Event()
    release_first = threading.Event()
    overlap_seen = threading.Event()
    ready_barrier = threading.Barrier(workers + 1)
    first_started = threading.Event()

    class BarrierTokenizer(FakeTokenizer):
        def encode(self, text: str) -> list[int]:
            if text != "query: first":
                ready_barrier.wait(timeout=1.0)
            return super().encode(text)

    class ConcurrencySession(FakeSession):
        def __init__(self) -> None:
            super().__init__()
            self._state_lock = threading.Lock()
            self.active = 0
            self.max_active = 0
            self.total_runs = 0

        def run(self, output_names, feeds):
            with self._state_lock:
                self.active += 1
                self.max_active = max(self.max_active, self.active)
                self.total_runs += 1
                is_first = not first_started.is_set()
                if is_first:
                    first_started.set()
                if self.active > 1:
                    overlap_seen.set()
                    release_first.set()
            try:
                if is_first:
                    first_in_run.set()
                    release_first.wait(timeout=1.0)
                return super().run(output_names, feeds)
            finally:
                with self._state_lock:
                    self.active -= 1

    session = ConcurrencySession()
    embedder = LocalEmbedder(tmp_path, session=session, tokenizer=BarrierTokenizer())
    errors: list[BaseException] = []

    def call(query: str) -> None:
        try:
            embedder.embed_query(query)
        except BaseException as exc:
            errors.append(exc)

    first_thread = threading.Thread(target=call, args=("first",))
    other_threads = [threading.Thread(target=call, args=(f"other-{i}",)) for i in range(workers)]
    first_thread.start()
    try:
        assert first_in_run.wait(timeout=1.0)
        for thread in other_threads:
            thread.start()
        ready_barrier.wait(timeout=1.0)
        overlap_seen.wait(timeout=0.05)
    finally:
        release_first.set()
        first_thread.join(timeout=1.0)
        for thread in other_threads:
            thread.join(timeout=1.0)

    assert not errors
    assert session.total_runs == workers + 1
    assert session.max_active == 1


def test_local_embedder_wraps_corrupt_model_load_error(tmp_path):
    (tmp_path / "model.onnx").write_bytes(b"corrupt onnx bytes")
    (tmp_path / "model.onnx.data").write_bytes(b"truncated")
    expected = f"Could not load the model in {tmp_path}; run python tools/fetch_model.py"
    with pytest.raises(ProviderError, match=re.escape(expected)):
        LocalEmbedder(tmp_path, tokenizer=FakeTokenizer())
