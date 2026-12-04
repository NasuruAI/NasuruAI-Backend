# Built with uv, from uv.lock, so the image installs exactly the versions that
# were tested — transitive dependencies included.
FROM python:3.13-slim

# UV_LINK_MODE=copy: copy into the image rather than symlinking to a build
# cache that will not exist at runtime.
#
# UV_PROJECT_ENVIRONMENT sits outside /app on purpose. docker-compose
# bind-mounts ./backend over /app in development, which would otherwise shadow
# the image's virtualenv with the host's — and a Windows-built venv does not
# run on Linux.
#
# UV_PYTHON_DOWNLOADS=never and UV_PYTHON: the virtualenv is built on this
# image's own Python and nothing else. Without them, a base image whose Python
# does not satisfy requires-python makes uv download one into /root, which the
# non-root runtime user cannot read, and the container dies on start with
# "No module named 'encodings'". With them, the build fails and says why.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3 \
    PATH="/opt/venv/bin:$PATH" \
    PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright

WORKDIR /app

# libpq for psycopg, build tools only while installing. Upgrade first so base
# image packages (e.g. libzstd1) carry the latest Debian security fixes the
# vulnerability scan checks for, not just whatever the base image shipped with.
#
# APT_SNAPSHOT is referenced in the RUN so that bumping its date busts the CI
# build cache (cache-from: type=gha) for this layer: without it a stale cached
# `apt-get upgrade` keeps shipping packages from before a new Debian security
# release, and Trivy fails the build on fixes that are already available (e.g.
# the openssl QUIC DoS fixes in 3.5.10-1~deb13u1). Bump it when that happens.
ARG APT_SNAPSHOT=2026-12-04
RUN echo "apt snapshot: ${APT_SNAPSHOT}" \
    && apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends \
        build-essential libpq-dev curl \
    && rm -rf /var/lib/apt/lists/*

# Dependencies first, application code second: editing a view should not
# invalidate the dependency layer. --locked fails the build if uv.lock is out
# of step with pyproject.toml, rather than quietly resolving something else.
#
# uv is mounted for this step only, never copied in: the running app doesn't
# need it, and a build tool left in the image is attack surface the
# vulnerability scan rightly counts. The base image's pip goes for the same
# reason: the app runs from /opt/venv, which has no pip (hence the full path;
# `python` on PATH is the venv's).
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=from=ghcr.io/astral-sh/uv:0.11.16,source=/uv,target=/bin/uv \
    uv sync --locked --no-dev --no-install-project \
    && apt-get purge -y build-essential && apt-get autoremove -y \
    && /usr/local/bin/python3 -m pip uninstall --yes pip

# Chromium for the WAF-bypass source fetcher (apps/sources/playwright_fetch.py):
# the browser queue renders JS-heavy government sites that block plain HTTP.
# The browser's OS libraries are installed explicitly (Playwright's own
# `--with-deps` references Ubuntu/old-Debian font packages that don't exist on
# this Debian 13 base), then the browser binary goes to PLAYWRIGHT_BROWSERS_PATH
# — a shared path, made world-readable so the non-root runtime user can launch it.
RUN apt-get update && apt-get install -y --no-install-recommends \
        libnss3 libnspr4 libdbus-1-3 libatk1.0-0 libatk-bridge2.0-0 libcups2 \
        libdrm2 libxkbcommon0 libatspi2.0-0 libxcomposite1 libxdamage1 \
        libxfixes3 libxrandr2 libgbm1 libxcb1 libpango-1.0-0 libcairo2 \
        libasound2 fonts-liberation fonts-unifont \
    && playwright install chromium \
    && apt-get clean && rm -rf /var/lib/apt/lists/* \
    && chmod -R a+rX "$PLAYWRIGHT_BROWSERS_PATH"

COPY . .

# Never run as root in a container that accepts uploads.
RUN useradd --create-home --uid 1000 appuser \
    && mkdir -p /app/media /app/staticfiles \
    && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD curl -fsS http://localhost:8000/health/ || exit 1

CMD ["gunicorn", "config.wsgi:application", \
     "--bind", "0.0.0.0:8000", \
     "--workers", "3", \
     "--timeout", "120", \
     "--access-logfile", "-", \
     "--error-logfile", "-"]
