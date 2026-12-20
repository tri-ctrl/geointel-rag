# GeoIntel AI

Government-first UAE flood evidence research. Local development only. This starter does not predict flooding.

## Start

Use Docker Compose with BuildKit and Python 3. Run from the project root. The setup script creates a private `.env` from the example on a fresh checkout. It generates only missing or blank local passwords. Preserve the original PostgreSQL password and any existing local Compose overrides. Keep `.env` private. Never paste its contents or expanded Compose configuration into logs.

```sh
python3 tools/setup_identity.py
docker compose config --quiet
docker compose build api
docker compose up -d --wait
docker compose port api 8000
```

Open the reported address over HTTP using **127.0.0.1**. The default app port is 8000 and the local Keycloak port is 8180. Set `API_PORT` and `KEYCLOAK_PORT` before the first start. The realm import stores the exact browser origin and the database stores the exact issuer. Changing ports later requires coordinated updates in Keycloak and PostgreSQL. The database has no published port.

For an existing database, take a private backup before upgrading. The one-shot `migrate` service runs Alembic before Keycloak and the API. The original schema is revision `001_baseline`. Revision `002_identity` preserves legacy rows in Development / Main and binds only the two known analysts to the imported local realm. Preserve the volume. See [identity verification and recovery](docs/verification/GEO-003-IDENTITY.md).

On networks with an approved private CA, the Dockerfile accepts an optional BuildKit secret named `pip_ca` containing a PEM trust bundle. Runtime TLS may also need a read-only CA bundle mounted via a local Compose override and `SSL_CERT_FILE`. Keep TLS verification on.

## Development sessions

Choose **Sign in** and use the Keycloak account for the desired workspace. Open the ignored `.env` privately in an editor to obtain the corresponding generated password. Use separate browser profiles for concurrent sessions.

| Username | Password setting | Available tenant / workspace |
| --- | --- | --- |
| `analyst-a` | `ANALYST_A_PASSWORD` | Development / Main and Development / Review |
| `analyst-b` | `ANALYST_B_PASSWORD` | Development / Main and Secondary / Main |

Choose a workspace, then **Query history → Refresh history**. Queries and documents are private to each analyst within each workspace. Switching workspaces clears the current view and cancels pending requests. Sign out before sharing a browser. Reloading the page requires clicking **Sign in** again and can reuse the Keycloak session.

Keycloak imports the realm on first use. Editing password settings in `.env` does not rotate accounts on an existing volume. The old development token CLI is retired. See [security and membership administration](docs/SECURITY.md) for access provisioning, boundaries and deployment requirements.

## Official report and provider

Review the [FCSC website conditions](https://fcsc.gov.ae/terms-and-conditions/) and the [publisher's download listing](https://fcsc.gov.ae/media-center-publication/). See [data/sources.json](data/sources.json) for the canonical URL and accepted hash. Keep the original PDF locally as `data/raw/<sha256>.pdf` for testing. No report is included in the repository or runtime image.

Use only an authorized development OpenAI key. Indexing sends extracted report text to OpenAI. Queries send questions and retrieved passages. Charges apply. Once authorized for this use, set `OPENAI_API_KEY` and `FCSC_PROVIDER_ALLOWED=true` in the ignored `.env` and recreate the API with `docker compose up -d --force-recreate api`. Choose **Government sources → Index PDF**, then ask a question. Inspect original pages before relying on any answer. Text extraction can lose chart alignment.

## Verification

Run the isolated PostgreSQL integration suite with the API image built. Create the dedicated database once. Reapply migrations after schema changes. The tests use the restricted application role, real row policies, offline provider doubles and a separate signing key. They roll back test rows. Mount the original PDF to run all report checks.

```sh
docker compose exec -T db createdb -U postgres geo003_test
docker compose run --rm -T --no-deps -e PGDATABASE=geo003_test migrate
docker compose run --rm --no-deps -T -e PGDATABASE=geo003_test -e OPENAI_API_KEY= -e FCSC_PROVIDER_ALLOWED=false -v "$PWD/tests:/srv/tests:ro" -v "$PWD/data/raw:/srv/data/raw:ro" -v "$PWD/tools:/srv/tools:ro" -v "$PWD/data/reviews:/srv/data/reviews:ro" api python -m unittest -v tests.test_api tools.test_fcsc_rainfall
```

Install Playwright in a local Python environment with Google Chrome available. Run `python tests/browser.py` from the project root. It uses real Keycloak login in two isolated browser contexts, tests access denials and responsive views, and saves screenshots under `.venv/screens/identity/`. It expects empty libraries and stores one real query per user. The audit modes below also sign in through Chrome and pass short-lived tokens to the verification process through a private pipe.

### Read-only acceptance checks

Run from the project root with Compose already running. The following command verifies the local PDF and API registry, page extraction, separate authenticated histories and any stored chunks. It makes no provider calls. It expects an empty library for analyst-b and allows analyst-a to have either the full report or an empty library.

```sh
python tests/browser.py --local
```

### Live provider acceptance

The following **billable** live check requires the original PDF, processing authorization and a working development key. It first embeds one word to detect quota failures before uploading the report. It indexes for analyst-a, checks the stored evidence against the PDF, expects a citation to the rainfall page, and requires abstention on unsupported flood depth or extent. It also tests access as analyst-b.

```sh
python tests/browser.py --live
```

If the API reports exhausted quota, check the development project's [API billing](https://platform.openai.com/settings/organization/billing/overview) before rerunning. Model metadata access alone cannot confirm available credits. The API disables automatic SDK retries and skips previously indexed parts for the same owner, tenant, workspace and report. Successful live checks print timings and provider token counts when available.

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

See [SESSION_STATE.md](SESSION_STATE.md) and [TASKS.md](TASKS.md) before continuing. GEO-001 remains open and GEO-003 is verified locally. Stop before GEO-004.
