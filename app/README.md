# Running Drafts application backend

This directory is the FastAPI and SQLite application service. It is independent
from the Whisper service in `../inference`.

## Requirements

- Docker with Compose, or Python 3.15 and `uv`
- FFmpeg and FFprobe for the browser WebM/Opus evidence tests
- Explicit configuration; copy `.env.example` to `.env` before using Compose

`APP_ENV` must be `development`, `test`, or `production`. Protected APIs always
use browser Application Sessions. CORS origins are a JSON array and wildcards
are rejected.
The API has no defaults for capacity settings. The checked-in environment
samples explicitly configure the 2 MiB transport-frame bound, Account/process
request rates and bursts, Account/process upload concurrency, and the
two-file staged-download limit. They also configure immutable playback responses
at 1.5 MiB per response, four concurrent responses per Account, and eight per
API process. The `db-admin` process does not require these API-only settings.

`DATABASE_MIN_FREE_BYTES` applies to the filesystem containing
`DATABASE_PATH`. `STAGING_MIN_FREE_BYTES` applies independently to the
filesystem containing the mandatory absolute `DOWNLOAD_STAGING_DIRECTORY`.
The API performs a simple free-space preflight before accepting a new frame or
staging a known-size download. Starting below a minimum keeps the service ready
for reads and deletion. The staging directory must already exist and pass a
create/inspect/remove writability probe at API startup.

## Browser authentication

Browser authentication accepts `PUBLIC_EDITOR_URL`, `GOOGLE_CLIENT_ID`,
`GOOGLE_CLIENT_SECRET`, and optional `GOOGLE_REDIRECT_URI`. Supplying only one
Google credential is a startup error; supplying neither disables Google and
omits it from `GET /api/v1/auth/providers`. Development and production must use
separate Google registrations. Register these exact deployed callbacks:

- development: `https://drafts-api-dev.handsfree.vc/auth/callback/google`
- production: `https://drafts-api.handsfree.vc/auth/callback/google`

For Apple, create a Services ID for each deployment and associate it with a
primary App ID enabled for Sign in with Apple. Register the corresponding HTTPS
return URL in Apple Developer:

- development: `https://drafts-api-dev.handsfree.vc/auth/callback/apple`
- production: `https://drafts-api.handsfree.vc/auth/callback/apple`

