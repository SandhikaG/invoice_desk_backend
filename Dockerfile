# Invoice Desk API: FastAPI + Tesseract OCR
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends tesseract-ocr && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV PORT=8000 \
    OMP_THREAD_LIMIT=1
CMD uvicorn app.main:app --host 0.0.0.0 --port ${PORT}
