# Backend security

The security baseline for the backend: what is enforced, where, and what is
still open. Every enforced item is either a CI gate (`.github/workflows/backend-ci.yml`)
or code with a test, so it cannot silently regress.

## Status

| # | Area | Status | Where it is enforced |
|---|---|---|---|
| 1 | Known-vulnerable dependencies | ✅ | `security` job: `pip-audit` on the exported `uv.lock`. Found 60 advisories on first run (Django, DRF, Pillow, cryptography, requests, pytest); all fixed by upgrading, staying on Django 5.2 LTS |
| 2 | Secrets committed to git | ✅ | `security` job: gitleaks over the full history |
| 3 | Static security lint | ✅ | ruff `S` (bandit) rules in the `lint` job; every exception is annotated with its reason |
| 4 | Container image vulnerabilities | ✅ | `docker` job: Trivy, fails on fixable HIGH/CRITICAL in OS packages and Python libraries |
| 5 | Production refuses to boot insecure | ✅ | `config/settings.py`: with `ENVIRONMENT=production`, a missing or default `DJANGO_SECRET_KEY`, missing `FIELD_ENCRYPTION_KEY` or `VAULT_MASTER_KEY`, `DEBUG`, derived vault keys, or a wildcard `ALLOWED_HOSTS` stop startup. Tested |
| 6 | Server-side request forgery (SSRF) | ✅ | `apps/core/netguard.py`: staff-entered source URLs are fetched only over http(s), only to public addresses, with every redirect re-checked and the body size capped. Tested |
| 7 | Admin at a guessable path | ✅ | `ADMIN_URL` setting (default `admin/`); set it per environment |
| 8 | Dependency updates | ✅ | Dependabot weekly (uv, actions, Docker); each update goes through the full gate |
| 9 | API exception disclosure | ✅ | `apps/core/exceptions.py` logs unexpected API failures and returns a generic `internal_error`; regression-tested in `tests/test_api_errors.py` |

## Decisions

- **Stay on Django 5.2 LTS.** 5.2.17 carries every security fix pip-audit
  reports. Moving to 6.x is a feature upgrade, planned on its own.
- **Fixed-host API calls are not wrapped in the SSRF guard.** Greenhouse,
  Lever, Ashby, Adzuna, RDAP, Companies House, FCM, Paystack and Flutterwave
  URLs are constants with an identifier filled in; the identifier can change the
  path, never the host. The guard covers URLs a person types in.
- **DNS rebinding.** The guard resolves the host and checks every address
  before connecting; a hostile DNS server could still answer differently a
  moment later. Closing that fully means pinning the connection to the checked
  address, which is worth doing if fetches ever take user (not staff) input.

## Open

| Item | Why it is open |
|---|---|
| Enable GitHub secret scanning and push protection | Repository setting, not code (Settings → Code security) |
| Branch protection with `ci-passed` required | Repository setting; see `docs/ci.md` |
| CodeQL | Needs GitHub Advanced Security on a private repository |
| Upload content validation review (magic bytes, not just extension) | Next pass: `apps/candidates/uploads.py`, `apps/documents` |
| Penetration test before launch | External |
