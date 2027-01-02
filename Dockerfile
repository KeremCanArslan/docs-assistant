FROM python:3.12-slim AS model

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /build

COPY requirements-model.txt .
RUN pip install --no-cache-dir --only-binary :all: -r requirements-model.txt

COPY tools/fetch_model.py ./tools/fetch_model.py
RUN MODEL_DIR=/build/models/multilingual-e5-small python tools/fetch_model.py

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 ORT_DISABLE_TELEMETRY=1
WORKDIR /srv

COPY requirements.txt .
RUN pip install --no-cache-dir --only-binary :all: -r requirements.txt

COPY app ./app
COPY documents ./documents
COPY data ./data
COPY web ./web
COPY --from=model /build/models ./models

RUN useradd --system --uid 10001 appuser
USER appuser

EXPOSE 8000
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --no-proxy-headers --no-access-log"]
