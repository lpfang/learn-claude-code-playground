# build context: repo root
# Stage 1: teaching site = upstream web + site/overlay + site/patches
FROM --platform=$BUILDPLATFORM node:22-slim AS site
ARG DEBIAN_MIRROR=""
ARG NPM_REGISTRY=""
RUN if [ -n "$DEBIAN_MIRROR" ]; then sed -i "s|http://deb.debian.org|$DEBIAN_MIRROR|g" /etc/apt/sources.list.d/debian.sources; fi \
 && apt-get update && apt-get install -y --no-install-recommends patch \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
COPY upstream ./upstream
COPY site/build.sh ./site/build.sh
COPY site/overlay ./site/overlay
COPY site/patches ./site/patches
RUN if [ -n "$NPM_REGISTRY" ]; then npm config set registry "$NPM_REGISTRY"; fi && sh site/build.sh /out

# Stage 2: api
FROM python:3.12-slim
ARG PIP_INDEX_URL=""
ARG PIP_TRUSTED_HOST=""
WORKDIR /app
COPY api/requirements.txt .
RUN PIP_INDEX_URL="$PIP_INDEX_URL" PIP_TRUSTED_HOST="$PIP_TRUSTED_HOST" pip install --no-cache-dir -r requirements.txt
COPY api/*.py ./
COPY chapters/chapters.yaml /app/chapters.yaml
COPY --from=site /out /app/site
ENV DB_PATH=/data/api.db WEB_DIST=/app/site
EXPOSE 8000
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
