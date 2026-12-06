FROM python:3.11-slim

WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements and install
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy source code
COPY src/ ./src/

# SEC-F9: uvicorn needs no privileged operation; a tool-call surface that can
# read the ledger must not also own the container.
RUN adduser --disabled-password --gecos "" --uid 10001 app \
    && chown -R app:app /app

USER app

# Expose the MCP Gateway port (must match docker-compose's `${MCP_PORT:-3200}`
# mapping and the SSE URL every document advertises)
EXPOSE 3200

# Run the server
CMD ["uvicorn", "src.server:app", "--host", "0.0.0.0", "--port", "3200", "--log-level", "info"]
