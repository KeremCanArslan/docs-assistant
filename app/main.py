"""HTTP API and static web page.

    uvicorn app.main:app --reload

Questions and answers are not logged or stored; the access log only contains
method, path, status code and duration.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, field_validator
from starlette.datastructures import Headers
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.answer import answer_question
from app.config import Settings
from app.index import Index
from app.providers import Embedder, Generator, ProviderError, build_providers
from app.ratelimit import RateLimiter

log = logging.getLogger("app")

MAX_BODY_BYTES = 16_384  # a question is at most a few hundred characters
# Fewer than the 40 worker threads, so slow providers cannot stop the page and the health check.
MAX_CONCURRENT_QUESTIONS = 16
UNAVAILABLE = "The language model is not available right now. Please try again."

# The page has no inline scripts; the source cards use one inline style attribute (--i).
PAGE_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self'; style-src-attr 'unsafe-inline'; font-src 'self'; "
    "img-src 'self' data:; connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
)


@dataclass
class Services:
    settings: Settings
    index: Index
    embedder: Embedder
    generator: Generator
    limiter: RateLimiter


class AskRequest(BaseModel):
    question: str

    @field_validator("question")
    @classmethod
    def is_encodable(cls, value: str) -> str:
        value.encode("utf-8")  # an unpaired surrogate is valid JSON but not text; the error becomes a 422
        return value


class CitationOut(BaseModel):
    number: int
    document: str
    title: str
    location: str
    page: int | None
    url: str
    excerpt: str


class AskResponse(BaseModel):
    answer: str
    found: bool
    citations: list[CitationOut]
    model: str
    retrieval_ms: int
    generation_ms: int


class BodyLimit:
    """Rejects bodies over the limit by counting bytes, because chunked requests have no Content-Length."""

    def __init__(self, app, limit: int) -> None:
        self.app = app
        self.limit = limit

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        too_large = JSONResponse({"error": "The request is too large."}, status_code=413)
        length = Headers(scope=scope).get("content-length", "")
        if length.isdigit() and int(length) > self.limit:
            await too_large(scope, receive, send)
            return
        body, more = b"", True
        while more:
            message = await receive()
            if message["type"] != "http.request":
                return  # the client is gone
            body += message.get("body", b"")
            more = message.get("more_body", False)
            if len(body) > self.limit:
                await too_large(scope, receive, send)
                return
        replayed = False

        async def replay():
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app(scope, replay, send)


class IndexedDocuments(StaticFiles):
    """Serves only the documents the index was built from, not everything that lies in the folder."""

    async def get_response(self, path: str, scope):
        if path not in scope["app"].state.services.index.published():
            raise StarletteHTTPException(404)
        response = await super().get_response(path, scope)
        if response.headers.get("content-type", "").startswith(("text/html", "image/svg")):
            response.headers["Content-Security-Policy"] = "sandbox"  # no scripts, no access to this site's origin
        return response


def default_services() -> Services:
    if int(os.environ.get("WEB_CONCURRENCY") or 1) > 1:
        raise RuntimeError("The question limits are counted in memory, so run one worker (WEB_CONCURRENCY=1).")
    settings = Settings.from_env()
    index = Index.load(settings.index_dir)
    if index.is_stale(settings.documents_dir):
        log.warning("The index does not match the files in %s. Run: python -m app.ingest", settings.documents_dir)
    embedder, generator = build_providers(settings)
    if embedder.name != index.embedder_name:
        raise RuntimeError(
            f"Index was built with {index.embedder_name}, but the configured embedder is {embedder.name}"
        )
    limiter = RateLimiter(settings.requests_per_minute, settings.daily_limit, settings.daily_limit_per_visitor)
    return Services(settings, index, embedder, generator, limiter)


def client_id(request: Request, header: str) -> str:
    """The visitor's address for the rate limits.

    `header` names the header that the proxy in front of the app sets (CLIENT_IP_HEADER); without one, the
    address of the connection is used. For X-Forwarded-For the last entry counts: the proxy appends it,
    while earlier entries come from the client and can be forged. Some proxies append a second header line
    instead, so all lines are read.
    """
    if header:
        entries = [entry.strip() for entry in ",".join(request.headers.getlist(header)).split(",") if entry.strip()]
        if entries:
            return visitor_key(entries[-1])
    return visitor_key(request.client.host) if request.client else "unknown"


def visitor_key(address: str) -> str:
    """Removes a port and counts an IPv6 /64 network as one visitor: every connection has a whole /64."""
    if address.startswith("["):
        address = address[1:].split("]")[0]
    elif address.count(":") == 1:
        address = address.split(":")[0]
    try:
        ip = ipaddress.ip_address(address.split("%")[0])
    except ValueError:
        return address
    if ip.version == 6:
        return str(ip.ipv4_mapped or ipaddress.ip_network((ip, 64), strict=False))
    return str(ip)


def create_app(services_factory=default_services) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.services = services_factory()
        yield

    app = FastAPI(
        title="Document Q&A assistant",
        description="Answers questions from a company's documents and cites the page it used.",
        version="1.0.0",
        lifespan=lifespan,
        docs_url=None,  # /docs and /redoc load scripts from other hosts; the API is described in the README
        redoc_url=None,
    )
    origins = list(Settings.from_env().allowed_origins)
    if origins:
        app.add_middleware(
            CORSMiddleware, allow_origins=origins, allow_methods=["GET", "POST"], allow_headers=["Content-Type"]
        )

    app.add_middleware(BodyLimit, limit=MAX_BODY_BYTES)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if response.headers.get("content-type", "").startswith("text/html"):
            response.headers.setdefault("Content-Security-Policy", PAGE_POLICY)
        return response

    @app.middleware("http")
    async def access_log(request: Request, call_next):
        started, status = time.perf_counter(), 500  # stays 500 when the request ends in an unhandled exception
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            path = quote(request.url.path, safe="/:@!$&'()*+,;=~")  # control characters stay encoded
            log.info("%s %s %s %dms", request.method, path, status, (time.perf_counter() - started) * 1000)

    def services(request: Request) -> Services:
        return request.app.state.services

    slots = threading.BoundedSemaphore(MAX_CONCURRENT_QUESTIONS)

    async def question_slot():
        if not slots.acquire(blocking=False):
            raise HTTPException(503, UNAVAILABLE)
        try:
            yield
        finally:
            slots.release()

    @app.get("/healthz")
    async def healthz(request: Request) -> dict:
        s = services(request)
        return {"ok": True, "documents": len(s.index.documents), "chunks": len(s.index.chunks)}

    @app.get("/api/documents")
    async def documents(request: Request) -> list[dict]:
        s = services(request)
        pages: dict[str, int] = {}
        titles: dict[str, str] = {}
        for chunk in s.index.chunks:
            titles.setdefault(chunk.doc_id, chunk.title)
            pages[chunk.doc_id] = max(pages.get(chunk.doc_id, 0), chunk.page or 0)
        return [
            {
                "document": name,
                "title": titles.get(name, name),
                "pages": pages.get(name) or None,
                "url": f"/documents/{name}",
            }
            for name in s.index.published()
        ]

    @app.post("/api/ask", response_model=AskResponse, dependencies=[Depends(question_slot)])
    def ask(body: AskRequest, request: Request) -> AskResponse:
        s = services(request)
        question = body.question.strip()
        if not question:
            raise HTTPException(422, "The question is empty.")
        if len(question) > s.settings.max_question_chars:
            raise HTTPException(422, f"The question is longer than {s.settings.max_question_chars} characters.")
        limit = s.limiter.check(client_id(request, s.settings.client_ip_header))
        if limit == "minute":
            raise HTTPException(429, "Too many questions in a minute. Please wait a moment.")
        if limit == "client-day":
            raise HTTPException(
                429, "You have reached your daily question limit for this demo. Please try again tomorrow."
            )
        if limit == "day":
            raise HTTPException(429, "The daily question limit of this demo is reached. Please try again tomorrow.")
        try:
            result = answer_question(question, s.index, s.embedder, s.generator, top_k=s.settings.top_k)
        except ProviderError as exc:
            log.warning("provider error: %s", " ".join(str(exc).split()))
            raise HTTPException(503, UNAVAILABLE) from None
        return AskResponse(
            answer=result.text,
            found=result.found,
            citations=[
                CitationOut(
                    number=c.number,
                    document=c.doc_id,
                    title=c.title,
                    location=c.location,
                    page=c.page,
                    url=f"/documents/{c.doc_id}" + (f"#page={c.page}" if c.page else ""),
                    excerpt=c.excerpt,
                )
                for c in result.citations
            ],
            model=result.model,
            retrieval_ms=result.retrieval_ms,
            generation_ms=result.generation_ms,
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code, headers=exc.headers)

    @app.exception_handler(Exception)
    async def unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"error": "Something went wrong. Please try again."}, status_code=500)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse({"error": 'Send JSON like {"question": "..."}.'}, status_code=422)

    settings = Settings.from_env()
    if settings.documents_dir.is_dir():
        app.mount("/documents", IndexedDocuments(directory=settings.documents_dir), name="documents")
    if settings.web_dir.is_dir():
        app.mount("/", StaticFiles(directory=settings.web_dir, html=True), name="web")
    return app


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
app = create_app()
