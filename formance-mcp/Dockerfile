FROM python:3.12-slim

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir .

# M15: loopback is the safe default. The streamable-http transport exposes
# ledger mutation tools, so a deployment that must publish it sets
# MCP_HOST=0.0.0.0 AND MCP_AUTH_TOKEN — the server refuses a non-loopback
# bind without a token. Compose (or `docker run -e`) overrides these for a
# networked deployment.
ENV FORNANCE_LEDGER_URL=http://host.docker.internal:3068 \
    MCP_TRANSPORT=streamable-http \
    MCP_HOST=127.0.0.1

# SEC-F10: the MCP server needs no privileged operation at runtime.
RUN adduser --disabled-password --gecos "" --uid 10001 app \
    && chown -R app:app /app

USER app

# MCP streamable-http endpoint: http://<host>:8000/mcp (loopback inside the
# container by default; override MCP_HOST and set MCP_AUTH_TOKEN to publish).
EXPOSE 8000

CMD ["formance-mcp"]
