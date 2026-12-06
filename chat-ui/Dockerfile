FROM python:3.11-slim
WORKDIR /app

RUN pip install --no-cache-dir fastapi uvicorn httpx websockets
# server.py loads the shared LLM transport AND the shared money formatter as
# plain modules, so the image ships all of them side by side in /app.  The
# build context is the repo root (see docker-compose.yml) — building from
# ./chat-ui alone would omit them, and the server would fail at import.
COPY chat-ui/server.py chat-ui/index.html chat-ui/sandbox.html ./
COPY chat-ui/vendor/ ./vendor/
COPY api/src/services/llm_vault.py ./
COPY api/src/services/egress_policy.py ./
COPY api/src/services/currency.py ./

# SEC-F8 class, and closing the triage inconsistency the register names: this
# image had no USER either, while the other services were marked open and this
# one ignored. server.py needs no privileged operation. /app/data is pre-created
# for the compose volume so a FRESH named volume inherits the runtime user's
# ownership (an existing root-owned volume is the one case to check on upgrade).
RUN mkdir -p /app/data \
    && adduser --disabled-password --gecos "" --uid 10001 app \
    && chown -R app:app /app

USER app

EXPOSE 3000
CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "3000", "--ws-ping-interval", "20", "--ws-ping-timeout", "20"]
