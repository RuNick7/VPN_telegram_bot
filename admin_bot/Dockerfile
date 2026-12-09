# Built with the repo root as build context (see docker-compose.yml), so both
# admin_bot/ and shared/ are visible to COPY.
FROM python:3.11-slim

# postgresql-client supplies pg_dump, used by the daily database-backup job.
RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql-client \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
COPY shared/ ./shared/
RUN pip install --no-cache-dir -r requirements.txt

# Codex for reply drafts, run as its own account -- see the root Dockerfile.
RUN useradd --system --home-dir /codex --shell /usr/sbin/nologin codex \
    && mkdir -p /codex && chown codex:codex /codex && chmod 700 /codex \
    && CODEX="$(python -c 'import codex_cli_bin; print(codex_cli_bin.bundled_codex_path())')" \
    && chmod 755 "$CODEX" "$(dirname "$CODEX")"/* \
    && ln -s "$CODEX" /usr/local/bin/codex

COPY admin_bot/ ./admin_bot/

WORKDIR /app/admin_bot
CMD ["python", "main.py"]
