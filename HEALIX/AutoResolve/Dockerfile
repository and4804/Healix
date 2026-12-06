# syntax=docker/dockerfile:1
FROM python:3.12-slim AS build
WORKDIR /src
COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HEALIX_DB=/data/healix.db HEALIX_VECTOR_DIR=/data/chroma FASTEMBED_CACHE_PATH=/data/fastembed
RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin healix && mkdir /data && chown healix /data
COPY --from=build /install /usr/local
WORKDIR /app
COPY autoresolve ./autoresolve
COPY healix ./healix
COPY dashboard ./dashboard
COPY data/kb ./data/kb
USER 10001
EXPOSE 8000
VOLUME /data
HEALTHCHECK --interval=30s --timeout=3s --retries=3 CMD python -c "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz',timeout=2).status==200 else 1)"
CMD ["python", "-m", "healix", "serve", "--host", "0.0.0.0", "--port", "8000"]
