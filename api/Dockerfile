FROM python:3.11-slim

WORKDIR /app

# Install system dependencies for WeasyPrint + Playwright
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpango-1.0-0 \
    libpangocairo-1.0-0 \
    libgdk-pixbuf-xlib-2.0-0 \
    libffi-dev \
    shared-mime-info \
    libnss3 libnspr4 libatk1.0-0 libatk-bridge2.0-0 libcups2 libdrm2 \
    libdbus-1-3 libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 \
    libxrandr2 libgbm1 libcairo2 libasound2 \
    fonts-liberation fonts-noto-color-emoji \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml .
RUN pip install --no-cache-dir -e ".[dev]" && pip install --no-cache-dir email-validator>=2.1.0
# The browser bundle lives outside $HOME so the non-root runtime user can still
# run the browser suite inside the image.
ENV PLAYWRIGHT_BROWSERS_PATH=/app/.playwright
RUN python -m playwright install chromium --with-deps

COPY . .

# SEC-F8: the server needs no privileged operation at runtime — it reads the
# code, talks to Postgres/MinIO over the network, and writes nothing under
# /app. A process compromise (a deserialisation bug, a crafted document in the
# WeasyPrint path) therefore gets an unprivileged user, not root in the
# container. The entrypoint runs alembic as this same user: migrations need the
# database, not the filesystem.
RUN chmod +x docker-entrypoint.sh \
    && adduser --disabled-password --gecos "" --uid 10001 app \
    && chown -R app:app /app \
    # LLM_CONFIG_PATH (F33) keeps the Settings-saved provider and JEV keys
    # across restarts; the named volume inherits this directory's ownership.
    && mkdir -p /data && chown app:app /data

EXPOSE 8000

USER app
CMD ["./docker-entrypoint.sh"]
