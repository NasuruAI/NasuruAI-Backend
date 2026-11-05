#!/usr/bin/env bash
# Runs ON the EC2 host, invoked by CI over SSH from .github/workflows/deploy.yml.
# CI first scps compose.prod.yml, Caddyfile and this script into /opt/nasuru.
#
# Required environment (passed by the SSH command):
#   IMAGE_TAG   the image tag to run (the pushed commit SHA)
#   GHCR_USER   GitHub actor, for `docker login ghcr.io`
#   GHCR_TOKEN  short-lived GITHUB_TOKEN, for the pull
#
# /opt/nasuru/.env must already exist with the real secrets (DATABASE_URL to
# Neon, DJANGO_SECRET_KEY, FIELD_ENCRYPTION_KEY, DOMAIN, ACME_EMAIL, R2_*, ...).

set -euo pipefail

cd /opt/nasuru

: "${IMAGE_TAG:?IMAGE_TAG is required}"
: "${GHCR_USER:?GHCR_USER is required}"
: "${GHCR_TOKEN:?GHCR_TOKEN is required}"

export IMAGE_TAG

COMPOSE="docker compose -f compose.prod.yml"

echo ">> Logging in to GHCR"
echo "$GHCR_TOKEN" | docker login ghcr.io -u "$GHCR_USER" --password-stdin

echo ">> Pulling image ghcr.io/nasuruai/nasuruai-backend:${IMAGE_TAG}"
$COMPOSE pull

echo ">> Stopping the current stack (frees memory and releases port 80)"
$COMPOSE down --remove-orphans

echo ">> Applying database migrations (Neon)"
$COMPOSE run --rm api python manage.py migrate --noinput

echo ">> Starting services"
$COMPOSE up -d --remove-orphans

echo ">> Pruning old images"
docker image prune -f

echo ">> Logging out of GHCR"
docker logout ghcr.io || true

echo ">> Deployed ${IMAGE_TAG}"
$COMPOSE ps
