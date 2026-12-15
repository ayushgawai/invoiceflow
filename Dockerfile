FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir ".[postgres]"
COPY alembic.ini ./
COPY migrations ./migrations

RUN useradd --create-home app
USER app
EXPOSE 8000
CMD ["uvicorn", "--factory", "invoiceflow.api:create_app", "--host", "0.0.0.0", "--port", "8000"]
