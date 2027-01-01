FROM python:3.12-slim

# Local OCR engine. Java is only needed for the optional [java] extra.
RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr \
    tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Local-only: keep ONNX Runtime telemetry off.
ENV ORT_DISABLE_TELEMETRY=1
ENV HF_HUB_OFFLINE=1 HF_HUB_DISABLE_TELEMETRY=1 HF_HUB_DISABLE_UPDATE_CHECK=1 TRANSFORMERS_OFFLINE=1 DO_NOT_TRACK=1 OTEL_SDK_DISABLED=true

# Install the doc2md package (default extras only: no chromadb, torch or tika).
COPY pyproject.toml README.md LICENSE ./
COPY src/doc2md ./src/doc2md
RUN pip install --no-cache-dir . && useradd --create-home doc2md

USER doc2md

# Converts /input into a separate /output folder; existing outputs are skipped.
# Run with --network none: conversion never needs the network.
ENTRYPOINT ["doc2md"]
CMD ["batch", "/input", "--output", "/output", "--recursive"]
