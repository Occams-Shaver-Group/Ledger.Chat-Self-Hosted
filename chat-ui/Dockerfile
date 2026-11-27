FROM python:3.11-slim
WORKDIR /app

RUN pip install --no-cache-dir fastapi uvicorn httpx websockets
# server.py loads the shared LLM transport as a plain module, so the image
# ships BOTH files side by side in /app.  The build context is the repo root
# (see docker-compose.yml) — building from ./chat-ui alone would omit it.
COPY chat-ui/server.py chat-ui/index.html ./
COPY api/src/services/llm_vault.py ./
EXPOSE 3000
CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "3000", "--ws-ping-interval", "20", "--ws-ping-timeout", "20"]
