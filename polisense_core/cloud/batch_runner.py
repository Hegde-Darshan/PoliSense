"""Cloud Run Job entrypoint: generate reports for every pending submission of one type.

    PIPELINE_TYPE=discovery  python -m polisense_core.cloud.batch_runner   # Teaser
    PIPELINE_TYPE=assessment python -m polisense_core.cloud.batch_runner   # Full report

Each submission runs on its own (one transform + one pipeline call), so every
submission_id gets exactly one PDF or one failure, even when the same business submits
twice on the same day (transform_rows_to_batch would otherwise drop the earlier one).
Read-only against Postgres: the pipelines below only SELECT.
"""
import logging
import os
import tempfile
from pathlib import Path

from polisense_core.cloud import gcs_queue
from polisense_core.discovery_runner import transform_rows_to_batch

logger = logging.getLogger(__name__)


def _pipeline(report_type: str):
    if report_type == "discovery":
        from polisense_core.discovery_pipeline import process_batch
        return process_batch
    from polisense_core.assessment_pipeline import generate_assessment
    return generate_assessment


def run(report_type: str) -> tuple[int, int]:
    """Process all pending submissions. Returns (succeeded, failed)."""
    gcs_queue.recover_stale(report_type)
    claimed = gcs_queue.claim_pending(report_type)
    logger.info("Claimed %d pending %s submission(s)", len(claimed), report_type)
    if not claimed:
        return 0, 0

    pipeline = _pipeline(report_type)
    ok = failed = 0
    for sid, payload in claimed:
        try:
            batch = transform_rows_to_batch([payload["record"]])
            with tempfile.TemporaryDirectory() as out_dir:
                # The pipelines catch per-entry errors and only print them, so the PDF
                # count is the success signal.
                pipeline(batch, output_dir=out_dir)
                pdfs = list(Path(out_dir).glob("*.pdf"))
                if len(pdfs) != 1:
                    raise RuntimeError(f"Expected 1 PDF, got {len(pdfs)}; see job logs above")
                gcs_queue.mark_done(report_type, sid, str(pdfs[0]))
            ok += 1
            logger.info("Done %s/%s", report_type, sid)
        except Exception as exc:
            logger.exception("Failed %s/%s", report_type, sid)
            gcs_queue.mark_failed(report_type, sid, payload, f"{type(exc).__name__}: {exc}")
            failed += 1
    return ok, failed


def main() -> None:
    report_type = os.environ.get("PIPELINE_TYPE", "")
    if report_type not in gcs_queue.REPORT_TYPES:
        raise SystemExit(f"PIPELINE_TYPE must be one of {gcs_queue.REPORT_TYPES}, got {report_type!r}")
    ok, failed = run(report_type)
    logger.info("Batch finished: %d done, %d failed", ok, failed)
    # Exit 0 even with failures: they are recorded in failed/, and a job retry would not fix them.


if __name__ == "__main__":
    main()
