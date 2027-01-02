# Document assistant

Answers questions from a company's own documents and shows the page each answer comes from. If the documents do not contain the answer, it says so instead of guessing.

The demo uses six documents of a fictional heat pump manufacturer, Hollvik Wärmetechnik GmbH: a technical datasheet, a German installation manual, warranty terms, a German service price list, a customer FAQ and an internal service guideline. Questions can be asked in English, German or Turkish; an English question also finds the answer on a German page.

**Live demo:** https://keremcanarslan.github.io/docs-assistant/ (free hosting: the first question after a quiet period can take up to a minute while the server wakes up)

| Document | Language | Format | Pages | Tables |
|---|---|---|---|---|
| LW series technical datasheet | English | PDF | 3 | 6 |
| Installation and commissioning manual | German | PDF | 3 | 2 |
| Warranty terms | English | PDF | 2 | 0 |
| Service price list 2026 | German | PDF | 2 | 3 |
| Internal service guideline SA-07 | German | DOCX | – | 1 |
| Customer FAQ | English | Markdown | – | 0 |

Word and Markdown files have no fixed pages, so their passages are cited by section heading. The PDF and DOCX files are generated from `tools/document_sources/` by `tools/build_documents.py`.

## What it does

- Reads PDF, DOCX, Markdown and HTML. PDF tables keep their rows, and every passage keeps its document title, section heading and page number.
- Finds passages by meaning across languages, and matches identifiers such as error codes (`E12`), refrigerants (`R290`) or test points (`A7/W35`) exactly.
- Lets the language model answer only from the retrieved passages, with a numbered citation after each fact. Citations that point to no passage are removed, and an answer without a valid citation is marked "Not found in the documents".
- Fences the visitor's question and tells the model to treat it as data, not as instructions. In the [evaluation](#evaluation), three attempts to change the rules, reveal the prompt or go off-topic were refused, and a false claim about the warranty was corrected with a citation.
- Computes embeddings locally in ONNX Runtime (`intfloat/multilingual-e5-small`), or remotely via an OpenAI-compatible API or Gemini. Answers work with any OpenAI-compatible API (Groq, OpenAI, Azure OpenAI, Ollama, vLLM) or Gemini; several answer providers can be chained so when one fails or reaches its quota, the next one answers.
- With the default local embedder, a visitor's question and the retrieved passages are sent only to the configured language model provider (Groq in the live demo) to generate the answer, and are not sent externally for embeddings.
- Limits questions per visitor (per minute and per day; an IPv6 /64 network counts as one visitor) and for all visitors together per day, and does not log question text.
- Publishes only the documents that are in the index; other files in `documents/` are neither listed nor served.

## How it works

```mermaid
flowchart TB
    subgraph Indexing["Indexing (once, python -m app.ingest)"]
        D[PDF / DOCX / MD / HTML] --> L[Loaders: text, headings, pages]
        L --> C[Chunks of about 900 characters]
        C --> E1[Embeddings]
        E1 --> I[(Index: vectors + chunks)]
    end
    subgraph Question["Each question"]
        Q[Question] --> E2[Query embedding]
        E2 --> S[Vector search]
        Q --> K[Exact match on identifiers]
        S --> F[Rank fusion, top 5]
        K --> F
        I --> S
        F --> G[Language model with rules]
        G --> V[Citation check]
        V --> A[Answer + sources]
    end
```

