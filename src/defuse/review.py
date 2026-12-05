"""Optional daily review by Gemini: does anything in the usage look wrong?

Once a day (its own Cloud Scheduler job), Defuse gathers what it knows: cost
estimates and Google API calls for each of the last 8 days, its limits and the
alerts it already sent. It asks Gemini on Vertex AI, in the protected project
itself, whether something deserves a human look: a spike, steady growth toward
a limit, an API with unusual traffic, limits that no longer fit the usage.

Gemini only advises. It never triggers the kill switch, and a failed review
changes nothing to the protection: the limits are enforced by plain code.
"""

import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Protocol

from defuse import log
from defuse.catalog import CatalogCache, price
from defuse.config import Settings
from defuse.families import FAMILIES, Family
from defuse.state import State
from defuse.usage import UsageReader

DAYS = 8
TOP_APIS = 15

SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "status": {"type": "STRING", "enum": ["ok", "warning"]},
        "summary": {"type": "STRING"},
        "findings": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "properties": {"title": {"type": "STRING"}, "detail": {"type": "STRING"}},
                "required": ["title", "detail"],
            },
        },
    },
    "required": ["status", "summary", "findings"],
}

PROMPT = """\
You review the usage of the Google Cloud project {project} for Defuse, a billing
kill switch. Decide whether anything needs a human look today: a sudden spike,
steady growth that will reach a limit, an API with unusual traffic, a service
whose usage Defuse cannot price, or limits that no longer fit the usage (too
low, so the kill switch will cut a normal workload, or far too high to help).

Rules:
- You never act: Defuse enforces the limits itself. You only advise.
- Answer "ok" when nothing needs a human. Answer "warning" only for something
  worth an e-mail today. Normal day-to-day variation is "ok".
- Be short and concrete: name the services, the numbers and the days.
- In every list, index 0 is the last 24 hours, index 1 the 24 hours before, etc.
- Costs are Defuse's estimates in {currency}: an upper bound (most expensive
  price, no free tier), for the services Defuse watches only.
- API calls include Defuse's own, about 3,500 a day (monitoring, firestore,
  cloudbilling, logging), and deployments, a few hundred each.

Data:
{data}
"""


class Gemini(Protocol):
    def generate(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]: ...


