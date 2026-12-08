# GCP Test API Deployment Plan

Branch: `deploy` (from `main` at `cce02ab`) · Started 2026-12-07

Goal: deploy the Zoho report API described in *PoliSense GCP Batch Architecture* and the
*PoliSense Report API: Zoho CRM Integration Specification (Draft)* as a **test** environment
that Zodopt can call from their Zoho CRM test account.

Constraint (CLAUDE.md): the database is Supabase. The deployed service may only **read**
from it (SELECT). No ingestion, no writes.

---

## Decisions needed before deploying

| # | Decision | Blocks | Status |
|---|---|---|---|
| D1 | Whose GCP project and billing account | Steps 2-5 | **Decided:** project `polisense-517103` (Gowri's account). Billing not yet linked |
| D2 | PDF links: public bucket prefix, or private bucket + signed URLs (7-day) | Step 2 bucket IAM, status endpoint | **Decided:** private bucket + 7-day signed URLs |
| D3 | Teaser turnaround: twice-daily batch, or intake triggers the Teaser job right after queueing | Step 1 intake, Step 4 | **Decided:** intake triggers the Teaser job right after queueing |
| D4 | Request body keys: form labels (what the code reads today) or short API names | Step 1 intake, spec | **Decided:** form labels for now |
| D5 | Full report request carries the Teaser `submission_id`? | Step 1 intake, spec | **Decided:** optional `teaser_submission_id`, stored, not required |
| D6 | How the Full report batch job authenticates to Gemini (Vertex AI, project `getschemes`) | Step 2 IAM, Step 3 | **Decided (test):** existing `getschemes` SA key JSON in Secret Manager, mounted as a file for the assessment job; `GOOGLE_CLOUD_PROJECT=getschemes`. Revisit for prod (cross-project IAM, no key) |

---

## Step 0 — Prerequisites

- [ ] GCP project with billing enabled (D1); budget alert at ~$10/month
- [ ] Region: `asia-south1` (Mumbai), close to the Supabase pooler in `ap-south-1`
- [ ] Owner/Editor access on the project; `gcloud` CLI installed and authenticated
- [ ] Runtime secret values on hand:
  - `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` (Supabase pooler, read-only use)
  - Gemini API key (Full report only; confirm the env var name used by `langchain_google_genai` in our `.env`)
  - New `DISCOVERY_SECRET` and `ASSESSMENT_SECRET` values for the `X-Zoho-Secret` header

## Step 1 — Write the deploy code (none of this exists on `main` yet)

New files, per the architecture doc:

| File | Purpose |
|---|---|
| `polisense_core/cloud/__init__.py` | Package marker |
| `polisense_core/cloud/gcs_queue.py` | `enqueue`, `dequeue_all` (pending → processing), `mark_done`, `mark_failed`, `recover_stale` (processing → pending after 2 h), `upload_report`, `get_status` |
| `polisense_core/cloud/intake.py` | `POST /submit/{discovery\|assessment}` and `GET /status/{type}/{submission_id}`; checks `X-Zoho-Secret`; returns `{"submission_id", "status"}` |
| `polisense_core/cloud/batch_runner.py` | Batch entrypoint: recover stale → dequeue → `process_batch()` or `generate_assessment()` per submission → upload PDF → mark done/failed |
| `Dockerfile.intake` | Slim image, no ML libraries |
| `Dockerfile.batch` | CPU-only torch; downloads `BAAI/bge-small-en-v1.5` and `BAAI/bge-reranker-base` at build time |
| `pyproject.toml` / `requirements.txt` | Add `google-cloud-storage` (+ web framework for intake) |
| `.env.example` | Add `GCS_BUCKET`, `DISCOVERY_SECRET`, `ASSESSMENT_SECRET`, `PIPELINE_TYPE` |

Gaps to close while writing it (promised in the spec, missing from the plan):

- [x] `failed` status with an `error` message (generic to Zoho; full error kept in GCS + logs)
- [x] One report per `submission_id`: the batch runner transforms and runs each submission on its own
- [x] Accept native JSON arrays for multi-select fields (`_parse_json_array`)
- [x] Inject `Submitted` timestamp (IST) at intake when absent
- [x] Verified read-only: DB writes exist only in `ingest_*`, `flag_for_review`, `clear_policies_table`,
      all called only from `ingestion_pipeline.py`
- [x] Unit tests with an in-memory fake bucket: `python tests/test_cloud.py` (7 pass)
- [x] Teaser PDF font: falls back to Liberation Sans on Linux (Windows Arial path otherwise missing → no ₹ glyph)
- [x] Assessment job: GCS client uses the Cloud Run runtime SA explicitly, because
      `GOOGLE_APPLICATION_CREDENTIALS` there points at the getschemes Gemini key
- [x] `cloudbuild.yaml` builds both images; `.gcloudignore` / `.dockerignore` allowlist keeps secrets out
- [ ] Local Docker build (Docker Desktop was not running; Cloud Build will build in Step 3)
- [ ] End-to-end against a real test bucket (after Step 2)

## Step 2 — GCP resources (one-time)

```bash
gcloud config set project <PROJECT_ID>
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com \
  storage.googleapis.com secretmanager.googleapis.com cloudscheduler.googleapis.com

gcloud artifacts repositories create polisense --repository-format=docker --location=asia-south1
gcloud storage buckets create gs://polisense-reports-test --location=asia-south1 --uniform-bucket-level-access

# One Secret Manager secret per value
printf '%s' "<value>" | gcloud secrets create DISCOVERY_SECRET --data-file=-
# ...ASSESSMENT_SECRET, POSTGRES_*, Gemini key
```

- [ ] Service account `polisense-intake`: write queue objects, read report/queue objects, read the two Zoho secrets
- [ ] Service account `polisense-batch`: object admin on the bucket, read all runtime secrets
- [ ] Service account for Cloud Scheduler with `roles/run.invoker` on the batch jobs (Step 4)
- [ ] D2: if public PDFs, grant `allUsers` read on `reports/`; if signed URLs, skip and give intake signing rights

## Step 3 — Build and deploy

- [ ] Build both images with Cloud Build and push to Artifact Registry
- [ ] **Intake** → Cloud Run service: `--min-instances=0`, `--allow-unauthenticated` (auth is the
      secret header), 512 MB, secrets mounted as env vars. Its `https://…run.app` URL = `{BASE_URL_TEST}`
- [ ] **Batch** → two Cloud Run Jobs (`polisense-batch-discovery`, `polisense-batch-assessment`),
      4 GB, `PIPELINE_TYPE` set per job

Why a Cloud Run Job, not the Cloud Run Function in the architecture doc: Cloud Scheduler's HTTP
attempt deadline is 30 minutes, so a long batch behind an HTTP function can be cut off and
retried while still running. Triggering a Job returns immediately and the Job has its own long
timeout. The Python is the same either way.

## Step 4 — Triggering

- [ ] During Zodopt testing: run jobs by hand, e.g. `gcloud run jobs execute polisense-batch-discovery --region=asia-south1`
- [ ] Once the flow works: two Cloud Scheduler jobs, `0 8,20 * * *` in `Asia/Kolkata`
- [ ] D3: if Teaser should be near-instant, intake triggers the discovery job after queueing instead

## Step 5 — Smoke test and hand-over

- [ ] `curl` a sample submission → run job → poll status until `done` → open the PDF
- [ ] Error cases: wrong secret (401), missing enterprise name (422), unknown ID (404)
- [ ] Full report path with project-cost fields
- [ ] Send Zodopt the test base URL and secret through a private channel
- [ ] Update the spec's "Subject to change" items with the real values

---

## Expected cost (test)

Near zero: intake scales to zero, GCS storage is under 1 GB, and each batch run is a few
minutes of a 4 GB job.
