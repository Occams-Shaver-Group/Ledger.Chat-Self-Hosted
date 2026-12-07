#!/bin/sh
# Apply migrations before serving — the API has no create_all and the
# schema is not created on boot (review finding 15).
set -e
if [ -f /app/alembic.ini ]; then
  alembic upgrade head
fi
exec uvicorn src.index:app --host 0.0.0.0 --port 8000 \
  --ws-ping-interval 20 --ws-ping-timeout 20 \
  --ws-max-size "${WS_MAX_FRAME_BYTES:-1048576}"
