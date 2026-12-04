import json
from datetime import UTC, datetime
from typing import Any

import pytest

from defuse.catalog import CatalogCache
from defuse.config import Action, Settings
from defuse.families import Family
from defuse.pricing import Sku, Tier
from defuse.review import DAYS, SCHEMA, Reviewer, VertexGemini
from defuse.state import State
from defuse.usage import DailySeries
from tests.conftest import Logs, MemoryStore

NOW = datetime(2026, 12, 15, 12, tzinfo=UTC)
FAMILY = Family(name="reads", service_id="SVC", matches=lambda d: d.startswith("Reads"), metric="m")
SKU = Sku("A", "Reads", ("global",), "count", 1, (Tier(0, 1e-6),))


class FakeUsage:
    def __init__(self, broken: bool = False) -> None:
        self.broken = broken

    def daily(self, family: Family, days: int, now: datetime) -> list[DailySeries]:
        if self.broken:
            raise RuntimeError("monitoring down")
        return [DailySeries({}, [5_000_000.0, 1_000_000.0] + [0.0] * (days - 2))]

    def daily_api_calls(self, days: int, now: datetime) -> list[DailySeries]:
        return [
            DailySeries({"service": "firestore.googleapis.com"}, [900.0] * days),
            DailySeries(
                {"service": "generativelanguage.googleapis.com"}, [50_000.0] + [0.0] * (days - 1)
            ),
        ]


class FakeGemini:
    def __init__(self, answer: Any = None, fail: bool = False) -> None:
        self.answer = (
            answer if answer is not None else {"status": "ok", "summary": "Quiet.", "findings": []}
        )
        self.fail = fail
        self.prompts: list[str] = []

    def generate(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        assert schema is SCHEMA
        self.prompts.append(prompt)
        if self.fail:
            raise RuntimeError("Vertex AI unavailable")
        return self.answer


def make(store: MemoryStore, gemini: FakeGemini, broken: bool = False) -> Reviewer:
    settings = Settings(
        project_id="p",
        action=Action.DISABLE_BILLING,
        monthly_budget=10,
        currency="EUR",
        api_calls_limit=100_000,
        ai_review=True,
    )
    usage: Any = FakeUsage(broken)
    catalog = CatalogCache(
        currency="EUR",
        refresh_hours=6,
        state=State(store),
        fetch_skus=lambda _s, _c: [SKU],
        families=(FAMILY,),
    )
    return Reviewer(
        settings=settings,
        catalog=catalog,
        usage=usage,
        state=State(store),
        gemini=gemini,
        families=(FAMILY,),
    )


def test_collect_gives_gemini_daily_costs_and_api_calls(store: MemoryStore) -> None:
    State(store).should_alert("api_calls", NOW, "2026-12-14")
    gemini = FakeGemini()
    result = make(store, gemini).run(NOW)
    data = result["data"]
    assert data["estimated_cost_per_day"]["reads"][:3] == [5.0, 1.0, 0.0]
    assert len(data["total_estimated_cost_per_day"]) == DAYS
    assert list(data["api_calls_per_day"]) == [
        "generativelanguage.googleapis.com",
        "firestore.googleapis.com",
    ]
    assert data["settings"]["api_calls_limit"] == 100_000
    assert data["alerts_already_sent"] == {"api_calls": "2026-12-14"}
    [prompt] = gemini.prompts
    assert "project p" in prompt
    assert "in EUR" in prompt
    assert json.loads(prompt.split("Data:\n", 1)[1]) == data


def test_ok_only_logs(store: MemoryStore, logs: Logs) -> None:
    result = make(store, FakeGemini()).run(NOW)
    assert result["review"]["status"] == "ok"
    assert logs.alerts == []
    assert any(e["message"] == "Gemini review: all good. Quiet." for e in logs.entries)


def test_warning_sends_an_alert(store: MemoryStore, logs: Logs) -> None:
    answer = {
        "status": "warning",
        "summary": "Gemini API calls jumped to 50,000 yesterday.",
        "findings": [{"title": "Spike", "detail": "generativelanguage: 0 -> 50,000"}, "junk"],
    }
    make(store, FakeGemini(answer)).run(NOW)
    [alert] = logs.alerts
    assert alert["message"] == "Gemini review of p: Gemini API calls jumped to 50,000 yesterday."
    assert alert["findings"] == [{"title": "Spike", "detail": "generativelanguage: 0 -> 50,000"}]


@pytest.mark.parametrize("answer", [{"status": "maybe"}, ["ok"], {"summary": "no status"}])
def test_malformed_answer_is_an_error_not_a_crash(
    store: MemoryStore, logs: Logs, answer: Any
) -> None:
    result = make(store, FakeGemini(answer)).run(NOW)
    assert result["review"] is None
    assert any("Gemini review failed: unexpected answer" in e["message"] for e in logs.errors)
    assert logs.alerts == []


def test_gemini_failure_is_logged(store: MemoryStore, logs: Logs) -> None:
    result = make(store, FakeGemini(fail=True)).run(NOW)
    assert result["error"] == "Vertex AI unavailable"
    assert any("Gemini review failed" in e["message"] for e in logs.errors)


def test_unreadable_service_is_reported_to_gemini(store: MemoryStore, logs: Logs) -> None:
    result = make(store, FakeGemini(), broken=True).run(NOW)
    assert result["data"]["unreadable_services"] == ["reads"]
    assert result["data"]["total_estimated_cost_per_day"] == []


class FakeResponse:
    def __init__(self, status_code: int, body: Any) -> None:
        self.status_code = status_code
        self.body = body
        self.text = json.dumps(body)

    def json(self) -> Any:
        return self.body


class FakeSession:
    def __init__(self, response: FakeResponse) -> None:
        self.response = response
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def post(self, url: str, json: dict[str, Any], timeout: float) -> FakeResponse:
        self.calls.append((url, json))
        return self.response


def test_vertex_gemini_asks_for_json_and_parses_it() -> None:
    text = json.dumps({"status": "ok", "summary": "fine", "findings": []})
    body = {"candidates": [{"content": {"parts": [{"text": text[:10]}, {"text": text[10:]}]}}]}
    session = FakeSession(FakeResponse(200, body))
    answer = VertexGemini("p1", "gemini-x", session).generate("hello", SCHEMA)
    assert answer["summary"] == "fine"
    [(url, request)] = session.calls
    assert url.endswith(
        "/projects/p1/locations/global/publishers/google/models/gemini-x:generateContent"
    )
    assert request["generationConfig"]["responseMimeType"] == "application/json"
    assert request["generationConfig"]["responseSchema"] is SCHEMA


def test_vertex_gemini_http_error() -> None:
    session = FakeSession(FakeResponse(403, {"error": {"message": "denied"}}))
    with pytest.raises(RuntimeError, match="HTTP 403"):
        VertexGemini("p1", "m", session).generate("x", SCHEMA)


def test_unreadable_api_calls_do_not_stop_the_review(store: MemoryStore) -> None:
    class NoApiCalls(FakeUsage):
        def daily_api_calls(self, days: int, now: datetime) -> list[DailySeries]:
            raise RuntimeError("monitoring down")

    reviewer = make(store, FakeGemini())
    reviewer.usage = NoApiCalls()  # type: ignore[assignment]
    result = reviewer.run(NOW)
    assert result["review"]["status"] == "ok"
    assert result["data"]["unreadable_services"] == ["api_calls"]
