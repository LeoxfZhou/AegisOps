FROM python:3.12-slim
RUN pip install --no-cache-dir uv==0.10.12
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev
COPY sandbox ./sandbox
USER 10001
ENTRYPOINT ["/app/.venv/bin/uvicorn", "sandbox.app:app", "--host", "0.0.0.0"]
