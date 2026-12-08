"""Tests for polisense_core.cloud against an in-memory fake GCS bucket.

    python tests/test_cloud.py        (also collected by pytest if installed)
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from google.api_core.exceptions import NotFound, PreconditionFailed

from polisense_core.cloud import gcs_queue, intake


# ── Fake bucket (only the calls gcs_queue makes) ──────────────────────────────

class FakeBlob:
    def __init__(self, bucket, name):
        self.bucket, self.name = bucket, name

    @property
    def updated(self):
        return self.bucket.store[self.name][1]

    def exists(self):
        return self.name in self.bucket.store

    def download_as_text(self):
        if self.name not in self.bucket.store:
            raise NotFound(self.name)
        return self.bucket.store[self.name][0]

    def upload_from_string(self, data, content_type=None, if_generation_match=None):
        if if_generation_match == 0 and self.name in self.bucket.store:
            raise PreconditionFailed(self.name)
        self.bucket.store[self.name] = (data, datetime.now(timezone.utc))

    def upload_from_filename(self, path, content_type=None):
        self.upload_from_string(Path(path).read_text())

    def delete(self):
        if self.name not in self.bucket.store:
            raise NotFound(self.name)
        del self.bucket.store[self.name]


class FakeBucket:
    def __init__(self):
        self.store = {}

    def blob(self, name):
        return FakeBlob(self, name)

    def list_blobs(self, prefix):
        return [FakeBlob(self, n) for n in sorted(self.store) if n.startswith(prefix)]

    def copy_blob(self, blob, bucket, new_name, if_generation_match=None):
        FakeBlob(self, new_name).upload_from_string(blob.download_as_text(), if_generation_match=if_generation_match)


def _setup():
    gcs_queue._bucket = FakeBucket()
    gcs_queue._signed_url = lambda blob: f"https://signed/{blob.name}"
    os.environ["DISCOVERY_SECRET"] = "d-secret"
    os.environ["ASSESSMENT_SECRET"] = "a-secret"
    os.environ.pop("DISCOVERY_JOB", None)
    return gcs_queue._bucket


RECORD = {"Legal Name of the Enterprise": "Sample Agro Foods Pvt Ltd"}


def _submit(report_type="discovery", record=RECORD, secret="d-secret"):
    return intake.handle("POST", f"/submit/{report_type}", secret, json.dumps(record).encode())


# ── Intake ────────────────────────────────────────────────────────────────────

def test_submit_and_status_lifecycle(tmp_path=None):
    bucket = _setup()
    code, body = _submit()
    assert code == 202 and body["status"] == "queued", body
    sid = body["submission_id"]
    stored = json.loads(bucket.store[f"queue/discovery/pending/{sid}.json"][0])
    assert stored["record"]["Submitted"], "Submitted timestamp must be injected"

    assert intake.handle("GET", f"/status/discovery/{sid}", "d-secret", None) == (200, {"submission_id": sid, "status": "queued"})

    claimed = gcs_queue.claim_pending("discovery")
    assert [c[0] for c in claimed] == [sid]
    assert intake.handle("GET", f"/status/discovery/{sid}", "d-secret", None)[1]["status"] == "processing"

    pdf = Path(os.environ.get("TEMP", "/tmp")) / f"{sid}.pdf"
    pdf.write_text("%PDF fake")
    gcs_queue.mark_done("discovery", sid, str(pdf))
    pdf.unlink()
    code, body = intake.handle("GET", f"/status/discovery/{sid}", "d-secret", None)
    assert code == 200 and body["status"] == "done"
    assert body["pdf_url"] == f"https://signed/reports/discovery/{sid}.pdf"
    assert f"queue/discovery/done/{sid}.json" in bucket.store
    assert not any("/processing/" in k for k in bucket.store)


def test_failed_status_hides_internal_error():
    bucket = _setup()
    sid = _submit()[1]["submission_id"]
    (claimed_sid, payload), = gcs_queue.claim_pending("discovery")
    gcs_queue.mark_failed("discovery", sid, payload, "OperationalError: host db.internal refused")
    body = intake.handle("GET", f"/status/discovery/{sid}", "d-secret", None)[1]
    assert body["status"] == "failed" and "db.internal" not in body["error"]
    assert "db.internal" in json.loads(bucket.store[f"queue/discovery/failed/{sid}.json"][0])["error"]


def test_auth_and_validation():
    _setup()
    assert _submit(secret="wrong")[0] == 401
    assert _submit(secret=None)[0] == 401
    assert _submit(secret="a-secret")[0] == 401, "each type has its own secret"
    assert _submit(record={"Person Name": "x"})[0] == 422
    assert _submit(record={"Legal Name of the Enterprise": "  "})[0] == 422
    assert intake.handle("POST", "/submit/discovery", "d-secret", b"not json")[0] == 422
    assert intake.handle("POST", "/submit/discovery", "d-secret", b"[1,2]")[0] == 422
    assert intake.handle("POST", "/submit/teaser", "d-secret", b"{}")[0] == 404
    assert intake.handle("GET", "/status/discovery/../../etc", "d-secret", None)[0] == 404
    assert intake.handle("GET", "/status/discovery/not-a-uuid", "d-secret", None)[0] == 404
    unknown = "3f6c1d2e-8a4b-4f0e-9b7a-2c5d6e7f8a90"
    assert intake.handle("GET", f"/status/discovery/{unknown}", "d-secret", None)[0] == 404
    big = {**RECORD, "x": "a" * (intake.MAX_BODY_BYTES + 1)}
    assert _submit(record=big)[0] == 413


def test_teaser_submission_id_only_on_assessment():
    bucket = _setup()
    teaser = _submit()[1]["submission_id"]
    assert _submit(record={**RECORD, "teaser_submission_id": teaser})[0] == 422
    assert _submit("assessment", {**RECORD, "teaser_submission_id": "nope"}, "a-secret")[0] == 422
    code, body = _submit("assessment", {**RECORD, "teaser_submission_id": teaser}, "a-secret")
    assert code == 202
    stored = json.loads(bucket.store[f"queue/assessment/pending/{body['submission_id']}.json"][0])
    assert stored["teaser_submission_id"] == teaser and "teaser_submission_id" not in stored["record"]


# ── Batch-side queue behaviour ────────────────────────────────────────────────

def test_overlapping_runs_claim_each_submission_once():
    _setup()
    ids = {_submit()[1]["submission_id"] for _ in range(3)}
    first = gcs_queue.claim_pending("discovery")
    second = gcs_queue.claim_pending("discovery")
    assert {c[0] for c in first} == ids and second == []


def test_recover_stale_returns_to_pending():
    bucket = _setup()
    sid = _submit()[1]["submission_id"]
    gcs_queue.claim_pending("discovery")
    key = f"queue/discovery/processing/{sid}.json"
    bucket.store[key] = (bucket.store[key][0], datetime.now(timezone.utc) - timedelta(hours=3))
    assert gcs_queue.recover_stale("discovery") == 1
    assert [c[0] for c in gcs_queue.claim_pending("discovery")] == [sid]


def test_native_json_arrays_parse():
    from polisense_core.discovery_runner import _parse_json_array
    assert _parse_json_array(["Women", "SC"]) == ["Women", "SC"]
    assert _parse_json_array('["Women"]') == ["Women"]
    assert _parse_json_array("Women") == ["Women"]
    assert _parse_json_array([]) == []


if __name__ == "__main__":
    tests = [(n, f) for n, f in globals().items() if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        fn()
        print(f"PASS {name}")
    print(f"{len(tests)} passed")
