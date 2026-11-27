# Seed Chain MCP server over Streamable HTTP at http://<host>:8000/mcp
#
#   docker build -t seed-chain .
#   docker run --rm -p 8000:8000 -e SEED_PROVIDER=mock seed-chain
#
# Model credentials (SEED_API_KEY, SEED_BASE_URL, SEED_MODEL, ...) are runtime env vars only;
# never bake them into the image. Job history lives in SQLite at /data/seed_chain.db; to keep it
# across restarts mount a writable volume there (e.g. -v seed-chain-data:/data). No VOLUME
# instruction on purpose: some platforms reject it.
FROM python:3.12.16-slim-trixie@sha256:191083cdf6c7bda8c76158983163ead5d5cf7b77cf3033e805bb0f5296f51b4b

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN useradd --uid 10001 --user-group --no-create-home --shell /usr/sbin/nologin seed \
    && mkdir /data \
    && chown 10001:10001 /data

WORKDIR /app

COPY requirements.lock ./
RUN pip install -r requirements.lock

# Not a wheel install: seed_chain/prompts.py loads prompts from <seed_chain>/../prompts/runtime.
COPY seed_chain/ ./seed_chain/
COPY prompts/ ./prompts/

ENV PYTHONPATH=/app \
    SEED_DB_PATH=/data/seed_chain.db \
    SEED_HOST=0.0.0.0 \
    SEED_TRANSPORT=streamable-http \
    PORT=8000

EXPOSE 8000
USER 10001:10001
# Exec form: python is PID 1 and receives SIGTERM directly (uvicorn shuts down gracefully).
# seed_chain.entrypoint starts the server unchanged as 10001. Only if the platform starts the
# container as root (Railway: RAILWAY_RUN_UID=0, because its volumes are root-owned) does it first
# give /data to 10001:10001 and drop root for good before the server starts.
CMD ["python", "-m", "seed_chain.entrypoint"]
