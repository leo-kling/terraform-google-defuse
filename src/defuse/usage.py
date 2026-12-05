"""Usage over a time window from Cloud Monitoring (about 5 minutes behind real time)."""

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from defuse.families import Family

# Cloud Billing months follow US Pacific time, not UTC.
BILLING_TZ = ZoneInfo("America/Los_Angeles")

# Requests to every Google API, per consumer project (the metric behind the
# "APIs & Services" dashboard). Only successful ones: rejected requests (403,
# 429...) cost nothing, and anyone holding a public browser key (Firebase,
# Maps) can send them, so counting them would let a stranger trip a KILL guard.
# Labels: https://cloud.google.com/monitoring/api/metrics_gcp_p_z#gcp-serviceruntime
API_CALLS_METRIC = "serviceruntime.googleapis.com/api/request_count"
API_CALLS_FILTER = (
    f'metric.type = "{API_CALLS_METRIC}" AND resource.type = "consumed_api"'
    ' AND metric.label.response_code_class = "2xx"'
)
API_CALLS_GROUP_BY = ("resource.label.service",)


@dataclass(frozen=True, slots=True)
class Series:
    labels: dict[str, str]
    total: float  # base units: ops, bytes, tokens...


@dataclass(frozen=True, slots=True)
class DailySeries:
    labels: dict[str, str]
    days: list[float]  # days[0]: the last 24 hours, days[1]: the 24 hours before...


class MetricClient(Protocol):
    def list_time_series(self, *, request: dict[str, Any]) -> Iterable[Any]: ...


def billing_month_start(now: datetime) -> datetime:
    local = now.astimezone(BILLING_TZ)
    return local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def billing_day(now: datetime) -> str:
    """The billing day of `now`, e.g. '2026-12-04': the period of once-a-day alerts."""
    return f"{now.astimezone(BILLING_TZ):%Y-%m-%d}"


def _value(point: Any) -> float:
    value = point.value
    # TypedValue is a oneof: only one of these is set.
    return float(value.int64_value or value.double_value or 0)


class UsageReader:
    def __init__(self, project_id: str, client: MetricClient | None = None) -> None:
        self.project_id = project_id
        self._client = client

    def between(self, family: Family, start: datetime, now: datetime) -> list[Series]:
        """Total usage per series from `start` to `now`."""
        return self._sum(_family_filter(family), family.group_by, start, now)

    def api_calls(self, start: datetime, now: datetime) -> list[Series]:
        """Google API requests made in the project from `start` to `now`, per API.

        Every successful (2xx) call counts, whoever makes it (users, service
        accounts, API keys, Defuse itself), including APIs Defuse cannot price.
        Rejected calls (4xx, 5xx) do not.
        """
        return self._sum(API_CALLS_FILTER, API_CALLS_GROUP_BY, start, now)

    def daily(self, family: Family, days: int, now: datetime) -> list[DailySeries]:
        """Usage per series for each of the last `days` periods of 24 hours."""
        return self._daily(_family_filter(family), family.group_by, days, now)

    def daily_api_calls(self, days: int, now: datetime) -> list[DailySeries]:
        """Successful API requests per API, per 24 hours: same filter as `api_calls`."""
        return self._daily(API_CALLS_FILTER, API_CALLS_GROUP_BY, days, now)

    def _daily(
        self, metric_filter: str, group_by: Sequence[str], days: int, now: datetime
    ) -> list[DailySeries]:
        day = timedelta(days=1)
        out = []
        for ts in self._query(metric_filter, group_by, now - days * day, now, day):
            totals = [0.0] * days
            for point in ts.points:
                # Buckets end at now, now - 1 day...: the age gives the index.
                age = round((now - point.interval.end_time) / day)
                if 0 <= age < days:
                    totals[age] += _value(point)
            out.append(DailySeries(labels=_labels(ts), days=totals))
        return out

    def _sum(
        self, metric_filter: str, group_by: Sequence[str], start: datetime, now: datetime
    ) -> list[Series]:
        # One bucket covering the whole window: shorter buckets are aligned on
        # end_time and would spill before `start`.
        period = timedelta(seconds=max(60, math.ceil((now - start).total_seconds())))
        return [
            Series(labels=_labels(ts), total=sum(_value(p) for p in ts.points))
            for ts in self._query(metric_filter, group_by, start, now, period)
        ]

    def _query(
        self,
        metric_filter: str,
        group_by: Sequence[str],
        start: datetime,
        now: datetime,
        period: timedelta,
    ) -> Iterable[Any]:
        from google.cloud import monitoring_v3  # noqa: PLC0415 - keep cold starts light

        client = self._client or monitoring_v3.MetricServiceClient()
        return client.list_time_series(
            request={
                "name": f"projects/{self.project_id}",
                "filter": metric_filter,
                "interval": {"start_time": start, "end_time": now},
                "aggregation": {
                    "alignment_period": period,
                    "per_series_aligner": monitoring_v3.Aggregation.Aligner.ALIGN_SUM,
                    "cross_series_reducer": monitoring_v3.Aggregation.Reducer.REDUCE_SUM,
                    "group_by_fields": list(group_by),
                },
                "view": monitoring_v3.ListTimeSeriesRequest.TimeSeriesView.FULL,
            }
        )


def _family_filter(family: Family) -> str:
    metric_filter = f'metric.type = "{family.metric}"'
    if family.metric_filter:
        metric_filter += f" AND {family.metric_filter}"
    return metric_filter


def _labels(ts: Any) -> dict[str, str]:
    return {**dict(ts.resource.labels), **dict(ts.metric.labels)}
