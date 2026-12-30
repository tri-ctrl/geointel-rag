# GeoIntel AI

Government-first UAE flood evidence research. Local development only. This starter does not predict flooding.

For an existing installation, follow the [manual test guide](docs/MANUAL-TESTING.md) to start the app, sign in and check each screen with expected results. The guide separates local tests from billable OpenAI requests.

## Start

Use Docker Compose with BuildKit and Python 3. Run from the project root. The setup script creates a private `.env` from the example on a fresh checkout. It generates only missing or blank local passwords. Preserve the original PostgreSQL password and any existing local Compose overrides. Keep `.env` private. Never paste its contents or expanded Compose configuration into logs.

```sh
python3 tools/setup_identity.py
docker compose config --quiet
docker compose build db api
docker compose up -d --wait
docker compose port api 8000
```

Open the reported address over HTTP using **127.0.0.1**. The default app port is 8000 and the local Keycloak port is 8180. Set `API_PORT` and `KEYCLOAK_PORT` before the first start. The realm import stores the exact browser origin and the database stores the exact issuer. Changing ports later requires coordinated updates in Keycloak and PostgreSQL. PostgreSQL, Redis and the private S3 service have no published ports.

For an existing database, take a private backup before upgrading. The one-shot `migrate` service runs Alembic before Keycloak and the API. The original schema is revision `001_baseline`. Revision `002_identity` preserves legacy rows in Development / Main and binds only the two known analysts to the imported local realm. Revision `003_ingestion` adds job records and measured query usage. Revision `004_hybrid` indexes existing text for full-text search and adds optional verified chart rows. Revision `005_stations` enables PostGIS and creates private station tables. Revision `006_rainfall` adds private UAE.Stat observations. Build both images before upgrading. Preserve the database, broker and object volumes. See [identity verification and recovery](docs/verification/GEO-003-IDENTITY.md).

On networks with an approved private CA, the Dockerfile accepts an optional BuildKit secret named `pip_ca` containing a PEM trust bundle. Runtime TLS may also need a read-only CA bundle mounted via a local Compose override and `SSL_CERT_FILE` on both `api` and `worker`. Keep TLS verification on.

## Local operations

