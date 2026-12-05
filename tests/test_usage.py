from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from defuse.families import FAMILIES
from defuse.usage import API_CALLS_METRIC, UsageReader, billing_month_start


def test_billing_month_follows_pacific_time() -> None:
    # 1 Dec 05:00 UTC is still 30 Nov in California: November's billing month.
    start = billing_month_start(datetime(2026, 12, 1, 5, 0, tzinfo=UTC))
    assert (start.year, start.month, start.day, start.hour) == (2026, 11, 1, 0)
    assert start.astimezone(UTC).hour == 7  # still PDT (UTC-7) until 2 a.m. on 1 Nov 2026


def point(int64: int = 0, double: float = 0.0) -> Any:
    return SimpleNamespace(value=SimpleNamespace(int64_value=int64, double_value=double))


class FakeMetrics:
    def __init__(self, series: list[Any]) -> None:
        self.series = series
        self.requests: list[dict[str, Any]] = []

    def list_time_series(self, *, request: dict[str, Any]) -> list[Any]:
        self.requests.append(request)
        return self.series


def test_between_sums_points() -> None:
    family = next(f for f in FAMILIES if f.name == "gemini_input_tokens")
    client = FakeMetrics(
        [
            SimpleNamespace(
                resource=SimpleNamespace(labels={"model_user_id": "gemini-2.5-flash"}),
                metric=SimpleNamespace(labels={}),  # only group_by labels come back
                points=[point(int64=100), point(int64=50), point(double=0.5)],
            )
        ]
    )
    now = datetime(2026, 12, 15, 12, tzinfo=UTC)
    start = billing_month_start(now)
    [series] = UsageReader("p", client).between(family, start, now)
    assert series.total == 150.5
    assert series.labels == {"model_user_id": "gemini-2.5-flash"}

    request = client.requests[0]
    assert request["name"] == "projects/p"
    assert request["filter"].startswith(f'metric.type = "{family.metric}" AND ')
    assert request["aggregation"]["group_by_fields"] == ["resource.label.model_user_id"]
    assert request["interval"] == {"start_time": start, "end_time": now}
    # One bucket spanning exactly the window, so nothing spills from before it.
    assert (
        request["aggregation"]["alignment_period"].total_seconds() == (now - start).total_seconds()
    )


def test_api_calls_per_api() -> None:
    client = FakeMetrics(
        [
            SimpleNamespace(
                resource=SimpleNamespace(labels={"service": "firestore.googleapis.com"}),
                metric=SimpleNamespace(labels={}),
                points=[point(int64=40), point(int64=2)],
            )
        ]
    )
    now = datetime(2026, 12, 15, 12, tzinfo=UTC)
    start = now - timedelta(hours=1)
    [series] = UsageReader("p", client).api_calls(start, now)
    assert (series.labels, series.total) == ({"service": "firestore.googleapis.com"}, 42)
    request = client.requests[0]
    assert request["filter"] == (
        f'metric.type = "{API_CALLS_METRIC}" AND resource.type = "consumed_api"'
        ' AND metric.label.response_code_class = "2xx"'
    )
    assert request["aggregation"]["group_by_fields"] == ["resource.label.service"]
    assert request["aggregation"]["alignment_period"] == timedelta(hours=1)


def test_daily_buckets_by_age() -> None:
    now = datetime(2026, 12, 15, 12, tzinfo=UTC)

    def at(days_ago: int, value: int) -> Any:
        p = point(int64=value)
        p.interval = SimpleNamespace(end_time=now - timedelta(days=days_ago))
        return p

    client = FakeMetrics(
        [
            SimpleNamespace(
                resource=SimpleNamespace(labels={"service": "bigquery.googleapis.com"}),
                metric=SimpleNamespace(labels={}),
                points=[at(0, 10), at(1, 20), at(3, 40), at(9, 99)],  # 9 days: out of range
            )
        ]
    )
    [series] = UsageReader("p", client).daily_api_calls(4, now)
    assert series.days == [10, 20, 0, 40]
    assert series.labels == {"service": "bigquery.googleapis.com"}
    assert client.requests[0]["aggregation"]["alignment_period"] == timedelta(days=1)
    assert client.requests[0]["interval"]["start_time"] == now - timedelta(days=4)


def test_api_calls_count_only_successful_requests() -> None:
    """Rejected requests (403, 429...) are free and anyone with a public key can send
    them: they must never count towards the API call guard, nor the review's history."""
    client = FakeMetrics([])
    now = datetime(2026, 12, 15, 12, tzinfo=UTC)
    reader = UsageReader("p", client)
    reader.api_calls(now - timedelta(hours=1), now)
    reader.daily_api_calls(7, now)
    for request in client.requests:
        assert request["filter"].endswith(' AND metric.label.response_code_class = "2xx"')
    assert client.requests[0]["filter"] == client.requests[1]["filter"]
