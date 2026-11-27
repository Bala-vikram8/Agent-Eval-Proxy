# Built with the repository root as context, so the redaction hook shared with the proxy
# can be copied in: docker compose builds it with context "." and this file.
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY eval/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY eval/eval_engine.py proxy/redact.py ./
RUN useradd --create-home --uid 10001 app
USER app
CMD ["python", "eval_engine.py"]