Run `python3 -m tools.monitor` for service health, worker response, overdue work, recent HTTP status counts, latency and pool pressure. The Compose API probe uses `GET /health/ready` to check PostgreSQL row security and the Redis quota store. The API runs as UID 65534. Private host-side test mounts may require the user option shown under [Verification](#verification).

The API defaults to eight database connections per process. Each account in each tenant can submit 20 research queries and five indexing requests per 60-second window. Uploads and manual retries share the indexing allowance across workspaces. Local limits return HTTP 429 with a retry interval. OpenAI billing and rate limits apply separately. Change `API_POOL_SIZE`, `QUERIES_PER_MINUTE` or `INGESTIONS_PER_MINUTE` in the private environment and recreate the API with existing Compose overrides to change these defaults.

Before an upgrade, pause writes and run `python3 -m tools.recovery backup` with the stack running. Protect the owner-only `.backups/` directory as sensitive, **unencrypted** application and identity data. Keep the printed manifest digest separately. Run the printed rehearsal command to test the backup on disposable, isolated storage. See the [operations runbook and measured results](docs/verification/GEO-008-OPERATIONS.md) for recovery scope, prerequisites, load checks and limitations.

## Development sessions

Choose **Sign in** and use the Keycloak account for the desired workspace. On macOS, run `swift tools/analyst_login.swift` from the repository root and choose the username in the local dialog. Paste the password only on the configured Keycloak sign-in page. The helper targets this Mac's clipboard and clears the item after 60 seconds if unchanged. Other local applications can still read clipboard content. The helper only handles generated development passwords in the owner-only `.env`. Use separate browser profiles for concurrent sessions.

| Username | Password setting | Available tenant / workspace |
| --- | --- | --- |
| `analyst-a` | `ANALYST_A_PASSWORD` | Development / Main and Development / Review |
| `analyst-b` | `ANALYST_B_PASSWORD` | Development / Main and Secondary / Main |

Choose a workspace, then **Query history → Refresh history**. Queries and documents are private to each analyst within each workspace. Switching workspaces clears the current view and cancels pending requests. Sign out before sharing a browser. Reloading the page requires clicking **Sign in** again and can reuse the Keycloak session.

Keycloak imports the realm on first use. Editing password settings in `.env` does not rotate accounts on an existing volume. The old development token CLI is retired. See [security and membership administration](docs/SECURITY.md) for access provisioning, boundaries and deployment requirements.

## Station map

Sign in and choose **Research workspace → Globe**. Drag the Earth to rotate it. Use the mouse wheel, pinch or **+** and **−** to zoom. Choose **Globe** again to return to the world view or **Full extent** to fit the selected station layer when it has an extent.

[NASA Blue Marble](https://science.nasa.gov/earth/earth-observatory/blue-marble-next-generation/base-topography-bathymetry/) is optional, static reference imagery. Opening either view with the checkbox selected lets the API request tiles from NASA GIBS. Tile addresses reveal the area being viewed. Clear the checkbox before opening the station map to work locally. If a request fails, use **Retry imagery**. The highest native tile level is 8. Zooming closer enlarges the pixels. Station dates and flood evidence are independent of the imagery.

Sign in as `analyst-a` in **Development / Main**. In **Research workspace**, choose **NOAA · April 2024** and **Open station map**. Select a point or use the station buttons to identify it. The five sites show weather report availability in UTC. No rainfall amounts or flood extents are attached. Other workspaces and `analyst-b` have no station import.

Station results refresh after panning or zooming. To change dates, choose the period and select **Search this area**. **Full extent** restores the layer bounds and dates. **Clear map** releases the WebGL view. Filters do not change research queries. A fresh installation requires the reviewed files and [operator publication](docs/verification/GEO-006-NOAA.md#operator-commands). Starting Compose alone does not download or publish sources.

The [FGIC station layer](https://nsdi.fgic.gov.ae/publishing/rest/services/Environment/Atlas_Environment_EN/MapServer/50) advertises 2015-01-01 through 2021-12-01. Only metadata has been verified. It returns `INSUFFICIENT_DATA` without an authorized import. The [FGIC terms](https://atlas.fgic.gov.ae/uaeatlas/TermsAndConditions?lang=en) require written permission to compile a database. See the [GEO-006 verification and import procedure](docs/verification/GEO-006-STATIONS.md).

**Government sources → Source registry** lists [four UAE open datasets and the independent NOAA inventory](docs/DATA_SOURCES.md#open-government-alternatives). UAE.Stat provides April 2024 station rainfall without coordinates. No official match to NOAA site IDs was established. The [FGIC contact checklist and email draft](docs/FGIC-CONTACT-TODO.md) are deferred for the owner.

## Rainfall comparisons

Sign in as `analyst-a` in **Development / Main**. Select **Evidence analytics** and choose rainfall or rainy days. Choose a calendar month or year for each station. **Compare observations** calculates A minus B. To compare periods at one station, choose it twice and set different dates. **Download report (JSON)** preserves the observations, CSV rows, calculation, publisher, source URL, license and checksum.

The initial selection compares Dubai Airport with Abu Dhabi Airport in April 2024. Missing observations return `INSUFFICIENT_DATA`. No provider key, PDF index or map layer is required. The other local scopes have no published rainfall data. Comparisons do not enter query history.

On a fresh setup, place the [reviewed UAE.Stat CSV](docs/verification/GEO-007-RAINFALL.md#reviewed-government-source) under `data/raw/open/<sha256>.csv`. After migration, verify the snapshot and publish to the intended membership. Repeating publication checks the existing rows.

```sh
docker compose run --rm --no-deps -T -v "$PWD/data/raw/open:/srv/data/raw/open:ro" -v "$PWD/tools:/srv/tools:ro" migrate python -m tools.uaestat
docker compose run --rm --no-deps -T -v "$PWD/data/raw/open:/srv/data/raw/open:ro" -v "$PWD/tools:/srv/tools:ro" migrate python -m tools.uaestat --publish analyst-a development main
```

## Official report and provider

Review the [FCSC website conditions](https://fcsc.gov.ae/terms-and-conditions/) and the [publisher's download listing](https://fcsc.gov.ae/media-center-publication/). See [data/sources.json](data/sources.json) for the canonical URL and accepted hash. Keep the original PDF locally as `data/raw/<sha256>.pdf` for testing. No report is included in the repository or runtime image.

Use only an authorized development OpenAI key. Indexing sends extracted report text to OpenAI. Queries can send questions, retrieved passages and reviewed rainfall rows. Charges apply. Once authorized for this use, set `OPENAI_API_KEY` and `FCSC_PROVIDER_ALLOWED=true` in the ignored `.env` and recreate both processes with `docker compose up -d --force-recreate --wait api worker`. Choose **Government sources → Index PDF**. Wait for indexing to complete before asking a question. Inspect original pages before relying on any answer. Text extraction can lose chart alignment.

## Asynchronous indexing

Run `python3 tools/setup_identity.py` on existing installations to generate missing local storage, Redis and dispatcher passwords. Keep your original `.env` and volumes. Only verified registry PDFs up to 20 MiB are accepted. The worker limits extraction to 300 pages and 512 chunks.

An upload returns HTTP 202 and its private job ID. The page follows status through an authenticated event stream. **Check indexing** reopens the latest status after a reload. A repeated upload in the same account and workspace returns the original job. **Retry indexing** explicitly requeues a failed job after its cause is resolved. Automatic retries are bounded. Quota exhaustion and disabled processing require operator intervention. Retries can incur provider charges.

**Query history → Refresh history** shows recorded model token usage for your current workspace. Counts include provider responses that supplied usage. No cost estimates are generated. [GEO-004 verification](docs/verification/GEO-004-INGESTION.md) includes isolated worker and browser checks. [Architecture](docs/ARCHITECTURE.md) documents the endpoints and recovery process.

## Verification

Run the isolated integration suite with the API image built and PostgreSQL and Redis running. Create the dedicated database once. Reapply migrations after schema changes. The tests use the restricted application role, real row policies, temporary namespaced Redis counters, offline provider doubles and a separate signing key. They roll back test rows. Mount the original PDF and pinned FGIC metadata under `data/raw` for all source checks.

```sh
docker compose exec -T db createdb -U postgres geo003_test
docker compose run --rm -T --no-deps -e PGDATABASE=geo003_test migrate
docker compose run --rm --user "$(id -u):$(id -g)" --no-deps -T -e PGDATABASE=geo003_test -e OPENAI_API_KEY= -e FCSC_PROVIDER_ALLOWED=false -v "$PWD/tests:/srv/tests:ro" -v "$PWD/data/raw:/srv/data/raw:ro" -v "$PWD/tools:/srv/tools:ro" -v "$PWD/data/reviews:/srv/data/reviews:ro" api python -m unittest -v tests.test_api tools.test_fcsc_rainfall
python3 -m unittest -v tests.test_operations
```

Install Playwright in a local Python environment with Google Chrome available. Run `python tests/browser.py` from the project root. It uses real Keycloak login in two isolated browser contexts, tests access denials and responsive views, and saves screenshots under `.venv/screens/identity/`. It expects empty libraries and stores one real query per user. The audit modes below also sign in through Chrome and pass short-lived tokens to the verification process through a private pipe.

### Read-only acceptance checks

Run from the project root with Compose already running. The following command verifies the local PDF and API registry, page extraction, separate authenticated histories and any stored chunks. It makes no provider calls. It expects an empty library for analyst-b and allows analyst-a to have either the full report or an empty library.

```sh
python tests/browser.py --local
python tests/browser.py --map
```

The map check requires WebGL 2 in Chrome. It checks real sign-in, the local renderer and worker, attribution, date and area controls, grant denials, responsive layouts and clearing station state. After the [NOAA import](docs/verification/GEO-006-NOAA.md#operator-commands), run `python tests/browser.py --stations` to include populated scope checks. Run the isolated suite with `-e NOAA_STATION_TEST=1` after publishing the same snapshot to `geo003_test`. These checks make no model or external map requests.

With the NOAA snapshot published, run `python tests/browser.py --globe` to verify the [online globe](docs/verification/GEO-006-GLOBE.md). This requires API access to NASA GIBS over HTTPS. It makes no model requests.

After publication to Development / Main, run `python tests/browser.py --rainfall` to check both users, downloaded JSON, comparisons, missing values and responsive layouts. Include populated API checks with `-e UAESTAT_TEST=1` after publishing into `geo003_test`. See [GEO-007 verification](docs/verification/GEO-007-RAINFALL.md#reproduction) for complete commands.

### Hybrid retrieval evaluation

After migrating `geo003_test`, run the following from the project root. It signs in through Chrome, checks the retained FCSC PDF, compares both retrieval methods on a temporary local TF-IDF index and rolls back test rows. It disables the provider. Use `--baseline` to run just the vector search.

```sh
python tests/browser.py --evaluate
```

For an **authorized, billable** comparison after the analyst-a report has finished indexing, use `python tests/browser.py --evaluate-indexed`. It checks private page text and ingestion model metadata and embeds the answerable questions in one batch. Both methods reuse those vectors. Neither evaluation runs chat generation. See [methodology](docs/EVALUATION.md) and [local results](docs/verification/GEO-005-HYBRID.md).

**RAG evaluation → Refresh citation checks** reads the signed-in analyst's last 100 history entries in the selected workspace. The evidence inspector marks cited pages. If verified associations are missing, rainfall answers return `INSUFFICIENT_DATA`. Charts in older indexes lack the new verification data. The migration preserves those indexes and never sends documents for automatic reprocessing.

### Private storage write check

If indexing reports a private storage error, run `python tests/browser.py --storage` from the project root. This signs in through Chrome and exercises the FastAPI upload handler in a separate container against the configured app bucket. It uses a temporary key for the verified PDF, checks the downloaded SHA-256, removes the probe object and rolls back the job. Worker dispatch and provider calls are disabled for this check.

SeaweedFS assigns separate writable volumes to each bucket. The local server uses `-volume.max=0` to calculate its slot limit from available disk space. A successful bucket lookup alone does not verify that the server can allocate a new volume. After updating an older configuration, apply it with `docker compose up -d --no-deps --wait storage`. Keep the existing `objects` volume.

### Live provider acceptance

The following **billable** live check requires the original PDF, processing authorization and a working development key. It first embeds one word to detect quota failures before uploading the report. It indexes for analyst-a, checks the stored evidence against the PDF, expects a citation to the rainfall page, and requires abstention on unsupported flood depth or extent. It also tests access as analyst-b.

```sh
python tests/browser.py --live
```

If the API reports exhausted quota, check the development project's [API billing](https://platform.openai.com/settings/organization/billing/overview) before rerunning. Model metadata access alone cannot confirm available credits. The API and worker disable automatic SDK retries. The worker retries transient failures within its job budget and skips previously indexed parts for the same owner, tenant, workspace and report. Successful live checks print timings and provider token counts when available.

After successful indexing, run the following read-only command before and after `docker compose restart api`. Wait for the home page to respond and compare the chunk and history SHA-256 values. Avoid concurrent queries between checks. This mode fails on an empty index.

```sh
python tests/browser.py --verify-index
```

Finally run `python tests/browser.py --indexed` with Playwright and Chrome. This verifies reuse on duplicate upload and submits one **billable** station and monthly rainfall comparison. It checks evidence links, workspace changes and the second account’s history, and saves private screenshots under `.venv/screens/live/`. Review all generated values, units and associations against the rendered original before marking the milestone complete.

## GEO-002 rainfall tables

Use Python 3.12 or 3.13 with the pinned PyMuPDF dependency. Run these commands from the repository root. Extraction is local, requires no API key and never changes the application database.

```sh
python -m tools.fcsc_rainfall
python -m tools.fcsc_rainfall --check
python -m unittest -v tools.test_fcsc_rainfall
```

If the original is missing, first review the [publisher terms](https://fcsc.gov.ae/terms-and-conditions/). For authorized local use, `python -m tools.fcsc_rainfall --download-if-missing` uses curl to retrieve the reviewed version over HTTPS. A changed digest requires a new review. The command never overwrites a retained PDF.

The output directory is `data/derived/fcsc-rainfall-2024/<source SHA-256>/`. Keep the two CSVs and their manifest together. See [GEO-002 verification](docs/verification/GEO-002-FCSC-RAINFALL.md) for the data definitions and reconciliation method. Existing, mismatched outputs are rejected. Preserve them for investigation and use a clean working copy to reproduce a result.

See [SESSION_STATE.md](SESSION_STATE.md) and [TASKS.md](TASKS.md) before continuing. GEO-001 remains open. GEO-002 through GEO-007 are verified locally. Stop before GEO-008.