Set `APPLE_CLIENT_ID` to the Services ID, `APPLE_REDIRECT_URI` to the registered
return URL, and `APPLE_CLIENT_SECRET` to the signed client secret JWT. Follow
[Apple's client-secret instructions](https://developer.apple.com/documentation/signinwithapplerestapi/creating-a-client-secret)
using the team's Sign in with Apple key. Store the JWT in the deployment secret
store and replace it before expiry. Apple allows a lifetime of up to six months.
Keep the signing key in the operator's secret store. Leave all three settings
empty to disable Apple in local environments.

Both integrations use Authorization Code flow with state and nonce. Google
additionally uses PKCE S256. Apple sends a form POST so its authorization attempt
uses a short-lived Secure, SameSite=None state cookie.
Provider tokens are validated during the callback and never persisted. A
successful callback creates an opaque 14-day Application Session in the SQLite
database and sends only its random identifier as a host-only, HttpOnly,
SameSite=Lax cookie. The production cookie is Secure. Unsafe authenticated
requests require an exact configured `Origin` and browser API calls must include
credentials.

The browser contract is:

- `GET /api/v1/auth/providers`
- `GET /auth/login/{provider}?return_to=/projects`
- `GET /auth/callback/google`
- `POST /auth/callback/apple`
- `POST /auth/logout`
- `GET /api/v1/me`

Set `TERMS_DATE` to the publication date of the Terms shown in the editor
(`YYYY-MM-DD`). Both providers accept optional `acceptedTerms=true` when the
signup checkbox is checked. Existing Accounts accept explicitly with
`PUT /api/v1/me/terms-acceptance` and `{"acceptedTerms":true}`.
`GET /api/v1/me` reports `termsAcceptance` as `null` or an object containing
`termsDate` and `acceptedAt`. Protected writes return
`403 terms_acceptance_required` until the Account accepts. Reads, sign-in,
and logout remain available. If `TERMS_DATE` is unset, new acceptance
cannot be recorded. Set it before rolling out the editor acceptance flow.

For a local HTTP editor, set `SESSION_COOKIE_SECURE=false`; production rejects
that setting. Run a manual live-provider smoke only against a deployed target:
open a fresh private browser, start sign-in with each enabled provider, complete consent, confirm the
browser returns to the requested editor path, verify `/api/v1/me` reports the
Account and authoritative expiry, accept Terms from the profile if still needed,
create private content, then log out and
confirm protected requests return `401 authentication_required`. Repeat login
and confirm it resolves the same Account. For Apple, use a test Apple Account
that has never authorized that Services ID to verify the first sign-in and
choose Hide My Email to verify the relay address. Check that the name is still
shown on return. Repeat the smoke on development and production. Do not record tokens, cookies, codes,
claims, credentials, or provider response bodies as evidence.

## Stripe billing

Configure `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`, `STRIPE_PRO_PRICE_ID`,
`STRIPE_PORTAL_CONFIGURATION_ID`, and `PAID_TERMS_VERSION` together. Point the
Stripe Checkout Terms of Service setting at the paid terms. Set
`PAID_TERMS_VERSION` to the identifier for that published version. When the
billing settings are absent, the capability endpoint reports billing disabled.
Use a runtime Stripe key with permission to create Customers and Checkout or
Portal sessions, read the billing records used for reconciliation, and cancel
subscriptions after a confirmed full refund when necessary.

- `GET /api/v1/me/billing` reports Checkout and subscription-management
  capabilities, payment status, and scheduled cancellation.
- `POST /api/v1/me/billing/checkout` and `POST /api/v1/me/billing/portal`
  require an Application Session and return the hosted Stripe URL. Configure
  Stripe’s one-subscription protection for the offer.
- `POST /api/v1/billing/stripe/webhook` accepts signed Stripe notifications.
  The product Terraform module declares the event subscriptions.
- `running-drafts reconcile-billing` checks due Accounts and applies expiry
  using the same domain rules. It needs the API environment and access to the
  application database. Periodic execution is tracked in
  [backend #52](https://github.com/olpa/running_drafts_backend/issues/52).

## Manual support checks in a sandbox

Run these commands from `app/` in the backend checkout used by the local
sandbox. The sandbox manager initializes the support database and reports its
path as `supportDatabasePath` in the create and inspect output.

```sh
export SUPPORT_DATABASE_PATH=/path/from/supportDatabasePath
uv run running-drafts support run noop
sqlite3 -readonly -header -column "$SUPPORT_DATABASE_PATH" 'SELECT * FROM latest_runs;'
uv run running-drafts support list
uv run running-drafts support list --status all
uv run running-drafts support close 1 --comment "Reviewed"
uv run running-drafts support reopen 1
```

Listing defaults to open tickets. Use an ID returned by `list` for `close` or
`reopen`. Both preserve the operator comment unless `--comment` is supplied.
The no-op task lives in `cron-ops/tasks/noop.py`. It records a successful run
and produces zero tickets. Stopping the sandbox removes its support database.

## Online fixture control

The optional test-control API is available in any environment only when both
`TEST_CONTROL_BOOTSTRAP_CREDENTIAL` and `TEST_CONTROL_DERIVATION_KEY` are
nonempty. With either absent, its routes are not registered. Enabling it in a
deployed environment is an explicit operator decision.

A trusted provisioning client authenticates to
`GET /api/v1/test-control/challenge` with the bootstrap Bearer credential. It
validates `hmac-sha256` and context `running-drafts:test-control:v1:`, then
derives an instance token from the UTF-8 derivation key and decoded challenge.
It sends that token as `X-Test-Control` to synchronous
`POST /api/v1/test-control/reset` and `POST /api/v1/test-control/create` calls.
The challenge and derived token change after every API-process restart.

Reset transactionally deletes only the fixed fixture Account and its cascaded
state. Create restores its canonical identity and sets the normal
`running_drafts_session` HttpOnly cookie. Neither endpoint is an alternate
authentication mechanism for application resources. The product sandbox
manager owns the exchange for local E2E sandboxes; pytest reads only its
protected ready-to-send headers file. The product integration sequence and
consumer responsibilities are recorded in the
[test-control E2E handover](../docs/test-control-e2e-handover.md).

## Docker Compose workflow

Database migration and API startup are intentionally separate:

```bash
cp .env.example .env
docker compose run --rm --build db-admin migrate
docker compose up --build api
```

The first command builds the current `db-admin` image before applying migrations;
this avoids reusing an image produced from older source or lockfile contents.

Neither `docker compose up` nor API startup creates, migrates, or seeds the
database. Compose stores SQLite in the named `application-data` volume and
stages downloads in the separate `download-staging` volume. The API
container remains alive when the database is unavailable or at the wrong schema
version, but its health check remains unhealthy because `/health/ready` returns
503.

## Local workflow

Export the values shown in `.env.example`, set `DATABASE_PATH` to a named file,
and run the same explicit sequence:

```bash
uv sync --frozen
uv run running-drafts migrate
uv run running-drafts serve
```

The API listens on port 8000 by default. Development and test expose `/docs`
and `/openapi.json`; production disables both. `/health/live` never touches the
database. `/health/ready` opens the database without creating it, runs a query,
checks WAL mode, and requires the exact application migration head.

## Plans, allowances, and local administration

Every Account starts on the source-controlled Free Plan. The API reports the
effective Plan, aggregate active grants, usage, warning threshold, and hard
limit through `GET /api/v1/me/usage`. A newly accepted frame and its Account
storage counter commit in one SQLite transaction. Exact frame retries remain
uncharged and successful at a hard boundary.

The one-shot `db-admin` container exposes `account-find`, operator Allowance
Grant create/patch/remove, Downgrade Grant patch/remove, and Account
suspend/reinstate commands. Mutations require an explicit Account UUID and
reason and emit a structured success event. Suspension deletes existing
Application Sessions without deleting Account data.

Use `account-find --email person@example.com` for an exact case-insensitive
email match, or `account-find --name 'fixture*'` for a case-insensitive display
name search. Quote name patterns so the shell leaves wildcards intact. The
default output is one tab-separated UUID and email per match. Use `--json`
for provider identity, status, Plan, and billing details.

### Operator billing recovery

Use these commands with an explicit `--account-id UUID`. Add `--help` to a
command for its inputs.

| Command | Effect |
| --- | --- |
| `billing-inspect` | Prints the saved Plan, billing account, and Checkout attempts. Check service logs for webhook failures. |
| `billing-link --customer-id cus_… --subscription-id sub_… --reason …` | Saves or replaces the Stripe link using the configured Pro Price. The current Plan stays in place. |
| `billing-unlink --reason …` | Detaches the local Stripe link. The current Plan and Stripe renewal schedule stay in place. |
| `billing-set-plan --plan pro\|free --reason …` | Sets the Plan for an unlinked Account. Pro-to-Free uses the usual Downgrade Grant. |
| `billing-reconcile` | Checks the saved subscription in Stripe and applies the webhook transition rules. |

Link repair requires `STRIPE_PRO_PRICE_ID`. Copy the Customer and Subscription
IDs from Stripe after confirming the payment belongs to the intended Account.
Run Reconcile separately after repairing the link. It reports `no_stripe_link`
when the Account has no link and exits nonzero with an explanation if Stripe
fails or the record cannot be verified.

Only Reconcile needs the Stripe credential. To pass an exported key to the
one-shot container, run
`docker compose run --rm -e STRIPE_SECRET_KEY db-admin billing-reconcile --account-id UUID`.

## Unfinished Audio Assets

An unsealed Audio Asset is durable unfinished audio, not proof that browser
Capture is still active. Browser disappearance, inactivity, Project reads, and
elapsed time never seal it automatically. Accepted frames remain accounted and
available through immutable playback snapshots; exact-original download stays
sealed-only.

Audio Asset summaries expose required `createdAt`, `updatedAt`, `isSealed`, and
nullable `sealReason`. A new accepted frame and first-time seal advance the
asset's `updatedAt`; idempotent retries do not. Project detail also includes
`serverTime` as response metadata so clients can compare server-authored
activity evidence without relying on the browser clock.

`GET /api/v1/audio-assets/{audio_asset_id}` returns the current committed
summary as `audioAsset` and a post-read `serverTime` for **Check again**. It
requires an Application Session for the owning Account and returns the same
`404` for missing and foreign assets. Every response carries
`Cache-Control: no-store`.

`POST /api/v1/audio-assets/{audio_asset_id}/confirm-ended` accepts a required
`frameCount`. It atomically seals a matching open asset as `user_resolved`. If a
new frame committed after the represented state, the command leaves the asset
open and returns `409 audio_asset_changed` with `currentFrameCount`. Incompatible
commands against a sealed asset return terminal `409 audio_asset_sealed` with
the authoritative `sealReason`. Expected frame count is optimistic concurrency,
not an inactivity policy; the API has no leases, heartbeats, or automatic
resolution.

## Incremental playback

Each accepted browser WebM/Opus frame updates a transactional playback index.
The original compressed Opus packets remain in `transport_frames`; playback
does not re-encode them or materialize a complete snapshot or temporary file.
Authenticated clients resolve the current immutable URL with
`GET /api/v1/audio-assets/{audio_asset_id}/playback/latest`, then use single
HTTP byte ranges against
`/api/v1/audio-assets/{audio_asset_id}/playback/snapshots/{frame_count}`.
Snapshots have stable bytes, lengths, and strong ETags. `HEAD` returns metadata
without generating media. The latest redirect is not cacheable; immutable
snapshots are private and cacheable for one year.

The server caps each response with `MAX_PLAYBACK_RESPONSE_BYTES`. A large
resource requested without `Range` is rejected, while open-ended and oversized
start-based ranges return at most that many bytes with `206 Partial Content`.
Suffix ranges larger than the cap, multiple ranges, and unsatisfiable ranges are
rejected. `MAX_ACCOUNT_CONCURRENT_PLAYBACK_RESPONSES` and
`MAX_PROCESS_CONCURRENT_PLAYBACK_RESPONSES` independently bound active bodies.

## Project deletion

`DELETE /api/v1/projects/{project_id}` returns `204` after the Project, its
Sections, Audio Assets, accepted frames, playback indexes, and creation keys
are deleted and the Account's committed storage usage is released in a single
transaction. Missing and foreign Projects, including a retry after a lost
success response, return `404`. Deleted creation keys can be used again.

Frame uploads, seals, and deletion are serialized by SQLite write transaction
order. A download that established its read snapshot before deletion committed
may finish. New requests for deleted resources return `404`.

Deletion removes the live logical data. Backups and freed SQLite pages follow
the normal backup and database maintenance lifecycle.

## Database space maintenance

New databases use SQLite incremental auto-vacuum. Deleted pages remain reusable
immediately; returning them to the host filesystem is an explicit bounded
maintenance operation:

```bash
uv run running-drafts incremental-vacuum --pages 1000
```

Run small batches periodically or after substantial deletion. Each batch is a
write operation and may briefly wait for or delay another writer. In WAL mode,
the physical database file is truncated when the vacuum changes are checkpointed.

## Tests

```bash
uv run pytest
```

The suite uses named temporary SQLite files and the real connection, migration,
test-control, authentication, and readiness paths. Container smoke verification also
requires access to the Docker daemon.

Run the opt-in image build, named-volume, migration, test-control, health, and restart
smoke test with:

```bash
RUN_CONTAINER_TESTS=1 uv run pytest -m container
```

## Host deployment

The host deployment uses a locally built, explicitly tagged image and separate
development and production SQLite directories under
`/rnotes/RUNNING_DRAFTS_BACKEND`. Build a release from this directory with:

```bash
IMAGE_TAG=0.1.0 make image
```

The deployment Compose file publishes plain HTTP on loopback only. Caddy
provides public HTTPS and manages certificates for development. Production
will use the same setup when its public route is added. See the
[deployment runbook](deployment/README.md) for ingress, ports, migration,
startup, backup, and rollback.

The real-browser ordered WebM assembly evidence and deterministic empty-audio
fixture are documented in [`../docs/webm-assembly-evidence.md`](../docs/webm-assembly-evidence.md).
