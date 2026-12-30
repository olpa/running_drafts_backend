# Running Drafts backend deployment

This directory supplies the host scripts installed at
`/rnotes/RUNNING_DRAFTS_BACKEND`. The application image and deployment Compose
file remain in `/mnt/HC_Volume_103849597/home/olpa/running_drafts_backend/app`.
The source repository is `olpa/running_drafts_backend`; the host operator owns
this deployment.

Build a tagged image from `app/`:

```sh
IMAGE_TAG=0.1.0 make image
```

Each target selects its deployed tag only through `.env.dev` or `.env.prod`.
Before deploying Terms acceptance, set `TERMS_DATE=YYYY-MM-DD` in the same
target env file. Use the date displayed on the Terms page served by that
target's editor. Update the setting and editor page together when publishing
a revision. With the setting empty, the backend cannot record new acceptance
and Accounts without acceptance can only read.

For a normal rollout, build the tag named in the target env file, back up an
existing database, migrate explicitly, and start the target:

```sh
/rnotes/RUNNING_DRAFTS_BACKEND/backup-dev.sh
/rnotes/RUNNING_DRAFTS_BACKEND/migrate-dev.sh
/rnotes/RUNNING_DRAFTS_BACKEND/start-dev.sh
```

Omit the backup only for the first migration of a new, empty target.

Development uses Compose project `running-drafts-backend-dev`, loopback HTTP
port 18081, and `data-dev`. Production uses
`running-drafts-backend-prod`, loopback HTTP port 18082, and `data-prod`.
Both targets bind host `DOWNLOAD_STAGING_HOST_DIRECTORY=/rnotes/tmp` at the
API-only `/staging` path. The API validates that directory at startup and uses
the independent database and staging minimum-free-byte settings from the target
environment. Being below a minimum rejects new ingestion or staging but does
not make readiness fail.

The host runs Caddy through the enabled `caddy.service` systemd unit. The
development DNS records point to the host, and `/etc/caddy/Caddyfile` defines
the public routes.

| Hostname | HTTP upstream |
| --- | --- |
| `drafts-api-dev.handsfree.vc` | `127.0.0.1:18081` |
| `drafts-dev.handsfree.vc` | `127.0.0.1:18083` |

Caddy listens on ports 80 and 443, redirects HTTP to HTTPS, and automatically
obtains and renews the certificates. Production is planned to use the same pattern with
`drafts-api.handsfree.vc` forwarding to `127.0.0.1:18082`. The current Caddy
configuration serves development only.

Runtime logs are available through `journalctl -u caddy`. Caddy also writes
JSON files under `/rnotes/var/log/caddy/`:

- `drafts-api-dev.access.log` records development API requests, including
  their status, duration, and response size.
- `error.log` records Caddy runtime errors. API HTTP statuses are recorded in
  the access log.

The file log configuration strips query strings from request URIs and drops
request and response headers. Each file rolls at 10 MiB and retains up to five
archives for up to seven days. The directory is owned by the Caddy service
account and has mode `0750`.

Keep a copy of the active Caddyfile before changing ingress. Validate changes
with `caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile`, then
apply them with `sudo systemctl reload caddy`. To roll back a later Caddy
configuration change, restore the previous working Caddyfile, validate it, and
reload. Rolling back the initial ingress cutover requires an operator decision:
stop and disable Caddy before relaunching the prior proxy so the two processes
do not compete for ports 80 and 443.

The health endpoints are public. Browser authentication uses direct OIDC with
Google and Apple and server-side Application Sessions. Development and
production use separate provider registrations and credentials.

| Provider | Development callback | Production callback |
| --- | --- | --- |
| Google | `https://drafts-api-dev.handsfree.vc/auth/callback/google` | `https://drafts-api.handsfree.vc/auth/callback/google` |
| Apple | `https://drafts-api-dev.handsfree.vc/auth/callback/apple` | `https://drafts-api.handsfree.vc/auth/callback/apple` |