class VertexGemini:
    """generateContent on Vertex AI, in the protected project, with JSON output."""

    def __init__(self, project_id: str, model: str, session: Any = None) -> None:
        self.url = (
            f"https://aiplatform.googleapis.com/v1/projects/{project_id}/locations/global/"
            f"publishers/google/models/{model}:generateContent"
        )
        self._session = session

    def generate(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        session = self._session or _session()
        response = session.post(
            self.url,
            json={
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {
                    "responseMimeType": "application/json",
                    "responseSchema": schema,
                    "temperature": 0.2,
                    # Thinking tokens count here too: leave room for them.
                    "maxOutputTokens": 8192,
                },
            },
            timeout=120,
        )
        if response.status_code != 200:
            raise RuntimeError(
                f"Gemini returned HTTP {response.status_code}: {response.text[:500]}"
            )
        candidate = response.json()["candidates"][0]
        text = "".join(p.get("text", "") for p in candidate["content"]["parts"])
        result: dict[str, Any] = json.loads(text)
        return result


def _session() -> Any:
    import google.auth  # noqa: PLC0415 - keep cold starts light
    from google.auth.transport.requests import AuthorizedSession  # noqa: PLC0415

    credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    return AuthorizedSession(credentials)  # type: ignore[no-untyped-call]


class Reviewer:
    def __init__(
        self,
        *,
        settings: Settings,
        catalog: CatalogCache,
        usage: UsageReader,
        state: State,
        gemini: Gemini,
        families: Sequence[Family] = FAMILIES,
    ) -> None:
        self.settings = settings
        self.catalog = catalog  # prices only: the review never holds the kill switch
        self.usage = usage
        self.state = state
        self.gemini = gemini
        self.families = families

    def run(self, now: datetime) -> dict[str, Any]:
        """Never raises: a failed review is logged (and e-mailed), nothing more."""
        try:
            data = self.collect(now)
            prompt = PROMPT.format(
                project=self.settings.project_id,
                currency=self.settings.currency,
                data=json.dumps(data, indent=1),
            )
            review = _checked(self.gemini.generate(prompt, SCHEMA))
        except Exception as err:
            log.error(f"Gemini review failed: {err}", exc_info=True)
            return {"review": None, "error": str(err)}
        findings = review["findings"]
        if review["status"] == "warning":
            log.alert(
                f"Gemini review of {self.settings.project_id}: {review['summary']}",
                findings=findings,
            )
        else:
            log.info(f"Gemini review: all good. {review['summary']}", findings=findings)
        return {"review": review, "data": data}

    def collect(self, now: datetime) -> dict[str, Any]:
        s = self.settings
        unreadable: list[str] = []
        costs = self._daily_costs(now, unreadable)
        api_calls = self._daily_api_calls(now, unreadable)
        return {
            "settings": {
                "action": s.action.value,
                "monthly_budget": s.monthly_budget,
                "currency": s.currency,
                "anti_burst_monthly_limit": s.anti_burst_monthly_limit,
                "anti_burst_rolling_limit": s.anti_burst_rolling_limit,
                "anti_burst_rolling_hours": s.anti_burst_rolling_hours,
                "api_calls_limit": s.api_calls_limit,
                "api_calls_window_hours": s.api_calls_window_hours,
                "api_calls_action": s.api_calls_action.value,
                "unpriced_action": s.unpriced_action.value,
            },
            "estimated_cost_per_day": costs,
            "total_estimated_cost_per_day": [
                round(sum(day), 4) for day in zip(*costs.values(), strict=True)
            ],
            "unreadable_services": unreadable,
            "api_calls_per_day": api_calls,
            "alerts_already_sent": self._alerts(),
        }

    def _daily_costs(self, now: datetime, unreadable: list[str]) -> dict[str, list[float]]:
        """Estimated cost per family and day. Families that cannot be read go in `unreadable`."""
        catalog = self.catalog.get(now)
        costs: dict[str, list[float]] = {}
        for family in self.families:
            try:
                series_list = self.usage.daily(family, DAYS, now)
            except Exception:
                log.error(f"Cannot read daily usage for {family.name}", exc_info=True)
                unreadable.append(family.name)
                continue
            per_day = [0.0] * DAYS
            for series in series_list:
                for day, usage in enumerate(series.days):
                    if usage > 0:
                        per_day[day] += price(family, series.labels, usage, catalog)[0]
            costs[family.name] = [round(c, 4) for c in per_day]
        return costs

    def _daily_api_calls(self, now: datetime, unreadable: list[str]) -> dict[str, list[int]]:
        """API calls per day of the TOP_APIS busiest APIs (none if they cannot be read)."""
        try:
            api_series = self.usage.daily_api_calls(DAYS, now)
        except Exception:
            log.error("Cannot read daily API calls", exc_info=True)
            unreadable.append("api_calls")
            return {}
        per_api: dict[str, list[int]] = {}
        for series in api_series:
            api = series.labels.get("service", "unknown")
            days = per_api.setdefault(api, [0] * DAYS)
            for day, calls in enumerate(series.days):
                days[day] += int(calls)
        return dict(sorted(per_api.items(), key=lambda kv: -sum(kv[1]))[:TOP_APIS])

    def _alerts(self) -> dict[str, str]:
        try:
            return self.state.sent_alerts()
        except Exception:
            log.error("Cannot read alert history from Firestore.", exc_info=True)
            return {}


def _checked(review: Any) -> dict[str, Any]:
    """Gemini's answer, refused if it does not follow the schema."""
    if not isinstance(review, dict) or review.get("status") not in {"ok", "warning"}:
        raise ValueError(f"unexpected answer: {str(review)[:300]}")
    findings = review.get("findings")
    if not isinstance(findings, list):
        findings = []
    return {
        "status": review["status"],
        "summary": str(review.get("summary", "")).strip(),
        "findings": [
            {"title": str(f.get("title", "")), "detail": str(f.get("detail", ""))}
            for f in findings
            if isinstance(f, dict)
        ],
    }
