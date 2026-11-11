# Runs one lesson's code.py unmodified. Course code is bind-mounted
# read-only at /course; each session gets its own writable /workspace.
FROM python:3.12-slim
# Optional mirrors (empty = upstream defaults). Set in .env on servers in China.
ARG DEBIAN_MIRROR=""
ARG PIP_INDEX_URL=""
ARG PIP_TRUSTED_HOST=""
RUN if [ -n "$DEBIAN_MIRROR" ]; then sed -i "s|http://deb.debian.org|$DEBIAN_MIRROR|g" /etc/apt/sources.list.d/debian.sources; fi \
 && apt-get update && apt-get install -y --no-install-recommends git procps \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /tmp/requirements.txt
# pytest: sandboxes have no internet, so agents cannot pip install it themselves
RUN PIP_INDEX_URL="$PIP_INDEX_URL" PIP_TRUSTED_HOST="$PIP_TRUSTED_HOST" pip install --no-cache-dir -r /tmp/requirements.txt pytest
RUN useradd -m -u 1000 learner && mkdir -p /workspace && chown learner /workspace
COPY entrypoint.sh /usr/local/bin/lcc-run
RUN chmod +x /usr/local/bin/lcc-run
USER learner
WORKDIR /workspace
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
ENTRYPOINT ["lcc-run"]