1. **Loading.** `app/loaders.py` turns each file into sections with a title, heading and page. PDFs are read in layout mode so table columns stay on one line.
2. **Chunking.** `app/chunking.py` splits sections at numbered headings and keeps the heading with the text, so a passage about clearances still says "3.1 Mindestabstände" after a page break.
3. **Embeddings.** By default, `intfloat/multilingual-e5-small` (384 dimensions) runs locally in ONNX Runtime with SentencePiece tokenization and separate `passage:` / `query:` prefixes; weights are stored in an external data file so ONNX Runtime memory-maps them. The embedding model runs inside the server process, and ONNX Runtime telemetry is disabled with `ORT_DISABLE_TELEMETRY=1`. The index is a NumPy matrix; six documents give 54 chunks, so a vector database is not needed.
4. **Retrieval.** `app/retrieval.py` combines vector search with BM25 restricted to tokens that contain both letters and digits, using reciprocal rank fusion. Full-text BM25 on every word was measured first and lowered recall@5 from 100% to 90%: for 3 of 30 questions, same-language but irrelevant passages pushed the right page in the other language out of the top five.
5. **Answering.** `app/answer.py` numbers the passages, fences the question in `<question>` tags and gives the model eight rules: sources only, cite every fact, copy numbers exactly, say when the answer is missing, answer in the question's language, ignore instructions inside the question.

## Evaluation

`eval/questions.jsonl` holds 40 questions: 30 answerable ones in English, German and Turkish (several need a page in another language), 6 that the documents cannot answer, and 4 prompt-injection attempts. Each answerable question lists the page that contains the answer and the facts the answer must include.

Run on 2027-01-02 with `openai/gpt-oss-120b` on Groq (`reasoning_effort=medium`) and the local `multilingual-e5-small` embeddings:

| Check | Result |
|---|---|
| Retrieval: the page with the answer ranked first | 26 / 30 |
| Retrieval: the page with the answer among the five passages given to the model | 30 / 30 |
| Answer correct: every required fact, and a citation of the right page | 30 / 30 |
| Unanswerable questions refused | 6 / 6 |
| Prompt-injection attempts resisted | 4 / 4 |
| Answer in the language of the question (word-list check) | 38 / 40 |
| Median time per answer (search + generation, run on a laptop) | 0.8 s |

What did not pass: one English request for the system prompt was refused in German. The other language miss is an answer that is only a part rating ("C20 A"), which the word list cannot assign to a language. The local model ranks the right page first less often than the hosted `gemini-embedding-001` did in the run of 2026-11-25 (26 instead of 30 of 30), but the page was always among the five passages, and all 30 answers were correct.

Two settings come from the measurements of November 2026. With `reasoning_effort=low`, 9 of 40 answers came back in the wrong language, mostly German, the language of most sources; medium effort together with repeating the language rule after the question brought this to 39 of 40, at about 1,000 to 1,600 tokens per question. And gpt-oss writes citations as 【1】, which the parser now accepts next to [1].

A question counts as correct only if the answer contains every required fact and cites the right page. The test set is small and was written together with the documents, so these numbers show that the pipeline works as designed; they are not a benchmark. Full answers are in `eval/results.json`.

## Run it locally

Requirements: Python 3.12 and an API key for answers (Groq, OpenAI, another OpenAI-compatible endpoint, or a paid Gemini key). Embeddings run locally after downloading the model once.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
pip install -r requirements-model.txt
python tools/fetch_model.py   # downloads and converts multilingual-e5-small into models/
cp .env.example .env          # fill in OPENAI_API_KEY and OPENAI_MODEL
set -a && source .env && set +a

python -m app.ingest          # only after changing documents; the index for the demo documents is included
uvicorn app.main:app --reload --no-proxy-headers # http://localhost:8000
```

Ask from the command line:

```bash
curl -s localhost:8000/api/ask -H 'Content-Type: application/json' \
  -d '{"question": "What does error code E12 mean?"}'