Keep client secrets in the target `.env.dev` and `.env.prod` files on the host.
For Apple, follow the [browser authentication setup](../README.md#browser-authentication)
and recreate the target backend container after replacing the signed client
secret. Keep the Apple signing key in the operator's secret store. Automatic
renewal is tracked in [product #86](https://github.com/olpa/running_drafts_product/issues/86). `/health/live` reports
process health and `/health/ready` additionally requires the explicitly
migrated SQLite database.

Online fixture control is disabled unless both
`TEST_CONTROL_BOOTSTRAP_CREDENTIAL` and `TEST_CONTROL_DERIVATION_KEY` are set in
the selected target environment. This gate is environment-independent, so
production can enable it deliberately. Treat both as deployment secrets. The
challenge, derived `X-Test-Control` token, and resulting Application Session
cookie must not appear in commands, logs, or retained evidence.

Use `status-dev.sh` or `status-prod.sh` for local readiness, and pass normal
Compose log options to `logs-dev.sh` or `logs-prod.sh`. `backup-dev.sh` and
`backup-prod.sh` use SQLite's online backup API and write outside the live data
directory. Retention is currently manual; do not remove the last known-good
backup.

Restore is deliberately manual because it replaces durable data. Stop only the
selected Compose project, preserve the live database together with any WAL/SHM
files, verify the selected backup with `PRAGMA integrity_check`, copy it to
`data-dev/running-drafts.sqlite3` or `data-prod/running-drafts.sqlite3`, remove
stale WAL/SHM files only after they have been preserved, restore ownership to
numeric UID/GID `1000:1000`, then start the target and check readiness. Never
restore one environment's backup into the other environment.

To roll back, set the prior immutable `IMAGE_TAG` in the target env file and
run its start script. Application rollback is safe only when the prior image
supports the current database migration head.

The expected checks are:

```sh
/rnotes/RUNNING_DRAFTS_BACKEND/status-dev.sh
curl --fail https://drafts-api-dev.handsfree.vc/health/live
curl --fail https://drafts-api-dev.handsfree.vc/health/ready
```

Use `status-prod.sh` for local production readiness. Run the public production
checks once its HTTPS route is configured.

For the deployed Google smoke, use a fresh private browser, sign in through the
target editor, verify the requested editor path is restored and `/api/v1/me`
returns an Account plus `sessionExpiresAt`. Accept the Terms from the profile
if needed and verify `termsAcceptance.termsDate` matches the editor's Terms
page. Create and retrieve a private draft, log out, and verify protected access
returns `401 authentication_required`.
Sign in again and verify the same Account and draft return. Record only target,
timestamp, provider, result, and any safe correlation ID—never credentials,
authorization codes, tokens, cookies, subjects, emails, or raw claims.

## Recurring support checks

The optional `cron-ops` service runs the no-op check daily at 02:00 UTC. A
missed run waits for the next scheduled time. The service uses a separate
image and only mounts the target's support database directory. Add task
modules under `cron-ops/tasks/`. Each module defines `run()` and returns an
iterable of findings. Add the task's schedule to `cron-ops/crontab`; manual
sandbox runs use the same task modules.

Use an isolated local container for implementation verification. Starting,
recreating, or enabling the service in shared development or production
requires explicit operator authorization for that environment. After
authorization, verify shared development before production.

Build the tagged image from the repository root:

```sh
make -C cron-ops image CRON_OPS_IMAGE_TAG=0.1.0
```

The cron-ops start scripts live in `/rnotes/RUNNING_DRAFTS_BACKEND`. In the
target's existing env file, set `CRON_OPS_IMAGE_TAG` to the built tag. Create
`$DATA_DIRECTORY/support` with mode `0700` and ownership for container UID and
GID 1000. From any working directory, start the authorized target:

```sh
/rnotes/RUNNING_DRAFTS_BACKEND/start-cron-ops-dev.sh
# For an authorized production rollout, use start-cron-ops-prod.sh.
```

To verify a manual run and view the logs, use the same deployment helper:

```sh
(
  . /rnotes/RUNNING_DRAFTS_BACKEND/common.sh
  select_target dev
  compose exec -T cron-ops running-drafts support run noop
  compose exec -T cron-ops running-drafts support list
  compose logs cron-ops
)
```

The scheduler and manual runs write the same per-check markers in
`support.sqlite3`. Scheduled execution history is kept in the service logs.
