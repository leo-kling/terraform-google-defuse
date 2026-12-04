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
# "APIs & Services" dashboard).
API_CALLS_METRIC = "serviceruntime.googleapis.com/api/request_count"


@dataclass(frozen=True, slots=True)
class Series:
    labels: dict[str, str]
    total: float  # base units: ops, bytes, tokens...


class MetricClient(Protocol):
    def list_time_series(self, *, request: dict[str, Any]) -> Iterable[Any]: ...


def billing_month_start(now: datetime) -> datetime:
    local = now.astimezone(BILLING_TZ)
    return local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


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
        metric_filter = f'metric.type = "{family.metric}"'
        if family.metric_filter:
            metric_filter += f" AND {family.metric_filter}"
        return self._sum(metric_filter, family.group_by, start, now)

    def api_calls(self, start: datetime, now: datetime) -> list[Series]:
        """Google API requests made in the project from `start` to `now`, per API.

        Every call counts, whoever makes it (users, service accounts, API keys,
        Defuse itself), including APIs Defuse cannot price.
        """
        return self._sum(
            f'metric.type = "{API_CALLS_METRIC}" AND resource.type = "consumed_api"',
            ("resource.label.service",),
            start,
            now,
        )

    def _sum(
        self, metric_filter: str, group_by: Sequence[str], start: datetime, now: datetime
    ) -> list[Series]:
        from google.cloud import monitoring_v3  # noqa: PLC0415 - keep cold starts light

        client = self._client or monitoring_v3.MetricServiceClient()
        pages = client.list_time_series(
            request={
                "name": f"projects/{self.project_id}",
                "filter": metric_filter,
                "interval": {"start_time": start, "end_time": now},
                "aggregation": {
                    # One bucket covering the whole window: shorter buckets are
                    # aligned on end_time and would spill before `start`.
                    "alignment_period": timedelta(
                        seconds=max(60, math.ceil((now - start).total_seconds()))
                    ),
                    "per_series_aligner": monitoring_v3.Aggregation.Aligner.ALIGN_SUM,
                    "cross_series_reducer": monitoring_v3.Aggregation.Reducer.REDUCE_SUM,
                    "group_by_fields": list(group_by),
                },
                "view": monitoring_v3.ListTimeSeriesRequest.TimeSeriesView.FULL,
            }
        )
        series = []
        for ts in pages:
            labels = {**dict(ts.resource.labels), **dict(ts.metric.labels)}
            series.append(Series(labels=labels, total=sum(_value(p) for p in ts.points)))
        return series
