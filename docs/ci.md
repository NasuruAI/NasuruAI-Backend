# Backend CI

Every change passes through `.github/workflows/backend-ci.yml` before it can
merge. This page is the runbook: what each gate checks, why it
exists, how to reproduce a failure locally, and how the repository has to be
configured for the gate to actually hold.

## The gate

| Job | What it checks | Why |
|---|---|---|
| `lint` | `uv lock --check`, then every commit hook on every file (ruff lint, ruff format, mypy, lockfile), byte-compiling every module, `actionlint` on the workflows | A stale lock means CI tests different packages from the ones deployed; formatting drift makes review noisy; a syntax error in a file no test imports would otherwise ship |
| `security` | `pip-audit --strict` on every package in `uv.lock`; gitleaks over the full git history | A known-vulnerable dependency or a committed secret never merges. Details in `docs/security.md` |
| `django-checks` | `check --deploy --fail-level WARNING` with production settings; `spectacular --validate --fail-on-warn` | Insecure production settings and API schema drift fail the build instead of reaching the frontend client |
| `migrations` | `makemigrations --check`, every migration applied to an empty pgvector database, `migrate --check` | A model change without its migration, or a migration that cannot apply from scratch |
| `tests` | The full suite on a fresh database, with coverage (floor in `[tool.coverage.report] fail_under`) and naive-datetime warnings as errors | The behaviour, and that it stays covered |
| `tests-shuffled` | The full suite in a shuffled order, seeded from the run id | Tests that pass only because an earlier test left state behind |
| `concurrency` | The `concurrency`-marked race tests, three runs in a row | One green run of a race test proves little |
| `docker` | Builds the image, then: Trivy (fixable HIGH/CRITICAL fail), Python runs as the app user, runs as uid 1000, no `.env`/`.venv`/`.git` inside, no dev dependencies, `check --deploy` inside the image, migrates and answers `/health/` | The artefact that deploys is the one that is checked |
| `ci-passed` | Fails unless every job above succeeded | The single required status check |

Every third-party action is pinned to a full commit SHA with the version in a
comment, and the workflow token is read-only. Dependabot proposes updates to
the pins, the uv lock and the base image weekly; each one is a pull request that
goes through this same gate.

## Commit hooks

Every `git commit` runs ruff (lint and format), mypy and the lockfile check
on what is being committed. A failing check prints what is wrong and the
commit stops; fix it, `git add`, commit again.

- The checks are defined once, in `.pre-commit-config.yaml`, and run with the
  tool versions pinned in `uv.lock`.
- The hook is versioned in `.githooks/pre-commit`, so every clone and fork has
  it. Git runs it once `core.hooksPath` is `.githooks`, which `make install`,
  `make hooks` and the first `python manage.py …` in a checkout all set.
- `git commit --no-verify` skips it locally, and nothing else: the `lint` job
  runs the same config over every file, including on pull requests from
  forks, so the pull request fails instead.
- mypy runs over the whole of `apps/` and `config/` (types cross modules).
  An error that is genuinely a stub limitation gets a narrow
  `# type: ignore[code]` with the reason on the same line; nothing else does.

```bash
make hooks       # turn the hook on (make install does this too)
make precommit   # every hook on every file, as CI runs them
make typecheck   # mypy alone
```

## Reproducing a failure locally

```bash
make infra              # Postgres + Redis
make ci                 # lock, lint, format, deploy check, schema, migrations, tests + coverage
make test-shuffled      # random order; prints the seed
make test-shuffled SEED=123456   # replay the seed from a CI log header ("scenario: order=shuffle seed=...")
make test-concurrency
make audit              # pip-audit + gitleaks, as the security job runs them
make format             # fix formatting and autofixable lint
```

The shuffled order, seed and time zone come from `tests/scenario_plugin.py`,
driven by `TEST_ORDER`, `TEST_SEED` and `TEST_TIME_ZONE`.

Coverage: `uv run pytest --cov` prints the report. The floor only goes up.
When coverage rises comfortably above it, raise `fail_under` in
`pyproject.toml` in the same pull request.

## Nightly

