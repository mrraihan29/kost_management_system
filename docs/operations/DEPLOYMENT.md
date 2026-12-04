# EKM Deployment & Operations Runbook (EKM-9)

## 1. Deployment Architecture

```mermaid
flowchart TB
  Owner["Owner / Staff / Tenants (HTTPS)"] --> Proxy["Coolify Reverse Proxy (Traefik TLS)"]
  Uptime["UptimeRobot (5-min /health/)"] --> Proxy

  subgraph VPS["Hostinger VPS (Ubuntu, SSH Key-Only, UFW 22/80/443)"]
    Proxy --> ProdApp["Production App (ekm.web.id, Gunicorn)"]
    Proxy --> StageApp["Staging App (staging.ekm.web.id, Gunicorn)"]
    ProdApp --> ProdDB[("Managed PostgreSQL 17 (Prod)")]
    ProdApp --> ProdMedia["Persistent Volume /app/media (Prod)"]
    StageApp --> StageDB[("Managed PostgreSQL 17 (Staging)")]
    StageApp --> StageMedia["Persistent Volume /app/media (Staging)"]
  end

  GH["GitHub Actions CI (10 gates)"] -->|"SHA-tagged image"| GHCR["GHCR (ghcr.io/mrraihan29/kost_management_system)"]
  GHCR -->|"Manual / SHA deploy"| ProdApp
  GHCR -->|"Manual / SHA deploy"| StageApp

  ProdDB -->|"Daily + pre-migration backup (retention 14)"| B2["Backblaze B2 Private Bucket"]
  ProdMedia -->|"Daily backup (retention 14)"| B2
  B2 -->|"Restore drill"| StageDB

  ProdApp -->|"Errors only (PII off)"| Sentry["Sentry (Free Tier)"]
```

## 2. Coolify Scheduled Tasks (`00:05 Asia/Jakarta` = `5 17 * * *` UTC)

Configure three daily scheduled commands in Coolify (both staging and production) using UTC cron `5 17 * * *`:

1. `python manage.py issue_due_invoices` — issues per-room-cycle invoices due today (`R-012`, `D-010`).
2. `python manage.py mark_late_invoices` — marks overdue unpaid invoices as `TELAT_BAYAR` (`R-024`, `D-010`).
3. `python manage.py apply_retention` — deletes KTP photos >30 days post-checkout and purges tenant/invoice history >5 years post-checkout (`R-006`).

## 3. Restore Drill Procedure (Pre-Release & Quarterly, `R-020`)

1. Verify the latest scheduled backup in Backblaze B2 shows **Success** without `"Success (S3 Warning)"`.
2. Restore the latest PostgreSQL dump into the **staging** PostgreSQL service in Coolify.
3. Redeploy/restart the **staging** app container so `entrypoint.sh` runs `manage.py migrate --noinput`.
4. Run the read-only live smoke test:
   ```sh
   uv run python scripts/smoke_live.py https://staging.ekm.web.id
   ```
5. Log in on a real phone as Owner and one Staff member to verify dashboard, invoices, and media access.

## 4. Rollback Procedure

- **Application regression (code/UI bug):** In Coolify, redeploy the previous known-good GHCR commit-SHA tag. All database migrations are expand-contract compatible with the previous image.
- **Data regression / bad migration:** Stop writes, restore the pre-migration Backblaze B2 database snapshot into PostgreSQL, and redeploy the previous GHCR commit-SHA image.
