"""tools/stress.py (and the gcp.py helpers it uses): pure helpers and generators against
fake sessions (no network)."""

import json
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import gcp
import stress
from tests.conftest import FakeResponse

Handler = Callable[[str, str, dict[str, Any]], FakeResponse]


class FakeSession:
    def __init__(self, handler: Handler) -> None:
        self.handler = handler
        self.calls: list[tuple[str, str]] = []
        self.lock = threading.Lock()

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        with self.lock:
            self.calls.append((method, url))
            return self.handler(method, url, kwargs)


def fake_firestore(fail_reads: bool = False) -> tuple[FakeSession, dict[str, Any]]:
    docs: dict[str, Any] = {}

    def handler(method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse:
        if method == "POST":
            docs[kwargs["params"]["documentId"]] = kwargs["json"]
            return FakeResponse(200, {"name": "x"})
        doc_id = url.rsplit("/", 1)[1]
        if method == "GET":
            if fail_reads:
                return FakeResponse(500, {"error": {"message": "boom", "status": "INTERNAL"}})
            return FakeResponse(200, docs[doc_id]) if doc_id in docs else FakeResponse(404)
        docs.pop(doc_id, None)
        return FakeResponse(200, {})

    return FakeSession(handler), docs


def job_for(name: str, count: int) -> stress.Job:
    (step,) = stress.build_plan(dict.fromkeys(stress.GENERATORS, count), {name}, 1.0, "defuse", "m")
    job = stress.Job(step)
    job.state = "running"
    return job


def error_body(message: str, status: str, reason: str = "") -> dict[str, Any]:
    details = [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason}]
    return {"error": {"message": message, "status": status, "details": details}}


@pytest.mark.parametrize(
    ("value", "valid"),
    [
        ("my-sandbox-123", True),
        ("modular-granite-516716-i4", True),
        ("abcdef", True),
        ("abcde", False),  # too short
        ("a" * 31, False),
        ("1project", False),
        ("my-project-", False),
        ("My-Project", False),
        ("my_project", False),
    ],
)
def test_valid_project_id(value: str, valid: bool) -> None:
    assert gcp.valid_project_id(value) is valid


def test_read_tfvars_keeps_string_settings_only(tmp_path: Path) -> None:
    path = tmp_path / "terraform.tfvars"
    path.write_text(
        '# project_id = "commented"\n'
        'project_id     = "my-sandbox-123"\n'
        "monthly_budget = 50\n"
        '  region = "europe-west1"\n'
        'alert_emails = ["a@example.com"]\n'
    )
    assert stress.read_tfvars(path) == {"project_id": "my-sandbox-123", "region": "europe-west1"}


def test_read_tfvars_tolerates_a_missing_or_unreadable_file(tmp_path: Path) -> None:
    path = tmp_path / "terraform.tfvars"
    assert stress.read_tfvars(path) == {}
    path.write_text("monthly_budget = var.x * 2\n")
    assert stress.read_tfvars(path) == {}


def test_build_plan_filters_scales_and_estimates() -> None:
    counts = {"firestore": 500, "bigquery": 20, "gemini": 20}
    steps = stress.build_plan(counts, {"firestore", "gemini"}, 0.5, "db", "gemini-x")
    assert [(s.name, s.count, s.ops) for s in steps] == [
        ("firestore", 250, 750),
        ("gemini", 10, 10),
    ]
    assert steps[0].max_cost == pytest.approx(250 * (0.18 + 0.06 + 0.02) / 100_000)
    assert steps[1].max_cost == pytest.approx(10 * (100 * 1.0 + 256 * 10.0) / 1_000_000)
    assert "db/defuse-stress" in steps[0].detail
    assert "gemini-x" in steps[1].detail


def test_build_plan_rounds_up_and_skips_zero() -> None:
    steps = stress.build_plan(
        {"firestore": 0, "bigquery": 3, "gemini": 1}, stress.GENERATORS, 0.1, "d", "m"
    )
    assert [(s.name, s.count) for s in steps] == [("bigquery", 1), ("gemini", 1)]


def test_bigquery_cost_bills_the_10_mb_minimum() -> None:
    assert stress.bigquery_cost(0) == stress.bigquery_cost(10 * 1024**2)
    assert stress.bigquery_cost(1024**4) == pytest.approx(6.25)


def test_defaults_stay_far_below_the_max_cost() -> None:
    counts = {"firestore": 500, "bigquery": 20, "gemini": 20}
    steps = stress.build_plan(counts, stress.GENERATORS, 1.0, "d", "m")
    assert sum(s.max_cost for s in steps) < 0.10


def test_api_error_parse_reads_status_and_reasons() -> None:
    body = error_body("Vertex AI API has not been used", "PERMISSION_DENIED", "SERVICE_DISABLED")
    error = gcp.ApiError.parse(403, json.dumps(body))
    assert error.reasons == {"PERMISSION_DENIED", "SERVICE_DISABLED"}
    assert error.message == "Vertex AI API has not been used"
    listed = gcp.ApiError.parse(404, json.dumps([{"error": {"message": "gone"}}]))
    assert listed.message == "gone"
    assert gcp.ApiError.parse(502, "<html>Bad gateway</html>").message == "<html>Bad gateway</html>"