`.github/workflows/backend-nightly.yml` runs at 02:17 UTC: the suite in reverse
and shuffled order, under UTC+14 and UTC−11, and in Africa/Lagos shuffled, plus
the concurrency tests ten times. A failure opens one tracking issue ("Backend
nightly is failing") or comments on it if it is already open. The run summary
has the exact `TEST_ORDER`, `TEST_SEED` and `TEST_TIME_ZONE` to replay it; a
manual run takes a seed as input.

## Repository settings the gate depends on

A workflow cannot enforce itself. Without these settings, a red build can still
be merged. Apply them in **Settings → Rules → Rulesets** (or branch protection)
for `main`:

- Require a pull request before merging, with at least one approval, and
  dismiss stale approvals when new commits are pushed.
- Require status checks to pass: **`ci-passed`**. It depends on every job, so
  adding a job to the gate needs no change to the ruleset.
- Require branches to be up to date before merging (or enable the merge queue;
  the workflow already listens for `merge_group`).
- Block force pushes and deletions.
- Do not allow bypassing the above, including for administrators.
- In **Settings → Actions → General**: allow only actions pinned to a full
  commit SHA, and set the default workflow permissions to read-only.

## Adding to the gate

- A new check goes in as a job with a `timeout-minutes`, and into the `needs`
  list of `ci-passed`, or it is not enforced.
- New actions are pinned by SHA: `gh api repos/OWNER/ACTION/git/ref/tags/vX.Y.Z`.
- Run `actionlint` on workflow changes before pushing; the `lint` job will
  otherwise do it for you.

# Deploy

`.github/workflows/deploy.yml` ships the backend to the EC2 host. It is **not**
part of the merge gate: it runs *after* `Backend CI` finishes successfully on
`main` (`workflow_run`), or on demand (`workflow_dispatch`). So only a commit
that already went green through the gate above is ever built and deployed.

```
push to main ─> Backend CI (the gate) ─> on success ─> Deploy
                                                         ├─ docker buildx build --push  ->  GHCR
                                                         └─ ssh ec2-user@host  ->  deploy.sh
```

## What runs where

| Piece | Where | Notes |
|---|---|---|
| Image | `ghcr.io/nasuruai/nasuruai-backend:<sha>` (+ `:latest`) | Built and pushed by the workflow; the host pulls it |
| `api` | EC2 container | gunicorn; `collectstatic` on start; WhiteNoise serves static |
| `worker` / `relay` / `beat` | EC2 containers | same image, different commands |
| `redis` | EC2 container | broker + cache, `redisdata` volume |
| `caddy` | EC2 container | the only published ports (80/443); TLS via Let's Encrypt; reverse-proxies `api:8000` |
| Postgres | **Neon** (external) | `DATABASE_URL` in `/opt/nasuru/.env`; migrations run each deploy |
| Media | **R2** (external) | `USE_R2=True`; see `push_media_to_r2` |

Deploy assets live in `deploy/`: `compose.prod.yml`, `Caddyfile`, `deploy.sh`
(run on the host), and `env.production.example` (template for the host `.env`).
`deploy.sh` logs in to GHCR, pulls, runs `migrate`, `up -d`, prunes.

## One-time setup

### Repository secrets (Settings → Secrets and variables → Actions)

| Secret | Value |
|---|---|
| `EC2_HOST` | the instance public IP / DNS (e.g. `13.51.85.96`) |
| `EC2_USER` | `ec2-user` |
| `EC2_SSH_KEY` | the full contents of `nasuru_ai.pem` (BEGIN…END, with newlines) |

GHCR needs no secret: the workflow's `GITHUB_TOKEN` (with `packages: write`)
pushes the image, and the same token is handed to the host for the pull.

### DNS and security group

- Point the domain's **A record** at the instance IP.
- Open inbound **80** and **443** to the internet (ACME + HTTPS) and **22** for
  the CI SSH (key-only; tighten to GitHub's Actions IP ranges if you want).

### Host bootstrap (Amazon Linux 2023, once)

```bash
ssh -i backend/nasuru_ai.pem ec2-user@13.51.85.96

sudo dnf update -y
sudo dnf install -y docker
sudo systemctl enable --now docker
sudo usermod -aG docker ec2-user          # then re-login for the group

# Compose v2 plugin (not in the AL2023 docker package):
sudo mkdir -p /usr/libexec/docker/cli-plugins
sudo curl -SL "https://github.com/docker/compose/releases/download/v2.29.7/docker-compose-$(uname -s)-$(uname -m)" \
  -o /usr/libexec/docker/cli-plugins/docker-compose
sudo chmod +x /usr/libexec/docker/cli-plugins/docker-compose

sudo mkdir -p /opt/nasuru && sudo chown ec2-user:ec2-user /opt/nasuru

# Swap: essential on a <=2 GB box. Without it the app set can OOM the host and
# take sshd down with it. 2 GB swapfile, persisted across reboots:
sudo dd if=/dev/zero of=/swapfile bs=1M count=2048
sudo chmod 600 /swapfile && sudo mkswap /swapfile && sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

On a small instance the stack is memory-tuned in `compose.prod.yml` (per-service
`mem_limit`, two gunicorn workers, one recycled Celery child). A container that
exceeds its limit is OOM-killed and restarted by `restart: unless-stopped`,
rather than the whole host going down.

### Host `.env` (once, holds the secrets)

Copy `deploy/env.production.example` to `/opt/nasuru/.env` and fill it in.

- `DATABASE_URL` — the **Neon** URL (same one the app already uses).
- `FIELD_ENCRYPTION_KEY` — **reuse the existing key**, do not regenerate: the
  candidate documents/keys already in Neon are encrypted with it, and a new key
  makes them unreadable. (`DJANGO_SECRET_KEY` can be fresh — `make keys`.)
- `DOMAIN`, `ACME_EMAIL` — for Caddy's certificate.
- `DJANGO_ALLOWED_HOSTS` — include the domain and the IP.
- `USE_R2=True` plus the `R2_*` credentials.

## First release and routine deploys

The `workflow_run` trigger only arms once `deploy.yml` exists on `main`. So:

1. Merge this to `main`.
2. Kick the **first** deploy by hand: Actions → **Deploy** → *Run workflow*.
3. After that, every push to `main` that passes `Backend CI` deploys itself.

Manual deploy (also the rollback path — dispatch an older commit is not
supported via the UI, so to roll back, `ssh` in and
`IMAGE_TAG=<old-sha> docker compose -f compose.prod.yml up -d` from
`/opt/nasuru`).

## Verifying and operating

```bash
ssh -i backend/nasuru_ai.pem ec2-user@13.51.85.96
cd /opt/nasuru
docker compose -f compose.prod.yml ps
docker compose -f compose.prod.yml logs -f api
curl -fsS https://<domain>/health/
```
