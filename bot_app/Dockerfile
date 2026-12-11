FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

RUN pip install --no-cache-dir fastapi uvicorn httpx azure-identity pydantic pymupdf

COPY bot_app /app/bot_app

EXPOSE 8000
CMD ["uvicorn", "bot_app.teams_bot:app", "--host", "0.0.0.0", "--port", "8000"]
