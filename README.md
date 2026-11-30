# Find Offer Fast mobile backend

Python 3.12 / FastAPI, PostgreSQL 17, Redis 7.4. Native Android source is in nekonekii/studycircle-android.

API: https://fof-api.api-api-api.com

## Local development

Start PostgreSQL and Redis, set FOF_DATABASE_URL and FOF_REDIS_URL, then:

```sh
uv sync --frozen
uv run alembic upgrade head
uv run uvicorn app.main:app --reload
FOF_TEST_REDIS_URL=redis://localhost:63799/0 uv run pytest -q
```

Use .env.example for non-secret configuration. Production secrets are in Vault kv/apps/find-offer-fast/env.
The previous backend source is retained under archive/pre-mobile-20261130.

## Deploy

Push main: real PostgreSQL/Redis tests → cached cluster BuildKit build → immutable Harbor digest → GitOps commit → Argo CD rolling update.
CI uses GitHub OIDC and short-lived GitHub App tokens. No SSH private keys are stored in GitHub.
FOF_DEPLOY_ENABLED=true enables automatic image promotion; false builds a verified artifact only.
The chart and new PostgreSQL PVC are managed in anomaly51/general-1-argocd/apps/find-offer-fast.
Google client setup and the complete runbook are in the Android repository docs/DEPLOYMENT.md.
