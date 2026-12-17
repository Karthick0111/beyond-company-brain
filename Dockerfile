FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 CB_DB_PATH=/data/company_brain.db \
    FASTEMBED_CACHE_PATH=/opt/models HF_HUB_DISABLE_TELEMETRY=1
ARG CB_EMBEDDING_MODEL=BAAI/bge-small-en-v1.5
ENV CB_EMBEDDING_MODEL=${CB_EMBEDDING_MODEL}
ARG CB_RERANK_MODEL=Xenova/ms-marco-MiniLM-L-6-v2
ENV CB_RERANK_MODEL=${CB_RERANK_MODEL}
WORKDIR /srv

COPY pyproject.toml ./
RUN pip install --no-cache-dir "anthropic>=1.0" "fastapi>=0.115" "uvicorn[standard]>=0.30" "pyjwt[crypto]>=2.8" "httpx>=0.27" "pypdf>=5" "python-docx>=1.1" "openpyxl>=3.1" "python-pptx>=1.0" "fastembed>=0.4" "numpy>=1.26" "pydantic>=2.6"
# Bake the embedding and reranking models into the image so nothing is downloaded at runtime.
RUN python -c "import os; from fastembed import TextEmbedding; TextEmbedding(os.environ['CB_EMBEDDING_MODEL']); from fastembed.rerank.cross_encoder import TextCrossEncoder; TextCrossEncoder(os.environ['CB_RERANK_MODEL'])" && chmod -R a+rX /opt/models
COPY app ./app

RUN useradd --create-home --uid 10001 brain && mkdir /data && chown brain /data
USER brain
VOLUME /data
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz')"

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
