FROM python:3.12-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --create-home --uid 10001 appuser
COPY app ./app
COPY frontend ./frontend
COPY sample_repo ./sample_repo
COPY scripts ./scripts
RUN chown -R appuser:appuser /srv
USER appuser
# Gemini is the configured provider; without GEMINI_API_KEY the app uses
# the labelled local extractive fallback. INDEX_ROOT bounds indexing.
ENV INDEX_ROOT=/srv LLM_PROVIDER=gemini PYTHONUNBUFFERED=1
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3)"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
