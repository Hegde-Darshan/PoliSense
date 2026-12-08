"""Intake and status HTTP service for Zoho (Cloud Run, functions-framework).

    POST /submit/{discovery|assessment}          -> 202 {"submission_id", "status": "queued"}
    GET  /status/{discovery|assessment}/{id}     -> 200 {"submission_id", "status", ...}

Every call must carry X-Zoho-Secret matching DISCOVERY_SECRET / ASSESSMENT_SECRET.
Run locally:  functions-framework --source=polisense_core/cloud/intake.py --target=intake

Env: GCS_BUCKET, DISCOVERY_SECRET, ASSESSMENT_SECRET, and optionally DISCOVERY_JOB
("projects/{p}/locations/{r}/jobs/{name}"): when set, each Teaser submission starts that
Cloud Run Job right away instead of waiting for the next scheduled run.
"""
import hmac
import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone

from polisense_core.cloud import gcs_queue

logger = logging.getLogger(__name__)

_SECRET_ENV = {"discovery": "DISCOVERY_SECRET", "assessment": "ASSESSMENT_SECRET"}
MAX_BODY_BYTES = 256 * 1024
LEGAL_NAME = "Legal Name of the Enterprise"
SUBMITTED = "Submitted"
TEASER_ID = "teaser_submission_id"
_IST = timezone(timedelta(hours=5, minutes=30))


def _is_uuid(value) -> bool:
    try:
        return str(uuid.UUID(str(value))) == str(value).lower()
    except ValueError:
        return False


def handle(method: str, path: str, secret: str | None, body: bytes | None) -> tuple[int, dict]:
    """Route one request. Pure apart from gcs_queue / job-trigger calls, so it is unit-testable."""
    parts = path.strip("/").split("/")
    if method == "POST" and len(parts) == 2 and parts[0] == "submit":
        report_type, submission_id = parts[1], None
    elif method == "GET" and len(parts) == 3 and parts[0] == "status":
        report_type, submission_id = parts[1], parts[2]
    else:
        return 404, {"detail": "Not found"}

    if report_type not in _SECRET_ENV:
        return 404, {"detail": f"Unknown report type {report_type!r}"}
    expected = os.environ.get(_SECRET_ENV[report_type], "")
    if not expected:
        logger.error("%s is not configured", _SECRET_ENV[report_type])
        return 500, {"detail": "Server misconfigured"}
    if not hmac.compare_digest((secret or "").encode(), expected.encode()):
        return 401, {"detail": "Invalid secret"}

    if method == "POST":
        return _submit(report_type, body or b"")
    return _status(report_type, submission_id)


def _submit(report_type: str, body: bytes) -> tuple[int, dict]:
    if len(body) > MAX_BODY_BYTES:
        return 413, {"detail": f"Body larger than {MAX_BODY_BYTES} bytes"}
    try:
        record = json.loads(body)
    except ValueError:
        return 422, {"detail": "Request body must be valid JSON"}
    if not isinstance(record, dict):
        return 422, {"detail": "Request body must be a JSON object"}
    if not str(record.get(LEGAL_NAME) or "").strip():
        return 422, {"detail": f"'{LEGAL_NAME}' is required"}

    teaser_id = record.pop(TEASER_ID, None)
    if teaser_id is not None and (report_type != "assessment" or not _is_uuid(teaser_id)):
        return 422, {"detail": f"'{TEASER_ID}' must be a submission_id, and only on assessment"}
    if not record.get(SUBMITTED):
        record[SUBMITTED] = datetime.now(_IST).strftime("%d/%m/%Y %I:%M:%S %p")

    submission_id = str(uuid.uuid4())
    gcs_queue.enqueue(report_type, submission_id, {
        "record": record,
        TEASER_ID: teaser_id,
        "received_at": datetime.now(timezone.utc).isoformat(),
    })
    logger.info("Queued %s/%s", report_type, submission_id)
    if report_type == "discovery":
        _trigger_job(os.environ.get("DISCOVERY_JOB"))
    return 202, {"submission_id": submission_id, "status": "queued"}


def _status(report_type: str, submission_id: str) -> tuple[int, dict]:
    if not _is_uuid(submission_id):
        return 404, {"detail": "Unknown submission_id"}
    status = gcs_queue.get_status(report_type, submission_id)
    if status is None:
        return 404, {"detail": "Unknown submission_id"}
    return 200, {"submission_id": submission_id, **status}


def _trigger_job(job: str | None) -> None:
    """Start a Cloud Run Job execution. Best effort: the scheduled run is the fallback."""
    if not job:
        return
    try:
        import google.auth
        from google.auth.transport.requests import AuthorizedSession

        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        AuthorizedSession(creds).post(f"https://run.googleapis.com/v2/{job}:run", timeout=10).raise_for_status()
    except Exception:
        logger.exception("Could not start %s; the next scheduled run will pick the submission up", job)


def intake(request):
    """functions-framework HTTP entrypoint (Flask request)."""
    try:
        status, payload = handle(
            request.method,
            request.path,
            request.headers.get("X-Zoho-Secret"),
            request.get_data() if request.method == "POST" else None,
        )
    except Exception:
        logger.exception("Unhandled error on %s %s", request.method, request.path)
        status, payload = 500, {"detail": "Internal error"}
    return json.dumps(payload), status, {"Content-Type": "application/json"}
