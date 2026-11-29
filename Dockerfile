# Multi-arch: amd64 + arm64 wheels come from PyPI.
# On 32-bit ARM (Pi 2, armv7l) there are no PyPI wheels for numpy/pandas,
# so we fall back to piwheels.org — which builds cp311 wheels for
# 32-bit Bookworm. Hence the 3.11 base (NOT 3.12: piwheels has no cp312 builds).
FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    EXPENSE_DATA_DIR=/data \
    PORT=8080

WORKDIR /app

# Runtime certs + Tesseract (deu/eng) for Belege OCR on photos/scanned PDFs.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        libopenblas0 \
        tesseract-ocr \
        tesseract-ocr-deu \
        tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
# --only-binary for the heavy C deps: guarantees we never fall into a
# multi-hour source build on the Pi; piwheels supplies the armv7l wheels.
# PyPI remains primary so amd64/aarch64 builds are unaffected.
RUN pip install --no-cache-dir \
        --extra-index-url https://piwheels.org/simple \
        --only-binary=:all: \
        -r /app/requirements.txt

COPY src /app/src
COPY rules /app/rules

RUN mkdir -p /data/BankStatements /data/uploads /data/backups /data/receipts /data/receipts/uploads \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin expense \
    && chown -R expense:expense /data /app

USER expense
VOLUME ["/data"]
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=3)"

CMD ["uvicorn", "web.main:app", "--host", "0.0.0.0", "--port", "8080"]
