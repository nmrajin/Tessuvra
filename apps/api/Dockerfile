FROM python:3.12-slim-bookworm
RUN pip install --no-cache-dir uv==0.13.5
WORKDIR /app
COPY apps/api/pyproject.toml apps/api/uv.lock ./
RUN uv sync --frozen --no-dev
COPY apps/api/ ./
RUN useradd --create-home --uid 10001 erp && mkdir -p /app/staticfiles && chown -R erp:erp /app
USER erp
EXPOSE 8000
CMD ["uv", "run", "--no-dev", "gunicorn", "erp.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "2", "--access-logfile", "-"]
