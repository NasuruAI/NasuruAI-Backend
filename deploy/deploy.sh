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

# Persist the deployed tag so a later `docker compose` on this host — a reboot,
# or a manual `up` — reuses this exact image instead of resolving the default
# `:latest`, which is not published to GHCR and fails the pull (unauthorized),
# taking the stack down. CI always passes IMAGE_TAG explicitly, so this only
# affects invocations that don't.
if grep -q '^IMAGE_TAG=' .env 2>/dev/null; then
  sed -i "s|^IMAGE_TAG=.*|IMAGE_TAG=${IMAGE_TAG}|" .env
else
  echo "IMAGE_TAG=${IMAGE_TAG}" >> .env
fi

# Make sure the host has swap. A small instance can run out of memory while
# pulling the image or running migrations, which the kernel resolves by killing
# containers — a failed or flapping deploy with no obvious cause. Idempotent
# (skips if swap is already on) and best-effort: being invoked with `|| echo`
# suppresses `set -e` inside, so a host without passwordless sudo never fails
# the deploy over this. Override the size with SWAP_SIZE (default 2G).
ensure_swap() {
  local size="${SWAP_SIZE:-2G}" file=/swapfile
  if [ -n "$(swapon --show --noheadings 2>/dev/null)" ]; then
    echo ">> Swap already active"
    return 0
  fi
  echo ">> No swap active; creating a ${size} swapfile at ${file}"
  sudo fallocate -l "$size" "$file" || sudo dd if=/dev/zero of="$file" bs=1M count=2048
  sudo chmod 600 "$file"
  sudo mkswap "$file"
  sudo swapon "$file"
  if ! grep -q "^${file} " /etc/fstab 2>/dev/null; then
    echo "${file} none swap sw 0 0" | sudo tee -a /etc/fstab >/dev/null
  fi
  echo ">> Swap enabled"
  swapon --show
}
ensure_swap || echo ">> WARNING: could not configure swap; continuing without it"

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

# Remove every image no running container uses, not just dangling ones: the
# previous builds are tagged (ghcr.io/...:<sha>), so `prune -f` alone left them
# behind and they filled the host's small disk (~1.9 GB each) until deploys
# could no longer pull. Running after `up -d`, the live stack's images are in
# use and kept; only the obsolete tags are reclaimed. Rollback re-pulls from GHCR.
echo ">> Pruning obsolete images (all not in use)"
docker image prune -af

echo ">> Logging out of GHCR"
docker logout ghcr.io || true

echo ">> Deployed ${IMAGE_TAG}"
$COMPOSE ps
