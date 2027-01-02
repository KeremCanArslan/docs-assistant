import json
from pathlib import Path

import pytest

from app.config import Settings
from eval import run as eval_run
from eval.run import answer_language, facts_present, rescore, write_report


def test_answer_language_tells_the_three_demo_languages_apart():
    assert answer_language("The documents do not contain this information.") == "en"
    assert answer_language("Die Dokumente enthalten keine Angabe zum Geschäftsführer.") == "de"
    assert answer_language("LW 9'un yıllık bakımı net 189,00 € ve brüt 224,91 €.") == "tr"
    assert answer_language("10 yıl [1]") == "tr"
    assert answer_language("P1 [1]") is None


def test_facts_accept_typographic_minus_signs():
    assert facts_present("von –25 °C bis +35 °C", ["-25|−25"])
    assert facts_present("down to −25 °C", ["-25"])
    assert facts_present("bis ‑25 °C", ["-25"])  # non-breaking hyphen
    assert not facts_present("up to +35 °C", ["-25|−25"])


def test_rescore_uses_stored_index_metadata_and_preserves_it(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(eval_run, "HERE", tmp_path)
    initial = {
        "settings": Settings(top_k=5),
        "embedder": "old/embedder/128",
        "chunks": 42,
        "documents": 3,
        "date": "2026-01-15",
        "retrieval_only": False,
        "rows": [
            {
                "id": "en-01",
                "kind": "answerable",
                "question": "What is the COP of the LW 9 at A7/W35?",
                "rank": 1,
                "answer": "The COP is 4.9 [1].",
                "found": True,
                "model": "test-model",
                "latency_ms": 120,
                "citations": [{"doc": "datasheet-lw-series-en.pdf", "page": 1}],
                "language_ok": False,
                "facts_ok": False,
                "citation_ok": False,
                "passed": False,
            }
        ],
    }
    write_report(initial, write_files=True)
    stored = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))
    assert (stored["embedder"], stored["chunks"], stored["documents"]) == ("old/embedder/128", 42, 3)
    assert "42 chunks from 3 documents, embeddings `old/embedder/128`" in (tmp_path / "results.md").read_text(
        encoding="utf-8"
    )

    def fail_load(cls, directory):
        raise AssertionError("rescore must not read the current index")

    monkeypatch.setattr(eval_run.Index, "load", classmethod(fail_load))
    rescored = rescore()
    write_report(rescored, write_files=True)

    assert (rescored["embedder"], rescored["chunks"], rescored["documents"]) == ("old/embedder/128", 42, 3)
    assert rescored["rows"][0]["passed"] is True
    assert "42 chunks from 3 documents, embeddings `old/embedder/128`" in (tmp_path / "results.md").read_text(
        encoding="utf-8"
    )
    rescored_json = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))
    assert (rescored_json["embedder"], rescored_json["chunks"], rescored_json["documents"]) == (
        "old/embedder/128",
        42,
        3,
    )


def test_rescore_fails_clearly_when_results_json_lacks_index_metadata(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(eval_run, "HERE", tmp_path)
    (tmp_path / "results.json").write_text(
        json.dumps({"date": "2026-11-25", "summary": {}, "rows": []}), encoding="utf-8"
    )
    with pytest.raises(RuntimeError, match="results.json has no embedder name; run a full evaluation first"):
        rescore()

    (tmp_path / "results.json").write_text(
        json.dumps({"date": "2026-11-25", "embedder": "old/e", "summary": {}, "rows": []}), encoding="utf-8"
    )
    with pytest.raises(RuntimeError, match="results.json has no embedder name; run a full evaluation first"):
        rescore()
