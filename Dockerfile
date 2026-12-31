FROM python:3.12-slim

# Install system dependencies for PDF processing and OCR
RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr \
    tesseract-ocr-eng \
    poppler-utils \
    libmagic1 \
    default-jre-headless \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Local-only: keep ONNX Runtime telemetry off.
ENV ORT_DISABLE_TELEMETRY=1

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY batch_convert.py pdf_to_markdown.py rag_module.py ./

# Default: run batch converter
ENTRYPOINT ["python", "batch_convert.py"]
CMD ["/input", "--output", "/output", "--recursive"]
