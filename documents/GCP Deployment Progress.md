# GCP Test API Deployment: Progress

Status as of 2026-12-07 · Branch `deploy` · Full plan: [GCP Test API Deployment Plan.md](GCP%20Test%20API%20Deployment%20Plan.md)

**Where we are:** Step 1 (deploy code) is written and unit-tested. Step 2 (GCP resources) is
blocked on linking a billing account to project `polisense-517103`.

---

## Decisions made

| # | Decision |
|---|---|
| D1 | GCP project `polisense-517103` on Gowri's account (billing not yet linked) |
| D2 | Private bucket; Zoho gets 7-day signed PDF URLs from the status endpoint |
| D3 | Each Teaser submission starts the discovery batch job immediately; scheduled runs are the fallback |
| D4 | Request body keys stay as the Zoho form labels for now |
| D5 | Full report accepts an optional `teaser_submission_id` (validated UUID, stored, not required) |
| D6 | Gemini (Vertex AI, project `getschemes`) for the test env: existing service-account key in Secret Manager, mounted into the assessment job. Revisit for production (cross-project IAM, no key) |
| — | Batch runs as a Cloud Run **Job**, not a Cloud Run Function (avoids Cloud Scheduler's 30-min HTTP deadline) |

## Done

**Step 0 — prerequisites (partly)**
- GCP project created; `gcloud` authenticated as the project owner, active project set
- Docker installed locally (Desktop not running at the time; not needed for Cloud Build)

**Step 1 — deploy code**

| File | What it does |
|---|---|
| `polisense_core/cloud/gcs_queue.py` | GCS queue (`pending → processing → done/failed`) and private report store; claim-once guard for overlapping runs; stale-claim recovery (>2 h); signed URLs via IAM signBlob |
| `polisense_core/cloud/intake.py` | `POST /submit/{discovery\|assessment}`, `GET /status/{type}/{id}`; per-type `X-Zoho-Secret`; body validation; `Submitted` injection; starts the discovery job |
| `polisense_core/cloud/batch_runner.py` | Job entrypoint (`PIPELINE_TYPE`); one transform + pipeline call per submission, so each `submission_id` gets exactly one PDF or one failure |
| `Dockerfile.intake`, `Dockerfile.batch`, `cloudbuild.yaml` | Slim intake image; batch image with CPU-only torch, both models baked in, `fonts-liberation` |
| `.gcloudignore`, `.dockerignore` | Allowlists: only code + requirements are uploaded (verified with `gcloud meta list-files-for-upload`) |
| `tests/test_cloud.py` | 7 tests against an in-memory fake bucket: `python tests/test_cloud.py` |

Changes to existing code:
- `discovery_runner._parse_json_array` accepts native JSON arrays
- `discovery_report.py` falls back to Liberation Sans on Linux (the Windows Arial path is missing in the container, which would lose the ₹ glyph)
- `google-cloud-storage` added to `requirements.txt` and `pyproject.toml`

Verified:
- Report pipelines are read-only against Supabase: DB writes exist only in `ingest_*`,
  `flag_for_review` and `clear_policies_table`, all called only from `ingestion_pipeline.py`
- In the assessment job, `GOOGLE_APPLICATION_CREDENTIALS` points at the getschemes Gemini key;
  the GCS client therefore uses the Cloud Run runtime service account explicitly

## Next

1. **Link billing** to `polisense-517103` (Console → Billing). Blocks everything below.
2. **Optional:** `gcloud auth application-default login` + `set-quota-project polisense-517103` for local GCS tests.
3. **Step 2 — GCP resources:** enable APIs; Artifact Registry repo `polisense`; bucket
   `polisense-reports-test` (private); Secret Manager entries (`POSTGRES_*`, getschemes key JSON,
   new `DISCOVERY_SECRET` / `ASSESSMENT_SECRET`); service accounts `polisense-intake` and
   `polisense-batch` with bucket access, secret access, `run.invoker` (intake → discovery job) and
   `iam.serviceAccountTokenCreator` on themselves (signed URLs).
4. **Step 3 — build and deploy:** `gcloud builds submit --config=cloudbuild.yaml`; deploy intake
   as a Cloud Run service (`min-instances=0`, unauthenticated, 512 MB); create jobs
   `polisense-batch-discovery` and `polisense-batch-assessment` (4 GB, `--max-retries=0`).
5. **Step 4 — triggering:** run jobs by hand during testing; add Cloud Scheduler `0 8,20 * * *` (Asia/Kolkata) after.
6. **Step 5 — smoke test and hand-over:** submit → job → status → PDF for both types; 401/404/422
   cases; send Zodopt the test URL and secrets privately; update the API spec's "Subject to change" items.

## Open risks

- Neither image has been built yet; Cloud Build is the first real build.
- Signed URLs depend on the IAM grants in Step 2; so far tested only against the fake bucket.
- The getschemes key is a long-lived credential now stored in a second place (test only).
