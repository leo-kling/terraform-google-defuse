from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from nobbomb.families import FAMILIES
from nobbomb.usage import UsageReader, billing_month_start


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


def test_month_to_date_sums_daily_points() -> None:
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
    [series] = UsageReader("p", client).month_to_date(family, now)
    assert series.total == 150.5
    assert series.labels == {"model_user_id": "gemini-2.5-flash"}

    request = client.requests[0]
    assert request["name"] == "projects/p"
    assert request["filter"].startswith(f'metric.type = "{family.metric}" AND ')
    assert request["aggregation"]["group_by_fields"] == ["resource.label.model_user_id"]
    assert request["interval"]["end_time"] == now
    # One bucket spanning exactly the billing month, so nothing spills from last month.
    start = request["interval"]["start_time"]
    assert (
        request["aggregation"]["alignment_period"].total_seconds() == (now - start).total_seconds()
    )