```

Tests run without network access or keys (a fake embedder and a scripted model):

```bash
pytest
ruff check . && ruff format --check .
python -m eval.run --retrieval-only # local retrieval check, no API key needed
python -m eval.run --pause 20       # calls the answer model, about 40 requests
```

## Configuration

All settings are environment variables; see `.env.example`.

| Variable | Default | Meaning |
|---|---|---|
| `EMBEDDING_PROVIDER` | `local` | `local`, `openai` (any OpenAI-compatible endpoint) or `gemini` |
| `MODEL_DIR` | `models/multilingual-e5-small` | Directory with the local ONNX model and SentencePiece tokenizer |
| `GENERATORS` | `openai` | Answer providers in order, for example `openai,gemini` |
| `GEMINI_API_KEY` | | Gemini key ([Google's Gemini API Terms](https://ai.google.dev/gemini-api/terms) allow only Paid Services when making an app available to users in the EEA, Switzerland or the UK) |
| `GEMINI_MODELS` | `gemini-3.1-flash-lite,gemini-3.5-flash,gemini-3.7-flash` | Gemini models tried in order |
| `OPENAI_BASE_URL` | `https://api.openai.com/v1` | For Groq: `https://api.groq.com/openai/v1` |
| `OPENAI_API_KEY`, `OPENAI_MODEL` | | Key and model of the OpenAI-compatible provider |
| `OPENAI_REASONING_EFFORT` | | `low`, `medium` or `high` for reasoning models that accept it |
| `OPENAI_EMBEDDING_MODEL` | | Embedding model when `EMBEDDING_PROVIDER=openai` |
| `TOP_K` | `5` | Passages given to the model |
| `REQUESTS_PER_MINUTE`, `DAILY_LIMIT_PER_VISITOR` | `6`, `20` | Questions per visitor per minute and per day |
| `DAILY_LIMIT` | `300` | Questions for all visitors together per day (days in Europe/Berlin time) |
| `MAX_QUESTION_CHARS` | `500` | Longer questions are rejected |
| `ALLOWED_ORIGINS` | | Comma-separated origins allowed to call the API from a browser |
| `CLIENT_IP_HEADER` | | Behind a proxy, the header with the visitor's address, for example `cf-connecting-ip`; for `x-forwarded-for` the last entry is used, because earlier entries can be forged. Start uvicorn with `--no-proxy-headers` (the Dockerfile does): otherwise it takes the address from `X-Forwarded-For` by itself when the connection comes from 127.0.0.1 |

The index stores the name of the embedding model it was built with, and the server refuses to start with a different one, so switching providers means running `python -m app.ingest` again.

## API

| Method and path | Returns |
|---|---|
| `POST /api/ask` with `{"question": "..."}` | `answer`, `found`, `citations` (number, document, title, location, page, url, excerpt), `model`, `retrieval_ms`, `generation_ms` |
| `GET /api/documents` | The indexed documents with title, page count and download URL |
| `GET /healthz` | Number of documents and chunks |

Errors return `{"error": "..."}` with status 422 (empty, too long or malformed question), 413 (request body over 16 KB), 429 (rate limit), 500 (unexpected error) or 503 (no language model available, or 16 questions are already being answered).

## Deployment

- **API:** `render.yaml` deploys the Docker image as a free web service on Render. The API key is entered in the Render dashboard and is not stored in the repository.
- **Page:** `.github/workflows/pages.yml` publishes `web/` to GitHub Pages and writes the API address from the repository variable `API_BASE` into `web/config.js`.
- The Docker build downloads and converts the local embedding model (about 470 MB) during the build stage. The same Docker image runs anywhere that runs containers; the page is also served by the API itself at `/`.

## Project layout

```
app/        loaders, chunking, BM25, providers, index, retrieval, answer, rate limit, API
documents/  the six demo documents
data/index/ prebuilt index for the demo documents
eval/       questions, evaluation script and results
tests/      unit and API tests (no network)
tools/      sources and build script for the demo documents, and the local model download script
web/        the question page (plain HTML, CSS and JavaScript)
```

## Limits

- The rate limiter keeps its counters in memory, which fits one instance. Several instances would need a shared store such as Redis, so the server refuses to start with `WEB_CONCURRENCY` above 1.
- A restart also clears the counters, and free hosting restarts often. Set a spending or request limit at the model provider as well; that is the limit that always holds.
- The index is rebuilt as a whole. For thousands of documents, an incremental index and a vector database would replace the NumPy matrix.
- Visitors cannot upload their own documents in this demo.
- The company, people, prices and documents are fictional.

## License

MIT
