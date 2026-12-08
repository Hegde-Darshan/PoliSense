"""GCS-backed submission queue and report store for the Zoho report API.

Layout inside the bucket named by GCS_BUCKET:

    queue/{type}/pending/{id}.json      written by intake
    queue/{type}/processing/{id}.json   claimed by a batch run
    queue/{type}/done/{id}.json         report uploaded
    queue/{type}/failed/{id}.json       generation failed (payload + "error")
    reports/{type}/{id}.pdf             the report (private; served via signed URL)

Every state change creates the next object before deleting the previous one, so a
submission is always visible in at least one place. get_status() checks the states in
lifecycle order for the same reason.

Kept free of ML / DB imports: the slim intake image imports this module.
"""
import json
import logging
from datetime import datetime, timedelta, timezone
import os

import google.auth
from google.api_core.exceptions import NotFound, PreconditionFailed
from google.auth.transport.requests import Request
from google.cloud import storage

logger = logging.getLogger(__name__)

REPORT_TYPES = ("discovery", "assessment")
STALE_AFTER = timedelta(hours=2)
SIGNED_URL_TTL = timedelta(days=7)

_bucket = None
_creds = None


def _get_bucket() -> storage.Bucket:
    global _bucket
    if _bucket is None:
        # On Cloud Run, use the runtime service account explicitly: the assessment job sets
        # GOOGLE_APPLICATION_CREDENTIALS to the getschemes Gemini key, which has no bucket access.
        if os.getenv("CLOUD_RUN_JOB") or os.getenv("K_SERVICE"):
            from google.auth import compute_engine
            client = storage.Client(credentials=compute_engine.Credentials())
        else:
            client = storage.Client()
        _bucket = client.bucket(os.environ["GCS_BUCKET"])
    return _bucket


def _queue_path(report_type: str, state: str, submission_id: str) -> str:
    return f"queue/{report_type}/{state}/{submission_id}.json"


def _report_path(report_type: str, submission_id: str) -> str:
    return f"reports/{report_type}/{submission_id}.pdf"


def _id_from_blob(blob: storage.Blob) -> str:
    return blob.name.rsplit("/", 1)[-1].removesuffix(".json")


def _copy_if_absent(blob: storage.Blob, dest_name: str) -> bool:
    """Copy blob to dest_name only if dest does not exist yet. False = already there."""
    bucket = _get_bucket()
    try:
        bucket.copy_blob(blob, bucket, dest_name, if_generation_match=0)
        return True
    except PreconditionFailed:
        return False


def _delete_quietly(blob: storage.Blob) -> None:
    try:
        blob.delete()
    except NotFound:
        pass


# ── Intake side ───────────────────────────────────────────────────────────────

def enqueue(report_type: str, submission_id: str, payload: dict) -> None:
    _get_bucket().blob(_queue_path(report_type, "pending", submission_id)).upload_from_string(
        json.dumps(payload), content_type="application/json", if_generation_match=0
    )


def get_status(report_type: str, submission_id: str) -> dict | None:
    """Return {"status": ..., ["pdf_url"|"error"]: ...}, or None if the ID is unknown."""
    bucket = _get_bucket()
    if bucket.blob(_queue_path(report_type, "pending", submission_id)).exists():
        return {"status": "queued"}
    if bucket.blob(_queue_path(report_type, "processing", submission_id)).exists():
        return {"status": "processing"}
    report = bucket.blob(_report_path(report_type, submission_id))
    if report.exists():
        return {"status": "done", "pdf_url": _signed_url(report)}
    if bucket.blob(_queue_path(report_type, "failed", submission_id)).exists():
        # The real error stays in GCS and the job logs; exception text can hold internal details.
        return {"status": "failed", "error": "Report generation failed. The PoliSense team has been notified."}
    return None


def _signed_url(blob: storage.Blob) -> str:
    """V4 signed GET URL, signed through the IAM signBlob API.

    Cloud Run has no private key on disk, so the runtime service account signs via IAM:
    it needs roles/iam.serviceAccountTokenCreator on itself. Locally this only works with
    service-account credentials (e.g. ADC created with --impersonate-service-account).
    """
    global _creds
    if _creds is None:
        _creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    if not _creds.valid:
        _creds.refresh(Request())
    return blob.generate_signed_url(
        version="v4",
        expiration=SIGNED_URL_TTL,
        method="GET",
        service_account_email=_creds.service_account_email,
        access_token=_creds.token,
    )


# ── Batch side ────────────────────────────────────────────────────────────────

def recover_stale(report_type: str) -> int:
    """Move submissions stuck in processing/ for over STALE_AFTER back to pending/."""
    now = datetime.now(timezone.utc)
    recovered = 0
    for blob in _get_bucket().list_blobs(prefix=f"queue/{report_type}/processing/"):
        if blob.updated and now - blob.updated > STALE_AFTER:
            sid = _id_from_blob(blob)
            _copy_if_absent(blob, _queue_path(report_type, "pending", sid))
            _delete_quietly(blob)
            logger.warning("Recovered stale submission %s/%s", report_type, sid)
            recovered += 1
    return recovered


def claim_pending(report_type: str) -> list[tuple[str, dict]]:
    """Move every pending submission to processing/ and return (id, payload) pairs.

    The copy into processing/ only succeeds if nothing is there yet, so when two runs
    overlap each submission is claimed by exactly one of them.
    """
    claimed = []
    for blob in _get_bucket().list_blobs(prefix=f"queue/{report_type}/pending/"):
        sid = _id_from_blob(blob)
        try:
            payload = json.loads(blob.download_as_text())
        except NotFound:
            continue  # claimed by another run between list and download
        if _copy_if_absent(blob, _queue_path(report_type, "processing", sid)):
            _delete_quietly(blob)
            claimed.append((sid, payload))
    return claimed


def mark_done(report_type: str, submission_id: str, pdf_path: str) -> None:
    bucket = _get_bucket()
    bucket.blob(_report_path(report_type, submission_id)).upload_from_filename(
        pdf_path, content_type="application/pdf"
    )
    processing = bucket.blob(_queue_path(report_type, "processing", submission_id))
    _copy_if_absent(processing, _queue_path(report_type, "done", submission_id))
    _delete_quietly(processing)


def mark_failed(report_type: str, submission_id: str, payload: dict, error: str) -> None:
    bucket = _get_bucket()
    bucket.blob(_queue_path(report_type, "failed", submission_id)).upload_from_string(
        json.dumps({**payload, "error": error}), content_type="application/json"
    )
    _delete_quietly(bucket.blob(_queue_path(report_type, "processing", submission_id)))