@pytest.mark.parametrize(
    ("name", "status", "body", "expected"),
    [
        (
            "gemini",
            403,
            error_body("x", "PERMISSION_DENIED", "SERVICE_DISABLED"),
            "gcloud services enable aiplatform.googleapis.com --project p1",
        ),
        ("gemini", 404, error_body("Publisher Model was not found", "NOT_FOUND"), "--model"),
        (
            "firestore",
            404,
            error_body("The database defuse does not exist", "NOT_FOUND"),
            "deploy Defuse first",
        ),
        (
            "bigquery",
            403,
            error_body("Access Denied", "PERMISSION_DENIED"),
            "permission denied: Access Denied",
        ),
        ("bigquery", 429, error_body("Too many", "RESOURCE_EXHAUSTED"), "--parallel"),
        ("bigquery", 500, error_body("oops", "INTERNAL"), "HTTP 500: oops"),
    ],
)
def test_explain_gives_actionable_hints(
    name: str, status: int, body: dict[str, Any], expected: str
) -> None:
    error = gcp.ApiError.parse(status, json.dumps(body))
    assert expected in stress.explain(error, name, "p1", model="m", database="defuse")


def test_explain_other_exceptions() -> None:
    assert (
        stress.explain(TimeoutError("slow\nnetwork"), "gemini", "p") == "TimeoutError: slow network"
    )


def test_job_aborts_after_consecutive_errors_only() -> None:
    job = job_for("gemini", 50)
    for _ in range(stress.MAX_CONSECUTIVE_ERRORS - 1):
        job.failure("e")
    job.success(0.01)
    for _ in range(stress.MAX_CONSECUTIVE_ERRORS - 1):
        job.failure("e")
    assert job.state == "running"
    job.failure("last")
    assert (job.state, job.errors, job.last_error) == ("aborted", 19, "last")


def test_firestore_writes_reads_then_deletes_everything() -> None:
    session, docs = fake_firestore()
    job = job_for("firestore", 40)
    generator = stress.Firestore(session, "p1", "defuse", parallel=4)
    stress.run_job(job, generator, threading.Event())
    assert (job.state, job.done, job.errors) == ("done", 120, 0)
    assert docs == {}
    assert not generator.created
    assert [m for m, _ in session.calls].count("DELETE") == 40
    assert job.cost == pytest.approx(40 * (0.18 + 0.06 + 0.02) / 100_000)
    assert session.calls[0][1].startswith(
        "https://firestore.googleapis.com/v1/projects/p1/databases/defuse/documents/defuse-stress"
    )


def test_firestore_still_deletes_after_aborting() -> None:
    session, docs = fake_firestore(fail_reads=True)
    job = job_for("firestore", 30)
    stress.run_job(job, stress.Firestore(session, "p1", "defuse", parallel=1), threading.Event())
    assert job.state == "aborted"
    assert job.errors == stress.MAX_CONSECUTIVE_ERRORS
    assert docs == {}  # every written doc was deleted anyway


def test_stop_before_start_runs_nothing() -> None:
    session, _ = fake_firestore()
    job = job_for("firestore", 10)
    stop = threading.Event()
    stop.set()
    stress.run_job(job, stress.Firestore(session, "p1", "defuse", parallel=2), stop)
    assert (job.state, job.done, session.calls) == ("stopped", 0, [])


def test_gemini_counts_tokens_and_cost() -> None:
    usage = {"promptTokenCount": 12, "candidatesTokenCount": 30, "thoughtsTokenCount": 100}
    session = FakeSession(lambda _m, _u, _k: FakeResponse(200, {"usageMetadata": usage}))
    job = job_for("gemini", 5)
    stress.run_job(job, stress.Gemini(session, "p1", "gemini-x", parallel=2), threading.Event())
    assert (job.state, job.done) == ("done", 5)
    assert job.usage == {"input": 60, "output": 650}
    assert job.cost == pytest.approx(stress.gemini_cost(60, 650))
    assert "models/gemini-x:generateContent" in session.calls[0][1]


def test_bigquery_aborts_with_a_hint_when_the_api_is_off() -> None:
    body = error_body("BigQuery API has not been used", "PERMISSION_DENIED", "SERVICE_DISABLED")
    session = FakeSession(lambda _m, _u, _k: FakeResponse(403, body))
    job = job_for("bigquery", 100)
    stress.run_job(job, stress.BigQuery(session, "p1", parallel=1), threading.Event())
    assert job.state == "aborted"
    assert len(session.calls) == stress.MAX_CONSECUTIVE_ERRORS
    assert "gcloud services enable bigquery.googleapis.com --project p1" in job.last_error


def test_bigquery_sends_a_capped_uncached_query() -> None:
    seen: list[dict[str, Any]] = []

    def handler(_method: str, _url: str, kwargs: dict[str, Any]) -> FakeResponse:
        seen.append(kwargs["json"])
        return FakeResponse(200, {"totalBytesBilled": str(10 * 1024**2), "jobComplete": True})

    job = job_for("bigquery", 2)
    stress.run_job(job, stress.BigQuery(FakeSession(handler), "p1", parallel=1), threading.Event())
    assert seen[0]["useQueryCache"] is False
    assert int(seen[0]["maximumBytesBilled"]) == stress.BQ_MAX_BYTES
    assert job.usage == {"bytes": 2 * 10 * 1024**2}
    assert job.usage_label() == "20 MB billed"


def test_next_steps_name_the_project_and_region() -> None:
    text = "\n".join(stress.next_steps("p1", "europe-west1"))
    assert (
        "gcloud scheduler jobs run defuse-anti-burst --project p1 --location europe-west1" in text
    )
    assert 'jsonPayload.message:"Anti-burst estimate"' in text
