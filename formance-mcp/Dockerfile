FROM python:3.12-slim

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir .

ENV FORNANCE_LEDGER_URL=http://host.docker.internal:3068 \
    MCP_TRANSPORT=streamable-http \
    MCP_HOST=0.0.0.0

# SEC-F10: the MCP server needs no privileged operation at runtime.
RUN adduser --disabled-password --gecos "" --uid 10001 app \
    && chown -R app:app /app

USER app

# MCP streamable-http endpoint: http://<host>:8000/mcp
EXPOSE 8000

CMD ["formance-mcp"]
