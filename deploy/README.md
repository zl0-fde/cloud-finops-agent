# Deploying to one cloud server

The personal edition runs on one small server with Docker Compose: the API
(which also serves the React UI), Postgres, and Caddy for HTTPS and a password.

## What you need

- A Linux server with 2 GB of memory (4 GB if you turn on the local embedding
  and rerank models), Docker and the Compose plugin, ports 80 and 443 open.
- A DNS name pointing at the server.
- A Claude API key, with a monthly limit set in the Claude Console.

## Steps

1. Clone the repository on the server and create `.env` from
   `deploy/public.env.example`. Fill in every value.
2. Make the password hash and put it in `.env` (each `$` written as `$$`):

   ```bash
   docker run --rm caddy:2-alpine caddy hash-password --plaintext 'choose-a-password'
   ```

3. Start:

   ```bash
   docker compose -f compose.yaml -f deploy/compose.public.yaml up --build -d
   ```

4. Check from another machine: `https://<your domain>` asks for the password, and
   `https://<your domain>/healthz` answers `{"status":"ok"}` without one.

5. The daily jobs, in the server's crontab: the memory summary, the quality
   sample for reviewers, and the database backup.

   ```cron
   15 2 * * *  cd /path/to/cloud-finops-agent && docker compose run --rm memory-summary
   30 2 * * *  cd /path/to/cloud-finops-agent && docker compose run --rm backup && docker compose run --rm backup-upload
   45 2 * * *  cd /path/to/cloud-finops-agent && docker compose run --rm quality-sample
   0 3 * * *   cd /path/to/cloud-finops-agent && docker compose run --rm savings-realisation
   15 3 * * *  cd /path/to/cloud-finops-agent && docker compose run --rm retention
   ```

   `retention` applies the retention policy (question text blanked after 180 days,
   tasks and paused conversations deleted after 400, audit kept 7 years; set them to
   your policy with the `FINOPS_*_RETENTION_DAYS` variables) and then checks the
   audit trail's hash chain; it fails if an audit event was changed, deleted or
   inserted. For stronger evidence, store the output of
   `python -m finops_agent.persistence.audit_chain --anchor` somewhere else daily.

   The last one measures what each carried-out proposal actually saved (the first
   full month at least 30 days after the change against the month before it) and
   reports it to admins at `/v1/admin/savings`.

6. Monitoring: `docker compose --profile monitoring up -d` starts Prometheus with
   the alerts of the spec (tool failures above 5 % in 5 minutes, P95 latency of
   simple and multi-step questions, failing model replies, failing requests).
   Open it through an SSH tunnel (`ssh -L 9090:127.0.0.1:9090 server`); it is not
   published. The same profile starts Alertmanager (port 9093, also unpublished):
   pick a receiver in `deploy/monitoring/alertmanager.yml` (webhook or e-mail) and
   put its URL or password in a file under `deploy/monitoring/secrets/`, which git
   ignores. Until then alerts show in its UI but page nobody.

## Releases: run the published image

After the quality gate passes on `main`, `.github/workflows/release.yml` publishes
`ghcr.io/<owner>/cloud-finops-agent:sha-<commit>` (and `:main`; version tags get
`:1.2.3`), with an SBOM and build provenance, signed with cosign. On the server:

```bash
cosign verify ghcr.io/<owner>/cloud-finops-agent:sha-<commit> --certificate-identity-regexp 'https://github.com/<owner>/cloud-finops-agent/' --certificate-oidc-issuer https://token.actions.githubusercontent.com
```

```bash
FINOPS_IMAGE=ghcr.io/<owner>/cloud-finops-agent:sha-<commit> docker compose -f compose.yaml -f deploy/compose.public.yaml -f deploy/compose.release.yaml up -d
```

Roll back by starting the previous tag. Migrations only go forward: take a backup
before an upgrade that adds one, and restore it if you roll back across it. The
package is private until you make it public in the repository's Packages settings
(or log the server in with `docker login ghcr.io`).

## Backups and restore

`backup` writes `backups/finops-<time>.dump` (custom format, checked with
`pg_restore --list` before it counts) and keeps 14 days. `backup-upload` copies
new dumps to `BACKUP_S3_URI` (S3, or S3-compatible storage with
`BACKUP_S3_ENDPOINT`); it never deletes there, so give the bucket a lifecycle rule
for expiry. To restore into the running database:

```bash
docker compose run --rm backup pg_restore --clean --if-exists --no-owner -d "postgresql://finops:<password>@postgres:5432/finops" /backups/<file>
```

## What survives what

| Event | Kept |
|---|---|
| `docker compose restart api`, a new image | Everything: drafts waiting for review, paused follow-ups and memory are in Postgres |
| `docker compose down` | Everything (the `pgdata` volume stays) |
| `docker compose down --volumes` | Nothing |

Demo sign-in tokens are signed by a key kept on the `appdata` volume, so a
restart does not sign anyone out. For real users, set `FINOPS_OIDC_ISSUER` and
`FINOPS_OIDC_CLIENT_ID` (and `FINOPS_DEMO_LOGIN=0`) to sign in through your
organisation's identity provider; register `https://<your domain>/` as the
redirect URI of a public client with PKCE. The Caddy password can then go.

## Not done for you

- The bucket and credentials for offsite backups, and an Alertmanager receiver.
